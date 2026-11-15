"""Select retirement-owned rows under lock with byte-exact identity checks."""
from sqlalchemy import select


def exact_owned_rows(session, model, *, owner, site, epoch, owner_field='owner_user_id',
                     epoch_field='identity_epoch', site_field='site', predicates=()):
    owner_column = getattr(model, owner_field)
    epoch_column = getattr(model, epoch_field)
    criteria = [owner_column == owner, epoch_column == epoch, *predicates]
    if site_field is not None:
        criteria.append(getattr(model, site_field) == site)
    rows = session.scalars(select(model).where(*criteria).with_for_update())
    return [row for row in rows if getattr(row, owner_field) == owner
            and getattr(row, epoch_field) == epoch
            and (site_field is None or getattr(row, site_field) == site)]
