from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any


SCHEMA_VERSION = 1
DEFAULT_SOCKET_PATH = "/run/astrex-astrbot/bridge.sock"
MAX_FRAME_BYTES = 16 * 1024

logger = logging.getLogger(__name__)


class Ros2StatusError(RuntimeError):
    """Raised when the private lifecycle socket cannot be started safely."""


class Ros2StatusServer:
    """Publish bounded A.E.B. lifecycle frames on a private Unix socket."""

    def __init__(
        self,
        socket_path: str | Path,
        plugin_instance_id: str,
        status_provider: Callable[[], dict[str, Any]],
        *,
        interval_sec: float = 1.0,
        hello_timeout_sec: float = 5.0,
        write_timeout_sec: float = 1.0,
    ) -> None:
        self.socket_path = Path(socket_path)
        self.lock_path = Path(f"{self.socket_path}.server.lock")
        self.plugin_instance_id = plugin_instance_id
        self.status_provider = status_provider
        self.interval_sec = interval_sec
        self.hello_timeout_sec = hello_timeout_sec
        self.write_timeout_sec = write_timeout_sec

        self._server: asyncio.AbstractServer | None = None
        self._lock_fd: int | None = None
        self._socket_identity: tuple[int, int] | None = None
        self._client_writer: asyncio.StreamWriter | None = None
        self._client_tasks: set[asyncio.Task[None]] = set()
        self._client_guard = asyncio.Lock()
        self._writer_guard = asyncio.Lock()
        self._closing = False
        self._seq = 0
        self.epoch = time.time_ns()

    @property
    def is_running(self) -> bool:
        return self._server is not None and not self._closing

    async def start(self) -> None:
        if self.is_running:
            return
        if os.name != "posix":
            raise Ros2StatusError("the ROS 2 lifecycle bridge requires a Unix host")
        if self.interval_sec <= 0 or self.write_timeout_sec <= 0:
            raise Ros2StatusError("status timing values must be positive")

        self.socket_path.parent.mkdir(mode=0o770, parents=True, exist_ok=True)
        parent = self.socket_path.parent.lstat()
        if (not stat.S_ISDIR(parent.st_mode) or self.socket_path.parent.is_symlink()
                or parent.st_uid != os.getuid() or parent.st_mode & 0o002):
            raise Ros2StatusError("lifecycle socket requires an owned, non-world-writable directory")
        self._acquire_lock()
        try:
            self._remove_owned_stale_socket()
            self._closing = False
            self._server = await asyncio.start_unix_server(
                self._handle_client,
                path=str(self.socket_path),
                limit=MAX_FRAME_BYTES + 1,
            )
            socket_stat = self.socket_path.stat()
            self._socket_identity = (socket_stat.st_dev, socket_stat.st_ino)
            os.chmod(self.socket_path, 0o660)
        except BaseException:
            await self._cleanup_start_failure()
            raise

    async def close(self) -> None:
        if self._server is None and self._lock_fd is None:
            return
        self._closing = True

        server = self._server
        self._server = None
        if server is not None:
            server.close()

        writer = self._client_writer
        if writer is not None:
            async with self._writer_guard:
                try:
                    await self._write_frame_unlocked(
                        writer, self._frame("stopping")
                    )
                except (ConnectionError, TimeoutError, OSError):
                    pass
                writer.close()
                try:
                    await asyncio.wait_for(
                        writer.wait_closed(), timeout=self.write_timeout_sec
                    )
                except (ConnectionError, TimeoutError, OSError):
                    pass

        if server is not None:
            await server.wait_closed()

        tasks = [task for task in self._client_tasks if task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._client_tasks.clear()
        self._client_writer = None

        self._remove_socket_if_owned()
        self._release_lock()

    def _acquire_lock(self) -> None:
        import fcntl

        lock_fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            lock_stat = os.fstat(lock_fd)
            if not stat.S_ISREG(lock_stat.st_mode) or lock_stat.st_uid != os.getuid():
                raise Ros2StatusError("invalid lifecycle lock owner/type")
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, Ros2StatusError) as exc:
            os.close(lock_fd)
            raise Ros2StatusError(
                f"another A.E.B. status server owns {self.socket_path}"
            ) from exc
        self._lock_fd = lock_fd

    def _release_lock(self) -> None:
        if self._lock_fd is None:
            return
        try:
            import fcntl

            fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(self._lock_fd)
            self._lock_fd = None

    def _remove_owned_stale_socket(self) -> None:
        try:
            current = self.socket_path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(current.st_mode) or current.st_uid != os.getuid():
            raise Ros2StatusError(
                f"refusing to replace non-socket path {self.socket_path}"
            )
        self.socket_path.unlink()

    def _remove_socket_if_owned(self) -> None:
        if self._socket_identity is None:
            return
        try:
            current = self.socket_path.lstat()
        except FileNotFoundError:
            self._socket_identity = None
            return
        if (current.st_dev, current.st_ino) == self._socket_identity:
            self.socket_path.unlink()
        self._socket_identity = None

    async def _cleanup_start_failure(self) -> None:
        server = self._server
        self._server = None
        if server is not None:
            server.close()
            await server.wait_closed()
        # A failed bind never grants ownership of a path created by another process.
        self._remove_socket_if_owned()
        self._release_lock()

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._client_tasks.add(task)
        accepted = False
        try:
            async with self._client_guard:
                if self._client_writer is not None:
                    await self._write_frame(
                        writer,
                        {
                            "schema_version": SCHEMA_VERSION,
                            "kind": "error",
                            "error": "status client already connected",
                        },
                    )
                    return
                self._client_writer = writer
                accepted = True

            hello = await asyncio.wait_for(
                self._read_frame(reader), timeout=self.hello_timeout_sec
            )
            if hello != {
                "schema_version": SCHEMA_VERSION,
                "kind": "hello",
                "client": "astrbot_ros2_facade",
            }:
                await self._write_frame(
                    writer,
                    {
                        "schema_version": SCHEMA_VERSION,
                        "kind": "error",
                        "error": "invalid hello frame",
                    },
                )
                return

            while not self._closing:
                try:
                    snapshot = self.status_provider()
                except Exception:
                    logger.exception("A.E.B. ROS 2 status provider failed")
                    snapshot = {"phase": "failed"}
                await self._write_frame(writer, self._frame("status", snapshot))
                await asyncio.sleep(self.interval_sec)
        except asyncio.CancelledError:
            raise
        except (asyncio.IncompleteReadError, ConnectionError, TimeoutError, OSError):
            pass
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            logger.warning("Rejected invalid ROS 2 status client frame: %s", exc)
        finally:
            if accepted and self._client_writer is writer:
                self._client_writer = None
            async with self._writer_guard:
                writer.close()
                try:
                    await asyncio.wait_for(
                        writer.wait_closed(), timeout=self.write_timeout_sec
                    )
                except (ConnectionError, TimeoutError, OSError):
                    pass
            if task is not None:
                self._client_tasks.discard(task)

    async def _read_frame(self, reader: asyncio.StreamReader) -> dict[str, Any]:
        raw = await reader.readline()
        if not raw:
            raise asyncio.IncompleteReadError(raw, 1)
        if len(raw) > MAX_FRAME_BYTES or not raw.endswith(b"\n"):
            raise ValueError("status frame exceeds the limit")
        decoded = json.loads(raw)
        if not isinstance(decoded, dict):
            raise ValueError("status frame must be a JSON object")
        return decoded

    async def _write_frame(
        self, writer: asyncio.StreamWriter, payload: dict[str, Any]
    ) -> None:
        async with self._writer_guard:
            await self._write_frame_unlocked(writer, payload)

    async def _write_frame_unlocked(
        self, writer: asyncio.StreamWriter, payload: dict[str, Any]
    ) -> None:
        encoded = json.dumps(
            payload, ensure_ascii=True, separators=(",", ":")
        ).encode("utf-8") + b"\n"
        if len(encoded) > MAX_FRAME_BYTES:
            raise ValueError("generated status frame exceeds the limit")
        writer.write(encoded)
        await asyncio.wait_for(writer.drain(), timeout=self.write_timeout_sec)

    def _frame(
        self, kind: str, snapshot: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        self._seq += 1
        frame: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "kind": kind,
            "plugin_instance_id": self.plugin_instance_id,
            "seq": self._seq,
            "epoch": self.epoch,
            "pid": os.getpid(),
            "alive": kind != "stopping",
            "heartbeat_at": time.time(),
        }
        if snapshot:
            frame.update(snapshot)
        return frame
