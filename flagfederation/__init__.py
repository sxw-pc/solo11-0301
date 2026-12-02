"""Offline feature evaluation with team federation and SDK leases."""

from . import cache, catalog, emergency, evaluation
from .journal import Journal

GROUPS = {
    'catalog': catalog.HANDLERS,
    'emergency': emergency.HANDLERS,
    'sdk': {**cache.HANDLERS, **evaluation.HANDLERS},
    'preview': emergency.PREVIEW_HANDLERS,
}


def open_store(path):
    handlers = {op: handler for group in GROUPS.values() for op, handler in group.items()}
    return Journal(path, (catalog.SCHEMA, emergency.SCHEMA, cache.SCHEMA, evaluation.SCHEMA), handlers)
