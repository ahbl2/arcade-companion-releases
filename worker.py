#!/usr/bin/env python3
"""Protected Pi update controller and unprivileged local Settings pages."""
import argparse
import ctypes
import fcntl
import grp
import gzip
import hashlib
import html
import http.client
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import select
import shutil
import signal
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

# -I excludes the script directory. Only these independently installed files
# can be imported as root. No imports from a candidate or from the SMB inbox.
PRIVATE = Path('/overlay/arcade-updater')
if __name__ == '__main__':
    sys.path.insert(0, str(PRIVATE))
import install_pi as installer
import pi_service as service

INBOX = service.ROOT / 'update-inbox'
ORIGIN = f'http://{service.IP}:{service.PORT}'
SETTINGS_DIRECTORY = Path('/run/arcade-companion-settings')
SETTINGS_SOCKET = SETTINGS_DIRECTORY / 'http.sock'
SETTINGS = '/settings'
LOGOUT = SETTINGS + '/logout'
WORKER = 'persistent_update.py'
ACTIVE_WORKER = 'settings-worker.py'
BASELINE_WORKER = 'settings-baseline.json'
RC1 = 'v1-0-0-rc-1'
RC1_SEQUENCE = 2026120501
RC1_WORKER_SHA = '3cb14f0ad4727e5ff43a06cf279fe4031b8555809b016e7ea6b4fa5697f48974'
MTLS_BACKUP = 'persistent_update.mtls.py'
KIT_DIRECTORY = PRIVATE / 'migration-kit'
MTLS_SHA256 = 'c83d908f7de05e2aea4a10629565761ea861706515f802ecc74d8896999716d9'
MANAGER_SHA256 = 'd5a931211adbed2459be731563c76109400e5d23bf07aec0931c54abc318e185'
UPDATES3_RUNTIME = '11e722e65b302bbb008cc36407f219be0bdabadd93111d5a2544e2fe76a0ab2c'
COOKIE = 'arcade_settings'
SESSION_SECONDS = 3600
MAX_SESSIONS = 16
UID = 45366
SCRATCH_FLOOR = 8 * 1024 * 1024
REQUEST_RESERVE = 1024 * 1024
ARCHIVE_LIMIT = 16 * 1024 * 1024
EXPANDED_LIMIT = 64 * 1024 * 1024
ACTIVITIES = re.compile(r'configgen|emulatorlauncher|retroarch|scrap|upgrade|recalbox-update', re.I)
ACTIONS = ('install', 'download', 'stage', 'activate', 'confirm', 'rollback')
IMPORT = SETTINGS + '/import'
WORKER_LIMIT = 256 * 1024
IMPORT_LIMIT = ARCHIVE_LIMIT + WORKER_LIMIT + 8192
UPLOAD_CHUNK = 65536
SECTIONS = {
    SETTINGS: 'Application Updates',
    SETTINGS + '/lcd': 'LCD Display',
    # The URL and internal 'manual' capability stay unchanged for saved
    # preferences, bookmarks and updater compatibility; only the label changes.
    SETTINGS + '/manual-sources': 'Guide Sources',
    SETTINGS + '/cheat-sources': 'Cheat Sources',
    SETTINGS + '/maintenance': 'Storage & Maintenance',
    SETTINGS + '/system': 'System Status',
    SETTINGS + '/logs': 'Logs',
}
SETTINGS_GROUPS = (
    ('Application', ('', '/lcd', '/maintenance')),
    ('Game Content', ('/manual-sources', '/cheat-sources')),
    ('System', ('/system', '/logs')),
)
FEED_REPO = 'ahbl2/arcade-companion-releases'
FEED_URL = f'https://api.github.com/repos/{FEED_REPO}/releases?per_page=10'
ASSETS = {'release.json': 4096, 'release.sig': 1024, 'release.tar.gz': ARCHIVE_LIMIT}
WORKER_ASSET = 'worker.py'
OFFER_V1 = 'arcade-pi-update-v1'
OFFER_V2 = 'arcade-pi-update-v2'
VERSION = re.compile(r'(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})(?:-rc\.([1-9][0-9]{0,5}))?')
PROVIDER_PATHS = {SETTINGS + '/manual-sources': 'manual', SETTINGS + '/cheat-sources': 'cheat'}
ADMIN_PATHS = tuple(SECTIONS)
SCRAPER_PROGRESS = {path + '/progress': kind for path, kind in PROVIDER_PATHS.items()}
LEGACY_PROVIDER_POLICY = '8f5fd8f0041a6259ed110915ab6826225954bf3d30bd7541cbd6c2137f939a47'
SCRAPER_WRITES = ('scraper-run', 'scraper-auto-on', 'scraper-auto-off')
PROVIDER_WRITES = ('add', 'edit', 'disable', 'delete', 'reorder', *SCRAPER_WRITES)
SCRAPER_ROOT = PRIVATE.parent / 'arcade-scrapers'
PROVIDER_REQUEST_LIMIT = 16384
WIRE_LIMIT = PROVIDER_REQUEST_LIMIT + 1024
PROVIDER_RESULT_LIMIT = 131072
PROVIDER_FIELDS = frozenset({
    'name', 'url', 'adapter', 'priority', 'systems', 'language',
    'rate_limit', 'enabled', 'access_notes', 'access_status', 'access_evidence',
})
PROVIDER_FILES = frozenset({
    'provider_registry_helper.py', 'document_providers.py', 'persistent_state.py',
    'document_manager.py', 'manual_acquisition.py', 'native_documents.py',
    'manuals.py', 'native_library.py', 'shared_media.py', 'enrichment.py',
    'catalog.py', 'moves.py', 'config/document-providers-v1.json',
})
PROVIDER_ID = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}')
NONCE = re.compile(r'[A-Za-z0-9_-]{43}')
BASE = 'pins.json'
RUNNING_WORKER_SHA = None
RUNNING_SELECTION = None
OPENSSL = '/usr/bin/openssl'


