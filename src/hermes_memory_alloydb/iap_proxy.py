"""In-container Google Cloud IAP JWT verifying SSO reverse proxy for Hermes Webapp.

Listens on `0.0.0.0:${PORT:-8080}` (Cloud Run's ingress port), verifies Google's
ES256-signed `X-Goog-IAP-JWT-Assertion` header against Google's IAP JWK set +
`HERMES_IAP_OWNER_EMAIL` allowlist, and proxies HTTP/1.1 + WebSocket traffic to
Hermes Webapp listening strictly on loopback `127.0.0.1:${HERMES_INTERNAL_PORT:-9120}`
using the per-boot 43-character token written to `$HERMES_HOME/webapp/session-token`.

Loopback Webapp SPA SSO Injection:
  Hermes's Webapp React SPA (`browser-launch-session.ts`) reads its loopback
  session token from `sessionStorage["hermes.webapp.session.v1:[origin, basePath]"]`
  before calling `/api/*`. On every IAP-verified `200 text/html` document
  response, this proxy injects a single synchronous `<script>` right after
  `<head>` that writes the current boot's token into `sessionStorage`, appends
  that script's exact `'sha256-...'` digest to Hermes's `Content-Security-Policy`
  `script-src` directive, and sets `Cache-Control: no-store`. Zero cookies, zero
  extra reload round-trips, and zero `"Sign in to Hermes"` races across new tabs
  or scale-to-zero restarts.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import signal
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

logger = logging.getLogger(__name__)

IAP_JWKS_URL = "https://www.gstatic.com/iap/verify/public_key-jwk"
IAP_ISSUER = "https://cloud.google.com/iap"
HEALTH_PATH = "/_iap_proxy/alive"
MAX_HEADER_BYTES = 65_536
MAX_HTML_INJECT_BYTES = 512 * 1024
STREAM_CHUNK_BYTES = 65_536

_HEAD_OPEN_RE = re.compile(rb"<head(?:\s[^>]*)?>", re.IGNORECASE)
_HEAD_CLOSE_RE = re.compile(rb"</head\s*>", re.IGNORECASE)
_CSP_SCRIPT_SRC_RE = re.compile(r"(?i)(?<![a-z0-9-])(script-src(?:-elem)?)(?![a-z0-9-])([^;]*)")

_NON_DOCUMENT_PREFIXES = (
    "/api/",
    "/assets/",
    "/ds-assets/",
    "/fonts/",
    "/fonts-terminal/",
    "/dashboard-plugins/",
    "/webapp/",
    "/auth/",
)
_NON_DOCUMENT_EXACT = frozenset({
    "/favicon.ico",
    "/apple-touch-icon.png",
    "/notification-worker.js",
    "/robots.txt",
    "/manifest.json",
})


class IAPAuthError(Exception):
    """Raised when the incoming IAP JWT assertion is missing, invalid, or unauthorized."""


def parse_owner_emails(raw: str | None) -> frozenset[str]:
    """Parse comma-separated owner email(s), stripping optional IAM `user:` prefixes."""
    if not raw:
        return frozenset()
    emails: set[str] = set()
    for part in raw.split(","):
        cleaned = part.strip()
        if cleaned.lower().startswith("user:"):
            cleaned = cleaned[5:].strip()
        if cleaned:
            emails.add(cleaned.lower())
    return frozenset(emails)


class IAPJWTVerifier:
    """Cryptographically verifies Google Cloud IAP ES256 JWT assertions with exp-aware caching."""

    _MAX_VERIFIED_CACHE = 64

    def __init__(
        self,
        *,
        allowed_emails: frozenset[str],
        audience: str | None = None,
        jwks_url: str = IAP_JWKS_URL,
        jwks_client: Any = None,
    ) -> None:
        if not allowed_emails:
            raise ValueError(
                "HERMES_IAP_OWNER_EMAIL must be configured (fail-closed single-owner allowlist)."
            )
        self._allowed_emails = allowed_emails
        self._audience = (audience or "").strip() or None
        self._jwks_url = jwks_url
        self._jwks_client = jwks_client
        self._cache_lock = threading.Lock()
        self._verified_cache: dict[str, tuple[dict[str, Any], float]] = {}

    def _get_jwks_client(self) -> Any:
        if self._jwks_client is None:
            import jwt  # type: ignore[import-not-found]

            self._jwks_client = jwt.PyJWKClient(
                self._jwks_url,
                cache_jwk_set=True,
                lifespan=3600,
            )
        return self._jwks_client

    def warm_jwks(self) -> None:
        """Best-effort background fetch of Google's IAP JWK set to eliminate first-request stall."""
        try:
            self._get_jwks_client().get_signing_keys()
        except Exception as exc:
            logger.debug("Background IAP JWKS pre-warm skipped: %s", exc)

    def get_cached(self, assertion: str | None) -> dict[str, Any] | None:
        """Fast lock-protected cache lookup for an already-verified, unexpired IAP JWT."""
        token = (assertion or "").strip()
        if not token:
            return None
        key = hashlib.sha256(token.encode("utf-8")).hexdigest()
        now = time.time()
        with self._cache_lock:
            entry = self._verified_cache.get(key)
            if entry is None:
                return None
            claims, exp_ts = entry
            if now < exp_ts - 5.0:
                return claims
            self._verified_cache.pop(key, None)
            return None

    def verify(self, assertion: str | None) -> dict[str, Any]:
        """Verify IAP JWT signature, issuer, expiration, optional audience, and owner email."""
        token = (assertion or "").strip()
        if not token:
            raise IAPAuthError("Missing X-Goog-IAP-JWT-Assertion header.")

        cached = self.get_cached(token)
        if cached is not None:
            return cached

        try:
            import jwt  # type: ignore[import-not-found]
        except ImportError as exc:
            raise IAPAuthError("PyJWT is required for IAP JWT verification.") from exc

        try:
            signing_key = self._get_jwks_client().get_signing_key_from_jwt(token)
            decode_options = {
                "require": ["exp", "iat", "iss", "email"],
                "verify_aud": bool(self._audience),
            }
            kwargs: dict[str, Any] = {
                "algorithms": ["ES256"],
                "issuer": IAP_ISSUER,
                "options": decode_options,
            }
            if self._audience:
                kwargs["audience"] = self._audience

            claims = jwt.decode(token, signing_key.key, **kwargs)
        except Exception as exc:
            raise IAPAuthError(f"Invalid IAP JWT assertion: {exc}") from exc

        email = str(claims.get("email") or "").strip().lower()
        if not email or email not in self._allowed_emails:
            raise IAPAuthError(f"Unauthorized IAP principal: {email or '<empty>'}")

        try:
            exp_ts = float(claims.get("exp") or 0.0)
        except (TypeError, ValueError):
            exp_ts = 0.0
        if exp_ts > time.time() + 5.0:
            key = hashlib.sha256(token.encode("utf-8")).hexdigest()
            with self._cache_lock:
                if len(self._verified_cache) >= self._MAX_VERIFIED_CACHE:
                    self._verified_cache.clear()
                self._verified_cache[key] = (claims, exp_ts)
        return claims


