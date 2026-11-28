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
    fields(args, ('feed', 'units'))
    key, units = identifier(args['feed']), integer(args['units'], 1, 10000)
    require(not db.execute('SELECT 1 FROM field_feeds WHERE id=?', (key,)).fetchone(), 'feed_exists')
    db.execute('INSERT INTO field_feeds VALUES (?,?,1)', (key, units))
    return {'status': 'feed_available', 'feed': key, 'units': units}


def close_feed(db, cmd, args):
    fields(args, ('feed',))
    current = feed(db, identifier(args['feed']))
    require(current['active'], 'feed_already_closed')
    db.execute('UPDATE field_feeds SET active=0 WHERE id=?', (current['id'],))
    return {'status': 'feed_closed', 'feed': current['id']}


HANDLERS = {'open_feed': open_feed, 'close_feed': close_feed}
