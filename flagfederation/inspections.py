"""Issue and close one field inspection against a historical SDK decision."""

from . import rules
from .journal import choice, fields, identifier, integer, one, require

SCHEMA = '''
CREATE TABLE IF NOT EXISTS inspection_orders (
    id TEXT PRIMARY KEY, sdk TEXT NOT NULL REFERENCES sdk_devices(id), flag TEXT NOT NULL,
    owner TEXT NOT NULL, opens INTEGER NOT NULL, closes INTEGER NOT NULL, expected TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inspection_reports (
    order_id TEXT PRIMARY KEY REFERENCES inspection_orders(id), command TEXT NOT NULL UNIQUE,
    evaluation TEXT NOT NULL UNIQUE REFERENCES evaluations(id), observed TEXT NOT NULL, outcome TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inspection_retests (
    id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES inspection_orders(id),
    owner TEXT NOT NULL, evaluation TEXT NOT NULL UNIQUE REFERENCES evaluations(id),
    observed TEXT NOT NULL
);
'''


def inspection_order(db, key):
    return one(db, 'SELECT * FROM inspection_orders WHERE id=?', (key,), 'unknown_inspection')


def plan_inspection(db, cmd, args):
    fields(args, ('sdk', 'flag', 'owner', 'opens', 'closes', 'expected'))
    sdk, owner = identifier(args['sdk']), identifier(args['owner'])
    ref = args['flag']
    rules.qualified(ref)
    opens, closes = integer(args['opens']), integer(args['closes'])
    require(opens < closes, 'empty_inspection_window')
    expected = choice(args['expected'], ('open', 'locked'))
    require(db.execute('SELECT 1 FROM sdk_devices WHERE id=?', (sdk,)).fetchone(), 'unknown_sdk')
    db.execute('INSERT INTO inspection_orders VALUES (?,?,?,?,?,?,?)', (cmd, sdk, ref, owner, opens, closes, expected))
    return {'status': 'inspection_planned', 'order': cmd}


def file_inspection(db, cmd, args):
    fields(args, ('order', 'owner', 'evaluation', 'observed'))
    order = inspection_order(db, identifier(args['order']))
    require(identifier(args['owner']) == order['owner'], 'wrong_inspection_owner')
    evaluation = one(db, 'SELECT * FROM evaluations WHERE id=?', (identifier(args['evaluation']),),
                     'unknown_inspection_evaluation')
    require((evaluation['sdk'], evaluation['flag']) == (order['sdk'], order['flag']), 'inspection_scope_mismatch')
    require(order['opens'] <= evaluation['at'] < order['closes'], 'inspection_outside_window')
    require(not db.execute('SELECT 1 FROM inspection_reports WHERE order_id=? OR evaluation=?',
                           (order['id'], evaluation['id'])).fetchone(), 'inspection_already_accounted')
    observed = choice(args['observed'], ('open', 'locked', 'unobserved'))
    if observed == 'unobserved' or not evaluation['eligible']:
        outcome = 'inconclusive'
    else:
        outcome = 'matched' if observed == order['expected'] == evaluation['variant'] else 'mismatch'
    db.execute('INSERT INTO inspection_reports VALUES (?,?,?,?,?)',
               (order['id'], cmd, evaluation['id'], observed, outcome))
    return {'status': 'inspection_filed', 'order': order['id'], 'evaluation': evaluation['id'], 'outcome': outcome}


def file_retest(db, cmd, args):
    """Record the post-repair redo of the field observation for an order.

    Unlike ``file_inspection`` this is deliberately not bound to the original
    planning window: the redo happens after the repair change boundary.  It still
    must target the same cabinet and flag and must cite a fresh evaluation that no
    other retest has consumed.  Whether the retest actually closes an exception is
    decided by the repair handoff workflow.
    """
    fields(args, ('order', 'owner', 'evaluation', 'observed'))
    order = inspection_order(db, identifier(args['order']))
    owner = identifier(args['owner'])
    evaluation = one(db, 'SELECT * FROM evaluations WHERE id=?', (identifier(args['evaluation']),),
                     'unknown_inspection_evaluation')
    require((evaluation['sdk'], evaluation['flag']) == (order['sdk'], order['flag']), 'inspection_scope_mismatch')
    observed = choice(args['observed'], ('open', 'locked', 'unobserved'))
    require(not db.execute('SELECT 1 FROM inspection_retests WHERE evaluation=?',
                           (evaluation['id'],)).fetchone(), 'retest_evaluation_already_used')
    db.execute('INSERT INTO inspection_retests VALUES (?,?,?,?,?)',
               (cmd, order['id'], owner, evaluation['id'], observed))
    return {'status': 'retest_filed', 'retest': cmd, 'order': order['id'],
            'evaluation': evaluation['id'], 'sdk': evaluation['sdk'], 'observed': observed}


HANDLERS = {'plan_inspection': plan_inspection, 'file_inspection': file_inspection,
            'file_retest': file_retest}

