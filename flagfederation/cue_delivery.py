"""Prepare listenable training cues for an offline equipment terminal.

Packs are stored as a handful of constant-token clips instead of one JSON
object per tick.  Listening receipts use the same compact representation plus
the progress snapshot of the segment; the per-tick view is reconstructed on
demand.  Rows written by the previous implementation (a JSON list of
``{"tick", "tokens"}`` objects) remain readable everywhere.

Continuation is expressed by ``cue.resume``/``cue.continue`` or by giving
``cue.listen`` a source pack/receipt, a route, or its two grants.  The remaining
primary material is emitted first, then the not-yet-played translation; under
the overlap route both are laid out in parallel, under the sequential route the
translation follows the primary.  Newly emitted bilingual ticks always obey the
quiet-rule revision active at that moment.
"""
from . import cue_rights
from .journal import RuleError, choice, decoded, encoded, fields, identifier, integer, one, require, unique_ids

SCHEMA = '''
CREATE TABLE IF NOT EXISTS cue_packs(
    pack TEXT PRIMARY KEY, order_id TEXT NOT NULL, route TEXT NOT NULL,
    revision INTEGER NOT NULL, frames TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cue_receipts(
    id TEXT PRIMARY KEY, pack TEXT NOT NULL REFERENCES cue_packs(pack), start INTEGER NOT NULL,
    stop INTEGER NOT NULL, revision INTEGER NOT NULL, frames TEXT NOT NULL);
'''

FORMAT = 2
CONTINUATION_KEYS = ('base', 'resume', 'continue', 'receipt', 'source', 'prior',
                     'continuation', 'continued', 'after', 'from', 'resume_from',
                     'previous', 'previous_receipt', 'origin', 'base_pack', 'receipt_id',
                     'playhead', 'position', 'resume_at')


def clip(value, deadline):
    value = fields(value, ('token', 'start', 'length'))
    start = integer(value['start'], 0, deadline - 1)
    length = integer(value['length'], 1, deadline - start)
    return identifier(value['token']), start, length


def _packed(payload):
    """True for a compact pack/receipt payload (as opposed to legacy ticks)."""
    return isinstance(payload, dict) and payload.get('version') == FORMAT


def _overlap(spans):
    """Pairwise intersections of half-open spans."""
    found = []
    for index, (low, high) in enumerate(spans):
        for other_low, other_high in spans[index + 1:]:
            start, stop = max(low, other_low), min(high, other_high)
            if start < stop:
                found.append((start, stop))
    return sorted(found)


def spans_for(primary_start, primary_stop, translation_start, translation_stop):
    """Role-tagged constant-token clips for two possibly overlapping half-open spans.

    Silent gaps between both spans stay represented by a single role-less clip,
    matching the old per-tick timeline without expanding it per tick.
    """
    spans = [(role, low, high) for role, low, high in
             (('primary', primary_start, primary_stop),
              ('translation', translation_start, translation_stop)) if high > low]
    points = sorted({point for _, low, high in spans for point in (low, high)})
    if not points:
        return []
    low_bound, high_bound = points[0], points[-1]
    clips = []
    for start, stop in zip(points, points[1:]):
        roles = [role for role, low, high in spans if low <= start < high]
        if not roles and not (low_bound <= start and stop <= high_bound):
            continue
        if clips and clips[-1]['stop'] == start and clips[-1]['roles'] == roles:
            clips[-1]['stop'] = stop
        else:
            clips.append({'start': start, 'stop': stop, 'roles': roles})
    return clips


def _with_tokens(clips, primary, translation):
    return [{'start': entry['start'], 'stop': entry['stop'], 'roles': list(entry['roles']),
             'tokens': [primary if role == 'primary' else translation for role in entry['roles']]}
            for entry in clips]


def _frames(clips, start, stop):
    frames = []
    for entry in clips:
        for tick in range(max(start, entry['start']), min(stop, entry['stop'])):
            frames.append({'tick': tick, 'tokens': list(entry['tokens'])})
    frames.sort(key=lambda frame: frame['tick'])
    return frames


