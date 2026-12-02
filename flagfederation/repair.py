"""Repair handoff: take a filed mismatch over, bound the repair change, and close it only on a qualified retest.

The workflow is deliberately scope-preserving:

* A handoff ticket is born from one ``mismatch`` inspection report and freezes the
  original evaluation reason together with the exact bundle/emergency installs it
  ran on.  Later legal bundle syncs and process restarts never rewrite that
  snapshot.
* A repair boundary records the change the repair crew made on the device assigned
  to the handoff.  A closing retest must cite a fresh evaluation computed at or
  after that boundary and, when the boundary names an installation, by that exact
  post-change installation.
* The retest must re-observe the same flag position on the assigned device with a
  real (non-``unobserved``) reading that agrees with the fresh, credible decision.
  Credentials from another cabinet (for example a new test cabinet) can never close
  the original exception; temporary routing only moves live service while the
  original scope stays suspended.
"""

from . import catalog, evaluation as evaluation_mod, inspections
from .journal import decoded, encoded, fields, identifier, integer, one, require

SCHEMA = '''
CREATE TABLE IF NOT EXISTS repair_handoffs (
    id TEXT PRIMARY KEY,
    report_command TEXT NOT NULL UNIQUE REFERENCES inspection_reports(command),
    order_id TEXT NOT NULL REFERENCES inspection_orders(id),
    sdk TEXT NOT NULL REFERENCES sdk_devices(id),
    flag TEXT NOT NULL,
    assignee TEXT NOT NULL,
    assigned_sdk TEXT NOT NULL REFERENCES sdk_devices(id),
    opened_at INTEGER NOT NULL,
    status TEXT NOT NULL,
    conclusion TEXT,
    closed_at INTEGER,
    closing_retest TEXT,
    closing_boundary TEXT,
    evaluation TEXT NOT NULL REFERENCES evaluations(id),
    observed TEXT NOT NULL,
    expected TEXT NOT NULL,
    original_variant TEXT,
    original_reason TEXT NOT NULL,
    original_eligible INTEGER NOT NULL,
    bundle_install TEXT REFERENCES sdk_bundle_installs(id),
    bundle_revision INTEGER,
    bundle_digest TEXT,
    lease_state TEXT NOT NULL,
    emergency_install TEXT REFERENCES sdk_emergency_installs(id),
    evidence TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS repair_boundaries (
    id TEXT PRIMARY KEY,
    ticket TEXT NOT NULL REFERENCES repair_handoffs(id),
    assignee TEXT NOT NULL,
    at INTEGER NOT NULL,
    installation TEXT REFERENCES sdk_bundle_installs(id),
    change TEXT
);
CREATE TABLE IF NOT EXISTS service_routes (
    id TEXT PRIMARY KEY,
    ticket TEXT NOT NULL REFERENCES repair_handoffs(id),
    from_sdk TEXT NOT NULL REFERENCES sdk_devices(id),
    flag TEXT NOT NULL,
    to_sdk TEXT NOT NULL REFERENCES sdk_devices(id),
    actor TEXT NOT NULL,
    at INTEGER NOT NULL,
    supporting_report TEXT REFERENCES inspection_reports(command)
);
CREATE TABLE IF NOT EXISTS trial_services (
    sdk TEXT NOT NULL REFERENCES sdk_devices(id),
    flag TEXT NOT NULL,
    state TEXT NOT NULL,
    ticket TEXT REFERENCES repair_handoffs(id),
    route_to TEXT REFERENCES sdk_devices(id),
    updated_at INTEGER NOT NULL,
    detail TEXT NOT NULL,
    PRIMARY KEY(sdk,flag)
);
'''


def ticket_row(db, key):
    return one(db, 'SELECT * FROM repair_handoffs WHERE id=?', (key,), 'unknown_handoff')


def open_ticket(db, key):
    ticket = ticket_row(db, identifier(key))
    require(ticket['status'] == 'open', 'handoff_already_closed', ticket['id'])
    return ticket


def upsert_service(db, sdk, flag, state, ticket, route_to, at, detail):
    db.execute('''INSERT INTO trial_services(sdk,flag,state,ticket,route_to,updated_at,detail)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(sdk,flag) DO UPDATE SET state=excluded.state,
                       ticket=excluded.ticket, route_to=excluded.route_to,
                       updated_at=excluded.updated_at, detail=excluded.detail''',
               (sdk, flag, state, ticket, route_to, at, detail))


