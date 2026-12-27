"""Streaming HTTP over a Unix socket checked before any HTTP request bytes.

The verifier is trusted host code, never a response header or model claim. No
TCP, TLS, proxy or connection reuse is available through this transport. The
backend retains every socket until its real asynchronous close has joined.
"""

import asyncio
import ctypes
import os
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import httpcore
import httpx

IS_WINDOWS = sys.platform == "win32"


class UnixCleanupError(RuntimeError):
    """An owned socket could not confirm closure; its owner must retain it."""


_CORE_ERRORS = tuple(
    getattr(httpcore, name)
    for name in (
        "TimeoutException",
        "NetworkError",
        "ProtocolError",
        "ProxyError",
        "UnsupportedProtocol",
    )
)


@contextmanager
def _http_errors():
    try:
        yield
    except _CORE_ERRORS as exc:
        # Use HTTPX's public exceptions so existing provider callers retain the
        # same transport/error boundary. Order specific subclasses first.
        for name in (
            "ConnectTimeout",
            "ReadTimeout",
            "WriteTimeout",
            "PoolTimeout",
            "ConnectError",
            "ReadError",
            "WriteError",
            "RemoteProtocolError",
            "LocalProtocolError",
            "UnsupportedProtocol",
            "ProxyError",
        ):
            if isinstance(exc, getattr(httpcore, name)):
                raise getattr(httpx, name)(str(exc)) from exc
        raise httpx.TransportError(str(exc)) from exc


