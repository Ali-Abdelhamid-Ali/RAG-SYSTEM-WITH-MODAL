"""Turn any question image a student sends into the one image MedMO actually reads (platform).

MedMO-8B (arXiv 2602.06965, Qwen3-VL processor) reads 2D images: its examples
are PNG/JPEG, its processor opens whatever PIL opens, and it scales every image
to at most ``max_pixels`` (1,638,400) in 32x32-pixel units (patch 16, merge 2).
DICOM and 3D volumes it does not read.  So, before an image is referenced,
stored or sent, ``prepare_question_image``:

* accepts PNG, JPEG, WebP, BMP, TIFF and GIF (first frame) by their magic
  bytes, and DICOM (``DICM`` at byte 128): one 2D frame (the middle one of a
  multi-frame file), the file's modality and VOI windowing (min-max without
  one), ``MONOCHROME1`` inverted;
* applies the photo's EXIF orientation, flattens transparency onto white;
* resizes exactly as the processor would (``smart_resize``: both sides whole
  multiples of 32, the area within ``[min_pixels, max_pixels]``, the aspect
  kept), so no pixel the model would discard is sent;
* writes it **lossless** (2026-11-04, owner): one PNG with no metadata --
  grayscale (``L``) when the image has no colour, which the processor turns
  back into the very same RGB pixels -- so the model reads exactly what its
  own processor makes of the original (the official MedMO example reads the
  file as it is).  Only a PNG larger than ``max_lossless_bytes`` (a colour
  photo) falls back to one baseline RGB JPEG at ``jpeg_quality``, so four
  images still fit the GPU server's request (measured 2026-11-04 on a chest
  X-ray: JPEG q90 differed from the processor's own resize by 2.1/255 on
  average and 45/255 at most; the PNG differs by 0).

The same input always gives the same bytes (one Pillow build), so a stored
reference's sha256 still proves the image the dispatcher reads again.  The
resize also keeps a phone photo small: the GPU server waits only seconds for
a request body (the 2026-11-03 chest X-ray failed with 408 as a 762 KB PNG).
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from io import BytesIO
from typing import Literal

from scr.prompt_budget import (
    MEDMO_QWEN_MAX_PIXELS,
    MEDMO_QWEN_MERGE_SIZE,
    MEDMO_QWEN_MIN_PIXELS,
    MEDMO_QWEN_PATCH_SIZE,
)

__all__ = [
    "IMAGE_SOURCE_FORMATS",
    "PREPARED_IMAGE_MEDIA_TYPE",
    "ImageInputRefused",
    "ImageInputSettings",
    "detect_image_source_format",
    "prepare_question_image",
    "smart_resize",
]

ImageSourceFormat = Literal["png", "jpeg", "webp", "bmp", "tiff", "gif", "dicom"]
IMAGE_SOURCE_FORMATS: frozenset[str] = frozenset({"png", "jpeg", "webp", "bmp", "tiff", "gif", "dicom"})
#: The fallback type of a prepared image; a prepared image is a PNG unless it
#: exceeds ``max_lossless_bytes``.  Read the real type with
#: ``scr.shared.image_type.sniff_image_media_type``.  (The retired bridge
#: reader still names this constant; it is switched off and left as it is.)
PREPARED_IMAGE_MEDIA_TYPE = "image/jpeg"
#: Four lossless images of this size still fit the GPU server's 14 MiB chat
#: body once base64-encoded (``MAX_CHAT_REQUEST_BYTES``).
_DEFAULT_MAX_LOSSLESS_BYTES = 2_621_440
#: The processor's resize unit: one merged visual token covers 32x32 pixels.
_RESIZE_FACTOR = MEDMO_QWEN_PATCH_SIZE * MEDMO_QWEN_MERGE_SIZE
#: Qwen's own guard against a degenerate strip.
_MAX_ASPECT_RATIO = 200
#: Pillow's decompression-bomb ceiling for a decoded source image.
_MAX_DECODED_PIXELS = 100_000_000


class ImageInputRefused(ValueError):
    """Not an image the model can read (unknown format, too large, unreadable, compressed DICOM)."""


@dataclass(frozen=True, slots=True)
class ImageInputSettings:
    """``QUESTION_IMAGE_*``, read once at the edge."""

    max_pixels: int = MEDMO_QWEN_MAX_PIXELS
    min_pixels: int = MEDMO_QWEN_MIN_PIXELS
    #: The JPEG fallback's quality (a colour photo too large to send lossless).
    jpeg_quality: int = 95
    #: The raw upload a student may send (a DICOM file is far larger than its JPEG).
    max_input_bytes: int = 25 * 1024 * 1024
    #: The largest lossless PNG sent; ``0`` always sends the JPEG.
    max_lossless_bytes: int = _DEFAULT_MAX_LOSSLESS_BYTES

    def __post_init__(self) -> None:
        if not MEDMO_QWEN_MIN_PIXELS <= self.min_pixels <= self.max_pixels <= MEDMO_QWEN_MAX_PIXELS:
            raise ValueError("QUESTION_IMAGE pixel limits must lie within the model's own limits")
        if not 50 <= self.jpeg_quality <= 95:
            raise ValueError("QUESTION_IMAGE_JPEG_QUALITY must be 50..95")
        if not 1 <= self.max_input_bytes <= 100 * 1024 * 1024:
            raise ValueError("QUESTION_IMAGE_MAX_INPUT_BYTES must be 1 byte..100 MiB")
        if not 0 <= self.max_lossless_bytes <= 10 * 1024 * 1024:
            raise ValueError("QUESTION_IMAGE_MAX_LOSSLESS_BYTES must be 0..10 MiB")

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "ImageInputSettings":
        env = os.environ if environ is None else environ

        def number(name: str, default: int) -> int:
            raw = (env.get(name) or "").strip()
            if not raw:
                return default
            if not raw.isdigit():
                raise ValueError(f"{name} must be a whole number")
            return int(raw)

        return cls(
            max_pixels=number("QUESTION_IMAGE_MAX_PIXELS", MEDMO_QWEN_MAX_PIXELS),
            min_pixels=MEDMO_QWEN_MIN_PIXELS,
            jpeg_quality=number("QUESTION_IMAGE_JPEG_QUALITY", 95),
            max_input_bytes=number("QUESTION_IMAGE_MAX_INPUT_BYTES", 25 * 1024 * 1024),
            max_lossless_bytes=number("QUESTION_IMAGE_MAX_LOSSLESS_BYTES", _DEFAULT_MAX_LOSSLESS_BYTES),
        )


def detect_image_source_format(content: bytes) -> ImageSourceFormat | None:
    """The source format from its magic bytes; never from a name or a header."""

    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if content.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "webp"
    if content.startswith(b"BM"):
        return "bmp"
    if content.startswith((b"II*\x00", b"MM\x00*")):
        return "tiff"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(content) >= 132 and content[128:132] == b"DICM":
        return "dicom"
    return None


def smart_resize(height: int, width: int, *, min_pixels: int, max_pixels: int,
                 factor: int = _RESIZE_FACTOR) -> tuple[int, int]:
    """Qwen2-VL's ``smart_resize``: multiples of ``factor``, area in ``[min_pixels, max_pixels]``."""

    if height < 1 or width < 1:
        raise ImageInputRefused("the image has no pixels")
    if max(height, width) / min(height, width) > _MAX_ASPECT_RATIO:
        raise ImageInputRefused("the image is too narrow to read")
    h_bar = max(factor, round(height / factor) * factor)
    w_bar = max(factor, round(width / factor) * factor)
    if h_bar * w_bar > max_pixels:
        beta = math.sqrt((height * width) / max_pixels)
        h_bar = max(factor, math.floor(height / beta / factor) * factor)
        w_bar = max(factor, math.floor(width / beta / factor) * factor)
    elif h_bar * w_bar < min_pixels:
        beta = math.sqrt(min_pixels / (height * width))
        h_bar = math.ceil(height * beta / factor) * factor
        w_bar = math.ceil(width * beta / factor) * factor
    return h_bar, w_bar


