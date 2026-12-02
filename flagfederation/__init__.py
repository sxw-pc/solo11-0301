"""Offline feature evaluation with team federation and SDK leases."""

from . import cache, catalog, emergency, evaluation, inspections, repair
from .journal import Journal

GROUPS = {
    'catalog': catalog.HANDLERS,
    'emergency': emergency.HANDLERS,
    'sdk': {**cache.HANDLERS, **evaluation.HANDLERS},
    'inspection': inspections.HANDLERS,
    'repair': {**repair.HANDLERS, 'file_retest': inspections.file_retest},
}


def open_store(path):
    handlers = {op: handler for group in GROUPS.values() for op, handler in group.items()}
    return Journal(path, (catalog.SCHEMA, emergency.SCHEMA, cache.SCHEMA, evaluation.SCHEMA,
                          inspections.SCHEMA, repair.SCHEMA), handlers)

