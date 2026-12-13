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
    build_spa_session_script,
    inject_spa_session_into_html_response,
    inject_ws_token,
    is_html_document_request,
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

    def test_is_html_document_request_allows_non_document_sec_fetch_dest(self) -> None:
        self.assertTrue(
            is_html_document_request(
                "GET",
                "/",
                [("Accept", "*/*"), ("Sec-Fetch-Dest", "empty")],
            )
        )
        self.assertTrue(
            is_html_document_request(
                "GET",
                "/sessions/123",
                [("Accept", "text/html,application/xhtml+xml")],
            )
        )
        self.assertFalse(is_html_document_request("GET", "/api/status", [("Accept", "text/html")]))
        self.assertFalse(is_html_document_request("GET", "/assets/app.js", [("Accept", "text/html")]))
        self.assertFalse(
            is_html_document_request(
                "GET",
                "/",
                [("Accept", "text/html"), ("Upgrade", "websocket")],
            )
        )

    def test_rewrite_request_headers_injects_session_token_and_rewrites_origin(self) -> None:
        rewritten = rewrite_request_headers(
            [
                ("Host", "hermes.run.app"),
                ("Origin", "https://hermes.run.app"),
                ("Authorization", "Bearer attacker-token"),
                ("Accept-Encoding", "gzip, br"),
                ("If-None-Match", '"abc"'),
                ("X-Goog-IAP-JWT-Assertion", "signed.jwt"),
            ],
            upstream_host="127.0.0.1",
            upstream_port=9120,
            session_token="boot-secret",
            is_websocket=False,
            strip_accept_encoding=True,
        )
        hdrs = dict(rewritten)
        self.assertEqual(hdrs["Host"], "127.0.0.1:9120")
        self.assertEqual(hdrs["Origin"], "http://127.0.0.1:9120")
        self.assertEqual(hdrs["X-Forwarded-Host"], "hermes.run.app")
        self.assertEqual(hdrs["Authorization"], "Bearer boot-secret")
        self.assertEqual(hdrs["X-Hermes-Session-Token"], "boot-secret")
        self.assertEqual(hdrs["Connection"], "close")
        self.assertNotIn("Accept-Encoding", hdrs)
        self.assertNotIn("If-None-Match", hdrs)

    def test_inject_spa_session_updates_csp_script_src_without_touching_script_src_attr(self) -> None:
        script_tag, csp_hash = build_spa_session_script("tok-abc-123")
        raw_head = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/html; charset=utf-8\r\n"
            b"Content-Security-Policy: default-src 'none'; script-src 'self' 'sha256-existing'; script-src-attr 'none'\r\n"
            b"ETag: \"v1\"\r\n"
            b"Content-Length: 99\r\n"
            b"\r\n"
        )
        raw_body = b"<!doctype html><html><head><title>Hermes</title></head><body>ok</body></html>"
        rewritten = inject_spa_session_into_html_response(raw_head, raw_body, "tok-abc-123")
        head_part, body_part = rewritten.split(b"\r\n\r\n", 1)
        head_str = head_part.decode("latin-1")

        self.assertIn(f"<head>{script_tag}<title>Hermes</title>".encode("utf-8"), body_part)
        self.assertIn(f"script-src 'self' 'sha256-existing' {csp_hash}; script-src-attr 'none'", head_str)
        self.assertIn(f"Content-Length: {len(body_part)}", head_str)
        self.assertIn("Cache-Control: no-store", head_str)
        self.assertNotIn("ETag:", head_str)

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
                first_line = head.split(b"\r\n", 1)[0].decode("latin-1")
                path = first_line.split(" ")[1]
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
                elif path == "/":
                    html = (
                        b'<!doctype html><html><head><script>window.__HERMES_UI_SURFACE__="webapp";</script></head>'
                        b"<body>hello-from-hermes</body></html>"
                    )
                    writer.write(
                        (
                            "HTTP/1.1 200 OK\r\n"
                            "Content-Type: text/html; charset=utf-8\r\n"
                            "Content-Security-Policy: default-src 'none'; script-src 'self' 'sha256-existing'; script-src-attr 'none'\r\n"
                            f"Content-Length: {len(html)}\r\n"
                            "Connection: close\r\n\r\n"
                        ).encode("ascii")
                        + html
                    )
                    await writer.drain()
                elif path == "/chunked":
                    part1 = b"<!doctype html><html><head>"
                    part2 = b"</head><body>chunked-hermes</body></html>"
                    writer.write(
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: text/html; charset=utf-8\r\n"
                        b"Transfer-Encoding: chunked\r\n"
                        b"Connection: close\r\n\r\n"
                        + f"{len(part1):x}\r\n".encode("ascii")
                        + part1
                        + b"\r\n"
                        + f"{len(part2):x}\r\n".encode("ascii")
                        + part2
                        + b"\r\n0\r\n\r\n"
                    )
                    await writer.drain()
                else:
                    body = b"hello-from-hermes"
                    writer.write(
                        (
                            "HTTP/1.1 200 OK\r\n"
                            "Content-Type: text/plain; charset=utf-8\r\n"
                            f"Content-Length: {len(body)}\r\n"
                            "Connection: close\r\n\r\n"
                        ).encode("ascii")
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
                return {"email": "owner@example.com"}
            raise IAPAuthError("invalid or unauthorized jwt")

        session_token = "ephemeral-boot-token-32chars-xyz"
        proxy = IAPReverseProxy(
            ProxyConfig(
                listen_host="127.0.0.1",
                listen_port=0,
                upstream_host="127.0.0.1",
                upstream_port=upstream_port,
                session_token=session_token,
                allowed_emails=frozenset({"owner@example.com"}),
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

            # 4. Single-request GET / -> directly injects sessionStorage script + SHA-256 CSP hash (zero cookies/reload)
            expected_script, expected_hash = build_spa_session_script(session_token)
            doc_resp = await raw_exchange(
                b"GET / HTTP/1.1\r\n"
                b"Host: hermes.run.app\r\n"
                b"Accept: text/html\r\n"
                b"Accept-Encoding: gzip, br\r\n"
                b"Sec-Fetch-Dest: empty\r\n"
                b"X-Goog-IAP-JWT-Assertion: valid-owner-jwt\r\n\r\n"
            )
            doc_head, doc_body = doc_resp.split(b"\r\n\r\n", 1)
            self.assertIn(b"200 OK", doc_head)
            self.assertIn(b"hello-from-hermes", doc_body)
            self.assertIn(f"<head>{expected_script}".encode("utf-8"), doc_body)
            self.assertIn(
                f"script-src 'self' 'sha256-existing' {expected_hash}; script-src-attr 'none'".encode("ascii"),
                doc_head,
            )
            self.assertIn(f"Content-Length: {len(doc_body)}".encode("ascii"), doc_head)
            self.assertIn(b"Cache-Control: no-store", doc_head)
            self.assertNotIn(b"Set-Cookie:", doc_head)
            self.assertNotIn(b"Accept-Encoding", captured[-1])

            # 4b. Chunked HTML response is decoded, injected, and emitted with exact Content-Length
            chunked_resp = await raw_exchange(
                b"GET /chunked HTTP/1.1\r\n"
                b"Host: hermes.run.app\r\n"
                b"Accept: text/html\r\n"
                b"X-Goog-IAP-JWT-Assertion: valid-owner-jwt\r\n\r\n"
            )
            chunked_head, chunked_body = chunked_resp.split(b"\r\n\r\n", 1)
            self.assertIn(b"200 OK", chunked_head)
            self.assertIn(b"chunked-hermes", chunked_body)
            self.assertIn(expected_script.encode("utf-8"), chunked_body)
            self.assertIn(f"Content-Length: {len(chunked_body)}".encode("ascii"), chunked_head)
            self.assertNotIn(b"Transfer-Encoding:", chunked_head)

            # 4c. Non-HTML response on candidate GET path passes through unmodified
            raw_resp = await raw_exchange(
                b"GET /plain HTTP/1.1\r\n"
                b"Host: hermes.run.app\r\n"
                b"Accept: text/html\r\n"
                b"X-Goog-IAP-JWT-Assertion: valid-owner-jwt\r\n\r\n"
            )
            self.assertIn(b"200 OK", raw_resp)
            self.assertTrue(raw_resp.endswith(b"hello-from-hermes"))
            self.assertNotIn(b"hermes.webapp.session.v1:", raw_resp)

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

    async def test_delete_session_proxy_syncs_alloydb_on_200_and_skips_404(self) -> None:
        from hermes_memory_alloydb.iap_proxy import extract_delete_session_id

        self.assertEqual(extract_delete_session_id("DELETE", "/api/sessions/local-abc"), "local-abc")
        self.assertEqual(extract_delete_session_id("DELETE", "/api/sessions/local%2Dabc"), "local-abc")
        self.assertIsNone(extract_delete_session_id("DELETE", "/api/sessions/empty"))
        self.assertIsNone(extract_delete_session_id("DELETE", "/api/sessions/bulk-delete"))
        self.assertIsNone(extract_delete_session_id("GET", "/api/sessions/local-abc"))

        synced: list[list[str]] = []

        async def fake_upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                head = await reader.readuntil(b"\r\n\r\n")
                first_line = head.split(b"\r\n", 1)[0].decode("latin-1")
                if "/api/sessions/local-ok" in first_line:
                    body = b'{"ok":true,"deleted_ids":["local-ok","local-child"]}'
                    writer.write(
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: application/json\r\n"
                        + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                        + body
                    )
                else:
                    body = b'{"detail":"not_found"}'
                    writer.write(
                        b"HTTP/1.1 404 Not Found\r\n"
                        b"Content-Type: application/json\r\n"
                        + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                        + body
                    )
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        upstream_server = await asyncio.start_server(fake_upstream, "127.0.0.1", 0)
        upstream_port = upstream_server.sockets[0].getsockname()[1]

        def fake_verifier(assertion: str | None) -> dict[str, str]:
            if assertion == "valid-owner-jwt":
                return {"email": "owner@example.com"}
            raise IAPAuthError("invalid")

        proxy = IAPReverseProxy(
            ProxyConfig(
                listen_host="127.0.0.1",
                listen_port=0,
                upstream_host="127.0.0.1",
                upstream_port=upstream_port,
                session_token="ephemeral-boot-token-32chars-xyz",
                allowed_emails=frozenset({"owner@example.com"}),
            ),
            verifier=fake_verifier,
            on_session_deleted=lambda ids: synced.append(ids),
        )
        server = await proxy.start()
        proxy_port = server.sockets[0].getsockname()[1]
        try:
            async def send_req(raw: bytes) -> bytes:
                r, w = await asyncio.open_connection("127.0.0.1", proxy_port)
                w.write(raw)
                await w.drain()
                data = await r.read()
                w.close()
                await w.wait_closed()
                return data

            resp_ok = await send_req(
                b"DELETE /api/sessions/local-ok?profile=default HTTP/1.1\r\n"
                b"Host: hermes.example.com\r\n"
                b"X-Goog-IAP-JWT-Assertion: valid-owner-jwt\r\n\r\n"
            )
            self.assertIn(b"200 OK", resp_ok)
            await asyncio.sleep(0.05)
            self.assertEqual(synced, [["local-child", "local-ok"]])

            resp_404 = await send_req(
                b"DELETE /api/sessions/local-missing?profile=default HTTP/1.1\r\n"
                b"Host: hermes.example.com\r\n"
                b"X-Goog-IAP-JWT-Assertion: valid-owner-jwt\r\n\r\n"
            )
            self.assertIn(b"404 Not Found", resp_404)
            await asyncio.sleep(0.05)
            self.assertEqual(synced, [["local-child", "local-ok"]])
        finally:
            await proxy.close()
            upstream_server.close()
            await upstream_server.wait_closed()


if __name__ == "__main__":
    unittest.main()

