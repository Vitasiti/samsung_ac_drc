"""Standalone async client for Samsung DRC-1.00 / 2878 AC modules. No HA imports."""
from __future__ import annotations
import asyncio, logging, os, re, ssl, sys, time

_LOGGER = logging.getLogger(__name__)

TERM = b"\r\n"
DEFAULT_PORT = 2878
_ATTR_RE = re.compile(r'Attr ID="([^"]+)"[^>]*?Value="([^"]*)"')
_TOKEN_RE = re.compile(r'Token="([^"]*)"')
_DUID_RE = re.compile(r'Device DUID="([^"]+)"')
GETTOKEN = b'<Request Type="GetToken" />' + TERM
DEVICELIST = b'<Request Type="DeviceList" />' + TERM
CLOSE_TIMEOUT = 5.0  # cap on waiting for a socket teardown to complete

def default_cert_path() -> str:
    return os.path.join(os.path.dirname(__file__), "ac14k_m.pem")

def build_ssl_context(cert_path: str | None = None) -> ssl.SSLContext:
    """Build the legacy mutual-TLS context this hardware requires.

    From porech/pysamsung-dplug (MIT) -- see NOTICE. Every setting is forced by
    the module, measured against a real MIM-H02: it speaks TLS 1.0 and nothing
    else; its certificate is self-signed, 1024-bit, SHA-1 and regenerated at
    every boot (so it can neither be validated nor pinned); and its DH
    parameters are broken, so !DH is required or the handshake fails with
    'bad dh value'.

    Blocking (reads the cert from disk) -- call via _get_ssl_context().
    """
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1
    ctx.set_ciphers("HIGH:!DH:!aNULL:@SECLEVEL=0")
    ctx.load_cert_chain(cert_path or default_cert_path())
    _LOGGER.debug("ssl: context built (openssl=%s)", ssl.OPENSSL_VERSION)
    return ctx

def parse_attrs(xml: str) -> dict[str, str]:
    return {m[0]: m[1] for m in _ATTR_RE.findall(xml)}

def build_auth(token: str) -> bytes:
    return f'<Request Type="AuthToken"><User Token="{token}"/></Request>'.encode() + TERM

def build_state(duid: str) -> bytes:
    return f'<Request Type="DeviceState" DUID="{duid}"></Request>'.encode() + TERM

def build_control(duid: str, attr: str, value: str) -> bytes:
    return (f'<Request Type="DeviceControl"><Control CommandID="{attr}" DUID="{duid}">'
            f'<Attr ID="{attr}" Value="{value}"/></Control></Request>').encode() + TERM


class DrcError(Exception): ...
class AuthError(DrcError): ...

async def _readline(reader: asyncio.StreamReader, timeout: float = 5.0) -> str:
    data = await asyncio.wait_for(reader.readuntil(TERM), timeout)
    return data.decode("utf-8", "replace").strip()

class DrcProtocol:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self._r, self._w = reader, writer

    async def read_greeting(self) -> None:
        greet = await _readline(self._r)
        _LOGGER.debug("proto: greeting %r", greet)
        if "DRC-1.00" not in greet:
            raise DrcError(f"Unexpected greeting: {greet!r}")
        # InvalidateAccount line (best-effort)
        try: await _readline(self._r, 3)
        except asyncio.TimeoutError: pass

    async def _send(self, data: bytes) -> None:
        _LOGGER.debug("proto: send %r", data)
        self._w.write(data); await self._w.drain()

    async def _read_until(self, needle: str, timeout: float) -> str:
        end = asyncio.get_event_loop().time() + timeout
        while asyncio.get_event_loop().time() < end:
            line = await _readline(self._r, timeout)
            _LOGGER.debug("proto: recv %r (want %r)", line[:200], needle)
            if needle in line:
                # A rejection echoes the request type, so matching on the type
                # alone accepts failures as successes and yields empty data.
                if 'Status="Fail"' in line:
                    raise DrcError(f"Module rejected the request: {line}")
                return line
        _LOGGER.debug("proto: timed out after %ss waiting for %r", timeout, needle)
        raise asyncio.TimeoutError

    async def authenticate(self, token: str) -> None:
        await self._send(build_auth(token))
        for _ in range(4):
            line = await _readline(self._r, 6)
            _LOGGER.debug("proto: auth recv %r", line[:200])
            if 'Type="AuthToken"' in line and 'Status="Okay"' in line: return
            if 'Status="Fail"' in line and "Auth" in line:
                raise AuthError(f"Token rejected: {line}")
        raise AuthError("No AuthToken Okay received")

    async def get_state(self, duid: str) -> dict[str, str]:
        await self._send(build_state(duid))
        line = await self._read_until('Type="DeviceState"', 6)
        return parse_attrs(line)

    async def set_attr(self, duid: str, attr: str, value: str) -> None:
        await self._send(build_control(duid, attr, value))
        # Wait for the device to acknowledge the control command so callers
        # can rely on the write having landed before this returns.
        await self._read_until('Type="DeviceControl"', 6)

    async def discover_duid(self) -> str:
        # The module will not volunteer its DUID via a DeviceState request that
        # carries no DUID -- it answers Status="Fail" ErrorCode="103". DeviceList
        # takes no DUID and returns it.
        await self._send(DEVICELIST)
        line = await self._read_until('Type="DeviceList"', 6)
        m = _DUID_RE.search(line)
        if not m: raise DrcError(f"No DUID in DeviceList response: {line}")
        _LOGGER.debug("proto: discovered DUID %s", m.group(1))
        return m.group(1)

    async def get_token(self, power_on_timeout: float = 120) -> str:
        await self._send(GETTOKEN)
        await self._read_until('Type="GetToken"', 6)  # Status="Ready"
        _LOGGER.debug("proto: module ready, waiting up to %ss for power-on token",
                      power_on_timeout)
        line = await self._read_until("Token=", power_on_timeout)
        m = _TOKEN_RE.search(line)
        if not m: raise DrcError(f"No token in: {line}")
        _LOGGER.debug("proto: token received")
        return m.group(1)


