"""Every image a student may send becomes the one image MedMO reads (lossless PNG, else JPEG), the same bytes every time."""

from __future__ import annotations

from io import BytesIO

import numpy
import pytest
from PIL import Image

from scr.prompt_budget import MEDMO_QWEN_MAX_PIXELS
from scr.shared.image_input import (
    IMAGE_SOURCE_FORMATS,
    ImageInputRefused,
    ImageInputSettings,
    detect_image_source_format,
    prepare_question_image,
    smart_resize,
)


def _encoded(image: Image.Image, fmt: str, **options) -> bytes:
    out = BytesIO()
    image.save(out, format=fmt, **options)
    return out.getvalue()


#: Every decoder, for the tests of formats the model setting leaves off.
EVERY_FORMAT = ImageInputSettings(source_formats=tuple(sorted(IMAGE_SOURCE_FORMATS)))


def _decoded(content: bytes) -> Image.Image:
    image = Image.open(BytesIO(content))
    image.load()
    return image


@pytest.mark.parametrize(("fmt", "name"), [
    ("PNG", "png"), ("JPEG", "jpeg"), ("WEBP", "webp"), ("BMP", "bmp"), ("TIFF", "tiff"), ("GIF", "gif"),
])
def test_every_accepted_format_becomes_a_lossless_png(fmt, name) -> None:
    source = _encoded(Image.new("RGB", (100, 60), (120, 30, 200)), fmt)
    assert detect_image_source_format(source) == name
    prepared = _decoded(prepare_question_image(source, EVERY_FORMAT))
    assert prepared.format == "PNG" and prepared.mode == "RGB"
    assert prepared.width % 32 == 0 and prepared.height % 32 == 0


def test_the_png_holds_exactly_the_pixels_the_models_processor_makes() -> None:
    """2026-11-04: no lossy step between the processor's own resize and the model."""
    rng = numpy.random.default_rng(7)
    source_image = Image.fromarray(rng.integers(0, 256, (556, 756, 3), dtype=numpy.uint8))
    expected = numpy.asarray(source_image.resize((768, 544), Image.Resampling.BICUBIC))
    prepared = _decoded(prepare_question_image(_encoded(source_image, "PNG")))
    assert prepared.format == "PNG" and prepared.size == (768, 544)
    assert numpy.array_equal(numpy.asarray(prepared.convert("RGB")), expected)


def test_a_grayscale_image_is_one_l_png_with_the_same_rgb_pixels() -> None:
    gray = Image.fromarray(numpy.arange(64 * 96, dtype=numpy.uint32).reshape(64, 96).astype(numpy.uint8)).convert("RGB")
    prepared = _decoded(prepare_question_image(_encoded(gray, "PNG")))
    assert prepared.format == "PNG" and prepared.mode == "L"
    assert numpy.array_equal(numpy.asarray(prepared.convert("RGB")), numpy.asarray(gray))


def test_a_png_over_the_lossless_budget_falls_back_to_one_jpeg() -> None:
    from scr.shared.image_input import ImageInputSettings

    rng = numpy.random.default_rng(3)
    noisy = _encoded(Image.fromarray(rng.integers(0, 256, (600, 800, 3), dtype=numpy.uint8)), "PNG")
    prepared = _decoded(prepare_question_image(noisy, ImageInputSettings(max_lossless_bytes=200_000)))
    assert prepared.format == "JPEG" and prepared.mode == "RGB"
    assert _decoded(prepare_question_image(noisy, ImageInputSettings(max_lossless_bytes=0))).format == "JPEG"


def test_a_large_photo_is_scaled_to_the_models_own_pixel_limit_and_keeps_its_shape() -> None:
    prepared = _decoded(prepare_question_image(_encoded(Image.new("RGB", (4000, 3000), (10, 10, 10)), "PNG")))
    assert prepared.width * prepared.height <= MEDMO_QWEN_MAX_PIXELS
    assert prepared.width % 32 == 0 and prepared.height % 32 == 0
    assert abs(prepared.width / prepared.height - 4000 / 3000) < 0.05


def test_smart_resize_matches_the_processor_rules() -> None:
    assert smart_resize(556, 756, min_pixels=1024, max_pixels=MEDMO_QWEN_MAX_PIXELS) == (544, 768)
    assert smart_resize(10, 10, min_pixels=1024, max_pixels=MEDMO_QWEN_MAX_PIXELS) == (32, 32)
    height, width = smart_resize(3000, 4000, min_pixels=1024, max_pixels=MEDMO_QWEN_MAX_PIXELS)
    assert height * width <= MEDMO_QWEN_MAX_PIXELS and height % 32 == 0 == width % 32
    with pytest.raises(ImageInputRefused):
        smart_resize(1, 500, min_pixels=1024, max_pixels=MEDMO_QWEN_MAX_PIXELS)


