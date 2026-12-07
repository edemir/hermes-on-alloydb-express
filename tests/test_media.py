"""Unit tests for the >64 KB media payload gate (zero-GCS default + optional GCS offload)."""

from __future__ import annotations

import base64
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from hermes_memory_alloydb.media import extract_text_and_gate_message, sanitize_and_gate_content


class TestMediaPayloadGate(unittest.TestCase):
    def test_small_data_uri_passes_unchanged(self) -> None:
        small_b64 = base64.b64encode(b"tiny-png-bytes").decode("ascii")
        text = f"Here is an icon: data:image/png;base64,{small_b64}"
        cleaned, records = sanitize_and_gate_content(text, tenant_profile="alice")
        self.assertEqual(cleaned, text)
        self.assertEqual(records, [])

    def test_oversized_data_uri_zero_gcs_default_stubs_cleanly(self) -> None:
        raw = b"\x89PNG" + (b"A" * 70_000)
        big_b64 = base64.b64encode(raw).decode("ascii")
        text = f"Screenshot: data:image/png;base64,{big_b64} done"

        cleaned, records = sanitize_and_gate_content(text, tenant_profile="alice", gcs_bucket=None)
        self.assertNotIn(big_b64, cleaned)
        self.assertIn("[media-omitted-zero-gcs", cleaned)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].status, "STUB_ONLY")
        self.assertIsNone(records[0].gcs_uri)
        self.assertEqual(records[0].byte_size, len(raw))
        self.assertEqual(records[0].content_type, "image/png")

    def test_oversized_data_uri_optional_gcs_offload(self) -> None:
        raw = b"%PDF-1.7" + (b"B" * 80_000)
        big_b64 = base64.b64encode(raw).decode("ascii")
        uploaded: list[tuple[str, str, int, str]] = []

        def fake_uploader(bucket: str, obj: str, data: bytes, ctype: str) -> str:
            uploaded.append((bucket, obj, len(data), ctype))
            return f"gs://{bucket}/{obj}"

        msg = {
            "role": "user",
            "content": [
                {"type": "text", "text": "Review this PDF"},
                {"type": "image_url", "image_url": {"url": f"data:application/pdf;base64,{big_b64}"}},
            ],
        }
        cleaned, records = extract_text_and_gate_message(
            msg,
            tenant_profile="team-ops",
            gcs_bucket="corp-hermes-media",
            gcs_prefix="assets",
            uploader=fake_uploader,
        )
        self.assertEqual(len(uploaded), 1)
        self.assertEqual(uploaded[0][0], "corp-hermes-media")
        self.assertTrue(uploaded[0][1].startswith("assets/team-ops/"))
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].status, "READY")
        self.assertTrue(records[0].gcs_uri and records[0].gcs_uri.startswith("gs://corp-hermes-media/assets/team-ops/"))
        self.assertIn("media-offloaded", cleaned)
        self.assertNotIn(big_b64, cleaned)

    def test_gcs_upload_failure_degrades_gracefully(self) -> None:
        raw = b"X" * 70_000
        big_b64 = base64.b64encode(raw).decode("ascii")

        def failing_uploader(bucket: str, obj: str, data: bytes, ctype: str) -> str:
            raise OSError("network unreachable")

        cleaned, records = sanitize_and_gate_content(
            f"data:image/jpeg;base64,{big_b64}",
            tenant_profile="alice",
            gcs_bucket="corp-hermes-media",
            uploader=failing_uploader,
        )
        self.assertIn("media-upload-failed", cleaned)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].status, "FAILED")
        self.assertIsNone(records[0].gcs_uri)


if __name__ == "__main__":
    unittest.main()
