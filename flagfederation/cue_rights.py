"""Revisioned listening rules and independent terminal authorizations."""
from .journal import choice, fields, identifier, integer, one, require

SCHEMA = '''
CREATE TABLE IF NOT EXISTS cue_rule_revisions(revision INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS cue_quiet_ranges(
    revision INTEGER NOT NULL, sequence INTEGER NOT NULL, start INTEGER NOT NULL,
    stop INTEGER NOT NULL, PRIMARY KEY(revision, sequence));
CREATE TABLE IF NOT EXISTS cue_grants(
    id TEXT PRIMARY KEY, order_id TEXT NOT NULL, route TEXT NOT NULL, authority TEXT NOT NULL);
'''

ROUTE_AUTHORITIES = {'overlap': {'facilitator', 'listener'}, 'sequential': {'interpreter', 'scheduler'}}


def revise(db, key, args):
    values = fields(args, ('revision', 'quiet_ranges'))
    revision = integer(values['revision'], 1)
    current = db.execute('SELECT COALESCE(MAX(revision), 0) FROM cue_rule_revisions').fetchone()[0]
    require(revision == current + 1, 'cue_rule_not_next')
    require(isinstance(values['quiet_ranges'], list), 'cue_ranges_required')
    ranges = []
    for window in values['quiet_ranges']:
        window = fields(window, ('start', 'stop'))
        start = integer(window['start'])
        stop = integer(window['stop'], start + 1)
        ranges.append((start, stop))
    db.execute('INSERT INTO cue_rule_revisions VALUES (?)', (revision,))
    db.executemany('INSERT INTO cue_quiet_ranges VALUES (?, ?, ?, ?)',
                   [(revision, index, *window) for index, window in enumerate(ranges)])
    return {'status': 'accepted', 'revision': revision}


def grant(db, key, args):
    values = fields(args, ('order', 'route', 'authority'))
    order = identifier(values['order'])
    route = choice(values['route'], tuple(ROUTE_AUTHORITIES))
    authority = choice(values['authority'], ROUTE_AUTHORITIES[route])
    db.execute('INSERT INTO cue_grants VALUES (?, ?, ?, ?)', (key, order, route, authority))
    return {'status': 'accepted', 'order': order, 'route': route, 'authority': authority}


def authorization(db, order, route, grants):
    require(len(grants) == 2, 'cue_needs_two_grants')
    authorities = set()
    for grant_id in grants:
        row = one(db, 'SELECT * FROM cue_grants WHERE id=?', (grant_id,), 'cue_grant_missing')
        require((row['order_id'], row['route']) == (order, route), 'cue_grant_wrong_order_or_route')
        authorities.add(row['authority'])
    require(authorities == ROUTE_AUTHORITIES[route], 'cue_incomplete_authorities')


def active_revision(db):
    return one(db, 'SELECT revision FROM cue_rule_revisions ORDER BY revision DESC LIMIT 1',
               (), 'cue_rule_unavailable')[0]


def quiet_ranges(db, revision):
    """Return one revision's windows in insertion order as half-open [start, stop) pairs."""
    return [(row['start'], row['stop']) for row in
            db.execute('SELECT start,stop FROM cue_quiet_ranges WHERE revision=? ORDER BY sequence',
                       (revision,))]


def quiet_at(db, revision, tick):
    return db.execute('SELECT 1 FROM cue_quiet_ranges '
                      'WHERE revision=? AND start<=? AND stop>? LIMIT 1',
                      (revision, tick, tick)).fetchone() is not None


def blocked_tick(ranges, spans):
    """Earliest quiet tick inside any of the half-open spans, or None."""
    earliest = None
    for low, high in spans:
        require(low < high, 'invalid_span')
        for start, stop in ranges:
            tick = max(low, start)
            if tick < min(high, stop) and (earliest is None or tick < earliest):
                earliest = tick
    return earliest


HANDLERS = {'cue.revise': revise, 'cue.grant': grant}
