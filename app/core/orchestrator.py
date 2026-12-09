"""Switchover orchestration.

States
------
NORMAL     : only the old library is authoritative; the new library is
             stopped and receives nothing.
SWITCHING  : the new library has been brought up and is being kept in sync.
             A duty officer may make the new library stop accepting writes
             for 3 seconds ("hold"); instruments keep being acknowledged by
             the old library during the hold, so no 200 ms deadline is lost.
SWITCHED   : the new library is authoritative and the old container is
             stopped.  Original checkout numbers keep working there for
             further reports and returns.

Guarantees enforced here
------------------------
* one open checkout per fixture, globally unique checkout numbers;
* idempotent readings (checkout_no, seq) -> duplicate ack, never duplicated;
* every reading acknowledged is durable before the ack is returned;
* confirm-switch is blocked until both libraries hold identical readings;
* after switch, late reports against a RETURNED checkout are rejected.
"""
from __future__ import annotations

import threading
import time
from collections import deque
from datetime import datetime, timezone

from ..db.storage import Conflict, LibraryStopped


HOLD_SECONDS = 3.0


def _ts() -> str:
    return datetime.now(timezone.utc).isoformat()


class Orchestrator:
    def __init__(self, old_lib, new_lib, runtime):
        self.old = old_lib
        self.new = new_lib
        self.runtime = runtime

        self.phase = "NORMAL"
        self._lock = threading.RLock()

        # New-library intake hold ("新库停收 3 秒")
        self._hold_until = 0.0

        # Drain bookkeeping
        self._drain_cursor_checkout = None
        self._drain_cursor_seq = None
        self.last_drain_at = None
        self.drain_runs = 0

        # Event log for the web page
        self.events: deque = deque(maxlen=300)
        self._log("系统启动：旧库为权威库，新库容器已停机待命")

    # ------------------------------------------------------------------ log
    def _log(self, message: str, level: str = "info"):
        self.events.appendleft({"ts": _ts(), "level": level, "message": message})

    # ------------------------------------------------------------- helpers
    def _hold_active(self) -> bool:
        return time.monotonic() < self._hold_until

    def hold_remaining_ms(self) -> int:
        return max(0, int((self._hold_until - time.monotonic()) * 1000))

    def _authoritative(self):
        """The library that must durably accept a write right now."""
        return self.old if self.phase != "SWITCHED" else self.new

    # ------------------------------------------------- instrument-facing API
    def checkout(self, fixture_id: str, instrument_id: str) -> dict:
        with self._lock:
            lib = self._authoritative()
            try:
                out = lib.create_checkout(fixture_id, instrument_id)
            except LibraryStopped:
                # New library container briefly unavailable -> ask instrument to retry
                raise Conflict("目标库暂不可用，请重试")
            self._log(
                f"仪器 {instrument_id} 领用夹具 {fixture_id}，领用号 {out['checkout_no']}"
            )
            return out

    def record_reading(self, checkout_no: str, seq: int, pressure: float) -> dict:
        with self._lock:
            # 新库停收 3 秒期间，旧库（当前权威库）仍然 durable 确认，
            # 仪器的「下次采样前收到确认」不受任何影响；这些读数会在新库
            # 恢复接收后由 drain 任务追平。
            lib = self._authoritative()
            out = lib.insert_reading(checkout_no, seq, pressure)
            tag = "重复确认" if out.get("duplicate") else "已确认"
            held = "（新库停收，待恢复后同步）" if (
                self.phase == "SWITCHING" and self._hold_active()
            ) else ""
            self._log(
                f"读数{tag}：{checkout_no} seq={seq} pressure={pressure} kPa "
                f"-> {lib.name}库{held}",
                level="debug",
            )
            return out

    def return_checkout(self, checkout_no: str) -> dict:
        with self._lock:
            lib = self._authoritative()
            out = lib.return_checkout(checkout_no)
            self._log(f"领用单 {checkout_no} 已归还，该号后续上报将被拒绝")
            return out

    # ------------------------------------------------------- operator API
    def start_switch(self) -> dict:
        with self._lock:
            if self.phase == "SWITCHED":
                raise Conflict("换库已完成，无需再次启动")
            if self.phase == "SWITCHING":
                raise Conflict("换库已在进行中")

            self._log("开始换库：启动新库容器并迁移全量数据…")
            self.runtime.start("new")
            # Wait until the new database accepts connections.
            self._wait_new_ready()
            self.phase = "SWITCHING"
            self._drain_once()
            self._log(
                f"进入换库中：新库已接收基线数据（读数 {self.new.count_readings()} 条），"
                "开始持续同步"
            )
            return self.status()

    def hold_new_library(self) -> dict:
        with self._lock:
            if self.phase != "SWITCHING":
                raise Conflict("仅在换库中可以让新库停收")
            self._hold_until = time.monotonic() + HOLD_SECONDS
            self._log(f"值班员操作：新库停收 {HOLD_SECONDS:.0f} 秒，旧库继续确认读数", "warn")
            threading.Thread(target=self._hold_release_timer, daemon=True).start()
            return self.status()

    def _hold_release_timer(self):
        time.sleep(HOLD_SECONDS + 0.05)
        with self._lock:
            if not self._hold_active():
                self._log("新库恢复接收，开始追平停收期间的读数")
                self._drain_once()

    def confirm_switch(self) -> dict:
        with self._lock:
            if self.phase != "SWITCHING":
                raise Conflict("仅在换库中可以确认换库")
            if self._hold_active():
                raise Conflict("新库仍在停收窗口内，请等待恢复接收")
            self._drain_once()
            old_n, new_n = self.old.count_readings(), self.new.count_readings()
            if old_n != new_n:
                raise Conflict(f"两库读数不一致（旧 {old_n} / 新 {new_n}），暂不能确认")
            if not self._verify_row_identical():
                raise Conflict("两库读数明细不一致，暂不能确认")
            # Migrate the checkout-number sequence so numbers stay unique.
            self.new.set_meta_seq(self.old.get_meta_seq())

            self.phase = "SWITCHED"
            self.runtime.stop("old")
            self._log(
                f"换库完成：新库成为权威库（读数 {new_n} 条，一条不缺一条不重），"
                "旧库容器已停止；原领用号可在新库续报/归还",
                "ok",
            )
            return self.status()

    def abort_switch(self) -> dict:
        with self._lock:
            if self.phase != "SWITCHING":
                raise Conflict("当前没有进行中的换库")
            self.phase = "NORMAL"
            self._hold_until = 0.0
            self.runtime.stop("new")
            self._log("已撤销换库：新库停机，继续使用旧库", "warn")
            return self.status()

    # ------------------------------------------------------------- drain
    def _wait_new_ready(self, timeout: float = 30.0):
        deadline = time.monotonic() + timeout
        last_err = None
        while time.monotonic() < deadline:
            try:
                self.new.init_schema()
                _ = self.new.count_readings()
                return
            except Exception as exc:  # container still starting
                last_err = exc
                time.sleep(0.25)
        raise RuntimeError(f"新库在 {timeout}s 内未就绪：{last_err}")

    def _drain_once(self) -> int:
        """Copy everything missing in the new library from the old one."""
        if self.phase == "NORMAL":
            return 0
        moved = 0
        dump = self.old.dump_all()
        for row in dump["checkouts"]:
            self.new.merge_checkout(row)
        for row in dump["readings"]:
            before = self.new.count_readings()
            self.new.merge_reading(row)
            moved += self.new.count_readings() - before
        if dump["seq"]:
            self.new.set_meta_seq(dump["seq"])
        self.last_drain_at = _ts()
        self.drain_runs += 1
        return moved

    def drain_loop(self, stop_event: threading.Event):
        """Background catch-up: keeps the new library continuously in sync."""
        while not stop_event.wait(0.1):
            with self._lock:
                if self.phase != "SWITCHING":
                    continue
                if self._hold_active():
                    continue  # 新库停收期间不写入；恢复后立即追平
                try:
                    self._drain_once()
                except Exception as exc:
                    self._log(f"同步任务重试中：{exc}", "warn")

    def _verify_row_identical(self) -> bool:
        # Key on the natural unique key (checkout_no, seq); pressure is
        # allowed to repeat across different samples.
        old_rows = {
            (r[0], r[1]): round(float(r[2]), 3)
            for r in self.old.dump_all()["readings"]
        }
        new_rows = {
            (r[0], r[1]): round(float(r[2]), 3)
            for r in self.new.dump_all()["readings"]
        }
        return old_rows == new_rows

    # ------------------------------------------------------------- views
    def query_checkout(self, checkout_no: str) -> dict:
        with self._lock:
            lib = self._authoritative()
            checkout = lib.get_checkout(checkout_no)
            readings = lib.list_readings(checkout_no)
            seqs = [r["seq"] for r in readings]
            return {
                "checkout": checkout,
                "readings": readings,
                "summary": {
                    "count": len(readings),
                    "unique_seq": len(set(seqs)) == len(seqs),
                    "seq_contiguous": seqs == list(range(1, len(seqs) + 1)),
                },
            }

    def status(self) -> dict:
        with self._lock:
            def safe_count(lib):
                try:
                    return lib.count_readings()
                except Exception:
                    return None

            return {
                "phase": self.phase,
                "hold_active": self._hold_active(),
                "hold_remaining_ms": self.hold_remaining_ms(),
                "old_library": {
                    "name": self.old.name,
                    "running": self.runtime.is_running("old"),
                    "readings": safe_count(self.old),
                    "checkouts": (
                        len(self.old.list_checkouts())
                        if self.runtime.is_running("old")
                        else None
                    ),
                },
                "new_library": {
                    "name": self.new.name,
                    "running": self.runtime.is_running("new"),
                    "readings": safe_count(self.new),
                    "checkouts": (
                        len(self.new.list_checkouts())
                        if self.runtime.is_running("new")
                        else None
                    ),
                },
                "drain": {"runs": self.drain_runs, "last_at": self.last_drain_at},
                "events": list(self.events)[:80],
            }