def ticket_view(db, ticket_id):
    ticket = ticket_row(db, ticket_id)
    boundaries = [dict(row) for row in db.execute(
        'SELECT * FROM repair_boundaries WHERE ticket=? ORDER BY at, rowid', (ticket_id,))]
    routes = [dict(row) for row in db.execute(
        'SELECT * FROM service_routes WHERE ticket=? ORDER BY at, rowid', (ticket_id,))]
    service = db.execute('SELECT * FROM trial_services WHERE sdk=? AND flag=?',
                         (ticket['sdk'], ticket['flag'])).fetchone()
    return {'ticket': dict(ticket), 'evidence': decoded(ticket['evidence']),
            'boundaries': boundaries, 'routes': routes,
            'service': dict(service) if service is not None else None}


def handoff_exception(db, cmd, args):
    """Open an actionable repair ticket from a filed mismatch report."""
    fields(args, ('report', 'assignee', 'assigned_sdk', 'at'))
    report_id = identifier(args['report'])
    assignee = identifier(args['assignee'])
    assigned_sdk = identifier(args['assigned_sdk'])
    at = integer(args['at'])
    report = one(db, 'SELECT * FROM inspection_reports WHERE command=?', (report_id,),
                 'unknown_inspection_report')
    require(report['outcome'] == 'mismatch', 'handoff_requires_mismatch', report['outcome'])
    order = inspections.inspection_order(db, report['order_id'])
    require(not db.execute('SELECT 1 FROM repair_handoffs WHERE report_command=?',
                           (report['command'],)).fetchone(), 'exception_already_handed')
    one(db, 'SELECT 1 FROM sdk_devices WHERE id=?', (assigned_sdk,), 'unknown_sdk')
    evaluation = one(db, 'SELECT * FROM evaluations WHERE id=?', (report['evaluation'],),
                     'unknown_evaluation')
    require((evaluation['sdk'], evaluation['flag']) == (order['sdk'], order['flag']),
            'handoff_scope_mismatch')
    receipt = evaluation_mod.evaluation_evidence(db, evaluation['id'])
    bundle = receipt['bundle']
    emergency_install = receipt['emergency_install']
    frozen = {
        'evaluation_id': evaluation['id'],
        'sdk': evaluation['sdk'],
        'flag': evaluation['flag'],
        'evaluated_at': evaluation['at'],
        'variant': evaluation['variant'],
        'reason': evaluation['reason'],
        'eligible': bool(evaluation['eligible']),
        'lease_state': evaluation['lease_state'],
        'bundle_install': evaluation['installation'],
        'bundle_revision': bundle['revision'] if bundle is not None else None,
        'bundle_digest': bundle['digest'] if bundle is not None else None,
        'bundle_installed_at': bundle['installed'] if bundle is not None else None,
        'bundle_fresh_until': bundle['fresh_until'] if bundle is not None else None,
        'bundle_hard_until': bundle['hard_until'] if bundle is not None else None,
        'emergency_install': evaluation['emergency_install'],
        'emergency_generation': emergency_install['generation'] if emergency_install is not None else None,
        'trace': receipt['trace'],
        'report_command': report['command'],
        'observed': report['observed'],
        'expected': order['expected'],
    }
    db.execute('''INSERT INTO repair_handoffs (
            id, report_command, order_id, sdk, flag, assignee, assigned_sdk, opened_at, status,
            conclusion, closed_at, closing_retest, closing_boundary,
            evaluation, observed, expected, original_variant, original_reason, original_eligible,
            bundle_install, bundle_revision, bundle_digest, lease_state, emergency_install, evidence)
        VALUES (?,?,?,?,?,?,?,?, 'open', NULL, NULL, NULL, NULL, ?,?,?,?,?,?,?,?,?,?,?,?)''',
               (cmd, report['command'], order['id'], order['sdk'], order['flag'], assignee,
                assigned_sdk, at, evaluation['id'], report['observed'], order['expected'],
                evaluation['variant'], evaluation['reason'], evaluation['eligible'],
                evaluation['installation'], bundle['revision'] if bundle is not None else None,
                bundle['digest'] if bundle is not None else None, evaluation['lease_state'],
                evaluation['emergency_install'], encoded(frozen)))
    upsert_service(db, order['sdk'], order['flag'], 'suspended', cmd, None, at,
                   f'mismatch_handoff:{report["command"]}')
    return {'status': 'exception_handoff_accepted', 'ticket': cmd,
            'scope': {'sdk': order['sdk'], 'flag': order['flag']},
            'assignee': assignee, 'assigned_sdk': assigned_sdk,
            'service_state': 'suspended',
            'original_decision': {'evaluation': evaluation['id'], 'variant': evaluation['variant'],
                                  'reason': evaluation['reason'], 'eligible': bool(evaluation['eligible']),
                                  'bundle_revision': frozen['bundle_revision'],
                                  'bundle_digest': frozen['bundle_digest'],
                                  'lease_state': evaluation['lease_state']},
            'observed': report['observed'], 'expected': order['expected']}


