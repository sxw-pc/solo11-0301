"""Evaluate one request on local policy and emergency replicas, in dependency order."""

from . import cache, emergency, rules
from .journal import decoded, encoded, fields, identifier, one, require

SCHEMA = '''
CREATE TABLE IF NOT EXISTS assignments (
    sdk TEXT REFERENCES sdk_devices(id), subject TEXT, flag TEXT, rule TEXT, epoch INTEGER NOT NULL,
    variant TEXT NOT NULL, bucket INTEGER NOT NULL, created_by TEXT NOT NULL,
    PRIMARY KEY(sdk,subject,flag,rule)
);
CREATE TABLE IF NOT EXISTS assignment_events (
    command TEXT, flag TEXT, rule TEXT NOT NULL, prior_epoch INTEGER, prior_variant TEXT,
    epoch INTEGER NOT NULL, variant TEXT NOT NULL, bucket INTEGER NOT NULL,
    PRIMARY KEY(command,flag)
);
CREATE TABLE IF NOT EXISTS evaluations (
    id TEXT PRIMARY KEY, sdk TEXT NOT NULL REFERENCES sdk_devices(id), subject TEXT NOT NULL,
    flag TEXT NOT NULL, at INTEGER NOT NULL, installation TEXT REFERENCES sdk_bundle_installs(id),
    emergency_install TEXT REFERENCES sdk_emergency_installs(id), lease_state TEXT NOT NULL,
    variant TEXT, reason TEXT NOT NULL, eligible INTEGER NOT NULL, trace TEXT NOT NULL
);
'''


class Evaluation:
    def __init__(self, db, command, sdk, subject, at, attrs, policies, directives, allow_new_assignments):
        self.db = db
        self.command = command
        self.sdk = sdk
        self.subject = subject
        self.at = at
        self.attrs = attrs
        self.policies = policies
        self.allow_new_assignments = allow_new_assignments
        self.directives = {}
        for directive in directives:
            self.directives.setdefault(directive['flag'], []).append(directive)
        self.trace = {}

    def _allocate(self, flag, spec, rule):
        key = (self.sdk['id'], self.subject, flag, rule['id'])
        prior = self.db.execute('SELECT * FROM assignments WHERE sdk=? AND subject=? AND flag=? AND rule=?',
                                key).fetchone()
        epoch = spec['epoch']
        if prior is not None and prior['epoch'] == epoch:
            return prior['variant'], 'sticky_assignment', prior['bucket']
        if not self.allow_new_assignments:
            return spec['safe'], 'continuity_assignment_absent', None
        number = rules.bucket(self.sdk['channel'], flag, epoch, rule['id'], self.subject)
        variant = rules.variant_at(rule['allocation'], number)
        self.db.execute('''INSERT INTO assignments VALUES (?,?,?,?,?,?,?,?)
                           ON CONFLICT(sdk,subject,flag,rule) DO UPDATE SET
                           epoch=excluded.epoch,variant=excluded.variant,bucket=excluded.bucket,
                           created_by=excluded.created_by''', (*key, epoch, variant, number, self.command))
        previous = (prior['epoch'], prior['variant']) if prior is not None else (None, None)
        self.db.execute('INSERT INTO assignment_events VALUES (?,?,?,?,?,?,?,?)',
                        (self.command, flag, rule['id'], *previous, epoch, variant, number))
        return variant, 'assigned', number

    def resolve(self, ref):
        if ref in self.trace:
            return self.trace[ref]
        revision, spec = self.policies[ref]
        prerequisites = []
        for dep, required in sorted(spec['prerequisites'].items()):
            value = self.resolve(dep)
            prerequisites.append({'flag': dep, 'required': required, 'actual': value['variant'],
                                  'satisfied': value['eligible'] and required == value['variant']})
        evidence = {'revision': revision, 'prerequisites': prerequisites}
        if not all(p['satisfied'] for p in prerequisites):
            result = _value(spec['safe'], 'prerequisite_blocked', False, **evidence)
        else:
            over = emergency.arbitration(self.directives.get(ref, ()), self.at, spec['variants'])
            if over is not None:
                reason, variant, basis = over
                result = _value(spec['safe'] if variant is None else variant, reason, variant is not None,
                                override=basis, **evidence)
            else:
                rule = rules.first_rule(spec, self.attrs)
                if rule is None:
                    result = _value(spec['default'], 'default', True, **evidence)
                else:
                    variant, reason, number = self._allocate(ref, spec, rule)
                    result = _value(variant, reason, number is not None, rule=rule['id'], epoch=spec['epoch'], bucket=number,
                                    **evidence)
        self.trace[ref] = result
        return result


