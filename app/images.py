"""Validation and re-encoding for organisation logos and banners.

Uploads are identified by magic bytes (never by the client's content type or filename). Only PNG,
JPEG and WebP are accepted; SVG and everything else is refused. Dimensions are read from the file
header before any decoding, so oversized or tiny images are rejected cheaply and decompression
bombs never reach the decoder. With Pillow installed the image is re-encoded to WebP at a fixed
size with EXIF and other metadata dropped.
"""

from __future__ import annotations

import io
import struct
from dataclasses import dataclass

from .config import get_settings

try:
    from PIL import Image, ImageOps
except ImportError:  # pragma: no cover - depends on the environment
    Image = None
    ImageOps = None

MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_SIDE = 12000
MAX_PIXELS = 40_000_000

# kind -> (minimum width, minimum height, output width, output height)
IMAGE_SPECS = {
    "logo": (128, 128, 512, 512),
    "avatar": (96, 96, 400, 400),
    "banner": (1200, 300, 1600, 400),
}

CONTENT_TYPES = {"png": "image/png", "jpeg": "image/jpeg", "webp": "image/webp"}


class ImageRejected(ValueError):
    def __init__(self, message: str, status_code: int = 422):
        super().__init__(message)
        self.status_code = status_code


@dataclass
class ProcessedImage:
    content: bytes
    content_type: str
    extension: str
    width: int
    height: int


def sniff_format(content: bytes) -> str | None:
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if content.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "webp"
    return None


def _png_size(content: bytes) -> tuple[int, int] | None:
    if len(content) < 24 or content[12:16] != b"IHDR":
        return None
    return struct.unpack(">II", content[16:24])


def _jpeg_size(content: bytes) -> tuple[int, int] | None:
    index = 2
    length = len(content)
    while index + 4 <= length:
        if content[index] != 0xFF:
            index += 1
            continue
        marker = content[index + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7 or marker == 0xFF:
            index += 1 if marker == 0xFF else 2
            continue
        if marker == 0xD9:
            return None
        segment = struct.unpack(">H", content[index + 2:index + 4])[0]
        if segment < 2:
            return None
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            if index + 9 > length:
                return None
            height, width = struct.unpack(">HH", content[index + 5:index + 9])
            return width, height
        index += 2 + segment
    return None


def _webp_size(content: bytes) -> tuple[int, int] | None:
    if len(content) < 30:
        return None
    chunk = content[12:16]
    if chunk == b"VP8 ":
        if content[23:26] != b"\x9d\x01\x2a":
            return None
        width, height = struct.unpack("<HH", content[26:30])
        return width & 0x3FFF, height & 0x3FFF
    if chunk == b"VP8L":
        if content[20] != 0x2F:
            return None
        bits = int.from_bytes(content[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    if chunk == b"VP8X":
        width = int.from_bytes(content[24:27], "little") + 1
        height = int.from_bytes(content[27:30], "little") + 1
        return width, height
    return None


def header_dimensions(content: bytes, image_format: str) -> tuple[int, int] | None:
    return {"png": _png_size, "jpeg": _jpeg_size, "webp": _webp_size}[image_format](content)


def pillow_available() -> bool:
    return Image is not None


def process_image(content: bytes, kind: str) -> ProcessedImage:
    """Validate an uploaded logo/banner and return the bytes to store."""
    if kind not in IMAGE_SPECS:
        raise ValueError(f"Unknown image kind: {kind}")
    min_w, min_h, out_w, out_h = IMAGE_SPECS[kind]
    if not content:
        raise ImageRejected("The uploaded file is empty")
    if len(content) > MAX_IMAGE_BYTES:
        raise ImageRejected("Images must be 5MB or smaller", 413)
    image_format = sniff_format(content)
    if not image_format:
        raise ImageRejected("Upload a PNG, JPEG or WebP image", 415)
    size = header_dimensions(content, image_format)
    if not size:
        raise ImageRejected("The image could not be read")
    width, height = size
    if width < min_w or height < min_h:
        raise ImageRejected(f"The {kind} must be at least {min_w}x{min_h} pixels")
    if width > MAX_SIDE or height > MAX_SIDE or width * height > MAX_PIXELS:
        raise ImageRejected("The image dimensions are too large")

    if Image is None:
        if get_settings().app_env.lower() == "production":
            raise RuntimeError("Pillow is required to process images in production")
        # Development fallback: validated but not re-encoded.
        return ProcessedImage(content, CONTENT_TYPES[image_format], image_format, width, height)

    try:
        with Image.open(io.BytesIO(content)) as opened:
            if (opened.format or "").lower() not in {"png", "jpeg", "webp"}:
                raise ImageRejected("Upload a PNG, JPEG or WebP image", 415)
            opened.load()
            image = ImageOps.exif_transpose(opened)
            image = image.convert("RGBA" if image.mode in {"RGBA", "LA", "P"} else "RGB")
            fitted = ImageOps.fit(image, (out_w, out_h), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
            fitted.info = {}  # drop EXIF/XMP/ICC carried over from the source
            buffer = io.BytesIO()
            fitted.save(buffer, format="WEBP", quality=86, method=6, exif=b"")
    except ImageRejected:
        raise
    except Exception as exc:
        raise ImageRejected("The image could not be read") from exc
    return ProcessedImage(buffer.getvalue(), "image/webp", "webp", out_w, out_h)