if IS_WINDOWS:
    from ctypes import wintypes

    _ws2 = ctypes.WinDLL("ws2_32", use_last_error=True)

    _AF_UNIX = 1
    _SOCK_STREAM = 1
    _INVALID_SOCKET = ctypes.c_size_t(-1).value
    _SOCKET_ERROR = -1
    _FIONBIO = 0x8004667E
    _SOL_SOCKET = 0xFFFF
    _SO_ERROR = 0x1007
    _SD_BOTH = 2
    _POLLRDNORM = 0x0100
    _POLLWRNORM = 0x0010
    _POLLERR = 0x0001
    _POLLHUP = 0x0002
    _POLLNVAL = 0x0004
    _WSAEWOULDBLOCK = 10035
    _WSAEINTR = 10004
    _SIO_AF_UNIX_GETPEERPID = 0x58000100

    class _WSADATA(ctypes.Structure):
        _fields_ = [
            ("wVersion", wintypes.WORD),
            ("wHighVersion", wintypes.WORD),
            ("iMaxSockets", wintypes.USHORT),
            ("iMaxUdpDg", wintypes.USHORT),
            ("lpVendorInfo", ctypes.c_void_p),
            ("szDescription", ctypes.c_char * 257),
            ("szSystemStatus", ctypes.c_char * 129),
        ]

    class _SOCKADDR_UN(ctypes.Structure):
        _fields_ = [("sun_family", wintypes.USHORT), ("sun_path", ctypes.c_char * 108)]

    class _WSAPOLLFD(ctypes.Structure):
        _fields_ = [
            ("fd", ctypes.c_size_t),
            ("events", ctypes.c_short),
            ("revents", ctypes.c_short),
        ]

    _ws2.WSAStartup.argtypes = [wintypes.WORD, ctypes.POINTER(_WSADATA)]
    _ws2.WSAStartup.restype = ctypes.c_int
    _ws2.WSAGetLastError.argtypes = []
    _ws2.WSAGetLastError.restype = ctypes.c_int
    _ws2.WSASocketW.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    _ws2.WSASocketW.restype = ctypes.c_size_t
    _ws2.ioctlsocket.argtypes = [ctypes.c_size_t, ctypes.c_long, ctypes.POINTER(wintypes.ULONG)]
    _ws2.ioctlsocket.restype = ctypes.c_int
    _ws2.connect.argtypes = [ctypes.c_size_t, ctypes.c_void_p, ctypes.c_int]
    _ws2.connect.restype = ctypes.c_int
    _ws2.bind.argtypes = [ctypes.c_size_t, ctypes.c_void_p, ctypes.c_int]
    _ws2.bind.restype = ctypes.c_int
    _ws2.listen.argtypes = [ctypes.c_size_t, ctypes.c_int]
    _ws2.listen.restype = ctypes.c_int
    _ws2.accept.argtypes = [ctypes.c_size_t, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
    _ws2.accept.restype = ctypes.c_size_t
    _ws2.WSAPoll.argtypes = [ctypes.POINTER(_WSAPOLLFD), wintypes.ULONG, ctypes.c_int]
    _ws2.WSAPoll.restype = ctypes.c_int
    _ws2.getsockopt.argtypes = [
        ctypes.c_size_t,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_int),
    ]
    _ws2.getsockopt.restype = ctypes.c_int
    _ws2.WSAIoctl.argtypes = [
        ctypes.c_size_t,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    _ws2.WSAIoctl.restype = ctypes.c_int
    _ws2.send.argtypes = [ctypes.c_size_t, ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    _ws2.send.restype = ctypes.c_int
    _ws2.recv.argtypes = [ctypes.c_size_t, ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    _ws2.recv.restype = ctypes.c_int
    _ws2.shutdown.argtypes = [ctypes.c_size_t, ctypes.c_int]
    _ws2.shutdown.restype = ctypes.c_int
    _ws2.closesocket.argtypes = [ctypes.c_size_t]
    _ws2.closesocket.restype = ctypes.c_int

    _WSA_LOCK = threading.Lock()
    _WSA_INITIALIZED = False

    def _ensure_wsa() -> None:
        global _WSA_INITIALIZED
        if _WSA_INITIALIZED:
            return
        with _WSA_LOCK:
            if _WSA_INITIALIZED:
                return
            wsa = _WSADATA()
            rc = _ws2.WSAStartup(0x0202, ctypes.byref(wsa))
            if rc != 0:
                raise OSError(rc, f"WSAStartup failed: {rc}")
            _WSA_INITIALIZED = True

    class _Win32UnixSocket:
        """Win32 ws2_32 AF_UNIX stream socket with peer PID verification."""

        def __init__(self, sock_handle: int | None = None) -> None:
            _ensure_wsa()
            if sock_handle is None:
                h = _ws2.WSASocketW(_AF_UNIX, _SOCK_STREAM, 0, None, 0, 1)
                if h == _INVALID_SOCKET:
                    err = _ws2.WSAGetLastError()
                    raise OSError(err, f"WSASocketW(AF_UNIX) failed: {err}")
                self._sock: int | None = int(h)
            else:
                self._sock = int(sock_handle)
            self._closed = False
            mode = wintypes.ULONG(1)
            if _ws2.ioctlsocket(self._sock, _FIONBIO, ctypes.byref(mode)) != 0:
                err = _ws2.WSAGetLastError()
                self.close()
                raise OSError(err, f"ioctlsocket(FIONBIO) failed: {err}")

        def fileno(self) -> int:
            if self._sock is None:
                raise OSError("Socket closed")
            return self._sock

        def _poll(self, events: int, timeout: float | None) -> int:
            if self._sock is None:
                raise OSError("Socket closed")
            deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
            while True:
                ms = -1 if deadline is None else max(0, int((deadline - time.monotonic()) * 1000))
                if deadline is not None and ms == 0 and time.monotonic() >= deadline:
                    pfd = _WSAPOLLFD(self._sock, events, 0)
                    rc = _ws2.WSAPoll(ctypes.byref(pfd), 1, 0)
                    if rc == 0:
                        raise TimeoutError("Winsock AF_UNIX poll timed out")
                else:
                    pfd = _WSAPOLLFD(self._sock, events, 0)
                    rc = _ws2.WSAPoll(
                        ctypes.byref(pfd), 1, ms if deadline is None else min(ms, 100)
                    )
                if rc == _SOCKET_ERROR:
                    err = _ws2.WSAGetLastError()
                    if err == _WSAEINTR:
                        continue
                    raise OSError(err, f"WSAPoll failed: {err}")
                if rc > 0:
                    return int(pfd.revents)
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError("Winsock AF_UNIX operation timed out")

        def connect_path(self, path: str | Path, timeout: float | None = None) -> None:
            from core.platform.fs import has_reparse_point_ancestor, is_reparse_point

            p = Path(path)
            if has_reparse_point_ancestor(p.parent) or is_reparse_point(p, allow_af_unix=True):
                raise PermissionError(f"Unsafe reparse point on Unix socket path: {p}")
            encoded = os.fsencode(str(p))
            if not encoded or len(encoded) > 107 or b"\x00" in encoded:
                raise ValueError("Invalid Windows AF_UNIX socket path")
            sa = _SOCKADDR_UN()
            sa.sun_family = _AF_UNIX
            sa.sun_path = encoded
            rc = _ws2.connect(self._sock, ctypes.byref(sa), ctypes.sizeof(sa))
            if rc == 0:
                return
            err = _ws2.WSAGetLastError()
            if err != _WSAEWOULDBLOCK:
                raise OSError(err, f"AF_UNIX connect failed: {err}")
            revents = self._poll(_POLLWRNORM, timeout)
            so_err = ctypes.c_int(0)
            opt_len = ctypes.c_int(ctypes.sizeof(so_err))
            _ws2.getsockopt(
                self._sock, _SOL_SOCKET, _SO_ERROR, ctypes.byref(so_err), ctypes.byref(opt_len)
            )
            if so_err.value != 0:
                raise OSError(so_err.value, f"AF_UNIX async connect failed: {so_err.value}")
            if revents & (_POLLERR | _POLLNVAL):
                raise OSError("AF_UNIX connect error")

        def peer_pid(self) -> int:
            if self._sock is None:
                raise OSError("Socket closed")
            pid = wintypes.ULONG(0)
            ret = wintypes.DWORD(0)
            rc = _ws2.WSAIoctl(
                self._sock,
                _SIO_AF_UNIX_GETPEERPID,
                None,
                0,
                ctypes.byref(pid),
                ctypes.sizeof(pid),
                ctypes.byref(ret),
                None,
                None,
            )
            if rc != 0:
                err = _ws2.WSAGetLastError()
                raise OSError(err, f"WSAIoctl(SIO_AF_UNIX_GETPEERPID) failed: {err}")
            return int(pid.value)

        def recv_bytes(self, max_bytes: int, timeout: float | None = None) -> bytes:
            if self._sock is None:
                return b""
            buf = ctypes.create_string_buffer(max_bytes)
            while True:
                n = _ws2.recv(self._sock, buf, max_bytes, 0)
                if n >= 0:
                    return buf.raw[:n]
                err = _ws2.WSAGetLastError()
                if err in (_WSAEWOULDBLOCK, _WSAEINTR):
                    revents = self._poll(_POLLRDNORM, timeout)
                    if revents & _POLLERR:
                        raise OSError("AF_UNIX recv error")
                    continue
                raise OSError(err, f"AF_UNIX recv failed: {err}")

        def send_all(self, data: bytes, timeout: float | None = None) -> None:
            if self._sock is None:
                raise OSError("Socket closed")
            view = memoryview(data)
            offset = 0
            while offset < len(data):
                chunk = bytes(view[offset : offset + 65536])
                cbuf = ctypes.create_string_buffer(chunk, len(chunk))
                sent = _ws2.send(self._sock, cbuf, len(chunk), 0)
                if sent > 0:
                    offset += sent
                    continue
                if sent == 0:
                    raise OSError("AF_UNIX send closed")
                err = _ws2.WSAGetLastError()
                if err in (_WSAEWOULDBLOCK, _WSAEINTR):
                    revents = self._poll(_POLLWRNORM, timeout)
                    if revents & (_POLLERR | _POLLHUP | _POLLNVAL):
                        raise OSError("AF_UNIX send error")
                    continue
                raise OSError(err, f"AF_UNIX send failed: {err}")

        def close(self) -> None:
            if self._closed or self._sock is None:
                return
            sock, self._sock = self._sock, None
            self._closed = True
            _ws2.shutdown(sock, _SD_BOTH)
            rc = _ws2.closesocket(sock)
            if rc != 0:
                err = _ws2.WSAGetLastError()
                raise UnixCleanupError(f"closesocket failed: {err}")

    class _Win32UnixStream(httpcore.AsyncNetworkStream):
        def __init__(self, sock: _Win32UnixSocket, owner) -> None:
            self._sock = sock
            self.owner = owner
            self.cleanup: asyncio.Task | None = None

        async def read(self, max_bytes, timeout=None):
            try:
                return await asyncio.to_thread(self._sock.recv_bytes, max_bytes, timeout)
            except TimeoutError as exc:
                raise httpcore.ReadTimeout() from exc
            except OSError as exc:
                raise httpcore.ReadError() from exc

        async def write(self, buffer, timeout=None):
            try:
                await asyncio.to_thread(self._sock.send_all, bytes(buffer), timeout)
            except TimeoutError as exc:
                raise httpcore.WriteTimeout() from exc
            except OSError as exc:
                raise httpcore.WriteError() from exc

        def get_extra_info(self, info):
            if info == "socket":
                return self._sock
            return None

        async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            raise httpcore.UnsupportedProtocol("Owned native HTTP requires a plain Unix socket")

        async def _close(self):
            try:
                await asyncio.to_thread(self._sock.close)
            except Exception as exc:
                raise UnixCleanupError("Unix socket close is unconfirmed") from exc
            self.owner.streams.discard(self)

        async def aclose(self):
            if self.cleanup is None:
                self.cleanup = asyncio.create_task(self._close())
            interrupted = False
            while not self.cleanup.done():
                try:
                    await asyncio.shield(self.cleanup)
                except asyncio.CancelledError:
                    interrupted = True
                except Exception:
                    break
            self.cleanup.result()
            if interrupted:
                raise asyncio.CancelledError


class _SocketStream(httpcore.AsyncNetworkStream):
    def __init__(self, reader, writer, owner):
        self.reader, self.writer, self.owner = reader, writer, owner
        self.cleanup = None

    async def read(self, max_bytes, timeout=None):
        try:
            async with asyncio.timeout(timeout):
                return await self.reader.read(max_bytes)
        except TimeoutError as exc:
            raise httpcore.ReadTimeout() from exc
        except OSError as exc:
            raise httpcore.ReadError() from exc

    async def write(self, buffer, timeout=None):
        try:
            async with asyncio.timeout(timeout):
                self.writer.write(buffer)
                await self.writer.drain()
        except TimeoutError as exc:
            raise httpcore.WriteTimeout() from exc
        except OSError as exc:
            raise httpcore.WriteError() from exc

    def get_extra_info(self, info):
        return self.writer.get_extra_info(info)

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        raise httpcore.UnsupportedProtocol("Owned native HTTP requires a plain Unix socket")

    async def _close(self):
        self.writer.close()
        try:
            await self.writer.wait_closed()
        except Exception as exc:
            raise UnixCleanupError("Unix socket close is unconfirmed") from exc
        self.owner.streams.discard(self)

    async def aclose(self):
        if self.cleanup is None:
            self.cleanup = asyncio.create_task(self._close())
        interrupted = False
        while not self.cleanup.done():
            try:
                await asyncio.shield(self.cleanup)
            except asyncio.CancelledError:
                interrupted = True
            except Exception:
                break
        self.cleanup.result()
        if interrupted:
            raise asyncio.CancelledError


class _UnixBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, path, verify_peer):
        self.path, self.verify_peer = str(path), verify_peer
        self.streams = set()
        self.openings = set()
        self.closed = False

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        raise httpcore.ConnectError("TCP is unavailable in owned native transport")

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        if self.closed or path != self.path or socket_options:
            raise httpcore.ConnectError("Owned Unix transport is unavailable")
        opened = asyncio.get_running_loop().create_future()
        self.openings.add(opened)
        try:
            if IS_WINDOWS:
                win_sock = _Win32UnixSocket()
                try:
                    await asyncio.to_thread(win_sock.connect_path, path, timeout)
                except TimeoutError as exc:
                    win_sock.close()
                    raise httpcore.ConnectTimeout() from exc
                except OSError as exc:
                    win_sock.close()
                    raise httpcore.ConnectError() from exc
                except BaseException:
                    win_sock.close()
                    raise
                stream = _Win32UnixStream(win_sock, self)
                self.streams.add(stream)
                try:
                    await self.verify_peer(win_sock)
                    if self.closed:
                        raise httpcore.ConnectError(
                            "Owned Unix transport closed during verification"
                        )
                    return stream
                except BaseException:
                    await stream.aclose()
                    raise
            try:
                async with asyncio.timeout(timeout):
                    reader, writer = await asyncio.open_unix_connection(path)
            except TimeoutError as exc:
                raise httpcore.ConnectTimeout() from exc
            except OSError as exc:
                raise httpcore.ConnectError() from exc
            stream = _SocketStream(reader, writer, self)
            self.streams.add(stream)
            try:
                # Pool receives no stream until the kernel peer passes. HTTP
                # request bytes cannot be transmitted during verification.
                await self.verify_peer(writer.get_extra_info("socket"))
                if self.closed:
                    raise httpcore.ConnectError("Owned Unix transport closed during verification")
                return stream
            except BaseException:
                await stream.aclose()
                raise
        finally:
            opened.set_result(None)
            self.openings.discard(opened)

    async def sleep(self, seconds):
        await asyncio.sleep(seconds)

    async def aclose(self):
        self.closed = True
        if self.openings:
            await asyncio.gather(*(asyncio.shield(item) for item in tuple(self.openings)))
        results = await asyncio.gather(
            *(stream.aclose() for stream in tuple(self.streams)), return_exceptions=True
        )
        if self.streams or any(isinstance(item, BaseException) for item in results):
            raise UnixCleanupError("Owned Unix HTTP cleanup is unconfirmed")


class _ResponseStream(httpx.AsyncByteStream):
    def __init__(self, source):
        self.source = source

    async def __aiter__(self):
        with _http_errors():
            async for chunk in self.source:
                yield chunk

    async def aclose(self):
        with _http_errors():
            await self.source.aclose()


class OwnedUnixTransport(httpx.AsyncBaseTransport):
    """Public HTTPX/httpcore bridge with an awaited pre-request peer check."""

    def __init__(self, path, verify_peer):
        self.backend = _UnixBackend(path, verify_peer)
        self.pool = httpcore.AsyncConnectionPool(
            uds=str(path),
            network_backend=self.backend,
            max_connections=1,
            max_keepalive_connections=0,
            retries=0,
        )

    @property
    def cleanup_pending(self):
        return bool(self.backend.streams or self.backend.openings)

    async def handle_async_request(self, request):
        if (
            request.url.scheme != "http"
            or request.url.host != "localhost"
            or request.url.port not in {None, 80}
            or request.url.username
            or request.url.password
        ):
            raise httpx.UnsupportedProtocol("Owned Unix HTTP requires http://localhost")
        core_request = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        with _http_errors():
            response = await self.pool.handle_async_request(core_request)
        return httpx.Response(
            status_code=response.status,
            headers=response.headers,
            stream=_ResponseStream(response.stream),
            extensions=response.extensions,
        )

    async def aclose(self):
        try:
            with _http_errors():
                await self.pool.aclose()
        finally:
            await self.backend.aclose()
