"""HTTP API + static page for the library switchover console.

Pure standard library so the same code runs in the container and in the
local verification harness without a virtualenv.
"""
from __future__ import annotations

import json
import os
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .db.storage import DomainError, NotFound, PgLibrary, SqliteLibrary
from .core.orchestrator import Orchestrator
from .core.runtime import build_runtime

WEB_ROOT = Path(__file__).parent / "web" / "static"


def build_libraries():
    driver = os.environ.get("STORAGE_DRIVER", "postgres")
    if driver == "sqlite":
        data_dir = os.environ.get("SQLITE_DIR", "/tmp/sealtest-data")
        os.makedirs(data_dir, exist_ok=True)
        old = SqliteLibrary("旧", os.path.join(data_dir, "old_library.db"))
        new = SqliteLibrary("新", os.path.join(data_dir, "new_library.db"))
    else:
        old = PgLibrary("旧", os.environ["OLD_DB_DSN"])
        new = PgLibrary("新", os.environ["NEW_DB_DSN"])
    old.init_schema()
    return old, new


def create_app():
    old, new = build_libraries()
    runtime = build_runtime({"old": old, "new": new})
    # The new library starts as a stopped container waiting for switchover.
    runtime.stop("new")
    orch = Orchestrator(old, new, runtime)

    stop_event = threading.Event()
    threading.Thread(target=orch.drain_loop, args=(stop_event,), daemon=True).start()

    instrument_urls = json.loads(
        os.environ.get("INSTRUMENT_URLS", '["http://instrument-a:8080","http://instrument-b:8080"]')
    )
    return orch, instrument_urls


class Handler(BaseHTTPRequestHandler):
    server_version = "SealTestSwitch/1.0"

    def log_message(self, fmt, *args):  # quieter console
        if os.environ.get("HTTP_ACCESS_LOG"):
            super().log_message(fmt, *args)

    # ------------------------------------------------------------ helpers
    def _json(self, payload, status: int = 200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if not length:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def _handle(self, fn):
        try:
            self._json(fn())
        except DomainError as exc:
            self._json({"error": str(exc)}, exc.status)
        except (ValueError, json.JSONDecodeError) as exc:
            self._json({"error": f"请求参数错误：{exc}"}, 400)
        except Exception as exc:  # pragma: no cover
            self._json({"error": f"服务器内部错误：{exc}"}, 500)

    def _proxy_instrument(self, index: int, path: str):
        urls = self.server.instrument_urls
        if not (0 <= index < len(urls)):
            raise NotFound("仪器编号不存在")
        url = f"{urls[index]}{path}"
        length = int(self.headers.get("Content-Length", 0))
        data = self.rfile.read(length) if length else None
        req = urllib.request.Request(url, data=data, method=self.command)
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
                self._json(payload, resp.status)
        except urllib.error.HTTPError as exc:
            payload = json.loads(exc.read().decode("utf-8"))
            self._json(payload, exc.code)
        except Exception as exc:
            self._json({"error": f"仪器通信失败：{exc}"}, 502)

    # --------------------------------------------------------------- GET
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/status":
            return self._handle(lambda: self.server.orch.status())
        if path.startswith("/api/checkouts/"):
            no = path.rsplit("/", 1)[-1]
            return self._handle(lambda: self.server.orch.query_checkout(no))
        if path.startswith("/api/instruments/") and path.endswith("/status"):
            idx = int(path.split("/")[3])
            return self._proxy_instrument(idx, "/status")
        return self._serve_static(path)

    # -------------------------------------------------------------- POST
    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/switch/start":
            return self._handle(lambda: self.server.orch.start_switch())
        if path == "/api/switch/hold":
            return self._handle(lambda: self.server.orch.hold_new_library())
        if path == "/api/switch/confirm":
            return self._handle(lambda: self.server.orch.confirm_switch())
        if path == "/api/switch/abort":
            return self._handle(lambda: self.server.orch.abort_switch())
        if path == "/api/checkouts":
            body = self._read_json()
            return self._handle(
                lambda: self.server.orch.checkout(
                    body["fixture_id"], body["instrument_id"]
                )
            )
        if path == "/api/readings":
            body = self._read_json()
            return self._handle(
                lambda: self.server.orch.record_reading(
                    body["checkout_no"], int(body["seq"]), float(body["pressure_kpa"])
                )
            )
        if path == "/api/returns":
            body = self._read_json()
            return self._handle(
                lambda: self.server.orch.return_checkout(body["checkout_no"])
            )
        if path.startswith("/api/instruments/"):
            parts = path.split("/")
            idx = int(parts[3])
            sub = "/" + "/".join(parts[4:])
            return self._proxy_instrument(idx, sub)
        self._json({"error": "未知接口"}, 404)

    # ------------------------------------------------------------ static
    def _serve_static(self, path: str):
        if path in ("/", "/index.html"):
            target = WEB_ROOT / "index.html"
        else:
            target = (WEB_ROOT / path.lstrip("/")).resolve()
            if WEB_ROOT.resolve() not in target.parents and target != WEB_ROOT.resolve():
                return self._json({"error": "forbidden"}, 403)
        if not target.exists() or target.is_dir():
            return self._json({"error": "not found"}, 404)
        content = target.read_bytes()
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
        }.get(target.suffix, "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)


def main():
    orch, instrument_urls = create_app()
    server = ThreadingHTTPServer(
        ("0.0.0.0", int(os.environ.get("APP_PORT", "8000"))), Handler
    )
    server.orch = orch
    server.instrument_urls = instrument_urls
    print(f"换库控制台已启动: http://localhost:{os.environ.get('APP_PORT', '8000')}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