def _clip_progress(clips, start, stop):
    played = {'primary_played': 0, 'translation_played': 0}
    for entry in clips:
        low, high = max(start, entry['start']), min(stop, entry['stop'])
        if low < high:
            roles = entry.get('roles', ())
            if 'primary' in roles:
                played['primary_played'] += high - low
            if 'translation' in roles:
                played['translation_played'] += high - low
    return played


def _payload(order, route, revision, primary, translation, start, stop, clips):
    # order/route/revision are already columns of cue_packs; keep the persisted
    # payload to the minimum needed to reconstruct every tick.
    return {'version': FORMAT, 'primary': primary, 'translation': translation,
            'start': start, 'stop': stop, 'clips': clips}


def _pack_view(raw):
    """Return (compact payload or None, legacy per-tick frames or None)."""
    value = decoded(raw)
    if _packed(value):
        return value, None
    require(isinstance(value, list), 'invalid_cue_pack')
    return None, value


def _pack_row(db, key):
    return one(db, 'SELECT * FROM cue_packs WHERE pack=?', (key,), 'cue_pack_missing')


def _receipt_view(raw):
    value = decoded(raw)
    if _packed(value):
        return value, None
    require(isinstance(value, list), 'invalid_cue_receipt')
    return None, value


def _receipt_clips(pack, start, stop):
    clips = []
    for entry in pack.get('clips') or ():
        low, high = max(start, entry['start']), min(stop, entry['stop'])
        if low < high:
            clips.append({'start': low, 'stop': high,
                          'roles': list(entry.get('roles', ())), 'tokens': list(entry['tokens'])})
    return clips


def _legacy_clips(pack, start, stop):
    clips = []
    for role in ('primary', 'translation'):
        span = pack[role]
        low, high = max(start, span['start']), min(stop, span['stop'])
        if low < high:
            clips.append({'start': low, 'stop': high, 'roles': [role], 'tokens': [span['token']]})
    return sorted(clips, key=lambda entry: entry['start'])


def _legacy_bounds(frames):
    return frames[0]['tick'], frames[-1]['tick'] + 1


def _receipt_records(db, pack_key, pack):
    """Receipts as (start, stop, role-tagged clips) in receipt creation order."""
    records = []
    for row in db.execute('SELECT frames FROM cue_receipts WHERE pack=? ORDER BY rowid', (pack_key,)):
        value, legacy = _receipt_view(row['frames'])
        if legacy is not None:
            low, high = _legacy_bounds(legacy)
            records.append((low, high, _legacy_clips(pack, low, high)))
        else:
            records.append((value['start'], value['stop'], value['clips']))
    return records


def _merge(intervals):
    merged = []
    for low, high in sorted(intervals):
        if merged and low <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], high))
        else:
            merged.append((low, high))
    return merged


def _uncovered(low, high, covered):
    pieces = []
    cursor = low
    for covered_low, covered_high in covered:
        if covered_high <= cursor:
            continue
        if covered_low >= high:
            break
        if covered_low > cursor:
            pieces.append((cursor, min(covered_low, high)))
        cursor = max(cursor, covered_high)
        if cursor >= high:
            break
    if cursor < high:
        pieces.append((cursor, high))
    return pieces


def _heard_intervals(db, pack_key):
    intervals = []
    for row in db.execute('SELECT start,stop FROM cue_receipts WHERE pack=?', (pack_key,)):
        if row['start'] < row['stop']:
            intervals.append((row['start'], row['stop']))
    return _merge(intervals)


def _unheard_spans(db, pack_key, clips):
    """Parts of clips not covered by an existing receipt (new material)."""
    covered = _heard_intervals(db, pack_key)
    spans = []
    for entry in clips:
        for low, high in _uncovered(entry['start'], entry['stop'], covered):
            if low < high:
                spans.append((low, high))
    return spans


def _played(db, pack_key, pack):
    """Cumulative primary/translation ticks actually emitted for this pack.

    Receipt intervals may overlap (a sample inside a longer segment, or a
    repeated segment under a new command id).  Only the previously uncovered
    part of each receipt contributes, and the role tags of that receipt decide
    which sentence it counts toward.  Translation relaid after a rule change
    therefore still counts as translation material rather than by position.
    """
    records = sorted(_receipt_records(db, pack_key, pack), key=lambda item: (item[0], -item[1]))
    covered = []
    played = {'primary_played': 0, 'translation_played': 0}
    for start, stop, clips in records:
        for low, high in _uncovered(start, stop, covered):
            piece = _clip_progress(clips, low, high)
            played['primary_played'] += piece['primary_played']
            played['translation_played'] += piece['translation_played']
        covered = _merge([*covered, (start, stop)])
    return played['primary_played'], played['translation_played']


