"""Pinned A0 prompt template. Context is quoted data, never tool instructions."""
from contracts.assistant_v2.models import GENERAL_TEMPLATE, GENERAL_TEMPLATE_VERSION, GROUNDED_TEMPLATE, GROUNDED_TEMPLATE_DIGEST, GROUNDED_TEMPLATE_VERSION
from contracts.assistant_v2.rules import canonical_json

TEMPLATE_VERSION = GROUNDED_TEMPLATE_VERSION
TEMPLATE = GROUNDED_TEMPLATE
TEMPLATE_DIGEST = GROUNDED_TEMPLATE_DIGEST

# The pinned prefix stays compatible with deployed gateway/Bridge pins. This
# assembly instruction and the label mapping are bound by assembled_prompt_digest.
CITATION_INSTRUCTION = (
    "Cite supported claims using the authorized source label in square brackets, "
    "for example [S1]. Each label maps to the accompanying source id. "
    "Use only labels supplied below; never invent a label or source id.\n"
)

def assemble(question, texts, selected, *, answer_mode="grounded", template_version=TEMPLATE_VERSION):
    if template_version == GENERAL_TEMPLATE_VERSION:
        if answer_mode != "general" or texts or selected:
            raise ValueError("dependency_mismatch")
        payload = {"answer_mode": answer_mode, "question": question}
        return GENERAL_TEMPLATE + canonical_json(payload).decode()
    if answer_mode != "grounded" or template_version != TEMPLATE_VERSION:
        raise ValueError("deployment_mismatch")
    if not selected or len(selected) != len(set(selected)) or not set(selected).issubset(texts):
        raise ValueError("dependency_mismatch")
    return TEMPLATE + CITATION_INSTRUCTION + canonical_json({"question": question,
        "sources": [{"id": key, "label": f"S{rank}", "text": texts[key].decode("utf-8")}
                    for rank, key in enumerate(selected, 1)]}).decode()
