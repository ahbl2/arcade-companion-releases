"""Development VM document queue and fixture-only acquisition runner."""
import fcntl
import hashlib
import io
import json
import os
import secrets
import sqlite3
import stat
import tempfile
import time
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import BinaryIO, ContextManager, Protocol

from document_providers import ProviderRegistry
from manual_acquisition import Destination, plan_acquisition
from persistent_state import QUEUE, QUEUE_MARKER, QUEUE_PENDING, QUEUE_TOKEN_BYTES
from shared_media import LIMITS, valid_content

CHUNK = 65_536
RATE = 2_000_000
MAX_ATTEMPTS = 3
MAX_EVIDENCE_AGE = 5
MAX_PDF = LIMITS['nativeManual']


@dataclass(frozen=True)
class Candidate:
    key: str
    source: str
    edition: str
    rights: str
    readability: str
    language: str
    kind: str
    exact_match: bool
    storage_authorized: bool
    display_authorized: bool
    readable: bool
    limit: int
    edition_evidence: str
    storage_rights_evidence: str
    display_rights_evidence: str

    def approved(self):
        return (self.exact_match is True and self.storage_authorized is True
                and self.display_authorized is True and self.readable is True
                and type(self.limit) is int and 0 < self.limit <= MAX_PDF
                and all(isinstance(value, str) and value.strip() for value in
                        (self.key, self.source, self.edition, self.rights, self.readability,
                         self.edition_evidence, self.storage_rights_evidence,
                         self.display_rights_evidence))
                and isinstance(self.language, str) and bool(self.language.strip())
                and self.kind in ('gameplay-manual', 'instruction-card'))


class Provider(Protocol):
    def discover(self, game_id: str, evidence: dict) -> list[Candidate]: ...
    def open(self, candidate: Candidate) -> ContextManager[BinaryIO]: ...


class FixtureProvider:
    """In-memory supplied evidence and payloads. No network or path inputs."""
    def __init__(self, matches, payloads):
        self.matches = matches
        self.payloads = payloads

    def discover(self, game_id, evidence):
        return self.matches.get(game_id, [])

    @contextmanager
    def open(self, candidate):
        with io.BytesIO(self.payloads[candidate.key]) as stream:
            yield stream


@dataclass(frozen=True)
class Evidence:
    destination: Destination
    observed_at: float
    idle: bool
    authorized: bool


class Paused(ValueError):
    pass


class Rejected(ValueError):
    pass


JOBS_SCHEMA = """CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, evidence TEXT NOT NULL,
    status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
    ready_at REAL NOT NULL DEFAULT 0, result TEXT NOT NULL DEFAULT '{}',
    provider_id TEXT
)"""