@dataclass(frozen=True)
class ProxyConfig:
    listen_host: str
    listen_port: int
    upstream_host: str
    upstream_port: int
    session_token: str
    allowed_emails: frozenset[str]
    audience: str | None = None
    enable_spa_handoff: bool = True


def inject_ws_token(target: str, session_token: str) -> str:
    """Append `token=<session_token>` to a WebSocket request target if not already present."""
    parts = urlsplit(target)
    query_items = parse_qsl(parts.query, keep_blank_values=True)
    if not any(k == "token" for k, _ in query_items):
        query_items.append(("token", session_token))
    new_query = urlencode(query_items)
    return urlunsplit((parts.scheme, parts.netloc, parts.path or "/", new_query, parts.fragment))


def is_html_document_request(method: str, path: str, headers: list[tuple[str, str]]) -> bool:
    """Return True when this request may receive Hermes's HTML document for SPA session injection."""
    if method != "GET":
        return False
    if path in _NON_DOCUMENT_EXACT or any(path.startswith(p) for p in _NON_DOCUMENT_PREFIXES):
        return False
    hdr_map = {k.lower(): v for k, v in headers}
    if hdr_map.get("upgrade", "").strip().lower() == "websocket":
        return False
    accept = hdr_map.get("accept", "").lower()
    return "text/html" in accept or path == "/"