def prepare_question_image(content: bytes, settings: ImageInputSettings | None = None) -> bytes:
    """The model-ready PNG (or JPEG fallback) of one question image; ``ImageInputRefused`` otherwise."""

    from PIL import Image, ImageOps

    active = settings or ImageInputSettings()
    if not isinstance(content, bytes) or not content:
        raise ImageInputRefused("the image is empty")
    if len(content) > active.max_input_bytes:
        raise ImageInputRefused("the image file is too large")
    source = detect_image_source_format(content)
    if source is None:
        raise ImageInputRefused("not a supported image (PNG, JPEG, WebP, BMP, TIFF, GIF or DICOM)")
    Image.MAX_IMAGE_PIXELS = _MAX_DECODED_PIXELS
    try:
        if source == "dicom":
            image = _dicom_image(content)
        else:
            image = Image.open(BytesIO(content))
            image.seek(0)  # GIF / multi-page TIFF: the first frame
            image.load()
            image = ImageOps.exif_transpose(image)
    except ImageInputRefused:
        raise
    except Exception:  # noqa: BLE001 - any decoder failure is an unreadable image, never a crash
        raise ImageInputRefused("the image cannot be read") from None
    image = _rgb(image)
    height, width = smart_resize(image.height, image.width, min_pixels=active.min_pixels, max_pixels=active.max_pixels)
    if (width, height) != image.size:
        image = image.resize((width, height), Image.Resampling.BICUBIC)
    if active.max_lossless_bytes:
        lossless = _lossless_png(image)
        if len(lossless) <= active.max_lossless_bytes:
            return lossless
    out = BytesIO()
    image.save(out, format="JPEG", quality=active.jpeg_quality, optimize=False, progressive=False)
    return out.getvalue()