def _value(variant, reason, eligible, **evidence):
    return {'variant': variant, 'reason': reason, 'eligible': eligible, **evidence}


def _availability(bundle, snapshot, at):
    if bundle is None:
        return 'unprovisioned', 'bundle_absent'
    if at >= bundle['hard_until']:
        return 'expired', 'bundle_expired'
    lease = 'fresh' if at < bundle['fresh_until'] else 'grace'
    if snapshot is None:
        return lease, 'emergency_snapshot_absent'
    if at >= snapshot['valid_until']:
        return lease, 'emergency_snapshot_expired'
    return lease, None


def evaluate(db, command, args):
    fields(args, ('sdk', 'subject', 'flag', 'at', 'attributes'))
    sdk, at = cache.device(db, args['sdk'], args['at'])
    subject = identifier(args['subject'])
    ref = args['flag']
    rules.qualified(ref)
    attrs = args['attributes']
    require(isinstance(attrs, dict) and len(attrs) <= 128 and all(map(rules.scalar, attrs.values())),
            'invalid_request_attributes')
    for key in attrs:
        identifier(key)
    bundle = cache.replica(db, 'sdk_bundle_installs', sdk['bundle_install'])
    emergency_install = cache.replica(db, 'sdk_emergency_installs', sdk['emergency_install'])
    lease, why = _availability(bundle, emergency_install, at)
    policies = cache.features_at(db, sdk['bundle_install'])
    if bundle is None:
        result = _value(None, why, False)
        trace = {ref: result}
    elif ref not in policies:
        result = _value(None, 'flag_absent', False)
        trace = {ref: result}
    elif why:
        revision, spec = policies[ref]
        result = _value(spec['safe'], why, False, revision=revision)
        trace = {ref: result}
    else:
        allow_new = not (lease == 'grace' and sdk['grace_authority'] == 'retain')
        engine = Evaluation(db, command, sdk, subject, at, attrs, policies,
                            decoded(emergency_install['entries']), allow_new)
        result = engine.resolve(ref)
        trace = engine.trace
    db.execute('UPDATE sdk_devices SET clock=? WHERE id=?', (at, sdk['id']))
    db.execute('INSERT INTO evaluations VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
               (command, sdk['id'], subject, ref, at, sdk['bundle_install'], sdk['emergency_install'], lease,
                result['variant'], result['reason'], int(result['eligible']), encoded(trace)))
    return {'status': 'evaluated' if result['eligible'] else 'safe_or_unavailable', 'flag': ref, 'lease_state': lease,
            'bundle': bundle['revision'] if bundle is not None else None,
            'emergency_generation': emergency_install['generation'] if emergency_install is not None else None,
            **result, 'trace': trace}


def evaluation_evidence(db, evaluation_id):
    """Assemble one immutable receipt with the installation it actually ran on.

    The ``evaluations`` row is append-only and points at the concrete
    ``sdk_bundle_installs`` / ``sdk_emergency_installs`` rows that were live when
    the decision was made.  Newer syncs and process restarts update only the
    device pointers, so this view stays verifiable for an old exception.
    """
    row = one(db, 'SELECT * FROM evaluations WHERE id=?', (evaluation_id,), 'unknown_evaluation')
    bundle = cache.replica(db, 'sdk_bundle_installs', row['installation'])
    emergency_install = cache.replica(db, 'sdk_emergency_installs', row['emergency_install'])
    return {
        'evaluation': dict(row),
        'trace': decoded(row['trace']),
        'bundle': dict(bundle) if bundle is not None else None,
        'emergency_install': dict(emergency_install) if emergency_install is not None else None,
    }


def evaluation_receipt(db, cmd, args):
    fields(args, ('evaluation',))
    receipt = evaluation_evidence(db, identifier(args['evaluation']))
    return {'status': 'evaluation_receipt', **receipt}


HANDLERS = {'evaluate': evaluate, 'evaluation_receipt': evaluation_receipt}
