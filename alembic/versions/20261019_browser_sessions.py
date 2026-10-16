"""Durable OAuth transactions and opaque browser sessions, owned DB only."""
import sqlalchemy as sa
from alembic import op
from scr.DB.external_user import ERP_USER_NAME
from scr.DB.migration import owned_table_name
revision='20261019_browser_sessions'
down_revision='20261019_library_lms_sync_job'
branch_labels=None
depends_on=None

TABLES=('rag_browser_auth_transactions','rag_browser_auth_identities','rag_browser_auth_families','rag_browser_auth_refresh','rag_browser_auth_access','rag_browser_auth_gate')
def upgrade():
    for name in TABLES:owned_table_name(name)
    op.create_table(TABLES[0],sa.Column('state_hash',sa.String(64),primary_key=True),sa.Column('sealed_verifier',sa.LargeBinary(1024),nullable=False),sa.Column('scope_hash',sa.String(64),nullable=False),sa.Column('created',sa.BigInteger(),nullable=False),sa.Column('expires',sa.BigInteger(),nullable=False),sa.Column('status',sa.String(16),nullable=False))
    op.create_index('ix_rag_browser_auth_transactions_expires',TABLES[0],['expires'])
    op.create_table(TABLES[1],sa.Column('identity_hash',sa.String(64),primary_key=True),sa.Column('owner_binding_hash',sa.String(64),nullable=False,unique=True),sa.Column('issuer',sa.String(255),nullable=False),sa.Column('subject',sa.String(255),nullable=False),sa.Column('owner_user_id',ERP_USER_NAME,nullable=False))
    op.create_table(TABLES[2],sa.Column('id',sa.String(32),primary_key=True),sa.Column('issuer',sa.String(255),nullable=False),sa.Column('subject',sa.String(255),nullable=False),sa.Column('owner_user_id',ERP_USER_NAME,nullable=False),sa.Column('scope_hash',sa.String(64),nullable=False),sa.Column('created',sa.BigInteger(),nullable=False),sa.Column('expires',sa.BigInteger(),nullable=False),sa.Column('revoked',sa.Boolean(),nullable=False))
    op.create_index('ix_rag_browser_auth_families_expires',TABLES[2],['expires'])
    op.create_table(TABLES[3],sa.Column('token_hash',sa.String(64),primary_key=True),sa.Column('family_id',sa.String(32),sa.ForeignKey(TABLES[2]+'.id',ondelete='CASCADE'),nullable=False),sa.Column('status',sa.String(16),nullable=False))
    op.create_index('ix_rag_browser_auth_refresh_family_id',TABLES[3],['family_id'])
    op.create_table(TABLES[4],sa.Column('token_hash',sa.String(64),primary_key=True),sa.Column('family_id',sa.String(32),sa.ForeignKey(TABLES[2]+'.id',ondelete='CASCADE'),nullable=False),sa.Column('expires',sa.BigInteger(),nullable=False))
    op.create_index('ix_rag_browser_auth_access_family_id',TABLES[4],['family_id']);op.create_index('ix_rag_browser_auth_access_expires',TABLES[4],['expires'])
    op.create_table(TABLES[5],sa.Column('id',sa.String(32),primary_key=True),sa.Column('window_start',sa.BigInteger(),nullable=False),sa.Column('count',sa.Integer(),nullable=False))
    op.bulk_insert(sa.table(TABLES[5],sa.column('id',sa.String(32)),sa.column('window_start',sa.BigInteger()),sa.column('count',sa.Integer())),[{'id':'login-start','window_start':0,'count':0}])
def downgrade():
    if op.get_context().as_sql:raise RuntimeError('browser_session_downgrade_requires_empty_state')
    bind=op.get_bind()
    for table in TABLES[:-1]:
        if bind.scalar(sa.select(sa.func.count()).select_from(sa.table(owned_table_name(table)))):
            raise RuntimeError('browser_session_downgrade_refuses_state_loss')
    for table in (TABLES[4],TABLES[3],TABLES[2],TABLES[1],TABLES[0],TABLES[5]):op.drop_table(owned_table_name(table))