def record_repair(db, cmd, args):
    """Register the change boundary of a repair on the assigned device."""
    fields(args, ('ticket', 'assignee', 'at'), ('installation', 'change'))
    ticket = open_ticket(db, args['ticket'])
    require(identifier(args['assignee']) == ticket['assignee'], 'wrong_handoff_assignee')
    at = integer(args['at'])
    installation_row = None
    if args.get('installation') is not None:
        installation_id = identifier(args['installation'])
        installation_row = one(db, 'SELECT * FROM sdk_bundle_installs WHERE id=?',
                                (installation_id,), 'unknown_bundle_install')
        require(installation_row['sdk'] == ticket['assigned_sdk'], 'repair_install_wrong_device',
                installation_id)
        require(at >= installation_row['installed'], 'repair_before_installation')
    change = args.get('change')
    if change is not None:
        require(isinstance(change, str) and 1 <= len(change) <= 128
                and all(ord(ch) >= 32 for ch in change), 'invalid_repair_change')
    require(installation_row is not None or change is not None, 'repair_boundary_unspecified')
    db.execute('INSERT INTO repair_boundaries VALUES (?,?,?,?,?,?)',
               (cmd, ticket['id'], ticket['assignee'], at,
                installation_row['id'] if installation_row is not None else None, change))
    return {'status': 'repair_boundary_recorded', 'boundary': cmd, 'ticket': ticket['id'], 'at': at,
            'installation': installation_row['id'] if installation_row is not None else None,
            'bundle_revision': installation_row['revision'] if installation_row is not None else None,
            'change': change}


def reroute_trial(db, cmd, args):
    """Temporarily serve the flag position from another verified cabinet.

    The source scope stays ``suspended`` under the original ticket; a route never
    consumes the target cabinet's evidence against the old exception.
    """
    fields(args, ('ticket', 'to_sdk', 'actor', 'at'))
    ticket = open_ticket(db, args['ticket'])
    actor = identifier(args['actor'])
    to_sdk = identifier(args['to_sdk'])
    at = integer(args['at'])
    source_device = one(db, 'SELECT * FROM sdk_devices WHERE id=?', (ticket['sdk'],), 'unknown_sdk')
    channel = catalog.channel_state(db, source_device['channel'])
    require(actor in (ticket['assignee'], channel['owner']), 'route_not_authorized')
    one(db, 'SELECT 1 FROM sdk_devices WHERE id=?', (to_sdk,), 'unknown_sdk')
    require(to_sdk != ticket['sdk'], 'route_target_is_source')
    require(db.execute('SELECT 1 FROM sdk_bundle_installs WHERE sdk=?', (to_sdk,)).fetchone(),
            'route_target_unprovisioned')
    supporting = db.execute('''SELECT r.command FROM inspection_reports r
                               JOIN evaluations e ON e.id = r.evaluation
                               WHERE r.outcome='matched' AND e.sdk=? AND e.flag=?
                               ORDER BY r.rowid DESC LIMIT 1''',
                            (to_sdk, ticket['flag'])).fetchone()
    db.execute('INSERT INTO service_routes VALUES (?,?,?,?,?,?,?,?)',
               (cmd, ticket['id'], ticket['sdk'], ticket['flag'], to_sdk, actor, at,
                supporting['command'] if supporting is not None else None))
    upsert_service(db, ticket['sdk'], ticket['flag'], 'suspended', ticket['id'], to_sdk, at,
                   f'temporary_route:{cmd}')
    upsert_service(db, to_sdk, ticket['flag'], 'active', None, None, at,
                   f'routed_from:{ticket["id"]}:{cmd}')
    return {'status': 'trial_routed', 'route': cmd, 'ticket': ticket['id'],
            'from_sdk': ticket['sdk'], 'flag': ticket['flag'], 'to_sdk': to_sdk,
            'source_service_state': 'suspended', 'target_service_state': 'active',
            'supporting_report': supporting['command'] if supporting is not None else None}


