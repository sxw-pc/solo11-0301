"""Maintain the capacity and admission state of a simulated field power feed."""

from .journal import fields, identifier, integer, one, require

SCHEMA = '''
CREATE TABLE IF NOT EXISTS field_feeds (
    id TEXT PRIMARY KEY, limit_units INTEGER NOT NULL, active INTEGER NOT NULL
);
'''


def feed(db, key):
    return one(db, 'SELECT * FROM field_feeds WHERE id=?', (key,), 'unknown_field_feed')


def open_feed(db, cmd, args):
    """Create a feed, or reopen a closed one for maintenance hand-back.

    Reopening never touches historical loads: they stay active until released
    individually, so a switch that already completed cannot be undone here. A
    reopened feed may not declare less capacity than its live commitments.
    """
    fields(args, ('feed', 'units'))
    key, units = identifier(args['feed']), integer(args['units'], 1, 10000)
    existing = db.execute('SELECT * FROM field_feeds WHERE id=?', (key,)).fetchone()
    if existing is None:
        db.execute('INSERT INTO field_feeds VALUES (?,?,1)', (key, units))
        return {'status': 'feed_available', 'feed': key, 'units': units}
    require(not existing['active'], 'feed_exists')
    occupied = db.execute("SELECT COALESCE(SUM(units),0) FROM power_loads "
                          "WHERE feed=? AND state IN ('active','pending')", (key,)).fetchone()[0]
    require(units >= occupied, 'feed_units_conflict', f'{units} < {occupied}')
    db.execute('UPDATE field_feeds SET active=1,limit_units=? WHERE id=?', (units, key))
    return {'status': 'feed_reopened', 'feed': key, 'units': units, 'occupied': occupied}


def close_feed(db, cmd, args):
    """Close a feed to new allocations; historical loads survive for release."""
    fields(args, ('feed',))
    current = feed(db, identifier(args['feed']))
    require(current['active'], 'feed_already_closed')
    db.execute('UPDATE field_feeds SET active=0 WHERE id=?', (current['id'],))
    return {'status': 'feed_closed', 'feed': current['id']}


HANDLERS = {'open_feed': open_feed, 'close_feed': close_feed}
