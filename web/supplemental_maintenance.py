"""Single-flight, durable fixture orchestration. HTTP has status/settings only."""
import hashlib
import json
import re
import time
from dataclasses import asdict, dataclass
from datetime import datetime

from maintenance_admission import maintenance_reason
from native_documents import native_generation
from native_inventory import FixtureInventory
from shared_media import signature

UNIT_SECONDS = 2
MAX_PROVIDER_BINDINGS = 16
MAX_NATIVE_RECEIPTS = 16
FIXTURE_ADAPTER = 'fixture'


class Pause(Exception):
    pass


@dataclass(frozen=True)
class Settings:
    enabled: bool = False
    idle_seconds: int = 300
    window_start: str = ''
    window_end: str = ''
    transfer_bytes: int = 65_536

    @classmethod
    def parse(cls, values):
        if values.keys() != asdict(cls()).keys():
            raise ValueError('Supply all maintenance settings')
        settings = cls(**values)
        if (type(settings.enabled) is not bool
                or type(settings.idle_seconds) is not int or not 60 <= settings.idle_seconds <= 86400
                or type(settings.transfer_bytes) is not int or not 1024 <= settings.transfer_bytes <= 262144
                or any(not isinstance(value, str) or not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', value)
                       for value in (settings.window_start, settings.window_end) if value != '')
                or bool(settings.window_start) != bool(settings.window_end)
                or settings.window_start and settings.window_start == settings.window_end):
            raise ValueError('Invalid idle threshold, window, or transfer limit')
        return settings

    def in_window(self, now):
        if not self.window_start:
            return True
        try:
            current = datetime.fromtimestamp(now).strftime('%H:%M')
        except (OSError, OverflowError, ValueError):
            return False
        if self.window_start < self.window_end:
            return self.window_start <= current < self.window_end
        return current >= self.window_start or current < self.window_end


@dataclass(frozen=True)
class FixtureCandidate:
    payload: bytes
    # Supplied independently by a fixture review binding the payload to this
    # exact target and confirming display/storage permission and readability.
    approved_digest: str
    target: tuple[str, str]
    rom_digest: str | None = None
    runtime_digest: str | None = None
    language: str | None = None


class FixtureSupplement:
    def __init__(self, candidates):
        self.candidates = candidates

    def discover(self, game_id, kind):
        return self.candidates.get((game_id, kind))


