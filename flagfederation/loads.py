"""Apply a simulated feed commitment for a registered terminal."""

from .feeds import feed
from .journal import fields, identifier, integer, one, require

SCHEMA = '''
CREATE TABLE IF NOT EXISTS power_loads (
    id TEXT PRIMARY KEY, feed TEXT NOT NULL REFERENCES field_feeds(id),
    sdk TEXT NOT NULL REFERENCES sdk_devices(id), units INTEGER NOT NULL,
    state TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_load_per_device ON power_loads(sdk) WHERE state='active';
'''


def bind_load(db, cmd, args):
    fields(args, ('feed', 'sdk', 'units'))
    current = feed(db, identifier(args['feed']))
    sdk = identifier(args['sdk'])
    one(db, 'SELECT id FROM sdk_devices WHERE id=?', (sdk,), 'unknown_sdk')
    units = integer(args['units'], 1, 10000)
    require(current['active'], 'feed_closed')
    occupied = db.execute("SELECT COALESCE(SUM(units),0) FROM power_loads WHERE feed=? AND state='active'",
                          (current['id'],)).fetchone()[0]
    require(occupied + units <= current['limit_units'], 'feed_capacity_exceeded')
    require(not db.execute("SELECT 1 FROM power_loads WHERE sdk=? AND state='active'", (sdk,)).fetchone(),
            'load_already_bound')
    db.execute("INSERT INTO power_loads VALUES (?,?,?,?,'active')", (cmd, current['id'], sdk, units))
    return {'status': 'load_bound', 'load': cmd, 'feed': current['id'], 'sdk': sdk, 'units': units}


def release_load(db, cmd, args):
    fields(args, ('load',))
    key = identifier(args['load'])
    current = one(db, 'SELECT state FROM power_loads WHERE id=?', (key,), 'unknown_load')
    require(current['state'] == 'active', 'load_already_released')
    db.execute("UPDATE power_loads SET state='released' WHERE id=?", (key,))
    return {'status': 'load_released', 'load': key}


HANDLERS = {'bind_load': bind_load, 'release_load': release_load}
