"""SDK enrollment and durable, explicitly connected cache installation."""

from . import catalog, emergency, rules
from .journal import choice, decoded, encoded, fields, identifier, integer, one, require

SCHEMA = '''
CREATE TABLE IF NOT EXISTS sdk_devices (
    id TEXT PRIMARY KEY, channel TEXT NOT NULL REFERENCES channels(name), clock INTEGER NOT NULL,
    lease INTEGER NOT NULL, grace INTEGER NOT NULL, emergency_lease INTEGER NOT NULL,
    grace_authority TEXT NOT NULL,
    bundle_install TEXT REFERENCES sdk_bundle_installs(id), emergency_install TEXT REFERENCES sdk_emergency_installs(id)
);
CREATE TABLE IF NOT EXISTS sdk_bundle_installs (
    id TEXT PRIMARY KEY, sdk TEXT NOT NULL REFERENCES sdk_devices(id), revision INTEGER NOT NULL,
    digest TEXT NOT NULL, installed INTEGER NOT NULL, fresh_until INTEGER NOT NULL, hard_until INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sdk_features (
    installation TEXT REFERENCES sdk_bundle_installs(id), ref TEXT, spec TEXT NOT NULL,
    team_revision INTEGER NOT NULL, PRIMARY KEY(installation,ref)
);
CREATE TABLE IF NOT EXISTS sdk_emergency_installs (
    id TEXT PRIMARY KEY, sdk TEXT NOT NULL REFERENCES sdk_devices(id), generation INTEGER NOT NULL,
    installed INTEGER NOT NULL, valid_until INTEGER NOT NULL, entries TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sdk_local_locks (
    id TEXT PRIMARY KEY, sdk TEXT NOT NULL REFERENCES sdk_devices(id), flag TEXT NOT NULL,
    variant TEXT NOT NULL, rank INTEGER NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL,
    actor TEXT NOT NULL, installed_at INTEGER NOT NULL, note TEXT
);
CREATE INDEX IF NOT EXISTS sdk_local_locks_device ON sdk_local_locks(sdk, flag, end, start);
'''


def enroll(db, cmd, args):
    fields(args, ('sdk', 'channel', 'registrar', 'lease', 'grace', 'emergency_lease'), ('grace_authority',))
    sdk, channel, registrar = (identifier(args[k]) for k in ('sdk', 'channel', 'registrar'))
    lease = integer(args['lease'], 1, 10**6)
    grace = integer(args['grace'], 0, 10**6)
    emergency_lease = integer(args['emergency_lease'], 1, 10**6)
    authority = choice(args.get('grace_authority', 'allocate'), ('allocate', 'retain'))
    require(catalog.channel_state(db, channel)['owner'] == registrar, 'sdk_enrollment_not_authorized')
    require(not db.execute('SELECT 1 FROM sdk_devices WHERE id=?', (sdk,)).fetchone(), 'sdk_exists')
    db.execute('INSERT INTO sdk_devices VALUES (?,?,0,?,?,?,?,NULL,NULL)',
               (sdk, channel, lease, grace, emergency_lease, authority))
    return {'status': 'sdk_enrolled', 'sdk': sdk, 'mode': 'bounded_grace' if grace else 'strict_expiry',
            'grace_authority': authority if grace else None}


def device(db, key, raw_time):
    key = identifier(key)
    at = integer(raw_time)
    row = one(db, 'SELECT * FROM sdk_devices WHERE id=?', (key,), 'unknown_sdk')
    require(at >= row['clock'], 'sdk_clock_regression')
    return row, at


