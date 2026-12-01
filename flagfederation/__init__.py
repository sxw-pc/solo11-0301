"""Offline feature evaluation with team federation and SDK leases."""

from . import cache, catalog, emergency, evaluation, feeds, loads, switches
from .journal import Journal

GROUPS = {
    'catalog': catalog.HANDLERS,
    'emergency': emergency.HANDLERS,
    'sdk': {**cache.HANDLERS, **evaluation.HANDLERS},
    'power': feeds.HANDLERS | loads.HANDLERS | switches.HANDLERS,
}


def open_store(path):
    handlers = {op: handler for group in GROUPS.values() for op, handler in group.items()}
    return Journal(path, (catalog.SCHEMA, emergency.SCHEMA, cache.SCHEMA, evaluation.SCHEMA,
                          feeds.SCHEMA, loads.SCHEMA, switches.SCHEMA), handlers)

