"""Operator-run, metadata-only capture of one reviewed Recalbox scope."""
import argparse
import os
import stat
import time
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

from enrichment import identity, parse_gamelist, parts
from shared_media import DIRECTORY_FLAGS, DOCUMENTS, digest, encode, file_stamp, reference

MAX_ROWS = 6000
MAX_GAMELIST_BYTES = 8 * 1024 * 1024
MAX_SECONDS = 30
TAGS = {'artwork': 'image', 'screenshot': 'screenshot', 'video': 'video',
        **{kind: spec[0] for kind, spec in DOCUMENTS.items()}, 'maps': 'maps'}


def directory(path):
    fd = os.open('/', DIRECTORY_FLAGS)
    try:
        for segment in path.parts[1:]:
            child = os.open(segment, DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def metadata(path):
    try:
        fd = directory(path.parent)
        try:
            info = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
        finally:
            os.close(fd)
    except FileNotFoundError:
        return {'status': 'path-not-found'}
    except OSError:
        return {'status': 'unreadable-or-link'}
    return {'status': 'observed' if stat.S_ISREG(info.st_mode) else 'unsupported-type',
            'stamp': file_stamp(info)}


def gamelist(root):
    return stable_file(root, 'gamelist.xml', MAX_GAMELIST_BYTES)


def stable_file(root, name, limit, *, allow_empty=False, check=None):
    fd = directory(root)
    try:
        root_stamp = file_stamp(os.fstat(fd))
        leaf = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(leaf, 'rb') as stream:
            before = os.fstat(stream.fileno())
            if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                    or not (0 if allow_empty else 1) <= before.st_size <= limit):
                raise ValueError('Unsupported gamelist file or size')
            if check is None:
                raw = stream.read(limit + 1)
            else:
                chunks = bytearray()
                while len(chunks) < before.st_size:
                    check()
                    chunk = stream.read(min(65_536, before.st_size - len(chunks)))
                    if not chunk:
                        break
                    chunks.extend(chunk)
                check()
                raw = bytes(chunks)
            stamp = file_stamp(before)
            if len(raw) != before.st_size or stamp != file_stamp(os.fstat(stream.fileno())):
                raise ValueError('Gamelist changed during read')
        if root_stamp != file_stamp(os.fstat(fd)):
            raise ValueError('System directory changed during read')
        return raw, stamp, root_stamp
    finally:
        os.close(fd)


def relative_reference(scope, kind, value):
    value = value.removeprefix(scope + '/')
    if kind != 'maps':
        return reference(kind, value)
    value = value.removeprefix('./')
    if (len(value) <= 4096 and parts(value) and '%' not in value
            and value.startswith('media/maps/') and len(value.split('/')) <= 32):
        return value
    return None


def catalog_sample(system, scope, root, check):
    raw, source_stamp, root_stamp = gamelist(root)
    check()
    rows = []
    paths = Counter()
    issues = Counter()
    references = {}
    for row in parse_gamelist(system, scope, raw, evidence=True):
        check()
        if len(rows) + issues['invalidIdentity'] >= MAX_ROWS:
            raise ValueError('Gamelist row budget exceeded')
        path = row['path']
        if not identity(system, path) or not path.startswith(scope + '/'):
            issues['invalidIdentity'] += 1
            continue
        paths[path] += 1
        refs = {}
        for kind, tag in TAGS.items():
            value = row[tag]
            if value is None:
                continue
            relative = relative_reference(scope, kind, value)
            if relative is None:
                refs[kind] = {'status': 'unsupported-reference'}
            else:
                if relative not in references:
                    references[relative] = metadata(root / relative)
                refs[kind] = {'path': relative, **references[relative]}
        rows.append({'path': path, 'name': row['name'], 'references': refs})
    check()
    issues['duplicateIdentity'] = sum(count for count in paths.values() if count > 1)
    return {'gamelistSha256': digest(raw), 'gamelistStamp': source_stamp, 'directoryStamp': root_stamp,
            'rows': rows, 'issues': dict(issues), 'referencePathsChecked': len(references)}


def cheat_sample(root, check):
    """Capture immediate directory entries. Edition and effective core remain unverified."""
    fd = directory(root)
    try:
        before = file_stamp(os.fstat(fd))
        entries = {}
        with os.scandir(fd) as listing:
            for entry in listing:
                check()
                if len(entries) >= MAX_ROWS:
                    raise ValueError('Cheat directory entry budget exceeded')
                try:
                    info = entry.stat(follow_symlinks=False)
                    observed = stat.S_ISREG(info.st_mode) and entry.name.lower().endswith('.cht')
                    entries[entry.name] = {
                        'status': 'candidate' if observed else 'outside-profile',
                        'stamp': file_stamp(info),
                    }
                except OSError:
                    entries[entry.name] = {'status': 'unreadable'}
        if before != file_stamp(os.fstat(fd)):
            raise ValueError('Cheat directory changed during listing')
        return {'directoryStamp': before, 'entries': entries}
    finally:
        os.close(fd)


def capture(root, system=None, scope=None):
    if (not parts(str(root), absolute=True) or str(root).startswith('//')
            or (system is not None and not identity(system, scope))):
        raise ValueError('Expected a canonical absolute path and supported system scope')
    start = time.monotonic_ns()
    started_at = time.time_ns()

    def check():
        if time.monotonic_ns() - start >= MAX_SECONDS * 10**9:
            raise ValueError('Capture time budget exceeded')

    boot_file = Path('/proc/sys/kernel/random/boot_id')
    boot = boot_file.read_text().strip()
    sample = (lambda: catalog_sample(system, scope, root, check)) if system else (
        lambda: cheat_sample(root, check))
    first = sample()
    second = sample()
    check()
    stable = bool(boot) and boot == boot_file.read_text().strip() and first == second
    captured = {'system': system, 'scope': scope or str(root), 'observations': second}
    generation = digest(encode(captured)) if stable else None
    return {'format': 'recalbox-scope-evidence-v1', **captured, 'bootId': boot,
            'host': os.uname().nodename, 'kernel': os.uname().release, 'machine': os.uname().machine,
            'startedAtUnixNs': started_at, 'finishedAtUnixNs': time.time_ns(),
            'startMonotonicNs': start, 'finishMonotonicNs': time.monotonic_ns(),
            'stableAcrossPasses': stable, 'generation': generation,
            'coverage': 'reviewed-scope-only', 'absence': 'unverified'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    catalog = commands.add_parser('gamelist', help='Inspect one native system gamelist and its references')
    catalog.add_argument('system')
    catalog.add_argument('scope', help='Exact native system directory')
    catalog.add_argument('--export-root', type=Path, help='Replay from a local directory containing gamelist.xml')
    cheats = commands.add_parser('cheats', help='List candidates in one reviewed cheat directory')
    cheats.add_argument('directory', type=Path)
    args = parser.parse_args()
    try:
        if args.command == 'gamelist':
            root = args.export_root if args.export_root is not None else Path(args.scope)
            report = capture(root, args.system, args.scope)
            report['source'] = 'local-export' if args.export_root is not None else 'native-path'
        else:
            report = capture(args.directory)
            report['source'] = 'reviewed-directory'
        print(encode(report).decode('ascii'))
    except (OSError, ValueError, ET.ParseError) as error:
        parser.exit(2, f'Capture incomplete: {error}\n')
    return 0 if report['stableAcrossPasses'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