class DocumentQueue:
    def __init__(self, path, *, state=None):
        self.path = Path(path)
        self.state = state
        self.trusted = state is not None and state.trusted
        self.providers = ProviderRegistry(self)

    @staticmethod
    def require_trusted_schema(db, token):
        for table, columns in (
            ('trusted_queue', {'token'}),
            ('jobs', {'id', 'fingerprint', 'evidence', 'status', 'attempts',
                      'ready_at', 'result', 'provider_id'}),
            ('providers', {'id', 'config'}),
            ('provider_migrations', {'version'}),
        ):
            kind = db.execute('SELECT type FROM sqlite_master WHERE name = ?', (table,)).fetchone()
            if kind != ('table',) or {row[1] for row in db.execute(f'PRAGMA table_info({table})')} != columns:
                raise ValueError('Trusted-share SQLite schema is missing or invalid; restore the saved state')
        if (db.execute('SELECT token FROM trusted_queue').fetchall() != [(token,)]
                or db.execute('SELECT version FROM provider_migrations ORDER BY version').fetchall()
                != [(1,), (2,), (3,)]):
            raise ValueError('Trusted-share SQLite initialization evidence is invalid; restore the saved state')

    @contextmanager
    def trusted_connection(self, *, create, nonblocking=False):
        state = self.state
        with state.lock(QUEUE + '.db-lock', nonblocking=nonblocking):
            state.check_queue()
            exists = state.exists(QUEUE)
            established = state.exists(QUEUE_MARKER)
            pending = state.exists(QUEUE_PENDING)
            if not exists and established:
                raise ValueError('Trusted-share queue database is missing; restore the saved state')
            if not exists and not create:
                yield None
                return
            if established:
                token = state.read(QUEUE_MARKER, QUEUE_TOKEN_BYTES)
            elif pending:
                token = state.read(QUEUE_PENDING, QUEUE_TOKEN_BYTES)
            else:
                if exists:
                    raise ValueError('Trusted-share SQLite initialization evidence is missing; restore the saved state')
                token = secrets.token_bytes(QUEUE_TOKEN_BYTES)
                state.publish(QUEUE_PENDING, token)

            state.check_directory()
            # Hold the creation descriptor through close, or pin the existing inode
            # with O_PATH so the checks do not interfere with SQLite's POSIX locks.
            flags = os.O_PATH if exists else os.O_RDWR | os.O_CREAT | os.O_EXCL
            pinned = state.open_file(QUEUE, flags)
            try:
                if not exists:
                    os.fsync(state.fd)
                state.check_database(pinned)
                uri = self.path.as_uri() + '?mode=rw'
                with closing(sqlite3.connect(uri, uri=True, timeout=0 if nonblocking else 5)) as db:
                    resolved = db.execute('PRAGMA database_list').fetchone()[2]
                    state.check_database(pinned, resolved)
                    db.execute('PRAGMA trusted_schema=OFF')
                    if db.execute('PRAGMA journal_mode').fetchone()[0] != 'delete':
                        raise ValueError('Trusted-share state requires SQLite DELETE journal mode')
                    db.execute('PRAGMA synchronous=EXTRA')
                    if not established and os.fstat(pinned).st_size == 0:
                        # SQLite has recovered any hot rollback journal by this point.
                        with db:
                            state.check_database(pinned, resolved)
                            db.execute('BEGIN IMMEDIATE')
                            db.execute(JOBS_SCHEMA)
                            self.providers.seed(db)
                            db.execute('CREATE TABLE trusted_queue (token BLOB NOT NULL)')
                            db.execute('INSERT INTO trusted_queue VALUES (?)', (token,))
                            state.check_database(pinned, resolved)
                    state.check_database(pinned, resolved)
                    self.require_trusted_schema(db, token)
                    if not established:
                        state.publish(QUEUE_MARKER, token)
                    if pending or not established:
                        os.unlink(QUEUE_PENDING, dir_fd=state.fd)
                        os.fsync(state.fd)
                    state.check_database(pinned, resolved)
                    with db:
                        yield db
                        state.check_database(pinned, resolved)
                    state.check_database(pinned, resolved)
                state.check_database(pinned, resolved)
            finally:
                os.close(pinned)

    def verify_state(self):
        if self.trusted:
            with self.trusted_connection(create=False) as db:
                if db is not None and db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                    raise ValueError('Trusted-share SQLite integrity check failed; restore the saved state')

    @contextmanager
    def connection(self, *, nonblocking=False):
        if self.trusted:
            with self.trusted_connection(create=True, nonblocking=nonblocking) as db:
                yield db
            return
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        with closing(sqlite3.connect(self.path, timeout=0 if nonblocking else 5)) as db, db:
            yield db

    @contextmanager
    def database(self, *, nonblocking=False):
        with self.connection(nonblocking=nonblocking) as db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN IMMEDIATE')
            if not self.trusted:
                db.execute(JOBS_SCHEMA)
                if 'provider_id' not in {column['name'] for column in db.execute('PRAGMA table_info(jobs)')}:
                    db.execute('ALTER TABLE jobs ADD COLUMN provider_id TEXT')
            yield db

    @contextmanager
    def exclusive(self):
        if self.trusted:
            with self.state.lock(QUEUE + '.lock', nonblocking=True):
                yield
            return
        with self.path.with_suffix(self.path.suffix + '.lock').open('ab') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def sync(self, catalog, documents):
        """Reconcile only explicit pinned exports, ignoring user and display churn."""
        if not getattr(catalog, 'native', None):
            raise ValueError('A pinned native catalog is required')
        with self.exclusive(), self.database() as db:
            self.providers.initialize(db)
            old = {row['id']: row for row in db.execute('SELECT * FROM jobs')}
            for game_id, game in catalog.games.items():
                native = documents.inventory[game_id]['nativeManual']
                evidence = {key: game.get(key) for key in ('title', 'system', 'year', 'publisher')}
                evidence['nativeIdentity'] = catalog.targets[game_id]
                evidence['nativeManual'] = {key: value for key, value in native.items()
                                            if key != 'gamelistSha256'}
                raw = json.dumps(evidence, sort_keys=True)
                fingerprint = hashlib.sha256(raw.encode()).hexdigest()
                previous = old.pop(game_id, None)
                if native['status'] == 'available':
                    status, result = 'reused-native', {'approval': native['approval']}
                elif native['status'] != 'no-reference':
                    status, result = 'review', {'reason': native['status']}
                else:
                    status, result = 'queued', {}
                if previous is None or previous['fingerprint'] != fingerprint:
                    db.execute('''INSERT OR REPLACE INTO jobs (id, fingerprint, evidence, status, result)
                                   VALUES (?, ?, ?, ?, ?)''',
                               (game_id, fingerprint, raw, status, json.dumps(result)))
            db.executemany('DELETE FROM jobs WHERE id = ?', ((game_id,) for game_id in old))

    def reconcile_installed_manual(self, catalog, game_id, target, result, check):
        """Record a live inventory outcome without deriving coverage from the catalog cache."""
        game = catalog.games[game_id]
        evidence = {key: game.get(key) for key in ('title', 'system', 'year', 'publisher')}
        status = 'queued' if result == 'missing' else 'review'
        evidence.update(nativeIdentity=target, installed=True,
                        nativeManual={'status': 'no-reference' if result == 'missing' else result})
        raw = json.dumps(evidence, sort_keys=True)
        fingerprint = hashlib.sha256(raw.encode()).hexdigest()
        with self.exclusive(), self.database(nonblocking=True) as db:
            check()
            db.execute("""INSERT INTO jobs (id, fingerprint, evidence, status, result)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET fingerprint=excluded.fingerprint,
                    evidence=excluded.evidence, status=excluded.status, result=excluded.result,
                    attempts=0
                WHERE jobs.fingerprint != excluded.fingerprint""",
                       (game_id, fingerprint, raw, status,
                        json.dumps({} if result == 'missing' else {'reason': result})))
            check()
        return fingerprint

    def status(self):
        query = 'SELECT id, fingerprint, status, attempts, ready_at, result FROM jobs ORDER BY id'
        connection = self.trusted_connection(create=False) if self.trusted else self.database()
        with connection as db:
            if db is None:
                return {'counts': {}, 'jobs': []}
            db.row_factory = sqlite3.Row
            rows = [dict(row) for row in db.execute(query)]
        for row in rows:
            row['result'] = json.loads(row['result'])
        return {'counts': dict(Counter(row['status'] for row in rows)), 'jobs': rows}

    def review_archive_search(self, game_id, provider_id, request_url, path, pin):
        """Inspect pinned metadata search results against current queued game evidence."""
        from archive_discovery import MAX_RESPONSE_BYTES, build_request, parse_response
        from provider_replay import pinned_bytes

        with self.exclusive(), self.database() as db:
            self.providers.initialize(db)
            row = db.execute('SELECT fingerprint, evidence, status FROM jobs WHERE id = ?',
                             (game_id,)).fetchone()
            if row is None:
                raise ValueError('Game is absent from the reconciled queue')
            evidence = json.loads(row['evidence'])
            native = evidence.get('nativeManual') if isinstance(evidence, dict) else None
            if (row['status'] != 'queued' or not isinstance(native, dict)
                    or native.get('status') != 'no-reference'):
                raise ValueError('Native-first queue state is not eligible for external discovery')
            provider = next((record for record in self.providers.records(db)
                             if record['id'] == provider_id), None)
            expected_url = build_request(provider, evidence.get('title'), evidence.get('system'))
            if request_url != expected_url:
                raise ValueError('Captured request does not match the current game query')
            raw = pinned_bytes(path, pin, MAX_RESPONSE_BYTES)
            report = parse_response(raw, provider_id=provider_id, game_id=game_id)
            return {
                **report,
                'gameId': game_id,
                'providerId': provider_id,
                'gameTitle': evidence['title'],
                'system': evidence['system'],
                'queueFingerprint': row['fingerprint'],
                'captureSha256': pin,
                'captureIntegrityVerified': True,
                'requestUrl': expected_url,
                'requestTemplateMatched': True,
                'captureProvenanceVerified': False,
                'queryExecutionVerified': False,
                'retrievalEnabled': False,
            }

    def review_archive(self, game_id, provider_id, path, pin):
        """Inspect a bound recording without changing candidate or acquisition state."""
        from archive_provider import replay

        with self.exclusive(), self.database() as db:
            self.providers.initialize(db)
            row = db.execute('SELECT fingerprint, evidence FROM jobs WHERE id = ?', (game_id,)).fetchone()
            if row is None:
                raise ValueError('Game is absent from the reconciled queue')
            provider = next((record for record in self.providers.records(db)
                             if record['id'] == provider_id), None)
            return replay(path, pin, provider, game_id, row['fingerprint'],
                          json.loads(row['evidence'])['system'])

    def run_archive_discovery(self, game_id, observe, native_gap, *, now=time.time,
                              idle_seconds=300, fetch=None, admission=None):
        """Process one exact queued game with independent activity and inventory inputs.

        native_gap must revalidate a fresh complete manual inventory against the
        exact target and queue fingerprint. Unknown coverage withholds network work.
        """
        from archive_discovery import fetch_metadata, parse_response
        from maintenance_admission import maintenance_reason

        generation = None
        fetch = fetch or fetch_metadata

        def check():
            if admission is not None:
                admission()
            observed = observe()
            reason = maintenance_reason(observed, now=now(), idle_seconds=idle_seconds,
                                        expected_generation=generation)
            if reason:
                raise Paused(reason)
            return observed.generation

        with self.exclusive():
            try:
                generation = check()
            except Paused as error:
                return str(error)
            with self.database(nonblocking=admission is not None) as db:
                self.providers.initialize(db)
                row = db.execute('SELECT * FROM jobs WHERE id = ?', (game_id,)).fetchone()
                if row is None or row['status'] not in ('queued', 'archive-retry', 'archive-running'):
                    return 'unavailable'
                if row['attempts'] >= MAX_ATTEMPTS or row['ready_at'] > now():
                    return 'retry-later'
                evidence = json.loads(row['evidence'])
                target = evidence.get('nativeIdentity')
                if (evidence.get('nativeManual', {}).get('status') != 'no-reference'
                        or native_gap(game_id, target, row['fingerprint']) is not True):
                    return 'native-coverage-unavailable'
                check()
                system = evidence['system']
                provider = next((item for item in self.providers.records(db)
                                 if item['enabled'] and item['adapter'] == 'archive-api'
                                 and item['capability'] == 'manual'
                                 and item['access_status'] == 'api_metadata_only'
                                 and (not item['systems'] or system in item['systems'])), None)
                if provider is None or type(provider['rate_limit']) is not int:
                    return 'provider-unavailable'
                # Serialize against another queued game and persist spacing across restarts.
                if db.execute('SELECT 1 FROM jobs WHERE provider_id = ? AND ready_at > ? LIMIT 1',
                              (provider['id'], now())).fetchone():
                    return 'retry-later'
                interval = 60
                attempts = row['attempts'] + 1
                ready = now() + interval
                db.execute("""UPDATE jobs SET status = 'archive-running', attempts = ?, ready_at = ?,
                    provider_id = ? WHERE id = ?""", (attempts, ready, provider['id'], game_id))
            try:
                check()
                raw = fetch(provider, evidence['title'], system, check)
                report = parse_response(raw, provider_id=provider['id'], game_id=game_id)
                if native_gap(game_id, target, row['fingerprint']) is not True:
                    raise Paused('native-coverage-unavailable')
                check()
                result = {'candidates': report['candidates'], 'rightsVerified': False,
                          'retrievalEnabled': False}
                status = 'archive-review' if report['candidates'] else 'archive-no-results'
            except Paused as error:
                attempts -= 1
                status, result = 'archive-retry', {'reason': str(error)}
            except (OSError, ValueError, RecursionError):
                status = 'archive-failed' if attempts >= MAX_ATTEMPTS else 'archive-retry'
                result = {'reason': 'Archive metadata request failed'}
                ready = max(ready, now() + 60 * 2 ** (attempts - 1))
            with self.database(nonblocking=admission is not None) as db:
                if status in ('archive-review', 'archive-no-results'):
                    try:
                        check()
                    except Paused as error:
                        attempts -= 1
                        status, result = 'archive-retry', {'reason': str(error)}
                db.execute("""UPDATE jobs SET status = ?, result = ?, ready_at = ?, attempts = ?
                    WHERE id = ? AND fingerprint = ?""",
                           (status, json.dumps(result), ready, attempts, game_id, row['fingerprint']))
            return status

    def run_fixture(self, adapters, store, observe, *, now=time.time,
                    monotonic=time.monotonic, sleep=time.sleep):
        """Explicitly run one job. The store exists only for a local fixture lifetime."""
        if self.trusted:
            raise ValueError('Acquisition is disabled in trusted-share mode')
        if (type(adapters) is not dict or any(type(adapter) is not FixtureProvider
                                              for adapter in adapters.values())
                or type(store) is not FixtureStore):
            raise ValueError('Only local fixture acquisition is enabled')
        with self.exclusive(), store.exclusive():
            with self.database() as db:
                self.providers.initialize(db)
                providers = [record for record in self.providers.records(db)
                             if record['id'] in adapters and record['enabled']
                             and record['adapter'] == 'fixture' and record['capability'] == 'manual']
                # A crash consumes the attempt committed before provider access.
                db.execute("""UPDATE jobs SET status = CASE WHEN attempts >= ? THEN 'failed'
                    ELSE 'retry' END, ready_at = ?, result = ? WHERE status = 'running'""",
                           (MAX_ATTEMPTS, now() + 60, json.dumps({'reason': 'Interrupted attempt'})))
                for row in db.execute("""SELECT * FROM jobs
                    WHERE status IN ('queued', 'retry', 'paused', 'provider-unavailable')
                    AND ready_at <= ? ORDER BY ready_at, id""", (now(),)):
                    evidence = json.loads(row['evidence'])
                    if evidence.get('installed') is True:
                        continue
                    system = evidence['system']
                    eligible = [record for record in providers
                                if not record['systems'] or system in record['systems']]
                    if row['provider_id'] and row['status'] in ('retry', 'paused', 'provider-unavailable'):
                        eligible = [record for record in eligible if record['id'] == row['provider_id']]
                    if eligible:
                        break
                    if row['status'] != 'provider-unavailable':
                        db.execute("""UPDATE jobs SET status = 'provider-unavailable',
                            result = ? WHERE id = ?""",
                                   (json.dumps({'reason': 'No eligible configured fixture provider'}), row['id']))
                else:
                    return None
                attempts = row['attempts'] + 1
                native_hashes = {}
                for entry in db.execute("SELECT id, result FROM jobs WHERE status = 'reused-native' ORDER BY id"):
                    digest = json.loads(entry['result'])['approval']['sha256']
                    native_hashes.setdefault(digest, entry['id'])
            delay = 0
            try:
                # Registry order is ascending priority. Only missing permits fallback;
                # success, review, pauses and errors stop this provider pass.
                for record in eligible:
                    with self.database() as db:
                        db.execute("""UPDATE jobs SET status = 'running', attempts = ?, provider_id = ?
                            WHERE id = ?""", (attempts, record['id'], row['id']))
                    status, result = process(row, adapters[record['id']], store, observe, native_hashes,
                                             now, monotonic, sleep, record['language'])
                    if status != 'missing':
                        break
            except Paused as error:
                status, result, delay = 'paused', {'reason': str(error)}, 60
                attempts -= 1
            except Rejected as error:
                status, result = 'review', {'reason': str(error)}
            except (OSError, KeyError) as error:
                status = 'failed' if attempts >= MAX_ATTEMPTS else 'retry'
                result = {'reason': type(error).__name__}
                delay = 60 * 2 ** (attempts - 1) if status == 'retry' else 0
            result['provider'] = {key: record[key] for key in ('id', 'name', 'url', 'adapter')}
            with self.database() as db:
                db.execute('UPDATE jobs SET status = ?, result = ?, attempts = ?, ready_at = ? WHERE id = ?',
                           (status, json.dumps(result), attempts, now() + delay if delay else 0, row['id']))
            return row['id'], status


