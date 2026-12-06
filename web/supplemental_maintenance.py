"""Single-flight scheduling for supplemental manuals and cheat guidance."""
import fcntl
import hashlib
from http.client import HTTPException
from email.utils import parsedate_to_datetime
import json
import os
from pathlib import Path
from queue import Empty, Full, Queue
import re
import select
import shutil
import socket
import sqlite3
import ssl
import stat
import time
import unicodedata
from collections import defaultdict
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
from threading import Event, Lock, Thread
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from archive_discovery import MAX_RESULTS, build_request, decode_metadata, parse_response
from archive_provider import MANUAL_POLICY, licensed_manual, manual_edition, manual_title
from catalog import opaque_id
from cheats import field, identity as cheat_identity, parse_cht
from collect_native_evidence import directory
from imported_cheats import parse_member
from enrichment import ROM_ROOTS, identity, parts
from maintenance_admission import maintenance_reason
from manuals import BUDGET, Manual
from native_documents import has_headroom, native_generation
from document_manager import Paused
from native_inventory import (FixtureInventory, InstalledGamelist, Inventory, document_witness_current,
                              installed_document_inventory)
from provider_replay import guide_url, native_guide_urls, pinned_bytes, safe_parts, sibling
from shared_media import file_stamp, signature
from persistent_state import mount_id, open_directory, verify_mount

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


class InstalledDocumentMaintenance:
    """Single-flight live inventory, with optional installed queue and metadata discovery."""

    def __init__(self, observe, contended, *, now=time.time, monotonic=time.monotonic):
        self.observe = observe
        self.contended = contended
        self.now = now
        self.monotonic = monotonic
        self.lock = Lock()
        self.gamelist = InstalledGamelist()

    def step(self, catalog, game_id, target, kind, settings, *, record=None, current_view=lambda: True):
        settings = Settings.parse(asdict(settings))
        if not settings.enabled:
            return Inventory('disabled')
        if not self.lock.acquire(blocking=False):
            return Inventory('worker-busy')
        try:
            started = self.monotonic()
            generation = None

            def check():
                if not current_view():
                    raise Pause('catalog-generation-changed')
                observed = self.observe()
                current = self.now()
                reason = maintenance_reason(observed, now=current, idle_seconds=settings.idle_seconds,
                                            in_window=settings.in_window(current),
                                            expected_generation=generation,
                                            contended=self.contended())
                if reason:
                    raise Pause(reason)
                if self.monotonic() - started >= UNIT_SECONDS:
                    raise Pause('unit-deadline')
                return observed.generation

            generation = check()
            result = installed_document_inventory(catalog, game_id, target, kind, check, self.gamelist)
            check()
            if record is not None:
                record(result, check)
            return result
        except Pause as error:
            return Inventory(str(error))
        except BlockingIOError:
            return Inventory('worker-busy')
        except (OSError, ValueError, sqlite3.Error):
            return Inventory('stale-or-unknown')
        finally:
            self.lock.release()


class InstalledDiscovery:
    """One catalog target per tick. A binding supplies accepted activity and policy."""

    def __init__(self, worker, queue, view, settings, *, fetch=None):
        self.worker = worker
        self.queue = queue
        self.view = view
        self.settings = Settings.parse(asdict(settings))
        self.fetch = fetch
        self.stop = Event()
        self.thread = Thread(target=self.run, name='installed-document-discovery', daemon=True)
        self.catalog = None
        self.targets = iter(())
        self.ordered_targets = ()
        self.resume_at = 0
        self.pending = None

    def run(self):
        while not self.stop.is_set():
            self.tick()
            if self.stop.wait(1):
                break

    def tick(self):
        settings = self.settings
        if not settings.enabled or self.stop.is_set():
            return 'disabled'
        try:
            observed = self.worker.observe()
            now = self.worker.now()
            reason = maintenance_reason(observed, now=now, idle_seconds=settings.idle_seconds,
                                        in_window=settings.in_window(now), contended=self.worker.contended())
        except (OSError, ValueError):
            return 'stale-or-unknown'
        if reason is not None:
            return reason
        view = self.view()
        catalog = view[0]
        if catalog is not self.catalog:
            self.catalog = catalog
            # Visit each system together so only one parsed gamelist is needed.
            self.ordered_targets = sorted(catalog.targets.items(), key=lambda item: item[1])
            self.targets = iter(self.ordered_targets)
            self.resume_at = 0
            self.pending = None
        if self.worker.monotonic() < self.resume_at:
            return 'cycle-cooldown'
        if self.pending is None:
            self.pending = next(self.targets, None)
            if self.pending is None:
                self.targets = iter(self.ordered_targets)
                self.resume_at = self.worker.monotonic() + 60
                return 'cycle-complete'
        game_id, target = self.pending
        fingerprint = None

        def current():
            return not self.stop.is_set() and self.view() is view

        def record(result, check):
            nonlocal fingerprint
            if result.state in ('missing', 'native-reference', 'incomplete'):
                fingerprint = self.queue.reconcile_installed_manual(catalog, game_id, target, result.state, check)

        result = self.worker.step(catalog, game_id, target, 'nativeManual', settings,
                                  record=record, current_view=current)
        if result.state in ('missing', 'native-reference', 'incomplete', 'unknown', 'unit-deadline'):
            self.pending = None
        if result.state != 'missing' or self.fetch is None:
            return 'queued' if result.state == 'missing' else result.state

        def admission():
            now = self.worker.now()
            if not current() or self.worker.contended() is not False or not settings.in_window(now):
                raise Paused('installed-admission-changed')

        def native_gap(key, identity, pin):
            return (key == game_id and tuple(identity) == target and pin == fingerprint
                    and self.worker.step(catalog, key, target, 'nativeManual', settings,
                                         current_view=current).state == 'missing')

        try:
            return self.queue.run_archive_discovery(game_id, self.worker.observe, native_gap,
                                                    now=self.worker.now, idle_seconds=settings.idle_seconds,
                                                    fetch=self.fetch, admission=admission)
        except Paused as error:
            return str(error)
        except (OSError, ValueError, sqlite3.Error):
            return 'discovery-unavailable'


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


KINDS = ('manual', 'cheat')
MAX_PAYLOAD = 32 * 1024 * 1024
LIMITS = {'manual': MAX_PAYLOAD, 'cheat': 64 * 1024}
CHUNK = 65536
RESERVE = 128 * 1024 * 1024
STAGE = '.partial'
INDEX_LIMIT = 4 * 1024 * 1024
PIN = re.compile(r'[a-f0-9]{64}')
CYCLE_SECONDS = 900
REQUEST_INTERVAL = 5


class ArchivePdfRedirect(HTTPRedirectHandler):
    max_redirections = 2

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if (approved_url('manual', req.full_url) and approved_url('manual', newurl)
                and unquote(urlsplit(req.full_url).path).split('/')[-2:]
                == unquote(urlsplit(newurl).path).split('/')[-2:]):
            return super().redirect_request(req, fp, code, msg, headers, newurl)
        return None


def approved_url(kind, value):
    if not field(value, 2048):
        return False
    parsed = urlsplit(value)
    decoded = unquote(parsed.path)
    if (parsed.scheme != 'https' or parsed.query or parsed.fragment or '\\' in decoded
            or any(ord(char) < 32 for char in decoded)
            or re.search(r'(?i)%2f|%5c|%25', parsed.path)
            or any(part in ('.', '..') for part in decoded.split('/'))):
        return False
    if kind == 'manual':
        return (parsed.netloc == 'archive.org' or re.fullmatch(
            r'ia[0-9]+\.(?:(?:us|eu)\.)?archive\.org', parsed.netloc)) and bool(re.fullmatch(
                r'/(?:download|[0-9]+/items)/[A-Za-z0-9_.-]+/[A-Za-z0-9_%().,+!\[\]-]+\.pdf',
                parsed.path))
    return parsed.netloc == 'raw.githubusercontent.com' and bool(re.fullmatch(
        r'/libretro/libretro-database/[0-9a-f]{40}/cht/(?:[A-Za-z0-9_%(). +,\[\]!-]+/)+[A-Za-z0-9_%(). +,\[\]!-]+\.cht',
        parsed.path))


def provider_id(kind, item):
    return item.get('provider', 'internet-archive' if kind == 'manual' else 'libretro-database')


def selected_items(kind, row, providers):
    if providers is None:
        return [(item, REQUEST_INTERVAL) for item in row['items']]
    destination, adapters = {
        'manual': ('https://archive.org/details/arcademanuals', ('archive-api',)),
        'cheat': ('https://github.com/libretro/libretro-database',
                  ('cheat-reference', 'libretro-snapshot')),
    }[kind]
    return [(item, max(REQUEST_INTERVAL, 60 / (provider['rate_limit'] or 12)))
            for provider in providers
            if provider['url'] == destination and provider['adapter'] in adapters
            and (not provider['systems'] or row['system'] in provider['systems'])
            for item in row['items']
            if provider_id(kind, item) == provider['id'] and (not provider['language']
                                                               or provider['language'] == 'any'
                                                               or item.get('language') == provider['language'])]


NETWORK_TIMEOUT = 8
NETWORK_DEADLINE = 45
WORK_DEADLINE = 900
IDENTITY_LIMIT = 8 * 1024**3


class IdentityFailure(ValueError):
    pass


class ProviderFailure(Exception):
    def __init__(self, reason, *, transient=False, delay=0):
        super().__init__(reason)
        self.transient = transient
        self.delay = delay


def provider_failure(error, now):
    if isinstance(error, HTTPError):
        code = error.code
        delay = 0
        try:
            value = error.headers.get('Retry-After', '') if error.headers else ''
            delay = (int(value) if re.fullmatch(r'[0-9]{1,8}', value)
                     else int(parsedate_to_datetime(value).timestamp() - now))
        except (ValueError, TypeError, OverflowError, OSError):
            pass
        finally:
            error.close()
        transient = code in (408, 425, 429) or 500 <= code < 600
        reason = 'Provider rate limit (HTTP 429)' if code == 429 else f'Provider HTTP {code}'
        return ProviderFailure(reason, transient=transient, delay=max(0, min(delay, 3600)))
    cause = error.reason if isinstance(error, URLError) else error
    if isinstance(cause, TimeoutError):
        return ProviderFailure('Provider network timeout', transient=True)
    if isinstance(cause, socket.gaierror):
        return ProviderFailure('Provider DNS failure', transient=True)
    if isinstance(cause, ssl.SSLError):
        return ProviderFailure('Provider TLS failure', transient=True)
    if isinstance(cause, (OSError, HTTPException)) or isinstance(error, URLError):
        return ProviderFailure('Provider connection failure', transient=True)
    return ProviderFailure('Provider response invalid')


