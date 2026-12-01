"""Raw command storage and deterministic reconstruction of the SQLite model."""

import hashlib
import json
import math
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory


class RuleError(ValueError):
    def __init__(self, code, detail=''):
        super().__init__(detail or code)
        self.code = code


def require(ok, code, detail=''):
    if not ok:
        raise RuleError(code, detail)


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)


def _pairs(pairs):
    value = {}
    for key, item in pairs:
        require(key not in value, 'duplicate_json_key', key)
        value[key] = item
    return value


def _constant(value):
    raise RuleError('nonfinite_number', value)


def _float(value):
    result = float(value)
    require(math.isfinite(result), 'nonfinite_number', value)
    return result


def decoded(raw):
    try:
        return json.loads(raw, object_pairs_hook=_pairs, parse_constant=_constant, parse_float=_float)
    except json.JSONDecodeError as exc:
        raise RuleError('invalid_json', str(exc)) from exc


def fields(value, required, optional=()):
    require(isinstance(value, dict), 'object_required')
    missing = set(required) - value.keys()
    extra = value.keys() - set(required) - set(optional)
    require(not (missing or extra), 'wrong_fields', f'missing={sorted(missing)} extra={sorted(extra)}')
    return value


def identifier(value):
    require(isinstance(value, str) and 0 < len(value) <= 96 and value.isascii()
            and value[0].isalnum() and all(c.isalnum() or c in '_-.' for c in value),
            'invalid_identifier', repr(value))
    return value


def integer(value, low=0, high=10**12):
    require(type(value) is int and low <= value <= high, 'invalid_integer', repr(value))
    return value


def choice(value, choices):
    require(value in choices, 'invalid_choice', repr(value))
    return value


def one(db, query, params, code):
    result = db.execute(query, params).fetchone()
    require(result is not None, code)
    return result


def unique_ids(values):
    require(isinstance(values, list), 'list_required')
    result = [identifier(x) for x in values]
    require(len(set(result)) == len(result), 'duplicate_identifier')
    return result


class Journal:
    def __init__(self, db_path, schemas, handlers):
        self.schemas = tuple(schemas)
        self.handlers = handlers
        self.db = sqlite3.connect(db_path, isolation_level=None, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA foreign_keys = ON')
        try:
            self.db.executescript('BEGIN IMMEDIATE;'
                'CREATE TABLE IF NOT EXISTS command_log ('
                'seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, raw TEXT NOT NULL, '
                'canonical TEXT NOT NULL, result TEXT NOT NULL);'
                + '\n'.join(self.schemas) + 'COMMIT;')
        except BaseException:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    def apply(self, command, *, crash=False):
        return self.apply_raw(encoded(command), crash=crash)

    def apply_raw(self, raw, *, allowed=None, crash=False):
        record = fields(decoded(raw), ('id', 'op', 'args'))
        key = identifier(record['id'])
        op = record['op']
        require(isinstance(op, str) and op in self.handlers, 'unknown_operation', repr(op))
        require(allowed is None or op in allowed, 'wrong_subsystem', op)
        canonical = encoded(record)
        self.db.execute('BEGIN IMMEDIATE')
        try:
            old = self.db.execute('SELECT canonical,result FROM command_log WHERE id=?', (key,)).fetchone()
            if old is not None:
                require(old['canonical'] == canonical, 'command_identity_conflict', key)
                self.db.commit()
                stored = decoded(old['result'])
                restore = getattr(self.handlers[op], 'restore_result', None)
                return stored if restore is None else restore(self.db, record['args'], stored)
            self.db.execute('SAVEPOINT business')
            try:
                value = self.handlers[op](self.db, key, record['args'])
                result = {'id': key, **value}
            except RuleError as exc:
                self.db.execute('ROLLBACK TO business')
                result = {'id': key, 'status': 'rejected', 'code': exc.code, 'detail': str(exc)}
            self.db.execute('RELEASE business')
            if crash:
                raise RuntimeError('simulated interruption before the command commits')
            persist = getattr(self.handlers[op], 'persist_result', None)
            stored = result if persist is None else persist(self.db, record['args'], result)
            self.db.execute('INSERT INTO command_log(id,raw,canonical,result) VALUES (?,?,?,?)',
                            (key, raw, canonical, encoded(stored)))
            self.db.commit()
            return result
        except BaseException:
            self.db.rollback()
            raise

    def load(self, path, allowed=None):
        with Path(path).open(encoding='utf-8', newline='') as source:
            return [self.apply_raw(line, allowed=allowed) for line in source if line.strip()]

    def snapshot(self):
        tables = self.db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        state = {}
        for (table,) in tables:
            quoted = '"' + table.replace('"', '""') + '"'
            if table == 'command_log':
                state[table] = [dict(row) for row in self.db.execute('SELECT * FROM command_log ORDER BY seq')]
            else:
                state[table] = sorted((dict(row) for row in self.db.execute(f'SELECT * FROM {quoted}')),
                                      key=encoded)
        return state

    def read_state(self):
        self.db.execute('BEGIN')
        try:
            return self.snapshot()
        finally:
            self.db.rollback()

    def audit(self):
        before = self.read_state()
        log = before['command_log']
        with TemporaryDirectory(prefix='raw-replay-') as temp:
            fresh_path = Path(temp) / 'rebuilt.sqlite'
            assert not fresh_path.exists()
            with closing(Journal(fresh_path, self.schemas, self.handlers)) as rebuilt:
                for row in log:
                    rebuilt.apply_raw(row['raw'])
                after = rebuilt.read_state()
        changed = [key for key in sorted(before.keys() | after.keys()) if before.get(key) != after.get(key)]
        return {'verified': not changed, 'commands': len(log),
                'rejected': sum(decoded(row['result'])['status'] == 'rejected' for row in log),
                'tables': len(before), 'changed': changed,
                'raw_sha256': hashlib.sha256(''.join(row['raw'] for row in log).encode('utf-8')).hexdigest()}
