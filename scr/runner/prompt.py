"""Pinned A0 prompt template. Context is quoted data, never tool instructions."""
from contracts.assistant_v2.models import GENERAL_TEMPLATE, GENERAL_TEMPLATE_VERSION, GROUNDED_TEMPLATE, GROUNDED_TEMPLATE_DIGEST, GROUNDED_TEMPLATE_VERSION
from contracts.assistant_v2.rules import canonical_json

TEMPLATE_VERSION = GROUNDED_TEMPLATE_VERSION
TEMPLATE = GROUNDED_TEMPLATE
TEMPLATE_DIGEST = GROUNDED_TEMPLATE_DIGEST

def assemble(question, texts, selected, *, answer_mode="grounded", template_version=TEMPLATE_VERSION):
    if template_version == GENERAL_TEMPLATE_VERSION:
        if answer_mode == "general" and (texts or selected):
            raise ValueError("dependency_mismatch")
        payload = {"answer_mode": answer_mode, "question": question}
        if answer_mode == "grounded":
            payload["sources"] = [{"id": key, "text": texts[key].decode("utf-8")} for key in selected]
        return GENERAL_TEMPLATE + canonical_json(payload).decode()
    if answer_mode != "grounded" or template_version != TEMPLATE_VERSION:
        raise ValueError("deployment_mismatch")
    return TEMPLATE + canonical_json({"question": question,
        "sources": [{"id": key, "text": texts[key].decode("utf-8")} for key in selected]}).decode()