def _resolve_boundary(db, ticket, boundary_id):
    if boundary_id is not None:
        boundary = one(db, 'SELECT * FROM repair_boundaries WHERE id=?',
                       (identifier(boundary_id),), 'unknown_repair_boundary')
        require(boundary['ticket'] == ticket['id'], 'repair_boundary_wrong_ticket')
        return boundary
    return db.execute('''SELECT * FROM repair_boundaries WHERE ticket=?
                         ORDER BY at DESC, rowid DESC LIMIT 1''', (ticket['id'],)).fetchone()


def conclude_handoff(db, cmd, args):
    """Validate a retest and, only when every scope/boundary/observation rule holds, close the ticket and reopen the service."""
    fields(args, ('ticket', 'retest', 'at'), ('boundary',))
    ticket = open_ticket(db, args['ticket'])
    at = integer(args['at'])
    retest = one(db, 'SELECT * FROM inspection_retests WHERE id=?',
                 (identifier(args['retest']),), 'unknown_retest')
    require(retest['order_id'] == ticket['order_id'], 'retest_wrong_order')
    evaluation = one(db, 'SELECT * FROM evaluations WHERE id=?',
                     (retest['evaluation'],), 'unknown_evaluation')
    require((evaluation['sdk'], evaluation['flag']) == (ticket['sdk'], ticket['flag']),
            'retest_scope_mismatch')
    require(evaluation['sdk'] == ticket['assigned_sdk'], 'retest_device_not_assigned',
            f'evaluation={evaluation["sdk"]} assigned={ticket["assigned_sdk"]}')
    boundary = _resolve_boundary(db, ticket, args.get('boundary'))
    require(boundary is not None, 'repair_boundary_missing')
    require(evaluation['id'] != ticket['evaluation'], 'retest_reuses_original_evaluation')
    require(evaluation['at'] >= boundary['at'], 'retest_before_repair_boundary',
            f'evaluation_at={evaluation["at"]} boundary_at={boundary["at"]}')
    if boundary['installation'] is not None:
        require(evaluation['installation'] == boundary['installation'],
                'retest_change_boundary_object',
                f'evaluation_install={evaluation["installation"]} boundary_install={boundary["installation"]}')
    require(retest['observed'] in ('open', 'locked'), 'retest_observation_missing',
            repr(retest['observed']))
    require(evaluation['eligible'] == 1, 'retest_evaluation_untrusted', evaluation['reason'])
    require(retest['observed'] == evaluation['variant'], 'retest_observation_still_mismatch',
            f'observed={retest["observed"]} variant={evaluation["variant"]}')
    db.execute('''UPDATE repair_handoffs SET status='closed', conclusion='reopened', closed_at=?,
                   closing_retest=?, closing_boundary=? WHERE id=?''',
               (at, retest['id'], boundary['id'], ticket['id']))
    # The service reopens only when no independent open exception remains on the scope;
    # closing one ticket must not mask a later separate exception.
    remaining = db.execute('''SELECT id FROM repair_handoffs
                              WHERE sdk=? AND flag=? AND status='open'
                              ORDER BY opened_at DESC, rowid DESC LIMIT 1''',
                           (ticket['sdk'], ticket['flag'])).fetchone()
    if remaining is None:
        service_state = 'active'
        upsert_service(db, ticket['sdk'], ticket['flag'], 'active', ticket['id'], None, at,
                       f'qualified_retest:{retest["id"]}')
    else:
        service_state = 'suspended'
        upsert_service(db, ticket['sdk'], ticket['flag'], 'suspended', remaining['id'], None, at,
                       f'closed:{ticket["id"]};remaining_open:{remaining["id"]}')
    view = ticket_view(db, ticket['id'])
    return {'status': 'handoff_closed', 'ticket': ticket['id'], 'conclusion': 'reopened',
            'closed_at': at, 'retest': retest['id'], 'boundary': boundary['id'],
            'retest_observation': retest['observed'],
            'retest_variant': evaluation['variant'], 'retest_reason': evaluation['reason'],
            'service_state': service_state, 'ticket_view': view}


def repair_ticket(db, cmd, args):
    fields(args, ('ticket',))
    return {'status': 'handoff_ticket', **ticket_view(db, identifier(args['ticket']))}


HANDLERS = {
    'handoff_exception': handoff_exception,
    'record_repair': record_repair,
    'reroute_trial': reroute_trial,
    'conclude_handoff': conclude_handoff,
    'repair_ticket': repair_ticket,
}