def regular(path):
    def opener(filename, flags):
        return os.open(filename, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    stream = open(path, 'rb', opener=opener)
    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
        stream.close()
        raise ValueError('Expected regular file')
    return stream


def bounded(path, limit):
    with regular(path) as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError('Input exceeds size limit')
    return data


def unique_object(pairs):
    pairs = list(pairs)
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Duplicate JSON field')
    return result


def manifest(inbox, scratch):
    service.require_mount(inbox)
    return verify_manifest(bounded(inbox / 'release.json', 4096),
                           bounded(inbox / 'release.sig', 1024), scratch)


def verify_manifest(payload, signature, scratch):
    description = scratch / 'release.json'
    proof = scratch / 'release.sig'
    description.write_bytes(payload)
    proof.write_bytes(signature)
    check = subprocess.run(
        [OPENSSL, 'dgst', '-sha256', '-verify', str(PRIVATE / 'release-public.pem'),
         '-signature', str(proof), str(description)],
        env=service.ENV, stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
    if check.returncode:
        raise ValueError('Release signature failed')
    data = json.loads(payload, object_pairs_hook=unique_object)
    fields = {'schema', 'sequence', 'current', 'target', 'prior_runtime_sha256',
              'source_sha256', 'size', 'manager_sha256'}
    if not isinstance(data, dict) or data.get('schema') not in (OFFER_V1, OFFER_V2):
        raise ValueError('Invalid signed release manifest')
    hashes = ('prior_runtime_sha256', 'source_sha256', 'manager_sha256')
    if data['schema'] == OFFER_V2:
        fields.update(('worker_sha256', 'worker_size'))
        hashes += ('worker_sha256',)
    if (set(data) != fields
            or type(data['sequence']) is not int or not 1 <= data['sequence'] < 2**53
            or type(data['size']) is not int or not 1 <= data['size'] <= ARCHIVE_LIMIT
            or any(not isinstance(data[k], str) or not service.ID.fullmatch(data[k])
                   for k in ('current', 'target'))
            or data['target'] in (data['current'], '907')
            or any(not isinstance(data[k], str) or not service.SHA.fullmatch(data[k]) for k in hashes)
            or ('worker_size' in data and (type(data['worker_size']) is not int
                                           or not 1 <= data['worker_size'] <= WORKER_LIMIT))):
        raise ValueError('Invalid signed release manifest')
    return data, hashlib.sha256(payload).hexdigest()


class ReleaseRedirect(HTTPRedirectHandler):
    max_redirections = 3

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        url = urlsplit(newurl)
        if (url.scheme != 'https' or url.netloc not in
                ('release-assets.githubusercontent.com', 'objects.githubusercontent.com')
                or urlsplit(req.full_url).hostname == 'api.github.com'):
            raise ValueError('Unexpected release feed redirect')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def github_read(url, limit, deadline, sink):
    opener = build_opener(ProxyHandler({}), ReleaseRedirect())
    accept = 'application/vnd.github+json' if url == FEED_URL else 'application/octet-stream'
    with opener.open(Request(url, headers={'Accept': accept, 'User-Agent': 'Arcade-Companion'}),
                     timeout=5) as response:
        total = 0
        while time.monotonic() < deadline:
            chunk = response.read1(min(65536, limit + 1 - total))
            if not chunk:
                return
            total += len(chunk)
            if total > limit:
                raise ValueError('Release response exceeds size limit')
            sink.write(chunk)
    raise ValueError('Release download timed out')


def github_bytes(url, limit, deadline):
    from io import BytesIO
    buffer = BytesIO()
    github_read(url, limit, deadline, buffer)
    return buffer.getvalue()


def release_id(version):
    return 'v' + version.replace('.', '-')


def display_version(target):
    if not isinstance(target, str):
        return 'Unavailable'
    match = re.fullmatch(r'v([0-9]+)-([0-9]+)-([0-9]+)(?:-rc-([0-9]+))?', target)
    if match is None:
        return target
    version = '.'.join(match.groups()[:3])
    return version + ('-rc.' + match[4] if match[4] else '')


def feed_releases(raw, channel):
    releases = json.loads(raw, object_pairs_hook=unique_object)
    if not isinstance(releases, list) or len(releases) > 10:
        raise ValueError('Unexpected release history')
    candidates = []
    for release in releases:
        if not isinstance(release, dict) or release.get('draft') is not False:
            continue
        tag = release.get('tag_name')
        match = VERSION.fullmatch(tag[1:]) if isinstance(tag, str) and tag.startswith('v') else None
        if not match:
            continue
        preview = match[4] is not None
        if release.get('prerelease') is not preview or (channel == 'stable' and preview):
            continue
        base = f'https://github.com/{FEED_REPO}/releases/download/{tag}/'
        assets = {}
        for asset in release.get('assets', []):
            name = asset.get('name')
            if name not in ASSETS and name != WORKER_ASSET:
                continue
            if (name in assets or asset.get('browser_download_url') != base + name
                    or asset.get('state') != 'uploaded' or type(asset.get('size')) is not int
                    or not 0 < asset['size'] <= ASSETS.get(name, WORKER_LIMIT)):
                break
            assets[name] = (base + name, asset['size'])
        else:
            if ASSETS.keys() <= assets.keys():
                version_key = tuple(map(int, match.groups()[:3])) + (not preview, int(match[4] or 0))
                notes = release.get('body')
                candidates.append((version_key, tag[1:], assets, notes.encode('utf-8', errors='replace')[:1500].decode('utf-8', errors='ignore')
                                   if isinstance(notes, str) else ''))
    return sorted(candidates, key=lambda row: row[0], reverse=True)


def verified_archive(data, scratch, source_archive=None):
    archive = scratch / 'release.tar.gz'
    digest = hashlib.sha256()
    left = data['size']
    with regular(source_archive or INBOX / archive.name) as source, archive.open('xb') as target:
        if os.fstat(source.fileno()).st_size != left:
            raise ValueError('Package size differs from signed manifest')
        while left:
            chunk = source.read(min(left, 256 * 1024))
            if not chunk:
                raise ValueError('Package copy was truncated')
            target.write(chunk)
            digest.update(chunk)
            left -= len(chunk)
        if source.read(1) or digest.hexdigest() != data['source_sha256']:
            raise ValueError('Package differs from signed manifest')
    expanded = 0
    with gzip.open(archive, 'rb') as stream:
        while chunk := stream.read(256 * 1024):
            expanded += len(chunk)
            if expanded > EXPANDED_LIMIT:
                raise ValueError('Expanded source exceeds size limit')
    archive.with_suffix('.gz.sha256').write_text(f'{digest.hexdigest()}  {archive.name}\n')
    return archive


class GameInSession(ValueError):
    """Current native game event corroborated by the exact emulator process."""


class ScraperActivityDenied(ValueError):
    pass


def snapshot(proc, state, frontend, extra_busy, *, allow_idle=False, for_launch=False, for_scraper=False):
    def identity(info):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    state_before = identity(state.stat(follow_symlinks=False))
    fields = unique_object(line.split('=', 1) for line in
                           bounded(state, 16384).decode().splitlines() if '=' in line)
    action = fields.get('Action')
    menu = action in ('gamelistbrowsing', 'systembrowsing')
    clip = (action == 'startgameclip' and fields.get('State') == 'selected'
            and fields.get('IsFolder') == '0'
            and fields.get('GamePath', '').startswith(('/recalbox/share/roms/', '/recalbox/share_init/roms/'))
            and fields.get('ActionData') == fields.get('GamePath')
            and fields.get('VideoPath', '').startswith(('/recalbox/share/roms/', '/recalbox/share_init/roms/'))
            and Path(fields.get('VideoPath', '')).suffix.lower() in ('.mp4', '.mkv', '.avi', '.webm', '.mov'))
    idle = allow_idle and (clip or action == 'sleep')
    # These notifications may remain in the file until the next cursor move.
    resumed = fields.get('State') == 'selected' and (
        (action == 'wakeup' and fields.get('ActionData') in ('', '0'))
        or (action in ('stopgameclip', 'endgameclip') and fields.get('ActionData') == ''))
    rom = fields.get('GamePath', '')
    game_sample = (for_launch and action == 'rungame' and fields.get('IsFolder') == '0'
                   and fields.get('Emulator') == 'libretro'
                   and rom.startswith(('/recalbox/share/roms/', '/recalbox/share_init/roms/'))
                   and '..' not in Path(rom).parts)
    permitted = menu or idle or (for_launch and clip) or ((for_launch or for_scraper) and resumed)
    if fields.get('Version') != '2.0' or not (permitted or game_sample):
        if for_scraper:
            raise ScraperActivityDenied('gameplay or launch reported' if action == 'rungame'
                                        else 'native activity unrecognized')
        raise ValueError('Native menu sample missing, busy or unknown')
    frontends = []
    games = []
    for entry in proc.iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            name = (entry / 'comm').read_text().strip()
            argv = (entry / 'cmdline').read_bytes().split(b'\0')
            if name == 'emulationstatio' or Path(os.fsdecode(argv[0])).name == 'emulationstation':
                executable = (entry / 'exe').readlink()
                # Recalbox 10.1.2 runs this exact shell wrapper alongside ES.
                # The truncated comm name can match the frontend's name.
                if (executable == Path('/bin/bash') and
                        argv == [b'/bin/bash', b'/usr/bin/emulationstation-starter', b'']):
                    pass
                elif executable == frontend:
                    frontends.append((entry.name, service.proc_start_at(entry)))
                else:
                    raise ValueError('Unexpected EmulationStation executable')
            labels = [name, *(Path(os.fsdecode(word)).name for word in argv[:3])]
            if any(label in extra_busy or ACTIVITIES.search(label) for label in labels):
                if not game_sample:
                    if for_scraper:
                        raise ScraperActivityDenied('native game, launch, scraper or update process detected')
                    raise ValueError('Native game, launch, scraper or update process detected')
                if (argv[0] == b'/usr/bin/retroarch' and argv[-2:] == [os.fsencode(rom), b'']
                        and (entry / 'exe').readlink() == Path('/usr/bin/retroarch')):
                    games.append((entry.name, service.proc_start_at(entry)))
        except FileNotFoundError:
            if entry.exists():
                raise ValueError('Native process sample incomplete') from None
    if len(frontends) != 1 or identity(state.stat(follow_symlinks=False)) != state_before:
        if for_scraper:
            raise ScraperActivityDenied('native frontend or activity sample changing or ambiguous')
        raise ValueError('Native frontend sample changed or is ambiguous')
    if game_sample:
        if len(games) != 1:
            raise ValueError('Native gameplay process is missing or ambiguous')
        return frontends[0], state_before, False, games[0]
    if for_scraper:
        return frontends[0], state_before, ('clip' if idle and clip else 'sleep' if idle
                                            else 'resume' if resumed else 'menu')
    return frontends[0], state_before, bool(idle)


def activity(*, allow_idle=False, for_launch=False, for_scraper=False):
    proc, state = Path('/proc'), Path('/tmp/es_state.inf')
    config = json.loads(bounded(PRIVATE / 'activity.json', 8192))
    exe = Path(config['frontend'])
    if (not exe.is_absolute() or type(config['busy_names']) is not list
            or not config['busy_names'] or any(not isinstance(name, str) or not name
                                               for name in config['busy_names'])):
        raise ValueError('Missing reviewed native process roster')
    first = snapshot(proc, state, exe, config['busy_names'], allow_idle=allow_idle, for_launch=for_launch,
                     for_scraper=for_scraper)
    # A file predating this frontend generation cannot corroborate this menu.
    boot_time = next(int(line.split()[1]) for line in (proc / 'stat').read_text().splitlines()
                     if line.startswith('btime '))
    if first[1][3] / 1e9 < boot_time + int(first[0][1]) / os.sysconf('SC_CLK_TCK'):
        raise ValueError('Menu snapshot predates the current frontend')
    second = snapshot(proc, state, exe, config['busy_names'], allow_idle=allow_idle, for_launch=for_launch,
                      for_scraper=for_scraper)
    if first != second:
        if for_scraper:
            raise ScraperActivityDenied('native activity changing')
        raise ValueError('Native menu generation or selection changed during sampling')
    if len(first) == 4:
        raise GameInSession
    if for_scraper:
        return first  # Bind scraper work to the exact clip or menu generation.
    # A video clip may rotate while a release is staged. Its selection is
    # irrelevant to maintenance; still recheck frontend identity and busy processes.
    return (first[0], 'idle-media') if first[2] else first[:2]


class CabinetLaunch:
    """Single-flight request to the witnessed native EmulationStation handler."""
    def __init__(self):
        self.next_request = 0

    def request(self, rom, expires):
        if type(expires) not in (int, float) or not 0 < expires - time.monotonic() <= 4:
            return {'error': 'state-unknown'}
        if not isinstance(rom, str) or not re.fullmatch(
                r'/recalbox/share/roms/fbneo/[ -~]{1,220}\.(?:zip|7z)', rom):
            return {'error': 'unsupported-target'}
        path = Path(rom)
        if '|' in rom or path.parent != service.SHARE / 'roms/fbneo':
            return {'error': 'unsupported-target'}
        try:
            with service.control_lock():
                if path.resolve(strict=True) != path or not path.is_file():
                    return {'error': 'unsupported-target'}
                try:
                    activity(for_launch=True)
                except GameInSession:
                    return {'error': 'game-in-session'}
                except (ValueError, OSError):
                    return {'error': 'busy' if time.monotonic() < self.next_request else 'state-unknown'}
                if time.monotonic() < self.next_request:
                    return {'error': 'busy'}
                if time.monotonic() >= expires:
                    return {'error': 'state-unknown'}
                payload = ('START|fbneo|' + rom).encode('ascii')
                # Set the guard before sending. An uncertain send is never retried.
                self.next_request = time.monotonic() + 10
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
                    udp.setblocking(False)
                    if udp.sendto(payload, ('127.0.0.1', 1337)) != len(payload):
                        return {'error': 'launch-unconfirmed'}
        except (ValueError, OSError):
            return {'error': 'state-unknown' if time.monotonic() >= self.next_request
                    else 'launch-unconfirmed'}
        return {'state': 'requested'}


def health(target, running, since):
    if not running or 'web' not in running or any(not service.locked(name) for name in running):
        return False
    if target == '907':
        return False  # 907 has no application-update identity route.
    connection = http.client.HTTPConnection(service.IP, service.PORT, timeout=2)
    try:
        connection.request('GET', '/api/application-updates')
        response = connection.getresponse()
        if response.status != 200 or json.loads(response.read(16384)).get('current') != target:
            return False
    finally:
        connection.close()
    if 'lcd' in running:
        report = json.loads(bounded(service.RUN / 'monitor.json', 8192))
        process = Path('/proc') / str(int(report['pid']))
        if (report['boot_id'] != Path('/proc/sys/kernel/random/boot_id').read_text().strip()
                or int(service.proc_start_at(process)) != report['start_ticks']
                or os.fsencode(service.release_path(target) / 'arcade-unified/lcd/monitor.py')
                not in (process / 'cmdline').read_bytes().split(b'\0')
                or not max(since, time.monotonic() - 15) <= report['monotonic_seconds'] <= time.monotonic()
                or report['subscriber_alive'] is not True or report['png_connected'] is not True
                or report['frame_pending'] is not False or report['output_error'] is not None):
            return False
    return True


def wait_health(target, running, since, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if health(target, running, since):
                return True
        except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
            pass
        time.sleep(1)
    return False


def provider_request(request):
    if (not isinstance(request, dict) or request.get('family') != 'providers'
            or request.get('capability') not in tuple(PROVIDER_PATHS.values())):
        raise ValueError('Invalid provider request')
    action = request.get('operation')
    keys = {'family', 'capability', 'operation'}
    if action in PROVIDER_WRITES:
        keys.add('nonce')
        if not isinstance(request.get('nonce'), str) or not NONCE.fullmatch(request['nonce']):
            raise ValueError('Invalid provider authorization')
    if action in ('edit', 'disable', 'delete'):
        keys.add('id')
        if not isinstance(request.get('id'), str) or not PROVIDER_ID.fullmatch(request['id']):
            raise ValueError('Invalid provider ID')
    if action in ('add', 'edit'):
        keys.add('changes')
        changes = request.get('changes')
        if not isinstance(changes, dict) or not changes or changes.keys() - PROVIDER_FIELDS:
            raise ValueError('Invalid provider fields')
        for key, value in changes.items():
            if key == 'systems':
                valid = (type(value) is list and len(value) <= 100
                         and all(type(item) is str and len(item) <= 40 for item in value))
            elif key == 'enabled':
                valid = type(value) is bool
            elif key in ('priority', 'rate_limit'):
                valid = ((key == 'rate_limit' and value is None)
                         or (type(value) is int and 1 <= value <= 1_000_000))
            else:
                valid = ((key == 'language' and value is None)
                         or (type(value) is str and len(value) <= 2048
                             and not any(0xD800 <= ord(char) <= 0xDFFF for char in value)))
            if not valid:
                raise ValueError('Invalid provider field value')
    if action == 'delete':
        keys.add('confirmed')
        if request.get('confirmed') is not True:
            raise ValueError('Explicit deletion confirmation required')
    if action == 'reorder':
        if 'move' in request:
            keys.update(('id', 'move'))
            if (not isinstance(request.get('id'), str) or not PROVIDER_ID.fullmatch(request['id'])
                    or request['id'] == 'screenscraper' or request['move'] not in ('up', 'down')):
                raise ValueError('Invalid source move')
        else:
            keys.add('order')
            order = request.get('order')
            if (type(order) is not list or len(order) > 128
                    or any(type(item) is not str or not PROVIDER_ID.fullmatch(item) for item in order)
                    or len(set(order)) != len(order)):
                raise ValueError('Invalid provider order')
    if (action != 'list' and action not in PROVIDER_WRITES) or request.keys() != keys:
        raise ValueError('Invalid provider operation')


def protected_provider_file(path, limit):
    info = path.lstat()
    if ((info.st_uid, info.st_gid, info.st_nlink) != (0, 0, 1)
            or not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600):
        raise ValueError('Unsafe protected provider file')
    return bounded(path, limit)


def provider_bundle():
    bundle = PRIVATE / 'provider-runtime'
    service.require_private_directory(PRIVATE, 0o700)
    for directory, names in (
            (bundle, {'config', 'SHA256.json'} | {name for name in PROVIDER_FILES if '/' not in name}),
            (bundle / 'config', {'document-providers-v1.json'})):
        service.require_private_directory(directory, 0o700)
        if directory.stat().st_gid != 0 or {entry.name for entry in directory.iterdir()} != names:
            raise ValueError('Unexpected protected provider bundle contents')
    pin = protected_provider_file(PRIVATE / 'provider.sha256', 128).decode().strip()
    raw = protected_provider_file(bundle / 'SHA256.json', 4096)
    if not secrets.compare_digest(hashlib.sha256(raw).hexdigest(), pin):
        raise ValueError('Protected provider manifest differs from setup pin')
    files = json.loads(raw, object_pairs_hook=unique_object)
    if type(files) is not dict or files.keys() != PROVIDER_FILES:
        raise ValueError('Invalid protected provider manifest')
    for name, digest in files.items():
        source = protected_provider_file(bundle / name, 524288)
        if not isinstance(digest, str) or hashlib.sha256(source).hexdigest() != digest:
            raise ValueError('Protected provider source differs from setup pin')
    return bundle


class ProviderUnavailable(ValueError):
    pass


def call_provider(request):
    bundle = provider_bundle()
    service.require_mount(service.STATE)
    info = service.STATE.lstat()
    if (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (0, 0, 0o755):
        raise ValueError('Unreviewed installed registry owner')
    policy = json.loads(protected_provider_file(bundle / 'SHA256.json', 4096))['document_providers.py']
    legacy = policy == LEGACY_PROVIDER_POLICY
    changes = request.get('changes', {})
    if legacy and (changes.get('adapter') == 'retrokit-metadata'
                   or (request.get('id') == 'libretro-database'
                       and changes.get('access_status') == 'api_metadata_only')):
        raise ProviderUnavailable('The pinned provider helper needs a compatible policy for this source.')
    payload = {key: value for key, value in request.items() if key not in ('nonce', 'family')}
    raw = json.dumps(payload).encode()
    if len(raw) > PROVIDER_REQUEST_LIMIT:
        raise ValueError('Provider request exceeds helper limit')
    try:
        result = subprocess.run(
            ['/usr/bin/python3', '-IB', str(bundle / 'provider_registry_helper.py')],
            input=raw, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd='/', env=service.ENV, extra_groups=[], timeout=12, check=True).stdout
    except subprocess.TimeoutExpired:
        raise ProviderUnavailable('Provider registry timed out. Refresh sources before retrying.') from None
    except subprocess.CalledProcessError as error:
        if error.returncode == 75:
            raise ProviderUnavailable('Provider registry busy. Refresh sources before retrying.') from None
        raise
    if len(result) > PROVIDER_RESULT_LIMIT:
        raise ValueError('Oversized provider result')
    view = json.loads(result, object_pairs_hook=unique_object)
    if request['operation'] == 'list':
        if (type(view) is not dict or view.keys() != {'rows'}
                or type(view['rows']) is not list or len(view['rows']) > 128):
            raise ValueError('Invalid provider result')
        for row in view['rows']:
            if (type(row) is not dict or row.keys() != {'id', 'config'}
                    or type(row['config']) is not dict or row['config'].keys() != PROVIDER_FIELDS):
                raise ValueError('Invalid provider result row')
            provider_request(dict(family='providers', capability=request['capability'],
                                  operation='edit', nonce='a' * 43, id=row['id'],
                                  changes=row['config']))
    elif view != {}:
        raise ValueError('Unexpected provider write result')
    if legacy and request['operation'] == 'list':
        view['legacyPolicy'] = True
    return view


def prepare_scrapers(web_uid, web_gid):
    SCRAPER_ROOT.mkdir(mode=0o755, exist_ok=True)
    service.require_private_directory(SCRAPER_ROOT, 0o755)
    data = SCRAPER_ROOT / 'files'
    try:
        data.mkdir(mode=0o700)
    except FileExistsError:
        pass
    else:
        os.chown(data, web_uid, web_gid)
    info = data.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != web_uid or info.st_gid != web_gid
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError('Scraper data directory ownership differs from web identity')


def scraper_providers(capability, view=None):
    """Export Settings order and dispatch preferences without exposing its database."""
    path = SCRAPER_ROOT / (capability + '-providers.json')
    if view is None:
        service.atomic(path, b'[]', mode=0o644)
        return
    rows = []
    for row in view['rows']:
        config = row['config']
        if row['id'] != 'screenscraper' and config['enabled']:
            rows.append({'id': row['id'], **{key: config[key] for key in
                         ('url', 'adapter', 'systems', 'language', 'rate_limit')}})
    encoded = json.dumps(rows).encode()
    try:
        if bounded(path, PROVIDER_RESULT_LIMIT) == encoded:
            return
    except FileNotFoundError:
        pass
    service.atomic(path, encoded, mode=0o644)


def scraper_control(capability, action='list'):
    path = SCRAPER_ROOT / (capability + '-control.json')
    try:
        config = json.loads(bounded(path, 4096))
    except FileNotFoundError:
        config = {'automatic': True, 'request': ''}
    if action != 'list':
        if action == 'scraper-run':
            config['request'] = secrets.token_urlsafe(32)
        else:
            config['automatic'] = action == 'scraper-auto-on'
        service.atomic(path, json.dumps(config).encode(), mode=0o644)
        return
    report = {}
    try:
        report = json.loads(bounded(SCRAPER_ROOT / 'files' / (capability + '-progress.json'), 8192))
    except (OSError, ValueError):
        pass
    if not isinstance(report, dict):
        report = {}
    if capability == 'cheat' and not any((SCRAPER_ROOT / name).exists()
                                         for name in ('cheat-sources.json', 'cheat-candidates.json')):
        report['index'] = 'Libretro source index missing'
    return {'automatic': config['automatic'], 'report': report}


class PasswordAccess:
    def __init__(self):
        self.sessions = {}

    def login(self, password):
        if password != 'admin':
            return {'status': 403}
        now = time.monotonic()
        self.sessions = {key: value for key, value in self.sessions.items() if value[0] > now}
        if len(self.sessions) >= MAX_SESSIONS:
            self.sessions.pop(next(iter(self.sessions)))
        token = secrets.token_urlsafe(32)
        self.sessions[token] = (now + SESSION_SECONDS, Controller())
        return {'status': 200, 'token': token}

    def controller(self, token):
        if not isinstance(token, str) or not NONCE.fullmatch(token):
            return None
        expires, controller = self.sessions.get(token, (0, None))
        if time.monotonic() >= expires:
            self.sessions.pop(token, None)
            return None
        return controller


class Controller:
    def __init__(self):
        self.offer = None
        self.feed = None
        self.remote = None
        self.staged = None
        self.staged_worker = None
        self.provider_offers = {}

    def pins(self):
        return json.loads(bounded(PRIVATE / BASE, 65536))

    def record(self, pins):
        record = service.read_upgrade()
        if not record or 'receipt' not in record:
            raise ValueError('Expected managed bootstrap or later release')
        if (pins['releases'].get(record['prior'][0]) != record['prior_inventory']
                or pins['releases'].get(record['target']) != record['receipt']['inventory']
                or record['new_manager'] != service.file_sha(PRIVATE / 'pi_service.py')):
            raise ValueError('Managed pair differs from protected pins')
        return record

    @staticmethod
    def verify_offer(data, current, pins, record):
        if 'worker_sha256' in data and not (PRIVATE / BASELINE_WORKER).is_file():
            raise ValueError('Complete the one-time coordinated Settings transition first')
        if (data['current'] != current or data['target'] in pins['releases']
                or data['sequence'] <= pins['sequence']
                or data['prior_runtime_sha256'] != pins['releases'].get(current)
                or data['manager_sha256'] != record['new_manager']):
            raise ValueError('Release is stale, used or does not match this installation')

    def check_feed(self, channel, scratch):
        from datetime import datetime, timezone
        self.remote = None
        self.feed = {'checked': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                     'channel': channel, 'history': []}
        try:
            deadline = time.monotonic() + 25
            candidates = feed_releases(github_bytes(FEED_URL, 512 * 1024, deadline), channel)
            self.feed['history'] = [(version, notes) for _, version, _, notes in candidates]
            pins = self.pins()
            with service.control_lock():
                current = service.selection()[0]
                record = self.record(pins)
            for _, version, assets, _ in candidates:
                payload = github_bytes(*assets['release.json'], deadline)
                signature = github_bytes(*assets['release.sig'], deadline)
                data, offer_hash = verify_manifest(payload, signature, scratch)
                if data['target'] != release_id(version) or data['size'] != assets['release.tar.gz'][1]:
                    raise ValueError('Signed offer does not match its release tag or asset size')
                worker_asset = assets.get(WORKER_ASSET)
                if (worker_asset[1] if worker_asset else None) != data.get('worker_size'):
                    raise ValueError('Worker asset differs from the signed offer')
                try:
                    self.verify_offer(data, current, pins, record)
                except ValueError:
                    continue
                self.remote = (data, offer_hash, assets['release.tar.gz'][0], payload, signature, worker_asset)
                break
            self.feed['message'] = ('Compatible signed update available.' if self.remote
                                    else 'No compatible signed update found in this channel.')
        except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
            self.feed['message'] = 'GitHub check failed. Try Check for Updates again or use a signed local offer.'

    def offer_actions(self, scratch):
        pins = self.pins()
        current = service.selection()[0]
        result = {'current': current, 'actions': {}}
        if current == '907' and service.read_upgrade() is None:
            result['message'] = 'Original 907 restored. Re-enabling updates requires the verified bootstrap.'
            return result
        record = self.record(pins)
        result['phase'] = record['phase']
        receipt = service.read_update()
        if receipt and current in (receipt['current'], receipt['target']):
            result['status'] = receipt['phase']
            result['notes'] = receipt['notes']
        else:
            result['notes'] = service.current_release_notes(service.ROOT / 'releases' / current)
        if self.feed is not None:
            result['feed'] = self.feed
        if self.remote is not None and record['phase'] == 'committed':
            data, offer_hash, *_ = self.remote
            try:
                self.verify_offer(data, current, pins, record)
            except ValueError:
                pass
            else:
                result['actions']['download'] = data['target']
                result['actions']['stage'] = data['target']
                result['remote_signed'] = offer_hash
        if self.staged is not None and receipt and receipt['phase'] == 'staged':
            data, staged = self.staged
            if receipt == staged and record['phase'] == 'committed':
                try:
                    self.verify_offer(data, current, pins, record)
                except ValueError:
                    pass
                else:
                    result['actions']['activate'] = data['target']
        result['runtime'] = pins['releases'].get(current)
        result['high_water'] = pins['sequence']
        result['actions']['rollback'] = record['prior'][0]
        if record['phase'] == 'pending':
            if service.selection() == service.upgrade_selection(record):
                result['actions']['confirm'] = record['target']
        else:
            try:
                data, offer_hash = manifest(INBOX, scratch)
                self.verify_offer(data, current, pins, record)
                result['actions']['install'] = data['target']
                result['signed'] = offer_hash
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                result['local_message'] = str(error) if isinstance(error, ValueError) else 'No readable signed offer.'
        return result

    def providers(self, request):
        provider_request(request)
        action, capability = request['operation'], request['capability']
        listing = dict(family='providers', capability=capability, operation='list')
        selection = None
        if action != 'list':
            expires, selection, nonces, order = self.provider_offers.get(capability, (0, None, {}, []))
            if (time.monotonic() >= expires
                    or not secrets.compare_digest(nonces.get(action, ''), request['nonce'])):
                raise ProviderUnavailable('Source form expired or already used. Refresh sources before retrying.')
            self.provider_offers.pop(capability)
        with service.control_lock():
            self.enabled()
            current = service.selection()
            record = self.record(self.pins())
            if current != service.upgrade_selection(record) or current[0] == '907':
                raise ValueError('Provider controls require the managed installation')
            if selection is not None and current != selection:
                raise ValueError('Release selection changed. Refresh sources.')
            if action != 'list':
                if action == 'reorder' and 'move' in request:
                    latest = call_provider(listing)
                    if order != source_order(latest):
                        raise ValueError('Source order or group changed. Refresh sources.')
                    updated = move_source(order, request['id'], request['move'])
                    request = {**listing, 'operation': 'reorder', 'order': updated, 'nonce': request['nonce']}
                if action in SCRAPER_WRITES:
                    scraper_control(capability, action)
                else:
                    if SCRAPER_ROOT.is_dir():
                        scraper_providers(capability)
                    try:
                        call_provider(request)
                    finally:
                        try:
                            if SCRAPER_ROOT.is_dir():
                                scraper_providers(capability, call_provider(listing))
                        except (OSError, ValueError, subprocess.SubprocessError):
                            pass  # Disabled snapshot stays fail-closed until the next list.
                # Redirect after commit. A failed refresh must not look like a failed write.
                return {'saved': True}
            view = call_provider(listing)
            if SCRAPER_ROOT.is_dir():
                scraper_providers(capability, view)
            view['scraper'] = scraper_control(capability)
        nonces = {operation: secrets.token_urlsafe(32) for operation in PROVIDER_WRITES}
        self.provider_offers[capability] = (time.monotonic() + 120, current, nonces,
                                           source_order(view))
        return {**view, 'nonces': nonces}

    def status(self, path):
        if path not in SECTIONS or path in (SETTINGS, *PROVIDER_PATHS):
            raise ValueError('Unknown Settings page')
        self.enabled()
        if path == SETTINGS + '/logs':
            logs = {}
            for name in ('web', 'lcd'):
                try:
                    with regular(service.RUN / (name + '.log')) as stream:
                        size = os.fstat(stream.fileno()).st_size
                        stream.seek(max(0, size - 4096))
                        logs[name] = stream.read(4096).decode('utf-8', errors='replace')
                except OSError:
                    logs[name] = None
            return {'logs': logs}
        result = {'current': service.selection()[0],
                  'running': {name: service.locked(name) for name in ('web', 'lcd')}}
        if path == SETTINGS + '/maintenance':
            disk = shutil.disk_usage(service.SHARE)
            result.update(free=disk.free, total=disk.total)
            try:
                activity(allow_idle=True)
                result['activity'] = 'Menu, video screensaver, or sleep'
            except (OSError, ValueError):
                result['activity'] = 'Busy or unknown'
        return result

    def dispatch(self, request, scratch):
        if isinstance(request, dict) and set(request) == {'scraperProgress'}:
            capability = request['scraperProgress']
            if capability not in PROVIDER_PATHS.values():
                raise ValueError('Invalid scraper progress request')
            return scraper_control(capability)
        if isinstance(request, dict) and request.get('family') == 'providers':
            return self.providers(request)
        if isinstance(request, dict) and set(request) == {'status'} and isinstance(request['status'], str):
            return self.status(request['status'])
        if request in ({'check': 'stable'}, {'check': 'preview'}):
            self.enabled()
            self.check_feed(request['check'], scratch)
            request = {'view': True}
        if request == {'view': True}:
            with service.control_lock():
                self.enabled()
                view = self.offer_actions(scratch)
            nonce = {action: secrets.token_urlsafe(32) for action in view['actions']}
            self.offer = (nonce, time.monotonic() + 120, view)
            return {**view, 'nonce': nonce}
        if (not isinstance(request, dict) or set(request) != {'action', 'nonce', 'quiet'}
                or not isinstance(request['nonce'], str) or not request['nonce'].isascii()
                or not isinstance(request['action'], str) or request['action'] not in ACTIONS
                or request['quiet'] is not True or self.offer is None):
            raise ValueError('Fresh quiet-menu confirmation is required')
        nonce, expires, view = self.offer
        nonce = nonce.get(request['action'], '')
        if not nonce or not secrets.compare_digest(nonce, request['nonce']) or time.monotonic() >= expires:
            raise ValueError('Action expired. Reload the operator page.')
        self.offer = None
        with service.control_lock():
            self.enabled()
            if self.offer_actions(scratch) != view or request['action'] not in view['actions']:
                raise ValueError('Release or selection changed. Reload the operator page.')
        # Stage uses the same manager lock internally. Revalidate again under
        # that lock at stage entry and under it immediately before switch.
        outcome = self.act(request['action'], view, scratch)
        if RUNNING_WORKER_SHA and not worker_matches_selection():
            return {**outcome, 'current': service.selection()[0]}
        fresh = self.dispatch({'view': True}, scratch)
        return {**fresh, **outcome}

    @staticmethod
    def enabled():
        if not service.PERSISTENT_ENABLE.is_file():
            raise ValueError('Update service is stopped')

    def stage_archive(self, data, scratch, quiet, source=None, worker=None):
        if 'worker_sha256' in data:
            worker = verify_worker(data, worker)
        service.require_update_capacity(scratch, 2 * data['size'] + REQUEST_RESERVE, SCRATCH_FLOOR)
        archive = verified_archive(data, scratch, source) if source else verified_archive(data, scratch)
        args = argparse.Namespace(source=archive, source_sha256=data['source_sha256'],
                                  prior_runtime_sha256=data['prior_runtime_sha256'],
                                  private_scratch=scratch, expanded_limit=EXPANDED_LIMIT)
        receipt = installer.upgrade(args, data['target'], mode='stage', quiet=quiet)
        self.staged = (data, receipt)
        self.staged_worker = worker
        return receipt

    def import_release(self, stream, scratch):
        self.enabled()
        header = stream.read(16)
        if len(header) != 16 or not header.startswith(b'ARCADE1\n'):
            raise ValueError('Expected an Arcade signed import package')
        manifest_size = int.from_bytes(header[8:12], 'big')
        signature_size = int.from_bytes(header[12:16], 'big')
        if not 0 < manifest_size <= 4096 or not 0 < signature_size <= 1024:
            raise ValueError('Invalid import manifest or signature size')
        data, _ = verify_manifest(stream.read(manifest_size), stream.read(signature_size), scratch)
        with service.control_lock():
            pins = self.pins()
            record = self.record(pins)
            if record['phase'] != 'committed':
                raise ValueError('Resolve the current trial before staging another release')
            self.verify_offer(data, service.selection()[0], pins, record)
        service.require_update_capacity(scratch, 3 * data['size'] + data.get('worker_size', 0)
                                        + REQUEST_RESERVE, SCRATCH_FLOOR)
        uploaded = scratch / 'upload.tar.gz'
        with uploaded.open('xb') as dest:
            remaining = data['size']
            while remaining:
                chunk = stream.read(min(UPLOAD_CHUNK, remaining))
                if not chunk:
                    raise ValueError('Import package is incomplete')
                dest.write(chunk)
                remaining -= len(chunk)
        worker = stream.read(data.get('worker_size', 0))
        if stream.read(1):
            raise ValueError('Import package exceeds signed size')
        reserved = activity(allow_idle=True)

        def quiet(*_args):
            self.enabled()
            if activity(allow_idle=True) != reserved:
                raise ValueError('Cabinet activity changed during staging')

        self.stage_archive(data, scratch, quiet, uploaded, worker)
        return {**self.dispatch({'view': True}, scratch), 'message': f'{data["target"]} verified and staged.'}

    def act(self, action, view, scratch):
        pins = self.pins()
        target = view['actions'][action]
        deadline = time.monotonic() + 600
        reserved = activity(allow_idle=True) if action != 'confirm' else None

        def quiet(_action=None, _target=None):
            self.enabled()
            if time.monotonic() >= deadline or activity(allow_idle=True) != reserved:
                raise ValueError('Cabinet activity changed after confirmation')

        if action in ('install', 'download', 'stage', 'activate'):
            if action == 'activate':
                data, receipt = self.staged
            else:
                source_archive = None
                worker = None
                if action == 'install':
                    data, offer_hash = manifest(INBOX, scratch)
                    if offer_hash != view['signed']:
                        raise ValueError('Signed offer changed')
                    if 'worker_size' in data:
                        worker = bounded(INBOX / WORKER_ASSET, WORKER_LIMIT)
                else:
                    data, offer_hash, url, payload, signature, *extra_assets = self.remote
                    if verify_manifest(payload, signature, scratch) != (data, view['remote_signed']):
                        raise ValueError('Signed offer changed')
                    service.require_update_capacity(scratch, 3 * data['size'] + data.get('worker_size', 0)
                                                    + REQUEST_RESERVE, SCRATCH_FLOOR)
                    source_archive = scratch / 'download.tar.gz'
                    with source_archive.open('xb') as stream:
                        github_read(url, data['size'], time.monotonic() + 50, stream)
                    if 'worker_size' in data:
                        worker = github_bytes(*extra_assets[0], time.monotonic() + 25)
                    quiet()
                receipt = self.stage_archive(data, scratch, quiet, source_archive, worker)
                if action == 'stage':
                    return {'message': f'{target} verified and staged.'}
            with service.control_lock():
                pins = self.pins()
                record = self.record(pins)
                self.verify_offer(data, service.selection()[0], pins, record)
                current, (trial, destination) = service.browser_plan(
                    'install', target, data['prior_runtime_sha256'], receipt['inventory'])
                if current != view['current'] or trial['receipt'] != receipt:
                    raise ValueError('Selection or verified stage changed')
                quiet()
                pins['releases'][target] = receipt['inventory']
                pins['sequence'] = data['sequence']
                service.require_update_capacity(PRIVATE, service.OVERLAY_RESERVE, service.OVERLAY_FLOOR)
                if 'worker_sha256' in data:
                    save_worker_pair(data, receipt, self.staged_worker, pins)
                service.atomic(PRIVATE / BASE, json.dumps(pins).encode())
                since = time.monotonic()
                service.switch_upgrade(trial, destination, (PRIVATE / 'pi_service.py').read_bytes(),
                                       before_recovery=quiet)
                if wait_health(target, trial['running'], since):
                    return {'message': 'Application trial started. Reopen Settings after the restart, then check the library and LCD before confirming.'}
                pair = service.recovery_pair(trial)
                quiet()
                service.recover_upgrade(trial, restart=True, pair=pair)
                return {'message': 'Service health check failed. Previous release restored.'}
        with service.control_lock():
            record = self.record(pins)
            if (service.selection()[0] != view['current']
                    or target != (record['target'] if action == 'confirm' else record['prior'][0])):
                raise ValueError('Selection changed')
            service.upgrade_boot_contract()
            if service.file_sha(service.ROOT / 'pi_service.py') != record['new_manager']:
                raise ValueError('Installed manager differs from protected pin')
            service.verified_runtime(service.release_path(record['target']), record['receipt']['inventory'])
            if (PRIVATE / BASELINE_WORKER).is_file():
                verified_selected_worker(record.get('parent'), pins, record['prior'])
            if action == 'confirm':
                if (PRIVATE / BASELINE_WORKER).is_file() and not worker_matches_selection():
                    raise ValueError('Wait for the Settings worker to restart before confirming')
                if (record['phase'] != 'pending' or service.selection() != service.upgrade_selection(record)
                        or not wait_health(target, record['running'], 0, timeout=3)):
                    raise ValueError('Trial health is unavailable')
                service.recovery_pair(record)
                service.write_upgrade(dict(record, phase='committed'))
                service.report_update(record['receipt'], 'confirmed')
                return {'message': 'Trial confirmed.'}
            pair = service.recovery_pair(record)
            quiet()
            service.write_upgrade(dict(record, phase='pending'))
            service.recover_upgrade(record, restart=True, pair=pair)
            return {'message': 'Previous release selected. Check the library and LCD.'}


def settings_shell(title, content, view=None, path=None):
    brand = ('<a class="brand" href="/" aria-label="Arcade Companion library">'
             '<span class="mark" aria-hidden="true">✦</span>'
             '<span>Arcade <small>Companion</small></span></a>')
    nav = ''
    if path:
        groups = []
        for label, suffixes in SETTINGS_GROUPS:
            links = []
            for suffix in suffixes:
                href = SETTINGS + suffix
                current = ' aria-current="page"' if path == href else ''
                links.append(f'<a href="{href}"{current}>{SECTIONS[href]}</a>')
            groups.append(f'<div class="settings-group"><h2>{label}</h2>{"".join(links)}</div>')
        links = f'<nav class="settings-nav" aria-label="Settings">{"".join(groups)}</nav>'
        nav = ('<div class="settings-nav-desktop" hidden>' + links + '</div>'
               + '<details class="settings-nav-mobile settings-panel"><summary>Settings sections</summary>'
               + links + '</details>')
    layout = 'settings-layout' if path else 'settings-login'
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<meta name="theme-color" content="#14151d">'
            '<link rel="stylesheet" href="/style.css">'
            + ('<script defer src="/app.js"></script>' if path in PROVIDER_PATHS else '') +
            f'<title>{title} | Arcade Companion</title></head><body class="settings-body">'
            f'<header class="settings-bar"><div>{brand}<div class="settings-bar-actions">'
            '<a class="secondary" href="/">Library</a>'
            f'{logout_form(view or {})}</div></div></header>'
            f'<main class="cabinet-settings {layout}">{nav}'
            f'<article><h1>{title}</h1>{content}</article></main></body></html>').encode()


def settings_page(path, content, view):
    return settings_shell(SECTIONS[path], content, view, path)


def settings_message(message):
    return f'<p class="settings-message" role="status">{html.escape(message)}</p>' if message else ''


def settings_facts(items, *, extra_class=""):
    return f'<dl class="settings-facts{extra_class}">' + ''.join(
        f'<div><dt>{label}</dt><dd>{html.escape(value)}</dd></div>' for label, value in items
    ) + '</dl>'


def page(view):
    escape = html.escape
    actions = view.get('actions', {})
    labels = {'install': 'Install signed local offer', 'download': 'Download and install',
              'stage': 'Download and stage', 'activate': 'Install staged release',
              'confirm': 'Confirm trial', 'rollback': 'Roll back to'}
    forms = {}
    idle = 'Leave the cabinet at the menu, video screensaver, or sleep until the operation finishes.'
    for action, target in actions.items():
        nonce = view.get('nonce', {}).get(action)
        if not nonce:
            continue
        quiet = (f'<label class="settings-check"><input type="checkbox" name="quiet" value="yes" required>'
                 f'<span>{idle}</span></label>'
                 if action != 'confirm' else '<input type="hidden" name="quiet" value="yes">')
        button = 'primary' if action in ('confirm', 'activate') else 'secondary'
        forms[action] = (
            f'<form class="settings-operation" method="post" action="/settings">'
            f'<input type="hidden" name="nonce" value="{escape(nonce)}">{quiet}'
            f'<button class="{button}" name="action" value="{action}">'
            f'{labels[action]} {escape(display_version(target))}</button></form>')
    feed = view.get('feed', {})
    selected = ' selected' if feed.get('channel') == 'preview' else ''
    history = ''.join(f'<details><summary>{escape(version)}</summary>'
                      f'<p class="update-notes">{escape(notes or "No notes supplied.")}</p></details>'
                      for version, notes in feed.get('history', ()))
    phases = {'pending': 'Trial awaiting confirmation', 'committed': 'Confirmed',
              'confirmed': 'Confirmed', 'staged': 'Staged', 'switching': 'Installing',
              'restored': 'Rolled back'}
    pending = view.get('phase') == 'pending'
    phase = ('Trial awaiting confirmation' if pending else
             phases.get(view.get('status')) or phases.get(view.get('phase'), 'Unavailable'))
    notes = view.get('notes')
    runtime = view.get('runtime')
    high_water = view.get('high_water')
    receipt = ''
    if (view.get('phase') in ('committed', 'pending')
            and isinstance(runtime, str) and service.SHA.fullmatch(runtime)
            and type(high_water) is int and high_water >= 0):
        state = 'Trial awaiting confirmation' if pending else 'Confirmed selection'
        receipt = (
            '<details class="settings-panel"><summary>Installed release receipt</summary>'
            '<p class="update-notes">'
            f'Selected release ID: {escape(view["current"])}\n'
            f'Selection status: {state}\n'
            f'Pinned runtime inventory SHA-256: {runtime}\n'
            f'Accepted sequence high-water mark: {high_water}'
            '</p></details>'
        )
    facts = settings_facts([
        ('Installed version', display_version(view.get('current'))),
        ('Release status', phase),
        ('Available version', display_version(actions.get('download')
                                             or actions.get('activate') or actions.get('install')
                                             or ('None verified' if feed else 'Not checked'))),
        ('Last checked', feed.get('checked', 'Never this session').replace('T', ' ').replace('+00:00', ' UTC')),
    ])
    trial = ('<section class="settings-panel trial"><h2>Trial awaiting confirmation</h2>'
             '<p>Check the library and cabinet LCD before confirming this release.</p>'
             + forms.get('confirm', '') + '</section>') if pending or 'confirm' in forms else ''
    updates = ''.join(forms.get(action, '') for action in ('activate', 'download', 'stage'))
    recovery = forms.get('rollback', '')
    if view.get('phase') == 'committed':
        recovery += (
            '<form class="settings-operation" method="post" action="/settings/import" enctype="multipart/form-data">'
            '<h3>Import a signed release</h3>'
            f'<p>{idle}</p>'
            '<label class="settings-field">Arcade package'
            '<input type="file" name="package" accept=".arcade" required></label>'
            '<button class="secondary">Verify and stage</button></form>'
            + forms.get('install', '') + settings_message(view.get('local_message', '')))
    content = (
        trial + '<section class="settings-panel" aria-label="Update status">' + facts
        + settings_message(view.get('message', '')) + settings_message(feed.get('message', ''))
        + '<div class="settings-actions"><form class="settings-actions" method="post" action="/settings">'
        '<label class="settings-field">Channel'
        '<select name="channel"><option value="stable">Stable</option>'
        f'<option value="preview"{selected}>Preview</option></select></label>'
        '<button class="primary">Check for Updates</button></form>'
        '<a class="secondary" href="/settings">Refresh status</a></div></section>'
        + (f'<section class="settings-panel"><h2>Install an update</h2>{updates}</section>' if updates else '')
        + (f'<details class="settings-panel"><summary>Release notes</summary>'
           f'<p class="update-notes">{escape(notes)}</p></details>' if notes else '')
        + receipt
        + (f'<details class="settings-panel"><summary>Release history</summary>{history}</details>' if history else '')
        + (f'<details class="settings-panel"><summary>Advanced &amp; recovery</summary>{recovery}</details>'
           if recovery else ''))
    return settings_page(SETTINGS, content, view)


def status_page(path, view):
    page_id = path.rsplit('/', 1)[1]
    running = view.get('running', {})

    def process_status(name):
        if name not in running:
            return 'Unavailable'
        return 'Running' if running[name] else 'Stopped'

    def capacity(value):
        return f'{value / 1024**3:,.1f} GiB' if type(value) is int else 'Unavailable'

    if page_id == 'logs':
        content = ''.join(
            f'<h2>{label}</h2><pre tabindex="0">{html.escape(view.get("logs", {}).get(name) or "No recent log available.")}</pre>'
            for name, label in (('web', 'Website'), ('lcd', 'LCD')))
    elif page_id == 'maintenance':
        content = settings_facts([('Share capacity', capacity(view.get('total'))),
                                  ('Free space', capacity(view.get('free'))),
                                  ('Cabinet activity', view.get('activity', 'Unavailable'))])
    elif page_id == 'lcd':
        content = settings_facts([('LCD service', process_status('lcd'))])
    else:
        content = settings_facts([('Installed release', display_version(view.get('current'))),
                                  ('Website service', process_status('web')),
                                  ('LCD service', process_status('lcd'))])
    return settings_page(path, '<section class="settings-panel">' + content
                         + settings_message(view.get('message', ''))
                         + f'<a class="secondary" href="{path}">Refresh status</a></section>', view)


def scraper_progress_parts(scraper):
    report = scraper.get('report', {})
    def count(value):
        return value if type(value) is int and 0 <= value <= 2**53 - 1 else None

    def shown(value):
        return '—' if value is None else f'{value:,}'

    def label(value, limit=180):
        if not isinstance(value, str) or not value:
            return '—'
        return value[:limit].encode('utf-8', errors='replace').decode('utf-8')

    def stamp(value):
        if type(value) is int and 0 <= value <= 4102444800:
            return time.strftime('%Y-%m-%d %H:%M', time.localtime(value))
        return '—'

    checked, total = (count(report.get(key)) for key in ('checked', 'total'))
    full = report.get('accounting') == 1
    progress_label = 'Library games accounted for' if full else 'Source eligible games checked'
    meter = (f'<progress aria-label="{progress_label}"'
             + (f' max="{total or 1}" value="{checked}"'
                if total is not None and checked is not None and checked <= total else '')
             + '></progress>')
    automatic = scraper.get('automatic')
    percentage = (f'{checked / total:.1%}' if checked is not None and total and checked <= total
                  else '0%' if checked == total == 0 else '—')
    size = count(report.get('downloadedBytes'))
    bytes_label = shown(size)
    if size is not None:
        for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB'):
            if size < 1024 or unit == 'PiB':
                bytes_label = f'{size:,} B' if unit == 'B' else f'{size:,.1f} {unit}'
                break
            size /= 1024
    summary = settings_facts([
        ('Games checked', shown(checked)),
        *(([('Metadata searched', shown(count(report.get('searched')))),
             ('Pending', shown(count(report.get('pending')))),
             ('Retrying', shown(count(report.get('retrying'))))]) if full else [('Source eligible', shown(total))]),
        ('Library games', shown(count(report.get('library')))),
    ], extra_class=' scraper-counts')
    details = settings_facts([
        ('Automatic', 'On' if automatic is True else 'Off' if automatic is False else '—'),
        ('Status', label(report.get('state', 'Waiting for web worker'))),
        ('Cabinet activity', label(report.get('activity'))),
        ('Current game', label(report.get('current'), 120)),
        ('Current source', label(report.get('source'), 64)),
        ('Downloaded this pass', bytes_label),
        ('Last download', stamp(report.get('lastSuccess'))),
        ('Source index', label(report.get('index'))),
    ])
    outcomes = report.get('outcomes')
    tiles = ''
    categories = ('downloaded', 'native present', 'already acquired', 'candidate', 'no match',
                  'unsupported', 'deferred', 'skipped') if full else (
                      'downloaded', 'native present', 'already acquired', 'no match', 'error', 'blocked')
    for item in categories:
        value = count(outcomes.get(item, 0)) if isinstance(outcomes, dict) else None
        tiles += f'<div><dt>{item.capitalize()}</dt><dd>{shown(value)}</dd></div>'
    reasons = report.get('reasons')
    if full and isinstance(reasons, dict) and reasons:
        details += '<details><summary>Outcome reasons</summary>' + settings_facts([
            (label(reason), shown(count(number))) for reason, number in list(reasons.items())[:25]
        ]) + '</details>'
    history = report.get('history')
    events = []
    if isinstance(history, list):
        for event in reversed(history[-8:]):
            if isinstance(event, dict):
                when, game, source, state = map(html.escape, (
                    stamp(event.get('time')), label(event.get('game'), 120),
                    label(event.get('source'), 64), label(event.get('state'))))
                events.append(f'<li><strong>{game}</strong><span>{state}</span>'
                              f'<small>{when} · {source}</small></li>')
    activity = ('<h2>Recent activity</h2><p>Last 8 events at most, newest first.</p>'
                + ('<ul class="scraper-events">' + ''.join(events) + '</ul>'
                   if events else '<p>No recent activity.</p>'))
    overview = (f'<p class="scraper-percent"><strong>{percentage}</strong> checked</p>{meter}{summary}'
                f'<dl class="scraper-tiles">{tiles}</dl>{details}')
    parts = {'overview': overview, 'activity': activity}
    guides = report.get('guideDiscovery')
    if isinstance(guides, dict):
        done, total = (count(guides.get(key)) for key in ('checked', 'total'))
        parts['guides'] = settings_facts([
            ('Status', label(guides.get('state'))),
            ('Library accounted for', f'{shown(done)} / {shown(total)}'),
            ('Catalog-linked observations', shown(count(guides.get('catalogLinked')))),
            ('Pending', shown(count(guides.get('pending')))),
            ('Next retry', stamp(guides.get('retryAt'))),
        ])
    else:
        parts['guides'] = '<p>Guide discovery progress is not available yet.</p>'
    return parts


def scraper_progress_html(scraper):
    return '<div data-progress-report>' + ''.join(
        f'<div data-progress-part="{part}">{markup}</div>'
        for part, markup in scraper_progress_parts(scraper).items()) + '</div>'


SOURCE_ADAPTERS = {
    'archive-api': 'Internet Archive direct PDFs',
    'retrokit-metadata': 'RetroKit manual catalog',
    'libretro-snapshot': 'Libretro reviewed snapshot',
    'cheat-reference': 'Libretro cheat catalog',
}
SOURCE_SYSTEMS = dict(
    fbneo='FinalBurn Neo', mame='MAME', neogeo='Neo Geo', nes='Nintendo Entertainment System',
    snes='Super Nintendo', gb='Game Boy', gbc='Game Boy Color', gba='Game Boy Advance',
    n64='Nintendo 64', nds='Nintendo DS', psx='PlayStation', psp='PlayStation Portable',
    megadrive='Sega Mega Drive', mastersystem='Sega Master System', gamegear='Sega Game Gear',
    segacd='Sega CD', saturn='Sega Saturn', dreamcast='Sega Dreamcast', pcengine='PC Engine',
    atari2600='Atari 2600', atari5200='Atari 5200', atari7800='Atari 7800',
    atarilynx='Atari Lynx', atarijaguar='Atari Jaguar',
)
# Built-in sign-in presets follow docs/PROVIDER_AUTHENTICATION_REVIEW.md (2026-12-06).
# Kinds: none, optional, native, unknown. Unknown is never shown as "no sign-in".
# Optional credentials are not entered here: Settings uses plaintext LAN HTTP and
# no encrypted provisioning path or credential consumer exists (docs/RC7_FINAL_SETTINGS.md).
# Every current public search works without them.
CREDENTIAL_PENDING = ('Not needed for current public searches. Optional sign-in cannot be entered '
                      'here because Settings uses unencrypted LAN HTTP, which must not carry '
                      'reusable credentials.')
SOURCE_PRESETS = (
    # (host, path prefix, kind, sign-in label, setup instruction, documentation, benchmark evidence)
    ('archive.org', '/details/retrokit-manuals', 'optional', 'None for the public catalog',
     'Optional Internet Archive login applies only to supported account-specific downloads. '
     + CREDENTIAL_PENDING, 'https://retrokit.dev/manual/settings',
     'Benchmark candidate: 10 of 10 sample games had a title and system catalog match '
     '(8 English). No verified file acquisition.'),
    ('archive.org', '', 'optional', 'None for public metadata',
     'An optional account applies only to eligible account-specific operations. ' + CREDENTIAL_PENDING,
     'https://doc-tools.readthedocs.io/en/ia-test-gsod/item-search-apis.html',
     'Benchmark candidate: 1 of 10 sample games in the arcade manuals collection; broader '
     'search found potential results for 8 of 10. No verified file acquisition.'),
    ('www.screenscraper.fr', '', 'native', 'Managed by Recalbox',
     'Recalbox keeps its own ScreenScraper sign-in. Change it in the Recalbox scraper menu. '
     'Companion does not copy or reuse it.', 'https://www.screenscraper.fr/webapi2.php', ''),
    ('github.com', '/libretro/libretro-database', 'optional', 'None for public data',
     'An optional GitHub token only raises the API request quota. ' + CREDENTIAL_PENDING,
     'https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api',
     'Benchmark candidate: correct-system title matches for 6 of 10 sample games. '
     'No verified file acquisition.'),
    ('github.com', '/finalburnneo/FBNeo-cheats', 'optional', 'None for public data',
     'An optional GitHub token only raises the API request quota. ' + CREDENTIAL_PENDING,
     'https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api',
     'Benchmark candidate: exact sf2 match only among the arcade sample games. '
     'Item rights and adapter readiness are pending.'),
    ('arcarc.xmission.com', '', 'none', 'None for the public directory',
     'Automated mirroring is not permitted.', 'https://arcarc.xmission.com/archive/', ''),
    ('arcadertfm.com', '', 'unknown', 'Unknown for automated access',
     'Public browsing needs no sign-in, but no automated endpoint is verified.',
     'https://arcadertfm.com/licence', ''),
    ('www.gamesdatabase.org', '', 'unknown', 'Unknown for automated access',
     'Written approval is required. An ordinary account is not sufficient.',
     'https://www.gamesdatabase.org/tou', ''),
    ('www.progettosnaps.net', '', 'unknown', 'Unknown for automated access',
     'No verified sign-in or API contract.', 'https://www.progettosnaps.net/', ''),
    ('www.arcade-museum.com', '', 'unknown', 'Unknown for automated access',
     'Written approval is required.', 'https://www.arcade-museum.com/terms-of-use', ''),
    ('www.replacementdocs.com', '', 'unknown', 'Unknown',
     'No verified automated sign-in contract.', 'https://replacementdocs.com/download.php', ''),
    ('replacementdocs.com', '', 'unknown', 'Unknown',
     'No verified automated sign-in contract.', 'https://replacementdocs.com/download.php', ''),
    ('www.mamecheat.co.uk', '', 'unknown', 'Unknown',
     'No verified sign-in contract.', 'https://www.mamecheat.co.uk/', ''),
    ('gamehacking.org', '', 'unknown', 'Unknown for automated access',
     'Public browsing only. No verified API sign-in contract.', 'https://gamehacking.org/download', ''),
    ('www.neoseeker.com', '', 'unknown', 'Unknown for automated access',
     'Written permission is required.', 'https://www.neoseeker.com/info/legal.html', ''),
)
# Tested rankings from the ten-game review of 2026-12-06 (docs/RC7_GUIDE_BACKEND.md,
# private development benchmark logs). Evidence only: the owner's
# saved source priority stays authoritative and is never reordered from these.
# (name, measured result, limitation)
GUIDE_RANKING = (
    ('Shmups Wiki', 'Reviewed links for 2 of 10 sample games',
     'Gameplay guides for Ikaruga and Chaos Field (Dreamcast).'),
    ('MKKomplete', 'Reviewed link for 1 of 10', 'Street Fighter II World Warrior move list (arcade). '
     'Its source repository is rechecked for changes weekly.'),
    ('MKWarehouse', 'Reviewed link for 1 of 10', 'Mortal Kombat 3 codes (arcade revision 2.1).'),
    ('StrategyWiki', 'Candidates for 4 of 10, none reviewed yet',
     'Matched automatically by title through the public Wikidata catalog. Game pages may show these '
     'only as catalog matches, not as reviewed guides.'),
    ('GameFAQs', 'Candidates for 2 of 10, none reviewed yet', 'No automated access. Reviewed by hand only.'),
    ('Gaming History', 'Supporting evidence for 1 of 10', 'Confirms the Mortal Kombat 3 revision. Not a player guide.'),
    ('RetroAchievements', 'Release context for 1 of 10', 'Identifies the Ikaruga release. Little play instruction.'),
)
MANUAL_RANKING = (
    ('RetroKit manual catalog', 'Catalog candidates for 10 of 10 sample games (8 English)',
     'Metadata only. No verified file download yet.'),
    ('Internet Archive', 'In the arcade manuals collection for 1 of 10. Broad search: possible results for 8 of 10',
     'Broad results include other editions and unclear rights. No verified file download yet.'),
)
CHEAT_RANKING = (
    ('Libretro Database', 'Same-platform leads for 6 of 10 sample games (4 exact edition)',
     'Console cheats. Runtime match and item rights still need review.'),
    ('FBNeo Cheats', 'Exact match for 1 of 2 arcade sample games (sf2)',
     'Arcade only. No mk3 file. Runtime match and item rights still need review.'),
)
UNTESTED_NOTE = {
    'manual': 'Other manual sources were not tested because written approval is required or '
              'automated access is unknown.',
    'cheat': 'Pugsy MAME Cheats was not tested because research access was blocked.',
}
# Observed readiness strings that mean the last idle check succeeded.
READINESS_PASSED = frozenset(('Pinned TSV validated', 'Pinned catalog validated',
                              'Reviewed member index loaded', 'Metadata connection verified'))


def source_preset(url):
    """Return the reviewed sign-in preset for a source URL, or the custom default."""
    try:
        parts = urlsplit(url if isinstance(url, str) else '')
        host, path = (parts.hostname or '').lower(), parts.path
    except ValueError:
        host, path = '', ''
    for preset_host, prefix, kind, label, setup, docs, evidence in SOURCE_PRESETS:
        if host == preset_host and path.casefold().startswith(prefix.casefold()):
            return dict(kind=kind, label=label, setup=setup, docs=docs, evidence=evidence)
    return dict(kind='unknown', label='Unknown (custom source)',
                setup='Custom sources may use only sign-in modes implemented by their adapter. '
                      'No credential entry is available.', docs='', evidence='')


ARCHIVE_MANUALS_URL = 'https://archive.org/details/arcademanuals'
RETROKIT_MANUALS_URL = 'https://archive.org/details/retrokit-manuals'
LIBRETRO_DATABASE_URL = 'https://github.com/libretro/libretro-database'


def source_availability(row, legacy):
    config = row['config']
    native = row['id'] == 'screenscraper'
    adapter, url = config['adapter'], config['url']
    access = config.get('access_status')
    archive = adapter == 'archive-api' and url == ARCHIVE_MANUALS_URL
    retrokit = adapter == 'retrokit-metadata' and url == RETROKIT_MANUALS_URL
    libretro = adapter in ('cheat-reference', 'libretro-snapshot') and url == LIBRETRO_DATABASE_URL
    status, advice, readiness_key, can_enable = 'Unavailable', 'Choose a supported source below.', '', False
    if native:
        status, advice = 'Native only', 'Manage ScreenScraper in Recalbox.'
    elif archive:
        status, advice = 'Disabled', 'Searches public metadata and checks eligible direct PDFs.'
        readiness_key, can_enable = 'archive', access in ('unreviewed', 'api_metadata_only')
    elif legacy and (retrokit or libretro and access != 'written_permission_verified'):
        status, advice = 'Setup needed', 'Install a compatible provider policy through the approved kit procedure.'
    elif retrokit and access in ('unreviewed', 'api_metadata_only'):
        status, advice = 'Disabled', 'Prepare a pinned ManualKit TSV for each system you want to search.'
        readiness_key, can_enable = 'retrokit', True
    elif libretro:
        status, advice = 'Setup needed', 'Prepare a pinned title catalog and review exact runtime and item rights for downloads.'
        readiness_key = 'libretro'
        can_enable = (adapter == 'cheat-reference' and not legacy
                      and access in ('unreviewed', 'api_metadata_only')
                      or access == 'written_permission_verified' and bool(config.get('access_evidence')))
        if not can_enable:
            status = 'Restricted'
            advice = 'This source requires verified permission before it can be enabled.'
    elif access in ('written_permission_required', 'no_mirroring'):
        status, advice = 'Restricted', 'Obtain permission from the source owner. This adapter has no installed search.'
    if not can_enable and archive:
        status, advice = 'Restricted', 'Review source access before enabling.'
    group = ('native' if native else 'active' if config['enabled'] else 'ready' if can_enable
             else 'setup' if status == 'Setup needed' else 'inactive')
    return group, status, advice, readiness_key


def source_order(view):
    legacy = view.get('legacyPolicy')
    return [(row['id'], source_availability(row, legacy)[0])
            for row in view.get('rows', []) if row['id'] != 'screenscraper']


def move_source(order, provider_id, direction):
    ids = [key for key, _ in order]
    if provider_id not in ids:
        raise ValueError('Source cannot be reordered.')
    position = ids.index(provider_id)
    group = order[position][1]
    positions = [index for index, (_, key) in enumerate(order) if key == group]
    neighbor = positions.index(position) + (1 if direction == 'down' else -1)
    if not 0 <= neighbor < len(positions):
        raise ValueError('Source is already at the end of its group.')
    target = positions[neighbor]
    # Swap only the two group neighbors, leaving other sources in their saved slots.
    ids[position], ids[target] = ids[target], ids[position]
    return ids


def provider_page(capability, view):
    escape = html.escape
    path = next(path for path, name in PROVIDER_PATHS.items() if name == capability)
    rows = view.get('rows', [])
    nonces = view.get('nonces', {})
    legacy = view.get('legacyPolicy')

    def form(action, content, provider_id=None, label=None, accessible=None):
        hidden = f'<input type="hidden" name="id" value="{escape(provider_id)}">' if provider_id else ''
        aria = f' aria-label="{escape(accessible)}"' if accessible else ''
        return (f'<form class="source-{action}" method="post" action="{path}">'
                f'<input type="hidden" name="nonce" value="{escape(nonces[action])}">'
                f'<input type="hidden" name="operation" value="{action}">{hidden}{content}'
                f'<button class="{"primary" if action in ("add", "edit") else "secondary"}"{aria}>'
                f'{label or action.title()}</button></form>')

    def config_inputs(config):
        def field(key, label, kind='text', constraints=''):
            value = config.get(key)
            value = '' if value is None else str(value)
            return (f'<label class="settings-field">{label}<input type="{kind}" name="config_{key}"'
                    f' value="{escape(value)}" {constraints}></label>')

        selected = config['adapter']
        adapters = ('cheat-reference', 'libretro-snapshot')
        if capability == 'manual':
            adapters = ('archive-api',) if legacy else ('archive-api', 'retrokit-metadata')
        options = ''.join(
            f'<option value="{escape(value)}"' + (' selected' if value == selected else '')
            + f'>{escape(SOURCE_ADAPTERS.get(value, "Existing source type"))}</option>'
            for value in dict.fromkeys((*adapters, selected)))
        language = config.get('language') or ('en' if capability == 'manual' else '')
        languages = {'en': 'English', 'any': 'Prefer English, allow other languages',
                     '': 'Any language', 'fr': 'French', 'de': 'German', 'ja': 'Japanese', 'es': 'Spanish'}
        language_options = ''.join(
            f'<option value="{escape(value)}"' + (' selected' if value == language else '')
            + f'>{escape(languages.get(value, value))}</option>'
            for value in dict.fromkeys((*(languages.keys() if capability == 'cheat'
                                         else ('en', 'any', 'fr', 'de', 'ja', 'es')), language)))
        selected_systems = config.get('systems', ())
        systems = ''.join(
            f'<option value="{escape(system)}"' + (' selected' if system in selected_systems else '')
            + f'>{escape(SOURCE_SYSTEMS.get(system, system))}</option>'
            for system in sorted(SOURCE_SYSTEMS.keys() | set(selected_systems),
                                 key=lambda system: SOURCE_SYSTEMS.get(system, system).casefold()))
        return (field('name', 'Name', constraints='required maxlength="120"')
                + '<details><summary>Advanced settings</summary><div class="source-fields">'
                + field('url', 'Source URL', 'url', 'required maxlength="2048"')
                + f'<label class="settings-field">Adapter<select name="config_adapter">{options}</select></label>'
                + field('priority', 'Priority', 'number', 'required min="1" max="1000000"')
                + '<label class="settings-field">Systems (none selected uses source defaults)'
                + f'<select name="config_systems" multiple>{systems}</select></label>'
                + f'<label class="settings-field">Language<select name="config_language">{language_options}</select></label>'
                + field('rate_limit', 'Requests per minute', 'number', 'min="1" max="60000"')
                + '</div></details>')

    scraper = view.get('scraper', {})
    label = capability.title()
    run_label = {'manual': 'Run Guide and Manual Search', 'cheat': 'Run Cheat Scraper'}[capability]
    automatic = scraper.get('automatic', True)

    def changes_input(changes):
        return f'<input type="hidden" name="changes" value="{escape(json.dumps(changes))}">'

    scraper_actions = ''
    if all(action in nonces for action in SCRAPER_WRITES):
        scraper_actions = (
            '<div class="settings-actions">'
            + form('scraper-run', '', label=run_label)
            + form('scraper-auto-off' if automatic else 'scraper-auto-on', '',
                   label='Turn automatic off' if automatic else 'Turn automatic on')
            + '</div>')
    progress = scraper_progress_parts(scraper)
    scraper_panel = (
        '<section id="overview" class="settings-panel" data-scraper-tabpanel>'
        + scraper_actions + '<div data-progress-part="overview">'
        + progress['overview'] + '</div></section>')

    def ranking(rows, note):
        items = ''.join(f'<li><strong>{escape(name)}</strong> <span>{escape(result)}</span>'
                        f'<small>{escape(limit)}</small></li>' for name, result, limit in rows)
        return ('<div class="source-ranking"><h3>Tested ranking · 10 sample games</h3>'
                f'<ol>{items}</ol><p>{escape(note)}</p></div>')

    report_readiness = scraper.get('report', {}).get('readiness', {})
    report_readiness = report_readiness if isinstance(report_readiness, dict) else {}
    guide_ready = report_readiness.get('guides')
    guide_ready = (guide_ready[:180] if isinstance(guide_ready, str) and guide_ready else
                   'Not reported to Settings yet. A game page’s Guides tab shows the links it has.')
    guide_facts = (('Finds', 'Web pages for how to play, special moves, tips and walkthroughs. '
                             'Game pages open them in a new tab. Nothing is downloaded.'),
                   ('Search', 'Automatic during idle maintenance, using sources fixed in the signed release.'),
                   ('Readiness', guide_ready),
                   ('Sign-in', 'None. Public catalog data and public pages.'),
                   ('Controls', 'The automatic switch on Overview pauses guide discovery too. Individual guide source order is not configurable yet.'))
    guide_panel = (
        '<section class="source-kind" aria-labelledby="guide-links">'
        '<h2 id="guide-links">Game guide links</h2><dl class="source-meta">'
        + ''.join(f'<div><dt>{term}</dt><dd>{escape(value)}</dd></div>' for term, value in guide_facts)
        + '</dl><div data-progress-part="guides">' + progress['guides'] + '</div>'
        + ranking(GUIDE_RANKING, 'Only reviewed links are marked verified. Catalog matches are labelled as '
                  'not content-reviewed. Other unverified candidates are not linked.')
        + '</section>' if capability == 'manual' else '')
    source_note = (
        '<section class="source-kind" aria-labelledby="manual-pdfs"><h2 id="manual-pdfs">Original manual PDFs</h2>'
        '<p>Optional downloads of original manuals. '
        f'<a href="{RETROKIT_MANUALS_URL}">RetroKit manual catalog</a>'
        ' reports candidates from pinned metadata. Internet Archive searches for eligible direct PDFs. '
        'Results stay candidates until a file is verified.</p>'
        + ranking(MANUAL_RANKING, 'The search uses your saved source order. ' + UNTESTED_NOTE['manual'])
        + '</section>'
        if capability == 'manual' else
        '<p>Libretro uses a prepared index. Retrieval requires an exact runtime match, item rights '
        'and a fresh native inventory gap.</p>'
        + ranking(CHEAT_RANKING, 'The search uses your saved source order. ' + UNTESTED_NOTE['cheat']))
    about_sources = ('<details class="settings-panel"><summary>About sources and tested rankings</summary>'
                     '<p>Recalbox sources take priority.</p>' + guide_panel + source_note + '</details>')

    def source_card(row, availability, index, total):
        provider_id, config = row['id'], row['config']
        name = escape(config['name'])
        native = provider_id == 'screenscraper'
        url = config['url']
        group, status, advice, readiness_key = availability
        enable = {'enabled': True}
        if group == 'ready' and config.get('access_status') in ('unreviewed', 'api_metadata_only'):
            enable.update(access_status='api_metadata_only',
                          access_notes='Public metadata. Acquisition requires verified item rights.',
                          access_evidence='docs/PROVIDER_ACCESS_REVIEW.md')
        observed = report_readiness.get(readiness_key) if readiness_key else None
        observed = observed[:180] if isinstance(observed, str) and observed else ''
        if config['enabled'] and readiness_key:
            index_ready = observed in READINESS_PASSED - {'Metadata connection verified'}
            status = 'Enabled' if readiness_key == 'archive' or index_ready else 'Setup needed'
        if native:
            ready, tone = 'Recalbox native scraper', 'native'
        elif not readiness_key:
            ready, tone = 'No installed search for this source', 'none'
        elif observed in READINESS_PASSED:
            ready, tone = 'Last idle check passed: ' + observed, 'passed'
        elif observed:
            ready, tone = 'Last idle check needs attention: ' + observed, 'attention'
        else:
            ready, tone = 'Not checked yet. Checked during the next idle scraper pass.', 'unchecked'
        preset = source_preset(url)
        systems = config.get('systems', ())
        scope = ', '.join(SOURCE_SYSTEMS.get(system, system) for system in systems) or 'Source-supported systems'
        facts = [('Sign-in', preset['label']), ('Systems', scope)]
        if preset['evidence']:
            facts.append(('Evidence', preset['evidence']))
        meta = '<dl class="source-meta">' + ''.join(
            f'<div><dt>{term}</dt><dd>{escape(value)}</dd></div>' for term, value in facts) + '</dl>'
        docs = (f' <a href="{escape(preset["docs"])}" target="_blank" rel="noopener noreferrer"'
                ' referrerpolicy="no-referrer">Provider terms and documentation</a>' if preset['docs'] else '')
        setup = (f'<details class="source-setup"><summary aria-label="Sign-in and setup for {name}">'
                 f'Sign-in and setup</summary>{meta}'
                 f'<p>{escape(advice[:500])}</p><p>{escape(preset["setup"])}{docs}</p></details>')
        controls = editor = ''
        if nonces and not native:
            moves = []
            for direction, icon, available in (('up', '↑', index > 0), ('down', '↓', index < total - 1)):
                if available:
                    moves.append(form('reorder', f'<input type="hidden" name="move" value="{direction}">',
                                      provider_id, icon, f'Move {config["name"]} {direction}'))
            toggle = (form('disable', '', provider_id, 'Disable source', f'Disable {config["name"]}')
                      if config['enabled'] else form('edit', changes_input(enable), provider_id, 'Enable source',
                                                  f'Enable {config["name"]}') if group == 'ready' else
                      '<p class="source-locked">Cannot be enabled</p>')
            controls = f'<div class="source-controls">{toggle}<div class="source-actions">{"".join(moves)}</div></div>'
            editor = (
                f'<details class="source-editor"><summary aria-label="Edit {name}">Edit</summary>'
                f'{form("edit", config_inputs(config), provider_id, "Save changes")}'
                + f'<p class="source-url">{escape(url)}</p>'
                + '<details class="source-remove"><summary>Remove source</summary>'
                + form('delete', '<label class="settings-check"><input type="checkbox" name="confirmed" '
                       'value="yes" required>Confirm removal</label>', provider_id, 'Remove source')
                + '</details></details>')
        state = status.lower().replace(' ', '-')
        return (f'<article class="settings-panel source-record" data-source-state="{state}"'
                f' data-readiness="{tone}">'
                f'<div class="source-head"><h3>{name}</h3><small class="source-status">{status}'
                f' · Priority {config["priority"]}</small></div>'
                f'<dl class="source-meta"><div><dt>Readiness</dt><dd>{escape(ready)}</dd></div></dl>'
                f'{controls}{editor}{setup}</article>')

    groups = {key: [] for key in ('active', 'ready', 'native', 'setup', 'inactive')}
    for row in rows:
        availability = source_availability(row, legacy)
        groups[availability[0]].append((row, availability))
    grouped = {key: [source_card(row, availability, index, len(entries))
                     for index, (row, availability) in enumerate(entries)]
               for key, entries in groups.items()}
    table = ''
    for key, heading in (('active', 'Enabled'), ('ready', 'Can be enabled'), ('native', 'Managed by Recalbox')):
        if grouped[key] or key == 'active' and rows:
            table += (f'<h3 class="source-group">{heading}</h3>'
                      + (''.join(grouped[key]) or '<p class="source-locked">No source is enabled.</p>'))
    for key, css, heading, note in (
            ('setup', 'source-needs-setup', 'Needs setup',
             'Kept with your saved settings and order. These need a prepared index or a compatible '
             'provider policy before they can be enabled.'),
            ('inactive', 'source-inactive', 'Restricted and unavailable sources',
             'Kept with your saved settings and order. These cannot run until access is verified '
             'or a supported search is installed.')):
        if grouped[key]:
            table += (f'<details class="{css}"><summary>{heading} ({len(grouped[key])})</summary>'
                      + ''.join(grouped[key]) + f'<p>{note}</p></details>')
    if not rows:
        table = '<p>No sources configured.</p>' if nonces else ''
    add = ''
    if nonces:
        defaults = (dict(adapter='archive-api', url=ARCHIVE_MANUALS_URL, priority=100) if capability == 'manual'
                    else dict(adapter='cheat-reference', url=LIBRETRO_DATABASE_URL, priority=100))
        add = ('<details class="settings-panel"><summary>Add source</summary>'
               '<p>New sources start disabled. Search requires a supported adapter and its approved URL.</p>'
               + form('add', config_inputs(defaults), label='Add source') + '</details>')
        presets = ([('Internet Archive', ARCHIVE_MANUALS_URL, 'archive-api', 'Add Internet Archive source')]
                   if capability == 'manual' else [])
        if not legacy:
            presets += ([('RetroKit / ManualKit', RETROKIT_MANUALS_URL, 'retrokit-metadata', 'Add and enable RetroKit candidate source')]
                        if capability == 'manual' else
                        [('Libretro Database', LIBRETRO_DATABASE_URL, 'cheat-reference', 'Add Libretro candidate source')])
        for name, url, adapter, button_label in presets:
            if any(row['config']['url'] == url and row['config']['adapter'] == adapter for row in rows):
                continue
            changes = dict(name=name, url=url, adapter=adapter, priority=100, enabled=adapter == 'retrokit-metadata',
                           language='en' if capability == 'manual' else None, access_status='api_metadata_only',
                           access_notes='Public source metadata. Acquisition requires separate verification.',
                           access_evidence='docs/PROVIDER_ACCESS_REVIEW.md')
            add += '<div class="settings-panel">' + form('add', changes_input(changes), label=button_label) + '</div>'
    tabs = ''.join(f'<a id="tab-{tab}" href="#{tab}">{tab.title()}</a>'
                   for tab in ('overview', 'sources', 'activity'))
    return settings_page(path, (
        settings_message(view.get('message', ''))
        + (settings_message('The pinned provider helper needs a compatible policy for '
                            + ('Libretro metadata.' if capability == 'cheat' else 'RetroKit metadata.'))
           if legacy else '')
        + f'<nav class="scraper-tabs" aria-label="{label} scraper sections">{tabs}</nav>'
        + f'<div class="scraper-dashboard" data-scraper-progress="{path}/progress">'
        + scraper_panel
        + '<section id="sources" class="scraper-sources" data-scraper-tabpanel>'
        + table + add + about_sources + '</section>'
        + '<section id="activity" class="settings-panel" data-scraper-tabpanel>'
        + '<div data-progress-part="activity">' + progress['activity'] + '</div></section>'
        + '<p data-scraper-refresh role="status"></p></div>'), view)


def provider_form(capability, form):
    systems = form.get('config_systems', [])
    if any(len(values) != 1 for key, values in form.items() if key != 'config_systems'):
        raise ValueError('Duplicate form field')
    fields = {key: values[0] for key, values in form.items() if key != 'config_systems'}
    action = fields.pop('operation', None)
    if action not in PROVIDER_WRITES:
        raise ValueError('Invalid provider operation')
    config = {key.removeprefix('config_'): fields.pop(key) for key in tuple(fields)
              if key.startswith('config_')}
    if config:
        if 'changes' in fields or set(config) != {'name', 'url', 'adapter', 'priority',
                                                   'language', 'rate_limit'}:
            raise ValueError('Invalid source form fields')
        for key in ('priority', 'rate_limit'):
            value = config[key]
            if key == 'rate_limit' and not value:
                config[key] = None
            elif re.fullmatch('[0-9]{1,7}', value):
                config[key] = int(value)
            else:
                raise ValueError('Invalid numeric source field')
        config['systems'] = ' '.join(systems).split()
        config['language'] = config['language'] or None
        fields['changes'] = config
    elif systems:
        raise ValueError('Unexpected source system selection')
    elif 'changes' in fields:
        fields['changes'] = json.loads(fields['changes'], object_pairs_hook=unique_object)
    if 'order' in fields:
        fields['order'] = fields['order'].split()
    if 'confirmed' in fields:
        fields['confirmed'] = fields['confirmed'] == 'yes'
    if fields.keys() & {'family', 'capability', 'operation'}:
        raise ValueError('Unexpected provider form field')
    request = dict(family='providers', capability=capability, operation=action, **fields)
    provider_request(request)
    return request


def logout_form(view):
    return '<form method="post" action="/settings/logout"><button class="secondary">Sign out</button></form>' if view.get('session') else ''


def login_page(path, message):
    return settings_shell('Settings', (
        '<p class="settings-intro">Sign in to manage Arcade Companion.</p>'
        + settings_message(message)
        + f'<form method="post" action="{html.escape(path)}">'
        '<label class="settings-field">Admin password<input type="password" name="password" '
        'autocomplete="current-password" enterkeyhint="go" required></label>'
        '<button class="primary">Sign in</button></form>'))


def session_cookie(token):
    return (f'{COOKIE}={token}; Max-Age={SESSION_SECONDS if token else 0}; '
            'Path=/settings; HttpOnly; SameSite=Lax')


class OperatorHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def reply(self, status, view):
        capability = PROVIDER_PATHS.get(self.path)
        if capability:
            content = provider_page(capability, view)
        elif self.path in SECTIONS and self.path != SETTINGS:
            content = status_page(self.path, view)
        else:
            content = page(view)
        self.respond(status, content)

    def respond(self, status, content=b'', *, location=None, cookie=None):
        self.send_response(status)
        if location is not None:
            self.send_header('Location', location)
        if cookie is not None:
            self.send_header('Set-Cookie', session_cookie(cookie))
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(content)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        scripts = "script-src 'self'; connect-src 'self'; " if self.path in PROVIDER_PATHS else ''
        self.send_header('Content-Security-Policy',
                         "default-src 'none'; style-src 'self'; " + scripts
                         + "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.send_header('Referrer-Policy', 'same-origin')
        self.end_headers()
        self.wfile.write(content)

    def exact_host(self):
        return self.headers.get_all('Host') == [ORIGIN.removeprefix('http://')]

    def token(self):
        fields = self.headers.get_all('Cookie', [])
        if len(fields) == 1 and len(fields[0]) <= 4096:
            matches = [part.strip().partition('=')[2] for part in fields[0].split(';')
                       if part.strip().partition('=')[0] == COOKIE]
            if len(matches) == 1 and NONCE.fullmatch(matches[0]):
                return matches[0]
        return ''

    def exchange(self, request):
        packet = json.dumps(request, ensure_ascii=False).encode()
        if len(packet) > WIRE_LIMIT:
            return {'error': True, 'message': 'Request exceeds size limit.'}
        self.server.control.send(packet)
        raw = self.server.control.recv(PROVIDER_RESULT_LIMIT + 2049)
        if len(raw) > PROVIDER_RESULT_LIMIT + 2048:
            return {'error': True, 'message': 'Operation result unavailable. Refresh status.'}
        return json.loads(raw)

    def relay(self, request):
        request = {'session': self.token(), 'request': request}
        view = self.exchange(request)
        if view == {'login_required': True}:
            return self.respond(200 if self.command == 'GET' else 403, login_page(self.path, ''))
        if view == {'saved': True} and self.path in PROVIDER_PATHS:
            return self.respond(303, location=self.path)
        view['session'] = True
        self.reply(409 if view.get('error') else 200, view)

    def do_GET(self):
        # This route exists only on the existing web-UID Unix socket.
        if self.path == '/internal/scraper-activity' and self.exact_host():
            result = self.exchange({'scraper_activity': True})
            return self.respond(200, json.dumps(result).encode())
        if (self.path not in (*ADMIN_PATHS, *SCRAPER_PROGRESS) or not self.exact_host()
                or self.headers.get_all('Origin') not in (None, [ORIGIN])):
            return self.reply(403, {'message': 'Settings request rejected.'})
        if self.path in SCRAPER_PROGRESS:
            view = self.exchange({'session': self.token(),
                                  'request': {'scraperProgress': SCRAPER_PROGRESS[self.path]}})
            if view == {'login_required': True}:
                return self.respond(403)
            if view.get('error'):
                return self.respond(503)
            return self.respond(200, scraper_progress_html(view).encode())
        capability = PROVIDER_PATHS.get(self.path)
        if capability:
            return self.relay(dict(family='providers', capability=capability, operation='list'))
        self.relay({'view': True} if self.path == SETTINGS else {'status': self.path})

    def do_POST(self):
        if not self.exact_host() or self.headers.get_all('Origin') != [ORIGIN]:
            return self.reply(403, {'message': 'Settings request rejected.'})
        if self.path == IMPORT:
            return self.import_request()
        if self.path == '/native-launch':
            return self.launch_request()
        if self.path == LOGOUT:
            self.exchange({'logout': self.token()})
            return self.respond(303, location=SETTINGS, cookie='')
        if self.path not in ADMIN_PATHS:
            return self.reply(403, {'message': 'Settings request rejected.'})
        capability = PROVIDER_PATHS.get(self.path)
        limit = PROVIDER_REQUEST_LIMIT if capability else 256
        length = self.headers.get_all('Content-Length')
        if (self.headers.get_all('Content-Type') != ['application/x-www-form-urlencoded']
                or self.headers.get('Transfer-Encoding') is not None
                or not length or len(length) != 1 or not re.fullmatch('[0-9]{1,5}', length[0])
                or not 0 < int(length[0]) <= limit):
            return self.reply(400, {'message': 'Invalid update request.'})
        try:
            body = self.rfile.read(int(length[0]))
            if len(body) != int(length[0]):
                raise ValueError('Incomplete form')
            form = parse_qs(body.decode('ascii'), strict_parsing=True, errors='strict',
                            keep_blank_values=True, max_num_fields=10 if capability else 3)
            if set(form) == {'password'} and len(form['password']) == 1:
                result = self.exchange({'password': form['password'][0]})
                if result.get('status') == 200:
                    return self.respond(303, location=self.path, cookie=result['token'])
                return self.respond(403, login_page(self.path, 'Incorrect password.'))
            if capability:
                request = provider_form(capability, form)
            elif self.path == SETTINGS and form in ({'channel': ['stable']}, {'channel': ['preview']}):
                request = {'check': form['channel'][0]}
            else:
                if (self.path != SETTINGS or set(form) != {'action', 'nonce', 'quiet'} or form['quiet'] != ['yes']
                        or len(form['action']) != 1 or len(form['nonce']) != 1
                        or not NONCE.fullmatch(form['nonce'][0])):
                    raise ValueError('Invalid form')
                request = {'action': form['action'][0], 'nonce': form['nonce'][0], 'quiet': True}
        except (ValueError, UnicodeError, RecursionError):
            return self.reply(400, {'message': 'Invalid operator request.'})
        self.relay(request)

    def launch_request(self):
        size = self.headers.get_all('Content-Length')
        if (self.headers.get_all('Content-Type') != ['application/json']
                or self.headers.get_all('Transfer-Encoding') or not size or len(size) != 1
                or not re.fullmatch('[0-9]{1,4}', size[0]) or not 0 < int(size[0]) <= 2048):
            return self.respond(400)
        try:
            launch = json.loads(self.rfile.read(int(size[0])))
            if not isinstance(launch, dict) or set(launch) != {'rom', 'expires'}:
                raise ValueError('Invalid launch')
        except (ValueError, RecursionError):
            return self.respond(400)
        result = self.exchange({'launch': launch})
        self.respond(409 if 'error' in result else 200, json.dumps(result).encode())

    def import_request(self):
        length = self.headers.get_all('Content-Length', [])
        types = self.headers.get_all('Content-Type', [])
        match = (re.fullmatch(r'multipart/form-data; boundary=([A-Za-z0-9_-]{1,80})',
                              types[0]) if len(types) == 1 else None)
        if (not match or self.headers.get_all('Transfer-Encoding') or len(length) != 1
                or not re.fullmatch('[0-9]{1,8}', length[0]) or not 0 < int(length[0]) <= IMPORT_LIMIT):
            return self.reply(400, {'message': 'Invalid import request.'})
        try:
            body = self.rfile.read(int(length[0]))
            if len(body) != int(length[0]):
                raise ValueError('Incomplete import')
            payload = import_payload(body, match[1].encode())
        except (OSError, ValueError):
            return self.reply(400, {'message': 'Select one signed Arcade package.'})
        result = self.exchange({'session': self.token(), 'upload': len(payload)})
        if result == {'login_required': True}:
            return self.respond(403, login_page(SETTINGS, 'Sign in before importing.'))
        if result == {'upload': True}:
            for offset in range(0, len(payload), UPLOAD_CHUNK):
                self.server.control.send(payload[offset:offset + UPLOAD_CHUNK])
            result = json.loads(self.server.control.recv(PROVIDER_RESULT_LIMIT + 2049))
        self.reply(409 if result.get('error') else 200, {**result, 'session': True})


def import_payload(body, boundary):
    start = b'--' + boundary + b'\r\n'
    end = b'\r\n--' + boundary + b'--\r\n'
    split = body.find(b'\r\n\r\n', 0, 1024)
    if not body.startswith(start) or not body.endswith(end) or split < len(start):
        raise ValueError('Malformed import form')
    disposition = body[len(start):split].split(b'\r\n', 1)[0]
    if not disposition.startswith(b'Content-Disposition: form-data; name="package"; filename="'):
        raise ValueError('Unexpected import field')
    payload = body[split + 4:-len(end)]
    if not payload.startswith(b'ARCADE1\n'):
        raise ValueError('Invalid import header')
    return payload


class OperatorServer(socketserver.UnixStreamServer):
    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(4)
        return connection, address


def protected_file(name):
    entry = (PRIVATE / name).lstat()
    if ((entry.st_uid, entry.st_gid, entry.st_nlink) != (0, 0, 1)
            or not stat.S_ISREG(entry.st_mode)
            or stat.S_IMODE(entry.st_mode) != 0o600):
        raise ValueError(f'Unsafe protected updater file {name}')


def private_installation(*, running=False, preview=False):
    service.require_update_storage()
    service.require_private_directory(PRIVATE, 0o700)
    for name in ('pi_service.py', 'persistent_update.py', 'install_pi.py', 'build_release.py',
                 BASE, 'activity.json', 'release-public.pem'):
        protected_file(name)
    if not running:
        return
    if (any(item.pw_uid == UID or item.pw_gid == UID for item in pwd.getpwall())
            or any(item.gr_gid == UID for item in grp.getgrall())):
        raise ValueError('Dedicated operator web UID/GID is already assigned')
    if preview:
        # The known installed worker may still hold the same service identity.
        return
    for entry in Path('/proc').glob('[0-9]*/status'):
        try:
            for line in entry.read_text().splitlines():
                key, _, values = line.partition(':')
                if key in ('Uid', 'Gid', 'Groups') and str(UID) in values.split():
                    raise ValueError('Dedicated operator web UID/GID is already in use')
        except FileNotFoundError:
            continue


def drop_operator():
    if ctypes.CDLL(None, use_errno=True).prctl(38, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), 'Cannot set no_new_privs')
    os.setgroups([])
    os.setresgid(UID, UID, UID)
    os.setresuid(UID, UID, UID)
    if ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), 'Cannot disable operator process dumps')
    fields = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines()
                  if ':' in line)
    if any(int(fields[key], 16) for key in ('CapEff', 'CapPrm', 'CapInh', 'CapAmb')):
        raise ValueError('Settings HTTP capability drop failed')


