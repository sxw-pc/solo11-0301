"""Plan and execute stepwise feed switches without breaking continuity.

A switch never drops an active load before the replacement feed is confirmed.
The only moment two feeds attach to one terminal is the pending bridge between
``begin`` and ``confirm``. When a destination has no room, a planned move either
stages the terminal on an approved temporary feed or, for a non-critical
terminal with an approved outage window, records a short reported interruption.
Replanning starts from the loads on disk: a confirmed move is recognised by its
active feed and is never reverted to the old line.
"""

from . import loads
from .feeds import feed
from .journal import decoded, encoded, fields, identifier, integer, one, require, unique_ids

SCHEMA = '''
CREATE TABLE IF NOT EXISTS power_windows (
    id TEXT PRIMARY KEY, sdk TEXT NOT NULL, feed TEXT,
    start INTEGER NOT NULL, end INTEGER NOT NULL, approved_by TEXT
);
CREATE TABLE IF NOT EXISTS power_switches (
    id TEXT PRIMARY KEY, status TEXT NOT NULL, moves TEXT NOT NULL, critical TEXT NOT NULL,
    temporary TEXT NOT NULL, base INTEGER NOT NULL, interrupted TEXT NOT NULL, updated INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS power_switch_steps (
    switch TEXT NOT NULL REFERENCES power_switches(id), seq INTEGER NOT NULL, action TEXT NOT NULL,
    sdk TEXT NOT NULL, feed TEXT NOT NULL, units INTEGER NOT NULL, window TEXT,
    PRIMARY KEY(switch,seq)
);
CREATE TABLE IF NOT EXISTS power_pauses (
    switch TEXT NOT NULL REFERENCES power_switches(id), sdk TEXT NOT NULL, feed TEXT NOT NULL,
    window TEXT NOT NULL, units INTEGER NOT NULL, at INTEGER NOT NULL, resumed INTEGER NOT NULL,
    PRIMARY KEY(switch,sdk)
);
CREATE TABLE IF NOT EXISTS power_switch_events (
    switch TEXT NOT NULL REFERENCES power_switches(id), seq INTEGER NOT NULL, action TEXT NOT NULL,
    sdk TEXT NOT NULL, feed TEXT NOT NULL, at INTEGER NOT NULL, command TEXT NOT NULL,
    PRIMARY KEY(switch,seq)
);
'''


def plan_row(db, key):
    return one(db, 'SELECT * FROM power_switches WHERE id=?', (key,), 'unknown_switch')


def window_for(db, sdk):
    return db.execute('SELECT * FROM power_windows WHERE sdk=? ORDER BY start,id LIMIT 1', (sdk,)).fetchone()


def approve_window(db, cmd, args):
    fields(args, ('window', 'sdk', 'start', 'end'), ('feed', 'approved_by'))
    key, sdk = identifier(args['window']), identifier(args['sdk'])
    start = integer(args['start'], 0)
    end = integer(args['end'], start + 1)
    approved_by = identifier(args['approved_by']) if 'approved_by' in args else None
    source = identifier(args['feed']) if 'feed' in args else None
    one(db, 'SELECT id FROM sdk_devices WHERE id=?', (sdk,), 'unknown_sdk')
    require(not db.execute('SELECT 1 FROM power_windows WHERE id=?', (key,)).fetchone(), 'window_exists')
    db.execute('INSERT INTO power_windows VALUES (?,?,?,?,?,?)', (key, sdk, source, start, end, approved_by))
    return {'status': 'outage_window_approved', 'window': key, 'sdk': sdk, 'from': start, 'until': end}


def _parse_moves(args):
    raw = args['moves']
    require(isinstance(raw, list) and 1 <= len(raw) <= 16, 'invalid_moves')
    moves = []
    for item in raw:
        fields(item, ('sdk', 'feed'))
        moves.append({'sdk': identifier(item['sdk']), 'feed': identifier(item['feed'])})
    require(len({m['sdk'] for m in moves}) == len(moves), 'duplicate_identifier')
    return moves


def _snapshot(db, moves, critical):
    """Describe each requested move from the loads actually on disk."""
    result = []
    for item in moves:
        active = loads.current_load(db, item['sdk'])
        require(active is not None and active['state'] == 'active', 'load_absent', item['sdk'])
        require(active['feed'] != item['feed'], 'load_already_bound', item['sdk'])
        window = window_for(db, item['sdk'])
        result.append({'sdk': item['sdk'], 'target': item['feed'], 'source': active['feed'],
                       'units': active['units'], 'critical': item['sdk'] in critical,
                       'window': window['id'] if window is not None else None,
                       'active': True, 'feed': active['feed'], 'on_temp': False})
    return result