def test_the_same_image_always_gives_the_same_bytes() -> None:
    source = _encoded(Image.new("RGBA", (300, 200), (0, 0, 0, 0)), "PNG")
    assert prepare_question_image(source) == prepare_question_image(source)


def test_transparency_is_flattened_onto_white() -> None:
    prepared = _decoded(prepare_question_image(_encoded(Image.new("RGBA", (64, 64), (0, 0, 0, 0)), "PNG")))
    assert prepared.convert("RGB").getpixel((10, 10)) >= (250, 250, 250)


def test_the_photo_orientation_is_applied() -> None:
    image = Image.new("RGB", (200, 100), (50, 50, 50))
    exif = Image.Exif()
    exif[0x0112] = 6  # rotate 90 degrees clockwise to display
    prepared = _decoded(prepare_question_image(_encoded(image, "JPEG", exif=exif.tobytes())))
    assert prepared.height > prepared.width


def test_a_16_bit_tiff_is_stretched_to_its_range() -> None:
    array = numpy.array([[0, 4000], [8000, 65535]], dtype=numpy.uint16).repeat(32, 0).repeat(32, 1)
    prepared = _decoded(prepare_question_image(_encoded(Image.fromarray(array), "TIFF"), EVERY_FORMAT))
    # Gray stays gray: one ``L`` PNG whose RGB form is the processor's input.
    assert prepared.mode == "L" and prepared.convert("RGB").getpixel((5, 5))[0] < 10


def _dicom(pixels: numpy.ndarray, *, photometric: str = "MONOCHROME2", window: tuple[int, int] | None = None,
           frames: int = 1) -> bytes:
    from pydicom.dataset import Dataset, FileMetaDataset
    from pydicom.uid import ExplicitVRLittleEndian, generate_uid

    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = "1.2.840.10008.5.1.4.1.1.1"
    meta.MediaStorageSOPInstanceUID = generate_uid()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    dataset = Dataset()
    dataset.file_meta = meta
    dataset.SOPClassUID, dataset.SOPInstanceUID = meta.MediaStorageSOPClassUID, meta.MediaStorageSOPInstanceUID
    dataset.Modality = "CR"
    dataset.SamplesPerPixel = 1
    dataset.PhotometricInterpretation = photometric
    dataset.Rows, dataset.Columns = pixels.shape[-2], pixels.shape[-1]
    dataset.BitsAllocated, dataset.BitsStored, dataset.HighBit, dataset.PixelRepresentation = 16, 16, 15, 0
    if frames > 1:
        dataset.NumberOfFrames = frames
    if window is not None:
        dataset.WindowCenter, dataset.WindowWidth = window
    dataset.PixelData = pixels.astype(numpy.uint16).tobytes()
    out = BytesIO()
    dataset.save_as(out, enforce_file_format=True)
    return out.getvalue()


def test_a_dicom_slice_becomes_a_png_with_its_window_and_monochrome1_inverted() -> None:
    pixels = numpy.tile(numpy.linspace(0, 4000, 64, dtype=numpy.uint16), (64, 1))
    plain = _dicom(pixels)
    assert detect_image_source_format(plain) == "dicom"
    normal = _decoded(prepare_question_image(plain, EVERY_FORMAT)).convert("RGB")
    inverted = _decoded(prepare_question_image(_dicom(pixels, photometric="MONOCHROME1"), EVERY_FORMAT)).convert("RGB")
    assert normal.getpixel((2, 30))[0] < 40 and inverted.getpixel((2, 30))[0] > 215
    windowed = _decoded(prepare_question_image(_dicom(pixels, window=(1000, 200)), EVERY_FORMAT)).convert("RGB")
    assert windowed.getpixel((60, 30))[0] > 240, "values above the window are white"


def test_a_multi_frame_dicom_sends_its_middle_frame() -> None:
    frames = numpy.stack([numpy.full((64, 64), value, dtype=numpy.uint16) for value in (0, 4000, 0)])
    frames[1, 0, 0] = 0  # a range inside the middle frame
    prepared = _decoded(prepare_question_image(_dicom(frames, frames=3), EVERY_FORMAT)).convert("RGB")
    assert prepared.getpixel((40, 40))[0] > 200