def build_spa_session_script(session_token: str, *, base_path: str = "") -> tuple[str, str]:
    """Build a synchronous inline <script> seeding Hermes `sessionStorage` and its CSP SHA-256 hash."""
    token_js = json.dumps(session_token).replace("</", "<\\/")
    base_js = json.dumps(base_path).replace("</", "<\\/")
    script_body = (
        f"try{{sessionStorage.setItem("
        f"`hermes.webapp.session.v1:${{JSON.stringify([location.origin,{base_js}])}}`,"
        f"{token_js});}}catch(e){{}}"
    )
    digest = base64.b64encode(hashlib.sha256(script_body.encode("utf-8")).digest()).decode("ascii")
    return f"<script>{script_body}</script>", f"'sha256-{digest}'"


def _add_csp_script_hash(csp_value: str, csp_hash: str) -> str:
    """Append `'sha256-...'` to CSP `script-src` (and `script-src-elem` if present) without weakening policy."""
    matched = False

    def _repl(match: re.Match[str]) -> str:
        nonlocal matched
        matched = True
        directive = match.group(1)
        sources = match.group(2)
        if csp_hash in sources:
            return match.group(0)
        return f"{directive}{sources} {csp_hash}"

    updated = _CSP_SCRIPT_SRC_RE.sub(_repl, csp_value)
    if matched:
        return updated

    default_match = re.search(r"(?i)(?<![a-z0-9-])default-src(?![a-z0-9-])([^;]*)", csp_value)
    if default_match:
        default_sources = default_match.group(1).strip()
        if default_sources and default_sources.lower() != "'none'":
            new_dir = f"script-src {default_sources} {csp_hash}"
        else:
            new_dir = f"script-src {csp_hash}"
        trimmed = csp_value.rstrip()
        sep = " " if trimmed.endswith(";") else "; "
        return f"{trimmed}{sep}{new_dir}"
    return csp_value


def inject_spa_session_into_html_response(
    head_bytes: bytes,
    body_bytes: bytes,
    session_token: str,
    *,
    base_path: str = "",
) -> bytes:
    """Inject synchronous `sessionStorage` bootstrap script into a `200 text/html` HTTP response."""
    script_tag, csp_hash = build_spa_session_script(session_token, base_path=base_path)
    script_bytes = script_tag.encode("utf-8")

    head_open = _HEAD_OPEN_RE.search(body_bytes)
    if head_open is not None:
        new_body = body_bytes[: head_open.end()] + script_bytes + body_bytes[head_open.end() :]
    else:
        head_close = _HEAD_CLOSE_RE.search(body_bytes)
        if head_close is not None:
            new_body = body_bytes[: head_close.start()] + script_bytes + body_bytes[head_close.start() :]
        else:
            new_body = script_bytes + body_bytes

    head_text = head_bytes[:-4].decode("latin-1")
    lines = head_text.split("\r\n")
    out_lines = [lines[0]]
    skip_headers = {"content-length", "transfer-encoding", "etag", "content-md5", "cache-control"}
    for line in lines[1:]:
        if ":" not in line:
            continue
        name, value = line.split(":", 1)
        low = name.strip().lower()
        if low in skip_headers:
            continue
        if low == "content-security-policy":
            updated_csp = _add_csp_script_hash(value.strip(), csp_hash)
            out_lines.append(f"{name.strip()}: {updated_csp}")
            continue
        out_lines.append(line)

    out_lines.append(f"Content-Length: {len(new_body)}")
    out_lines.append("Cache-Control: no-store")
    return ("\r\n".join(out_lines) + "\r\n\r\n").encode("latin-1") + new_body


