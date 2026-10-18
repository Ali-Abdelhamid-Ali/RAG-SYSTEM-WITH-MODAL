"""Resolve native child references without trusting a moved lesson's stale chapter."""


def lesson_place(row, *, chapters, chapter_order, references):
    """One live same-course placement only; duplicates/foreign references deny."""
    if row.get('is_scorm_package'):
        return None
    refs = references.get(row.get('name'), [])
    if len(refs) != 1:
        return None
    chapter, order = refs[0]
    info = chapters.get(chapter)
    if not info or chapter_order.get(chapter) is None:
        return None
    if not isinstance(row.get('course'), str) or row['course'] != info['course']:
        return None
    return chapter, order, info['course']