def password_request(access, decoded):
    if not isinstance(decoded, dict):
        return {'login_required': True}
    if set(decoded) == {'password'}:
        return access.login(decoded['password'])
    if set(decoded) == {'logout'}:
        token = decoded['logout']
        if access.controller(token):
            access.sessions.pop(token, None)
        return {'status': 200}
    return {'login_required': True}


def serve_controller(channel):
    access = PasswordAccess()
    launch = CabinetLaunch()
    channel.settimeout(1)
    while service.PERSISTENT_ENABLE.is_file():
        if RUNNING_WORKER_SHA:
            with service.control_lock():
                if not worker_matches_selection():
                    return
        if not serve_request(channel, access, launch):
            return


def serve_request(channel, access, launch=None):
    try:
        request = channel.recv(WIRE_LIMIT + 1)
    except TimeoutError:
        return True
    if not request:
        return False
    provider = False
    authenticated = False
    try:
        if len(request) > WIRE_LIMIT:
            raise ValueError('Oversized operator request')
        decoded = json.loads(request, object_pairs_hook=unique_object)
        if decoded == {'scraper_activity': True}:
            result = {'reason': 'activity unavailable'}
            if launch is not None:
                if time.monotonic() < launch.next_request:
                    result['reason'] = 'cabinet launch settling'
                else:
                    try:
                        result = {'generation': activity(allow_idle=True, for_scraper=True)}
                    except ScraperActivityDenied as error:
                        result['reason'] = str(error)
                    except (OSError, ValueError, KeyError, TypeError, StopIteration):
                        pass
            channel.send(json.dumps(result).encode())
            return True
        if isinstance(decoded, dict) and set(decoded) == {'launch'} and launch is not None:
            args = decoded['launch']
            result = launch.request(args.get('rom'), args.get('expires')) if isinstance(args, dict) else {
                'error': 'state-unknown'}
            channel.send(json.dumps(result).encode())
            return True
        if isinstance(decoded, dict) and set(decoded) == {'session', 'upload'}:
            controller = access.controller(decoded['session'])
            if controller is None:
                channel.send(b'{"login_required":true}')
                return True
            authenticated = True
            if launch is not None and time.monotonic() < launch.next_request:
                raise ValueError('Wait for the cabinet launch request to settle.')
            size = decoded['upload']
            if type(size) is not int or not 0 < size <= IMPORT_LIMIT:
                raise ValueError('Invalid import length')
            service.require_update_storage()
            service.require_private_directory(service.PERSISTENT_SCRATCH, 0o700)
            service.require_update_capacity(service.PERSISTENT_SCRATCH, size + REQUEST_RESERVE, SCRATCH_FLOOR)
            with tempfile.TemporaryDirectory(prefix='settings-', dir=service.PERSISTENT_SCRATCH) as work:
                with tempfile.TemporaryFile(dir=work) as stream:
                    channel.send(b'{"upload":true}')
                    while size:
                        length = min(UPLOAD_CHUNK, size)
                        try:
                            chunk = channel.recv(length + 1)
                        except TimeoutError:
                            return False
                        if len(chunk) != length:
                            return False
                        stream.write(chunk)
                        size -= length
                    stream.seek(0)
                    info = controller.import_release(stream, Path(work))
            channel.send(json.dumps(info).encode())
            return True
        if not isinstance(decoded, dict) or set(decoded) != {'session', 'request'}:
            channel.send(json.dumps(password_request(access, decoded)).encode())
            return True
        controller = access.controller(decoded['session'])
        if controller is None:
            channel.send(b'{"login_required":true}')
            return True
        decoded = decoded['request']
        authenticated = True
        request = json.dumps(decoded, ensure_ascii=False).encode()
        provider = isinstance(decoded, dict) and decoded.get('family') == 'providers'
        if (launch is not None and isinstance(decoded, dict) and decoded.get('action') in ACTIONS
                and time.monotonic() < launch.next_request):
            raise ValueError('Wait for the cabinet launch request to settle.')
        if len(request) > (PROVIDER_REQUEST_LIMIT if provider else 1024):
            raise ValueError('Oversized operator request')
        if isinstance(decoded, dict) and set(decoded) == {'scraperProgress'}:
            channel.send(json.dumps(controller.dispatch(decoded, None)).encode())
            return True
        service.require_update_storage()
        if provider:
            info = controller.dispatch(decoded, None)
        else:
            service.require_private_directory(service.PERSISTENT_SCRATCH, 0o700)
            service.require_update_capacity(service.PERSISTENT_SCRATCH, REQUEST_RESERVE, SCRATCH_FLOOR)
            with tempfile.TemporaryDirectory(prefix='settings-', dir=service.PERSISTENT_SCRATCH) as work:
                info = controller.dispatch(decoded, Path(work))
    except Exception as error:
        if authenticated and isinstance(error, ProviderUnavailable):
            info = {'error': True, 'message': str(error)}
        elif not authenticated or provider:
            # Never emit authentication payloads, provider configuration or parser errors.
            info = {'error': True, 'message': 'Operation unavailable or rejected. Refresh Settings.'}
        else:
            info = {'error': True,
                    'message': str(error) if isinstance(error, ValueError)
                    else 'Operation interrupted. Refresh status before retrying.'}
    channel.send(json.dumps(info).encode())
    return True


