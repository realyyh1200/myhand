"""Freeze local images into a session and inline them only when sending to a model."""

from __future__ import annotations

import base64
import hashlib
import re
from pathlib import Path
from typing import Any

IMAGE_EXTS = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp"}
MAX_IMAGE_BYTES = 4_000_000
BLOB_RE = re.compile(r"image-blobs/[A-Za-z0-9_-]{24}\.(png|jpg|gif|webp)")


def detect_mime(raw: bytes) -> str | None:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def freeze_image(
    raw: bytes,
    session: str | Path,
    *,
    mime: str | None = None,
    max_bytes: int = MAX_IMAGE_BYTES,
) -> dict[str, str]:
    """Write image bytes under `session/image-blobs/` and return a stable reference."""
    if not raw:
        raise ValueError("empty image")
    if len(raw) > max_bytes:
        raise ValueError(f"image too large (max {max_bytes} bytes)")
    detected = detect_mime(raw)
    if mime is not None and detected is not None and mime != detected:
        raise ValueError(f"image MIME mismatch: declared {mime}, detected {detected}")
    resolved = mime or detected
    if resolved not in IMAGE_EXTS:
        raise ValueError("unsupported image type; use PNG, JPEG, GIF or WebP")
    blob_dir = Path(session) / "image-blobs"
    blob_dir.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha256(raw).hexdigest()[:24] + IMAGE_EXTS[resolved]
    path = blob_dir / name
    if not path.exists():
        path.write_bytes(raw)
    return {"mime": resolved, "blob": f"image-blobs/{name}"}


def read_image_blob(session: str | Path, ref: dict[str, Any]) -> dict[str, str] | None:
    """Load a frozen blob as an inline `{"mime", "data"}` pair; return None if unusable."""
    blob = str(ref.get("blob") or "")
    mime = str(ref.get("mime") or "")
    if not BLOB_RE.fullmatch(blob) or mime not in IMAGE_EXTS:
        return None
    try:
        raw = (Path(session) / blob).read_bytes()
    except OSError:
        return None
    return {"mime": mime, "data": base64.b64encode(raw).decode("ascii")}


def inline_images(session: str | Path, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Resolve blob references to base64 data for one model call, leaving disk items intact."""
    out: list[dict[str, Any]] = []
    changed = False
    for item in items:
        refs = item.get("images")
        if not refs:
            out.append(item)
            continue
        changed = True
        images = [image for ref in refs if (image := read_image_blob(session, ref)) is not None]
        copied = dict(item)
        if images:
            copied["images"] = images
        else:
            copied.pop("images", None)
        out.append(copied)
    return out if changed else list(items)


def strip_images(items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Remove all image attachments, including image parts pasted into content."""
    removed = 0
    out: list[dict[str, Any]] = []
    for item in items:
        copied = dict(item)
        refs = copied.pop("images", None)
        if refs:
            removed += len(refs)
        content = copied.get("content")
        if isinstance(content, list):
            kept = [p for p in content if isinstance(p, dict) and p.get("type") in {"text", "input_text"}]
            removed += len(content) - len(kept)
            copied["content"] = "".join(str(p.get("text") or "") for p in kept)
        out.append(copied)
    return out, removed
