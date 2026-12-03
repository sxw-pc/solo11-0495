"""SQLite migrations, command journal and time-indexed entity revisions."""
import json
import sqlite3
from datetime import datetime, timezone


class InputError(ValueError):
    pass


class Reject(Exception):
    def __init__(self, code, message, **details):
        self.result = {'code': code, 'message': message, **details}


def require(condition, code, message, **details):
    if not condition:
        raise Reject(code, message, **details)


def time(value):
    try:
        dt = datetime.fromisoformat(value)
        if dt.utcoffset() is not None:
            return dt.astimezone(timezone.utc).isoformat(timespec='microseconds')
    except (ValueError, TypeError, OverflowError):
        pass
    raise InputError('时间必须为含偏移量的 ISO 8601 日期时间')


def now():
    return time(datetime.now(timezone.utc).isoformat())


def dump(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)


def normalize(value, key=''):
    if isinstance(value, dict):
        return {k: normalize(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [normalize(v) for v in value]
    if key in {'at', 'captured', 'start', 'end'}:
        return time(value)
    return value


MIGRATIONS = (
    '''CREATE TABLE requests (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,
        known TEXT NOT NULL, command TEXT NOT NULL, payload TEXT NOT NULL,
        result TEXT
    )''',
    '''CREATE TABLE revisions (
        ordinal INTEGER PRIMARY KEY, seq INTEGER NOT NULL REFERENCES requests(seq),
        kind TEXT NOT NULL, entity TEXT NOT NULL, at TEXT NOT NULL,
        body TEXT NOT NULL
    );
    CREATE INDEX revision_lookup ON revisions(kind, entity, at, seq);
    CREATE INDEX requests_known ON requests(known, seq)''',
)


class Store:
    def __init__(self, path, clock=now, before_commit=None):
        self.db = sqlite3.connect(path, isolation_level=None, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.clock = clock
        self.before_commit = before_commit
        try:
            self.db.execute('PRAGMA foreign_keys=ON')
            self.db.execute('PRAGMA journal_mode=WAL')
        except BaseException:
            self.db.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.db.close()

    def migrate(self):
        self.db.execute('BEGIN IMMEDIATE')
        try:
            version = self.db.execute('PRAGMA user_version').fetchone()[0]
            if version > len(MIGRATIONS):
                raise sqlite3.DatabaseError('数据库模式版本过新')
            for index, script in enumerate(MIGRATIONS[version:], version + 1):
                for statement in script.split(';'):
                    self.db.execute(statement)
                self.db.execute(f'PRAGMA user_version={index}')
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def command(self, request, command, payload, handler):
        if not isinstance(request, str) or not request.strip():
            raise InputError('请求 ID 不能为空')
        payload = normalize(payload)
        serialized = dump(payload)
        self.db.execute('BEGIN IMMEDIATE')
        try:
            prior = self.db.execute('SELECT * FROM requests WHERE id=?', (request,)).fetchone()
            if prior:
                self.db.rollback()
                if (prior['command'], prior['payload']) != (command, serialized):
                    return {'code': 'REQUEST_CONFLICT', 'message': '请求 ID 已绑定其他操作',
                            'id': request, 'before': None, 'after': None, 'evidence': []}
                return json.loads(prior['result'])
            known = time(self.clock())
            last_known = self.db.execute('SELECT max(known) FROM requests').fetchone()[0]
            if last_known is not None:
                known = max(known, last_known)
            seq = self.db.execute('INSERT INTO requests(id,known,command,payload) VALUES (?,?,?,?)',
                                  (request, known, command, serialized)).lastrowid
            context = View(self, seq=seq, request=request, known=known)
            self.db.execute('SAVEPOINT business')
            try:
                result = {'code': 'OK', 'message': '操作已记录', **handler(context, payload)}
            except Reject as error:
                self.db.execute('ROLLBACK TO business')
                result = error.result
            self.db.execute('RELEASE business')
            result = {'id': request, 'before': None, 'after': None, 'evidence': [],
                      **result, 'request': request, 'seq': seq, 'known_at': known}
            self.db.execute('UPDATE requests SET result=? WHERE seq=?', (dump(result), seq))
            if self.before_commit:
                self.before_commit()
            self.db.commit()
            return result
        except BaseException:
            self.db.rollback()
            raise


class View:
    def __init__(self, store, seq=None, request=None, known=None, cutoff=None, rows=None):
        self.store = store
        self.seq = seq
        self.request = request
        self.known = known
        self.cutoff = cutoff
        # Evidence snapshots retain the exact input rows read for a decision, so
        # the same judgement can be replayed without re-reading history.
        self.input_rows = rows
        self.rows_read = 0
        self.reads = {}

    def rows(self, kind, entity=None, at=None):
        if self.input_rows is not None:
            available = [row for row in self.input_rows.get(kind, []) if at is None or row['at'] <= at]
            self.rows_read += len(available)
            if entity is not None:
                available = [row for row in available if row['id'] == entity]
            return available
        where = ['v.kind=?']
        args = [kind]
        for column, op, value in [('v.entity', '=', entity), ('v.at', '<=', at),
                                  ('r.known', '<=', self.known), ('v.seq', '<=', self.cutoff)]:
            if value is not None:
                where.append(column + op + '?')
                args.append(value)
        query = ('SELECT v.*, r.known FROM revisions v JOIN requests r USING(seq) WHERE '
                 + ' AND '.join(where) + ' ORDER BY v.at,v.seq,v.ordinal')
        rows = [{**json.loads(row['body']), 'id': row['entity'], 'at': row['at'], 'seq': row['seq'],
                 'known_at': row['known']} for row in self.store.db.execute(query, args)]
        self.rows_read += len(rows)
        self.reads.setdefault(kind, []).extend(rows)
        return rows

    def all(self, kind, at=None):
        return {row['id']: row for row in self.rows(kind, at=at)}

    def get(self, kind, entity, at=None, required=True):
        rows = self.rows(kind, entity, at)
        if rows:
            return rows[-1]
        if required:
            raise Reject('NOT_REGISTERED', f'未登记 {kind}：{entity}', id=entity)
        return None

    def snapshot(self):
        result = {}
        for kind in ('rules', 'baseline', 'reading', 'validity', 'repair', 'support'):
            seen = set()
            rows = []
            for row in self.reads.get(kind, []):
                key = dump(row)
                if key not in seen:
                    seen.add(key)
                    rows.append(dict(row))
            result[kind] = rows
        return result

    @classmethod
    def from_evidence(cls, store, evidence, known=None):
        return cls(store, known=known, rows=evidence)

    # An evidence snapshot may only be replayed, never extended: writes made
    # against it would otherwise be attributed to the historical request.
    def put(self, kind, entity, at, body):
        require(self.input_rows is None, 'EVIDENCE_READONLY', '证据快照只能重放判定')
        body = {k: v for k, v in body.items() if k not in ('id', 'at', 'seq', 'known_at')}
        self.store.db.execute('INSERT INTO revisions(seq,kind,entity,at,body) VALUES (?,?,?,?,?)',
                              (self.seq, kind, entity, at, dump(body)))
        return {'id': entity, 'at': at, 'seq': self.seq, 'known_at': self.known, **body}

    def new(self, kind, entity, at, body):
        require(self.input_rows is None, 'EVIDENCE_READONLY', '证据快照只能重放判定')
        require(self.get(kind, entity, required=False) is None, 'DUPLICATE', f'编号已使用：{entity}')
        return self.put(kind, entity, at, body)