def run(*, preview=False):
    if os.geteuid() != 0 or (not preview and Path(__file__) not in
                            (PRIVATE / WORKER, PRIVATE / ACTIVE_WORKER)):
        raise ValueError('Run the separately verified protected updater copy')
    # The preview and normal Settings worker are mutually exclusive. The
    # installed mTLS worker has its own lease until the migration reboot.
    with (service.RUN / 'lan-settings.lock').open('ab') as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        private_installation(running=True, preview=preview)
        # SIGKILL may leave a private request scratch directory. Never resume
        # it as an authorized request on a subsequent worker startup.
        service.PERSISTENT_SCRATCH.mkdir(mode=0o700, exist_ok=True)
        service.require_private_directory(service.PERSISTENT_SCRATCH, 0o700)
        for path in service.PERSISTENT_SCRATCH.glob('settings-*'):
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
        try:
            SETTINGS_DIRECTORY.mkdir(mode=0o755)
        except FileExistsError:
            pass
        else:
            SETTINGS_DIRECTORY.chmod(0o755)
        service.require_private_directory(SETTINGS_DIRECTORY, 0o755)
        SETTINGS_SOCKET.unlink(missing_ok=True)
        try:
            with OperatorServer(str(SETTINGS_SOCKET), OperatorHandler) as server:
                dedicated = service.update_identity()
                account = pwd.getpwnam('nobody') if not dedicated else None
                web_uid = service.UPDATE_UID if dedicated else account.pw_uid
                web_gid = service.UPDATE_GID if dedicated else account.pw_gid
                try:
                    prepare_scrapers(web_uid, web_gid)
                    for capability in PROVIDER_PATHS.values():
                        listing = dict(family='providers', capability=capability, operation='list')
                        try:
                            scraper_providers(capability, call_provider(listing))
                        except (OSError, ValueError, subprocess.SubprocessError):
                            scraper_providers(capability)
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    print(f'Scrapers unavailable: {error}', file=sys.stderr)
                os.chmod(SETTINGS_SOCKET, 0o600)
                os.chown(SETTINGS_SOCKET, web_uid, 0)
                root, child = socket.socketpair(type=socket.SOCK_SEQPACKET)
                with root, child:
                    parent = os.getpid()
                    pid = os.fork()
                    if pid == 0:
                        try:
                            root.close()
                            lease.close()
                            drop_operator()
                            exit_with_parent(parent)
                            server.control = child
                            server.timeout = 0.25
                            while True:
                                server.handle_request()
                                if select.select([child], [], [], 0)[0]:
                                    break
                        finally:
                            os._exit(1)
                    child.close()
                    server.server_close()
                    try:
                        with service.control_lock():
                            if not service.PERSISTENT_ENABLE.is_file():
                                return
                            if not preview:
                                service.atomic(service.PERSISTENT_ACTIVE, b'', mode=0o644)
                        serve_controller(root)
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    finally:
                        if not preview:
                            service.PERSISTENT_ACTIVE.unlink(missing_ok=True)
                        # Let the HTTP handler finish its current response before retiring it.
                        try:
                            root.shutdown(socket.SHUT_WR)
                        except OSError:
                            pass
                        until = time.monotonic() + 2
                        while time.monotonic() < until:
                            if os.waitpid(pid, os.WNOHANG)[0]:
                                pid = None
                                break
                            time.sleep(0.05)
                        try:
                            if pid is not None:
                                os.kill(pid, signal.SIGTERM)
                        except ProcessLookupError:
                            pass
                        if pid is not None:
                            os.waitpid(pid, 0)
        finally:
            SETTINGS_SOCKET.unlink(missing_ok=True)


