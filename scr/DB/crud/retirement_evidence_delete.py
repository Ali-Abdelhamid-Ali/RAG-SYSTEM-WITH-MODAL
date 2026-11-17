"""Page and delete rows whose adapter supplied exact attribution proof."""
from sqlalchemy import delete, select


def delete_proven_rows(session, model, predicate, belongs, *, batch_size=200):
    cursor, count = None, 0
    while True:
        query = select(model).where(predicate).order_by(model.id).limit(batch_size).with_for_update()
        if cursor is not None: query = query.where(model.id > cursor)
        rows = list(session.scalars(query))
        if not rows: break
        ids = [row.id for row in rows if belongs(row)]
        cursor = rows[-1].id
        if ids:
            count += session.execute(delete(model).where(model.id.in_(ids))).rowcount
    return count
