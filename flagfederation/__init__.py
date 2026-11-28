"""Offline feature evaluation with team federation and SDK leases."""

from . import cache, catalog, emergency, evaluation, inspections
from .journal import Journal

GROUPS = {
    'catalog': catalog.HANDLERS,
    'emergency': emergency.HANDLERS,
    'sdk': {**cache.HANDLERS, **evaluation.HANDLERS},
    'inspection': inspections.HANDLERS,
}


def open_store(path):
    handlers = {op: handler for group in GROUPS.values() for op, handler in group.items()}
    return Journal(path, (catalog.SCHEMA, emergency.SCHEMA, cache.SCHEMA, evaluation.SCHEMA, inspections.SCHEMA), handlers)

