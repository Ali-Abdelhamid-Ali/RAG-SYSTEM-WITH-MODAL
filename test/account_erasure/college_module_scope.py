"""Isolate paired College imports without invalidating RAG's ORM modules."""
from contextlib import contextmanager
import sys


@contextmanager
def college_module_scope(stubs):
    """Restore only the mocked frameworks, preserving unrelated new imports."""
    def targeted(name):
        return name in ('frappe', 'eye_college') or name.startswith(('frappe.', 'eye_college.'))

    previous = {name: module for name, module in sys.modules.copy().items() if targeted(name)}
    try:
        for name in previous:
            sys.modules.pop(name)
        sys.modules.update(stubs)
        yield
    finally:
        for name in list(sys.modules):
            if targeted(name):
                sys.modules.pop(name)
        sys.modules.update(previous)
