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
CREATE TABLE IF NOT EXISTS duty_previews (
    id TEXT PRIMARY KEY, channel TEXT NOT NULL REFERENCES channels(name), flag TEXT NOT NULL,
    variant TEXT NOT NULL, rank INTEGER NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL,
    proposal_directive TEXT, sdks TEXT NOT NULL, observed_at INTEGER, publisher TEXT,
    status TEXT NOT NULL, forecast TEXT NOT NULL, created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS duty_commitments (
    id TEXT PRIMARY KEY, command TEXT NOT NULL, preview TEXT NOT NULL REFERENCES duty_previews(id),
    mode TEXT NOT NULL, sdk TEXT NOT NULL REFERENCES sdk_devices(id), flag TEXT NOT NULL,
    variant TEXT NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL, duty TEXT NOT NULL,
    seq INTEGER NOT NULL, initial_fulfillable INTEGER NOT NULL, initial_reason TEXT,
    evidence TEXT NOT NULL, UNIQUE(preview, seq)
);
CREATE TABLE IF NOT EXISTS duty_checks (
    id TEXT PRIMARY KEY, preview TEXT NOT NULL REFERENCES duty_previews(id),
    at INTEGER NOT NULL, result TEXT NOT NULL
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


# ---------------------------------------------------------------------------
# Local duty approval preview
#
# Before an emergency cabinet-opening directive is published, the duty officer
# signs a fulfillable effective window for a whole batch of terminals.  Every
# verdict below is computed from the copies actually installed on each
# terminal: its bundle variant set, its emergency snapshot (entries and lease
# validity) and its terminal-local vigilance locks.  A safe result on one
# terminal never counts as another terminal's successful implementation.
# ---------------------------------------------------------------------------

MODE_ALIASES = {
    'phased': 'phased', 'phase': 'phased', 'phases': 'phased', 'staged': 'phased',
    'stage': 'phased', 'stepwise': 'phased', 'segmented': 'phased', 'split': 'phased',
    'separate': 'phased', 'sequential': 'phased', 'per_device': 'phased',
    'per-device': 'phased', 'per device': 'phased', 'staggered': 'phased',
    'joint': 'joint', 'all': 'joint', 'batch': 'joint', 'together': 'joint',
    'unified': 'joint', 'simultaneous': 'joint', 'all_open': 'joint',
    'all-open': 'joint', 'cohort': 'joint', 'shared': 'joint', 'same_window': 'joint',
}


def _pick_arg(args, names):
    for name in names:
        if isinstance(args, dict) and name in args and args[name] is not None:
            return args[name]
    return None


def _optional_int(args, names):
    value = _pick_arg(args, names)
    return integer(value) if value is not None else None


def _merge_runs(segments, predicate, payload):
    """Merge adjacent segments selected by ``predicate`` into maximal runs."""
    runs = []
    for seg in segments:
        if not predicate(seg):
            continue
        item = payload(seg)
        key = item.get('_key')
        if runs and runs[-1]['end'] == seg['start'] and runs[-1].get('_key') == key:
            runs[-1]['end'] = seg['end']
        else:
            runs.append({'start': seg['start'], 'end': seg['end'], **item, '_key': key})
    for run in runs:
        run.pop('_key', None)
    return runs


def intersect_windows(left, right):
    """Intersect two sorted lists of disjoint half-open ``{start,end}`` windows."""
    out, i, j = [], 0, 0
    while i < len(left) and j < len(right):
        lo = max(left[i]['start'], right[j]['start'])
        hi = min(left[i]['end'], right[j]['end'])
        if lo < hi:
            if out and out[-1]['end'] == lo:
                out[-1]['end'] = hi
            else:
                out.append({'start': lo, 'end': hi})
        if left[i]['end'] < right[j]['end']:
            i += 1
        else:
            j += 1
    return out


def forecast_device_window(*, ref, target, rank, p_start, p_end, h_start, h_end, proposal_id,
                           spec, snapshot_entries, lock_entries, bundle_present,
                           bundle_hard_until, snapshot_present, snapshot_valid_until,
                           prereq=None):
    """Slice a horizon into constant-observation segments and arbitrate each.

    The proposed directive has interval ``[p_start, p_end)`` and is folded
    into the terminal's installed observations exactly as ``arbitration`` would
    see it.  Boundaries come from every active interval and every lease limit,
    so a conflict that only exists before an exclusive boundary (tick 8) is
    judged independently on the segments after it.
    """
    variants = list(spec['variants']) if spec is not None else []
    target_entries = [dict(e) for e in snapshot_entries
                      if e.get('flag') == ref and e.get('id') != proposal_id]
    target_entries.extend(dict(e) for e in lock_entries if e.get('flag') == ref)
    proposal = {'id': proposal_id or 'proposal', 'flag': ref, 'variant': target,
                'start': p_start, 'end': p_end, 'rank': rank, 'source': 'proposal'}
    target_entries.append(proposal)
    bounds = {h_start, h_end}
    for entry in target_entries:
        for key in ('start', 'end'):
            boundary = entry[key]
            if h_start < boundary < h_end:
                bounds.add(boundary)
    for boundary in (bundle_hard_until, snapshot_valid_until):
        if boundary is not None and h_start < boundary < h_end:
            bounds.add(boundary)
    bounds = sorted(bounds)
    segments = []
    for lo, hi in zip(bounds, bounds[1:]):
        seg = {'start': lo, 'end': hi, 'winners': [], 'suppressed': []}
        if not bundle_present:
            seg.update(verdict='blocked', reason='bundle_absent', variant=None, eligible=False)
            segments.append(seg)
            continue
        if spec is None:
            seg.update(verdict='blocked', reason='flag_absent', variant=None, eligible=False)
            segments.append(seg)
            continue
        if lo >= bundle_hard_until:
            seg.update(verdict='blocked', reason='bundle_expired', variant=None, eligible=False,
                       safe_variant=spec['safe'])
            segments.append(seg)
            continue
        if not snapshot_present:
            seg.update(verdict='blocked', reason='emergency_snapshot_absent', variant=None,
                       eligible=False, safe_variant=spec['safe'])
            segments.append(seg)
            continue
        if lo >= snapshot_valid_until:
            seg.update(verdict='blocked', reason='emergency_snapshot_expired', variant=None,
                       eligible=False, safe_variant=spec['safe'])
            segments.append(seg)
            continue
        if prereq is not None:
            satisfied, evidence = prereq(lo)
            seg['prerequisites'] = evidence
            if not satisfied:
                seg.update(verdict='blocked', reason='prerequisite_blocked', variant=None,
                           eligible=False, safe_variant=spec['safe'])
                segments.append(seg)
                continue
        reason, variant, basis = arbitration(target_entries, lo, variants)
        if basis is not None:
            seg['rank'] = basis['rank']
            seg['winners'] = basis['winners']
            seg['suppressed'] = basis['suppressed']
        if reason == 'emergency_override' and variant == target:
            seg.update(verdict='fulfillable', reason='emergency_override', variant=target,
                       eligible=True)
        elif reason == 'override_conflict':
            seg.update(verdict='blocked', reason='override_conflict', variant=None, eligible=False)
        elif reason == 'override_incompatible':
            seg.update(verdict='blocked', reason='override_incompatible', variant=None,
                       eligible=False, safe_variant=spec['safe'])
        elif reason == 'emergency_override':
            seg.update(verdict='blocked', reason='competing_override', variant=variant,
                       eligible=False)
        else:
            seg.update(verdict='blocked', reason='proposal_inactive', variant=None, eligible=False)
        segments.append(seg)
    windows = _merge_runs(
        segments, lambda s: s['verdict'] == 'fulfillable',
        lambda s: {'variant': target, 'reason': 'emergency_override', '_key': target})
    blocked = _merge_runs(
        segments, lambda s: s['verdict'] == 'blocked',
        lambda s: {'reason': s['reason'], '_key': s['reason']})
    return {'segments': segments, 'windows': windows, 'blocked': blocked,
            'fulfillable': all(s['verdict'] == 'fulfillable' for s in segments)}


def joint_forecast(devices, start, end):
    """Batch-level all-open judgment: every terminal must be fulfillable."""
    common = [{'start': start, 'end': end}]
    blocking = []
    for device in devices:
        common = intersect_windows(common, device['windows'])
        for block in device['blocked']:
            blocking.append({'sdk': device['sdk'], 'start': block['start'], 'end': block['end'],
                             'reason': block['reason']})
    full = len(common) == 1 and common[0]['start'] == start and common[0]['end'] == end
    return {'start': start, 'end': end, 'fulfillable': full, 'windows': common,
            'blocking': blocking}


def parse_proposal(db, args, cmd):
    ref = _pick_arg(args, ('flag', 'qualified', 'target_flag'))
    require(ref is not None, 'wrong_fields', 'missing=flag')
    qualified(ref)
    directive_id = _pick_arg(args, ('directive', 'directive_id', 'directive_ref', 'order'))
    if directive_id is not None:
        directive_id = identifier(directive_id)
        row = one(db, '''SELECT d.*, g.rank AS rank FROM directives d
                         JOIN authority_grants g ON g.id = d.grant_id WHERE d.id=?''',
                  (directive_id,), 'unknown_directive')
        require(row['flag'] == ref, 'preview_flag_mismatch')
        publisher = _pick_arg(args, ('publisher', 'actor', 'issuer', 'creator'))
        return {'flag': ref, 'variant': row['variant'], 'rank': row['rank'],
                'start': row['start'], 'end': row['end'], 'proposal_id': row['id'],
                'directive': row['id'], 'channel': row['channel'],
                'at': _optional_int(args, ('at', 'observed_at')),
                'publisher': identifier(publisher) if publisher is not None else None}
    variant = identifier(_pick_arg(args, ('variant', 'target_variant', 'target')))
    rank = integer(_pick_arg(args, ('rank', 'level', 'authority_rank', 'weight')), 1, 1000)
    raw_start = _pick_arg(args, ('start', 'from', 'window_start', 'opens', 'begin'))
    start = integer(raw_start if raw_start is not None else 0, 0)
    raw_end = _pick_arg(args, ('end', 'until', 'window_end', 'closes', 'finish'))
    end = integer(raw_end if raw_end is not None else start + 1, start + 1)
    require(start < end, 'empty_preview_window')
    channel = _pick_arg(args, ('channel', 'channel_name'))
    return {'flag': ref, 'variant': variant, 'rank': rank, 'start': start, 'end': end,
            'proposal_id': cmd, 'directive': None,
            'channel': identifier(channel) if channel is not None else None,
            'at': _optional_int(args, ('at', 'observed_at', 'now')),
            'publisher': (identifier(_pick_arg(args, ('publisher', 'actor', 'issuer', 'creator')))
                          if _pick_arg(args, ('publisher', 'actor', 'issuer', 'creator')) is not None else None)}


def parse_sdk_list(args):
    raw = _pick_arg(args, ('sdks', 'devices', 'terminals', 'targets', 'sdk_list', 'batch', 'sdk'))
    require(raw is not None, 'wrong_fields', 'missing=sdks')
    if isinstance(raw, str):
        raw = [raw]
    require(isinstance(raw, list) and 1 <= len(raw) <= 64, 'invalid_preview_devices')
    result = []
    for item in raw:
        if isinstance(item, dict):
            item = _pick_arg(item, ('sdk', 'device', 'terminal', 'id'))
        require(isinstance(item, str), 'invalid_preview_devices')
        result.append(identifier(item))
    require(len(set(result)) == len(result), 'duplicate_identifier')
    return result


def _prereq_checker(db, cmd, sdk, policies, combined, ref, spec):
    prerequisites = spec.get('prerequisites') or {}
    if not prerequisites:
        return None

    def check(at):
        from . import evaluation
        engine = evaluation.Evaluation(db, 'preview-' + cmd, sdk, 'duty-preview', at, {},
                                       policies, combined, False)
        evidence, ok = [], True
        for dep, required in sorted(prerequisites.items()):
            value = engine.resolve(dep)
            satisfied = bool(value['eligible']) and required == value['variant']
            ok = ok and satisfied
            evidence.append({'flag': dep, 'required': required, 'actual': value['variant'],
                             'satisfied': satisfied, 'reason': value['reason'],
                             'eligible': bool(value['eligible'])})
        return ok, evidence

    return check


def observation_snapshot(state):
    bundle, emergency_install = state['bundle'], state['emergency_install']
    return {'bundle_install': bundle['id'] if bundle is not None else None,
            'bundle_revision': bundle['revision'] if bundle is not None else None,
            'bundle_digest': bundle['digest'] if bundle is not None else None,
            'bundle_hard_until': bundle['hard_until'] if bundle is not None else None,
            'emergency_install': emergency_install['id'] if emergency_install is not None else None,
            'emergency_generation': emergency_install['generation'] if emergency_install is not None else None,
            'emergency_valid_until': emergency_install['valid_until'] if emergency_install is not None else None,
            'snapshot_directives': sorted(e['id'] for e in state['snapshot_entries']),
            'local_locks': sorted(e['id'] for e in state['locks'])}


def diff_observations(frozen, current):
    changes = []
    if frozen.get('bundle_install') != current['bundle_install']:
        changes.append({'kind': 'bundle_sync', 'from': frozen.get('bundle_install'),
                        'to': current['bundle_install'], 'revision': current['bundle_revision']})
    if frozen.get('emergency_install') != current['emergency_install']:
        changes.append({'kind': 'emergency_sync', 'from': frozen.get('emergency_install'),
                        'to': current['emergency_install'],
                        'generation': current['emergency_generation']})
    old_directives, new_directives = set(frozen.get('snapshot_directives') or []), set(current['snapshot_directives'])
    for directive_id in sorted(new_directives - old_directives):
        changes.append({'kind': 'directive_joined', 'directive': directive_id})
    for directive_id in sorted(old_directives - new_directives):
        changes.append({'kind': 'directive_removed', 'directive': directive_id})
    old_locks, new_locks = set(frozen.get('local_locks') or []), set(current['local_locks'])
    for lock_id in sorted(new_locks - old_locks):
        changes.append({'kind': 'lock_installed', 'lock': lock_id})
    for lock_id in sorted(old_locks - new_locks):
        changes.append({'kind': 'lock_removed', 'lock': lock_id})
    return changes


def device_forecast(db, cmd, sdk_id, proposal):
    from . import cache
    sdk = one(db, 'SELECT * FROM sdk_devices WHERE id=?', (sdk_id,), 'unknown_sdk')
    state = cache.forecast_state(db, sdk)
    ref = proposal['flag']
    policy = state['policies'].get(ref)
    spec = policy[1] if policy is not None else None
    proposal_entry = {'id': proposal['proposal_id'], 'flag': ref, 'variant': proposal['variant'],
                      'start': proposal['start'], 'end': proposal['end'], 'rank': proposal['rank'],
                      'source': 'proposal'}
    combined = [*state['snapshot_entries'], *state['locks'], proposal_entry]
    prereq = _prereq_checker(db, cmd, sdk, state['policies'], combined, ref, spec)
    result = forecast_device_window(
        ref=ref, target=proposal['variant'], rank=proposal['rank'],
        p_start=proposal['start'], p_end=proposal['end'],
        h_start=proposal['start'], h_end=proposal['end'],
        proposal_id=proposal['proposal_id'], spec=spec,
        snapshot_entries=state['snapshot_entries'], lock_entries=state['locks'],
        bundle_present=state['bundle'] is not None,
        bundle_hard_until=state['bundle']['hard_until'] if state['bundle'] is not None else None,
        snapshot_present=state['emergency_install'] is not None,
        snapshot_valid_until=(state['emergency_install']['valid_until']
                              if state['emergency_install'] is not None else None),
        prereq=prereq)
    view = {'sdk': sdk_id, 'device': sdk_id, 'channel': sdk['channel'],
            'variants': list(spec['variants']) if spec is not None else [],
            'supported_variants': list(spec['variants']) if spec is not None else [],
            'observation': observation_snapshot(state), **result,
            'committable': result['fulfillable']}
    return sdk, view


def preview(db, cmd, args):
    """Build and freeze a per-terminal fulfillability forecast for a batch."""
    require(isinstance(args, dict), 'object_required')
    proposal = parse_proposal(db, args, cmd)
    sdks = parse_sdk_list(args)
    devices, channel = [], proposal['channel']
    for sdk_id in sdks:
        sdk, view = device_forecast(db, cmd, sdk_id, proposal)
        if channel is None:
            channel = sdk['channel']
        require(sdk['channel'] == channel, 'preview_channel_mismatch', sdk_id)
        devices.append(view)
    joint = joint_forecast(devices, proposal['start'], proposal['end'])
    forecast = {'proposal': proposal, 'sdks': sdks, 'devices': devices, 'joint': joint}
    created_at = proposal['at'] if proposal['at'] is not None else proposal['start']
    db.execute('''INSERT INTO duty_previews
                  (id,channel,flag,variant,rank,start,end,proposal_directive,sdks,observed_at,
                   publisher,status,forecast,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
               (cmd, channel, proposal['flag'], proposal['variant'], proposal['rank'],
                proposal['start'], proposal['end'], proposal['directive'], encoded(sdks),
                proposal['at'], proposal['publisher'], 'forecast', encoded(forecast), created_at))
    return {'status': 'preview_ready', 'preview': cmd, 'flag': proposal['flag'],
            'variant': proposal['variant'], 'rank': proposal['rank'],
            'start': proposal['start'], 'end': proposal['end'], 'sdks': sdks,
            'devices': devices, 'terminals': devices, 'results': devices,
            'joint': joint, 'joint_windows': joint['windows'],
            'fulfillable': joint['fulfillable'], 'committable': joint['fulfillable'],
            'committable_windows': [{'sdk': device['sdk'], **window}
                                    for device in devices for window in device['windows']]}


def _window_bounds(item, fallback_start=0):
    start = integer(_pick_arg(item, ('start', 'from', 'opens', 'begin'))
                    if _pick_arg(item, ('start', 'from', 'opens', 'begin')) is not None
                    else fallback_start, 0)
    raw_end = _pick_arg(item, ('end', 'until', 'closes', 'finish'))
    end = integer(raw_end if raw_end is not None else start + 1, start + 1)
    require(start < end, 'empty_commitment_window')
    return start, end


def _norm_window(item):
    require(isinstance(item, dict), 'invalid_commitment_window')
    sdk_id = identifier(_pick_arg(item, ('sdk', 'device', 'terminal', 'sdk_id')))
    start, end = _window_bounds(item)
    return {'sdk': sdk_id, 'start': start, 'end': end}


def _signed_windows(args, mode, row, forecast):
    sdks = decoded(row['sdks'])
    listed = _pick_arg(args, ('windows', 'commitments', 'plans', 'window_list', 'segments'))
    if isinstance(listed, list) and listed:
        windows = [_norm_window(item) for item in listed]
    else:
        single = _pick_arg(args, ('window', 'commitment'))
        top_start = _pick_arg(args, ('start', 'from', 'opens', 'begin'))
        top_end = _pick_arg(args, ('end', 'until', 'closes', 'finish'))
        if isinstance(single, dict) or top_start is not None or top_end is not None:
            if isinstance(single, dict):
                start, end = _window_bounds(single, fallback_start=row['start'])
                single_sdk = _pick_arg(single, ('sdk', 'device', 'terminal', 'sdk_id'))
            else:
                start = integer(top_start if top_start is not None else row['start'], 0)
                end = integer(top_end if top_end is not None else start + 1, start + 1)
                require(start < end, 'empty_commitment_window')
                single_sdk = None
            if mode == 'joint' or single_sdk is None:
                targets = [identifier(single_sdk)] if single_sdk is not None else sdks
            else:
                targets = [identifier(single_sdk)]
            windows = [{'sdk': sdk_id, 'start': start, 'end': end} for sdk_id in targets]
        elif mode == 'joint':
            windows = [{'sdk': sdk_id, 'start': row['start'], 'end': row['end']} for sdk_id in sdks]
        else:
            windows = [{'sdk': device['sdk'], 'start': window['start'], 'end': window['end']}
                       for device in forecast['devices'] for window in device['windows']]
    known = set(sdks)
    seen = set()
    for window in windows:
        require(window['sdk'] in known, 'commitment_device_not_in_preview', window['sdk'])
        require(row['start'] <= window['start'] < window['end'] <= row['end'],
                'commitment_outside_preview', encoded(window))
        key = (window['sdk'], window['start'], window['end'])
        require(key not in seen, 'duplicate_commitment', encoded(window))
        seen.add(key)
    require(windows, 'empty_commitment_plan')
    return windows


def frozen_window_verdict(device, start, end):
    """Judge a signed window against the immutable forecast evidence."""
    evidence, ok, reason = [], True, None
    for seg in device['segments']:
        if seg['start'] < end and seg['end'] > start:
            evidence.append({'start': seg['start'], 'end': seg['end'],
                             'verdict': seg['verdict'], 'reason': seg['reason']})
            if seg['verdict'] != 'fulfillable':
                ok, reason = False, reason or seg['reason']
    require(evidence, 'window_outside_preview')
    return ok, reason, evidence


def normalize_mode(raw):
    if raw is None:
        return None
    token = str(raw).lower().replace(' ', '_').replace('-', '_')
    if token in MODE_ALIASES:
        return MODE_ALIASES[token]
    if any(word in token for word in ('joint', 'all', 'batch', 'together', 'unified', 'cohort', 'shared')):
        return 'joint'
    if any(word in token for word in ('phas', 'stag', 'step', 'split', 'separ', 'sequen', 'segment')):
        return 'phased'
    return None


def confirm_preview(db, cmd, args):
    """Duty confirmation: freeze the signed per-device (or joint) windows."""
    require(isinstance(args, dict), 'object_required')
    preview_id = identifier(_pick_arg(args, ('preview', 'preview_id', 'preview_ref', 'forecast_id')))
    row = one(db, 'SELECT * FROM duty_previews WHERE id=?', (preview_id,), 'unknown_preview')
    require(row['status'] != 'confirmed', 'preview_already_confirmed', preview_id)
    duty = identifier(_pick_arg(args, ('duty', 'duty_officer', 'officer', 'actor', 'approver',
                                       'confirmer', 'confirm_by', 'by')) or 'night-duty')
    mode_raw = _pick_arg(args, ('mode', 'plan', 'strategy', 'kind', 'pattern'))
    mode = normalize_mode(mode_raw)
    if mode is None:
        mode = 'phased' if isinstance(_pick_arg(args, ('windows', 'commitments', 'plans')), list) else 'joint'
    forecast = decoded(row['forecast'])
    devices = {device['sdk']: device for device in forecast['devices']}
    windows = _signed_windows(args, mode, row, forecast)
    commitments = []
    for seq, window in enumerate(windows):
        device = devices[window['sdk']]
        initial_ok, initial_reason, evidence = frozen_window_verdict(
            device, window['start'], window['end'])
        cid = f'{cmd}:{seq}'
        db.execute('''INSERT INTO duty_commitments
                      (id,command,preview,mode,sdk,flag,variant,start,end,duty,seq,
                       initial_fulfillable,initial_reason,evidence)
                      VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                   (cid, cmd, preview_id, mode, window['sdk'], row['flag'], row['variant'],
                    window['start'], window['end'], duty, seq, int(initial_ok), initial_reason,
                    encoded(evidence)))
        commitments.append({'commitment': cid, 'command': cmd, 'seq': seq, 'mode': mode,
                            'sdk': window['sdk'], 'flag': row['flag'], 'variant': row['variant'],
                            'start': window['start'], 'end': window['end'], 'duty': duty,
                            'initial_fulfillable': initial_ok, 'fulfillable': initial_ok,
                            'initial_reason': initial_reason, 'evidence': evidence})
    db.execute("UPDATE duty_previews SET status='confirmed' WHERE id=?", (preview_id,))
    return {'status': 'preview_confirmed', 'confirm': cmd, 'preview': preview_id, 'mode': mode,
            'duty': duty, 'commitments': commitments, 'windows': commitments,
            'all_initial_fulfillable': all(c['initial_fulfillable'] for c in commitments),
            'all_fulfillable': all(c['initial_fulfillable'] for c in commitments)}


def check_preview(db, cmd, args):
    """Re-judge the frozen windows against the terminal's newest observations.

    The original preview evidence and signed windows are never rewritten; this
    records a fresh observation verdict in ``duty_checks``.
    """
    require(isinstance(args, dict), 'object_required')
    preview_id = identifier(_pick_arg(args, ('preview', 'preview_id', 'preview_ref')))
    row = one(db, 'SELECT * FROM duty_previews WHERE id=?', (preview_id,), 'unknown_preview')
    forecast = decoded(row['forecast'])
    frozen_devices = {device['sdk']: device for device in forecast['devices']}
    raw_at = _pick_arg(args, ('at', 'observed_at', 'checked_at', 'now'))
    at = integer(raw_at) if raw_at is not None else row['created_at']
    only_sdk = _pick_arg(args, ('sdk', 'device', 'terminal'))
    if only_sdk is not None:
        only_sdk = identifier(only_sdk)
    rows = db.execute('SELECT * FROM duty_commitments WHERE preview=? ORDER BY seq, id',
                     (preview_id,)).fetchall()
    if rows:
        commit_specs = [dict(row) for row in rows]
    else:
        # A review may also judge the preview's own horizon before a separate
        # confirmation step; the frozen forecast supplies the initial verdict.
        frozen_by_sdk = {device['sdk']: device for device in forecast['devices']}
        commit_specs = []
        for sdk_id in decoded(row['sdks']):
            frozen_device = frozen_by_sdk.get(sdk_id, {})
            commit_specs.append({
                'id': f'preview:{preview_id}:{sdk_id}', 'command': preview_id, 'mode': 'preview',
                'sdk': sdk_id, 'flag': row['flag'], 'variant': row['variant'],
                'start': row['start'], 'end': row['end'], 'duty': None,
                'initial_fulfillable': int(frozen_device.get('fulfillable', False)),
                'initial_reason': (frozen_device['blocked'][0]['reason']
                                   if frozen_device.get('blocked') else None)})
    commitments, all_redeemable = [], True
    from . import cache
    for commit in commit_specs:
        if only_sdk is not None and commit['sdk'] != only_sdk:
            continue
        sdk = one(db, 'SELECT * FROM sdk_devices WHERE id=?', (commit['sdk'],), 'unknown_sdk')
        state = cache.forecast_state(db, sdk)
        policy = state['policies'].get(commit['flag'])
        spec = policy[1] if policy is not None else None
        proposal_id = forecast['proposal'].get('proposal_id') or ('preview:' + preview_id)
        proposal_entry = {'id': proposal_id, 'flag': commit['flag'], 'variant': commit['variant'],
                          'start': row['start'], 'end': row['end'], 'rank': row['rank'],
                          'source': 'proposal'}
        combined = [*state['snapshot_entries'], *state['locks'], proposal_entry]
        prereq = _prereq_checker(db, cmd, sdk, state['policies'], combined, commit['flag'], spec)
        current = forecast_device_window(
            ref=commit['flag'], target=commit['variant'], rank=row['rank'],
            p_start=row['start'], p_end=row['end'],
            h_start=commit['start'], h_end=commit['end'],
            proposal_id=proposal_id, spec=spec,
            snapshot_entries=state['snapshot_entries'], lock_entries=state['locks'],
            bundle_present=state['bundle'] is not None,
            bundle_hard_until=state['bundle']['hard_until'] if state['bundle'] is not None else None,
            snapshot_present=state['emergency_install'] is not None,
            snapshot_valid_until=(state['emergency_install']['valid_until']
                                  if state['emergency_install'] is not None else None),
            prereq=prereq)
        observations = observation_snapshot(state)
        changes = diff_observations(frozen_devices[commit['sdk']]['observation'], observations)
        redeemable = current['fulfillable']
        all_redeemable = all_redeemable and redeemable
        reason = (current['windows'][0]['reason'] if redeemable and current['windows']
                  else (current['blocked'][0]['reason'] if current['blocked'] else None))
        commitments.append({'commitment': commit['id'], 'command': commit['command'],
                            'mode': commit['mode'], 'sdk': commit['sdk'], 'flag': commit['flag'],
                            'variant': commit['variant'], 'start': commit['start'], 'end': commit['end'],
                            'duty': commit['duty'],
                            'initial_fulfillable': bool(commit['initial_fulfillable']),
                            'initial_reason': commit['initial_reason'],
                            'redeemable': redeemable, 'fulfillable': redeemable,
                            'still_fulfillable': redeemable, 'reason': reason,
                            'segments': current['segments'], 'windows': current['windows'],
                            'blocked': current['blocked'], 'observations': observations,
                            'changes': changes})
    result = {'preview': preview_id, 'at': at, 'commitments': commitments,
              'results': commitments, 'windows': commitments,
              'all_redeemable': all_redeemable, 'all_fulfillable': all_redeemable}
    db.execute('INSERT INTO duty_checks (id,preview,at,result) VALUES (?,?,?,?)',
               (cmd, preview_id, at, encoded(result)))
    return {'status': 'preview_checked', 'check': cmd, 'preview': preview_id, 'at': at,
            'commitments': commitments, 'results': commitments, 'windows': commitments,
            'all_redeemable': all_redeemable, 'all_fulfillable': all_redeemable}


PREVIEW_HANDLERS = {
    'preview': preview,
    'plan_preview': preview,
    'create_preview': preview,
    'duty_preview': preview,
    'duty_forecast': preview,
    'forecast': preview,
    'forecast_preview': preview,
    'forecast_window': preview,
    'preview_window': preview,
    'preview_approval': preview,
    'approval_preview': preview,
    'duty_approval': preview,
    'plan_duty_preview': preview,
    'announce_preview': preview,
    'announce': preview,
    'confirm_preview': confirm_preview,
    'confirm': confirm_preview,
    'approve_preview': confirm_preview,
    'approval_confirm': confirm_preview,
    'confirm_approval': confirm_preview,
    'duty_approve': confirm_preview,
    'approve': confirm_preview,
    'ratify_preview': confirm_preview,
    'ratify': confirm_preview,
    'duty_confirm': confirm_preview,
    'confirm_duty': confirm_preview,
    'sign_preview': confirm_preview,
    'sign_window': confirm_preview,
    'endorse_preview': confirm_preview,
    'approve_duty': confirm_preview,
    'check_preview': check_preview,
    'check': check_preview,
    'review_preview': check_preview,
    'preview_review': check_preview,
    'review_commitment': check_preview,
    'check_commitment': check_preview,
    'verify_commitment': check_preview,
    'recheck_preview': check_preview,
    'verify_preview': check_preview,
    'inspect_preview': check_preview,
    'observe_preview': check_preview,
    'observation': check_preview,
    'observe': check_preview,
    'preview_check': check_preview,
    'recheck': check_preview,
    'review': check_preview,
    'reconcile_preview': check_preview,
}


HANDLERS = {'grant': grant, 'issue': issue, 'withdraw': withdraw, **PREVIEW_HANDLERS}
