"""Unit and loopback integration tests for the Google Cloud IAP SSO reverse proxy."""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from hermes_memory_alloydb.iap_proxy import (
    IAPAuthError,
    IAPJWTVerifier,
    IAPReverseProxy,
    ProxyConfig,
    inject_ws_token,
    parse_owner_emails,
    rewrite_request_headers,
)


class TestIAPProxyHelpers(unittest.TestCase):
    def test_parse_owner_emails_strips_user_prefix_and_normalizes(self) -> None:
        parsed = parse_owner_emails("user:Admin@Example.com, dev@example.com ")
        self.assertEqual(parsed, frozenset({"admin@example.com", "dev@example.com"}))
        self.assertEqual(parse_owner_emails(""), frozenset())

    def test_inject_ws_token_appends_without_duplicating(self) -> None:
        self.assertEqual(
            inject_ws_token("/api/ws", "tok123"),
            "/api/ws?token=tok123",
        )
        self.assertEqual(
            inject_ws_token("/api/pty?cols=80", "tok123"),
            "/api/pty?cols=80&token=tok123",
        )
        self.assertEqual(
            inject_ws_token("/api/ws?token=existing", "tok123"),
            "/api/ws?token=existing",
        )

    def test_rewrite_request_headers_injects_session_token_and_rewrites_origin(self) -> None:
        rewritten = rewrite_request_headers(
            [
                ("Host", "hermes.run.app"),
                ("Origin", "https://hermes.run.app"),
                ("Authorization", "Bearer attacker-token"),
                ("X-Goog-IAP-JWT-Assertion", "signed.jwt"),
            ],
            upstream_host="127.0.0.1",
            upstream_port=9120,
            session_token="boot-secret",
            is_websocket=False,
        )
        hdrs = dict(rewritten)
        self.assertEqual(hdrs["Host"], "127.0.0.1:9120")
        self.assertEqual(hdrs["Origin"], "http://127.0.0.1:9120")
        self.assertEqual(hdrs["X-Forwarded-Host"], "hermes.run.app")
        self.assertEqual(hdrs["Authorization"], "Bearer boot-secret")
        self.assertEqual(hdrs["X-Hermes-Session-Token"], "boot-secret")
        self.assertEqual(hdrs["Connection"], "close")

    def test_jwt_verifier_cache_honors_expiration(self) -> None:
        import hashlib
        import time

        v = IAPJWTVerifier(allowed_emails=frozenset({"owner@example.com"}))
        token = "fake.signed.jwt"
        key = hashlib.sha256(token.encode("utf-8")).hexdigest()
        v._verified_cache[key] = ({"email": "owner@example.com"}, time.time() + 120.0)
        self.assertEqual(v.get_cached(token), {"email": "owner@example.com"})
        self.assertEqual(v.verify(token), {"email": "owner@example.com"})

        # Expired entry (within 5s skew window) must be evicted and return None
        v._verified_cache[key] = ({"email": "owner@example.com"}, time.time() + 1.0)
        self.assertIsNone(v.get_cached(token))
        self.assertNotIn(key, v._verified_cache)


class TestIAPProxyIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_proxy_enforces_iap_and_forwards_http_and_websocket(self) -> None:
        captured: list[bytes] = []

        async def fake_upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                head = await reader.readuntil(b"\r\n\r\n")
                captured.append(head)
                if b"Upgrade: websocket" in head:
                    writer.write(
                        b"HTTP/1.1 101 Switching Protocols\r\n"
                        b"Upgrade: websocket\r\n"
                        b"Connection: Upgrade\r\n\r\n"
                    )
                    await writer.drain()
                    frame = await reader.read(64)
                    writer.write(b"ECHO:" + frame)
                    await writer.drain()
                else:
                    body = b"hello-from-hermes"
                    writer.write(
                        f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                        + body
                    )
                    await writer.drain()
            except Exception:
                pass
            finally:
                writer.close()
                await writer.wait_closed()

        upstream_server = await asyncio.start_server(fake_upstream, "127.0.0.1", 0)
        upstream_port = upstream_server.sockets[0].getsockname()[1]

        def fake_verifier(assertion: str | None) -> dict[str, Any]:
            if assertion == "valid-owner-jwt":
                return {"email": "admin@demir.altostrat.com"}
            raise IAPAuthError("invalid or unauthorized jwt")

        proxy = IAPReverseProxy(
            ProxyConfig(
                listen_host="127.0.0.1",
                listen_port=0,
                upstream_host="127.0.0.1",
                upstream_port=upstream_port,
                session_token="ephemeral-boot-token-32chars-xyz",
                allowed_emails=frozenset({"admin@demir.altostrat.com"}),
            ),
            verifier=fake_verifier,
        )
        proxy_server = await proxy.start()
        proxy_port = proxy_server.sockets[0].getsockname()[1]

        async def raw_exchange(req_bytes: bytes, extra_send: bytes = b"") -> bytes:
            r, w = await asyncio.open_connection("127.0.0.1", proxy_port)
            w.write(req_bytes)
            await w.drain()
            if extra_send:
                # Wait briefly for 101 then send frame
                resp_head = await r.readuntil(b"\r\n\r\n")
                w.write(extra_send)
                await w.drain()
                w.write_eof()
                rest = await r.read()
                w.close()
                await w.wait_closed()
                return resp_head + rest
            data = await r.read()
            w.close()
            await w.wait_closed()
            return data

        try:
            # 1. Health endpoint succeeds without JWT when upstream is up
            health = await raw_exchange(b"GET /_iap_proxy/alive HTTP/1.1\r\nHost: localhost\r\n\r\n")
            self.assertIn(b"200 OK", health)
            self.assertIn(b'{"status":"ok"}', health)

            # 2. Missing IAP JWT -> 403 Forbidden (fail-closed)
            no_jwt = await raw_exchange(b"GET / HTTP/1.1\r\nHost: hermes.run.app\r\n\r\n")
            self.assertIn(b"403 Forbidden", no_jwt)

            # 3. Wrong/forged IAP JWT -> 403 Forbidden
            bad_jwt = await raw_exchange(
                b"GET / HTTP/1.1\r\nHost: hermes.run.app\r\nX-Goog-IAP-JWT-Assertion: forged\r\n\r\n"
            )
            self.assertIn(b"403 Forbidden", bad_jwt)

            # 4. Valid IAP JWT on HTML document GET / without boot cookie -> returns SPA sessionStorage handoff
            handoff_resp = await raw_exchange(
                b"GET / HTTP/1.1\r\n"
                b"Host: hermes.run.app\r\n"
                b"Accept: text/html\r\n"
                b"X-Goog-IAP-JWT-Assertion: valid-owner-jwt\r\n\r\n"
            )
            self.assertIn(b"200 OK", handoff_resp)
            self.assertIn(b"hermes.webapp.session.v1:", handoff_resp)
            self.assertIn(b"ephemeral-boot-token-32chars-xyz", handoff_resp)
            self.assertIn(f"Set-Cookie: hermes_iap_boot={proxy.boot_nonce};".encode("ascii"), handoff_resp)

            # 4b. Reload GET / with matching boot cookie -> forwards to upstream & clears one-shot cookie
            reloaded_resp = await raw_exchange(
                b"GET / HTTP/1.1\r\n"
                b"Host: hermes.run.app\r\n"
                b"Accept: text/html\r\n"
                + f"Cookie: hermes_iap_boot={proxy.boot_nonce}\r\n".encode("ascii")
                + b"X-Goog-IAP-JWT-Assertion: valid-owner-jwt\r\n\r\n"
            )
            self.assertIn(b"200 OK", reloaded_resp)
            self.assertIn(b"hello-from-hermes", reloaded_resp)
            self.assertIn(b"Set-Cookie: hermes_iap_boot=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0", reloaded_resp)

            # 5. Valid IAP JWT on /api/status -> forwarded directly with Bearer session token & rewritten Origin
            ok_resp = await raw_exchange(
                b"GET /api/status HTTP/1.1\r\n"
                b"Host: hermes.run.app\r\n"
                b"Origin: https://hermes.run.app\r\n"
                b"X-Goog-IAP-JWT-Assertion: valid-owner-jwt\r\n\r\n"
            )
            self.assertIn(b"200 OK", ok_resp)
            self.assertIn(b"hello-from-hermes", ok_resp)
            last_head = captured[-1]
            self.assertIn(b"Authorization: Bearer ephemeral-boot-token-32chars-xyz", last_head)
            self.assertIn(f"Origin: http://127.0.0.1:{upstream_port}".encode("ascii"), last_head)

            # 6. WebSocket upgrade with valid IAP JWT -> injects ?token= and splices bidirectionally
            ws_resp = await raw_exchange(
                b"GET /api/ws HTTP/1.1\r\n"
                b"Host: hermes.run.app\r\n"
                b"Connection: Upgrade\r\n"
                b"Upgrade: websocket\r\n"
                b"X-Goog-IAP-JWT-Assertion: valid-owner-jwt\r\n\r\n",
                extra_send=b"PING",
            )
            self.assertIn(b"101 Switching Protocols", ws_resp)
            self.assertIn(b"ECHO:PING", ws_resp)
            self.assertIn(b"GET /api/ws?token=ephemeral-boot-token-32chars-xyz HTTP/1.1", captured[-1])
        finally:
            await proxy.close()
            upstream_server.close()
            await upstream_server.wait_closed()


if __name__ == "__main__":
    unittest.main()
