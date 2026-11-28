"""Prepare listenable training cues for an offline equipment terminal."""
from . import cue_rights
from .journal import choice, decoded, encoded, fields, identifier, integer, one, require, unique_ids

SCHEMA = '''
CREATE TABLE IF NOT EXISTS cue_packs(
    pack TEXT PRIMARY KEY, order_id TEXT NOT NULL, route TEXT NOT NULL,
    revision INTEGER NOT NULL, frames TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cue_receipts(
    id TEXT PRIMARY KEY, pack TEXT NOT NULL REFERENCES cue_packs(pack), start INTEGER NOT NULL,
    stop INTEGER NOT NULL, revision INTEGER NOT NULL, frames TEXT NOT NULL);
'''


def clip(value, deadline):
    value = fields(value, ('token', 'start', 'length'))
    start = integer(value['start'], 0, deadline - 1)
    length = integer(value['length'], 1, deadline - start)
    return identifier(value['token']), start, length


def prepare(db, key, args):
    values = fields(args, ('order', 'route', 'grants', 'deadline', 'primary', 'translation'))
    order = identifier(values['order'])
    route = choice(values['route'], tuple(cue_rights.ROUTE_AUTHORITIES))
    cue_rights.authorization(db, order, route, unique_ids(values['grants']))
    deadline = integer(values['deadline'], 1, 8192)
    primary, primary_start, primary_length = clip(values['primary'], deadline)
    translation, requested, translation_length = clip(values['translation'], deadline)
    revision = cue_rights.active_revision(db)
    primary_stop = primary_start + primary_length
    translation_start = max(primary_stop, requested) if route == 'sequential' else requested
    translation_stop = translation_start + translation_length
    require(translation_stop <= deadline, 'cue_translation_over_deadline')
    frames = []
    for tick in range(min(primary_start, translation_start), max(primary_stop, translation_stop)):
        tokens = []
        if primary_start <= tick < primary_stop:
            tokens.append(primary)
        if translation_start <= tick < translation_stop:
            if tokens and cue_rights.quiet_at(db, revision, tick):
                require(False, 'cue_parallel_speech_blocked', f'tick={tick}')
            tokens.append(translation)
        frames.append({'tick': tick, 'tokens': tokens})
    db.execute('INSERT INTO cue_packs VALUES (?, ?, ?, ?, ?)', (key, order, route, revision, encoded(frames)))
    return {'status': 'accepted', 'pack': key, 'revision': revision,
            'primary_start': primary_start, 'translation_start': translation_start,
            'start': frames[0]['tick'], 'stop': frames[-1]['tick'] + 1}


def listen(db, key, args):
    values = fields(args, ('pack', 'start', 'stop'))
    pack = identifier(values['pack'])
    row = one(db, 'SELECT * FROM cue_packs WHERE pack=?', (pack,), 'cue_pack_missing')
    all_frames = decoded(row['frames'])
    start = integer(values['start'], all_frames[0]['tick'], all_frames[-1]['tick'])
    stop = integer(values['stop'], start + 1, all_frames[-1]['tick'] + 1)
    frames = [frame for frame in all_frames if start <= frame['tick'] < stop]
    db.execute('INSERT INTO cue_receipts VALUES (?, ?, ?, ?, ?, ?)',
               (key, pack, start, stop, row['revision'], encoded(frames)))
    return {'status': 'accepted', 'receipt': key, 'revision': row['revision'], 'frames': frames}


def read_receipt(db, key, args):
    args = fields(args, ('receipt',))
    row = one(db, 'SELECT * FROM cue_receipts WHERE id=?', (identifier(args['receipt']),), 'cue_receipt_missing')
    return {'status': 'accepted', 'receipt': row['id'], 'revision': row['revision'], 'frames': decoded(row['frames'])}


HANDLERS = {'cue.prepare': prepare, 'cue.listen': listen, 'cue.receipt': read_receipt}