def open_item(url):
    return build_opener(ProxyHandler({}), ArchivePdfRedirect()).open(
        Request(url, headers={'User-Agent': 'Arcade-Companion/1', 'Accept-Encoding': 'identity'}),
        timeout=NETWORK_TIMEOUT)


def read_json(path, limit):
    with path.open('rb') as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('Scraper configuration exceeds its size limit')
    return json.loads(raw)


def digest_field(value):
    return isinstance(value, str) and PIN.fullmatch(value)


LIBRETRO_URL = 'https://github.com/libretro/libretro-database'
LIBRETRO_LICENSES = {
    'https://creativecommons.org/licenses/by/4.0/',
    'https://creativecommons.org/licenses/by-sa/4.0/',
    'https://creativecommons.org/publicdomain/zero/1.0/',
}
RETROKIT_URL = 'https://archive.org/details/retrokit-manuals'
RETROKIT_SYSTEMS = {system: system for system in (
    'nes', 'snes', 'n64', 'gb', 'gbc', 'gba', 'nds', 'psx', 'psp', 'megadrive',
    'mastersystem', 'gamegear', 'segacd', 'saturn', 'dreamcast', 'pcengine',
    'atari2600', 'atari5200', 'atari7800', 'atarilynx', 'atarijaguar',
)}
RETROKIT_SYSTEMS.update(
    fbneo='arcade', mame='arcade', neogeo='arcade', lynx='atarilynx',
    pcenginecd='pce-cd', sg1000='sg-1000', colecovision='coleco', gw='gameandwatch',
    **{system: system for system in ('3do', 'c64', 'channelf', 'daphne', 'intellivision', 'neogeocd',
                                    'ngp', 'ngpc', 'pokemini', 'sega32x', 'supergrafx', 'tic80',
                                    'vectrex', 'videopac', 'wonderswan', 'wonderswancolor')},
)
RETROKIT_LANGUAGE = re.compile(r'[a-z]{2,3}(?:-[a-z]{2})?')


def parse_sources(raw, pin):
    if len(raw) > INDEX_LIMIT or hashlib.sha256(raw).hexdigest() != pin:
        raise ValueError('RetroKit sources checksum or size differs')
    by_name = defaultdict(set)
    for line in raw.decode('utf-8').splitlines():
        columns = line.split('\t')
        if len(columns) != 3 or not columns[0]:
            raise ValueError('Expected headerless ManualKit name, languages and URL columns')
        name, languages, source = columns
        languages = tuple(languages.split(','))
        # jq TSV escapes control characters. Skip such rows instead of silently rewriting names.
        if ('/' in name or any('\\' in field for field in (name, source))
                or not all(map(RETROKIT_LANGUAGE.fullmatch, languages))):
            continue
        url = urlsplit(source)
        if url.scheme not in ('http', 'https') or not url.hostname or url.username or url.password:
            continue
        by_name[name].add((languages, source))
    return by_name


def discovery_key(name):
    """Normalize title spelling and trailing edition tags for review leads only."""
    name = re.sub(r'(?:\s+\((?:(?:USA|Europe|Japan|World|Asia|Australia|Korea|Brazil|Canada|France|'
                  r'Germany|Spain|Italy|UK)(?:, [A-Za-z ]+)*|(?:Rev|Ver|Version) [^()]+)\))+$',
                  '', name, flags=re.IGNORECASE)
    return ' '.join(re.findall(r'[^\W_]+', unicodedata.normalize('NFKC', name).casefold()))


def candidate_names(target, detail):
    aliases = detail.get('aliases', ())
    if not isinstance(aliases, (list, tuple)):
        aliases = ()
    names = (detail.get('title'), Path(target[1]).stem, *aliases[:8])
    return tuple(dict.fromkeys(name for name in names
                               if field(name, 200) and discovery_key(name)))[:4]


def name_index(names):
    index = defaultdict(set)
    for name in names:
        if key := discovery_key(name):
            index[key].add(name)
    return index


def matching_names(index, names):
    return set().union(*(index.get(discovery_key(name), ()) for name in names))


def cheat_candidates(path):
    data = read_json(path, INDEX_LIMIT)
    if (not isinstance(data, dict) or set(data) != {'commit', 'systems'}
            or not isinstance(data['commit'], str) or not re.fullmatch(r'[0-9a-f]{40}', data['commit'])
            or not isinstance(data['systems'], dict) or len(data['systems']) > 100):
        raise ValueError('Invalid Libretro candidate index')
    result = {}
    for system, names in data['systems'].items():
        if (not re.fullmatch(r'[a-z0-9_-]{1,40}', system) or not isinstance(names, list)
                or not names or not all(field(name, 240) for name in names)):
            raise ValueError('Invalid Libretro candidate system')
        result[system] = name_index(names)
    return result


def approved_item(kind, item):
    return (approved_url(kind, item.get('url')) and digest_field(item.get('sha256'))
            and type(item.get('bytes')) is int and 0 < item['bytes'] <= LIMITS[kind]
            and all(field(item.get(key), 500) for key in ('source', 'rights', 'accessEvidence',
                                                         'rightsEvidence', 'validationEvidence'))
            and item.get('storageAuthorized') is True and item.get('displayAuthorized') is True)


def libretro_members(value):
    index = {}
    if not isinstance(value, list) or len(value) > 5600:
        raise ValueError('Invalid Libretro member index')
    for member in value:
        path = member['member']
        parts = safe_parts(path)
        commit = member['commit']
        if (len(parts) != 3 or parts[0] != 'cht' or not parts[2].endswith('.cht')
                or not isinstance(commit, str) or not re.fullmatch(r'[0-9a-f]{40}', commit)
                or not field(member.get('edition'), 240) or not field(member.get('system'), 40)):
            raise ValueError('Invalid Libretro member metadata')
        url = ('https://raw.githubusercontent.com/libretro/libretro-database/' + commit + '/'
               + quote(path, safe='/'))
        item = {**member, 'url': url, 'adapter': 'libretro-snapshot'}
        matches = index.setdefault((member['system'], member['edition']), [])
        if len(matches) >= 32:
            raise ValueError('Too many alternatives for one Libretro edition')
        matches.append(item)
    return index


def select_libretro(row, matches, providers):
    if row is None:
        return None, 'Libretro candidate · runtime or native inventory unresolved'
    active = cheat_identity({**row['runtime'], 'system': row['system'], 'romSha256': row['romSha256']})
    for provider in providers:
        exact = [member for member in matches
                 if provider['id'] == provider_id('cheat', member)
                 and (provider['language'] in (None, 'any', member.get('language')))
                 and isinstance(member.get('compatibility'), dict)
                 and cheat_identity(member['compatibility']) == active]
        if len(exact) > 1:
            return None, 'Libretro candidates · ambiguous exact match'
        if not exact:
            continue
        item = exact[0]
        if (not approved_item('cheat', item) or item['rights'] not in LIBRETRO_LICENSES
                or not field(item.get('attribution'), 240)):
            return None, 'Libretro candidate · item rights or integrity unresolved'
        interval = max(REQUEST_INTERVAL, 60 / (provider['rate_limit'] or 12))
        return {**row, 'items': [(item, interval)]}, None
    return None, 'Libretro candidate · exact compatibility or source scope unresolved'


def source_index(kind, path, metadata=None):
    try:
        value = read_json(path, INDEX_LIMIT)
    except FileNotFoundError:
        return {}
    schema = value.get('schema') if isinstance(value, dict) else None
    if (schema not in (1, 2) or schema == 2 and (kind != 'cheat' or metadata is None)
            or not isinstance(value.get('targets'), list)):
        raise ValueError('Invalid approved source index')
    if schema == 2:
        metadata.update(libretro_members(value.get('members')))
    if len(value['targets']) > 5600:
        raise ValueError('Invalid approved source index')
    index = {}
    for row in value['targets']:
        target = row['system'], row['path']
        if (not identity(*target) or not any(target[1].startswith(root + target[0] + '/') for root in ROM_ROOTS)
                or target in index or not digest_field(row['romSha256'])
                or not field(row.get('edition'), 240) or not field(row.get('editionEvidence'), 500)
                or schema == 1 and (not isinstance(row.get('items'), list) or not 1 <= len(row['items']) <= 8)):
            raise ValueError('Invalid edition approval')
        for item in row['items'] if schema == 1 else ():
            if not approved_item(kind, item):
                raise ValueError('Invalid item approval')
        if schema == 2:
            row = {**row, 'items': []}
        if kind == 'cheat':
            runtime = row['runtime']
            if (cheat_identity({**runtime, 'system': target[0], 'romSha256': row['romSha256']}) is None
                    or runtime['emulator'] != 'RetroArch' or not field(runtime.get('evidence'), 500)
                    or not isinstance(runtime.get('files'), dict) or not 2 <= len(runtime['files']) <= 16
                    or not all(parts(name, absolute=True) and digest_field(pin)
                               for name, pin in runtime['files'].items())
                    or not isinstance(row.get('nativeScopes'), dict) or not 1 <= len(row['nativeScopes']) <= 8):
                raise ValueError('Invalid runtime approval')
            for name, scope in row['nativeScopes'].items():
                if (not parts(name, absolute=True) or set(scope) != {'unrelated', 'matching'}
                        or any(not isinstance(entries, list) or len(entries) > 10000
                               or any(not parts(entry) or '/' in entry for entry in entries)
                               for entries in scope.values())
                        or set(scope['matching']) & set(scope['unrelated'])):
                    raise ValueError('Invalid native cheat scope approval')
        index[target] = row
    return index


@contextmanager
def regular_file(path):
    parent = directory(path.parent)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError('Expected a regular file')
            yield stream, file_stamp(info)
    finally:
        os.close(parent)


