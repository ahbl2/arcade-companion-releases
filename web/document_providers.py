"""Private document provider configuration. This module has no network client."""
import argparse
import json
import re
import secrets
import sqlite3
from contextlib import closing, contextmanager
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

from persistent_state import QUEUE_MARKER, add_arguments, selected_state

SEED = Path(__file__).resolve().parent / 'config' / 'document-providers-v1.json'
# Exact metadata destinations, independent of editable records and seed migrations.
DESTINATIONS = {
    'official-api': {'https://www.screenscraper.fr/'},
    'archive-api': {'https://archive.org/details/arcademanuals'},
    'retrokit-metadata': {'https://archive.org/details/retrokit-manuals'},
    'catalog-index': {
        'https://www.gamesdatabase.org/all_manuals',
        'https://www.progettosnaps.net/',
        'https://www.arcade-museum.com/manuals',
        'https://www.replacementdocs.com/',
        'https://arcarc.xmission.com/archive/',
        'https://arcadertfm.com/',
    },
    'fixture': {'https://fixture.test/'},
}
CHEAT_SEEDS = (
    ('libretro-database', 'Libretro Database', 'https://github.com/libretro/libretro-database'),
    ('fbneo-cheats', 'FBNeo Cheats', 'https://github.com/finalburnneo/FBNeo-cheats'),
    ('pugsy-mame', 'Pugsy MAME', 'https://www.mamecheat.co.uk/'),
    ('gamehacking', 'GameHacking', 'https://gamehacking.org/'),
    ('neoseeker', 'Neoseeker', 'https://www.neoseeker.com/'),
)
DESTINATIONS['cheat-reference'] = {url for _, _, url in CHEAT_SEEDS}
DESTINATIONS.update({
    'libretro-snapshot': {CHEAT_SEEDS[0][2]},
    'fbneo-snapshot': {CHEAT_SEEDS[1][2]},
    'pugsy-xml-snapshot': {CHEAT_SEEDS[2][2]},
})
CAPABILITIES = {
    'manual': ('official-api', 'archive-api', 'retrokit-metadata', 'catalog-index', 'fixture'),
    'cheat': ('cheat-reference', 'fixture', 'libretro-snapshot', 'fbneo-snapshot', 'pugsy-xml-snapshot'),
}
ACCESS_STATUSES = (
    'unreviewed', 'written_permission_required', 'api_metadata_only',
    'written_permission_verified', 'native_only', 'no_mirroring',
)
DEFAULTS = dict(capability='manual', systems=[], language=None, rate_limit=None, credential_ref=None,
                enabled=False, access_notes='', access_status='unreviewed', access_evidence='')


def destination_approved(record):
    adapter = record.get('adapter')
    url = record.get('url')
    return isinstance(adapter, str) and isinstance(url, str) and url in DESTINATIONS.get(adapter, ())


def access_allows_enablement(record):
    adapter = record.get('adapter')
    status = record.get('access_status')
    evidence = record.get('access_evidence')
    if (not destination_approved(record)
            or record.get('id') == 'screenscraper' or adapter == 'official-api'
            or adapter not in CAPABILITIES.get(str(record.get('capability')), ())
            or status not in ACCESS_STATUSES or not isinstance(evidence, str)):
        return False
    if adapter == 'fixture':
        return status != 'written_permission_verified' or bool(evidence.strip())
    if adapter in ('archive-api', 'retrokit-metadata') or (
            adapter == 'cheat-reference' and record['url'] == CHEAT_SEEDS[0][2]
            and status == 'api_metadata_only'):
        return status == 'api_metadata_only'
    return status == 'written_permission_verified' and bool(evidence.strip())


def candidate_url(url):
    if (not isinstance(url, str) or len(url) > 2048
            or any(char.isspace() or ord(char) < 32 for char in url)):
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return False
    if host:
        try:
            ip_address(host)
            return False
        except ValueError:
            pass
    return bool(
        parts.scheme == 'https' and host and '.' in host and parts.netloc == host
        and port is None and not parts.username and not parts.password
        and not parts.query and not parts.fragment and '\\' not in url
    )