def exit_with_parent(parent):
    if (ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGTERM, 0, 0, 0) != 0
            or os.getppid() != parent):
        os._exit(1)


def verify_worker(data, worker):
    if (worker is None or len(worker) != data['worker_size']
            or hashlib.sha256(worker).hexdigest() != data['worker_sha256']):
        raise ValueError('Worker differs from signed manifest')
    try:
        compile(worker, WORKER_ASSET, 'exec')
    except (SyntaxError, ValueError) as error:
        raise ValueError('Signed worker is not valid Python') from error
    return worker


def worker_blob(digest):
    if not isinstance(digest, str) or not service.SHA.fullmatch(digest):
        raise ValueError('Invalid protected worker digest')
    return f'worker-{digest}.py'


def save_worker_pair(data, receipt, worker, pins):
    verify_worker(data, worker)
    digest = data['worker_sha256']
    service.atomic(PRIVATE / worker_blob(digest), worker)
    pins.setdefault('workers', {})[data['target']] = {
        'prior': data['current'], 'prior_inventory': data['prior_runtime_sha256'],
        'inventory': receipt['inventory'], 'sha256': digest, 'size': data['worker_size'],
    }


def selected_worker(record, pins, selection):
    """Resolve the worker through the same committed history as the app."""
    if record:
        if selection != service.upgrade_selection(record):
            raise ValueError('Application switch is incomplete')
        while record:
            target = record['target']
            pair = pins.get('workers', {}).get(target)
            if pair is not None:
                if ((pair['prior'], pair['prior_inventory'], pair['inventory'])
                        != (record['prior'][0], record['prior_inventory'], record['receipt']['inventory'])
                        or pair['inventory'] != pins['releases'].get(target)):
                    raise ValueError('Protected worker receipt differs from the application pair')
                return pair
            record = record.get('parent')
    elif selection[0] != '907':
        raise ValueError('Expected a managed application selection')
    return json.loads(protected_contents(BASELINE_WORKER))