class SharePayloads:
    def __init__(self, mount, source):
        self.mount = Path(mount)
        self.source = source
        self.path = self.mount / 'arcade-unified-scraper-payloads'
        self.channel = None

    def check_mount(self):
        fd = open_directory(self.mount)
        try:
            verify_mount(fd, self.mount, self.source)
        finally:
            os.close(fd)

    def check(self, fd):
        verify_mount(fd, self.mount, self.source)
        info = os.fstat(fd)
        if info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o755:
            raise ValueError('Scraper payload directory requires the root-mapped share')
        return mount_id(fd), info.st_dev, info.st_ino

    def verify(self):
        fd = open_directory(self.path)
        try:
            return self.check(fd)
        finally:
            os.close(fd)

    def verify_file(self, fd):
        verify_mount(fd, self.mount, self.source)

    @contextmanager
    def writer(self):
        """Start before the installed launcher drops all web privileges."""
        client, owner = socket.socketpair(type=socket.SOCK_SEQPACKET)
        with client, owner:
            pid = os.fork()
            if pid == 0:
                client.close()
                try:
                    self.serve(owner)
                except (OSError, ValueError):
                    pass
                finally:
                    os._exit(0)
            owner.close()
            client.setblocking(False)
            self.channel = client
            try:
                yield self
            finally:
                self.channel = None
                client.close()
                os.waitpid(pid, 0)

    def request(self, packet):
        if self.channel is None:
            raise OSError('Scraper share writer unavailable')
        try:
            fd = self.channel.fileno()
            if os.write(fd, packet) != len(packet):
                raise OSError('Incomplete scraper storage request')
            ready = select.poll()
            ready.register(fd, select.POLLIN)
            if not ready.poll(3000):
                raise TimeoutError('Scraper share writer timed out')
            reply = os.read(fd, 1)
        except OSError:
            # A late response must never be mistaken for a later operation.
            self.channel.close()
            self.channel = None
            raise
        if reply != b'+':
            raise OSError('Scraper share storage unavailable or at capacity')

    @contextmanager
    def stage(self, size):
        self.request(b'B' + size.to_bytes(4, 'big'))
        yield self
        self.request(b'S')

    def write(self, chunk):
        self.request(b'W' + chunk)

    def publish(self, digest):
        self.request(b'P' + bytes.fromhex(digest))

    def abort(self):
        if self.channel is not None:
            try:
                self.request(b'A')
            except OSError:
                pass

    def serve(self, channel):
        # Wait for actual acquisition before creating anything on the share.
        packet = os.read(channel.fileno(), CHUNK + 2)
        if not packet:
            return
        if len(packet) != 5 or packet[:1] != b'B' or not 0 < int.from_bytes(packet[1:], 'big') <= MAX_PAYLOAD:
            raise ValueError('Expected a scraper storage reservation')
        mount = open_directory(self.mount)
        try:
            verify_mount(mount, self.mount, self.source)
            try:
                os.mkdir(self.path.name, 0o755, dir_fd=mount)
            except FileExistsError:
                pass
            fd = os.open(self.path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=mount)
        finally:
            os.close(mount)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            identity = self.check(fd)
            if identity != self.verify():
                raise ValueError('Scraper payload directory changed')
            stage = OwnerStage(fd)
            try:
                while packet:
                    try:
                        if identity != self.verify():
                            raise ValueError('Scraper payload directory changed')
                        stage.dispatch(packet)
                    except (OSError, ValueError):
                        stage.abort()
                        os.write(channel.fileno(), b'-')
                    else:
                        os.write(channel.fileno(), b'+')
                    packet = os.read(channel.fileno(), CHUNK + 2)
            finally:
                stage.abort()
        finally:
            os.close(fd)


class OwnerStage:
    """Fixed-name operations on one verified directory descriptor."""
    def __init__(self, fd):
        self.fd = fd
        self.stream = None
        self.remaining = None
        self.digest = None
        self.abort()

    def abort(self):
        if self.stream is not None:
            self.stream.close()
            self.stream = None
        self.remaining = None
        try:
            os.unlink(STAGE, dir_fd=self.fd)
        except FileNotFoundError:
            pass

    def budget(self, size, *, staged=False):
        used = 0
        with os.scandir(self.fd) as entries:
            for entry in entries:
                if entry.name.endswith('.content'):
                    info = entry.stat(follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode):
                        raise ValueError('Invalid scraper payload')
                    used += info.st_size
        if used + size > BUDGET:
            raise ValueError('Scraper share budget reached')
        self.headroom(0 if staged else size)

    def headroom(self, size):
        disk = os.fstatvfs(self.fd)
        if not has_headroom(disk.f_bavail * disk.f_frsize, disk.f_blocks * disk.f_frsize,
                            size + RESERVE):
            raise ValueError('Scraper share free-space floor reached')

    def dispatch(self, packet):
        op, data = packet[:1], packet[1:]
        if op == b'B' and len(data) == 4 and self.remaining is None:
            size = int.from_bytes(data, 'big')
            if not 0 < size <= MAX_PAYLOAD:
                raise ValueError('Invalid scraper payload size')
            self.budget(size)
            staged = os.open(STAGE, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o644, dir_fd=self.fd)
            self.stream = os.fdopen(staged, 'wb', buffering=0)
            self.remaining = size
            self.size = size
            self.digest = hashlib.sha256()
        elif op == b'W' and self.stream is not None and 0 < len(data) <= min(CHUNK, self.remaining):
            self.headroom(self.remaining)
            if self.stream.write(data) != len(data):
                raise OSError('Incomplete scraper stage write')
            self.digest.update(data)
            self.remaining -= len(data)
        elif op == b'S' and not data and self.stream is not None and self.remaining == 0:
            os.fsync(self.stream.fileno())
            self.stream.close()
            self.stream = None
        elif (op == b'P' and self.remaining == 0 and self.stream is None
              and data == self.digest.digest()):
            self.budget(self.size, staged=True)
            os.replace(STAGE, data.hex() + '.content', src_dir_fd=self.fd, dst_dir_fd=self.fd)
            self.remaining = None
            os.fsync(self.fd)
        elif op == b'A' and not data:
            self.abort()
        else:
            raise ValueError('Invalid scraper storage operation')


