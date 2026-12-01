"""Apply simulated feed commitments for registered terminals.

A load is ``active`` once the terminal uses it, ``pending`` while a switch
bridge waits for the new connection to be confirmed, and ``released`` after
the old line is handed back. Only the confirmation stage may hold two feeds at
once: an active load is never dropped before its replacement is confirmed.
"""

from .feeds import feed
from .journal import fields, identifier, integer, one, require

SCHEMA = '''
CREATE TABLE IF NOT EXISTS power_loads (
    id TEXT PRIMARY KEY, feed TEXT NOT NULL REFERENCES field_feeds(id),
    sdk TEXT NOT NULL REFERENCES sdk_devices(id), units INTEGER NOT NULL,
    state TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_load_per_device ON power_loads(sdk) WHERE state='active';
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_load_per_device ON power_loads(sdk) WHERE state='pending';
'''

IN_USE = "state='active' OR state='pending'"


def occupied(db, key):
    """Units committed on a feed, counting the confirming bridge."""
    return db.execute(f'SELECT COALESCE(SUM(units),0) FROM power_loads WHERE feed=? AND ({IN_USE})',
                      (key,)).fetchone()[0]


def current_load(db, sdk):
    return db.execute(f"SELECT * FROM power_loads WHERE sdk=? AND ({IN_USE}) "
                      "ORDER BY CASE state WHEN 'active' THEN 0 ELSE 1 END LIMIT 1", (sdk,)).fetchone()


def require_room(db, key, units):
    """Admit new units on a feed under active-plus-pending accounting.

    A pending bridge already occupies its destination, so it cannot be
    overbooked by a later step of the same switch. Released historical loads
    hold no units; they remain recorded but are free of capacity.
    """
    row = feed(db, key)
    require(row['active'], 'feed_closed')
    require(occupied(db, key) + units <= row['limit_units'], 'feed_capacity_exceeded', key)
    return row


def bind_load(db, cmd, args):
    fields(args, ('feed', 'sdk', 'units'))
    current = feed(db, identifier(args['feed']))
    sdk = identifier(args['sdk'])
    one(db, 'SELECT id FROM sdk_devices WHERE id=?', (sdk,), 'unknown_sdk')
    units = integer(args['units'], 1, 10000)
    require(current['active'], 'feed_closed')
    require(occupied(db, current['id']) + units <= current['limit_units'], 'feed_capacity_exceeded')
    require(not db.execute(f"SELECT 1 FROM power_loads WHERE sdk=? AND ({IN_USE})", (sdk,)).fetchone(),
            'load_already_bound')
    db.execute("INSERT INTO power_loads VALUES (?,?,?,?,'active')", (cmd, current['id'], sdk, units))
    return {'status': 'load_bound', 'load': cmd, 'feed': current['id'], 'sdk': sdk, 'units': units}


def release_load(db, cmd, args):
    fields(args, ('load',))
    key = identifier(args['load'])
    current = one(db, 'SELECT * FROM power_loads WHERE id=?', (key,), 'unknown_load')
    require(current['state'] in ('active', 'pending'), 'load_already_released')
    if current['state'] == 'pending':
        db.execute("UPDATE power_loads SET state='released' WHERE id=?", (key,))
        return {'status': 'load_released', 'load': key, 'feed': current['feed'], 'sdk': current['sdk'],
                'state': 'pending_cancelled'}
    waiting = db.execute("SELECT feed FROM power_loads WHERE sdk=? AND state='pending'",
                         (current['sdk'],)).fetchone()
    require(waiting is None, 'load_switch_unconfirmed', waiting['feed'] if waiting is not None else '')
    db.execute("UPDATE power_loads SET state='released' WHERE id=?", (key,))
    return {'status': 'load_released', 'load': key, 'feed': current['feed'], 'sdk': current['sdk'],
            'state': 'outage'}


def attach_pending(db, command, sdk, feed_key, units):
    """Join the new feed as pending while the old active load stays live.

    This is the only phase allowed to hold two feeds for one terminal. Both
    sides are checked here: the old load must exist untouched and the new
    feed must still admit the units.
    """
    row = require_room(db, feed_key, units)
    active = one(db, "SELECT * FROM power_loads WHERE sdk=? AND state='active'", (sdk,), 'load_absent')
    require(active['feed'] != feed_key, 'load_already_bound')
    require(active['units'] == units, 'load_units_conflict')
    require(not db.execute("SELECT 1 FROM power_loads WHERE sdk=? AND state='pending'", (sdk,)).fetchone(),
            'load_switch_pending')
    db.execute("INSERT INTO power_loads VALUES (?,?,?,?,'pending')", (command, row['id'], sdk, units))
    return row


def confirm_pending(db, sdk, feed_key):
    """Confirm the bridge: release the old active load, promote the pending one."""
    pending = one(db, "SELECT * FROM power_loads WHERE sdk=? AND state='pending'", (sdk,), 'load_switch_absent')
    require(pending['feed'] == feed_key, 'switch_step_mismatch')
    active = one(db, "SELECT * FROM power_loads WHERE sdk=? AND state='active'", (sdk,), 'load_absent')
    require(active['feed'] != pending['feed'], 'load_already_bound')
    require(active['units'] == pending['units'], 'load_units_conflict')
    db.execute("UPDATE power_loads SET state='released' WHERE id=?", (active['id'],))
    db.execute("UPDATE power_loads SET state='active' WHERE id=?", (pending['id'],))
    return active


def pause_load(db, sdk):
    """Drop an active load inside an approved outage window."""
    require(not db.execute("SELECT 1 FROM power_loads WHERE sdk=? AND state='pending'", (sdk,)).fetchone(),
            'load_switch_unconfirmed')
    active = one(db, "SELECT * FROM power_loads WHERE sdk=? AND state='active'", (sdk,), 'load_absent')
    db.execute("UPDATE power_loads SET state='released' WHERE id=?", (active['id'],))
    return active


def resume_load(db, command, sdk, feed_key, units):
    """Reconnect one terminal on the named feed after an approved pause."""
    row = require_room(db, feed_key, units)
    require(not db.execute(f"SELECT 1 FROM power_loads WHERE sdk=? AND ({IN_USE})", (sdk,)).fetchone(),
            'load_already_bound')
    db.execute("INSERT INTO power_loads VALUES (?,?,?,?,'active')", (command, row['id'], sdk, units))
    return row


HANDLERS = {'bind_load': bind_load, 'release_load': release_load}
