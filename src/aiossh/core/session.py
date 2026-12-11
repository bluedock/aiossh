"""
Session Module - v2.1 (v1.1.0)

Provides FastSSHSession with comprehensive error handling, concurrent command
execution, file transfer with space checks, streaming support with timeout,
and better resource management.
"""

from __future__ import annotations

import asyncio
import socket
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Self

import asyncssh
from asyncssh import SSHClientConnection, SSHCompletedProcess

from ..exceptions import (
    AIOSSHCommandError,
    AIOSSHCommandTimeoutError,
    AIOSSHConnectionError,
    AIOSSHConnectionRefusedError,
    AIOSSHConnectionTimeoutError,
    AIOSSHFileDiskFullError,
    AIOSSHFileDownloadError,
    AIOSSHFileTransferNotFoundError,
    AIOSSHFileUploadError,
    AIOSSHHostKeyVerificationError,
    AIOSSHInvalidCredentialsError,
    AIOSSHSessionExpiredError,
)
from ..security import AuditLogger, SecurityConfig
from ..security.validators import InputValidator


@dataclass(frozen=True)
class SSHConfig:
    """Immutable SSH connection configuration."""

    host: str
    username: str
    port: int = 22
    password: str | None = None
    private_key_path: str | None = None
    timeout: int = 30
    keepalive_interval: int = 30
    security: SecurityConfig = field(default_factory=SecurityConfig)
    compression: bool = True
    # host_key_callback must be a value accepted by asyncssh's `known_hosts`
    # parameter: a path to a known_hosts file, an SSHKnownHosts object, bytes,
    # or None.  A plain Python callable returning bool is NOT accepted by
    # asyncssh >= 2.x (it causes "'bool' object is not iterable").  Pass None
    # (the default) to disable host-key checking, or supply a proper asyncssh-
    # compatible known_hosts source.  For custom validation logic, subclass
    # asyncssh.SSHClient and override validate_host_public_key().
    host_key_callback: object | None = None
    # proxy: for jump-host / tunnel support pass an existing
    # asyncssh.SSHClientConnection.  asyncssh has no `proxy` string parameter;
    # string values stored here are ignored.  Use SSHTunnelManager for jump
    # hosts when you need to create the tunnel connection first.
    proxy: object | None = None

    def validate(self) -> None:
        InputValidator.validate_host(self.host)
        InputValidator.validate_port(self.port)
        InputValidator.validate_username(self.username)
        if self.password is not None:
            InputValidator.validate_password(self.password)
        if self.private_key_path is not None:
            InputValidator.validate_path(self.private_key_path)


