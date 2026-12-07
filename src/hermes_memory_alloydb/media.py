"""Payload gate for >64 KB binary media.

Enforces the AlloyDB Express 20 GB storage hygiene invariant:
  - Never store binary blobs (`BYTEA` or >64 KB base64 `data:` URIs) in Postgres.
  - Default mode (zero-GCS): strip oversized data URIs into deterministic SHA-256
    stubs recorded as `status = 'STUB_ONLY'` in `hermes_media_objects`.
  - Optional GCS mode (`gcs_bucket` configured): upload binary bytes via the GCS
    API (never FUSE) into `gs://<bucket>/<prefix>/<tenant>/<sha256>.<ext>` and
    replace the inline payload with a compact `gcs_uri` pointer (`status = 'READY'`).
"""

from __future__ import annotations

import base64
import hashlib
import mimetypes
import re
from dataclasses import dataclass
from typing import Any, Callable

DATA_URI_RE = re.compile(
    r"data:(?P<mime>[a-zA-Z0-9.+_-]+/[a-zA-Z0-9.+_-]+);base64,(?P<b64>[A-Za-z0-9+/=\s]+)"
)


@dataclass(frozen=True)
class MediaRecord:
    """Metadata row written to `hermes_media_objects`."""

    object_sha256: str
    status: str  # 'STUB_ONLY' | 'UPLOADING' | 'READY' | 'FAILED'
    gcs_uri: str | None
    content_type: str
    byte_size: int
    summary_text: str | None = None


UploaderFn = Callable[[str, str, bytes, str], str]


def _default_gcs_uploader(bucket_name: str, object_name: str, data: bytes, content_type: str) -> str:
    """Upload bytes to GCS using the official google-cloud-storage SDK (API, not FUSE)."""
    try:
        from google.cloud import storage  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "GCS media offload is configured (gcs_bucket is set), but "
            "'google-cloud-storage' is not installed. Install with: "
            "pip install 'hermes-memory-alloydb[gcs]'"
        ) from exc

    client = storage.Client()
    bucket = client.bucket(bucket_name)
    blob = bucket.blob(object_name)
    blob.upload_from_string(data, content_type=content_type)
    return f"gs://{bucket_name}/{object_name}"


def _guess_ext(content_type: str) -> str:
    ext = mimetypes.guess_extension(content_type, strict=False)
    if ext:
        return ext.lstrip(".")
    subtype = content_type.split("/", 1)[-1].split("+", 1)[0]
    return re.sub(r"[^a-zA-Z0-9]", "", subtype) or "bin"