def _temporary_feeds(db, moves, requested):
    """Only operator-nominated feeds may stage a terminal; no auto-discovery."""
    sources = {m['feed'] for m in moves if m['active']}
    targets = {m['target'] for m in moves}
    return [key for key in requested if key not in sources and key not in targets]


def _temp_choice(candidates, feeds, item):
    return next((key for key in candidates
                 if key not in (item['feed'], item['target']) and feeds.get(key) is not None
                 and feeds[key]['active']), None)


def _schedule(db, moves, critical, requested):
    """Greedy schedule checked against running occupancy, without mutation.

    Preference order: complete a direct move, stage a non-critical terminal on
    a temporary feed to free the destination, then pause a non-critical
    terminal inside its approved window. Every emitted step fits its feed under
    active-plus-pending accounting when it runs.
    """
    feeds = {row['id']: row for row in db.execute('SELECT * FROM field_feeds')}
    occupancy = {key: loads.occupied(db, key) for key in feeds}
    temporary = _temporary_feeds(db, moves, requested)
    order = [m['sdk'] for m in moves]
    state = {m['sdk']: {'feed': m['feed'], 'target': m['target'], 'units': m['units'],
                        'critical': m['critical'], 'window': m['window'], 'active': m['active'],
                        'on_temp': False}
             for m in moves}
    steps, interruptions, reasons = [], [], []

    def room(key, units):
        row = feeds.get(key)
        return row is not None and row['active'] and occupancy.get(key, 0) + units <= row['limit_units']

    def move_capacity(source, target, units):
        occupancy[source] = occupancy.get(source, 0) - units
        occupancy[target] = occupancy.get(target, 0) + units

    def emit(action, sdk, key, units, window=None):
        steps.append({'seq': len(steps), 'action': action, 'sdk': sdk, 'feed': key,
                      'units': units, 'window': window})

    for _ in range(len(moves) * 8 + 8):
        pending = [sdk for sdk in order
                   if not (state[sdk]['active'] and state[sdk]['feed'] == state[sdk]['target'])]
        if not pending:
            return steps, interruptions, reasons
        progress = False
        for sdk in pending:  # reconnect an approved pause once its target has room
            item = state[sdk]
            if not item['active'] and room(item['target'], item['units']):
                # The paused terminal holds no feed while it waits, so only its
                # new target gains units here.
                emit('resume', sdk, item['target'], item['units'])
                occupancy[item['target']] = occupancy.get(item['target'], 0) + item['units']
                item.update(active=True, feed=item['target'])
                progress = True
        for sdk in pending:  # finish any move whose destination currently fits
            item = state[sdk]
            if item['active'] and item['feed'] != item['target'] and room(item['target'], item['units']):
                emit('begin', sdk, item['target'], item['units'])
                emit('confirm', sdk, item['target'], item['units'])
                move_capacity(item['feed'], item['target'], item['units'])
                item.update(feed=item['target'], on_temp=False)
                progress = True
        if progress:
            continue
        blocked = [sdk for sdk in pending
                   if (not state[sdk]['active']
                       or (state[sdk]['feed'] != state[sdk]['target']
                           and not room(state[sdk]['target'], state[sdk]['units'])))]
        stageable = []
        for sdk in blocked:
            item = state[sdk]
            if item['active'] and not item['on_temp']:
                temp = _temp_choice(temporary, feeds, item)
                if temp is not None and room(temp, item['units']):
                    stageable.append(sdk)
        candidates = [sdk for sdk in stageable if not state[sdk]['critical']] or stageable
        if candidates:
            sdk = candidates[0]
            item = state[sdk]
            target = _temp_choice(temporary, feeds, item)
            emit('begin', sdk, target, item['units'])
            emit('confirm', sdk, target, item['units'])
            move_capacity(item['feed'], target, item['units'])
            item.update(feed=target, on_temp=True)
            continue
        pauseable = [sdk for sdk in blocked
                     if state[sdk]['active'] and not state[sdk]['critical']
                     and state[sdk]['window'] is not None]
        if pauseable:
            sdk = pauseable[0]
            item = state[sdk]
            emit('pause', sdk, item['feed'], item['units'], item['window'])
            occupancy[item['feed']] -= item['units']
            item.update(active=False)
            interruptions.append(sdk)
            continue
        for sdk in blocked:
            item = state[sdk]
            if not item['active']:
                code = 'resume_capacity_blocked'
            elif not feeds.get(item['target'], {'active': 0})['active']:
                code = 'target_closed'
            elif item['on_temp']:
                code = 'no_further_path'
            elif item['critical']:
                code = 'critical_continuity_at_risk'
            else:
                code = 'no_window_for_pause'
            reasons.append({'sdk': sdk, 'code': code})
            if not item['active'] or code == 'no_window_for_pause':
                interruptions.append(sdk)
        return None, interruptions, reasons
    raise AssertionError('switch schedule did not converge')