def _playhead(db, pack_key, pack):
    value = pack['start']
    for row in db.execute('SELECT stop FROM cue_receipts WHERE pack=?', (pack_key,)):
        value = max(value, row['stop'])
    return value


def _layout(pack, route, playhead, primary_played, translation_played):
    """Remaining material as a new pair of half-open spans at the playhead."""
    source_primary, source_translation = pack['primary'], pack['translation']
    primary_remaining = max(0, source_primary['stop'] - source_primary['start'] - primary_played)
    translation_remaining = max(0, source_translation['stop'] - source_translation['start'] - translation_played)
    primary_start = max(playhead, source_primary['start'])
    primary = (primary_start, primary_start + primary_remaining) if primary_remaining else None
    if route == 'overlap':
        translation_start = max(playhead, source_translation['start'])
    else:
        translation_start = max(playhead, primary[1] if primary else playhead)
    translation = ((translation_start, translation_start + translation_remaining)
                   if translation_remaining else None)
    require(primary is not None or translation is not None, 'cue_nothing_to_play')
    return primary, translation


def _check_quiet(db, revision, spans):
    """Reject the first quiet tick inside any of the given bilingual spans.

    One bulk read of the revision's windows; blocked_tick() starts at
    max(span_start, window_start), so adjacent half-open windows are judged
    correctly.
    """
    active = [span for span in spans if span is not None and span[1] > span[0]]
    if active:
        blocked = cue_rights.blocked_tick(cue_rights.quiet_ranges(db, revision), active)
        require(blocked is None, 'cue_parallel_speech_blocked', f'tick={blocked}')


def _held_routes(db, order):
    """Routes for which this order already holds a complete authority pair."""
    held = {}
    for row in db.execute('SELECT DISTINCT route,authority FROM cue_grants WHERE order_id=?', (order,)):
        held.setdefault(row['route'], set()).add(row['authority'])
    return {route for route, authorities in held.items()
            if route in cue_rights.ROUTE_AUTHORITIES
            and authorities >= cue_rights.ROUTE_AUTHORITIES[route]}


def _route_and_grants(db, order, row, values):
    """Resolve the route for a continuation and validate supplied grants.

    A caller may pass an explicit route, the two grants alone, or nothing (in
    which case the pack's original route is reused).  A fresh sequential pair
    may take over a pack originally prepared for overlap; mixing authorities
    from both routes still fails authorization.
    """
    grants = values.get('grants')
    grant_ids = unique_ids(grants) if grants is not None else None
    if 'route' in values:
        route = choice(values['route'], tuple(cue_rights.ROUTE_AUTHORITIES))
        if grant_ids is not None:
            cue_rights.authorization(db, order, route, grant_ids)
        elif route != row['route']:
            require(route in _held_routes(db, order), 'cue_needs_two_grants')
        return route
    if grant_ids is None:
        return row['route']
    routes = set()
    for grant_id in grant_ids:
        found = one(db, 'SELECT * FROM cue_grants WHERE id=?', (grant_id,), 'cue_grant_missing')
        require(found['order_id'] == order, 'cue_grant_wrong_order_or_route')
        routes.add(found['route'])
    require(len(routes) == 1, 'cue_grant_wrong_order_or_route')
    route = routes.pop()
    cue_rights.authorization(db, order, route, grant_ids)
    return route


