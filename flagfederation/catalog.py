"""Independently owned revisions and atomically sealed federation bundles."""

from hashlib import sha256

from .journal import decoded, encoded, fields, identifier, integer, one, require
from .rules import qualified, validate_flag

SCHEMA = '''
CREATE TABLE IF NOT EXISTS team_spaces (
    name TEXT PRIMARY KEY, owner TEXT NOT NULL, head INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS team_revisions (
    space TEXT, revision INTEGER, parent INTEGER NOT NULL, manifest TEXT NOT NULL,
    PRIMARY KEY(space,revision), FOREIGN KEY (space) REFERENCES team_spaces(name)
);
CREATE TABLE IF NOT EXISTS flag_lineage (
    space TEXT, flag TEXT, epoch INTEGER NOT NULL, variants TEXT NOT NULL, present INTEGER NOT NULL,
    PRIMARY KEY(space,flag), FOREIGN KEY (space) REFERENCES team_spaces(name)
);
CREATE TABLE IF NOT EXISTS channels (
    name TEXT PRIMARY KEY, owner TEXT NOT NULL, head INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS bundles (
    channel TEXT, revision INTEGER, parent INTEGER NOT NULL, releases TEXT NOT NULL, digest TEXT NOT NULL,
    PRIMARY KEY(channel,revision), FOREIGN KEY (channel) REFERENCES channels(name)
);
CREATE TABLE IF NOT EXISTS channel_pins (
    channel TEXT, space TEXT, revision INTEGER NOT NULL, PRIMARY KEY(channel,space),
    FOREIGN KEY (channel) REFERENCES channels(name),
    FOREIGN KEY (space,revision) REFERENCES team_revisions(space,revision)
);
CREATE TABLE IF NOT EXISTS bundle_flags (
    channel TEXT, bundle INTEGER, ref TEXT, spec TEXT NOT NULL, team_revision INTEGER NOT NULL,
    PRIMARY KEY(channel,bundle,ref), FOREIGN KEY (channel,bundle) REFERENCES bundles(channel,revision)
);
'''


def _create_owner(db, args, table, status):
    fields(args, ('name', 'owner'))
    name, owner = (identifier(args[key]) for key in ('name', 'owner'))
    require(not db.execute(f'SELECT 1 FROM {table} WHERE name=?', (name,)).fetchone(), 'authority_already_exists')
    db.execute(f'INSERT INTO {table} VALUES (?,?,0)', (name, owner))
    return {'status': status, 'name': name, 'owner': owner}


def space(db, cmd, args):
    return _create_owner(db, args, 'team_spaces', 'space_registered')


def channel(db, cmd, args):
    return _create_owner(db, args, 'channels', 'channel_registered')


def channel_state(db, name):
    return one(db, 'SELECT * FROM channels WHERE name=?', (name,), 'unknown_channel')


def revise(db, cmd, args):
    fields(args, ('space', 'owner', 'expect', 'revision', 'flags'))
    space_name, owner = (identifier(args[k]) for k in ('space', 'owner'))
    expected, revision = integer(args['expect']), integer(args['revision'], 1)
    parent = one(db, 'SELECT * FROM team_spaces WHERE name=?', (space_name,), 'unknown_space')
    require(parent['owner'] == owner, 'wrong_space_owner')
    require(parent['head'] == expected and revision == expected + 1, 'stale_team_revision')
    flags = args['flags']
    require(isinstance(flags, dict) and len(flags) <= 128, 'invalid_team_manifest')
    previous = {row['flag']: row for row in db.execute('SELECT * FROM flag_lineage WHERE space=?', (space_name,))}
    for name, spec in flags.items():
        identifier(name)
        validate_flag(spec)
        old = previous.get(name)
        if old is None:
            continue
        new_epoch = spec['epoch']
        require(new_epoch >= old['epoch'], 'allocation_epoch_regression', name)
        changed_variants = sorted(spec['variants']) != decoded(old['variants'])
        require(new_epoch > old['epoch'] or (old['present'] and not changed_variants),
                'new_allocation_epoch_required', name)
    db.execute('UPDATE flag_lineage SET present=0 WHERE space=?', (space_name,))
    db.executemany('''INSERT INTO flag_lineage VALUES (?,?,?,?,1)
                      ON CONFLICT(space,flag) DO UPDATE SET
                      epoch=excluded.epoch,variants=excluded.variants,present=1''',
                   ((space_name, name, spec['epoch'], encoded(sorted(spec['variants'])))
                    for name, spec in flags.items()))
    db.execute('INSERT INTO team_revisions VALUES (?,?,?,?)', (space_name, revision, expected, encoded(flags)))
    db.execute('UPDATE team_spaces SET head=? WHERE name=?', (revision, space_name))
    return {'status': 'revision_published', 'space': space_name, 'revision': revision, 'flags': sorted(flags)}


