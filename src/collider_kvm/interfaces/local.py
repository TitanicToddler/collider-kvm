"""Private same-user Unix socket transport, one bounded request per connection."""

import asyncio
import json
import os
import socket
import stat
from pathlib import Path
from typing import Any

from collider_kvm.agent.planning import json_object
from collider_kvm.control import ControlError
from collider_kvm.runtime.job import Command, JobService

MAX_REPLY = 4_194_304
MAX_CLIENTS = 8


def private_directory(path: Path) -> None:
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise ControlError("socket parent must be an owned private directory (0700)")


def endpoint(path: Path) -> None:
    private_directory(path.parent)
    info = path.lstat()
    if (
        not stat.S_ISSOCK(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o600
    ):
        raise ControlError("socket must be owned and private (0600)")


async def call(path: Path, command: Command) -> dict[str, Any]:
    endpoint(path)
    reader, writer = await asyncio.open_unix_connection(str(path), limit=MAX_REPLY + 1)
    try:
        writer.write(command.model_dump_json().encode() + b"\n")
        await writer.drain()
        raw = await asyncio.wait_for(reader.readline(), 45.0)
        if not raw.endswith(b"\n"):
            raise ControlError("incomplete host reply")
        return json_object(raw, limit=MAX_REPLY)
    finally:
        writer.close()
        await writer.wait_closed()


class LocalServer:
    def __init__(self, service: JobService, path: Path) -> None:
        self.service, self.path = service, path
        self.server: asyncio.Server | None = None
        self.clients: set[asyncio.Task[None]] = set()
        self._identity: tuple[int, int] | None = None

    async def start(self) -> None:
        private_directory(self.path.parent)
        if os.path.lexists(self.path):
            raise ControlError("refusing to replace an existing socket/path")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(
                str(self.path)
            )  # Atomic no-replace; asyncio's path form unlinks.
            os.chmod(self.path, 0o600)
            listener.setblocking(False)
            self.server = await asyncio.start_unix_server(
                self._accept, sock=listener, limit=65_537
            )
        except BaseException:
            listener.close()
            raise
        info = self.path.lstat()
        self._identity = info.st_dev, info.st_ino

    def _accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        if len(self.clients) >= MAX_CLIENTS:
            writer.close()
            return
        task = asyncio.create_task(self._serve(reader, writer))
        self.clients.add(task)
        task.add_done_callback(self.clients.discard)
        task.add_done_callback(
            lambda done: None if done.cancelled() else done.exception()
        )

    async def _abandon(
        self, command: Command, work: asyncio.Task[dict[str, object]]
    ) -> None:
        # Background run intentionally survives its caller. An in-flight manual
        # input/reconciliation loses its epoch before cancellation reaches I/O.
        if command.method in {"action", "observe", "resume"}:
            await self.service.abandon(work)
        await asyncio.gather(work, return_exceptions=True)

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        work: asyncio.Task[dict[str, object]] | None = None
        lost: asyncio.Task[bytes] | None = None
        command: Command | None = None
        try:
            raw = await asyncio.wait_for(reader.readline(), 5.0)
            if not raw.endswith(b"\n"):
                raise ValueError("unterminated request")
            command = Command.model_validate_json(json.dumps(json_object(raw)))
            work = asyncio.create_task(self.service.command(command))
            lost = asyncio.create_task(reader.read(1))
            done, _ = await asyncio.wait(
                (work, lost), return_when=asyncio.FIRST_COMPLETED
            )
            if work not in done:
                await self._abandon(command, work)
                return
            result = work.result()
            encoded = json.dumps(result, separators=(",", ":")).encode()
            if len(encoded) > MAX_REPLY - 1:
                raise ControlError("host result is too large")
            writer.write(encoded + b"\n")
            await asyncio.wait_for(writer.drain(), 5.0)
        except asyncio.CancelledError:
            if work is not None and command is not None:
                await self._abandon(command, work)
            raise
        except Exception:
            if work is not None and not work.done() and command is not None:
                await self._abandon(command, work)
            writer.write(b'{"code":"invalid_or_unavailable_request"}\n')
            try:
                await asyncio.wait_for(writer.drain(), 1.0)
            except (ConnectionError, TimeoutError):
                pass
        finally:
            if lost is not None:
                lost.cancel()
                await asyncio.gather(lost, return_exceptions=True)
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass

    async def close(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
        for task in tuple(self.clients):
            task.cancel()
        await asyncio.gather(*self.clients, return_exceptions=True)
        if self._identity is not None and os.path.lexists(self.path):
            info = self.path.lstat()
            if (info.st_dev, info.st_ino) == self._identity:
                self.path.unlink()