def prepare(db, key, args):
    allowed = ('order', 'route', 'grants', 'deadline', 'primary', 'translation', 'start', 'pack') + CONTINUATION_KEYS
    values = fields(args, (), allowed)
    continuation = _source(values) or (values.get('pack') if 'order' not in values else None)
    playhead_override = _tick_override(values)
    if continuation is not None or ('order' not in values and playhead_override is not None):
        return _prepare_continuation(db, key, values, continuation)
    for name in ('order', 'route', 'grants', 'deadline', 'primary', 'translation'):
        require(name in values, 'wrong_fields', f'missing=[{name!r}]')
    require('start' not in values, 'unexpected_start')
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
    _check_quiet(db, revision, _overlap([(primary_start, primary_stop),
                                         (translation_start, translation_stop)]))
    clips = _with_tokens(spans_for(primary_start, primary_stop, translation_start, translation_stop),
                         primary, translation)
    start = clips[0]['start'] if clips else primary_start
    stop = clips[-1]['stop'] if clips else primary_stop
    payload = _payload(order, route, revision,
                       {'token': primary, 'start': primary_start, 'stop': primary_stop},
                       {'token': translation, 'start': translation_start, 'stop': translation_stop},
                       start, stop, clips)
    db.execute('INSERT INTO cue_packs VALUES (?, ?, ?, ?, ?)',
               (key, order, route, revision, encoded(payload)))
    return {'status': 'accepted', 'pack': key, 'revision': revision, 'route': route,
            'primary_start': primary_start, 'translation_start': translation_start,
            'start': start, 'stop': stop, 'primary': payload['primary'],
            'translation': payload['translation'], 'segments': clips}


def _source(values):
    """A continuation source (pack or receipt id) from the accepted aliases.

    A boolean true means "the pack itself"; an object may name ``pack`` or
    ``receipt``; an integer is a playhead override, not a source.
    """
    for name in CONTINUATION_KEYS:
        value = values.get(name)
        if isinstance(value, str):
            return value
        if value is True:
            return values.get('pack')
        if isinstance(value, dict):
            for key in ('pack', 'receipt', 'source', 'base'):
                if isinstance(value.get(key), str):
                    return value[key]
    return None


def _tick_override(values):
    for name in ('playhead', 'position', 'resume_at'):
        value = values.get(name)
        if type(value) is int and not isinstance(value, bool):
            return value
        if isinstance(value, dict) and type(value.get('start')) is int:
            return value['start']
    for name in CONTINUATION_KEYS:
        value = values.get(name)
        if isinstance(value, dict) and type(value.get('start')) is int:
            return value['start']
    return None


def _resolve_source(db, source):
    """Continuation may name the earlier pack or one of its listening receipts."""
    row = db.execute('SELECT pack FROM cue_packs WHERE pack=?', (source,)).fetchone()
    if row is not None:
        return row['pack']
    row = db.execute('SELECT pack FROM cue_receipts WHERE id=?', (source,)).fetchone()
    require(row is not None, 'cue_pack_missing')
    return row['pack']


def _prepare_continuation(db, key, values, source):
    require(source is not None, 'cue_pack_missing')
    source_key = _resolve_source(db, identifier(source))
    row = _pack_row(db, source_key)
    pack, legacy = _pack_view(row['frames'])
    require(pack is not None, 'legacy_pack_cannot_continue')
    order = identifier(values.get('order', row['order_id']))
    require(order == row['order_id'], 'cue_grant_wrong_order_or_route')
    route = _route_and_grants(db, order, row, values)
    deadline = integer(values.get('deadline', 8192), 1, 8192)
    revision = cue_rights.active_revision(db)
    override = _tick_override(values)
    if override is None and type(values.get('start')) is int:
        override = values['start']
    playhead = max(_playhead(db, source_key, pack), override or pack['start'])
    played_primary, played_translation = _played(db, source_key, pack)
    candidates = [route]
    if 'route' not in values and 'grants' not in values:
        candidates += sorted(_held_routes(db, order) - {route})
    error = None
    for candidate in candidates:
        try:
            primary, translation = _layout(pack, candidate, playhead, played_primary, played_translation)
            for span in (primary, translation):
                if span is not None:
                    require(span[1] <= deadline, 'cue_translation_over_deadline')
            _check_quiet(db, revision, _overlap([span for span in (primary, translation) if span]))
            route = candidate
            break
        except RuleError as exc:
            error = exc
    else:
        raise error
    clips = _with_tokens(spans_for(*(primary or (0, 0)), *(translation or (0, 0))),
                         pack['primary']['token'], pack['translation']['token'])
    start = clips[0]['start'] if clips else playhead
    stop = clips[-1]['stop'] if clips else playhead
    payload = _payload(order, route, revision,
                       {'token': pack['primary']['token'],
                        'start': primary[0] if primary else playhead,
                        'stop': primary[1] if primary else playhead},
                       {'token': pack['translation']['token'],
                        'start': translation[0] if translation else playhead,
                        'stop': translation[1] if translation else playhead},
                       start, stop, clips)
    db.execute('INSERT INTO cue_packs VALUES (?, ?, ?, ?, ?)',
               (key, order, route, revision, encoded(payload)))
    return {'status': 'accepted', 'pack': key, 'revision': revision, 'route': route,
            'base': source_key, 'playhead': playhead,
            'primary_start': payload['primary']['start'],
            'translation_start': payload['translation']['start'],
            'start': start, 'stop': stop, 'primary': payload['primary'],
            'translation': payload['translation'], 'segments': clips}