class FastSSHSession:
    """High-performance async SSH session with improved streaming and safety."""

    def __init__(self, config: SSHConfig) -> None:
        config.validate()
        self.config = config
        self._connection: SSHClientConnection | None = None
        self._created_at: datetime | None = None
        self._last_used: datetime | None = None
        self._closed: bool = False
        self._command_semaphore = asyncio.Semaphore(10)
        self._audit = AuditLogger()
        self._lock = asyncio.Lock()

        self._stats: dict[str, int] = {
            "commands_executed": 0,
            "bytes_transferred": 0,
            "errors": 0,
            "reconnects": 0,
        }

    @property
    def is_connected(self) -> bool:
        if self._closed:
            return False
        if self._connection is None:
            return False
        return not self._connection.is_closed()

    @property
    def connection(self) -> SSHClientConnection | None:
        """Underlying asyncssh connection (for advanced tunneling use)."""
        return self._connection

    @property
    def host(self) -> str:
        return self.config.host

    @property
    def stats(self) -> dict[str, object]:
        uptime = 0.0
        if self._created_at is not None:
            uptime = (datetime.now(UTC) - self._created_at).total_seconds()
        return {
            **self._stats,
            "connected": self.is_connected,
            "uptime_seconds": round(uptime, 1),
            "host": self.config.host,
            "username": self.config.username,
        }

    async def __aenter__(self) -> Self:
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.close()

    async def connect(self) -> None:
        async with self._lock:
            if self.is_connected:
                return
            if self._closed:
                raise AIOSSHSessionExpiredError(
                    "Session has been permanently closed", code="SESSION_CLOSED"
                )

            try:
                # ── Build connect kwargs compatible with asyncssh >= 2.14 ─────
                connect_kwargs: dict[str, object] = {
                    "host": self.config.host,
                    "port": self.config.port,
                    "username": self.config.username,
                    "password": self.config.password,
                    "client_keys": [self.config.private_key_path] if self.config.private_key_path else None,

                    # BUG FIX: asyncssh >= 2.14 renamed the parameter from
                    # `compression` (bool) to `compression_algs` (list|None).
                    # Passing the old name raises TypeError.
                    "compression_algs": (
                        ["zlib@openssh.com", "zlib", "none"]
                        if self.config.compression
                        else None
                    ),

                    # BUG FIX: asyncssh's `known_hosts` does NOT accept a plain
                    # Python callable that returns bool.  Passing one (or True)
                    # causes "'bool' object is not iterable" because asyncssh
                    # tries to load the value as a known-hosts source.
                    # `None` is the correct way to tell asyncssh to skip host-key
                    # verification entirely (equivalent to the old always-return-
                    # True handler).  If the caller supplied a real asyncssh-
                    # compatible known_hosts value it is forwarded as-is.
                    "known_hosts": (
                        self.config.host_key_callback
                        if self.config.host_key_callback is not None
                        else None
                    ),

                    # keepalive_interval is valid in asyncssh >= 2.x.
                    "keepalive_interval": self.config.keepalive_interval,

                    "encryption_algs": list(self.config.security.allowed_ciphers),
                    "kex_algs": list(self.config.security.allowed_kex_algorithms),
                    "mac_algs": list(self.config.security.allowed_macs),
                }

                # BUG FIX: asyncssh has no `proxy` parameter.  For jump-host /
                # tunnel support asyncssh uses a `tunnel` parameter that must
                # receive an existing SSHClientConnection, not a string.
                # If the caller stored an SSHClientConnection in config.proxy,
                # forward it as `tunnel`.  String values (legacy ProxyCommand
                # strings) are silently ignored here — use SSHTunnelManager
                # for jump-host support instead.
                if self.config.proxy is not None and isinstance(
                    self.config.proxy, SSHClientConnection
                ):
                    connect_kwargs["tunnel"] = self.config.proxy

                # BUG FIX: `connect_timeout` is not a recognised keyword in all
                # asyncssh versions.  We already wrap the call in
                # asyncio.wait_for() below, which gives us the same guarantee.
                # Keeping both caused "unexpected keyword argument" errors on some
                # builds.  The outer wait_for timeout is the authoritative one.

                self._connection = await asyncio.wait_for(
                    asyncssh.connect(**connect_kwargs),  # type: ignore[arg-type]
                    timeout=self.config.timeout,
                )
                self._created_at = datetime.now(UTC)
                self._last_used = datetime.now(UTC)

                await self._audit.log(
                    "session_connect",
                    {"host": self.config.host, "username": self.config.username, "port": self.config.port},
                )
            except TimeoutError as e:
                raise AIOSSHConnectionTimeoutError(
                    f"Connection timed out after {self.config.timeout}s",
                    code="TIMEOUT", details={"host": self.config.host}, cause=e
                ) from e
            except asyncssh.DisconnectError as e:
                raise AIOSSHConnectionRefusedError(
                    f"Server refused connection: {e}", code="DISCONNECTED",
                    details={"host": self.config.host}, cause=e
                ) from e
            except asyncssh.PermissionDenied as e:
                raise AIOSSHInvalidCredentialsError(
                    f"Authentication failed: {e}", code="AUTH_FAILED",
                    details={"host": self.config.host}, cause=e
                ) from e
            except asyncssh.HostKeyNotVerifiable as e:
                raise AIOSSHHostKeyVerificationError(
                    f"Host key not verifiable: {e}", code="HOST_KEY",
                    details={"host": self.config.host}, cause=e
                ) from e
            except socket.gaierror as e:
                raise AIOSSHConnectionError(
                    f"DNS resolution failed: {e}", code="DNS_ERROR",
                    details={"host": self.config.host}, cause=e
                ) from e
            except Exception as e:
                if isinstance(e, AIOSSHConnectionError):
                    raise
                raise AIOSSHConnectionError(
                    f"Connection failed: {e}", code="CONNECTION_ERROR",
                    details={"host": self.config.host}, cause=e
                ) from e

    @staticmethod
    def _default_host_key_handler(host: str, port: int, key: object) -> bool:
        """Legacy helper — kept for backward compatibility but no longer passed
        to asyncssh internally.

        asyncssh >= 2.x does not accept a plain bool-returning callable as
        ``known_hosts``; passing one raises "'bool' object is not iterable".
        The default behaviour (accept all host keys without checking) is now
        achieved by passing ``known_hosts=None`` to asyncssh.connect().

        In production, supply a proper asyncssh-compatible ``known_hosts``
        value in ``SSHConfig.host_key_callback`` (e.g. a path to a known_hosts
        file) or subclass ``asyncssh.SSHClient`` and override
        ``validate_host_public_key()`` to prevent MITM attacks.
        """
        return True

    async def execute(
        self,
        command: str,
        *,
        timeout: int = 30,
        sudo: bool = False,
        allow_dangerous: bool = False,
    ) -> dict[str, object]:
        if not self.is_connected:
            raise AIOSSHSessionExpiredError(
                "Cannot execute command: session not connected", code="SESSION_NOT_CONNECTED"
            )

        InputValidator.validate_command(command, allow_dangerous=allow_dangerous)

        if sudo:
            command = f"sudo -n {command}"

        async with self._command_semaphore:
            try:
                start_time = time.monotonic()
                result: SSHCompletedProcess = await asyncio.wait_for(
                    self._connection.run(command, check=False), timeout=timeout  # type: ignore[union-attr]
                )
                execution_time = time.monotonic() - start_time
                self._last_used = datetime.now(UTC)
                self._stats["commands_executed"] += 1

                exit_code: int | None = None
                try:
                    if result.exit_status is not None:
                        exit_code = int(result.exit_status)
                    elif hasattr(result, "returncode") and result.returncode is not None:
                        exit_code = int(result.returncode)
                except (TypeError, ValueError):
                    exit_code = None

                return {
                    "command": command,
                    "stdout": result.stdout,
                    "stderr": result.stderr,
                    "exit_code": exit_code,
                    "success": exit_code == 0 if exit_code is not None else False,
                    "execution_time": round(execution_time, 6),
                    "truncated": getattr(result, "stdout_was_truncated", False) or getattr(result, "stderr_was_truncated", False),
                }
            except TimeoutError as e:
                self._stats["errors"] += 1
                raise AIOSSHCommandTimeoutError(
                    f"Command timed out after {timeout}s", code="CMD_TIMEOUT",
                    command=command[:200], cause=e
                ) from e
            except Exception as e:
                self._stats["errors"] += 1
                if isinstance(e, AIOSSHCommandError):
                    raise
                raise AIOSSHCommandError(
                    f"Command execution failed: {e}", code="CMD_ERROR",
                    command=command[:200], cause=e
                ) from e

    async def execute_batch(
        self, commands: list[str], *, parallel: bool = True, max_concurrent: int = 5, **kwargs
    ) -> list[dict[str, object]]:
        if not commands:
            return []
        if parallel:
            semaphore = asyncio.Semaphore(max_concurrent)
            async def _bounded_execute(cmd: str) -> dict[str, object]:
                async with semaphore:
                    try:
                        return await self.execute(cmd, **kwargs)
                    except Exception as e:
                        return {"command": cmd, "error": str(e), "success": False, "exit_code": -1}
            async with asyncio.TaskGroup() as tg:
                tasks = [tg.create_task(_bounded_execute(cmd)) for cmd in commands]
            return [t.result() for t in tasks]
        else:
            results = []
            for cmd in commands:
                try:
                    results.append(await self.execute(cmd, **kwargs))
                except Exception as e:
                    results.append({"command": cmd, "error": str(e), "success": False, "exit_code": -1})
            return results

    async def upload_file(
        self, local_path: str, remote_path: str, *, check_disk_space: bool = True
    ) -> dict[str, object]:
        if not self.is_connected:
            raise AIOSSHSessionExpiredError("Cannot upload: session not connected", code="SESSION_NOT_CONNECTED")

        local_path = InputValidator.validate_path(local_path)
        remote_path = InputValidator.validate_path(remote_path)

        local_file = Path(local_path).expanduser()
        if not local_file.exists() or not local_file.is_file():
            raise AIOSSHFileTransferNotFoundError(f"Local file not found or not regular: {local_path}", code="LOCAL_NOT_FOUND")

        file_size = local_file.stat().st_size
        start_time = time.monotonic()

        try:
            async with self._connection.start_sftp_client() as sftp:  # type: ignore[union-attr]
                if check_disk_space:
                    try:
                        # Use string-based parent extraction instead of
                        # Path(remote_path).parent.  On Windows, pathlib
                        # converts ``/`` to ``\\``, which corrupts remote
                        # Unix paths when the resulting string is sent to
                        # the remote SFTP server.
                        remote_dir = remote_path.rsplit("/", 1)[0] if "/" in remote_path else "."
                        vfs = await sftp.statvfs(remote_dir)
                        available = vfs.bfree * vfs.frsize
                        if available < file_size:
                            raise AIOSSHFileDiskFullError(
                                "Insufficient remote disk space", code="DISK_FULL",
                                details={"needed": file_size, "available": available}
                            )
                    except AIOSSHFileDiskFullError:
                        raise
                    except Exception:
                        pass  # proceed if check fails
                await sftp.put(str(local_file), remote_path)
        except asyncssh.SFTPError as e:
            raise AIOSSHFileUploadError(f"SFTP upload failed: {e}", code="SFTP_ERROR", cause=e) from e
        except AIOSSHFileDiskFullError:
            raise
        except Exception as e:
            if isinstance(e, AIOSSHFileUploadError):
                raise
            raise AIOSSHFileUploadError(f"Upload failed: {e}", code="UPLOAD_ERROR", cause=e) from e

        elapsed = time.monotonic() - start_time
        self._stats["bytes_transferred"] += file_size
        return {
            "success": True, "local_path": str(local_file), "remote_path": remote_path,
            "file_size": file_size, "transfer_time": round(elapsed, 3),
            "speed_mbps": round((file_size / 1_000_000) / elapsed, 3) if elapsed > 0 else 0.0,
        }

    async def download_file(
        self, remote_path: str, local_path: str, *, resume: bool = False
    ) -> dict[str, object]:
        if not self.is_connected:
            raise AIOSSHSessionExpiredError("Cannot download: session not connected", code="SESSION_NOT_CONNECTED")

        remote_path = InputValidator.validate_path(remote_path)
        local_path = InputValidator.validate_path(local_path)

        local_file = Path(local_path).expanduser()
        local_file.parent.mkdir(parents=True, exist_ok=True)

        try:
            async with self._connection.start_sftp_client() as sftp:  # type: ignore[union-attr]
                try:
                    stat = await sftp.stat(remote_path)
                    remote_size = stat.size or 0
                except asyncssh.SFTPError as e:
                    raise AIOSSHFileTransferNotFoundError(f"Remote file not found: {remote_path}", code="REMOTE_NOT_FOUND", cause=e) from e

                offset = 0
                if resume and local_file.exists():
                    offset = local_file.stat().st_size
                    if offset >= remote_size:
                        return {"success": True, "message": "File already fully downloaded", "file_size": remote_size}

                start_time = time.monotonic()
                if offset > 0:
                    # asyncssh's SFTPClient.get() has no resume/offset support, so
                    # resume manually: open the remote file, seek past what we
                    # already have locally, and append the rest.
                    chunk_size = 1024 * 1024
                    async with sftp.open(remote_path, "rb") as remote_file:
                        await remote_file.seek(offset)
                        with open(local_file, "ab") as local_f:
                            while True:
                                chunk = await remote_file.read(chunk_size)
                                if not chunk:
                                    break
                                local_f.write(chunk if isinstance(chunk, bytes) else chunk.encode())
                else:
                    await sftp.get(remote_path, str(local_file))
                elapsed = time.monotonic() - start_time
                self._stats["bytes_transferred"] += remote_size
                return {
                    "success": True, "remote_path": remote_path, "local_path": str(local_file),
                    "file_size": remote_size, "transfer_time": round(elapsed, 3),
                    "speed_mbps": round((remote_size / 1_000_000) / elapsed, 3) if elapsed > 0 else 0.0,
                    "resumed": offset > 0,
                }
        except AIOSSHFileTransferNotFoundError:
            raise
        except asyncssh.SFTPError as e:
            raise AIOSSHFileDownloadError(f"SFTP download failed: {e}", code="SFTP_ERROR", cause=e) from e
        except Exception as e:
            raise AIOSSHFileDownloadError(f"Download failed: {e}", code="DOWNLOAD_ERROR", cause=e) from e

    async def stream_command(self, command: str, timeout: int = 300) -> AsyncIterator[str]:
        """Execute a command and stream stdout line by line with timeout protection.

        The timeout bounds the whole stream, not individual lines.  The
        remote process is read by a dedicated pump task and bridged to the
        caller through a 1-slot queue, so the deadline is enforced here in
        the consumer's control flow.  (The previous implementation used
        ``asyncio.timeout()`` inside the generator body — that manipulates
        cancellation on the *caller's* task, so when it expired while the
        consumer was busy between lines, a bare CancelledError leaked into
        the consumer instead of the documented AIOSSHCommandTimeoutError.)
        """
        if not self.is_connected:
            raise AIOSSHSessionExpiredError("Cannot stream: session not connected", code="SESSION_NOT_CONNECTED")

        InputValidator.validate_command(command)

        loop = asyncio.get_running_loop()
        # 1 slot keeps the backpressure the old async-for had: the pump only
        # reads the next line once the consumer asked for it.
        queue: asyncio.Queue = asyncio.Queue(maxsize=1)
        pump_error: list[BaseException] = []

        async def _pump() -> None:
            try:
                async with self._connection.create_process(command) as process:  # type: ignore[union-attr]
                    async for line in process.stdout:
                        await queue.put(line)
            except Exception as e:
                pump_error.append(e)  # surface transport errors to the consumer

        def _timeout_error() -> AIOSSHCommandTimeoutError:
            return AIOSSHCommandTimeoutError(
                f"Stream command timed out after {timeout}s", code="STREAM_TIMEOUT",
                command=command[:200]
            )

        def _stream_error(err: BaseException) -> AIOSSHCommandError:
            return AIOSSHCommandError(
                f"Command streaming failed: {err}", code="STREAM_ERROR",
                command=command[:200], cause=err
            )

        pump = asyncio.create_task(_pump())
        self._last_used = datetime.now(UTC)
        self._stats["commands_executed"] += 1

        deadline = loop.time() + timeout
        try:
            while True:
                # checked on every iteration, not only when blocking — a slow
                # consumer draining already-queued lines must hit it too
                if loop.time() >= deadline:
                    raise _timeout_error()
                # drain whatever is already queued before blocking, so the
                # last lines of a just-finished command are never lost
                try:
                    item = queue.get_nowait()
                except asyncio.QueueEmpty:
                    if pump.done():
                        if pump_error:
                            raise _stream_error(pump_error[0]) from pump_error[0]
                        break
                    # wait on the pump too — a bare get() would hang forever
                    # when the pump dies without putting anything new
                    getter = asyncio.ensure_future(queue.get())
                    done, _ = await asyncio.wait(
                        {getter, pump}, timeout=deadline - loop.time(),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if getter not in done:
                        getter.cancel()
                        if pump in done:
                            if pump_error:
                                raise _stream_error(pump_error[0]) from pump_error[0]
                            break
                        raise _timeout_error()
                    item = getter.result()
                # remote lines end in "\n" but over a PTY (and from some
                # servers) they come as "\r\n" — a bare "\r" left on the
                # line makes print(line) output look mangled
                yield item.removesuffix("\r\n").removesuffix("\n")
        finally:
            pump.cancel()
            try:
                await pump
            except asyncio.CancelledError:
                pass

    async def close(self) -> None:
        async with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._connection is not None:
                try:
                    if not self._connection.is_closed():
                        self._connection.close()
                        await asyncio.wait_for(self._connection.wait_closed(), timeout=5.0)
                except TimeoutError:
                    try:
                        self._connection.abort()
                    except Exception:
                        pass
                except Exception:
                    pass
                finally:
                    self._connection = None
            await self._audit.log("session_close", {"host": self.config.host, "stats": self._stats})