class FixtureStore:
    """Private local destination. No configurable path or existing mount can be opened."""
    @staticmethod
    @contextmanager
    def create():
        with tempfile.TemporaryDirectory(prefix='arcade-document-fixture-') as directory:
            store = FixtureStore()
            store.path = Path(directory)
            store.fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            info = os.fstat(store.fd)
            store.identity = f'fixture:{info.st_dev}:{info.st_ino}:{secrets.token_hex(16)}'
            try:
                yield store
            finally:
                os.close(store.fd)

    @contextmanager
    def exclusive(self):
        # Each independent open gets its own lock, including within one process.
        fd = os.open('.', os.O_RDONLY | os.O_DIRECTORY, dir_fd=self.fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)

    def reserve(self, observe, now, remaining, candidate):
        try:
            evidence = observe(candidate)
            if evidence is None or not 0 <= now() - evidence.observed_at <= MAX_EVIDENCE_AGE:
                raise ValueError('Fresh idle and authorization evidence required')
            opened = os.fstat(self.fd)
            visible = self.path.lstat()
            if (opened.st_dev, opened.st_ino) != (visible.st_dev, visible.st_ino):
                raise ValueError('Fixture destination identity changed')
            total = 0
            with os.scandir(self.fd) as entries:
                for entry in entries:
                    info = entry.stat(follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode):
                        raise ValueError('Fixture inventory contains an unsupported entry')
                    # Count a crash between link and unlink conservatively.
                    total += info.st_size
            destination = evidence.destination
            if destination is None:
                raise ValueError('Approved native destination is not mounted')
            # Fixture evidence describes capacity and inventory outside this directory.
            destination = replace(destination, aggregate_bytes=destination.aggregate_bytes + total,
                                  available_bytes=destination.available_bytes - total)
            plan_acquisition(destination, expected_identity=self.identity,
                             idle_confirmed=evidence.idle, authorized=evidence.authorized,
                             partial_limit=remaining, checking_existing=True)
        except (ValueError, OSError) as error:
            raise Paused(str(error)) from error