def _lossless_png(image) -> bytes:
    """The resized pixels as one PNG: ``L`` when R, G and B are equal everywhere, RGB otherwise."""

    import numpy

    pixels = numpy.asarray(image)
    gray = bool((pixels[..., 0] == pixels[..., 1]).all() and (pixels[..., 1] == pixels[..., 2]).all())
    out = BytesIO()
    (image.convert("L") if gray else image).save(out, format="PNG", optimize=False, compress_level=9)
    return out.getvalue()


def _rgb(image):
    from PIL import Image

    if image.mode in {"RGBA", "LA"} or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    if image.mode == "I;16" or image.mode == "I" or image.mode == "F":
        return _scaled_gray(image)
    return image.convert("RGB")


def _scaled_gray(image):
    """A 16-bit or float grayscale image (TIFF) stretched to 8 bits by its own range."""

    import numpy
    from PIL import Image

    array = numpy.asarray(image, dtype=numpy.float64)
    return Image.fromarray(_to_uint8(array, numpy)).convert("RGB")


def _to_uint8(array, numpy):
    low, high = float(array.min()), float(array.max())
    if high <= low:
        return numpy.zeros(array.shape, dtype=numpy.uint8)
    return numpy.clip((array - low) * (255.0 / (high - low)), 0, 255).astype(numpy.uint8)


def _dicom_image(content: bytes):
    """One displayable 2D frame of a DICOM file (uncompressed or RLE; compressed needs a codec)."""

    import numpy
    import pydicom
    from PIL import Image
    from pydicom.pixels import apply_modality_lut, apply_voi_lut

    dataset = pydicom.dcmread(BytesIO(content), force=False)
    if "PixelData" not in dataset:
        raise ImageInputRefused("the DICOM file holds no image")
    try:
        array = dataset.pixel_array
    except Exception:  # noqa: BLE001 - e.g. a JPEG 2000 transfer syntax with no codec installed
        raise ImageInputRefused("the DICOM image is compressed in a form that cannot be read") from None
    samples = int(getattr(dataset, "SamplesPerPixel", 1) or 1)
    frames = int(getattr(dataset, "NumberOfFrames", 1) or 1)
    if frames > 1:
        array = array[frames // 2]
    if samples == 3:
        if array.ndim != 3:
            raise ImageInputRefused("the DICOM colour image is malformed")
        return Image.fromarray(_to_uint8(array.astype(numpy.float64), numpy))
    if array.ndim != 2:
        raise ImageInputRefused("the DICOM image is not a 2D slice")
    values = apply_modality_lut(array, dataset)
    if "WindowCenter" in dataset and "WindowWidth" in dataset:
        values = apply_voi_lut(values, dataset)
    gray = _to_uint8(numpy.asarray(values, dtype=numpy.float64), numpy)
    if str(getattr(dataset, "PhotometricInterpretation", "")).upper() == "MONOCHROME1":
        gray = 255 - gray
    return Image.fromarray(gray)