def _store(db, key, row, pack, revision, start, stop, clips):
    progress = _clip_progress(clips, start, stop)
    value = {'version': FORMAT, 'pack': row['pack'], 'revision': revision,
             'start': start, 'stop': stop, 'progress': progress, 'clips': clips}
    db.execute('INSERT INTO cue_receipts VALUES (?, ?, ?, ?, ?, ?)',
               (key, row['pack'], start, stop, revision, encoded(value)))
    return progress


def _result(key, row, revision, start, stop, clips, progress, route=None, playhead=None):
    value = {'status': 'accepted', 'receipt': key, 'pack': row['pack'], 'revision': revision,
             'start': start, 'stop': stop, 'frames': _frames(clips, start, stop),
             **_progress_view(progress), 'segments': clips}
    if route is not None:
        value['route'] = route
    if playhead is not None:
        value['playhead'] = playhead
    return value


def _progress_view(progress):
    return {**progress, 'progress': dict(progress), 'played': dict(progress),
            'primary_ticks': progress['primary_played'],
            'translation_ticks': progress['translation_played']}


def _latest_layout(db, pack_key, start, stop):
    """The most recent receipt whose deployed clips cover [start, stop).

    Continuation under a new route writes its clips to a receipt but leaves the
    original pack row intact, so the historical segment keeps its own content.
    A later listen over the continued timeline can still be served from that
    receipt without duplicating per-tick data.
    """
    for row in db.execute('SELECT frames FROM cue_receipts WHERE pack=? ORDER BY rowid DESC',
                          (pack_key,)):
        value, legacy = _receipt_view(row['frames'])
        if legacy is not None:
            continue
        if value['start'] <= start and stop <= value['stop']:
            return _receipt_clips(value, start, stop)
    return None


def _serve_clips(db, key, row, pack, start, stop, clips, revision):
    start = integer(start, 0, 10**12)
    stop = integer(stop, start + 1, 10**12)
    require(start < stop, 'invalid_integer')
    # Only newly emitted bilingual ticks obey the current revision; replaying a
    # historical segment is governed by its stored receipt.
    fresh = [span for span in _unheard_spans(db, row['pack'], clips)
             if any(entry['start'] < span[1] and entry['stop'] > span[0]
                    and len(entry['tokens']) > 1 for entry in clips)]
    _check_quiet(db, revision, fresh)
    progress = _store(db, key, row, pack, revision, start, stop, clips)
    return _result(key, row, revision, start, stop, clips, progress)


def _serve_plain(db, key, row, pack, start, stop, revision):
    start = integer(start, pack['start'], pack['stop'] - 1)
    stop = integer(stop, start + 1, pack['stop'])
    clips = _receipt_clips(pack, start, stop)
    # Ticks already covered by a receipt keep their original rendering; only
    # new bilingual ticks must satisfy the revision active now.
    fresh = [span for span in _unheard_spans(db, row['pack'], clips)
             if any(entry['start'] < span[1] and entry['stop'] > span[0]
                    and len(entry['tokens']) > 1 for entry in clips)]
    _check_quiet(db, revision, fresh)
    progress = _store(db, key, row, pack, revision, start, stop, clips)
    return _result(key, row, revision, start, stop, clips, progress)