@pytest.mark.parametrize("content", [b"", b"plain text", b"%PDF-1.7 ...", b"\x89PNG\r\n\x1a\nbroken"])
def test_anything_else_is_refused(content) -> None:
    with pytest.raises(ImageInputRefused):
        prepare_question_image(content)


def test_a_file_over_the_input_limit_is_refused() -> None:
    source = _encoded(Image.new("RGB", (64, 64)), "PNG")
    with pytest.raises(ImageInputRefused):
        prepare_question_image(source, ImageInputSettings(max_input_bytes=len(source) - 1))


def test_the_settings_never_exceed_the_models_limits() -> None:
    with pytest.raises(ValueError):
        ImageInputSettings(max_pixels=MEDMO_QWEN_MAX_PIXELS + 1)
    assert ImageInputSettings.from_environment({"QUESTION_IMAGE_JPEG_QUALITY": "85"}).jpeg_quality == 85
    # Owner 2026-11-16: every image is sent lossless (the 10 MiB ceiling is above any prepared PNG).
    assert ImageInputSettings().jpeg_quality == 95 and ImageInputSettings().max_lossless_bytes == 10 * 1024 * 1024
    assert ImageInputSettings.from_environment({"QUESTION_IMAGE_MAX_LOSSLESS_BYTES": "0"}).max_lossless_bytes == 0
    with pytest.raises(ValueError, match="QUESTION_IMAGE_MAX_LOSSLESS_BYTES"):
        ImageInputSettings(max_lossless_bytes=11 * 1024 * 1024)


def test_every_copy_of_the_image_ceiling_is_the_same_number() -> None:
    """The GPU packages and the REST settings may not import the application; a test pins them."""
    from scr.gpu_modal.gateway.config import MAX_CHAT_IMAGES as GATEWAY
    from scr.gpu_modal.query_path_inference.http_server import MAX_CHAT_IMAGES as GPU_SERVER
    from scr.integrations.assistant_mobile.settings import AssistantMobileSettings
    from scr.integrations.frappe_rest.settings import RavenInboxSettings
    from scr.shared.image_type import MAX_QUESTION_IMAGES

    assert GATEWAY == GPU_SERVER == MAX_QUESTION_IMAGES == 4
    assert RavenInboxSettings().max_images == AssistantMobileSettings().max_images == MAX_QUESTION_IMAGES


def test_only_the_models_own_formats_are_accepted_by_default() -> None:
    """Owner 2026-11-16: PNG and JPEG, the formats MedMO was trained and shown on."""
    assert ImageInputSettings().source_formats == ("png", "jpeg")
    for fmt in ("PNG", "JPEG"):
        assert _decoded(prepare_question_image(_encoded(Image.new("RGB", (64, 64), (9, 9, 9)), fmt))).format == "PNG"
    for fmt in ("WEBP", "BMP", "TIFF", "GIF"):
        with pytest.raises(ImageInputRefused, match="PNG or JPEG"):
            prepare_question_image(_encoded(Image.new("RGB", (64, 64)), fmt))
    with pytest.raises(ImageInputRefused, match="PNG or JPEG"):
        prepare_question_image(_dicom(numpy.zeros((64, 64), dtype=numpy.uint16)))
    assert ImageInputSettings.from_environment({"QUESTION_IMAGE_SOURCE_FORMATS": "png, dicom"}).source_formats == ("png", "dicom")
    with pytest.raises(ValueError, match="QUESTION_IMAGE_SOURCE_FORMATS"):
        ImageInputSettings.from_environment({"QUESTION_IMAGE_SOURCE_FORMATS": "heic"})


def test_a_full_size_colour_photo_is_sent_lossless() -> None:
    """The largest prepared image (1280x1280 noise, the worst case for PNG) stays a PNG."""
    rng = numpy.random.default_rng(3)
    photo = Image.fromarray(rng.integers(0, 256, (1280, 1280, 3), dtype=numpy.uint8))
    prepared = prepare_question_image(_encoded(photo, "PNG"))
    assert _decoded(prepared).format == "PNG" and len(prepared) < 10 * 1024 * 1024


def test_oversized_decoded_image_is_refused_before_loading(monkeypatch):
    from PIL import PngImagePlugin
    data = _encoded(Image.new('RGB', (101, 100)), 'PNG')
    def forbidden_load(*args, **kwargs):
        pytest.fail('decoder must not load oversized pixels')
    monkeypatch.setattr(PngImagePlugin.PngImageFile, 'load', forbidden_load)
    with pytest.raises(ImageInputRefused):
        prepare_question_image(data, ImageInputSettings(max_decoded_pixels=10_000))