def worker_matches_selection():
    selection = service.selection()
    if RUNNING_SELECTION is not None and selection != RUNNING_SELECTION:
        return False
    pair = selected_worker(service.read_upgrade(), Controller().pins(), selection)
    return pair['sha256'] == RUNNING_WORKER_SHA


def verified_selected_worker(record, pins, selection):
    pair = selected_worker(record, pins, selection)
    digest = pair['sha256']
    worker = protected_contents(worker_blob(digest))
    verify_worker({'worker_sha256': digest, 'worker_size': pair['size']}, worker)
    return digest, worker


def install_selected_worker(record, pins, selection):
    digest, worker = verified_selected_worker(record, pins, selection)
    active = PRIVATE / ACTIVE_WORKER
    if not active.exists() or service.file_sha(active) != digest:
        service.atomic(active, worker)
    protected_file(ACTIVE_WORKER)
    return digest


def restore_failed_trial(record):
    reserved = activity(allow_idle=True)
    pair = service.recovery_pair(record)
    if activity(allow_idle=True) != reserved:
        raise ValueError('Cabinet activity changed during trial recovery')
    service.recover_upgrade(record, restart=True, pair=pair)


def wait_worker(child, timeout=10):
    deadline = time.monotonic() + timeout
    while child.poll() is None and time.monotonic() < deadline:
        if service.PERSISTENT_ACTIVE.is_file() and SETTINGS_SOCKET.is_socket():
            return child.wait()
        time.sleep(0.1)
    if child.poll() is None:
        child.kill()
    child.wait()
    return 1


