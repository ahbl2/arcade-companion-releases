"""Offline cheat inventory replay. No directory scan, code execution or emulator wiring."""
import re

from document_providers import DESTINATIONS, access_allows_enablement
from provider_replay import pinned_json

MAX_INVENTORY = 2 * 1024 * 1024
IDENTITY = ('system', 'emulator', 'emulatorVersion', 'core', 'coreVersion',
            'romSha256', 'region', 'revision')


def field(value, limit):
    return (isinstance(value, str) and 0 < len(value) <= limit and value == value.strip()
            and value.casefold() not in ('unknown', 'unverified', 'n/a')
            and all(ord(char) >= 32 and ord(char) != 127 and not 0xD800 <= ord(char) <= 0xDFFF
                    for char in value))


def identity(record):
    values = tuple(record.get(key) for key in IDENTITY)
    if all(field(value, 128) for value in values) and re.fullmatch(r'[0-9a-f]{64}', values[5]):
        return values
    return None


def reviewed_steps(row):
    steps = row.get('instructions')
    return (isinstance(steps, list) and 1 <= len(steps) <= 10
            and all(field(step, 500) for step in steps))


def parse_cht(payload, *, imported=False):
    """Read display labels from bounded RetroArch CHT text. Code values stay private."""
    if not isinstance(payload, str) or len(payload) > 64 * 1024:
        return ()
    fields = {}
    bare = r'[0-9]+|true|false' if imported else r'[0-9]+'
    for line in payload.splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        match = re.fullmatch(rf'\s*([a-zA-Z0-9_]+)\s*=\s*(?:"([^"]*)"|({bare}))\s*', line)
        if not match or match[1] in fields:
            return ()
        fields[match[1]] = match[2] if match[2] is not None else match[3]
    count = fields.get('cheats', '')
    if not re.fullmatch(r'[1-9][0-9]?', count):
        return ()
    labels = []
    for index in range(int(count)):
        label = fields.get(f'cheat{index}_desc')
        if not field(label, 160) or not field(fields.get(f'cheat{index}_code'), 4096):
            return ()
        labels.append(label)
    if imported:
        keys = {'cheats'}
        for index in range(int(count)):
            keys.update(f'cheat{index}_{key}' for key in ('desc', 'code', 'enable'))
            if fields.get(f'cheat{index}_enable') not in (None, 'false', '0'):
                return ()
        if fields.keys() - keys:
            return ()
    return labels


def load_inventory(path, pin, targets, providers=(), snapshots=None):
    inventory = pinned_json(path, pin, MAX_INVENTORY)
    providers = tuple(providers)
    if (not isinstance(inventory, dict) or inventory.get('schema') != 'cheat-fixture-v1'
            or any(not isinstance(inventory.get(key), list)
                   for key in ('runtime', 'native', 'providers'))
            or any(not isinstance(row, dict) for key in ('runtime', 'native', 'providers')
                   for row in inventory[key])):
        raise ValueError('Invalid cheat fixture schema')

    runtime = {}
    active_targets = set(targets.values())
    for row in inventory['runtime']:
        system, path = row.get('system'), row.get('path')
        if field(system, 128) and field(path, 2048):
            target = (system, path)
            if target in active_targets:
                runtime[target] = row if target not in runtime else None

    approved = {row['id']: row for row in providers if row['capability'] == 'cheat'
                and row['adapter'] == 'fixture' and row['enabled']}
    compatible = {}
    for kind in ('native', 'providers'):
        for row in inventory[kind]:
            match = identity(row)
            if match is None or row.get('reviewed') is not True:
                continue
            if kind == 'providers':
                provider_id = row.get('providerId')
                provider = approved.get(provider_id) if isinstance(provider_id, str) else None
                if not provider or (provider['systems'] and match[0] not in provider['systems']):
                    continue
            if match[1] != 'RetroArch' or row.get('format') != 'retroarch-cht':
                continue
            steps = row.get('instructions')
            if (not reviewed_steps(row)
                    or not field(row.get('provenance'), 500)):
                continue
            labels = parse_cht(row.get('payload'))
            if not labels:
                continue
            public = {key: row[key] for key in IDENTITY if key != 'romSha256'}
            public.update(labels=labels, instructions=steps, provenance=row['provenance'],
                          source='Native inventory fixture' if kind == 'native' else 'Provider fixture')
            candidate = (row['payload'], public)
            matches = compatible.setdefault(match, {'native': [], 'providers': []})[kind]
            if candidate not in matches:
                matches.append(candidate)

    imported = {}
    if snapshots:
        from imported_cheats import import_candidates
        imported = import_candidates(*snapshots, runtime, providers)

    result = {}
    for game_id, target in targets.items():
        active = runtime.get(target)
        if active is None:
            continue
        matches = compatible.get(identity(active), {'native': [], 'providers': []})
        selected = [public for _, public in (matches['native'] or matches['providers'])]
        if not matches['native']:
            selected.extend(imported.get(target, ()))
        # Multiple records require review, even if their displayed labels agree.
        if len(selected) == 1:
            result[game_id] = selected[0]
    return result


class ImportedCheatView:
    """Recheck authorization only when an imported game detail is requested."""
    def __init__(self, entries, registry):
        self.entries = entries
        self.registry = registry

    def get(self, game_id):
        entry = self.entries.get(game_id)
        if entry is None or 'providerId' not in entry:
            return entry
        try:
            provider = self.registry.get(entry['providerId'])
        except (OSError, ValueError):
            return None
        if (provider and provider['enabled'] is True and provider['capability'] == 'cheat'
                and provider['adapter'] == entry['adapter']
                and provider['url'] == entry['source']
                and provider['url'] in DESTINATIONS[entry['adapter']]
                and access_allows_enablement(provider)
                and (not provider['systems'] or entry['system'] in provider['systems'])):
            return {key: value for key, value in entry.items() if key not in ('providerId', 'adapter')}
        return None
