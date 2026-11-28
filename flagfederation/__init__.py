"""Offline feature evaluation with team federation and SDK leases."""

from . import cache, catalog, cue_delivery, cue_rights, emergency, evaluation
from .journal import Journal

GROUPS = {
    'catalog': catalog.HANDLERS,
    'cue': {**cue_rights.HANDLERS, **cue_delivery.HANDLERS},
    'emergency': emergency.HANDLERS,
    'sdk': {**cache.HANDLERS, **evaluation.HANDLERS},
}


def open_store(path):
    handlers = {op: handler for group in GROUPS.values() for op, handler in group.items()}
    schemas = (catalog.SCHEMA, emergency.SCHEMA, cache.SCHEMA, evaluation.SCHEMA,
               cue_rights.SCHEMA, cue_delivery.SCHEMA)
    return Journal(path, schemas, handlers)