def rewrite_request_headers(
    raw_headers: list[tuple[str, str]],
    *,
    upstream_host: str,
    upstream_port: int,
    session_token: str,
    is_websocket: bool,
    strip_accept_encoding: bool = False,
) -> list[tuple[str, str]]:
    """Sanitize client headers and inject Hermes session-token auth for loopback upstream."""
    upstream_authority = f"{upstream_host}:{upstream_port}"
    orig_host = ""
    has_fwd_proto = False
    out: list[tuple[str, str]] = []

    skip_lower = {
        "host",
        "authorization",
        "x-hermes-session-token",
        "proxy-connection",
    }
    if not is_websocket:
        skip_lower.update({"connection", "keep-alive"})
    if strip_accept_encoding:
        # Ensure loopback upstream returns a fresh, uncompressed 200 HTML body for inline injection.
        skip_lower.update({"accept-encoding", "if-none-match", "if-modified-since"})

    for name, value in raw_headers:
        low = name.lower()
        if low == "host":
            orig_host = value
            continue
        if low == "x-forwarded-proto":
            has_fwd_proto = True
        if low in skip_lower:
            continue
        if low == "origin":
            # Rewrite browser Origin to upstream loopback so Hermes same-origin checks pass.
            out.append(("Origin", f"http://{upstream_authority}"))
            continue
        out.append((name, value))

    out.append(("Host", upstream_authority))
    if orig_host and not any(k.lower() == "x-forwarded-host" for k, _ in out):
        out.append(("X-Forwarded-Host", orig_host))
    if not has_fwd_proto:
        out.append(("X-Forwarded-Proto", "https"))

    # Inject Hermes session token so Hermes REST & WS endpoints authenticate cleanly.
    out.append(("Authorization", f"Bearer {session_token}"))
    out.append(("X-Hermes-Session-Token", session_token))
    if not is_websocket:
        out.append(("Connection", "close"))
    return out


def _http_error_bytes(status_code: int, reason: str, message: str) -> bytes:
    body = (message + "\n").encode("utf-8")
    return (
        f"HTTP/1.1 {status_code} {reason}\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Connection: close\r\n"
        f"\r\n"
    ).encode("ascii") + body


def _http_ok_json(payload: str) -> bytes:
    body = payload.encode("utf-8")
    return (
        f"HTTP/1.1 200 OK\r\n"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Connection: close\r\n"
        f"\r\n"
    ).encode("ascii") + body


async def _read_http_head(reader: asyncio.StreamReader) -> tuple[str, str, str, list[tuple[str, str]]]:
    """Read and parse an HTTP/1.x request line and header block."""
    raw = await reader.readuntil(b"\r\n\r\n")
    if len(raw) > MAX_HEADER_BYTES:
        raise ValueError("HTTP header block exceeded limit")
    head_text = raw[:-4].decode("latin-1")
    lines = head_text.split("\r\n")
    if not lines:
        raise ValueError("Empty HTTP request")

    req_parts = lines[0].split(" ", 2)
    if len(req_parts) != 3:
        raise ValueError(f"Malformed HTTP request line: {lines[0]!r}")
    method, target, version = req_parts

    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        headers.append((k.strip(), v.strip()))
    return method, target, version, headers


