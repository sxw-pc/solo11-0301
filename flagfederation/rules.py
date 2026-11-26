"""Feature predicates, allocation, and stable request bucketing."""

from hashlib import blake2b

from .journal import choice, encoded, fields, identifier, integer, require, unique_ids

BASIS = 10_000


def qualified(value):
    require(isinstance(value, str) and value.count('/') == 1, 'invalid_qualified_flag', repr(value))
    space, name = value.split('/')
    return identifier(space), identifier(name)


def scalar(value):
    return type(value) in (str, int, bool) or value is None


def exact_equal(left, right):
    return type(left) is type(right) and left == right


def _check_clause(clause):
    require(isinstance(clause, dict), 'object_required')
    op = choice(clause.get('op'), ('eq', 'one_of', 'range', 'present'))
    extra = {'eq': ('value',), 'one_of': ('values',), 'range': ('low', 'high'), 'present': ()}
    fields(clause, ('key', 'op', *extra[op]))
    identifier(clause['key'])
    if op == 'eq':
        require(scalar(clause['value']), 'predicate_scalar_required')
    elif op == 'one_of':
        values = clause['values']
        require(isinstance(values, list) and 1 <= len(values) <= 64 and all(map(scalar, values)),
                'invalid_predicate_list')
        require(len({encoded(x) for x in values}) == len(values), 'duplicate_predicate_value')
    elif op == 'range':
        low = integer(clause['low'], -10**12)
        integer(clause['high'], low)


def validate_flag(flag):
    fields(flag, ('safe', 'default', 'variants', 'epoch', 'prerequisites', 'rules'))
    variants = unique_ids(flag['variants'])
    require(1 <= len(variants) <= 32, 'invalid_variant_count')
    choice(flag['safe'], variants)
    choice(flag['default'], variants)
    integer(flag['epoch'], 1)
    deps = flag['prerequisites']
    require(isinstance(deps, dict) and len(deps) <= 64, 'invalid_prerequisites')
    for ref, required in deps.items():
        qualified(ref)
        identifier(required)
    rules = flag['rules']
    require(isinstance(rules, list) and len(rules) <= 64, 'invalid_rule_count')
    seen = set()
    for rule in rules:
        fields(rule, ('id', 'when', 'allocation'))
        key = identifier(rule['id'])
        require(key not in seen, 'duplicate_rule', key)
        seen.add(key)
        clauses = rule['when']
        require(isinstance(clauses, list) and len(clauses) <= 32, 'invalid_clause_count')
        for clause in clauses:
            _check_clause(clause)
        weight = rule['allocation']
        require(isinstance(weight, dict) and weight.keys() == set(variants), 'allocation_variant_mismatch')
        require(sum(integer(w, 0, BASIS) for w in weight.values()) == BASIS, 'allocation_total_mismatch')


def clause_match(clause, attrs):
    key, op = clause['key'], clause['op']
    if key not in attrs:
        return False
    value = attrs[key]
    if op == 'present':
        return True
    if op == 'eq':
        return exact_equal(value, clause['value'])
    if op == 'one_of':
        return any(exact_equal(value, option) for option in clause['values'])
    return type(value) is int and clause['low'] <= value <= clause['high']


def first_rule(spec, attrs):
    return next((rule for rule in spec['rules'] if all(clause_match(c, attrs) for c in rule['when'])), None)


def bucket(channel, flag, epoch, rule, subject):
    key = encoded([channel, flag, epoch, rule, subject]).encode('utf-8')
    return int.from_bytes(blake2b(key, digest_size=16, person=b'flag-assign-v1').digest(), 'big') % BASIS


def variant_at(weights, number):
    for variant, weight in sorted(weights.items()):
        if number < weight:
            return variant
        number -= weight
    raise AssertionError('validated positive total was required')
