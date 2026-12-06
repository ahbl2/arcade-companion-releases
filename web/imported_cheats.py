"""Read display labels from reviewed native cheat members. No extraction or evaluation."""
import hashlib
import re
import stat
import struct
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import PurePosixPath

from cheats import IDENTITY, field, identity, parse_cht, reviewed_steps
from document_providers import DESTINATIONS, access_allows_enablement
from provider_replay import local_file, pin_stream, pinned_json, safe_parts, sibling

MAX_ZIP = 128 * 1024 * 1024
MAX_UNPACKED = 512 * 1024 * 1024
MAX_MEMBERS = 40000
MAX_ENTRY = 2 * 1024 * 1024
MAX_CHEAT = 64 * 1024
MAX_REVIEWED = 5600

ADAPTERS = {
    'libretro-snapshot': ('RetroArch CHT', 'RetroArch Quick Menu → Cheats'),
    'fbneo-snapshot': ('FBNeo INI', 'RetroArch Quick Menu → Core Options → Cheat'),
    'pugsy-xml-snapshot': ('MAME XML v1', 'MAME in-game menu → Cheat'),
}


def zip_preflight(stream):
    # Bound central directory allocation before ZipFile constructs member objects.
    length = stream.seek(0, 2)
    tail_start = max(0, length - 65577)
    stream.seek(tail_start)
    tail = stream.read()
    position = tail.rfind(b'PK\x05\x06')
    if position < 0 or (position >= 20 and tail[position - 20:position - 16] == b'PK\x06\x07'):
        raise ValueError('Missing end record or unsupported ZIP64 snapshot')
    try:
        marker, disk, central_disk, local_count, count, size, offset, comment = struct.unpack(
            '<4s4H2LH', tail[position:position + 22])
    except struct.error as error:
        raise ValueError('Invalid provider ZIP end record') from error
    if (marker != b'PK\x05\x06' or disk or central_disk or local_count != count
            or position + 22 + comment != len(tail)
            or count > MAX_MEMBERS or size > 8 * 1024 * 1024
            or offset + size != tail_start + position or size < 46 * count):
        raise ValueError('Unsupported provider ZIP end record')
    stream.seek(0)
    return count


def zip_index(archive):
    entries = archive.infolist()
    if len(entries) > MAX_MEMBERS or sum(info.file_size for info in entries) > MAX_UNPACKED:
        raise ValueError('Provider ZIP exceeds aggregate limits')
    index = {}
    seen = set()
    for info in entries:
        name = info.orig_filename
        directory = info.is_dir()
        key = '/'.join(safe_parts(name.removesuffix('/') if directory else name))
        mode = stat.S_IFMT(info.external_attr >> 16)
        if (key.casefold() in seen or mode not in (0, stat.S_IFDIR if directory else stat.S_IFREG)
                or info.flag_bits & 1 or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or info.file_size > MAX_ENTRY or (directory and info.file_size)):
            raise ValueError('Unsupported or duplicate provider ZIP member')
        seen.add(key.casefold())
        if not directory:
            index[key] = info
    return index


def fbneo_labels(payload):
    # Reviewed subset of FBNeo's cheat/default/numbered-option syntax.
    sections = []
    for original in payload.splitlines():
        line = original.strip()
        if not line or line.startswith(('#', '//')):
            continue
        if match := re.fullmatch(r'cheat\s+"([^"]+)"', line):
            sections.append((match[1], []))
        elif sections:
            sections[-1][1].append(line)
        else:
            return ()
    labels = []
    for label, lines in sections:
        if not label.strip() and not lines:
            continue  # Native menu separator
        if not field(label, 160):
            return ()
        default, options, has_write = None, set(), False
        for line in lines:
            if match := re.fullmatch(r'default\s+([0-9]{1,3})', line):
                if default is not None:
                    return ()
                default = int(match[1])
                continue
            match = re.fullmatch(r'([0-9]{1,3})\s+"([^"]+)"(.*)', line)
            if not match or not field(match[2], 160):
                return ()
            option = int(match[1])
            numbers = match[3].strip()
            if (option in options or (numbers and not re.fullmatch(
                    r'(?:,\s*(?:0x[\da-fA-F]{1,8}|[0-9]{1,10})\s*,\s*'
                    r'(?:0x[\da-fA-F]{1,8}|[0-9]{1,10})\s*,\s*'
                    r'(?:0x[\da-fA-F]{1,8}|[0-9]{1,10})\s*)+', numbers))):
                return ()
            if option == 0 and numbers:
                return ()
            has_write |= bool(numbers)
            options.add(option)
        if default not in (None, 0) or 0 not in options or not has_write:
            return ()
        labels.append(label)
    return labels if len(labels) <= 99 else ()