class Scrapers:
    def __init__(self, root, view, key, activity, *, fetch=open_item, clock=time.monotonic,
                 now=time.time, use_registry=False, quiet_seconds=1.0, storage=None, guide_index=None):
        self.root = root
        self.use_registry = use_registry
        self.quiet_seconds = quiet_seconds
        self.data = root / 'files'
        self.storage = storage
        self.payload_dir = storage.path if storage is not None else self.data
        self.view, self.key, self.activity = view, key, activity
        self.fetch, self.clock, self.now = fetch, clock, now
        self.stop = Event()
        self.thread = Thread(target=self.run, name='installed-scrapers', daemon=True)
        self.gamelists = {kind: InstalledGamelist() for kind in KINDS}
        self.cycles = {}
        self.hashes = {}
        self.next_request = 0
        self.network_thread = None
        self.rate_limits = {}
        self.last_report = {}
        self.report_after = {}
        self.pending_reports = {}
        self.turn = 0
        self.witness = None
        self.quiet_since = 0
        self.guides = GuideDiscovery(self, guide_index) if guide_index is not None else None

    @contextmanager
    def database(self):
        with closing(sqlite3.connect(self.data / 'scrapers.sqlite', timeout=0.2)) as db, db:
            if self.storage is not None:
                page_size = db.execute('PRAGMA page_size').fetchone()[0]
                db.execute(f'PRAGMA max_page_count = {4 * 1024 * 1024 // page_size}')
            db.execute("""CREATE TABLE IF NOT EXISTS results (
                kind TEXT, game TEXT, target TEXT, state TEXT, approval TEXT, digest TEXT,
                size INTEGER, public TEXT, stamp TEXT, retry INTEGER, ready REAL,
                PRIMARY KEY (kind, game))""")
            yield db

    def control(self, kind):
        try:
            return read_json(self.root / (kind + '-control.json'), 4096)
        except FileNotFoundError:
            return {'automatic': True, 'request': ''}

    def progress(self, kind, state, cycle=None, *, force=False):
        self.pending_reports[kind] = (state, cycle)
        if not force and self.clock() < self.report_after.get(kind, 0):
            return
        report = {'state': state, 'library': len(self.view()[0].targets)}
        if cycle is None and self.use_registry:
            report.update(accounting=1, total=report['library'], checked=0, searched=0,
                          pending=report['library'], retrying=0, outcomes={})
        if cycle is not None:
            report.update(library=len(cycle['catalog'].targets), checked=cycle['position'], total=len(cycle['targets']), history=cycle['history'],
                          outcomes=cycle['outcomes'], completedRequest=cycle['completed'],
                          downloadedBytes=cycle['bytes'], lastSuccess=cycle['lastSuccess'],
                          current=cycle['current'], source=cycle['source'], activity=cycle['activity'],
                          index=cycle['indexStatus'], accounting=1, searched=cycle['searched'],
                          pending=len(cycle['targets']) - cycle['position'] - int(bool(cycle['retries'])),
                          retrying=int(bool(cycle['retries'])), reasons=cycle['reasons'],
                          readiness=cycle['readiness'])
        if kind == 'manual' and self.guides is not None:
            report['guideDiscovery'] = self.guides.progress()
        encoded = json.dumps(report)
        while len(encoded.encode()) > 8192 and report.get('history'):
            report['history'] = report['history'][1:]
            encoded = json.dumps(report)
        self.report_after[kind] = self.clock() + 5
        if self.last_report.get(kind) != encoded:
            temporary = self.data / (kind + '-progress.tmp')
            try:
                temporary.write_text(encoded)
                temporary.replace(self.data / (kind + '-progress.json'))
            except OSError:
                return  # A report is advisory. Retry it without interrupting work.
            self.last_report[kind] = encoded
        self.pending_reports.pop(kind, None)

    def run(self):
        # Lower priority for this Linux thread only. Web requests retain normal priority.
        try:
            os.nice(8)
        except OSError:
            pass
        while not self.stop.is_set():
            try:
                self.tick()
            except (OSError, ValueError, TypeError, AttributeError, KeyError, sqlite3.Error):
                # A bad mount or unavailable Settings worker must leave the library running.
                pass
            if self.guides is not None:
                previous = self.guides.progress()
                try:
                    self.guides.tick()
                except (Pause, OSError, ValueError, sqlite3.Error):
                    pass
                if self.guides.progress() != previous:
                    if 'manual' in self.pending_reports:
                        state, cycle = self.pending_reports['manual']
                    else:
                        state = json.loads(self.last_report.get('manual', '{}')).get('state', 'queued')
                        cycle = self.cycles.get('manual')
                    self.progress('manual', state, cycle)
            self.stop.wait(0.25)

    def guard(self):
        if self.stop.is_set():
            raise Pause('stopped')
        sample = self.activity()
        witness = sample.get('generation') if isinstance(sample, dict) else sample
        now = self.clock()
        if witness is None or self.witness is None or witness != self.witness[0] or now - self.witness[1] > 2:
            self.quiet_since = now
        self.witness = (witness, now) if witness else None
        if witness is None:
            reason = sample.get('reason') if isinstance(sample, dict) else None
            raise Pause(reason or 'cabinet busy or activity unavailable')
        if now - self.quiet_since < self.quiet_seconds:
            raise Pause('waiting for quiet cabinet')
        if self.storage is not None:
            try:
                self.storage.check_mount()
            except (OSError, ValueError) as error:
                raise Pause('scraper share unavailable') from error
        return witness

    def start_cycle(self, kind, control, previous):
        stamp = self.source_stamp(kind)
        members = {}
        invalid_approvals = invalid_providers = False
        try:
            approvals = source_index(kind, self.root / (kind + '-sources.json'), members)
        except (ValueError, OSError, TypeError, KeyError, AttributeError):
            approvals, members = {}, {}
            invalid_approvals = True
        try:
            providers = None
            if self.use_registry:
                providers = read_json(self.root / (kind + '-providers.json'), 131072) if stamp[1] else []
                if (not isinstance(providers, list) or any(
                        not isinstance(provider, dict)
                        or set(provider) != {'id', 'url', 'adapter', 'systems', 'language', 'rate_limit'}
                        or not isinstance(provider['systems'], list) for provider in providers)):
                    raise ValueError('Invalid provider export')
            index = {target: {**row, 'items': items}
                     for target, row in approvals.items() if (items := selected_items(kind, row, providers))}
        except (ValueError, OSError, TypeError, KeyError, AttributeError):
            providers, index = [], {}
            invalid_providers = True
        if stamp != self.source_stamp(kind):
            raise Pause('scraper settings changed')
        state = 'queued' if index or providers else 'waiting for enabled source'
        catalog = self.view()[0]
        history = previous['history'] if previous else []
        completed = previous['completed'] if previous else ''
        last_success = previous['lastSuccess'] if previous else None
        if previous is None:
            try:
                saved = read_json(self.data / (kind + '-progress.json'), 8192)
                history = saved.get('history', [])[-8:]
                completed = saved.get('completedRequest', '')
                last_success = saved.get('lastSuccess')
            except (OSError, ValueError, AttributeError):
                pass
        # The installed catalog is the reporting universe. Standalone reviewed
        # imports retain support for a fresh gamelist entry ahead of its cache.
        targets = sorted(catalog.targets.items(), key=lambda item: (item[1] not in approvals, item[1]))
        if not self.use_registry:
            cached = set(catalog.targets.values())
            targets.extend((opaque_id(self.key, target[1]), target) for target in index.keys() - cached)
            targets.sort(key=lambda item: item[1])
        if invalid_providers:
            index_status = 'Provider settings unavailable'
        elif invalid_approvals:
            index_status = 'Invalid approved source data. Metadata discovery can continue.'
        elif stamp[0] is None and kind == 'cheat' and stamp[-1] is None:
            index_status = 'Libretro source index missing'
        elif stamp[0] is None and kind == 'manual':
            index_status = 'No prepared manual index. Internet Archive can search directly.'
        elif kind == 'cheat':
            index_status = 'Libretro candidate index available for validation' if stamp[-1] is not None else 'Reviewed records only'
        else:
            index_status = 'Prepared source index loaded'
        if kind == 'manual' and any(p.get('adapter') == 'retrokit-metadata' for p in providers or ()):
            if stamp[-1] is None:
                index_status += ' RetroKit source index missing.'
        cycle = {'retryAt': 0, 'retries': 0, 'archiveRetryAt': 0, 'catalog': catalog, 'targets': targets, 'index': index, 'position': 0,
                 'request': control['request'], 'completed': completed, 'providers': providers,
                 'approvals': approvals, 'members': members, 'cheatCandidates': None,
                 'invalidApprovals': invalid_approvals, 'invalidProviders': invalid_providers,
                 'searched': 0, 'didSearch': False, 'reasons': {}, 'readiness': {},
                 'manual': control['request'] != completed, 'sourceStamp': stamp,
                 'next': self.clock() + CYCLE_SECONDS, 'history': history, 'state': state, 'outcomes': {},
                 'retrokit': None, 'indexStatus': index_status, 'current': '', 'source': '',
                 'activity': '', 'bytes': 0, 'lastSuccess': last_success}
        if not targets:
            cycle['completed'] = control['request']
        self.cycles[kind] = cycle
        self.progress(kind, state, cycle)
        return cycle

    def source_stamp(self, kind):
        stamps = []
        names = [kind + '-sources.json']
        if self.use_registry:
            names.append(kind + '-providers.json')
            if kind == 'manual':
                names.append('retrokit-sources.json')
            else:
                names.append('cheat-candidates.json')
        for name in names:
            try:
                stamps.append(list(file_stamp((self.root / name).stat())))
            except FileNotFoundError:
                stamps.append(None)
        return stamps

    def tick(self):
        if not self.data.is_dir():
            return
        for kind, (state, cycle) in list(self.pending_reports.items()):
            self.progress(kind, state, cycle)
        for offset in range(len(KINDS)):
            kind = KINDS[(self.turn + offset) % len(KINDS)]
            control = self.control(kind)
            cycle = self.cycles.get(kind)
            changed = control['request'] != (cycle['request'] if cycle else '')
            if not changed and not control['automatic'] and not (cycle and cycle['manual']):
                if cycle is None or cycle['state'] != 'automatic off':
                    if cycle:
                        cycle['state'] = 'automatic off'
                    self.progress(kind, 'automatic off', cycle)
                continue
            if (changed or cycle is None or cycle['catalog'] is not self.view()[0]
                    or cycle['sourceStamp'] != self.source_stamp(kind)
                    or cycle['state'] == 'automatic off'
                    or cycle['position'] >= len(cycle['targets']) and self.clock() >= cycle['next']):
                try:
                    self.guard()
                    cycle = self.start_cycle(kind, control, cycle)
                except Pause as error:
                    self.progress(kind, str(error), cycle)
                    continue
            if cycle['position'] >= len(cycle['targets']):
                cycle['manual'] = False
                continue
            if cycle['retryAt'] > self.clock():
                continue
            if not cycle['manual'] and not control['automatic']:
                continue
            self.turn = (KINDS.index(kind) + 1) % len(KINDS)
            game, target = cycle['targets'][cycle['position']]
            row = cycle['index'].get(target)
            detail = getattr(cycle['catalog'], 'games', {}).get(game, {})
            title = (detail.get('title') if isinstance(detail, dict) else None) or Path(target[1]).stem
            cycle.update(current=str(title).encode('utf-8', errors='replace').decode('utf-8')[:120], source='', activity='')
            try:
                witness = self.guard()
                mode = (witness[2] if isinstance(witness, (tuple, list)) and len(witness) == 3
                        and isinstance(witness[2], str) else '')
                cycle['activity'] = {'clip': 'Video screensaver', 'sleep': 'Sleep',
                                     'resume': 'Resumed menu', 'menu': 'Menu'}.get(mode, '')
                self.progress(kind, 'Checking native content', cycle)
                start = self.clock()
                view = self.view()
                source_stamp = cycle['sourceStamp']
                last = start

                def check(force=False):
                    nonlocal last
                    if kind in self.pending_reports:
                        self.progress(kind, *self.pending_reports[kind])
                    if self.stop.is_set() or self.view() is not view or view[0] is not cycle['catalog']:
                        raise Pause('work interrupted')
                    if self.clock() - start >= WORK_DEADLINE:
                        raise ProviderFailure('Scraper work deadline exceeded', transient=True)
                    if force or self.clock() - last >= 0.20:
                        if self.guard() != witness:
                            raise Pause('cabinet activity changed')
                        current = self.control(kind)
                        if (current['request'] != control['request']
                                or not (current['automatic'] or cycle['manual'])
                                or self.source_stamp(kind) != source_stamp):
                            raise Pause('scraper settings changed')
                        last = self.clock()

                result = self.discover(kind, game, target, row, cycle, check)
            except Pause as error:
                cycle.update(state=str(error), activity='')
                self.progress(kind, str(error), cycle)
                return
            except ProviderFailure as error:
                result = str(error)
                if error.transient and cycle['retries'] < 3:
                    cycle['retries'] += 1
                    delay = max(error.delay, min(900, 5 * 2 ** (cycle['retries'] - 1)))
                    result += f' · retry in {delay} s'
                    cycle.update(retryAt=self.clock() + delay, state=result)
                    self.add_event(cycle, result)
                    self.progress(kind, result, cycle, force=True)
                    return
            except IdentityFailure as error:
                result = str(error)
            except sqlite3.Error:
                result = 'Scraper storage database unavailable'
            except OSError:
                result = 'Scraper storage I/O failed'
            except (ValueError, KeyError):
                result = 'Scraper data invalid'
            cycle.update(retries=0, retryAt=0)
            cycle['position'] += 1
            cycle['searched'] += int(cycle['didSearch'])
            cycle['didSearch'] = False
            outcome = result.split(' · ', 1)[0]
            category = self.outcome_category(outcome)
            cycle['outcomes'][category] = cycle['outcomes'].get(category, 0) + 1
            if category in ('deferred', 'unsupported', 'skipped', 'candidate'):
                reason = outcome if len(cycle['reasons']) < 24 or outcome in cycle['reasons'] else 'Other reasons'
                cycle['reasons'][reason] = cycle['reasons'].get(reason, 0) + 1
            self.add_event(cycle, result)
            if cycle['position'] == len(cycle['targets']):
                cycle['manual'] = False
                cycle['completed'] = control['request']
                cycle['next'] = self.clock() + CYCLE_SECONDS
                result = 'pass complete · ' + result
            cycle['state'] = result
            cycle.update(current='', source='')
            self.progress(kind, result, cycle, force=cycle['position'] == len(cycle['targets']))
            return

    def add_event(self, cycle, result):
        event = {'state': result[:180], 'game': cycle['current'], 'source': cycle['source'],
                 'time': int(self.now())}
        cycle['history'] = [*cycle['history'][-7:], event]

    @staticmethod
    def outcome_category(outcome):
        if outcome == 'stored':
            return 'downloaded'
        if outcome in ('native-reference', 'reused-native'):
            return 'native present'
        if outcome == 'existing supplemental file':
            return 'already acquired'
        if outcome.lower().startswith('no exact '):
            return 'no match'
        if (outcome.startswith(('Provider ', 'Identity ', 'Scraper ', 'Native inventory '))
                or outcome in ('unavailable', 'retry scheduled', 'RetroKit metadata unavailable',
                               'Archive results exceeded review limit', 'Libretro metadata unavailable')):
            return 'deferred'
        if outcome.startswith(('No supported', 'No approved')):
            return 'unsupported'
        if 'candidate' in outcome.lower() or outcome.lower().startswith('ambiguous'):
            return 'candidate'
        return 'deferred'

    def report_source(self, kind, provider):
        cycle = self.cycles.get(kind)
        if cycle is not None:
            cycle['source'] = str(provider)[:64]
            self.progress(kind, 'Checking source', cycle)

    def request_slot(self, check, interval):
        while self.clock() < self.next_request:
            check()
            self.stop.wait(min(0.1, max(0, self.next_request - self.clock())))
        check(True)
        self.next_request = self.clock() + interval

    def network_chunks(self, url, check, limit, *, size=None, fetch=None):
        # The background reader owns the connection only. The admitted worker
        # checks activity while waiting and is the sole writer of scraper state.
        check(True)
        host = urlsplit(url).hostname
        wait = self.rate_limits.get(host, 0) - self.clock()
        if wait > 0:
            raise ProviderFailure('Provider rate limit cooldown', transient=True, delay=int(wait) + 1)
        if self.network_thread is not None and self.network_thread.is_alive():
            raise ProviderFailure('Provider connection still closing', transient=True)
        messages = Queue(maxsize=2)
        cancelled = Event()

        def send(message):
            while not cancelled.is_set():
                try:
                    messages.put(message, timeout=0.1)
                    return True
                except Full:
                    continue
            return False

        def read():
            try:
                with (fetch or self.fetch)(url) as response:
                    if response.status != 200:
                        raise HTTPError(url, response.status, '', response.headers, None)
                    if (response.headers.get('Content-Encoding', 'identity') != 'identity'
                            or size is not None and response.headers.get('Content-Length') not in (None, str(size))):
                        raise ValueError('Unexpected response')
                    remaining = limit
                    while not cancelled.is_set():
                        chunk = response.read1(min(CHUNK, remaining + 1))
                        if len(chunk) > remaining:
                            raise ValueError('Oversized response')
                        if not chunk:
                            if size is not None and remaining:
                                raise ProviderFailure('Provider payload truncated', transient=True)
                            break
                        remaining -= len(chunk)
                        if not send(chunk):
                            return
                send(None)
            except ProviderFailure as error:
                send(error)
            except (OSError, ValueError, HTTPException) as error:
                send(provider_failure(error, self.now()))

        deadline = time.monotonic() + NETWORK_DEADLINE
        self.network_thread = Thread(target=read, name='scraper-network-read', daemon=True)
        self.network_thread.start()
        try:
            while True:
                check()
                if time.monotonic() >= deadline:
                    raise ProviderFailure('Provider transfer deadline exceeded', transient=True)
                try:
                    message = messages.get(timeout=0.1)
                except Empty:
                    continue
                check()
                if message is None or isinstance(message, ProviderFailure):
                    self.network_thread.join(timeout=0.1)
                    if message is None:
                        check(True)
                        return
                    if str(message).startswith('Provider rate limit') or message.delay:
                        self.rate_limits[host] = self.clock() + (message.delay or 60)
                        message.delay = message.delay or 60
                    raise message
                yield message
        finally:
            cancelled.set()

    def metadata(self, url, check, interval):
        self.request_slot(check, interval)
        return b''.join(self.network_chunks(url, check, 1024 * 1024))

    def retrokit_sources(self, check):
        manifest = self.root / 'retrokit-sources.json'
        snapshots = read_json(manifest, 32768)
        if not isinstance(snapshots, dict) or snapshots.keys() - set(RETROKIT_SYSTEMS.values()):
            raise ValueError('Invalid RetroKit source systems')
        sources = {}
        remaining = INDEX_LIMIT
        for system, record in snapshots.items():
            check(True)
            path = sibling(manifest, record['file'], '.tsv')
            pin = record['sha256']
            raw = pinned_bytes(path, pin, min(remaining, 1024 * 1024))
            remaining -= len(raw)
            rows = parse_sources(raw, pin)
            sources[system] = rows, name_index(rows)
        check(True)
        return sources

    def discover(self, kind, game, target, row, cycle, check):
        catalog = cycle['catalog']
        if row is not None:
            return self.process(kind, game, target, row, catalog, check, cycle['sourceStamp'])
        approval = cycle['approvals'].get(target)
        native, _ = self.native_state(kind, game, target, approval or {}, catalog, check)
        if native not in ('missing', 'Native inventory incomplete', 'Native inventory unavailable',
                          'Native inventory unknown'):
            return native
        if self.entry(kind, game, target):
            return 'existing supplemental file'
        if cycle['invalidProviders']:
            return 'Scraper provider settings unavailable'
        if cycle['invalidApprovals'] and not cycle['providers']:
            return 'Scraper approved index invalid'
        detail = getattr(catalog, 'games', {}).get(game, {})
        names = candidate_names(target, detail)
        providers = [p for p in cycle['providers'] or ()
                     if not p['systems'] or target[0] in p['systems']]
        if kind == 'cheat':
            return self.discover_cheat(game, target, approval, names, providers, native, cycle, check)
        return self.discover_manual(game, target, names, detail.get('title'), providers, native, cycle, check)

    def discover_cheat(self, game, target, row, names, providers, native, cycle, check):
        providers = [p for p in providers if p['url'] == LIBRETRO_URL
                     and p['adapter'] in ('cheat-reference', 'libretro-snapshot')]
        if not providers:
            return 'No supported enabled cheat source for this system'
        self.report_source('cheat', providers[0]['id'])
        members = cycle['members'].get((target[0], row['edition'] if row else Path(target[1]).stem), [])
        if members:
            cycle['readiness']['libretro'] = 'Reviewed member index loaded'
            cycle['didSearch'] = True
            selected, reason = select_libretro(row, members, providers)
            if selected and native == 'missing':
                return self.process('cheat', game, target, selected, cycle['catalog'], check, cycle['sourceStamp'])
            edition = row['edition'] if row else Path(target[1]).stem
            member = members[0]['member'] if len(members) == 1 else f'{len(members)} members'
            return (reason or 'Libretro candidate · ' + native) + ' · ' + edition[:80] + ' · ' + member[:90]
        if cycle['cheatCandidates'] is None:
            check(True)
            try:
                cycle['cheatCandidates'] = cheat_candidates(self.root / 'cheat-candidates.json')
            except (OSError, ValueError, TypeError):
                cycle['cheatCandidates'] = {}
            check(True)
        index = cycle['cheatCandidates'].get(target[0])
        if index is None:
            if not cycle['cheatCandidates']:
                cycle['readiness']['libretro'] = 'Candidate index missing or invalid'
            return ('No supported Libretro catalog for this system' if cycle['cheatCandidates']
                    else 'Libretro metadata unavailable')
        cycle['readiness']['libretro'] = 'Pinned catalog validated'
        cycle['didSearch'] = True
        matches = matching_names(index, names)
        stem = Path(target[1]).stem
        if stem in matches:
            return 'Libretro edition-name candidate · exact runtime and rights review required'
        if matches:
            return f'Libretro candidate · {len(matches)} title lead(s); exact runtime and rights review required'
        return 'No exact Libretro catalog title match' if native == 'missing' else native

    def retrokit_candidate(self, target, edition, names, providers, cycle, check):
        if not providers:
            return None
        if cycle['retrokit'] is None:
            try:
                cycle['retrokit'] = self.retrokit_sources(check)
            except (OSError, ValueError, TypeError, KeyError):
                cycle['retrokit'] = {}
        snapshot = cycle['retrokit'].get(RETROKIT_SYSTEMS[target[0]])
        if snapshot is None:
            if not cycle['retrokit']:
                cycle['readiness']['retrokit'] = 'Pinned TSV missing or invalid'
            return 'RetroKit metadata unavailable'
        cycle['readiness']['retrokit'] = 'Pinned TSV validated'
        cycle['didSearch'] = True
        rows, index = snapshot
        matches = {(name, languages, url) for name in matching_names(index, names)
                   for languages, url in rows[name]
                   if any(p['language'] == 'any' or (p['language'] or 'en') in languages for p in providers)}
        if not matches:
            return 'No exact RetroKit name and language match'
        english = {match for match in matches if 'en' in match[1]}
        if english and all(p['language'] in (None, 'en', 'any') for p in providers):
            matches = english
        # Regional/revision-normalized matches are useful leads. Prefer a
        # literal edition when the provider catalog supplies one.
        exact = {match for match in matches if match[0] == edition}
        matches = exact or matches
        name, languages, _ = min(matches)
        state = ('RetroKit ambiguous candidates' if len(matches) > 1 else
                 'RetroKit edition-name candidate' if name == edition else 'RetroKit title candidate')
        return state + ' · rights and retrieval unverified · ' + name[:100] + ' · ' + ','.join(languages)[:40]

    def discover_manual(self, game, target, names, title, providers, native, cycle, check):
        catalog, source_stamp = cycle['catalog'], cycle['sourceStamp']
        edition = manual_edition(target, title)
        retrokit = [p for p in providers if target[0] in RETROKIT_SYSTEMS
                    and p['adapter'] == 'retrokit-metadata' and p['url'] == RETROKIT_URL]
        if retrokit:
            self.report_source('manual', retrokit[0]['id'])
        candidate = self.retrokit_candidate(target, edition, names, retrokit, cycle, check)
        providers = [p for p in providers if p['adapter'] == 'archive-api'
                     and p['url'] == 'https://archive.org/details/arcademanuals']
        if not providers:
            if candidate and candidate.startswith('No exact') and native != 'missing':
                return native
            return candidate or 'No supported enabled manual source for this system'
        query = tuple(dict.fromkeys(name for name in (edition, *names) if name and len(name) <= 200))
        if not query:
            return 'Scraper has no usable title or filename for metadata search'
        stamps = (self.identity_stamps((target[1],))
                  if edition and native == 'missing' and not cycle['invalidApprovals'] else None)
        if cycle['archiveRetryAt'] > self.clock():
            return (candidate if candidate and 'candidate' in candidate else
                    'Provider Archive metadata temporarily deferred after connection failure')
        saw_candidate = False
        search_limited = False
        for provider in providers:
            self.report_source('manual', provider['id'])
            interval = max(REQUEST_INTERVAL, 60 / (provider['rate_limit'] or 12))
            request = build_request(dict(provider, capability='manual', enabled=True,
                                         access_status='api_metadata_only'), query[0], target[0], aliases=query[1:])
            try:
                search = parse_response(self.metadata(request, check, interval),
                                        provider_id=provider['id'], game_id=game)
                cycle['readiness']['archive'] = 'Metadata connection verified'
                cycle['didSearch'] = True
                if search['start'] or search['total'] != len(search['candidates']) or search['total'] > MAX_RESULTS:
                    search_limited = True
                    continue
                keys = {discovery_key(name) for name in names}
                def related(hit):
                    heading = hit['title'] or ''
                    heading = re.sub(r'(?i)^(?:player )?(?:instruction )?manual\s*[-:]+\s*|'
                                     r'(?i:\s+(?:-\s*)?(?:player |instruction )?manual$)', '', heading)
                    return discovery_key(heading) in keys
                saw_candidate |= any(related(hit) for hit in search['candidates'])
                hits = [hit for hit in search['candidates']
                        if stamps is not None and manual_title(hit['title'], edition)]
                if len(hits) > 4:
                    return 'ambiguous Archive results'
                items, fallback = [], []
                for hit in hits:
                    identifier = hit['identifier']
                    metadata = decode_metadata(self.metadata('https://archive.org/metadata/' + identifier,
                                                             check, interval))
                    language = provider['language'] or 'en'
                    item = licensed_manual(metadata, identifier, target[0], edition,
                                           'en' if language == 'any' else language)
                    if item and approved_url('manual', item['url']):
                        items.append(item)
                    elif language == 'any':
                        item = licensed_manual(metadata, identifier, target[0], edition, None)
                        if item and approved_url('manual', item['url']):
                            fallback.append(item)
                items = items or fallback
            except ValueError as error:
                cycle['readiness']['archive'] = 'Provider metadata invalid'
                raise ProviderFailure('Provider metadata invalid', transient=True) from error
            except ProviderFailure as error:
                cycle['readiness']['archive'] = str(error)
                if cycle['retries'] >= 3 or not error.transient:
                    cycle['archiveRetryAt'] = self.clock() + max(60, error.delay)
                    if candidate and 'candidate' in candidate:
                        return candidate
                raise
            if len(items) > 1:
                return 'ambiguous licensed Archive manuals'
            if len(items) == 1:
                if self.identity_stamps((target[1],)) != stamps:
                    raise Pause('edition changed during discovery')
                row = dict(system=target[0], edition=edition, items=[(items[0], interval)])
                return self.process('manual', game, target, row, catalog, check, source_stamp,
                                    automatic_source=True, discovered_stamps=stamps)
        if search_limited:
            return 'Archive results exceeded review limit'
        if saw_candidate:
            return 'Archive candidate · rights, identity or file unresolved'
        if candidate and not candidate.startswith('No exact'):
            return candidate
        return 'No exact Archive metadata match' if native == 'missing' else native

    def identity_hash(self, path, check):
        try:
            return self.file_hash(Path(path), check, limit=IDENTITY_LIMIT)
        except OSError as error:
            raise IdentityFailure('Identity file unavailable') from error

    def file_hash(self, path, check, *, limit=256 * 1024 * 1024):
        with regular_file(path) as (stream, stamp):
            if stamp[2] > limit:
                raise IdentityFailure('Identity file exceeds verification limit')
            key = path, stamp
            if key in self.hashes:
                return self.hashes[key]
            hasher = hashlib.sha256()
            while chunk := stream.read(CHUNK):
                check()
                hasher.update(chunk)
            if stamp != file_stamp(os.fstat(stream.fileno())):
                raise IdentityFailure('Identity file changed')
        with regular_file(path) as (_, visible):
            if visible != stamp:
                raise IdentityFailure('Identity file replaced')
        if len(self.hashes) >= 1024:
            self.hashes.clear()
        self.hashes[key] = hasher.hexdigest()
        return self.hashes[key]

    def native_state(self, kind, game, target, row, catalog, check):
        # Membership and document evidence come from the fresh native gamelist.
        projection = SimpleNamespace(saved_native=catalog.saved_native,
                                     games={game: True}, targets={game: target})
        result = installed_document_inventory(projection, game, target,
                                              'nativeManual' if kind == 'manual' else 'nativeTips',
                                              check, self.gamelists[kind])
        if result.state in ('unknown', 'incomplete'):
            return 'Native inventory ' + result.state, None
        if result.state != 'missing' or kind == 'manual' or not row.get('nativeScopes'):
            return result.state, result.witness
        scope_stamps = {}
        try:
            for name, scope in row['nativeScopes'].items():
                fd = directory(Path(name))
                try:
                    stamp = file_stamp(os.fstat(fd))
                    unrelated, matching = set(scope['unrelated']), set(scope['matching'])
                    with os.scandir(fd) as entries:
                        for entry in entries:
                            check()
                            if entry.name in matching:
                                return 'native-reference', None
                            if entry.name not in unrelated or not entry.is_file(follow_symlinks=False):
                                return 'Native inventory incomplete', None
                    with regular_directory(Path(name)) as current:
                        if stamp != current or stamp != file_stamp(os.fstat(fd)):
                            return 'Native inventory incomplete', None
                    scope_stamps[name] = list(stamp)
                finally:
                    os.close(fd)
        except (OSError, ValueError):
            return 'Native inventory unavailable', None
        return 'missing', {**result.witness, 'cheats': scope_stamps}

    def process(self, kind, game, target, row, catalog, check, source_stamp, *,
                automatic_source=False, discovered_stamps=None):
        approval = hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()
        native, witness = self.native_state(kind, game, target, row, catalog, check)
        if native != 'missing':
            return native
        if self.entry(kind, game, target, None if automatic_source else approval):
            return 'existing supplemental file'
        expected_digests = [(target[1], row.get('romSha256'))]
        if kind == 'cheat':
            expected_digests.extend(row['runtime']['files'].items())
        stamps = self.identity_stamps(dict(expected_digests))
        if discovered_stamps is not None and discovered_stamps != stamps:
            raise Pause('edition changed during discovery')
        identity_digests = {}
        for path, expected in expected_digests:
            if path not in identity_digests:
                identity_digests[path] = self.identity_hash(path, check)
            if expected is not None and expected != identity_digests[path]:
                return 'Identity edition changed' if path == target[1] else 'Identity runtime changed'
        if self.identity_stamps(stamps) != stamps:
            raise Pause('identity changed')

        def still_missing():
            nonlocal witness
            if self.source_stamp(kind) != source_stamp or self.identity_stamps(stamps) != stamps:
                return False
            native, witness = self.native_state(kind, game, target, row, catalog, check)
            return native == 'missing'

        failure = None
        for item, interval in row['items']:
            if not automatic_source:
                self.report_source(kind, provider_id(kind, item))
            try:
                cached = self.archive_payload(game, target, item) if automatic_source else None
                digest, size, stamp, public, downloaded = self.retrieve(
                    kind, row, item, check, still_missing, interval, cached=cached)
            except ProviderFailure as error:
                if error.transient:
                    raise
                failure = error
                continue
            except ValueError:
                failure = ProviderFailure('Provider payload validation failed')
                continue
            self.record(kind, game, target, 'stored', approval, digest, size, public,
                        {'payload': stamp, 'identity': stamps, 'source': source_stamp[0], 'native': witness,
                         **({'policy': MANUAL_POLICY, 'archiveSha1': item['sha1'],
                             'romSha256': identity_digests[target[1]]}
                            if automatic_source else {})})
            if not downloaded:
                return 'existing supplemental file'
            if (cycle := self.cycles.get(kind)) is not None:
                cycle['bytes'] += size
                cycle['lastSuccess'] = int(self.now())
            return 'stored'
        if failure:
            raise failure
        return 'No approved provider item'

    def record(self, kind, game, target, state, approval, digest=None, size=None, public=None, stamp=None,
               retry=0, ready=0):
        with self.database() as db:
            db.execute('INSERT OR REPLACE INTO results VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                       (kind, game, json.dumps(target), state, approval, digest, size,
                        json.dumps(public), json.dumps(stamp), retry, ready))

    def payload(self, digest):
        return self.payload_dir / (digest + '.content')

    def archive_payload(self, game, target, item):
        with self.database() as db:
            record = db.execute(
                "SELECT digest, stamp FROM results WHERE kind='manual' AND game=? "
                "AND target=? AND state='stored' AND size=?", (game, json.dumps(target), item['bytes'])
            ).fetchone()
        if record and digest_field(record[0]):
            receipt = json.loads(record[1])
            if isinstance(receipt, dict) and receipt.get('archiveSha1') == item['sha1']:
                try:
                    with regular_file(self.payload(record[0])) as (_, stamp):
                        if list(stamp) == receipt.get('payload'):
                            return record[0]
                except OSError:
                    pass

    def retrieve(self, kind, row, item, check, missing, interval, *, cached=None):
        digest, size = item.get('sha256') or cached, item['bytes']
        path = self.payload(digest) if digest else None
        stage = self.payload_dir / STAGE
        if self.storage is None:
            stage.unlink(missing_ok=True)
        source = path
        staging = False
        downloaded = path is None or not path.exists()
        try:
            if downloaded:
                check(True)
                if self.storage is None:
                    self.local_budget(size, check)
                self.request_slot(check, interval)
                if not missing():
                    raise Pause('native inventory changed')
                check(True)
                source = stage
                staging = True
                writer = self.storage.stage(size) if self.storage else self.local_stage(stage)
                with writer as stream, closing(self.network_chunks(item['url'], check, size, size=size)) as chunks:
                    for chunk in chunks:
                        stream.write(chunk)
            if self.storage is not None:
                self.storage.verify()
            actual = self.file_hash(source, check)
            if digest is not None and actual != digest:
                raise ValueError('Source hash mismatch')
            if 'sha1' in item:
                checksum = hashlib.sha1()
                with regular_file(source) as (stream, _):
                    while chunk := stream.read(CHUNK):
                        check()
                        checksum.update(chunk)
                if checksum.hexdigest() != item['sha1']:
                    raise ValueError('Archive file checksum mismatch')
                digest = actual
                path = self.payload(digest)
            with regular_file(source) as (stream, stamp):
                if stamp[2] != size:
                    raise ValueError('Wrong source size')
                if kind == 'manual':
                    if stream.read(5) != b'%PDF-':
                        raise ValueError('Not a PDF')
                    stream.seek(max(0, size - 1024))
                    if not stream.read().rstrip().endswith(b'%%EOF'):
                        raise ValueError('Incomplete PDF')
                    public = {'edition': row['edition'], 'source': item['source'], 'rights': item['rights'],
                              'readability': item['validationEvidence']}
                else:
                    payload = stream.read(size).decode('utf-8-sig')
                    labels = (parse_member('libretro-snapshot', item['member'], row['runtime'], payload)
                              if item.get('adapter') == 'libretro-snapshot' else parse_cht(payload, imported=True))
                    if not labels:
                        raise ValueError('Unsupported cheat file')
                    runtime = row['runtime']
                    public = {key: runtime[key] for key in ('emulator', 'emulatorVersion', 'core',
                                                           'coreVersion', 'region', 'revision')}
                    public.update(system=row['system'], format='retroarch-cht', labels=labels,
                                  instructions=['Review the matched cheat descriptions below.'],
                                  source=item['source'], provenance=item['rights'], supplemental=True)
                    if item.get('adapter') == 'libretro-snapshot':
                        public['provenance'] = (f"{item['attribution']} · {item['rights']} · "
                                                f"Libretro {item['commit']}/{item['member']} · "
                                                f"{item['rightsEvidence']}")
            if not missing():
                raise Pause('native inventory changed')
            check(True)
            if staging:
                if self.storage is not None:
                    self.storage.publish(digest)
                    staging = False
                else:
                    disk = shutil.disk_usage(self.payload_dir)
                    if not has_headroom(disk.free, disk.total, RESERVE):
                        raise OSError('Destination free-space floor reached')
                    stage.replace(path)
                    fd = directory(self.payload_dir)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
            if self.storage is not None:
                self.storage.verify()
            with regular_file(path) as (_, stamp):
                return digest, size, stamp, public, downloaded
        finally:
            if self.storage is None:
                stage.unlink(missing_ok=True)
            elif staging:
                self.storage.abort()

    def local_budget(self, size, check):
        used = 0
        with os.scandir(self.payload_dir) as entries:
            for entry in entries:
                check()
                if entry.name.endswith('.content'):
                    info = entry.stat(follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode):
                        raise ValueError('Invalid storage entry')
                    used += info.st_size
        disk = shutil.disk_usage(self.payload_dir)
        if used + size > BUDGET or not has_headroom(disk.free, disk.total, size + RESERVE):
            raise OSError('Storage budget or free-space floor reached')

    @staticmethod
    @contextmanager
    def local_stage(path):
        with path.open('xb') as stream:
            yield stream
            stream.flush()
            os.fsync(stream.fileno())

    @staticmethod
    def identity_stamps(paths):
        stamps = {}
        for path in paths:
            try:
                with regular_file(Path(path)) as (_, stamp):
                    stamps[path] = list(stamp)
            except (OSError, ValueError) as error:
                raise IdentityFailure('Identity file unavailable') from error
        return stamps

    def entry(self, kind, game, target, approval=None):
        try:
            if not (self.data / 'scrapers.sqlite').is_file():
                return None
            uri = (self.data / 'scrapers.sqlite').absolute().as_uri() + '?mode=ro'
            with closing(sqlite3.connect(uri, uri=True, timeout=0.2)) as db:
                result = db.execute("""SELECT approval,digest,size,public,stamp FROM results
                    WHERE kind=? AND game=? AND target=? AND state='stored'""",
                                    (kind, game, json.dumps(target))).fetchone()
            if not result or approval is not None and result[0] != approval:
                return None
            if not digest_field(result[1]):
                return None
            receipt = json.loads(result[4])
            if 'policy' in receipt:
                source_current = kind == 'manual' and receipt['policy'] == MANUAL_POLICY
            else:
                approved_source = self.source_stamp(kind)[0]
                source_current = approved_source is not None and approved_source == receipt['source']
            if (not source_current
                    or receipt['identity'] != self.identity_stamps(receipt['identity'])
                    or not document_witness_current(receipt['native'])):
                return None
            for name, expected in receipt['native'].get('cheats', {}).items():
                with regular_directory(Path(name)) as current:
                    if list(current) != expected:
                        return None
            if self.storage is not None:
                self.storage.verify()
            path = self.payload(result[1])
            with regular_file(path) as (_, stamp):
                if list(stamp) != receipt['payload']:
                    return None
            return path, result[2], json.loads(result[3]), stamp
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
            return None

    def manual(self, game, target):
        if result := self.entry('manual', game, target):
            path, size, public, _ = result
            return Manual(path, size, **public)