def validate(record):
    for key, limit in (('name', 120), ('access_notes', 2000), ('access_evidence', 2000)):
        value = record.get(key)
        if (not isinstance(value, str) or len(value) > limit
                or (key == 'name' and not value.strip())
                or any(ord(char) < 32 for char in value)):
            raise ValueError(f'Invalid {key}')
    adapter, url = record.get('adapter'), record.get('url')
    if not isinstance(adapter, str) or not isinstance(url, str) or not candidate_url(url):
        raise ValueError('Provider URL must be a safe HTTPS source URL')
    if record.get('enabled') is True and not destination_approved(record):
        raise ValueError('Unreviewed destinations must remain disabled until allowlisted')
    if record.get('id') == 'screenscraper' and (
            record.get('enabled') is not False or record.get('priority') != 1):
        raise ValueError('ScreenScraper is a pinned native-only Recalbox reference')
    capability = record.get('capability')
    if not isinstance(capability, str) or adapter not in CAPABILITIES.get(capability, ()):
        raise ValueError('Adapter does not support this capability')
    if type(record.get('priority')) is not int or not 1 <= record['priority'] <= 1_000_000:
        raise ValueError('Priority must be an integer from 1 through 1000000')
    if record.get('access_status') not in ACCESS_STATUSES:
        raise ValueError('Invalid access status')
    if record['access_status'] == 'written_permission_verified' and not record['access_evidence'].strip():
        raise ValueError('Verified written permission requires an access evidence reference')
    systems = record['systems']
    if (not isinstance(systems, list) or len(systems) > 100
            or any(not isinstance(s, str) or not re.fullmatch(r'[a-z0-9_-]{1,40}', s)
                   for s in systems) or len(systems) != len(set(systems))):
        raise ValueError('Systems must be unique native system IDs')
    for key, pattern in (('language', r'[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*'),
                         ('credential_ref', r'env:[A-Z][A-Z0-9_]{0,79}')):
        value = record[key]
        if value is not None and (not isinstance(value, str) or len(value) > 84
                                  or not re.fullmatch(pattern, value)):
            raise ValueError(f'Invalid {key}')
    limit = record['rate_limit']
    if limit is not None and (type(limit) is not int or not 1 <= limit <= 60_000):
        raise ValueError('Rate limit must be an integer from 1 through 60000 requests per minute')
    if type(record['enabled']) is not bool:
        raise ValueError('Enabled must be boolean')
    if record['enabled'] and not record['access_notes'].strip():
        raise ValueError('Enabled providers require review notes')
    if record['enabled'] and not access_allows_enablement(record):
        raise ValueError('Provider access status does not permit enablement for this adapter')