class Maintenance:
    def __init__(self, queue):
        self.queue = queue

    @staticmethod
    def initialize(db):
        db.execute('CREATE TABLE IF NOT EXISTS maintenance_settings (id INTEGER PRIMARY KEY, value TEXT)')
        db.execute('''CREATE TABLE IF NOT EXISTS inventory_hash (path TEXT PRIMARY KEY, stamp TEXT, digest TEXT)''')
        db.execute('''CREATE TABLE IF NOT EXISTS maintenance_work (
            game TEXT, kind TEXT, system TEXT, target TEXT, status TEXT, provider TEXT, digest TEXT,
            staged BLOB, provider_binding TEXT,
            PRIMARY KEY (game, kind))''')
        db.execute('CREATE INDEX IF NOT EXISTS maintenance_pending ON maintenance_work(status, game, kind)')
        db.execute('CREATE INDEX IF NOT EXISTS maintenance_digest ON maintenance_work(kind, status, digest)')
        db.execute('''CREATE TABLE IF NOT EXISTS fixture_content (digest TEXT PRIMARY KEY, payload BLOB)''')

    @staticmethod
    def settings(db):
        row = db.execute('SELECT value FROM maintenance_settings WHERE id = 1').fetchone()
        return Settings.parse(json.loads(row[0])) if row else Settings()

    @staticmethod
    def _initialize_fixture_receipts(db):
        db.execute('''CREATE TABLE IF NOT EXISTS fixture_pdf_receipts (
            game TEXT, kind TEXT, generation TEXT NOT NULL, receipt BLOB NOT NULL,
            PRIMARY KEY (game, kind))''')

    def _fixture_receipt(self, catalog, game, kind):
        """Retrieve private fixture bytes for the current pinned catalog."""
        generation = native_generation(catalog)
        if generation is None or kind != 'nativeManual' or game not in catalog.games:
            return None
        target = catalog.targets.get(game)
        if target is None:
            return None
        with self.queue.database() as db:
            self.initialize(db)
            self._initialize_fixture_receipts(db)
            row = db.execute("""SELECT r.receipt FROM fixture_pdf_receipts r
                JOIN maintenance_work w ON w.game=r.game AND w.kind='manual'
                WHERE r.game=? AND r.kind=? AND r.generation=? AND w.status='reused-native'
                      AND w.system=? AND w.target=?""",
                             (game, kind, generation, catalog.games[game]['system'],
                              json.dumps(target))).fetchone()
        return row[0] if row and generation == native_generation(catalog) else None

    def save(self, values):
        if self.queue.trusted:
            raise ValueError('Maintenance is disabled in trusted-share mode')
        settings = Settings.parse(values)
        with self.queue.database() as db:
            self.initialize(db)
            db.execute('INSERT OR REPLACE INTO maintenance_settings VALUES (1, ?)', (json.dumps(values),))
        return asdict(settings)

    def status(self):
        if self.queue.trusted:
            return {'settings': asdict(Settings()), 'counts': {}, 'eligible': False, 'reason': 'disabled'}
        with self.queue.database() as db:
            self.initialize(db)
            settings = self.settings(db)
            counts = dict(db.execute('SELECT status, count(*) FROM maintenance_work GROUP BY status'))
        return {'settings': asdict(settings), 'counts': counts, 'eligible': False,
                'reason': 'observer-unavailable' if settings.enabled else 'disabled'}

    def enqueue(self, catalog, game, kind):
        """Fixture setup only. Pull identity from the active catalog, even for retries."""
        if self.queue.trusted:
            raise ValueError('Maintenance is disabled in trusted-share mode')
        if (not getattr(catalog, 'native', None) or game not in catalog.games
                or game not in catalog.targets
                or kind not in ('manual', 'cheat')):
            raise ValueError('Pinned active target required')
        with self.queue.exclusive(), self.queue.database() as db:
            self.initialize(db)
            db.execute("""INSERT OR REPLACE INTO maintenance_work (game, kind, system, target, status)
                          VALUES (?, ?, ?, ?, ?)""",
                       (game, kind, catalog.games[game]['system'], json.dumps(catalog.targets[game]), 'inventory'))

    def step_fixture(self, catalog, inventory, providers, observe, *, now=time.time,
                     monotonic=time.monotonic, contended=lambda: False):
        """Run at most one checkpointed phase. Caller supplies fixture observations.

        Transactions roll back on a pause or interruption. Fixture content and
        private PDF receipts commit with their work checkpoints.
        """
        if self.queue.trusted:
            return 'disabled'
        if (type(inventory) is not FixtureInventory or len(providers) > MAX_PROVIDER_BINDINGS or any(
                type(adapter) is not FixtureSupplement for adapter in providers.values())):
            raise ValueError('Fixture bindings required')
        try:
            with self.queue.exclusive(), self.queue.database() as db:
                self.initialize(db)
                settings = self.settings(db)
                if not settings.enabled:
                    return 'disabled'
                self._initialize_fixture_receipts(db)
                started = monotonic()
                generation = None

                def check():
                    observed = observe()
                    current = now()
                    reason = maintenance_reason(observed, now=current,
                                                idle_seconds=settings.idle_seconds,
                                                expected_generation=generation,
                                                contended=contended())
                    if reason:
                        raise Pause(reason)
                    if not settings.in_window(current):
                        raise Pause('outside-maintenance-window')
                    if monotonic() - started >= UNIT_SECONDS:
                        raise Pause('unit-deadline')
                    return observed.generation

                generation = check()
                catalog_generation = native_generation(catalog)
                purged = db.execute('DELETE FROM fixture_pdf_receipts WHERE generation IS NOT ?',
                                    (catalog_generation,)).rowcount
                for phase in ('inventory', 'publish', 'search'):
                    row = db.execute("""SELECT * FROM maintenance_work WHERE status=?
                        ORDER BY game, kind LIMIT 1""", (phase,)).fetchone()
                    if row is not None:
                        break
                else:
                    if purged:
                        check()
                        if native_generation(catalog) != catalog_generation:
                            raise Pause('catalog-generation-changed')
                    return 'empty'
                game, kind = row['game'], row['kind']

                def finish(status, provider=None, digest=None, staged=None, binding=None, receipt=None):
                    check()
                    current_generation = native_generation(catalog)
                    if current_generation != catalog_generation:
                        db.execute('DELETE FROM fixture_pdf_receipts WHERE generation IS NOT ?',
                                   (current_generation,))
                        receipt = None
                    if receipt is not None and active_target(row) != target:
                        status, digest, receipt = 'inactive', None, None
                    if kind == 'manual':
                        if receipt is None:
                            db.execute("DELETE FROM fixture_pdf_receipts WHERE game=? AND kind='nativeManual'",
                                       (game,))
                        else:
                            db.execute("INSERT OR REPLACE INTO fixture_pdf_receipts VALUES (?, 'nativeManual', ?, ?)",
                                       (game, catalog_generation, receipt))
                    db.execute("""UPDATE maintenance_work SET status=?, provider=?, digest=?,
                                  staged=?, provider_binding=? WHERE game=? AND kind=?""",
                               (status, provider, digest, staged, binding, game, kind))
                    check()
                    if native_generation(catalog) != current_generation:
                        raise Pause('catalog-generation-changed')
                    return status

                def native_result(result):
                    digest = next(iter(result.digests)) if result.state == 'reused-native' else None
                    return finish(result.state, digest=digest, receipt=result.receipt)

                def active_target(work):
                    key = work['game']
                    target = catalog.targets.get(key)
                    if (getattr(catalog, 'native', None) and key in catalog.games and target
                            and catalog.games[key]['system'] == work['system']
                            and json.dumps(target) == work['target']):
                        return target

                target = active_target(row)
                if target is None:
                    return finish('inactive')
                native = inventory.reconcile(db, game, kind, target, check, generation=catalog_generation)
                if native.state != 'missing':
                    return native_result(native)
                if row['status'] == 'inventory':
                    return finish('search')
                self.queue.providers.initialize(db)
                eligible = [record for record in self.queue.providers.records(db, providers)
                            if record['enabled'] and record['adapter'] == FIXTURE_ADAPTER
                            and record['id'] != 'screenscraper'
                            and record['capability'] == kind
                            and (not record['systems'] or row['system'] in record['systems'])]
                if row['status'] == 'publish':
                    eligible = [record for record in eligible if record['id'] == row['provider']]
                if not eligible:
                    return finish('provider-unavailable')
                scope = inventory.scopes[game, kind]

                def binding(record):
                    encoded = json.dumps([record, asdict(scope)], sort_keys=True).encode()
                    return hashlib.sha256(encoded).hexdigest()

                if row['status'] == 'search':
                    for record in eligible:
                        provider = record['id']
                        check()
                        candidate = providers[provider].discover(game, kind)
                        check()
                        if candidate is None:
                            continue
                        if type(candidate) is not FixtureCandidate:
                            return finish('fixture-review')
                        if record['language'] and (not isinstance(candidate.language, str)
                                or candidate.language.casefold() != record['language'].casefold()):
                            continue
                        if (type(candidate.payload) is not bytes
                                or candidate.target != target
                                or kind == 'cheat' and (candidate.rom_digest != scope.rom.approved_digest
                                                       or candidate.runtime_digest != scope.runtime_digest)
                                or not 0 < len(candidate.payload) <= settings.transfer_bytes):
                            return finish('fixture-review')
                        digest = hashlib.sha256(candidate.payload).hexdigest()
                        if (digest != candidate.approved_digest or kind == 'manual' and (
                                not signature('application/pdf', candidate.payload[:12])
                                or not candidate.payload[-1024:].rstrip().endswith(b'%%EOF'))):
                            return finish('fixture-review')
                        return finish('publish', provider, digest, candidate.payload, binding(record))
                    return finish('no-fixture-match')
                provider = eligible[0]['id']
                payload, digest = row['staged'], row['digest']
                if (binding(eligible[0]) != row['provider_binding'] or not payload
                        or len(payload) > settings.transfer_bytes
                        or hashlib.sha256(payload).hexdigest() != digest):
                    return finish('fixture-review')
                native_copy = False
                duplicates = db.execute("""SELECT game, system, target FROM maintenance_work WHERE kind=?
                    AND status='reused-native' AND digest=? ORDER BY game LIMIT ?""",
                                        (kind, digest, MAX_NATIVE_RECEIPTS + 1))
                for index, duplicate in enumerate(duplicates):
                    check()
                    if index == MAX_NATIVE_RECEIPTS:
                        return finish('fixture-review')
                    duplicate_target = active_target(duplicate)
                    if duplicate_target is not None:
                        matching = inventory.reconcile(db, duplicate['game'], kind, duplicate_target, check)
                        if matching.state == 'reused-native' and digest in matching.digests:
                            native_copy = True
                            break
                native = inventory.reconcile(db, game, kind, target, check, generation=catalog_generation)
                if native.state != 'missing':
                    return native_result(native)
                if scope != inventory.scopes[game, kind] or active_target(row) != target:
                    return finish('fixture-review')
                if native_copy:
                    return finish('reused-native-content', provider, digest)
                check()
                inserted = db.execute('INSERT OR IGNORE INTO fixture_content VALUES (?, ?)',
                                      (digest, payload)).rowcount
                return finish('fixture-published' if inserted else 'reused-content', provider, digest)
        except Pause as error:
            return str(error)
        except BlockingIOError:
            return 'worker-busy'