@contextmanager
def regular_directory(path):
    fd = directory(path)
    try:
        yield file_stamp(os.fstat(fd))
    finally:
        os.close(fd)


GUIDE_CATALOG = 'https://query.wikidata.org/sparql'
GUIDE_REPO = 'https://api.github.com/repos/icemantraveler/mkksg/contents/non_mk/streetfighter/sf2'
GUIDE_REPO_FILE = 'non_mk/streetfighter/sf2/1991_sf2tww.htm'
GUIDE_BATCH = 12
GUIDE_RESULT_LIMIT = 96
GUIDE_REFRESH = 30 * 86400
GUIDE_RECHECK = 7 * 86400
GUIDE_SOURCE = 'Wikidata P9075'
GUIDE_DB_LIMIT = 2 * 1024 * 1024
GUIDE_FREE_RESERVE = 12 * 1024 * 1024
# With cache spill disabled, allow the database's full page set, eight
# bytes per journal record and sector-aligned journal header/padding.
GUIDE_JOURNAL_LIMIT = GUIDE_DB_LIMIT + 256 * 1024
GUIDE_PLATFORMS = {
    'nes': 'Q172742', 'gb': 'Q186437', 'dreamcast': 'Q184198', 'megadrive': 'Q10676',
    'snes': 'Q183259', 'gba': 'Q188642', 'gbc': 'Q203992', 'n64': 'Q184839',
    'psx': 'Q10677', 'mastersystem': 'Q209868', 'gamegear': 'Q751719', 'saturn': 'Q200912',
}