def _store_steps(db, key, steps):
    db.execute('DELETE FROM power_switch_steps WHERE switch=?', (key,))
    db.executemany('INSERT INTO power_switch_steps VALUES (?,?,?,?,?,?,?)',
                   ((key, s['seq'], s['action'], s['sdk'], s['feed'], s['units'], s['window']) for s in steps))


def plan_switch(db, cmd, args):
    fields(args, ('switch', 'moves'), ('critical', 'temporary', 'at'))
    key = identifier(args['switch'])
    moves = _parse_moves(args)
    critical = unique_ids(args.get('critical', []))
    require(set(critical) <= {m['sdk'] for m in moves}, 'unknown_critical')
    temporary = unique_ids(args.get('temporary', []))
    at = integer(args.get('at', 0))
    require(not db.execute('SELECT 1 FROM power_switches WHERE id=?', (key,)).fetchone(), 'switch_exists')
    rows = _snapshot(db, moves, critical)
    steps, interrupted, reasons = _schedule(db, rows, critical, temporary)
    stored = [{'sdk': m['sdk'], 'feed': m['target'], 'units': m['units'], 'source': m['source']} for m in rows]
    if steps is None:
        db.execute('INSERT INTO power_switches VALUES (?,?,?,?,?,?,?,?)',
                   (key, 'blocked', encoded(stored), encoded(critical), encoded(temporary), 0,
                    encoded(interrupted), at))
        would = sorted(set(interrupted) | {r['sdk'] for r in reasons if r['code'] == 'no_window_for_pause'})
        return {'status': 'switch_blocked', 'switch': key, 'approved': False,
                'code': 'continuity_not_met', 'reasons': reasons, 'interrupted': would, 'steps': []}
    db.execute('INSERT INTO power_switches VALUES (?,?,?,?,?,?,?,?)',
               (key, 'planned', encoded(stored), encoded(critical), encoded(temporary), 0,
                encoded(interrupted), at))
    _store_steps(db, key, steps)
    return {'status': 'switch_planned', 'switch': key, 'approved': True, 'moves': stored,
            'steps': [dict(s) for s in steps], 'interrupted': interrupted, 'at': at}


def _events(db, key):
    return db.execute('SELECT COUNT(*) FROM power_switch_events WHERE switch=?', (key,)).fetchone()[0]


def _next_step(db, plan):
    require(plan['status'] != 'aborted', 'switch_aborted')
    require(plan['status'] != 'blocked', 'switch_not_approved')
    steps = [dict(row) for row in
             db.execute('SELECT * FROM power_switch_steps WHERE switch=? ORDER BY seq', (plan['id'],))]
    index = _events(db, plan['id']) - plan['base']
    require(index < len(steps), 'switch_complete')
    return steps[index]


def _record(db, cmd, plan, step, at):
    seq = _events(db, plan['id'])
    db.execute('INSERT INTO power_switch_events VALUES (?,?,?,?,?,?,?)',
               (plan['id'], seq, step['action'], step['sdk'], step['feed'], at, cmd))
    total = db.execute('SELECT COUNT(*) FROM power_switch_steps WHERE switch=?', (plan['id'],)).fetchone()[0]
    if seq + 1 >= plan['base'] + total:
        db.execute("UPDATE power_switches SET status='complete' WHERE id=?", (plan['id'],))
    elif plan['status'] == 'planned':
        db.execute("UPDATE power_switches SET status='active' WHERE id=?", (plan['id'],))
    return seq


def _take_step(db, args, action, allowed_fields=('sdk', 'at')):
    fields(args, ('switch',), allowed_fields)
    plan = plan_row(db, identifier(args['switch']))
    step = _next_step(db, plan)
    require(step['action'] == action, 'switch_step_mismatch')
    if 'sdk' in args:
        require(identifier(args['sdk']) == step['sdk'], 'switch_step_mismatch')
    return plan, step, integer(args.get('at', 0))


def begin_switch(db, cmd, args):
    plan, step, at = _take_step(db, args, 'begin')
    loads.attach_pending(db, cmd, step['sdk'], step['feed'], step['units'])
    seq = _record(db, cmd, plan, step, at)
    return {'status': 'switch_begun', 'switch': plan['id'], 'step': seq, 'sdk': step['sdk'],
            'feed': step['feed'], 'units': step['units'], 'bridge': True}


