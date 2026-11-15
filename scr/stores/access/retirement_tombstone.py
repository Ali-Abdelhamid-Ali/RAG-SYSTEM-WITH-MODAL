"""Shared conservative checks for already-cleaned library version tombstones."""


def is_cleaned_version(version) -> bool:
    return (version.state == "deleted" and version.original_relative_path is None
            and version.extracted_text is None and version.extraction_manifest is None
            and version.source_url is None)
