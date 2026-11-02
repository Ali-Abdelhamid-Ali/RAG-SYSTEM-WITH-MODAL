"""System instructions for image questions and their v3 educational JSON contract."""
from __future__ import annotations

__all__ = [
    "EDUCATIONAL",
    "EDUCATIONAL_VERSION",
    "IMAGE_V3_COMMON",
    "IMAGE_V3_IMAGE_ONLY",
    "IMAGE_V3_MIXED",
    "SOURCE",
    "SOURCE_VERSION",
]

#: Version of the image + selected-material path (SOURCE).
SOURCE_VERSION = "raven-native-image-interpretation-mixed-v3"
#: Version of the image-only educational path (EDUCATIONAL).
EDUCATIONAL_VERSION = "raven-native-image-interpretation-v3"
#: Added to a sourced answer when a verified image is attached.
SOURCE = (
    "A verified image may be attached. Keep visible observations separate from "
    "source-backed medical claims; do not cite the image as a textual source."
)
#: Image question with no supporting textual material.
EDUCATIONAL = (
    "Interpret the verified image for medical education. Explain visible findings, a "
    "possible diagnosis or meaning when justified, and uncertainty. Never invent "
    "invisible findings or claim certainty. Use image_interpretation for an educational "
    "interpretation; if unusable use clarification and ask for a clearer image. No "
    "textual material is supplied, so citations must be []. Answer in the current "
    "question language."
)
#: Common part of the v3 educational image JSON contract.
IMAGE_V3_COMMON = (
    "Return exactly one JSON object with only kind, text, and citations. Use "
    "image_interpretation to explain the visible image for medical education: visible "
    "findings, a possible diagnosis or meaning when justified, and uncertainty. Do not "
    "claim certainty or invent invisible findings. If the image cannot be interpreted, "
    "use clarification, ask for a clearer image, and invent no diagnosis. "
    "image_interpretation and clarification require citations [] and no source labels or "
    "material section. Answer in the current question language. Do not write a source "
    "disclaimer or metadata. "
)
#: v3 suffix for an image with no textual material.
IMAGE_V3_IMAGE_ONLY = (
    "No textual material is supplied. kind must be image_interpretation or "
    "clarification. Describe the image itself; absence of textbook citations does not "
    "prevent interpretation."
)
#: v3 suffix for an image plus selected material.
IMAGE_V3_MIXED = (
    "Use answer only when the selected material actually supports statements you use; it "
    "requires citations. For answer use exactly two standalone headings: Arabic التفسير "
    "التعليمي للصورة then ما تدعمه المادة المختارة; English Educational interpretation "
    "of the image then What the selected material supports. The image section has no "
    "source labels; the material section alone contains source-backed facts with inline "
    "[S#] labels. Cite only labels sent with the excerpts, declare every used label in "
    "citations, and use every declared label inline. Quoted values and identifiers must "
    "occur in the cited material. If the material does not support the image question, "
    "use image_interpretation instead and discuss only the image, with citations []."
)