def _verify_dependencies(flags):
    require(len(flags) <= 256, 'bundle_too_large')
    for ref, flag in flags.items():
        for dep, variant in flag['prerequisites'].items():
            require(dep in flags, 'prerequisite_missing', f'{ref} -> {dep}')
            require(variant in flags[dep]['variants'], 'prerequisite_variant_missing', f'{ref} -> {dep}:{variant}')
    stack, final = set(), set()

    def visit(ref):
        require(ref not in stack, 'prerequisite_cycle', ref)
        if ref in final:
            return
        stack.add(ref)
        for dep in flags[ref]['prerequisites']:
            visit(dep)
        stack.remove(ref)
        final.add(ref)

    for ref in sorted(flags):
        visit(ref)


def bundle_digest(channel_name, revision, releases, flags):
    payload = {'channel': channel_name, 'revision': revision, 'releases': releases, 'flags': flags}
    return sha256(encoded(payload).encode('utf-8')).hexdigest()


def seal(db, cmd, args):
    fields(args, ('channel', 'owner', 'expect', 'revision', 'releases'))
    key, owner = (identifier(args[k]) for k in ('channel', 'owner'))
    expected, revision = integer(args['expect']), integer(args['revision'], 1)
    state = channel_state(db, key)
    require(state['owner'] == owner, 'wrong_channel_owner')
    require(state['head'] == expected and revision == expected + 1, 'stale_channel_revision')
    releases = args['releases']
    require(isinstance(releases, dict) and 1 <= len(releases) <= 32, 'invalid_release_matrix')
    previous = dict(db.execute('SELECT space,revision FROM channel_pins WHERE channel=?', (key,)))
    flags = {}
    for space_name, selected in sorted(releases.items()):
        identifier(space_name)
        number = integer(selected, 1)
        require(number >= previous.get(space_name, 0), 'channel_release_rollback', space_name)
        row = one(db, 'SELECT manifest FROM team_revisions WHERE space=? AND revision=?',
                  (space_name, number), 'unknown_team_revision')
        flags.update({f'{space_name}/{name}': spec for name, spec in decoded(row['manifest']).items()})
    _verify_dependencies(flags)
    digest = bundle_digest(key, revision, releases, flags)
    db.execute('INSERT INTO bundles VALUES (?,?,?,?,?)', (key, revision, expected, encoded(releases), digest))
    db.executemany('INSERT INTO bundle_flags VALUES (?,?,?,?,?)',
                   ((key, revision, ref, encoded(flag), releases[qualified(ref)[0]]) for ref, flag in flags.items()))
    db.executemany('''INSERT INTO channel_pins VALUES (?,?,?) ON CONFLICT(channel,space)
                      DO UPDATE SET revision=excluded.revision''',
                   ((key, name, release) for name, release in sorted(releases.items())))
    db.execute('UPDATE channels SET head=? WHERE name=?', (revision, key))
    return {'status': 'bundle_sealed', 'channel': key, 'revision': revision, 'digest': digest,
            'releases': releases, 'flags': sorted(flags)}


def bundle(db, channel_name, revision):
    return one(db, 'SELECT * FROM bundles WHERE channel=? AND revision=?',
               (channel_name, revision), 'unknown_bundle')


def flag_at(db, channel_name, revision, ref):
    return db.execute('SELECT * FROM bundle_flags WHERE channel=? AND bundle=? AND ref=?',
                      (channel_name, revision, ref)).fetchone()


HANDLERS = {'space': space, 'channel': channel, 'revise': revise, 'seal': seal}