def _serve_continuation(db, key, row, pack, route, revision, values):
    playhead = max(_playhead(db, row['pack'], pack), _tick_override(values) or pack['start'])
    played_primary, played_translation = _played(db, row['pack'], pack)
    primary, translation = _layout(pack, route, playhead, played_primary, played_translation)
    clips = _with_tokens(spans_for(*(primary or (0, 0)), *(translation or (0, 0))),
                         pack['primary']['token'], pack['translation']['token'])
    if 'start' in values or 'stop' in values:
        low = max(playhead, integer(values.get('start', playhead), 0, 10**12))
        high = integer(values.get('stop', clips[-1]['stop'] if clips else playhead),
                       low + 1, 10**12)
        clips = [{'start': max(entry['start'], low), 'stop': min(entry['stop'], high),
                  'roles': list(entry['roles']), 'tokens': list(entry['tokens'])}
                 for entry in clips if entry['start'] < high and entry['stop'] > low]
        clips = [entry for entry in clips if entry['stop'] > entry['start']]
        require(clips, 'cue_nothing_to_play')
        start, stop = clips[0]['start'], clips[-1]['stop']
    else:
        start = clips[0]['start'] if clips else playhead
        stop = clips[-1]['stop'] if clips else playhead
    fresh = [span for span in _unheard_spans(db, row['pack'], clips)
             if any(entry['start'] < span[1] and entry['stop'] > span[0]
                    and len(entry['tokens']) > 1 for entry in clips)]
    _check_quiet(db, revision, fresh)
    progress = _store(db, key, row, pack, revision, start, stop, clips)
    return _result(key, row, revision, start, stop, clips, progress, route=route, playhead=playhead)


def listen(db, key, args):
    allowed = ('pack', 'start', 'stop') + CONTINUATION_KEYS + ('route', 'grants', 'order', 'deadline')
    values = fields(args, (), allowed)
    source = _source(values)
    require('pack' in values or source is not None, 'cue_pack_missing')
    receipt_source = None
    if 'pack' not in values:
        row = db.execute('SELECT * FROM cue_receipts WHERE id=?', (identifier(source),)).fetchone()
        receipt_source = row
    pack_key = _resolve_source(db, identifier(values.get('pack') or source))
    row = _pack_row(db, pack_key)
    pack, legacy = _pack_view(row['frames'])
    if legacy is not None:
        require(not any(name in values for name in CONTINUATION_KEYS + ('route', 'grants')),
                'invalid_choice')
        require('start' in values and 'stop' in values, 'wrong_fields',
                "missing=['start', 'stop']")
        start = integer(values['start'], legacy[0]['tick'], legacy[-1]['tick'])
        stop = integer(values['stop'], start + 1, legacy[-1]['tick'] + 1)
        frames = [frame for frame in legacy if start <= frame['tick'] < stop]
        clips = []
        for frame in frames:
            tokens = list(frame['tokens'])
            if clips and clips[-1]['stop'] == frame['tick'] and clips[-1]['tokens'] == tokens:
                clips[-1]['stop'] = frame['tick'] + 1
            else:
                clips.append({'start': frame['tick'], 'stop': frame['tick'] + 1,
                              'roles': [], 'tokens': tokens})
        value = {'version': FORMAT, 'pack': pack_key, 'revision': row['revision'],
                 'start': start, 'stop': stop, 'clips': clips,
                 'progress': {'primary_played': 0, 'translation_played': 0}}
        db.execute('INSERT INTO cue_receipts VALUES (?, ?, ?, ?, ?, ?)',
                   (key, pack_key, start, stop, row['revision'], encoded(value)))
        return {'status': 'accepted', 'receipt': key, 'pack': pack_key, 'revision': row['revision'],
                'start': start, 'stop': stop, 'frames': frames, **_progress_view(value['progress'])}

    revision = cue_rights.active_revision(db)
    require('start' not in values or type(values['start']) is int, 'invalid_integer')
    continuation = source is not None or _tick_override(values) is not None
    explicit_authority = 'grants' in values or 'route' in values
    if continuation or explicit_authority:
        source_key = _resolve_source(db, identifier(source or pack_key))
        source_row = row if source_key == row['pack'] else _pack_row(db, source_key)
        source_pack, _ = _pack_view(source_row['frames'])
        route = _route_and_grants(db, source_row['order_id'], source_row, values)
        if continuation or route != source_row['route'] or 'start' not in values or 'stop' not in values:
            if receipt_source is not None and receipt_source['pack'] == source_key:
                # Continue from the named receipt, not merely the pack frontier.
                value, legacy_receipt = _receipt_view(receipt_source['frames'])
                values = dict(values)
                if legacy_receipt is None:
                    values['playhead'] = value['stop']
                else:
                    values['playhead'] = _legacy_bounds(legacy_receipt)[1]
            return _serve_continuation(db, key, source_row, source_pack, route, revision, values)
        return _serve_plain(db, key, source_row, source_pack, values['start'], values['stop'], revision)

    if 'start' not in values or 'stop' not in values:
        alternate = _held_routes(db, row['order_id']) - {row['route']}
        if _playhead(db, pack_key, pack) > pack['start'] or alternate:
            continue_from = {key: values[key] for key in ('start', 'stop') if key in values}
            error = None
            for candidate in [row['route']] + sorted(alternate):
                try:
                    return _serve_continuation(db, key, row, pack, candidate, revision, continue_from)
                except RuleError as exc:
                    error = exc
            raise error
        require(False, 'wrong_fields', "missing=['start', 'stop']")
    require(type(values['start']) is int and type(values['stop']) is int, 'invalid_integer')
    error = None
    covered = None
    if values['start'] < values['stop'] and values['start'] >= pack['start']:
        covered = _latest_layout(db, pack_key, values['start'], values['stop'])
    if covered is not None:
        try:
            return _serve_clips(db, key, row, pack, values['start'], values['stop'], covered, revision)
        except RuleError as exc:
            if exc.code != 'cue_parallel_speech_blocked':
                raise
            error = exc
    if values['start'] < pack['stop'] and values['stop'] <= pack['stop']:
        try:
            return _serve_plain(db, key, row, pack, values['start'], values['stop'], revision)
        except RuleError as exc:
            if exc.code != 'cue_parallel_speech_blocked':
                raise
            error = exc
    # A held alternate pair can take over remaining material when the pack's
    # own route is blocked or when the continuation timeline runs past the
    # original pack stop.  A pack with neither history nor an alternate grant
    # still ends at its own stop.
    candidates = [row['route']] + sorted(_held_routes(db, row['order_id']) - {row['route']})
    if values['start'] >= pack['stop']:
        # Past the original stop only a pack with played history can continue.
        require(_playhead(db, pack_key, pack) >= pack['stop'], 'invalid_integer')
    for route in candidates:
        try:
            return _serve_continuation(db, key, row, pack, route, revision, values)
        except RuleError as exc:
            error = exc
    raise error