class ProviderRegistry:
    def __init__(self, queue):
        self.queue = queue

    def initialize(self, db):
        if not self.queue.trusted:
            self.seed(db)

    @classmethod
    def seed(cls, db):
        # Serialize the seed and its marker in the same transaction as any first use.
        db.execute('CREATE TABLE IF NOT EXISTS provider_migrations (version INTEGER PRIMARY KEY)')
        db.execute('CREATE TABLE IF NOT EXISTS providers (id TEXT PRIMARY KEY, config TEXT NOT NULL)')
        if db.execute('SELECT 1 FROM provider_migrations WHERE version = 1').fetchone() is None:
            for row in json.loads(SEED.read_text(encoding='utf-8')):
                row = {**DEFAULTS, **row}
                validate(row)
                db.execute('INSERT INTO providers VALUES (?, ?) ON CONFLICT(id) DO NOTHING',
                           (row['id'], json.dumps(row)))
            db.execute('INSERT INTO provider_migrations VALUES (1)')
        if db.execute('SELECT 1 FROM provider_migrations WHERE version = 2').fetchone() is None:
            for priority, (key, name, url) in enumerate(CHEAT_SEEDS, 1):
                row = dict(DEFAULTS, id=key, name=name, url=url, adapter='cheat-reference',
                           capability='cheat', priority=priority,
                           access_notes='Candidate only. Review compatibility, provenance and access.')
                validate(row)
                db.execute('INSERT INTO providers VALUES (?, ?) ON CONFLICT(id) DO NOTHING',
                           (key, json.dumps(row)))
            db.execute('INSERT INTO provider_migrations VALUES (2)')
        if db.execute('SELECT 1 FROM provider_migrations WHERE version = 3').fetchone() is None:
            cls.migrate_access(db)
            db.execute('INSERT INTO provider_migrations VALUES (3)')

    @staticmethod
    def migrate_access(db):
        reviewed = {row['id']: row for row in json.loads(SEED.read_text(encoding='utf-8'))}
        reviewed['neoseeker'] = dict(url=CHEAT_SEEDS[-1][2], adapter='cheat-reference',
                                    capability='cheat', access_status='written_permission_required',
                                    access_evidence='docs/PROVIDER_ACCESS_REVIEW.md')
        for key, config in db.execute('SELECT id, config FROM providers').fetchall():
            record = json.loads(config)
            seed = reviewed.get(key, {})
            matches = all(record.get(field, DEFAULTS.get(field)) == seed.get(field, DEFAULTS.get(field))
                          for field in ('url', 'adapter', 'capability'))
            record['access_status'] = seed.get('access_status', 'unreviewed') if matches else 'unreviewed'
            record['access_evidence'] = seed.get('access_evidence', '') if matches else ''
            # Legacy enablement cannot authorize a reviewed real source. Keep fixture retries intact.
            if record.get('enabled') is not False and (
                    record.get('adapter') != 'fixture'
                    or not access_allows_enablement({**DEFAULTS, **record})):
                record['enabled'] = False
            db.execute('UPDATE providers SET config = ? WHERE id = ?', (json.dumps(record), key))

    @staticmethod
    def records(db, ids=None):
        if ids is None:
            rows = db.execute('SELECT config FROM providers')
        elif not ids:
            return []
        else:
            placeholders = ', '.join('?' for _ in ids)
            rows = db.execute(f'SELECT config FROM providers WHERE id IN ({placeholders})', tuple(ids))
        records = []
        for row in rows:
            config = json.loads(row['config'])
            record = {**DEFAULTS, **config}
            if record['enabled'] is True:
                try:
                    if 'access_status' not in config or 'access_evidence' not in config:
                        raise ValueError('Missing source access review fields')
                    validate(record)
                except (TypeError, ValueError):
                    record['enabled'] = False
            else:
                record['enabled'] = False
            records.append(record)
        return sorted(records, key=lambda row: (row['capability'] != 'manual', row['priority'], row['name'].casefold(), row['id']))

    def list(self):
        with self.queue.exclusive(), self.queue.database() as db:
            self.initialize(db)
            return self.records(db)

    @contextmanager
    def lookup_connection(self):
        if self.queue.trusted:
            with self.queue.trusted_connection(create=False) as db:
                yield db
            return
        if self.queue.path.is_symlink():
            yield None
            return
        with closing(sqlite3.connect(self.queue.path.absolute().as_uri() + '?mode=ro',
                                     uri=True, timeout=0)) as db:
            yield db

    def get(self, provider_id):
        # This read is for a single imported detail. Avoid private-state migrations.
        try:
            with self.lookup_connection() as db:
                if db is None:
                    return None
                if db.execute('SELECT 1 FROM provider_migrations WHERE version = 3').fetchone() is None:
                    return None
                row = db.execute('SELECT config FROM providers WHERE id = ?', (provider_id,)).fetchone()
                if row:
                    config = json.loads(row[0])
                    if 'access_status' not in config or 'access_evidence' not in config:
                        return None
                    record = {**DEFAULTS, **config}
                    validate(record)
                    return record
        except (OSError, sqlite3.Error, TypeError, ValueError, RecursionError):
            return None
        return None

    def reorder(self, capability, order):
        if capability not in ('manual', 'cheat'):
            raise ValueError('Invalid provider capability')
        if not isinstance(order, list) or any(not isinstance(item, str) for item in order):
            raise ValueError('Provider order must be a list of IDs')
        if len(order) != len(set(order)):
            raise ValueError('Provider order contains duplicate IDs')
        with self.queue.exclusive(), self.queue.database() as db:
            self.initialize(db)
            rows = self.records(db)
            matching = [row for row in rows if row['capability'] == capability]
            pinned = [row for row in matching if capability == 'manual' and row['id'] == 'screenscraper']
            movable = [row for row in matching if row not in pinned]
            expected = {row['id'] for row in movable}
            if len(order) != len(expected) or set(order) != expected:
                raise ValueError('Provider order must include every reorderable provider exactly once')
            first_priority = 2 if pinned else 1
            for row in pinned:
                row['priority'] = 1
                validate(row)
                db.execute('UPDATE providers SET config = ? WHERE id = ?',
                           (json.dumps(row), row['id']))
            for offset, provider_id in enumerate(order):
                row = next(item for item in movable if item['id'] == provider_id)
                row['priority'] = first_priority + offset
                validate(row)
                db.execute('UPDATE providers SET config = ? WHERE id = ?',
                           (json.dumps(row), provider_id))
            if capability == 'manual':
                self.invalidate(db, None)
            return self.records(db)

    @staticmethod
    def check_change(action, changes, *, confirmed, trusted):
        if action == 'delete' and confirmed is not True:
            raise ValueError('Deletion requires explicit confirmation')
        if action not in ('add', 'edit', 'disable', 'delete'):
            raise ValueError('Unknown registry operation')
        fields = DEFAULTS.keys() | {'name', 'url', 'adapter', 'priority'}
        if not isinstance(changes, dict) or changes.keys() - fields:
            raise ValueError('Unknown provider field')
        if trusted and changes.get('credential_ref') is not None:
            raise ValueError('Trusted-share state does not accept credential references')
        if action == 'add':
            validate({**DEFAULTS, **changes})

    def change(self, action, provider_id=None, changes=None, *, confirmed=False):
        changes = {} if changes is None else changes
        self.check_change(action, changes, confirmed=confirmed, trusted=self.queue.trusted)
        with self.queue.exclusive(), self.queue.database() as db:
            self.initialize(db)
            return self.apply_change(db, action, provider_id, changes)

    @classmethod
    def apply_change(cls, db, action, provider_id, changes):
        if action == 'add':
            provider_id = secrets.token_hex(16)
            record = {**DEFAULTS, **changes, 'id': provider_id}
            db.execute('INSERT INTO providers VALUES (?, ?)', (provider_id, json.dumps(record)))
            if record['capability'] == 'manual':
                cls.invalidate(db, None)
            return record
        if not isinstance(provider_id, str):
            raise ValueError('Invalid provider ID')
        previous = db.execute('SELECT config FROM providers WHERE id = ?', (provider_id,)).fetchone()
        if previous is None:
            raise ValueError('Unknown provider ID')
        original = {**DEFAULTS, **json.loads(previous['config'])}
        if original['id'] == 'screenscraper' and changes.get('priority', 1) != 1:
            raise ValueError('ScreenScraper is pinned as the native-first reference')
        record = original.copy()
        if action == 'delete':
            db.execute('DELETE FROM providers WHERE id = ?', (provider_id,))
        else:
            record.update({'enabled': False} if action == 'disable' else changes)
            if any(record[field] != original[field] for field in ('url', 'adapter', 'capability')):
                record['access_status'] = changes.get('access_status', 'unreviewed')
                record['access_evidence'] = changes.get('access_evidence', '')
            if (record['access_status'] == 'written_permission_verified'
                    and original['access_status'] != 'written_permission_verified'
                    and record['access_evidence'] == original['access_evidence']):
                raise ValueError('Verified written permission requires a new access evidence reference')
            validate(record)
            db.execute('UPDATE providers SET config = ? WHERE id = ?', (json.dumps(record), provider_id))
        if (action == 'delete' or record != original) and 'manual' in (
                original['capability'], record['capability']):
            cls.invalidate(db, provider_id)
        return record

    @staticmethod
    def invalidate(db, provider_id):
        # Restart unfinished attempts bound to changed configuration. Missing results
        # can be searched again after any registry change. Completed evidence is retained.
        db.execute("""UPDATE jobs SET status = 'queued', attempts = 0, ready_at = 0,
            result = '{}', provider_id = NULL WHERE status = 'missing'
            OR (status = 'provider-unavailable' AND (provider_id IS NULL OR provider_id = ?))
            OR (status IN ('retry', 'paused', 'running') AND provider_id = ?)""",
                   (provider_id, provider_id))


