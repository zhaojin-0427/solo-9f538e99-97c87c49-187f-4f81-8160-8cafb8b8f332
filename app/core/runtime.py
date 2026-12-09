"""Control of the library containers.

* :class:`DockerRuntime` talks to the Docker engine through the mounted
  socket and starts/stops the independent library containers
  (``sealtest-db-old`` / ``sealtest-db-new``).
* :class:`LocalRuntime` is the dependency-free equivalent used by the
  verification harness: the two "containers" are two isolated storage
  objects backed by two independent files (the local analogue of the two
  independent data volumes).
"""
from __future__ import annotations

import os
import threading


class LocalRuntime:
    """In-process stand-in for two independent containers + data volumes."""

    def __init__(self, libraries: dict):
        self._libs = libraries
        self._running = {"old": True, "new": False}
        self._lock = threading.RLock()

    def start(self, name: str):
        with self._lock:
            lib = self._libs[name]
            if self._running[name]:
                return
            lib.start()
            self._running[name] = True

    def stop(self, name: str):
        with self._lock:
            lib = self._libs[name]
            if not self._running[name]:
                return
            lib.stop()
            self._running[name] = False

    def is_running(self, name: str) -> bool:
        with self._lock:
            return self._running[name]


class DockerRuntime:
    def __init__(self):
        import docker

        self._client = docker.from_env()
        self._names = {
            "old": os.environ.get("DB_OLD_CONTAINER", "sealtest-db-old"),
            "new": os.environ.get("DB_NEW_CONTAINER", "sealtest-db-new"),
        }

    def _get(self, name: str):
        return self._client.containers.get(self._names[name])

    def start(self, name: str):
        container = self._get(name)
        if container.status != "running":
            container.start()

    def stop(self, name: str):
        container = self._get(name)
        if container.status == "running":
            container.stop(timeout=10)

    def is_running(self, name: str) -> bool:
        container = self._get(name)
        container.reload()
        return container.status == "running"


def build_runtime(libraries: dict | None = None):
    if os.environ.get("STORAGE_DRIVER", "postgres") == "sqlite":
        return LocalRuntime(libraries)
    return DockerRuntime()