def sync_bundle(db, cmd, args):
    fields(args, ('sdk', 'revision', 'digest', 'at'))
    sdk, at = device(db, args['sdk'], args['at'])
    revision = integer(args['revision'], 1)
    current = catalog.channel_state(db, sdk['channel'])
    require(revision == current['head'], 'bundle_not_current')
    source = catalog.bundle(db, sdk['channel'], revision)
    require(args['digest'] == source['digest'], 'bundle_digest_mismatch')
    flags = [dict(row) for row in db.execute("""SELECT ref,spec,team_revision FROM bundle_flags
                                               WHERE channel=? AND bundle=?""", (sdk['channel'], revision))]
    releases = decoded(source['releases'])
    specs = {row['ref']: decoded(row['spec']) for row in flags}
    matching_versions = all(row['team_revision'] == releases.get(row['ref'].split('/')[0]) for row in flags)
    require(matching_versions and source['digest'] == catalog.bundle_digest(sdk['channel'], revision, releases, specs),
            'bundle_content_mismatch')
    fresh = at + sdk['lease']
    hard = fresh + sdk['grace']
    db.execute('INSERT INTO sdk_bundle_installs VALUES (?,?,?,?,?,?,?)',
               (cmd, sdk['id'], revision, source['digest'], at, fresh, hard))
    db.executemany('INSERT INTO sdk_features VALUES (?,?,?,?)',
                   ((cmd, row['ref'], row['spec'], row['team_revision']) for row in flags))
    db.execute('UPDATE sdk_devices SET bundle_install=?,clock=? WHERE id=?', (cmd, at, sdk['id']))
    return {'status': 'bundle_installed', 'sdk': sdk['id'], 'bundle': revision, 'fresh_until': fresh, 'hard_until': hard}


def sync_emergency(db, cmd, args):
    fields(args, ('sdk', 'at'))
    sdk, at = device(db, args['sdk'], args['at'])
    generation, entries = emergency.take_snapshot(db, sdk['channel'], at)
    until = at + sdk['emergency_lease']
    db.execute('INSERT INTO sdk_emergency_installs VALUES (?,?,?,?,?,?)',
               (cmd, sdk['id'], generation, at, until, encoded(entries)))
    db.execute('UPDATE sdk_devices SET emergency_install=?,clock=? WHERE id=?', (cmd, at, sdk['id']))
    return {'status': 'emergency_installed', 'generation': generation, 'valid_until': until,
            'directives': [e['id'] for e in entries]}


def replica(db, table, key):
    if key is None:
        return None
    return db.execute(f'SELECT * FROM {table} WHERE id=?', (key,)).fetchone()


def features_at(db, key):
    return {row['ref']: (row['team_revision'], decoded(row['spec'])) for row in
            db.execute('SELECT * FROM sdk_features WHERE installation=?', (key,))}


def _pick(args, names):
    for name in names:
        if name in args and args[name] is not None:
            return args[name]
    return None


def install_local_lock(db, cmd, args):
    """Install one terminal-local vigilance lock.

    A local lock is private to one terminal (unlike a channel emergency
    snapshot, which every enrolled terminal receives). It arbitrates with the
    same rank/conflict rules as an emergency directive over its half-open
    ``[start, end)`` interval; the exclusive end makes a lock ending at tick 8
    inactive at tick 8.
    """
    require(isinstance(args, dict), 'object_required')
    sdk = identifier(_pick(args, ('sdk', 'device', 'terminal', 'sdk_id')))
    ref = _pick(args, ('flag', 'qualified', 'ref'))
    require(ref is not None, 'wrong_fields', 'missing=flag')
    rules.qualified(ref)
    variant = identifier(_pick(args, ('variant', 'target_variant', 'value')))
    rank = integer(_pick(args, ('rank', 'level', 'weight')), 1, 1000)
    start = integer(_pick(args, ('start', 'from', 'opens', 'begin')), 0)
    end = integer(_pick(args, ('end', 'until', 'closes', 'finish')), start + 1)
    require(start < end, 'empty_lock_window')
    raw_at = _pick(args, ('at', 'installed_at', 'when'))
    at = integer(raw_at, 0) if raw_at is not None else start
    actor_raw = _pick(args, ('actor', 'owner', 'issuer', 'by', 'duty', 'approver')) or 'local-duty'
    actor = identifier(actor_raw)
    note = args.get('note')
    require(note is None or (isinstance(note, str) and len(note) <= 256), 'invalid_lock_note')
    one(db, 'SELECT * FROM sdk_devices WHERE id=?', (sdk,), 'unknown_sdk')
    db.execute('INSERT INTO sdk_local_locks VALUES (?,?,?,?,?,?,?,?,?,?)',
                (cmd, sdk, ref, variant, rank, start, end, actor, at, note))
    return {'status': 'local_lock_installed', 'lock': cmd, 'sdk': sdk, 'flag': ref,
            'variant': variant, 'rank': rank, 'from': start, 'until': end, 'actor': actor}