def main():
    from document_manager import JOBS_SCHEMA, DocumentQueue

    parser = argparse.ArgumentParser(description='Manage offline providers as the local VM operator')
    parser.add_argument('--queue', type=Path, help='Alternate queue inside a private fixture directory')
    add_arguments(parser)
    commands = parser.add_subparsers(dest='action', required=True)
    listing = commands.add_parser('list')
    listing.add_argument('--capability', choices=CAPABILITIES)
    ordering = commands.add_parser('reorder')
    ordering.add_argument('capability', choices=CAPABILITIES)
    ordering.add_argument('ids', nargs='*', help='All movable IDs in preferred order')
    for action in ('add', 'edit', 'disable', 'delete'):
        command = commands.add_parser(action)
        if action != 'add':
            command.add_argument('id')
        if action in ('add', 'edit'):
            command.add_argument('config', type=Path, help='JSON file with provider fields')
        if action == 'delete':
            command.add_argument('--confirm', action='store_true')
    args = parser.parse_args()
    if args.queue is not None and (args.state_dir is not None or args.trusted_share):
        parser.error('--queue cannot be combined with state options')
    if args.queue is not None and not args.queue.parent.is_dir():
        parser.error('Alternate queue directory must already exist')
    try:
        changes = json.loads(args.config.read_text(encoding='utf-8')) if hasattr(args, 'config') else {}
        confirmed = getattr(args, 'confirm', False)
        if args.action not in ('list', 'reorder'):
            ProviderRegistry.check_change(args.action, changes, confirmed=confirmed,
                                          trusted=bool(args.trusted_share))
        default = args.queue.parent if args.queue else Path(__file__).resolve().parent / '.state'
        if args.trusted_share and args.state_dir and args.action in ('edit', 'disable', 'delete'):
            # A first command may target a built-in provider. Check against the
            # same seed and edit rules before initializing a fresh state directory.
            if not (args.state_dir.expanduser() / QUEUE_MARKER).exists():
                with closing(sqlite3.connect(':memory:')) as db:
                    db.row_factory = sqlite3.Row
                    db.execute(JOBS_SCHEMA)
                    ProviderRegistry.seed(db)
                    ProviderRegistry.apply_change(db, args.action, args.id, changes)
        with selected_state(args, default) as state:
            path = state.path / args.queue.name if args.queue else state.queue_path
            queue = DocumentQueue(path, state=state if state.trusted else None)
            queue.verify_state()
            registry = queue.providers
            if args.action == 'list':
                result = registry.list()
                if args.capability:
                    result = [row for row in result if row['capability'] == args.capability]
            elif args.action == 'reorder':
                result = registry.reorder(args.capability, args.ids)
            else:
                result = registry.change(
                    args.action, getattr(args, 'id', None), changes, confirmed=confirmed)
    except (ValueError, OSError, sqlite3.Error, RecursionError) as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