class GuideStorageDeferred(OSError):
    pass


class DenseGuideResults(ValueError):
    pass


def open_guide_metadata(url, *, query=None):
    if (url, query is None) not in ((GUIDE_REPO, True), (GUIDE_CATALOG, False)):
        raise ValueError('Unknown guide metadata endpoint')
    headers = {'User-Agent': 'Arcade-Companion/1 (local guide catalog discovery)',
               'Accept-Encoding': 'identity', 'Accept': 'application/json'}
    data = None
    if query is not None:
        encoded = 'query=' + quote(query, safe='')
        headers['Accept'] = 'application/sparql-results+json'
        if len(encoded) <= 1800:
            url += '?' + encoded
        else:
            data = encoded.encode('ascii')
    return build_opener(ProxyHandler({}), NoGuideRedirect()).open(
        Request(url, data=data, headers=headers), timeout=NETWORK_TIMEOUT)


class NoGuideRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def guide_title(detail):
    title = detail.get('title')
    return title if field(title, 200) and title != 'Untitled' else ''


def guide_binding(target, title):
    # Version the matching policy so earlier private observations are rechecked.
    return hashlib.sha256(json.dumps([2, target, title, GUIDE_PLATFORMS.get(target[0])]).encode()).digest()


def guide_catalog_request(names):
    values = ' '.join(json.dumps(name, ensure_ascii=False) + '@en' for name in sorted(names))
    query = (
        'SELECT DISTINCT ?name ?item ?guide ?platform WHERE { '
        f'VALUES ?name {{ {values} }} '
        '{ ?item rdfs:label ?name } UNION { ?item skos:altLabel ?name } '
        '?item wdt:P9075 ?guide . OPTIONAL { ?item wdt:P400 ?platform } '
        f'}} LIMIT {GUIDE_RESULT_LIMIT + 1}'
    )
    return query