class SamsungDrcClient:
    def __init__(self, host, token=None, duid=None, port=DEFAULT_PORT,
                 ssl_context=None, _connect=None):
        self._host, self._port, self._token, self._duid = host, port, token, duid
        self._ctx = ssl_context
        self._connect_override = _connect
        self._proto: DrcProtocol | None = None
        self._reader = self._writer = None
        self._lock = asyncio.Lock()

    async def _open(self):
        # `stage` names which step failed: the module accepts a TCP/TLS session
        # and only then goes quiet if another client already holds it, so
        # "connect" succeeding tells you much less than "greeting" failing.
        stage = "start"
        try:
            if self._connect_override:
                stage = "connect (injected)"
                reader, writer = await self._connect_override()
            else:
                stage = "ssl-context"
                ctx = await self._get_ssl_context()
                stage = "tcp+tls-connect"
                _LOGGER.debug("open: connecting to %s:%s", self._host, self._port)
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(self._host, self._port, ssl=ctx,
                                            server_hostname=self._host), 15)
                _LOGGER.debug("open: TLS handshake complete")
            self._reader, self._writer = reader, writer
            self._proto = DrcProtocol(reader, writer)
            stage = "greeting"
            await self._proto.read_greeting()
            if self._token:
                stage = "authenticate"
                await self._proto.authenticate(self._token)
                _LOGGER.debug("open: authenticated")
        except Exception as err:
            _LOGGER.warning(
                "open: %s:%s failed during '%s' (%s: %s) [python=%s, openssl=%s]",
                self._host, self._port, stage, type(err).__name__, err,
                sys.version.split()[0], ssl.OPENSSL_VERSION)
            raise

    async def _get_ssl_context(self):
        """Build the SSL context off the event loop, once.

        load_cert_chain reads the certificate from disk. Home Assistant detects
        that as a blocking call inside the loop and warns on every connection,
        so hand it to an executor. The result is cached: the cert never changes,
        and rebuilding per connection would re-read it every time.
        """
        if self._ctx is None:
            loop = asyncio.get_running_loop()
            self._ctx = await loop.run_in_executor(None, build_ssl_context)
        return self._ctx

    async def _ensure(self):
        if self._proto is None:
            await self._open()

    async def _with_retry(self, coro_factory):
        async with self._lock:
            for attempt in (1, 2):
                try:
                    await self._ensure()
                    return await coro_factory()
                except (OSError, asyncio.IncompleteReadError, asyncio.TimeoutError, DrcError) as err:
                    _LOGGER.debug("retry: attempt %s failed (%s: %s)",
                                  attempt, type(err).__name__, err)
                    await self._drop()
                    if attempt == 2: raise
        return None

    async def _drop(self):
        # Clear state first: _drop runs on the failure path, so it must leave a
        # usable object behind even if the teardown below hangs or raises.
        writer, self._writer = self._writer, None
        self._proto = self._reader = None
        if writer is None:
            return
        try:
            writer.close()
            # close() only *schedules* the teardown. The module accepts a single
            # client, so returning before the socket is really gone can lock out
            # the very next connection -- including our own retry.
            await asyncio.wait_for(writer.wait_closed(), CLOSE_TIMEOUT)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.debug("drop: teardown did not complete cleanly (%s: %s)",
                          type(err).__name__, err)

    async def ensure_duid(self) -> str:
        if not self._duid:
            self._duid = await self._with_retry(lambda: self._proto.discover_duid())
        return self._duid

    async def get_state(self) -> dict[str, str]:
        duid = await self.ensure_duid()
        return await self._with_retry(lambda: self._proto.get_state(duid))

    async def set_attr(self, attr: str, value: str) -> None:
        duid = await self.ensure_duid()
        try:
            await self._with_retry(lambda: self._proto.set_attr(duid, attr, value))
        finally:
            # The module acknowledges a command at once but may only carry it out
            # once the session ends: on a long-lived connection, power and
            # temperature changes stayed pending until it closed. Close after
            # every command; the next call reconnects.
            async with self._lock:
                await self._drop()

    async def get_token(self, power_on_timeout: float = 120) -> str:
        async with self._lock:
            await self._open()  # no token yet
            try:
                return await self._proto.get_token(power_on_timeout)
            finally:
                await self._drop()

    async def close(self):
        async with self._lock:
            await self._drop()