def supervise_coordinated():
    failed = None
    while service.PERSISTENT_ENABLE.is_file():
        try:
            with service.control_lock():
                record = service.read_upgrade()
                selection = service.selection()
                pending = record and record['phase'] == 'pending'
                if pending and (selection == record['prior'] or failed == selection
                                or not wait_health(record['target'], record['running'], 0, timeout=5)):
                    restore_failed_trial(record)
                    record = service.read_upgrade()
                    selection = service.selection()
                    pending = False
                try:
                    digest = install_selected_worker(record, Controller().pins(), selection)
                except (OSError, ValueError, KeyError):
                    if pending:
                        failed = selection
                    raise
                try:
                    child = subprocess.Popen(
                        [sys.executable, '-IB', str(PRIVATE / ACTIVE_WORKER), '--serve',
                         digest, str(os.getpid())], env=service.ENV, stdin=subprocess.DEVNULL)
                except OSError:
                    if pending:
                        failed = selection
                    raise
            status = wait_worker(child)
            failed = selection if status else None
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            print(f'Persistent update worker: {error}', file=sys.stderr, flush=True)
        service.PERSISTENT_ACTIVE.unlink(missing_ok=True)
        time.sleep(3)


def supervise():
    # The configured native boot invocation owns this guardian. Controller
    # death invalidates its Settings child and all outstanding form authorizations.
    with (service.RUN / 'persistent-guardian.lock').open('ab') as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        if (PRIVATE / BASELINE_WORKER).is_file():
            private_installation()
            supervise_coordinated()
            return
        while service.PERSISTENT_ENABLE.is_file():
            parent = os.getpid()
            child = os.fork()
            if child == 0:
                lease.close()
                exit_with_parent(parent)
                try:
                    run()
                except Exception as error:
                    print(f'Persistent update worker: {error}', file=sys.stderr, flush=True)
                finally:
                    os._exit(0)
            os.waitpid(child, 0)
            service.PERSISTENT_ACTIVE.unlink(missing_ok=True)
            time.sleep(3)


