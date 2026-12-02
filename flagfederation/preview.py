"""Local duty approval preview facade.

The preview workflow is implemented with the emergency arbitration core in
:mod:`flagfederation.emergency` and the per-terminal local-lock replicas in
:mod:`flagfederation.cache`; this module re-exports the public entry points so
the workflow can be imported by name as well as dispatched through the
command journal under the ``preview`` group.
"""

from .cache import install_local_lock, local_lock_entries, local_locks
from .emergency import (
    PREVIEW_HANDLERS,
    check_preview,
    confirm_preview,
    forecast_device_window,
    joint_forecast,
    preview,
)

HANDLERS = dict(PREVIEW_HANDLERS)
HANDLERS['install_local_lock'] = install_local_lock

__all__ = [
    'HANDLERS',
    'PREVIEW_HANDLERS',
    'preview',
    'confirm_preview',
    'check_preview',
    'forecast_device_window',
    'joint_forecast',
    'install_local_lock',
    'local_locks',
    'local_lock_entries',
]