async def _pipe_stream(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
    try:
        while True:
            chunk = await src.read(STREAM_CHUNK_BYTES)
            if not chunk:
                break
            dst.write(chunk)
            await dst.drain()
    except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
        pass
    finally:
        try:
            if dst.can_write_eof():
                dst.write_eof()
        except Exception:
            pass


async def _read_chunked_body(
    reader: asyncio.StreamReader,
    max_bytes: int,
) -> tuple[bytes | None, bytes]:
    """Decode an HTTP/1.1 chunked response body up to `max_bytes`, keeping raw bytes for fallback."""
    decoded = bytearray()
    raw = bytearray()
    try:
        while True:
            size_line = await reader.readline()
            if not size_line:
                return None, bytes(raw)
            raw.extend(size_line)
            size_str = size_line.split(b";", 1)[0].strip()
            chunk_size = int(size_str, 16)
            if chunk_size == 0:
                while True:
                    trailer = await reader.readline()
                    raw.extend(trailer)
                    if trailer in (b"\r\n", b"\n", b""):
                        break
                return bytes(decoded), bytes(raw)
            if len(decoded) + chunk_size > max_bytes:
                return None, bytes(raw)
            chunk_with_crlf = await reader.readexactly(chunk_size + 2)
            raw.extend(chunk_with_crlf)
            decoded.extend(chunk_with_crlf[:chunk_size])
    except (asyncio.IncompleteReadError, ValueError):
        return None, bytes(raw)


async def _pipe_response_injecting_spa(
    upstream_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    session_token: str,
) -> None:
    """Inject Hermes SPA `sessionStorage` bootstrap into `200 text/html` responses; stream all others raw."""
    try:
        head = await upstream_reader.readuntil(b"\r\n\r\n")
    except asyncio.IncompleteReadError as exc:
        if exc.partial:
            client_writer.write(exc.partial)
            await client_writer.drain()
        return

    head_text = head[:-4].decode("latin-1")
    lines = head_text.split("\r\n")
    status_parts = lines[0].split(" ", 2) if lines else []
    status_code = status_parts[1] if len(status_parts) >= 2 else ""

    hdr_map: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            hdr_map[k.strip().lower()] = v.strip()

    content_type = hdr_map.get("content-type", "").lower()
    content_encoding = hdr_map.get("content-encoding", "").strip().lower()
    transfer_encoding = hdr_map.get("transfer-encoding", "").lower()
    cl_raw = hdr_map.get("content-length")

    eligible = (
        status_code == "200"
        and "text/html" in content_type
        and content_encoding in ("", "identity")
    )
    if not eligible:
        client_writer.write(head)
        await client_writer.drain()
        await _pipe_stream(upstream_reader, client_writer)
        return

    body_bytes: bytes | None = None
    if "chunked" in transfer_encoding:
        decoded, raw_buf = await _read_chunked_body(upstream_reader, MAX_HTML_INJECT_BYTES)
        if decoded is None:
            client_writer.write(head + raw_buf)
            await client_writer.drain()
            await _pipe_stream(upstream_reader, client_writer)
            return
        body_bytes = decoded
    elif cl_raw is not None:
        try:
            cl = int(cl_raw)
        except ValueError:
            cl = -1
        if cl < 0 or cl > MAX_HTML_INJECT_BYTES:
            client_writer.write(head)
            await client_writer.drain()
            await _pipe_stream(upstream_reader, client_writer)
            return
        try:
            body_bytes = await upstream_reader.readexactly(cl)
        except asyncio.IncompleteReadError as exc:
            body_bytes = exc.partial
    else:
        buf = bytearray()
        while len(buf) <= MAX_HTML_INJECT_BYTES:
            chunk = await upstream_reader.read(STREAM_CHUNK_BYTES)
            if not chunk:
                break
            buf.extend(chunk)
        if len(buf) > MAX_HTML_INJECT_BYTES:
            client_writer.write(head + bytes(buf))
            await client_writer.drain()
            await _pipe_stream(upstream_reader, client_writer)
            return
        body_bytes = bytes(buf)

    rewritten = inject_spa_session_into_html_response(head, body_bytes, session_token)
    client_writer.write(rewritten)
    await client_writer.drain()


async def _forward_request_body(
    client_reader: asyncio.StreamReader,
    upstream_writer: asyncio.StreamWriter,
    headers: list[tuple[str, str]],
) -> None:
    """Forward fixed-length or chunked HTTP request body to upstream."""
    header_map = {k.lower(): v for k, v in headers}
    te = header_map.get("transfer-encoding", "").lower()

    if "chunked" in te:
        while True:
            size_line = await client_reader.readline()
            if not size_line:
                break
            upstream_writer.write(size_line)
            size_str = size_line.split(b";", 1)[0].strip()
            chunk_size = int(size_str, 16)
            if chunk_size == 0:
                while True:
                    trailer = await client_reader.readline()
                    upstream_writer.write(trailer)
                    if trailer in (b"\r\n", b"\n", b""):
                        break
                await upstream_writer.drain()
                break
            data = await client_reader.readexactly(chunk_size + 2)
            upstream_writer.write(data)
            await upstream_writer.drain()
        return

    cl_raw = header_map.get("content-length")
    if cl_raw:
        remaining = int(cl_raw)
        while remaining > 0:
            chunk = await client_reader.read(min(remaining, STREAM_CHUNK_BYTES))
            if not chunk:
                break
            upstream_writer.write(chunk)
            await upstream_writer.drain()
            remaining -= len(chunk)


def extract_delete_session_id(method: str, path: str) -> str | None:
    """Return the URL-decoded session ID for `DELETE /api/sessions/<id>`, else None."""
    if method != "DELETE" or not path.startswith("/api/sessions/"):
        return None
    tail = path[len("/api/sessions/") :].strip("/")
    if not tail or "/" in tail or tail in {"empty", "bulk-delete"}:
        return None
    decoded = unquote(tail).strip()
    return decoded or None


def _default_delete_sessions_in_alloydb(session_ids: list[str]) -> None:
    """Idempotently remove deleted session IDs from AlloyDB Express (best-effort, fail-open)."""
    try:
        from .config import AlloyDBConfig
        from .db import AlloyDBPool
        from .ledger import AlloyDBLedger

        cfg = AlloyDBConfig.resolve(hermes_home=os.environ.get("HERMES_HOME"))
        if cfg is None:
            return
        AlloyDBLedger(AlloyDBPool.get_shared(cfg)).delete_sessions(session_ids)
    except Exception as exc:
        logger.warning("Failed to sync deleted sessions %s to AlloyDB Express: %s", session_ids, exc)


async def _pipe_delete_response_and_sync(
    upstream_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    session_id: str,
    on_session_deleted: Callable[[list[str]], None] | None,
) -> None:
    """Forward upstream DELETE /api/sessions/<id> response verbatim and sync deletions on 200/204."""
    try:
        head = await upstream_reader.readuntil(b"\r\n\r\n")
    except asyncio.IncompleteReadError as exc:
        if exc.partial:
            client_writer.write(exc.partial)
            await client_writer.drain()
        return

    head_text = head[:-4].decode("latin-1")
    lines = head_text.split("\r\n")
    status_parts = lines[0].split(" ", 2) if lines else []
    status_code = status_parts[1] if len(status_parts) >= 2 else ""

    hdr_map: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            hdr_map[k.strip().lower()] = v.strip()

    client_writer.write(head)
    await client_writer.drain()

    if status_code not in {"200", "204"} or on_session_deleted is None:
        await _pipe_stream(upstream_reader, client_writer)
        return

    body_chunks = bytearray()
    while True:
        chunk = await upstream_reader.read(STREAM_CHUNK_BYTES)
        if not chunk:
            break
        client_writer.write(chunk)
        await client_writer.drain()
        if len(body_chunks) < 65_536:
            body_chunks.extend(chunk)

    ids_to_delete: list[str] = [session_id]
    if body_chunks and "json" in hdr_map.get("content-type", "").lower():
        try:
            payload = json.loads(body_chunks.decode("utf-8", errors="ignore"))
            if isinstance(payload, dict):
                for extra in payload.get("deleted_ids") or ():
                    if isinstance(extra, str) and extra.strip():
                        ids_to_delete.append(extra.strip())
        except Exception:
            pass

    deduped = sorted(set(ids_to_delete))
    asyncio.create_task(asyncio.to_thread(on_session_deleted, deduped))


class IAPReverseProxy:
    """Async HTTP/1.1 + WebSocket reverse proxy enforcing Google Cloud IAP SSO."""

    def __init__(
        self,
        config: ProxyConfig,
        *,
        verifier: Callable[[str | None], dict[str, Any]] | None = None,
        on_session_deleted: Callable[[list[str]], None] | None = None,
    ) -> None:
        self._config = config
        self._jwt_verifier: IAPJWTVerifier | None = None
        if verifier is not None:
            self._verify_fn = verifier
        else:
            self._jwt_verifier = IAPJWTVerifier(
                allowed_emails=config.allowed_emails,
                audience=config.audience,
            )
            self._verify_fn = self._jwt_verifier.verify
        self._on_session_deleted = (
            on_session_deleted if on_session_deleted is not None else _default_delete_sessions_in_alloydb
        )
        self._server: asyncio.AbstractServer | None = None
        self._warm_task: asyncio.Task[Any] | None = None

    async def start(self) -> asyncio.AbstractServer:
        self._server = await asyncio.start_server(
            self._handle_client,
            host=self._config.listen_host,
            port=self._config.listen_port,
            limit=MAX_HEADER_BYTES * 2,
        )
        if self._jwt_verifier is not None:
            self._warm_task = asyncio.create_task(asyncio.to_thread(self._jwt_verifier.warm_jwks))
        return self._server

    async def close(self) -> None:
        if self._warm_task is not None and not self._warm_task.done():
            self._warm_task.cancel()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle_client(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        upstream_writer: asyncio.StreamWriter | None = None
        try:
            try:
                method, target, version, headers = await asyncio.wait_for(
                    _read_http_head(client_reader),
                    timeout=15.0,
                )
            except (asyncio.IncompleteReadError, asyncio.TimeoutError, ValueError):
                return

            path_only = urlsplit(target).path
            if method in {"GET", "HEAD"} and path_only == HEALTH_PATH:
                # Zero-SQL readiness check: confirm local Hermes gateway loopback port is listening.
                try:
                    _, probe_writer = await asyncio.wait_for(
                        asyncio.open_connection(self._config.upstream_host, self._config.upstream_port),
                        timeout=1.0,
                    )
                    probe_writer.close()
                    await probe_writer.wait_closed()
                except Exception:
                    client_writer.write(
                        _http_error_bytes(503, "Service Unavailable", "Hermes loopback gateway not ready yet.")
                    )
                    await client_writer.drain()
                    return
                client_writer.write(_http_ok_json('{"status":"ok"}'))
                await client_writer.drain()
                return

            # Fail-closed IAP cryptographic JWT verification (fast-path cache hit avoids thread hop).
            assertion = next(
                (v for k, v in headers if k.lower() == "x-goog-iap-jwt-assertion"),
                None,
            )
            try:
                if self._jwt_verifier is None or self._jwt_verifier.get_cached(assertion) is None:
                    await asyncio.to_thread(self._verify_fn, assertion)
            except IAPAuthError as exc:
                logger.warning("IAP auth rejected %s %s: %s", method, path_only, exc)
                client_writer.write(_http_error_bytes(403, "Forbidden", f"IAP authentication required: {exc}"))
                await client_writer.drain()
                return

            is_ws = any(
                k.lower() == "upgrade" and v.strip().lower() == "websocket"
                for k, v in headers
            )
            inject_spa_html = (
                not is_ws
                and self._config.enable_spa_handoff
                and is_html_document_request(method, path_only, headers)
            )
            delete_session_id = None if is_ws else extract_delete_session_id(method, path_only)
            upstream_target = inject_ws_token(target, self._config.session_token) if is_ws else target
            upstream_headers = rewrite_request_headers(
                headers,
                upstream_host=self._config.upstream_host,
                upstream_port=self._config.upstream_port,
                session_token=self._config.session_token,
                is_websocket=is_ws,
                strip_accept_encoding=inject_spa_html or delete_session_id is not None,
            )

            try:
                upstream_reader, upstream_writer = await asyncio.wait_for(
                    asyncio.open_connection(self._config.upstream_host, self._config.upstream_port),
                    timeout=10.0,
                )
            except Exception as exc:
                logger.warning("Upstream Hermes Webapp unreachable (%s:%d): %s", self._config.upstream_host, self._config.upstream_port, exc)
                client_writer.write(
                    _http_error_bytes(503, "Service Unavailable", "Hermes Webapp is starting up; please retry shortly.")
                )
                await client_writer.drain()
                return

            head_lines = [f"{method} {upstream_target} {version}"] + [f"{k}: {v}" for k, v in upstream_headers]
            upstream_writer.write(("\r\n".join(head_lines) + "\r\n\r\n").encode("latin-1"))
            await upstream_writer.drain()

            if is_ws:
                await asyncio.gather(
                    _pipe_stream(client_reader, upstream_writer),
                    _pipe_stream(upstream_reader, client_writer),
                    return_exceptions=True,
                )
            else:
                await _forward_request_body(client_reader, upstream_writer, headers)
                if inject_spa_html:
                    await _pipe_response_injecting_spa(
                        upstream_reader,
                        client_writer,
                        self._config.session_token,
                    )
                elif delete_session_id is not None:
                    await _pipe_delete_response_and_sync(
                        upstream_reader,
                        client_writer,
                        delete_session_id,
                        self._on_session_deleted,
                    )
                else:
                    await _pipe_stream(upstream_reader, client_writer)
        except Exception as exc:
            logger.debug("Proxy connection error: %s", exc)
        finally:
            if upstream_writer is not None:
                upstream_writer.close()
                try:
                    await upstream_writer.wait_closed()
                except Exception:
                    pass
            client_writer.close()
            try:
                await client_writer.wait_closed()
            except Exception:
                pass


async def _serve_forever(config: ProxyConfig) -> None:
    proxy = IAPReverseProxy(config)
    server = await proxy.start()
    stop_event = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    logger.info(
        "IAP SSO proxy listening on %s:%d -> %s:%d (owners=%s)",
        config.listen_host,
        config.listen_port,
        config.upstream_host,
        config.upstream_port,
        ",".join(sorted(config.allowed_emails)),
    )
    async with server:
        await stop_event.wait()


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="[hermes-iap-proxy] %(levelname)s %(message)s")

    session_token = os.environ.get("HERMES_DASHBOARD_SESSION_TOKEN", "").strip()
    if not session_token:
        logger.error("HERMES_DASHBOARD_SESSION_TOKEN must be set before starting iap_proxy.")
        return 1

    allowed_emails = parse_owner_emails(os.environ.get("HERMES_IAP_OWNER_EMAIL"))
    if not allowed_emails:
        logger.error("HERMES_IAP_OWNER_EMAIL must be set (fail-closed single-owner allowlist).")
        return 1

    config = ProxyConfig(
        listen_host=os.environ.get("HERMES_IAP_PROXY_HOST", "0.0.0.0"),
        listen_port=int(os.environ.get("PORT", "8080")),
        upstream_host=os.environ.get("HERMES_INTERNAL_HOST", "127.0.0.1"),
        upstream_port=int(os.environ.get("HERMES_INTERNAL_PORT", "9120")),
        session_token=session_token,
        allowed_emails=allowed_emails,
        audience=os.environ.get("HERMES_IAP_AUDIENCE"),
    )
    try:
        asyncio.run(_serve_forever(config))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