def protected_contents(name):
    protected_file(name)
    return bounded(PRIVATE / name, WORKER_LIMIT)


def migration_preflight(candidate_digest):
    private_installation()
    if hashlib.sha256(protected_contents('pi_service.py')).hexdigest() != MANAGER_SHA256:
        raise ValueError('Installed manager differs from the approved updates-3 manager')
    current = protected_contents(WORKER)
    current_digest = hashlib.sha256(current).hexdigest()
    if current_digest not in (MTLS_SHA256, candidate_digest):
        raise ValueError('Installed worker differs from both migration pins')
    backup = PRIVATE / MTLS_BACKUP
    if backup.exists() or backup.is_symlink():
        if hashlib.sha256(protected_contents(MTLS_BACKUP)).hexdigest() != MTLS_SHA256:
            raise ValueError('Protected mTLS backup differs from the migration pin')
    elif current_digest == candidate_digest:
        raise ValueError('Protected mTLS backup is missing')
    return current, current_digest


def ready_to_migrate(*, preview=False):
    controller = Controller()
    record = controller.record(controller.pins())
    if ((not preview and record['phase'] != 'committed')
            or service.selection() != service.upgrade_selection(record)):
        raise ValueError('Expected a managed installation in the correct phase')
    if not service.PERSISTENT_ENABLE.is_file() or not service.PERSISTENT_ACTIVE.is_file():
        raise ValueError('Expected the running protected worker')
    provider_bundle()
    return record['target']


def migrate_worker(operation, candidate):
    digest = hashlib.sha256(candidate).hexdigest()
    with service.control_lock():
        current, current_digest = migration_preflight(digest)
        if operation == 'rollback':
            if current_digest == MTLS_SHA256:
                return 'Original mTLS worker already staged. Reboot if the candidate is still running.'
            service.atomic(PRIVATE / WORKER, protected_contents(MTLS_BACKUP))
            return 'Original mTLS worker restored on disk. Activate at an authorized reboot.'
        if current_digest == digest:
            return 'LAN Settings worker already staged.'
        target = ready_to_migrate()
        if operation == 'preflight':
            return 'Protected worker preflight passed. Installed files were preserved.'
        if target == 'updates-3' or not SETTINGS_SOCKET.is_socket():
            raise ValueError('Verify and confirm the Settings release in the preview first')
        if not (PRIVATE / MTLS_BACKUP).exists():
            service.atomic(PRIVATE / MTLS_BACKUP, current)
        # Commit point. Before this replace, the original worker remains bootable.
        service.atomic(PRIVATE / WORKER, candidate)
        return 'LAN Settings worker staged on disk. Activate at an authorized reboot.'


def install_settings_release(candidate, target):
    with service.control_lock():
        migration_preflight(hashlib.sha256(candidate).hexdigest())
        if not service.PERSISTENT_ACTIVE.is_file() or not SETTINGS_SOCKET.is_socket():
            raise ValueError('Start the LAN Settings preview first')
    controller = Controller()
    service.require_private_directory(service.PERSISTENT_SCRATCH, 0o700)
    service.require_update_capacity(service.PERSISTENT_SCRATCH, REQUEST_RESERVE, SCRATCH_FLOOR)
    with tempfile.TemporaryDirectory(prefix='migration-', dir=service.PERSISTENT_SCRATCH) as directory:
        scratch = Path(directory)
        view = controller.dispatch({'view': True}, scratch)
        if (view.get('current') != 'updates-3' or view.get('runtime') != UPDATES3_RUNTIME
                or view['actions'].get('install') != target):
            raise ValueError(view.get('message') or 'Expected the signed Settings release for updates-3')
        result = controller.dispatch({'action': 'install', 'nonce': view['nonce']['install'],
                                      'quiet': True}, scratch)
        return result['message']


def transition_rc1(candidate, prior_worker, runtime):
    """Provision the existing boot entry once, using independently reviewed bytes."""
    digest = hashlib.sha256(candidate).hexdigest()
    if hashlib.sha256(prior_worker).hexdigest() != RC1_WORKER_SHA:
        raise ValueError('Expected the exact confirmed RC1 Settings worker')
    with service.control_lock():
        private_installation()
        controller = Controller()
        pins = controller.pins()
        record = controller.record(pins)
        if (record['target'] != RC1 or record['phase'] != 'committed'
                or service.selection() != service.upgrade_selection(record)
                or not service.SHA.fullmatch(runtime) or runtime != pins['releases'].get(RC1)
                or pins['sequence'] < RC1_SEQUENCE
                or record['new_manager'] != MANAGER_SHA256
                or service.file_sha(service.ROOT / 'pi_service.py') != MANAGER_SHA256):
            raise ValueError('Expected the exact confirmed RC1 application baseline')
        service.verified_runtime(service.release_path(RC1), runtime)
        current = protected_contents(WORKER)
        current_digest = hashlib.sha256(current).hexdigest()
        if current_digest not in (MTLS_SHA256, RC1_WORKER_SHA, digest):
            raise ValueError('Installed worker differs from the RC1 transition pins')
        backup = PRIVATE / MTLS_BACKUP
        if backup.exists() or backup.is_symlink():
            if hashlib.sha256(protected_contents(MTLS_BACKUP)).hexdigest() != MTLS_SHA256:
                raise ValueError('Original worker backup differs from its pin')
        elif current_digest == MTLS_SHA256:
            service.atomic(backup, current)
        else:
            raise ValueError('Original worker backup is missing')
        baseline = {'sha256': digest, 'size': len(candidate),
                    'rc1_inventory': runtime, 'rc1_worker': RC1_WORKER_SHA}
        if (PRIVATE / BASELINE_WORKER).exists():
            if json.loads(protected_contents(BASELINE_WORKER)) != baseline:
                raise ValueError('A different coordinated Settings baseline is already provisioned')
        service.require_update_capacity(PRIVATE, 3 * WORKER_LIMIT + service.OVERLAY_RESERVE,
                                        service.OVERLAY_FLOOR)
        service.atomic(PRIVATE / worker_blob(RC1_WORKER_SHA), prior_worker)
        service.atomic(PRIVATE / worker_blob(digest), candidate)
        service.atomic(PRIVATE / BASELINE_WORKER, json.dumps(baseline).encode())
        if current_digest != digest:
            service.atomic(PRIVATE / WORKER, candidate)
    return 'Coordinated Settings staged. Activate it with the authorized cabinet reboot.'


def migration_cli():
    parser = argparse.ArgumentParser(description='Stage or roll back the protected worker')
    parser.add_argument('operation', choices=('preflight', 'migrate', 'preview', 'install', 'rollback', 'transition-rc1'))
    parser.add_argument('--sha256', required=True, help='Independently verified candidate SHA-256')
    parser.add_argument('--release', help='Exact signed Settings release ID for first install')
    parser.add_argument('--quiet-menu', action='store_true', help='Cabinet is at a reserved quiet menu')
    parser.add_argument('--prior-runtime', help='Exact confirmed RC1 runtime inventory digest')
    args = parser.parse_args()
    if (args.operation == 'transition-rc1') != bool(args.prior_runtime):
        parser.error('--prior-runtime is required for transition-rc1 only')
    if args.operation == 'install':
        if not args.release or not args.quiet_menu:
            parser.error('install requires --release and --quiet-menu')
    elif args.release or args.quiet_menu:
        parser.error('--release and --quiet-menu apply only to install')
    if os.geteuid() != 0 or Path(__file__) == PRIVATE / WORKER:
        raise ValueError('Use the verified kit from a private directory on the local root console')
    service.require_update_storage()
    directory = Path(__file__).parent
    service.no_symlink_path(Path(__file__))
    service.require_private_directory(directory, 0o700)
    if directory != KIT_DIRECTORY:
        raise ValueError('Use /overlay/arcade-updater/migration-kit for the migration kit')
    candidate = bounded(Path(__file__), 256 * 1024)
    if not secrets.compare_digest(hashlib.sha256(candidate).hexdigest(), args.sha256):
        raise ValueError('Migration kit digest mismatch')
    if args.operation == 'transition-rc1':
        prior_worker = bounded(directory / 'rc1-worker.py', WORKER_LIMIT)
        print(transition_rc1(candidate, prior_worker, args.prior_runtime))
    elif args.operation == 'preview':
        with service.control_lock():
            migration_preflight(hashlib.sha256(candidate).hexdigest())
            ready_to_migrate(preview=True)
        run(preview=True)
    elif args.operation == 'install':
        print(install_settings_release(candidate, args.release))
    else:
        print(migrate_worker(args.operation, candidate))


if __name__ == '__main__':
    try:
        if len(sys.argv) == 1:
            supervise()
        elif len(sys.argv) == 4 and sys.argv[1] == '--serve' and Path(__file__) == PRIVATE / ACTIVE_WORKER:
            exit_with_parent(int(sys.argv[3]))
            RUNNING_WORKER_SHA = hashlib.sha256(protected_contents(ACTIVE_WORKER)).hexdigest()
            with service.control_lock():
                RUNNING_SELECTION = service.selection()
                if RUNNING_WORKER_SHA != sys.argv[2] or not worker_matches_selection():
                    sys.exit('Protected worker selection changed before startup')
            run()
        else:
            migration_cli()
    except (OSError, ValueError, EOFError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