def process(row, provider, store, observe, native_hashes, now, monotonic, sleep, language):
    candidates = provider.discover(row['id'], json.loads(row['evidence']))
    if language:
        candidates = [candidate for candidate in candidates if isinstance(candidate.language, str)
                      and (candidate.language.casefold() == language.casefold()
                           or candidate.language.casefold().startswith(language.casefold() + '-'))]
    approved = [candidate for candidate in candidates if candidate.approved()]
    if not approved:
        if candidates:
            return 'review', {'reason': 'Unverified match, rights, readability or document kind',
                              'candidates': [asdict(candidate) for candidate in candidates]}
        return 'missing', {'reason': 'Provider returned no matches'}

    def priority(candidate):
        language = candidate.language.casefold()
        return (candidate.kind != 'gameplay-manual',
                language not in ('en', 'english') and not language.startswith('en-'))

    best = min(map(priority, approved))
    matches = [candidate for candidate in approved if priority(candidate) == best]
    if len(matches) != 1:
        return 'review', {'reason': 'Multiple equally preferred matches',
                          'candidates': [asdict(candidate) for candidate in matches]}
    candidate = matches[0]
    store.reserve(observe, now, candidate.limit, candidate)
    return transfer(candidate, provider, store, observe, native_hashes, now, monotonic, sleep)


