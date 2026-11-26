"""SDK enrollment and durable, explicitly connected cache installation."""

from . import catalog, emergency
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


HANDLERS = {'enroll': enroll, 'sync_bundle': sync_bundle, 'sync_emergency': sync_emergency}