def mame_labels(payload):
    if re.search(r'<!\s*(?:DOCTYPE|ENTITY)\b', payload, re.IGNORECASE):
        return ()
    try:
        root = ET.fromstring(payload)
    except ET.ParseError:
        return ()
    if root.tag != 'mamecheat' or root.attrib != {'version': '1'} or len(root) > 200:
        return ()
    labels = []
    for cheat in root:
        label = cheat.get('desc')
        if (cheat.tag != 'cheat' or set(cheat.attrib) - {'desc', 'tempvariables'}
                or not isinstance(label, str) or (label.strip() and not field(label, 160))):
            return ()
        states = set()
        for node in cheat:
            if node.tag == 'script':
                state = node.get('state', 'run')
                if (state not in ('on', 'off', 'run', 'change') or state in states
                        or set(node.attrib) - {'state'} or not len(node)):
                    return ()
                states.add(state)
                for entry in node:
                    if entry.tag == 'action' and not len(entry) and (entry.text or '').strip():
                        continue
                    if (entry.tag == 'output' and entry.get('format')
                            and all(arg.tag == 'argument' and not len(arg)
                                    and (arg.text or '').strip() for arg in entry)):
                        continue
                    return ()
            elif node.tag == 'parameter':
                if not all(item.tag == 'item' and not len(item) for item in node):
                    return ()
            elif node.tag != 'comment' or len(node):
                return ()
        if states:
            if not label.strip():
                return ()
            labels.append(label)
    return labels if len(labels) <= 99 else ()


def supports_runtime(adapter, runtime):
    emulator, core = runtime['emulator'], runtime['core']
    if adapter == 'libretro-snapshot':
        return emulator == 'RetroArch'
    if adapter == 'fbneo-snapshot':
        return emulator in ('RetroArch', 'FinalBurn Neo') and core == 'FinalBurn Neo'
    return adapter == 'pugsy-xml-snapshot' and (emulator, core) == ('MAME', 'MAME')


def parse_member(adapter, member, runtime, payload):
    if not supports_runtime(adapter, runtime):
        return ()
    parts = safe_parts(member)
    stem = PurePosixPath(member).stem
    suffix = PurePosixPath(member).suffix
    if adapter == 'libretro-snapshot':
        if suffix == '.cht' and len(parts) >= 3 and parts[-3] == 'cht':
            return parse_cht(payload, imported=True)
    elif re.fullmatch(r'[a-z0-9_]{1,64}', stem) and stem == runtime.get('romSet'):
        if adapter == 'fbneo-snapshot' and suffix == '.ini' and len(parts) >= 2 and parts[-2] == 'cheats':
            return fbneo_labels(payload)
        if adapter == 'pugsy-xml-snapshot' and suffix == '.xml' and len(parts) == 1:
            return mame_labels(payload)
    return ()