def sanitize_and_gate_content(
    text: str,
    *,
    tenant_profile: str,
    max_inline_bytes: int = 65_536,
    gcs_bucket: str | None = None,
    gcs_prefix: str = "hermes-media",
    uploader: UploaderFn | None = None,
) -> tuple[str, list[MediaRecord]]:
    """Scan text for oversized base64 `data:` URIs (> `max_inline_bytes`).

    Returns `(sanitized_text, media_records)`. Small payloads (<= `max_inline_bytes`)
    pass through unchanged.
    """
    if not text or "data:" not in text or ";base64," not in text:
        return text, []

    records: list[MediaRecord] = []
    upload_fn = uploader or _default_gcs_uploader

    def _replace(match: re.Match[str]) -> str:
        mime = match.group("mime").lower()
        b64_compact = re.sub(r"\s+", "", match.group("b64"))
        # Estimate decoded size before decoding huge strings unnecessarily.
        est_bytes = (len(b64_compact) * 3) // 4
        if est_bytes <= max_inline_bytes:
            return match.group(0)

        try:
            raw_bytes = base64.b64decode(b64_compact, validate=False)
        except Exception:
            raw_bytes = b64_compact.encode("utf-8")

        byte_size = len(raw_bytes)
        if byte_size <= max_inline_bytes:
            return match.group(0)

        digest = hashlib.sha256(raw_bytes).hexdigest()
        ext = _guess_ext(mime)

        if gcs_bucket:
            safe_tenant = re.sub(r"[^a-zA-Z0-9._-]", "_", tenant_profile)
            object_name = f"{gcs_prefix.strip('/')}/{safe_tenant}/{digest}.{ext}"
            try:
                gcs_uri = upload_fn(gcs_bucket, object_name, raw_bytes, mime)
                records.append(
                    MediaRecord(
                        object_sha256=digest,
                        status="READY",
                        gcs_uri=gcs_uri,
                        content_type=mime,
                        byte_size=byte_size,
                    )
                )
                return f"[media-offloaded gcs_uri={gcs_uri} content_type={mime} bytes={byte_size} sha256={digest[:16]}]"
            except Exception as exc:
                records.append(
                    MediaRecord(
                        object_sha256=digest,
                        status="FAILED",
                        gcs_uri=None,
                        content_type=mime,
                        byte_size=byte_size,
                        summary_text=f"upload_error: {exc}",
                    )
                )
                return f"[media-upload-failed content_type={mime} bytes={byte_size} sha256={digest[:16]}]"

        records.append(
            MediaRecord(
                object_sha256=digest,
                status="STUB_ONLY",
                gcs_uri=None,
                content_type=mime,
                byte_size=byte_size,
            )
        )
        return f"[media-omitted-zero-gcs content_type={mime} bytes={byte_size} sha256={digest[:16]}]"

    sanitized = DATA_URI_RE.sub(_replace, text)
    return sanitized, records


def extract_text_and_gate_message(
    message: dict[str, Any],
    *,
    tenant_profile: str,
    max_inline_bytes: int = 65_536,
    gcs_bucket: str | None = None,
    gcs_prefix: str = "hermes-media",
    uploader: UploaderFn | None = None,
) -> tuple[str, list[MediaRecord]]:
    """Extract normalized text from an OpenAI-style message dict and gate >64 KB media."""
    content = message.get("content")
    all_records: list[MediaRecord] = []

    if isinstance(content, str):
        return sanitize_and_gate_content(
            content,
            tenant_profile=tenant_profile,
            max_inline_bytes=max_inline_bytes,
            gcs_bucket=gcs_bucket,
            gcs_prefix=gcs_prefix,
            uploader=uploader,
        )

    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                cleaned, recs = sanitize_and_gate_content(
                    block,
                    tenant_profile=tenant_profile,
                    max_inline_bytes=max_inline_bytes,
                    gcs_bucket=gcs_bucket,
                    gcs_prefix=gcs_prefix,
                    uploader=uploader,
                )
                parts.append(cleaned)
                all_records.extend(recs)
            elif isinstance(block, dict):
                btype = block.get("type", "")
                if btype == "text" and isinstance(block.get("text"), str):
                    cleaned, recs = sanitize_and_gate_content(
                        block["text"],
                        tenant_profile=tenant_profile,
                        max_inline_bytes=max_inline_bytes,
                        gcs_bucket=gcs_bucket,
                        gcs_prefix=gcs_prefix,
                        uploader=uploader,
                    )
                    parts.append(cleaned)
                    all_records.extend(recs)
                elif btype == "image_url":
                    img = block.get("image_url")
                    url = img.get("url", "") if isinstance(img, dict) else str(img or "")
                    cleaned, recs = sanitize_and_gate_content(
                        url,
                        tenant_profile=tenant_profile,
                        max_inline_bytes=max_inline_bytes,
                        gcs_bucket=gcs_bucket,
                        gcs_prefix=gcs_prefix,
                        uploader=uploader,
                    )
                    parts.append(f"[image: {cleaned}]")
                    all_records.extend(recs)
                else:
                    parts.append(str(block))
        return "\n".join(parts), all_records

    if content is None:
        return "", []
    return str(content), []
