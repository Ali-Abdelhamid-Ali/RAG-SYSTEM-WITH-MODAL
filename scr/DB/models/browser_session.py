"""Operational browser authentication state in our database, never ERP tables."""
from sqlalchemy import BigInteger, Boolean, ForeignKey, Integer, LargeBinary, String
from sqlalchemy.orm import Mapped, mapped_column
from .base import Base
from scr.DB.external_user import ERP_USER_NAME

class BrowserAuthTransaction(Base):
    __tablename__ = 'rag_browser_auth_transactions'
    state_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    sealed_verifier: Mapped[bytes] = mapped_column(LargeBinary(1024), nullable=False)
    scope_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created: Mapped[int] = mapped_column(BigInteger, nullable=False)
    expires: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)

class BrowserAuthIdentity(Base):
    __tablename__ = 'rag_browser_auth_identities'
    identity_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_binding_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    issuer: Mapped[str] = mapped_column(String(255), nullable=False)
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    owner_user_id: Mapped[str] = mapped_column(ERP_USER_NAME, nullable=False)

class BrowserAuthFamily(Base):
    __tablename__ = 'rag_browser_auth_families'
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    issuer: Mapped[str] = mapped_column(String(255), nullable=False)
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    owner_user_id: Mapped[str] = mapped_column(ERP_USER_NAME, nullable=False)
    scope_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created: Mapped[int] = mapped_column(BigInteger, nullable=False)
    expires: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    revoked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

class BrowserAuthRefresh(Base):
    __tablename__ = 'rag_browser_auth_refresh'
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    family_id: Mapped[str] = mapped_column(ForeignKey('rag_browser_auth_families.id', ondelete='CASCADE'), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)

class BrowserAuthAccess(Base):
    __tablename__ = 'rag_browser_auth_access'
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    family_id: Mapped[str] = mapped_column(ForeignKey('rag_browser_auth_families.id', ondelete='CASCADE'), nullable=False, index=True)
    expires: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

class BrowserAuthGate(Base):
    """One DB lock serializes the bounded login-start rate across API workers."""
    __tablename__ = 'rag_browser_auth_gate'
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    window_start: Mapped[int] = mapped_column(BigInteger, nullable=False)
    count: Mapped[int] = mapped_column(Integer, nullable=False)
