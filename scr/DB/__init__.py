"""Small, opt-in relational store for RAG chat history.

Importing this package never opens a database connection.  The surrounding
application owns authentication and chooses when to construct a session.
"""

from .models.base import Base

__all__ = ["Base"]