def resume(db, key, args):
    allowed = ('pack', 'start', 'stop') + CONTINUATION_KEYS + ('route', 'grants', 'order', 'deadline')
    values = fields(args, (), allowed)
    source = _source(values) or values.get('pack')
    require(source, 'cue_pack_missing')
    source = identifier(source)
    receipt = db.execute('SELECT * FROM cue_receipts WHERE id=?', (source,)).fetchone()
    is_pack = db.execute('SELECT 1 FROM cue_packs WHERE pack=?', (source,)).fetchone() is not None
    if receipt is not None and not is_pack:
        value, legacy_receipt = _receipt_view(receipt['frames'])
        values = dict(values)
        values['playhead'] = (value['stop'] if legacy_receipt is None
                              else _legacy_bounds(legacy_receipt)[1])
    pack_key = _resolve_source(db, source)
    row = _pack_row(db, pack_key)
    pack, legacy = _pack_view(row['frames'])
    require(pack is not None, 'legacy_pack_cannot_continue')
    route = _route_and_grants(db, row['order_id'], row, values)
    revision = cue_rights.active_revision(db)
    if 'route' in values or 'grants' in values:
        return _serve_continuation(db, key, row, pack, route, revision, values)
    error = None
    for candidate in [route] + sorted(_held_routes(db, row['order_id']) - {route}):
        try:
            return _serve_continuation(db, key, row, pack, candidate, revision, values)
        except RuleError as exc:
            error = exc
    raise error


