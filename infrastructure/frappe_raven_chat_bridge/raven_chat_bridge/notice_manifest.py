"""Pure bounded metadata-only notice capability; never authorizes reads or chat."""
import hashlib
import json
import unicodedata

MAX_TARGETS = 64
EVENTS = frozenset({"insert", "update", "delete"})
PARENTS = {"LMS Course": None, "Course Chapter": "LMS Course", "Course Lesson": "Course Chapter", "File": "Course Lesson"}


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def _text(value, cap=140):
    if (not isinstance(value, str) or not value or value != value.strip() or len(value) > cap
            or any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in value)):
        raise ValueError("notice_manifest_invalid")
    return value


def parse_manifest(raw, *, site, course):
    """Return a fresh normalized snapshot; unrecognized/malformed fields fail closed."""
    if not isinstance(raw, dict) or set(raw) != {"version", "site", "course", "targets"}:
        raise ValueError("notice_manifest_invalid")
    if type(raw["version"]) is not int or raw["version"] != 1 or _text(raw["site"], 253) != site or _text(raw["course"]) != course:
        raise ValueError("notice_manifest_scope")
    targets = raw["targets"]
    if not isinstance(targets, list) or not 1 <= len(targets) <= MAX_TARGETS:
        raise ValueError("notice_manifest_bound")
    by_id = {}
    for value in targets:
        if not isinstance(value, dict):
            raise ValueError("notice_manifest_invalid")
        kind = value.get("doctype")
        if kind not in PARENTS:
            raise ValueError("notice_manifest_kind")
        keys = {"doctype", "name", "parent_doctype", "parent", "events"}
        if kind == "File":
            keys |= {"field", "file_name", "file_url"}
        if set(value) != keys or value["parent_doctype"] != PARENTS[kind]:
            raise ValueError("notice_manifest_shape")
        name = _text(value["name"])
        parent = value["parent"]
        if kind == "LMS Course":
            if name != course or parent is not None:
                raise ValueError("notice_manifest_course")
        else:
            _text(parent)
        events = value["events"]
        if not isinstance(events, list) or not 1 <= len(events) <= 3 or any(not isinstance(event, str) or event not in EVENTS for event in events) or len(set(events)) != len(events):
            raise ValueError("notice_manifest_events")
        normalized = dict(value, events=sorted(events))
        if kind == "File":
            file_name, url = _text(value["file_name"], 255), _text(value["file_url"], 1024)
            if (value["field"] not in {"content", "body"} or not file_name.lower().endswith(".pdf")
                    or any(char in file_name for char in "/\\")
                    or not url.startswith(("/files/", "/private/files/")) or not url.lower().endswith(".pdf")
                    or any(char in url for char in "?#%\\") or any(part in {".", ".."} for part in url.split("/"))):
                raise ValueError("notice_manifest_student_pdf")
        key = (kind, name)
        if key in by_id:
            raise ValueError("notice_manifest_duplicate")
        by_id[key] = normalized
    for (kind, _name), value in by_id.items():
        if kind != "LMS Course" and (PARENTS[kind], value["parent"]) not in by_id:
            raise ValueError("notice_manifest_parent")
    if ("LMS Course", course) not in by_id:
        raise ValueError("notice_manifest_course")
    normalized = {"version": 1, "site": site, "course": course, "targets": [by_id[key] for key in sorted(by_id)]}
    return {"manifest": normalized, "sha256": digest(normalized), "targets": by_id}


def target(snapshot, *, doctype, name, event):
    value = snapshot["targets"].get((doctype, name))
    if value is None or event not in value["events"]:
        raise PermissionError("notice_scope_denied")
    return value