def guide_catalog_rows(body, names):
    rows = json.loads(body)['results']['bindings']
    if not isinstance(rows, list):
        raise ValueError('Invalid guide metadata batch')
    if len(rows) > GUIDE_RESULT_LIMIT:
        raise DenseGuideResults('Incomplete guide metadata batch')
    matches = defaultdict(dict)
    for row in rows:
        name = row['name']['value']
        item = row['item']['value']
        article = row['guide']['value']
        platform = row.get('platform', {}).get('value', '')
        entity = r'http://www\.wikidata\.org/entity/(Q[1-9][0-9]{0,15})'
        if (name not in names or not re.fullmatch(entity, item)
                or not isinstance(article, str)
                or platform and not re.fullmatch(entity, platform)):
            raise ValueError('Unexpected guide catalog binding')
        url = 'https://strategywiki.org/wiki/' + quote(article.replace(' ', '_'), safe='') if len(article) <= 150 else ''
        try:
            guide_url('StrategyWiki', url, '')
        except ValueError:
            # The catalog may index routes outside the signed article policy.
            matches[name].setdefault((item, ''), set()).add(platform)
            continue
        matches[name].setdefault((item, url), set()).add(platform)
    return matches


def guide_observation(platform, title, matches):
    if not platform:
        return 'unsupported platform', ''
    if not title:
        return 'no usable title', ''
    if not matches:
        return 'no catalog match', ''
    entity = 'http://www.wikidata.org/entity/' + platform
    same_platform = [(item, url) for (item, url), platforms in matches.items() if entity in platforms]
    if not same_platform:
        return 'no exact platform', ''
    if len(same_platform) != 1 or any(not platforms - {''} for platforms in matches.values()):
        return 'ambiguous', ''
    item, url = same_platform[0]
    if not url:
        return 'unsupported route', ''
    return 'catalog-linked', json.dumps([item.rsplit('/', 1)[-1], platform, url], separators=(',', ':'))