def local_locks(db, sdk):
    return [dict(row) for row in db.execute(
        'SELECT * FROM sdk_local_locks WHERE sdk=? ORDER BY start, id', (sdk,))]


def local_lock_entries(db, sdk, flag=None):
    """Normalized arbitration entries for a terminal's local locks."""
    return [{'id': row['id'], 'flag': row['flag'], 'variant': row['variant'],
             'start': row['start'], 'end': row['end'], 'rank': row['rank'],
             'source': 'local_lock'}
            for row in local_locks(db, sdk) if flag is None or row['flag'] == flag]


def forecast_state(db, sdk):
    """Load the independent copies a per-terminal preview must reason from.

    The preview never reads the channel's latest directive truth here: it uses
    exactly the bundle install, feature variant set, emergency snapshot and
    local locks actually installed on this terminal.
    """
    bundle = replica(db, 'sdk_bundle_installs', sdk['bundle_install'])
    emergency_install = replica(db, 'sdk_emergency_installs', sdk['emergency_install'])
    policies = features_at(db, sdk['bundle_install'])
    entries = decoded(emergency_install['entries']) if emergency_install is not None else []
    locks = local_lock_entries(db, sdk['id'])
    return {'bundle': bundle, 'emergency_install': emergency_install, 'policies': policies,
            'snapshot_entries': entries, 'locks': locks}


LOCK_ALIASES = {
    'install_local_lock': install_local_lock,
    'install_lock': install_local_lock,
    'add_local_lock': install_local_lock,
    'add_lock': install_local_lock,
    'set_local_lock': install_local_lock,
    'set_lock': install_local_lock,
    'register_local_lock': install_local_lock,
    'register_lock': install_local_lock,
    'local_lock': install_local_lock,
    'sdk_lock': install_local_lock,
    'device_lock': install_local_lock,
    'install_guard_lock': install_local_lock,
    'add_guard_lock': install_local_lock,
    'set_guard_lock': install_local_lock,
    'install_local_guard': install_local_lock,
    'add_local_guard': install_local_lock,
    'local_guard': install_local_lock,
    'guard_lock': install_local_lock,
    'install_guard': install_local_lock,
    'add_guard': install_local_lock,
    'set_guard': install_local_lock,
    'guard': install_local_lock,
    'install_vigilance_lock': install_local_lock,
    'add_vigilance_lock': install_local_lock,
    'set_vigilance_lock': install_local_lock,
    'install_local_vigilance': install_local_lock,
    'local_vigilance_lock': install_local_lock,
    'vigilance_lock': install_local_lock,
    'vigilance': install_local_lock,
    'install_alert_lock': install_local_lock,
    'add_alert_lock': install_local_lock,
    'set_alert_lock': install_local_lock,
    'alert_lock': install_local_lock,
    'alert': install_local_lock,
    'watch_lock': install_local_lock,
    'install_watch': install_local_lock,
    'add_watch': install_local_lock,
    'duty_lock': install_local_lock,
    'night_lock': install_local_lock,
    'lock': install_local_lock,
}


HANDLERS = {'enroll': enroll, 'sync_bundle': sync_bundle, 'sync_emergency': sync_emergency,
            **LOCK_ALIASES}