def transfer(candidate, provider, store, observe, native_hashes, now, monotonic, sleep):
    partial = '.partial-' + secrets.token_hex(16)
    fd = os.open(partial, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o600, dir_fd=store.fd)
    partial_info = os.fstat(fd)
    total = 0
    hasher = hashlib.sha256()
    try:
        with os.fdopen(fd, 'w+b', buffering=0) as output:
            with provider.open(candidate) as source:
                while True:
                    remaining = candidate.limit - total
                    store.reserve(observe, now, remaining, candidate)
                    started = monotonic()
                    chunk = source.read(min(CHUNK, remaining + 1))
                    if not chunk:
                        break
                    if len(chunk) > min(CHUNK, remaining):
                        raise Rejected('PDF exceeds the reserved staging bound')
                    sleep(max(0, len(chunk) / RATE - (monotonic() - started)))
                    store.reserve(observe, now, remaining, candidate)
                    if output.write(chunk) != len(chunk):
                        raise OSError('Incomplete fixture write')
                    total += len(chunk)
                    hasher.update(chunk)
            output.seek(0)
            if not valid_content('nativeManual', 'application/pdf', output):
                raise Rejected('Invalid PDF header or EOF marker')
            sha256 = hasher.hexdigest()
            result = {'candidate': asdict(candidate), 'sha256': sha256, 'bytes': total}
            os.fsync(output.fileno())
            store.reserve(observe, now, 0, candidate)
            if sha256 in native_hashes:
                return 'reused-content', {**result, 'nativeGameId': native_hashes[sha256]}
            info = os.stat(partial, dir_fd=store.fd, follow_symlinks=False)
            if (info.st_dev, info.st_ino, info.st_size) != (
                    partial_info.st_dev, partial_info.st_ino, total):
                raise Rejected('Fixture partial changed before publication')
            name = sha256 + '.pdf'
            try:
                os.link(partial, name, src_dir_fd=store.fd, dst_dir_fd=store.fd, follow_symlinks=False)
            except FileExistsError:
                existing = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=store.fd)
                with os.fdopen(existing, 'rb') as stream:
                    info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_size != total:
                        raise Rejected('Existing fixture content conflicts with the digest')
                    verify = hashlib.sha256()
                    while chunk := stream.read(CHUNK):
                        store.reserve(observe, now, 0, candidate)
                        verify.update(chunk)
                    if verify.hexdigest() != sha256:
                        raise Rejected('Existing fixture content conflicts with the digest')
                return 'reused-content', result
            os.fsync(store.fd)
            return 'fixture-published', result
    finally:
        try:
            info = os.stat(partial, dir_fd=store.fd, follow_symlinks=False)
        except FileNotFoundError:
            info = None
        if info is not None and (info.st_dev, info.st_ino) == (partial_info.st_dev, partial_info.st_ino):
            os.unlink(partial, dir_fd=store.fd)
            os.fsync(store.fd)
