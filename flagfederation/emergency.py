"""Scoped emergency grants, append-only directives, and SDK snapshot arbitration."""

from .catalog import channel_state, flag_at
from .journal import decoded, encoded, fields, identifier, integer, one, require, unique_ids
from .rules import qualified

SCHEMA = '''
CREATE TABLE IF NOT EXISTS emergency_channels (
    channel TEXT PRIMARY KEY REFERENCES channels(name), clock INTEGER NOT NULL, generation INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS authority_grants (
    id TEXT PRIMARY KEY, channel TEXT NOT NULL REFERENCES channels(name), flag TEXT NOT NULL,
    issuer TEXT NOT NULL, rank INTEGER NOT NULL, variants TEXT NOT NULL, max_duration INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS directives (
    id TEXT PRIMARY KEY, channel TEXT NOT NULL REFERENCES channels(name), grant_id TEXT NOT NULL
    REFERENCES authority_grants(id), flag TEXT NOT NULL, variant TEXT NOT NULL, start INTEGER NOT NULL,
    end INTEGER NOT NULL, issued_at INTEGER NOT NULL, generation INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS directives_channel ON directives(channel, end, generation);
CREATE TABLE IF NOT EXISTS withdrawals (
    directive TEXT PRIMARY KEY REFERENCES directives(id), at INTEGER NOT NULL, command TEXT NOT NULL,
    generation INTEGER NOT NULL
);
'''


def _feature(db, channel, flag):
    row = flag_at(db, channel['name'], channel['head'], flag)
    require(row is not None, 'unknown_current_flag', flag)
    return decoded(row['spec'])


def grant(db, cmd, args):
    fields(args, ('channel', 'owner', 'issuer', 'flag', 'rank', 'variants', 'max_duration'))
    key, owner, issuer = (identifier(args[k]) for k in ('channel', 'owner', 'issuer'))
    flag = args['flag']
    qualified(flag)
    rank = integer(args['rank'], 1, 1000)
    duration = integer(args['max_duration'], 1)
    variants = unique_ids(args['variants'])
    channel = channel_state(db, key)
    require(owner == channel['owner'], 'wrong_channel_owner')
    require(variants and set(variants) <= set(_feature(db, channel, flag)['variants']), 'grant_variant_not_available')
    db.execute('INSERT INTO authority_grants VALUES (?,?,?,?,?,?,?)',
               (cmd, key, flag, issuer, rank, encoded(sorted(variants)), duration))
    return {'status': 'authority_granted', 'grant': cmd, 'issuer': issuer, 'flag': flag, 'rank': rank}


def clock(db, channel, at, *, change=False):
    row = db.execute('SELECT * FROM emergency_channels WHERE channel=?', (channel,)).fetchone()
    require(row is None or at >= row['clock'], 'emergency_clock_regression')
    generation = (row['generation'] if row is not None else 0) + int(change)
    db.execute('''INSERT INTO emergency_channels VALUES (?,?,?) ON CONFLICT(channel) DO UPDATE SET
                  clock=excluded.clock,generation=excluded.generation''', (channel, at, generation))
    return generation


def issue(db, cmd, args):
    fields(args, ('grant', 'issuer', 'flag', 'variant', 'at', 'start', 'end'))
    grant_id, issuer, variant = (identifier(args[k]) for k in ('grant', 'issuer', 'variant'))
    flag = args['flag']
    qualified(flag)
    at = integer(args['at'])
    start = integer(args['start'], at)
    end = integer(args['end'], start + 1)
    allowed = one(db, 'SELECT * FROM authority_grants WHERE id=?', (grant_id,), 'unknown_grant')
    require(issuer == allowed['issuer'] and flag == allowed['flag'], 'wrong_grant_scope')
    require(variant in decoded(allowed['variants']) and end - start <= allowed['max_duration'], 'grant_limit_exceeded')
    key = allowed['channel']
    require(variant in _feature(db, channel_state(db, key), flag)['variants'], 'directive_variant_not_available')
    generation = clock(db, key, at, change=True)
    db.execute('INSERT INTO directives VALUES (?,?,?,?,?,?,?,?,?)',
               (cmd, key, grant_id, flag, variant, start, end, at, generation))
    return {'status': 'directive_issued', 'directive': cmd, 'generation': generation, 'from': start, 'until': end}


def withdraw(db, cmd, args):
    fields(args, ('directive', 'actor', 'at'))
    directive, actor = (identifier(args[k]) for k in ('directive', 'actor'))
    at = integer(args['at'])
    current = one(db, '''SELECT d.*,g.issuer,c.owner FROM directives d JOIN authority_grants g ON g.id=d.grant_id
                        JOIN channels c ON c.name=d.channel WHERE d.id=?''', (directive,), 'unknown_directive')
    require(actor in (current['issuer'], current['owner']), 'withdrawal_not_authorized')
    require(not db.execute('SELECT 1 FROM withdrawals WHERE directive=?', (directive,)).fetchone(),
            'directive_already_withdrawn')
    generation = clock(db, current['channel'], at, change=True)
    db.execute('INSERT INTO withdrawals VALUES (?,?,?,?)', (directive, at, cmd, generation))
    return {'status': 'directive_withdrawn', 'directive': directive, 'generation': generation, 'effective': at}


def take_snapshot(db, channel, at):
    generation = clock(db, channel, at)
    entries = db.execute('''SELECT d.id,d.flag,d.variant,d.start,d.end,g.rank
                            FROM directives d JOIN authority_grants g ON g.id=d.grant_id
                            LEFT JOIN withdrawals w ON w.directive=d.id
                            WHERE d.channel=? AND d.end>? AND w.directive IS NULL
                            ORDER BY d.id''', (channel, at))
    return generation, [dict(row) for row in entries]


def arbitration(entries, at, variants):
    active = [e for e in entries if e['start'] <= at < e['end']]
    if not active:
        return None
    top = max(e['rank'] for e in active)
    winners = [e for e in active if e['rank'] == top]
    distinct = {e['variant'] for e in winners}
    evidence = {'rank': top, 'winners': [e['id'] for e in winners],
                'suppressed': [e['id'] for e in active if e['rank'] < top]}
    if len(distinct) > 1:
        return 'override_conflict', None, evidence
    only = winners[0]['variant']
    reason = 'emergency_override' if only in variants else 'override_incompatible'
    return reason, only if reason == 'emergency_override' else None, evidence


HANDLERS = {'grant': grant, 'issue': issue, 'withdraw': withdraw}
