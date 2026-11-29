"""Export active imported course chunks; run inside the API container."""
import argparse
import json
import os

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from scr.DB.models.rag_library import RagLibraryResource, RagLibraryVersion
from scr.stores.library.contracts import canonical_lms_course_ref

COURSES = ('geometrical-optics', 'human-anatomy-and-physiology', 'microbiology')


def course_refs(courses=COURSES):
    """The library stores an LMS course under its hashed ref; asks name the LMS course itself."""
    return {canonical_lms_course_ref(course): course for course in courses}


def rows(resources, limit, names=None):
    names = names or {}
    for resource, version in resources:
        manifest = json.loads(version.extraction_manifest or '{}')
        for chunk in manifest.get('chunks', []):
            yield {'course': names.get(resource.course_ref, resource.course_ref), 'resource_id': str(resource.id),
                   'resource_title': resource.title, 'lesson': resource.lesson_ref, 'page': chunk.get('page'),
                   'chunk_id': f'{version.id}:{chunk["index"]}', 'text': chunk['text'][:limit]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True)
    parser.add_argument('--max-chars', type=int, default=3000)
    args = parser.parse_args()
    if args.max_chars < 1:
        parser.error('--max-chars must be positive')
    names = course_refs()
    engine = create_engine(os.environ['DATABASE_URL'], hide_parameters=True)
    statement = (select(RagLibraryResource, RagLibraryVersion)
                 .join(RagLibraryVersion, RagLibraryVersion.id == RagLibraryResource.active_version_id)
                 .where(RagLibraryResource.course_ref.in_(list(names)),
                        RagLibraryResource.created_by_user_id == 'content-import',
                        RagLibraryResource.publication_state == 'published',
                        RagLibraryVersion.state == 'active')
                 .order_by(RagLibraryResource.course_ref, RagLibraryResource.id))
    try:
        with Session(engine) as session, open(args.out, 'w', encoding='utf-8') as out:
            for row in rows(session.execute(statement), args.max_chars, names):
                out.write(json.dumps(row, ensure_ascii=False) + '\n')
    finally:
        engine.dispose()


if __name__ == '__main__':
    main()