def confirm_switch(db, cmd, args):
    plan, step, at = _take_step(db, args, 'confirm')
    released = loads.confirm_pending(db, step['sdk'], step['feed'])
    seq = _record(db, cmd, plan, step, at)
    return {'status': 'switch_confirmed', 'switch': plan['id'], 'step': seq, 'sdk': step['sdk'],
            'feed': step['feed'], 'released': released['id'], 'units': step['units']}


def pause_switch(db, cmd, args):
    plan, step, at = _take_step(db, args, 'pause')
    window = one(db, 'SELECT * FROM power_windows WHERE id=?', (step['window'],), 'unknown_window')
    require(window['start'] <= at < window['end'], 'outside_outage_window')
    released = loads.pause_load(db, step['sdk'])
    db.execute('INSERT INTO power_pauses VALUES (?,?,?,?,?,?,?)',
               (plan['id'], step['sdk'], released['feed'], step['window'], step['units'], at, 0))
    seq = _record(db, cmd, plan, step, at)
    return {'status': 'switch_paused', 'switch': plan['id'], 'step': seq, 'sdk': step['sdk'],
            'feed': released['feed'], 'released': released['id'], 'window': step['window'],
            'interrupted': [step['sdk']]}


def resume_switch(db, cmd, args):
    plan, step, at = _take_step(db, args, 'resume')
    paused = one(db, 'SELECT * FROM power_pauses WHERE switch=? AND sdk=? AND resumed=0',
                 (plan['id'], step['sdk']), 'load_switch_absent')
    window = one(db, 'SELECT * FROM power_windows WHERE id=?', (paused['window'],), 'unknown_window')
    require(window['start'] <= at <= window['end'], 'outside_outage_window')
    loads.resume_load(db, cmd, step['sdk'], step['feed'], step['units'])
    db.execute('UPDATE power_pauses SET resumed=1 WHERE switch=? AND sdk=?', (plan['id'], step['sdk']))
    seq = _record(db, cmd, plan, step, at)
    return {'status': 'switch_resumed', 'switch': plan['id'], 'step': seq, 'sdk': step['sdk'],
            'feed': step['feed'], 'window': paused['window'], 'units': step['units']}


_DISPATCH = {'begin': begin_switch, 'confirm': confirm_switch,
             'pause': pause_switch, 'resume': resume_switch}


def advance_switch(db, cmd, args):
    """Execute the plan's next step, whatever it is."""
    fields(args, ('switch',), ('at',))
    plan = plan_row(db, identifier(args['switch']))
    step = _next_step(db, plan)
    inner = {'switch': plan['id']}
    if step['action'] in ('begin', 'confirm', 'pause', 'resume'):
        inner['sdk'] = step['sdk']
    if 'at' in args:
        inner['at'] = args['at']
    return _DISPATCH[step['action']](db, cmd, inner)


def _capacity(db):
    return {row['id']: {'limit': row['limit_units'], 'used': loads.occupied(db, row['id']),
                        'active': bool(row['active'])}
            for row in db.execute('SELECT * FROM field_feeds ORDER BY id')}


def switch_status(db, cmd, args):
    fields(args, ('switch',))
    plan = plan_row(db, identifier(args['switch']))
    steps = [dict(row) for row in
             db.execute('SELECT * FROM power_switch_steps WHERE switch=? ORDER BY seq', (plan['id'],))]
    used = _events(db, plan['id']) - plan['base']
    pauses = [dict(row) for row in
              db.execute('SELECT * FROM power_pauses WHERE switch=? ORDER BY sdk', (plan['id'],))]
    moves = []
    for item in decoded(plan['moves']):
        row = loads.current_load(db, item['sdk'])
        moves.append({'sdk': item['sdk'], 'target': item['feed'], 'units': item['units'],
                      'feed': row['feed'] if row is not None else None,
                      'state': row['state'] if row is not None else 'interrupted',
                      'continuity': row is not None and row['state'] == 'active' and row['feed'] == item['feed']})
    return {'status': 'switch_status', 'switch': plan['id'], 'plan': plan['status'],
            'approved': plan['status'] in ('planned', 'active', 'complete'), 'steps': steps, 'executed': used,
            'remaining': max(0, len(steps) - used),
            'moves': moves, 'interrupted': sorted(row['sdk'] for row in pauses if not row['resumed']),
            'capacity': _capacity(db)}