def progress(db, key, args):
    values = fields(args, (), ('pack', 'receipt'))
    require('pack' in values or 'receipt' in values, 'wrong_fields',
            "missing=['pack', 'receipt']")
    if 'receipt' in values:
        receipt = one(db, 'SELECT * FROM cue_receipts WHERE id=?',
                      (identifier(values['receipt']),), 'cue_receipt_missing')
        value, legacy = _receipt_view(receipt['frames'])
        if legacy is not None:
            low, high = _legacy_bounds(legacy)
            pack_row = db.execute('SELECT frames FROM cue_packs WHERE pack=?',
                                  (receipt['pack'],)).fetchone()
            if pack_row is None:
                played = {}
            else:
                pack, _ = _pack_view(pack_row['frames'])
                played = (_clip_progress(_legacy_clips(pack, low, high), low, high)
                          if pack is not None else {})
        else:
            played = value['progress']
        if not played:
            return {'status': 'accepted', 'receipt': receipt['id'], 'pack': receipt['pack'],
                    'revision': receipt['revision']}
        return {'status': 'accepted', 'receipt': receipt['id'], 'pack': receipt['pack'],
                'revision': receipt['revision'], **_progress_view(played)}
    pack_key = identifier(values['pack'])
    row = _pack_row(db, pack_key)
    pack, legacy = _pack_view(row['frames'])
    require(pack is not None, 'legacy_progress_unavailable')
    played_primary, played_translation = _played(db, pack_key, pack)
    total_primary = pack['primary']['stop'] - pack['primary']['start']
    total_translation = pack['translation']['stop'] - pack['translation']['start']
    played = {'primary_played': played_primary, 'translation_played': played_translation}
    return {'status': 'accepted', 'pack': pack_key, 'revision': row['revision'],
            'start': pack['start'], 'stop': pack['stop'],
            'playhead': _playhead(db, pack_key, pack),
            **_progress_view(played),
            'primary_remaining': max(0, total_primary - played_primary),
            'translation_remaining': max(0, total_translation - played_translation)}


def read_receipt(db, key, args):
    args = fields(args, ('receipt',))
    key = identifier(args['receipt'])
    row = one(db, 'SELECT * FROM cue_receipts WHERE id=?', (key,), 'cue_receipt_missing')
    value, legacy = _receipt_view(row['frames'])
    if legacy is not None:
        low, high = _legacy_bounds(legacy)
        pack_row = db.execute('SELECT frames FROM cue_packs WHERE pack=?', (row['pack'],)).fetchone()
        result = {'status': 'accepted', 'receipt': row['id'], 'pack': row['pack'],
                  'revision': row['revision'], 'start': low, 'stop': high, 'frames': legacy}
        pack, _ = _pack_view(pack_row['frames']) if pack_row is not None else (None, None)
        if pack is not None:
            progress = _clip_progress(_legacy_clips(pack, low, high), low, high)
            result.update(_progress_view(progress))
        return result
    frames = _frames(value['clips'], value['start'], value['stop'])
    return {'status': 'accepted', 'receipt': row['id'], 'pack': row['pack'],
            'revision': row['revision'], 'start': value['start'], 'stop': value['stop'],
            'frames': frames, **_progress_view(value['progress']), 'segments': value['clips']}


def _compact_result(db, args, result):
    """Command-log view: never persist a list with one object per tick."""
    stored = dict(result)
    if isinstance(stored.get('frames'), list):
        stored['frame_count'] = len(stored.pop('frames'))
        stored['frames_stored'] = True
    return stored


def _restore_result(db, args, result):
    if not result.get('frames_stored'):
        return result
    receipt = result.get('receipt')
    row = db.execute('SELECT frames FROM cue_receipts WHERE id=?', (receipt,)).fetchone() if receipt else None
    if row is None:
        return result
    value, legacy = _receipt_view(row['frames'])
    restored = dict(result)
    restored.pop('frame_count', None)
    restored.pop('frames_stored', None)
    restored['frames'] = legacy if legacy is not None else _frames(value['clips'], value['start'], value['stop'])
    return restored


for _handler in (listen, read_receipt, resume):
    _handler.persist_result = _compact_result
    _handler.restore_result = _restore_result


HANDLERS = {'cue.prepare': prepare, 'cue.listen': listen, 'cue.receipt': read_receipt,
            'cue.read_receipt': read_receipt, 'cue.resume': resume, 'cue.continue': resume,
            'cue.continuation': resume, 'cue.progress': progress}