def import_candidates(path, pin, runtime, providers):
    manifest = pinned_json(path, pin, 8 * 1024 * 1024)
    if (not isinstance(manifest, dict) or manifest.get('schema') != 'cheat-snapshots-v2'
            or not isinstance(manifest.get('snapshots'), list) or len(manifest['snapshots']) > 16):
        raise ValueError('Invalid cheat snapshot manifest')
    enabled = {row['id']: row for row in providers if row['enabled'] and row['capability'] == 'cheat'
               and row['adapter'] in ADAPTERS and row['url'] in DESTINATIONS[row['adapter']]
               and access_allows_enablement(row)}
    captures = {}
    count = 0
    for snapshot in manifest['snapshots']:
        if not isinstance(snapshot, dict) or not field(snapshot.get('providerId'), 128):
            raise ValueError('Invalid cheat snapshot provider')
        provider = enabled.get(snapshot['providerId'])
        if provider is None:
            continue
        adapter = provider['adapter']
        entries = snapshot.get('entries')
        release = snapshot.get('release')
        if (not isinstance(entries, list) or not field(release, 128)
                or snapshot.get('source') != provider['url'] or snapshot.get('adapter') != adapter
                or not field(snapshot.get('sourceReview'), 500)):
            raise ValueError('Invalid cheat snapshot source or review')
        count += len(entries)
        if count > MAX_REVIEWED:
            raise ValueError('Too many reviewed cheat members')
        captures.setdefault(provider['id'], []).append(snapshot)

    profiles = [active for active in runtime.values() if active is not None and identity(active) is not None]
    result = {}
    ordered = sorted(captures, key=lambda key: (
        enabled[key]['priority'], enabled[key]['name'].casefold(), key))
    for key in ordered:
        provider = enabled[key]
        if not any(supports_runtime(provider['adapter'], active)
                   and (not provider['systems'] or active['system'] in provider['systems'])
                   for active in profiles):
            continue
        candidates = {}
        for snapshot in captures[key]:
            read_snapshot(path, snapshot, provider, runtime, candidates)
        # Keep ambiguity at the first matching provider so it blocks fallback.
        for target, matches in candidates.items():
            result.setdefault(target, matches)
    return result


def read_snapshot(path, snapshot, provider, runtime, candidates):
    archive_path = sibling(path, snapshot.get('archive'), '.zip')
    archive_pin = snapshot.get('sha256')
    try:
        with local_file(archive_path) as stream:
            pin_stream(stream, archive_pin, MAX_ZIP)
            count_on_disk = zip_preflight(stream)
            with zipfile.ZipFile(stream) as archive:
                if len(archive.infolist()) != count_on_disk:
                    raise ValueError('Provider ZIP member count mismatch')
                index = zip_index(archive)
                for entry in snapshot['entries']:
                    candidate = project_entry(entry, provider, runtime, archive, index, snapshot['release'], archive_pin)
                    if candidate:
                        target, public = candidate
                        candidates.setdefault(target, []).append(public)
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError,
            UnicodeError, struct.error, zlib.error) as error:
        raise ValueError('Invalid provider ZIP or cheat member') from error


def project_entry(entry, provider, runtime, archive, index, release, archive_pin):
    if not isinstance(entry, dict):
        raise ValueError('Invalid cheat member review')
    member = entry.get('member')
    safe_parts(member)
    system, path = entry.get('system'), entry.get('path')
    if not field(system, 128) or not field(path, 2048):
        raise ValueError('Invalid reviewed cheat target')
    target = (system, path)
    active = runtime.get(target)
    if (active is None or identity(active) is None or identity(entry) != identity(active)
            or entry.get('romSet') != active.get('romSet')
            or (provider['systems'] and system not in provider['systems'])
            or entry.get('nativeMenuVerified') is not True
            or entry.get('storageAuthorized') is not True
            or entry.get('displayAuthorized') is not True
            or not field(entry.get('rightsEvidence'), 500)
            or not reviewed_steps(entry) or not field(entry.get('provenance'), 500)):
        return None
    info = index.get(member)
    if info is None or not 0 < info.file_size <= MAX_CHEAT:
        raise ValueError('Reviewed cheat member missing or exceeds size limit')
    with archive.open(info) as stream:
        raw = stream.read(MAX_CHEAT + 1)
    member_pin = hashlib.sha256(raw).hexdigest()
    if len(raw) != info.file_size or member_pin != entry.get('sha256'):
        raise ValueError('Reviewed cheat member failed integrity check')
    adapter = provider['adapter']
    labels = parse_member(adapter, member, active, raw.decode('utf-8-sig'))
    if not labels:
        return None
    format_name, menu = ADAPTERS[adapter]
    if adapter == 'fbneo-snapshot' and active['emulator'] == 'FinalBurn Neo':
        menu = 'FinalBurn Neo Cheat Dialog'
    public = {key: active[key] for key in IDENTITY if key != 'romSha256'}
    public.update(labels=labels, instructions=entry['instructions'], source=provider['url'],
                  provenance=entry['provenance'], format=format_name, menu=menu, release=release, adapter=adapter,
                  snapshotSha256=archive_pin, memberSha256=member_pin, providerId=provider['id'])
    return target, public