class GuideDiscovery:
    """Private, restartable metadata sweep using installed scraper admission."""

    def __init__(self, worker, index):
        self.worker = worker
        self.index = index
        self.catalog = None
        self.targets = None
        self.exhausted = False
        self.pending = []
        self.batch_size = GUIDE_BATCH
        self.next_batch = 0
        self.state = 'queued'
        self.outcomes = {}
        self.retry_at = None
        self.repo_blocked = False
        self.repo_key = 'https://icemantraveler.github.io/mkksg/' + GUIDE_REPO_FILE
        self.path = worker.data / 'guide-discovery-v1.sqlite'
        reviewed, _ = index.rows.get(('fbneo', 'sf2'), {}).get(self.repo_key, ('', {}))
        self.repo_source = 'MKKomplete:' + str(reviewed)
        self.repo_due = 0 if reviewed else float('inf')
        try:
            with closing(sqlite3.connect(self.path.absolute().as_uri() + '?mode=ro', uri=True,
                                         timeout=0.2)) as db:
                previous = db.execute(
                    'SELECT state FROM checks WHERE source = ?', (self.repo_source,)).fetchone()
            self.repo_blocked = previous is not None and previous[0] in ('broken', 'changed')
        except sqlite3.Error:
            pass

    def links(self, target, detail):
        links = [row for row in self.index.links(target, detail)
                 if not (self.repo_blocked and unquote(row['url']) == self.repo_key)]
        game = detail.get('id')
        platform = GUIDE_PLATFORMS.get(target[0]) if target else None
        if not game or not platform or not (title := guide_title(detail)):
            return links
        try:
            with closing(sqlite3.connect(self.path.absolute().as_uri() + '?mode=ro', uri=True,
                                         timeout=0.05)) as db:
                result = db.execute("""SELECT provenance FROM discovery
                    WHERE game=? AND binding=? AND due>? AND state='catalog-linked'""",
                                    (game, guide_binding(target, title), int(self.worker.now()))).fetchone()
            if result:
                item, observed_platform, url = json.loads(result[0])
                guide_url('StrategyWiki', url, target[0])
                if (observed_platform == platform and re.fullmatch(r'Q[1-9][0-9]{0,15}', item)
                        and urlsplit(url).path.count('/') == 2
                        and unquote(url) not in native_guide_urls(detail)
                        and all(unquote(row['url']) != unquote(url) for row in links)):
                    links.append(dict(title='StrategyWiki guide', url=url, provider='StrategyWiki',
                                      kind='gameplay', language='en', status='catalog-linked'))
        except (sqlite3.Error, TypeError, ValueError, RecursionError):
            pass
        return links

    def progress(self):
        catalog = self.worker.view()[0]
        outcomes = self.outcomes if catalog is self.catalog else {}
        checked = sum(outcomes.values())
        total = len(catalog.targets)
        return dict(state=self.state, total=total, checked=checked, pending=total - checked,
                    catalogLinked=outcomes.get('catalog-linked', 0), outcomes=outcomes,
                    retryAt=self.retry_at)

    def storage_budget(self):
        # Before a write, reserve full budgets for both files. Already
        # allocated bytes count against free space as an extra margin.
        path = self.path
        for file, limit in ((path, GUIDE_DB_LIMIT),
                            (path.with_suffix('.sqlite-journal'), GUIDE_JOURNAL_LIMIT)):
            if file.exists() and file.stat().st_size > limit:
                raise GuideStorageDeferred('Guide database or journal exceeds overlay cap')
        if any(path.with_suffix(suffix).exists() for suffix in ('.sqlite-wal', '.sqlite-shm')):
            raise GuideStorageDeferred('Unexpected guide database sidecar')
        space = os.statvfs(path.parent)
        if space.f_bavail * space.f_frsize < GUIDE_FREE_RESERVE + GUIDE_DB_LIMIT + GUIDE_JOURNAL_LIMIT:
            raise GuideStorageDeferred('Guide overlay free-space reserve')

    @contextmanager
    def database(self, check=None):
        self.storage_budget()
        # The installed helper limits access to the web UID. This worker alone
        # writes the database. Request threads use short read-only connections.
        with closing(sqlite3.connect(self.path, timeout=0.2)) as db:
            if db.execute('PRAGMA journal_mode').fetchone()[0] != 'delete':
                raise GuideStorageDeferred('Unexpected guide database journal mode')
            db.execute('PRAGMA cache_spill = OFF')
            pages = GUIDE_DB_LIMIT // db.execute('PRAGMA page_size').fetchone()[0]
            if db.execute(f'PRAGMA max_page_count = {pages}').fetchone()[0] != pages:
                raise GuideStorageDeferred('Guide database exceeds overlay cap')
            db.execute('BEGIN')
            db.execute("""CREATE TABLE IF NOT EXISTS discovery (
                game TEXT PRIMARY KEY, binding TEXT NOT NULL, checked INTEGER NOT NULL,
                due INTEGER NOT NULL, state TEXT NOT NULL, provenance TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS checks (
                source TEXT PRIMARY KEY, due INTEGER NOT NULL, baseline TEXT NOT NULL, state TEXT NOT NULL
            )""")
            if check is not None:
                check(True)
            db.commit()
            yield db

    def check(self, view, witness):
        if self.worker.guard() != witness or self.worker.view() is not view:
            raise Pause('guide discovery interrupted')

    def fetch(self, url, check, *, query=None):
        self.worker.request_slot(check, 10)
        return b''.join(self.worker.network_chunks(
            url, check, 512 * 1024, fetch=lambda destination: open_guide_metadata(destination, query=query)))

    def revalidate_repo(self, db, check, now):
        previous = db.execute(
            'SELECT due, baseline, state FROM checks WHERE source = ?', (self.repo_source,)).fetchone()
        due, baseline, state = previous or (0, '', '')
        self.repo_blocked = state in ('broken', 'changed')
        if due > now:
            self.repo_due = due
            return False
        try:
            rows = json.loads(self.fetch(GUIDE_REPO, check))
            if not isinstance(rows, list) or len(rows) >= 1000:
                raise ValueError('Incomplete guide repository listing')
            files = [row for row in rows if row['path'] == GUIDE_REPO_FILE]
            if not files:
                state = 'broken'
            else:
                item, = files
                sha = item['sha']
                if item['type'] != 'file' or not re.fullmatch(r'[a-f0-9]{40}', sha):
                    raise ValueError('Unexpected guide repository entry')
                if not baseline and state in ('broken', 'changed'):
                    state = 'changed'
                else:
                    baseline = baseline or sha
                    state = 'present' if sha == baseline else 'changed'
            delay = GUIDE_RECHECK
        except (ProviderFailure, ValueError, TypeError, AttributeError, KeyError, RecursionError) as error:
            delay = max(900, getattr(error, 'delay', 0))
        check(True)
        self.storage_budget()
        db.execute('INSERT OR REPLACE INTO checks VALUES (?, ?, ?, ?)',
                   (self.repo_source, now + delay, baseline, state))
        check(True)
        db.commit()
        self.repo_due = now + delay
        self.repo_blocked = state in ('broken', 'changed')
        return True

    def tick(self):
        try:
            self.sweep()
        except Pause:
            self.state = 'paused'
            raise
        except (GuideStorageDeferred, OSError, sqlite3.Error):
            self.state = 'storage deferred'
            self.retry_at = int(self.worker.now()) + 60
            self.next_batch = self.worker.clock() + 60

    def automatic(self):
        try:
            return self.worker.control('manual').get('automatic') is True
        except (OSError, ValueError, AttributeError) as error:
            raise Pause('guide source settings unavailable') from error

    def sweep(self):
        worker = self.worker
        now = int(worker.now())
        if not self.automatic():
            self.state = 'automatic off'
            self.retry_at = None
            return
        if self.state == 'automatic off':
            self.next_batch = 0
        if not worker.data.is_dir():
            self.state = 'storage deferred'
            self.retry_at = None
            return
        if worker.clock() < self.next_batch:
            return
        witness = worker.guard()
        view = worker.view()
        catalog = view[0]

        last = worker.clock()

        def check(force=False):
            nonlocal last
            if worker.stop.is_set() or worker.view() is not view:
                raise Pause('guide discovery interrupted')
            if force or worker.clock() - last >= 0.20:
                self.check(view, witness)
                if not self.automatic():
                    raise Pause('guide discovery disabled')
                last = worker.clock()

        self.next_batch = worker.clock() + 2
        with self.database(check) as db:
            self.state = 'scanning'
            self.retry_at = None
            if catalog is not self.catalog:
                self.targets = None
                self.exhausted = False
                self.pending = []
                self.batch_size = GUIDE_BATCH
                obsolete = [(game,) for game, binding in db.execute('SELECT game, binding FROM discovery')
                            if game not in catalog.targets or binding != guide_binding(
                                catalog.targets[game], guide_title(catalog.games[game]))]
                check(True)
                db.executemany('DELETE FROM discovery WHERE game = ?', obsolete)
                check(True)
                db.commit()
                self.refresh_outcomes(db)
                self.catalog = catalog
            if now >= self.repo_due and self.revalidate_repo(db, check, now):
                return
            retry = db.execute('SELECT due FROM checks WHERE source = ?', (GUIDE_SOURCE,)).fetchone()
            if retry and retry[0] > now:
                self.defer_provider(retry[0], now)
                return
            if not self.pending:
                self.pending = self.next_games(db, catalog, now)
            batch = self.pending[:self.batch_size]
            if not batch:
                self.complete_if_exhausted()
                return
            names = {title for _, _, platform, title in batch if platform and title}
            dense = False
            try:
                matches = (guide_catalog_rows(
                    self.fetch(GUIDE_CATALOG, check, query=guide_catalog_request(names)), names)
                    if names else {})
            except DenseGuideResults:
                if len(names) > 1:
                    self.batch_size = len(batch) // 2
                    return
                # An incomplete single-title response supplies no link.
                matches, dense = {}, True
            except (ProviderFailure, ValueError, TypeError, AttributeError, KeyError, RecursionError) as error:
                # Preserve the most recent completed observation during outages.
                check(True)
                self.storage_budget()
                retry_at = now + max(120, getattr(error, 'delay', 0))
                db.execute('INSERT OR REPLACE INTO checks VALUES (?, ?, ?, ?)',
                           (GUIDE_SOURCE, retry_at, '', 'deferred'))
                check(True)
                db.commit()
                self.defer_provider(retry_at, now)
                return
            check(True)
            self.storage_budget()
            for game, binding, platform, title in batch:
                state, provenance = guide_observation(platform, title, matches.get(title, {}))
                delay = GUIDE_REFRESH
                if dense and platform and title:
                    state, delay = 'catalog results truncated', 86400
                db.execute('INSERT OR REPLACE INTO discovery VALUES (?, ?, ?, ?, ?, ?)',
                           (game, binding, now, now + delay, state, provenance))
            db.execute('DELETE FROM checks WHERE source = ?', (GUIDE_SOURCE,))
            check(True)
            db.commit()
            del self.pending[:len(batch)]
            if not self.pending:
                self.batch_size = GUIDE_BATCH
                self.complete_if_exhausted()
            self.refresh_outcomes(db)

    def complete_if_exhausted(self):
        if self.exhausted:
            self.state = 'complete'
            self.next_batch = self.worker.clock() + 300

    def refresh_outcomes(self, db):
        self.outcomes = dict(db.execute('SELECT state, count(*) FROM discovery GROUP BY state'))

    def defer_provider(self, retry_at, now):
        self.state = 'provider deferred'
        self.retry_at = retry_at
        self.next_batch = self.worker.clock() + min(30, retry_at - now)

    def next_games(self, db, catalog, now):
        if self.targets is None:
            self.targets = iter(catalog.targets.items())
            self.exhausted = False
        batch = []
        for _ in range(GUIDE_BATCH):
            entry = next(self.targets, None)
            if entry is None:
                self.targets = None
                self.exhausted = True
                break
            game, target = entry
            title = guide_title(catalog.games[game])
            binding = guide_binding(target, title)
            cached = db.execute('SELECT binding, due FROM discovery WHERE game = ?', (game,)).fetchone()
            if not cached or cached[0] != binding or cached[1] <= now:
                batch.append((game, binding, GUIDE_PLATFORMS.get(target[0]), title))
        return batch