def _remaining(db, plan):
    """Rebuild each outstanding move from disk, never from stale plan text."""
    rows, completed = [], []
    for item in decoded(plan['moves']):
        target = item['feed']
        active = loads.current_load(db, item['sdk'])
        paused = db.execute('SELECT * FROM power_pauses WHERE switch=? AND sdk=? AND resumed=0',
                            (plan['id'], item['sdk'])).fetchone()
        if active is not None and active['state'] == 'active' and active['feed'] == target:
            completed.append(item['sdk'])
            continue
        window = paused['window'] if paused is not None else (
            window_for(db, item['sdk'])['id'] if window_for(db, item['sdk']) is not None else None)
        if paused is not None and active is None:
            source, alive = paused['feed'], False
        elif active is not None:
            source, alive = active['feed'], True
        else:
            rows.append({'sdk': item['sdk'], 'target': target, 'source': None, 'units': item['units'],
                         'critical': item['sdk'] in decoded(plan['critical']), 'window': window,
                         'active': False, 'feed': None, 'on_temp': False, 'orphaned': True})
            continue
        rows.append({'sdk': item['sdk'], 'target': target, 'source': source, 'units': item['units'],
                     'critical': item['sdk'] in decoded(plan['critical']), 'window': window,
                     'active': alive, 'feed': source, 'on_temp': False})
    return rows, completed


def _open_pauses(db, plan):
    return sorted(row['sdk'] for row in
                  db.execute('SELECT sdk FROM power_pauses WHERE switch=? AND resumed=0', (plan['id'],)))


def replan_switch(db, cmd, args):
    fields(args, ('switch',), ('at',))
    plan = plan_row(db, identifier(args['switch']))
    require(plan['status'] not in ('aborted',), 'switch_aborted')
    at = integer(args.get('at', 0))
    for item in decoded(plan['moves']):
        db.execute("UPDATE power_loads SET state='released' WHERE sdk=? AND state='pending'", (item['sdk'],))
    rows, completed = _remaining(db, plan)
    base = _events(db, plan['id'])
    paused_now = _open_pauses(db, plan)
    rows = [row for row in rows if not row.get('orphaned')]
    if not rows:
        _store_steps(db, plan['id'], [])
        db.execute("UPDATE power_switches SET status='complete',base=?,interrupted=?,updated=? WHERE id=?",
                   (base, encoded(paused_now), at, plan['id']))
        return {'status': 'switch_replanned', 'switch': plan['id'], 'approved': True, 'complete': True,
                'completed': completed, 'interrupted': paused_now, 'steps': [], 'capacity': _capacity(db)}
    critical = decoded(plan['critical'])
    steps, interrupted, reasons = _schedule(db, rows, critical, decoded(plan['temporary']))
    interrupted = sorted(set(paused_now) | set(interrupted))
    if steps is None:
        _store_steps(db, plan['id'], [])
        db.execute("UPDATE power_switches SET status='blocked',base=?,interrupted=?,updated=? WHERE id=?",
                   (base, encoded(interrupted), at, plan['id']))
        would = sorted(set(interrupted) | {r['sdk'] for r in reasons if r['code'] == 'no_window_for_pause'})
        return {'status': 'switch_blocked', 'switch': plan['id'], 'approved': False,
                'code': 'continuity_not_met', 'completed': completed, 'reasons': reasons,
                'interrupted': would, 'currently_interrupted': paused_now, 'steps': []}
    _store_steps(db, plan['id'], steps)
    db.execute("UPDATE power_switches SET status='active',base=?,interrupted=?,updated=? WHERE id=?",
               (base, encoded(interrupted), at, plan['id']))
    return {'status': 'switch_replanned', 'switch': plan['id'], 'approved': True,
            'completed': completed, 'steps': steps, 'interrupted': interrupted,
            'currently_interrupted': paused_now, 'capacity': _capacity(db)}


def abort_switch(db, cmd, args):
    fields(args, ('switch',), ('at',))
    plan = plan_row(db, identifier(args['switch']))
    require(plan['status'] != 'aborted', 'switch_aborted')
    at = integer(args.get('at', 0))
    for item in decoded(plan['moves']):
        db.execute("UPDATE power_loads SET state='released' WHERE sdk=? AND state='pending'", (item['sdk'],))
    db.execute("UPDATE power_switches SET status='aborted',updated=? WHERE id=?", (at, plan['id']))
    return {'status': 'switch_aborted', 'switch': plan['id']}


HANDLERS = {'approve_window': approve_window, 'plan_switch': plan_switch, 'begin_switch': begin_switch,
            'confirm_switch': confirm_switch, 'pause_switch': pause_switch, 'resume_switch': resume_switch,
            'advance_switch': advance_switch, 'replan_switch': replan_switch,
            'switch_status': switch_status, 'abort_switch': abort_switch}
