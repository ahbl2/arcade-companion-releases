"""Arcade Companion server with an opt-in read-only LAN library."""
import argparse
import hmac
from http.client import HTTPConnection, HTTPException
from ipaddress import IPv4Address, IPv4Network
import json
import os
import re
import sys
import sqlite3
import stat
import secrets
import signal
import socket
from collections import Counter
from contextlib import ExitStack, contextmanager
from time import monotonic
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from threading import BoundedSemaphore
from urllib.parse import parse_qsl, urlsplit

from cabinet_contract import MaintenanceObserver
from catalog import Catalog, ROOT, SIBLING
from cheats import ImportedCheatView, load_inventory
from document_manager import DocumentQueue
from native_library import reconcile as reconcile_native_library, refresh_descriptor
from installed_gamelists import load as load_installed_gamelists
from launch import FakeAdapter, Launcher, LaunchError
from manuals import BUDGET, ManualStore
from native_documents import MIN_FREE_PERCENT, NativeDocuments, enforce_budget, has_headroom, read_approvals
from native_inventory import Inventory
from provider_admin import ProviderAdmin
from provider_replay import GUIDE_SEED, GuideIndex
from persistent_state import add_arguments, private_state_dir, selected_state, local_key as state_key
from shared_media import DOCUMENTS, SharedMedia, open_media, shared_route
from supplemental_maintenance import (InstalledDiscovery, InstalledDocumentMaintenance,
                                      LIMITS as SCRAPER_LIMITS, Scrapers, Settings, SharePayloads, regular_file)

STATIC = {'/': ('index.html', 'text/html; charset=utf-8'),
          '/style.css': ('style.css', 'text/css; charset=utf-8'),
          '/app.js': ('app.js', 'text/javascript; charset=utf-8')}
SOURCE_SETTINGS = ('/settings/manual-sources', '/settings/cheat-sources')
SETTINGS_ROUTES = ('/settings', *SOURCE_SETTINGS, '/settings/lcd',
                   '/settings/maintenance', '/settings/system', '/settings/logs')
SCRAPER_PROGRESS = tuple(path + '/progress' for path in SOURCE_SETTINGS)
SETTINGS_LOGOUT = '/settings/logout'
SETTINGS_IMPORT = '/settings/import'
SETTINGS_IMPORT_LIMIT = 16 * 1024 * 1024 + 256 * 1024 + 8192
SETTINGS_SOCKET = '/run/arcade-companion-settings/http.sock'
ADMIN_STATIC = {'/admin': ('admin.html', 'text/html; charset=utf-8'),
                '/admin.js': ('admin.js', 'text/javascript; charset=utf-8')}
ID = r'[0-9a-f]{32}'
LAN_NETWORKS = tuple(map(IPv4Network, ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')))


def lan_address(value):
    address = IPv4Address(value)
    if not any(address in network for network in LAN_NETWORKS):
        raise ValueError('LAN address must be an RFC1918 IPv4 address assigned to this Pi')
    return str(address)


class SettingsConnection(HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(SETTINGS_SOCKET)


def scraper_activity(authority):
    backend = SettingsConnection(authority, timeout=0.75)
    try:
        backend.request('GET', '/internal/scraper-activity')
        response = backend.getresponse()
        if response.status == 200:
            return json.loads(response.read(1024))
    except (OSError, HTTPException, ValueError, AttributeError):
        pass
    finally:
        backend.close()
    return {'reason': 'activity unavailable'}


class LimitedBody:
    def __init__(self, stream, size):
        self.stream, self.size = stream, size

    def read(self, limit):
        chunk = self.stream.read(min(limit, self.size))
        if not chunk and self.size:
            raise OSError('Incomplete Settings upload')
        self.size -= len(chunk)
        return chunk


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # Keep searches, game URLs and request data out of the terminal log.
        pass

    def send(self, status, body, content_type, cache='no-store'):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', cache)
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy',
                         "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
                         "media-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        if cookie := getattr(self, 'response_cookie', None):
            self.send_header('Set-Cookie', cookie)
        self.end_headers()
        self.wfile.write(body)

    def respond(self, status, data):
        self.send(status, json.dumps(data, allow_nan=False).encode(), 'application/json')

    def update_tunnel(self):
        tunnel = getattr(self.server, 'application_update_tunnel', None)
        return bool(tunnel and self.client_address[0] == tunnel[0]
                    and self.headers.get_all('Host') == [tunnel[1]])

    def valid_host(self):
        return self.headers.get_all('Host') == [self.server.authority] or self.update_tunnel()

    def valid_origin(self, required=False):
        origins = self.headers.get_all('Origin')
        authority = self.server.application_update_tunnel[1] if self.update_tunnel() else self.server.authority
        return (origins is None and not required) or origins == ['http://' + authority]

    def installed_settings(self):
        return (getattr(self.server, 'lan_read_only', False)
                and getattr(self.server, 'application_updates', None) is not None)

    def native_launch_targets(self):
        if not self.installed_settings() or not Path(SETTINGS_SOCKET).is_socket():
            return {}
        return {game_id: rom for game_id, (system, rom) in self.server.native_view[0].targets.items()
                if system == 'fbneo' and isinstance(rom, str) and '|' not in rom
                and re.fullmatch(r'/recalbox/share/roms/fbneo/[ -~]{1,220}\.(?:zip|7z)', rom)
                and Path(rom).parent == Path('/recalbox/share/roms/fbneo')}

    def native_launch(self):
        try:
            payload = self.read_json(256)
            if (not isinstance(payload, dict) or set(payload) != {'id'}
                    or not isinstance(payload['id'], str) or not re.fullmatch(ID, payload['id'])):
                raise LaunchError(400, 'body')
            rom = self.native_launch_targets().get(payload['id'])
            if not rom:
                raise LaunchError(404, 'unsupported-target')
        except LaunchError as error:
            return self.respond(error.status, {'error': error.code})
        backend = SettingsConnection(self.server.authority, timeout=4)
        try:
            backend.request('POST', '/native-launch',
                            json.dumps({'rom': rom, 'expires': monotonic() + 3}), {
                'Host': self.server.authority, 'Origin': 'http://' + self.server.authority,
                'Content-Type': 'application/json',
            })
            response = backend.getresponse()
            result = json.loads(response.read(512))
            if response.status == 200 and result == {'state': 'requested'}:
                return self.respond(200, result)
            if (response.status == 409 and isinstance(result, dict) and result.get('error') in
                    ('busy', 'game-in-session', 'state-unknown', 'unsupported-target', 'launch-unconfirmed')):
                return self.respond(409, {'error': result['error']})
        except (OSError, HTTPException, ValueError):
            pass
        finally:
            backend.close()
        return self.respond(503, {'error': 'launch-unconfirmed'})

    def settings(self, path):
        if self.headers.get_all('Host') != [self.server.authority]:
            return self.respond(403, {'error': 'host'})
        headers = {'Host': self.server.authority}
        for name in ('Origin', 'Cookie'):
            values = self.headers.get_all(name, [])
            if len(values) > 1 or (values and len(values[0]) > 4096):
                return self.respond(400, {'error': 'request'})
            if values:
                headers[name] = values[0]
        body = None
        if self.command == 'POST':
            lengths = self.headers.get_all('Content-Length', [])
            types = self.headers.get_all('Content-Type', [])
            importing = path == SETTINGS_IMPORT
            limit = SETTINGS_IMPORT_LIMIT if importing else 16384
            if (len(types) != 1 or self.headers.get_all('Transfer-Encoding')
                    or len(lengths) != 1 or not re.fullmatch('[0-9]{1,8}', lengths[0])
                    or int(lengths[0]) > limit):
                return self.respond(400, {'error': 'body'})
            if importing:
                if not re.fullmatch(r'multipart/form-data; boundary=[A-Za-z0-9_-]{1,80}', types[0]):
                    return self.respond(400, {'error': 'body'})
                body = LimitedBody(self.rfile, int(lengths[0]))
                headers['Content-Length'] = lengths[0]
            else:
                if types != ['application/x-www-form-urlencoded']:
                    return self.respond(400, {'error': 'body'})
                try:
                    body = self.rfile.read(int(lengths[0]))
                except OSError:
                    return self.respond(400, {'error': 'body'})
                if len(body) != int(lengths[0]):
                    return self.respond(400, {'error': 'body'})
            headers['Content-Type'] = types[0]
        progress = path in SCRAPER_PROGRESS
        slots = self.server.scraper_progress_slot if progress else self.server.settings_slots
        if not slots.acquire(blocking=False):
            return self.respond(503, {'error': 'settings-busy'})
        backend = SettingsConnection(self.server.authority, timeout=2 if progress else 660)
        try:
            backend.request(self.command, path, body=body, headers=headers)
            response = backend.getresponse()
            content = response.read(1024 * 1024 + 1)
            if len(content) > 1024 * 1024:
                raise ValueError('Settings page exceeds size limit')
            location = response.getheader('Location')
            if response.status == 303 and location not in SETTINGS_ROUTES:
                raise ValueError('Invalid Settings redirect')
        except (OSError, HTTPException, ValueError):
            return self.send(503, b'<h1>Settings unavailable</h1><p>Try again after the cabinet services are ready.</p>'
                             b'<p><a href="/settings">Reconnect to Settings</a> | <a href="/">Back to library</a></p>', 'text/html; charset=utf-8')
        finally:
            backend.close()
            slots.release()
        self.send_response(response.status)
        for name in ('Content-Type', 'Cache-Control', 'Content-Security-Policy',
                     'X-Content-Type-Options', 'Referrer-Policy', 'Set-Cookie', 'Location'):
            if value := response.getheader(name):
                self.send_header(name, value)
        self.send_header('Content-Length', str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def stream_manual(self, item, storage=None):
        if not self.server.manual_slots.acquire(blocking=False):
            return self.respond(503, {'error': 'manual-transfers-busy'})
        try:
            try:
                fd = os.open(item.file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                source = os.fdopen(fd, 'rb')
            except OSError:
                return self.respond(404, {'error': 'not-found'})
            with source:
                if storage is not None:
                    try:
                        storage.verify_file(source.fileno())
                    except (OSError, ValueError):
                        return self.respond(404, {'error': 'not-found'})
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size != item.size or source.read(5) != b'%PDF-':
                    return self.respond(404, {'error': 'not-found'})
                source.seek(0)
                self.send_response(200)
                self.send_header('Content-Type', 'application/pdf')
                self.send_header('Content-Length', str(item.size))
                self.send_header('Content-Disposition', 'inline; filename="arcade-manual.pdf"')
                self.send_header('Cache-Control', 'private, no-store')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('Referrer-Policy', 'no-referrer')
                self.end_headers()
                try:
                    remaining = item.size
                    while remaining and (chunk := source.read(min(65_536, remaining))):
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                except (BrokenPipeError, ConnectionResetError, TimeoutError):
                    pass
        finally:
            self.server.manual_slots.release()

    def stream_shared(self, kind, entry, documents=None):
        is_document = kind in DOCUMENTS
        slots = self.server.manual_slots if is_document else self.server.shared_slots
        try:
            with ExitStack() as stack:
                if kind in ('artwork', 'screenshot'):
                    if not self.server.image_admission.acquire(blocking=False):
                        return self.respond(503, {'error': 'media-transfers-busy'})
                    stack.callback(self.server.image_admission.release)
                    slots = self.server.image_slots
                    acquired = slots.acquire(timeout=1)
                else:
                    acquired = slots.acquire(blocking=False)
                if not acquired:
                    return self.respond(503, {'error': 'manual-transfers-busy' if is_document else 'media-transfers-busy'})
                stack.callback(slots.release)
                try:
                    opener = documents.open(entry, kind) if is_document else open_media(*entry, kind)
                    source, size, mime = stack.enter_context(opener)
                except OSError:
                    return self.respond(404, {'error': 'not-found'})

                ranges = self.headers.get_all('Range', [])
                start, end = 0, size - 1
                if ranges:
                    match = re.fullmatch(r'bytes=(\d{0,12})-(\d{0,12})', ranges[0], re.ASCII)
                    if len(ranges) != 1 or not match or not any(match.groups()):
                        return self.unsatisfied_range(size)
                    first, last = match.groups()
                    if first:
                        start = int(first)
                        end = min(end, int(last)) if last else end
                    else:
                        start = max(0, size - int(last))
                    if start > end:
                        return self.unsatisfied_range(size)
                remaining = end - start + 1
                source.seek(start)
                deadline = monotonic() + 60
                self.send_response(206 if ranges else 200)
                self.send_header('Content-Type', mime)
                self.send_header('Content-Length', str(remaining))
                self.send_header('Accept-Ranges', 'bytes')
                if is_document:
                    filename = 'arcade-manual.pdf' if kind == 'nativeManual' else 'arcade-tips.txt'
                    self.send_header('Content-Disposition', f'inline; filename="{filename}"')
                    self.send_header('Referrer-Policy', 'no-referrer')
                    self.send_header('Content-Security-Policy', "sandbox; default-src 'none'")
                if ranges:
                    self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
                self.send_header('Cache-Control', 'private, no-store')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('Cross-Origin-Resource-Policy', 'same-origin')
                self.end_headers()
                while remaining and (chunk := source.read(min(65_536, remaining))):
                    time_left = deadline - monotonic()
                    if time_left <= 0:
                        break
                    self.connection.settimeout(min(5, time_left))
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except OSError:
            # Client disconnect, timeout, or a read failure after headers.
            self.close_connection = True

    def unsatisfied_range(self, size):
        self.send_response(416)
        self.send_header('Content-Range', f'bytes */{size}')
        self.send_header('Content-Length', '0')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()

    def do_GET(self):
        if not self.valid_host():
            return self.respond(403, {'error': 'host'})
        lan = getattr(self.server, 'lan_read_only', False)
        if lan and not self.valid_origin():
            return self.respond(403, {'error': 'origin'})
        try:
            url = urlsplit(self.path)
        except ValueError:
            return self.respond(400, {'error': 'request'})
        if lan and (not self.path.startswith('/') or url.scheme or url.netloc or url.fragment):
            return self.respond(400, {'error': 'request'})
        path = url.path
        if self.installed_settings() and (self.path in (*SETTINGS_ROUTES, *SCRAPER_PROGRESS) or self.path == '/?view=settings'):
            if self.path == '/?view=settings':
                self.send_response(303)
                self.send_header('Location', '/settings')
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            return self.settings(self.path)
        if self.path == '/settings':
            self.send_response(303)
            self.send_header('Location', '/?view=settings')
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        catalog, shared, documents = self.server.native_view
        admin = None if lan else getattr(self.server, 'admin', None)
        if admin and (path in ADMIN_STATIC or path in SOURCE_SETTINGS):
            filename, mime = ADMIN_STATIC.get(path, ADMIN_STATIC['/admin'])
            return self.send(200, (ROOT / 'static' / filename).read_bytes(), mime)
        if admin and path in ('/api/admin/providers', '/api/admin/maintenance'):
            return admin.handle(self, path)
        if path in STATIC or path in SOURCE_SETTINGS or re.fullmatch('/game/' + ID, path):
            filename, mime = STATIC.get(path, STATIC['/'])
            return self.send(200, (ROOT / 'static' / filename).read_bytes(), mime)
        if path == '/api/home':
            home = catalog.home()
            if admin:
                home['providerAdmin'] = True
            return self.respond(200, home)
        if path == '/api/application-updates':
            updates = getattr(self.server, 'application_updates', None)
            view = dict(updates()) if updates else {
                'current': None, 'staged': None, 'notes': '', 'status': 'unavailable'}
            if self.installed_settings():
                view.pop('operatorUrl', None)
            elif self.update_tunnel():
                view['armed'] = self.server.application_update_client.status()
            return self.respond(200, view)
        if path == '/api/status':
            scrapers = getattr(self.server, 'scrapers', None)
            guides = getattr(scrapers, 'guides', None)
            progress = {'guideDiscovery': guides.progress()} if guides is not None else {}
            if targets := self.native_launch_targets():
                return self.respond(200, {'state': 'native-ready', 'ids': sorted(targets), **progress})
            if pilot := getattr(self.server, 'launch_pilot', None):
                return self.respond(200, {'state': 'pilot-ready', 'ids': sorted(pilot.targets), **progress})
            return self.respond(200, {'state': self.server.launcher.state(), **progress})
        if path == '/api/games':
            try:
                filters = dict(parse_qsl(url.query, max_num_fields=16))
            except ValueError:
                return self.respond(400, {'error': 'query'})
            return self.respond(200, catalog.browse(filters))
        if re.fullmatch('/api/games/' + ID, path) and (game_id := path.rsplit('/', 1)[1]) in catalog.games:
            detail = catalog.detail(game_id)
            detail['localManual'] = self.server.manuals.metadata(game_id)
            if shared:
                detail.update(shared.details.get(game_id, {}))
                if getattr(catalog, 'saved_native', None):
                    # Probe only this game's optional media before offering its tab.
                    for kind in ('screenshot', 'video'):
                        if entry := shared.entries.get((game_id, kind)):
                            try:
                                with open_media(*entry, kind):
                                    pass
                            except OSError:
                                detail.pop(kind, None)
            if documents:
                detail.update(documents.details.get(game_id, {}))
            scrapers = getattr(self.server, 'scrapers', None)
            if scrapers and not detail.get('nativeManual') and not detail['localManual']:
                if manual := scrapers.manual(game_id, catalog.targets.get(game_id)):
                    detail['localManual'] = {'url': '/manual/' + game_id, 'edition': manual.edition,
                                             'source': manual.source, 'rights': manual.rights,
                                             'readability': manual.readability, 'bytes': manual.size}
            if (cheats := getattr(self.server, 'cheats', None)) and (entry := cheats.get(game_id)):
                detail['cheats'] = entry
            elif scrapers and not detail.get('nativeTips'):
                if result := scrapers.entry('cheat', game_id, catalog.targets.get(game_id)):
                    detail['cheats'] = {**result[2], 'url': '/cheat/' + game_id}
            if (index := getattr(self.server, 'guide_index', None)) and (
                    links := index.links(catalog.targets.get(game_id), detail)):
                detail['guideLinks'] = links
            return self.respond(200, detail)
        if documents:
            match = re.fullmatch('/shared/(' + ID + ')/(nativeManual|nativeTips)', path)
            if (match and not (url.scheme or url.netloc or url.query or url.fragment)
                    and match[1] in catalog.games and (entry := documents.entries.get(match.groups()))):
                return self.stream_shared(match[2], entry, documents)
        if route := shared_route(url, shared):
            return self.stream_shared(*route)
        if re.fullmatch('/cheat/' + ID, path):
            game_id = path[7:]
            scrapers = getattr(self.server, 'scrapers', None)
            if (scrapers and game_id in catalog.targets
                    and not (documents and documents.details.get(game_id, {}).get('nativeTips'))
                    and (result := scrapers.entry('cheat', game_id, catalog.targets[game_id]))):
                try:
                    with regular_file(result[0]) as (stream, stamp):
                        payload = stream.read(SCRAPER_LIMITS['cheat'] + 1)
                    if stamp != result[3] or not 0 < len(payload) == result[1] <= SCRAPER_LIMITS['cheat']:
                        raise ValueError('Cheat file changed')
                except (OSError, ValueError):
                    return self.respond(404, {'error': 'not-found'})
                self.send_response(200)
                self.send_header('Content-Type', 'text/plain; charset=utf-8')
                self.send_header('Content-Disposition', 'attachment; filename="reviewed-cheats.cht"')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
        if re.fullmatch('/manual/' + ID, path):
            game_id = path[8:]
            manual = self.server.manuals.entries.get(game_id)
            scrapers = getattr(self.server, 'scrapers', None)
            if (manual is None and scrapers and game_id in catalog.targets
                    and not (documents and documents.details.get(game_id, {}).get('nativeManual'))):
                if manual := scrapers.manual(game_id, catalog.targets[game_id]):
                    return self.stream_manual(manual, scrapers.storage)
            if manual:
                return self.stream_manual(manual)
        if re.fullmatch('/art/(?:moves/)?' + ID, path) and (asset := catalog.assets.get(path[5:])):
            file, mime = asset
            try:
                with file.open('rb') as source:
                    body = source.read(8 * 1024 * 1024 + 1)
            except OSError:
                body = b''
            if 0 < len(body) <= 8 * 1024 * 1024:
                return self.send(200, body, mime, 'private, max-age=300')
        self.respond(404, {'error': 'not-found'})

    def read_json(self, limit):
        if self.headers.get_content_type() != 'application/json':
            raise LaunchError(415, 'content-type')
        lengths = self.headers.get_all('Content-Length', [])
        if (len(lengths) != 1 or not re.fullmatch(r'[1-9][0-9]{0,6}', lengths[0])
                or int(lengths[0]) > limit or self.headers.get('Transfer-Encoding')):
            raise LaunchError(400, 'body')
        try:
            return json.loads(self.rfile.read(int(lengths[0])))
        except (ValueError, RecursionError, TimeoutError):
            raise LaunchError(400, 'body') from None

    def do_POST(self):
        if (not self.valid_host() or not self.valid_origin(required=True)
                or self.headers.get_all('Sec-Fetch-Site', ['same-origin']) != ['same-origin']):
            return self.respond(403, {'error': 'origin'})
        if self.installed_settings() and self.path in (*SETTINGS_ROUTES, SETTINGS_LOGOUT, SETTINGS_IMPORT):
            return self.settings(self.path)
        if self.path == '/api/application-updates':
            if self.installed_settings() or not self.update_tunnel():
                return self.respond(403, {'error': 'disabled'})
            client = self.server.application_update_client
            if not client.admit():
                return self.respond(429, {'error': 'rate-limit'})
            try:
                payload = self.read_json(128)
                if not isinstance(payload, dict) or set(payload) != {'action', 'code'}:
                    raise LaunchError(400, 'body')
            except LaunchError as error:
                return self.respond(error.status, {'error': error.code})
            status, result = client.submit(payload['action'], payload['code'])
            return self.respond(status, {'status' if status == 202 else 'error': result})
        if self.installed_settings() and self.path == '/api/launch':
            return self.native_launch()
        # The favorites POST only projects browser-local IDs into catalog rows.
        pilot = getattr(self.server, 'launch_pilot', None)
        if (getattr(self.server, 'lan_read_only', False) and self.path != '/api/favorites'
                and not (pilot and self.path == '/api/launch')):
            return self.respond(403, {'error': 'disabled'})
        if self.path.startswith('/api/admin/'):
            admin = getattr(self.server, 'admin', None)
            if not admin:
                return self.respond(404, {'error': 'not-found'})
            try:
                payload = self.read_json(8192)
                if not isinstance(payload, dict):
                    raise LaunchError(400, 'body')
            except LaunchError as error:
                return self.respond(error.status, {'error': error.code})
            return admin.handle(self, self.path, payload)
        if self.path == '/api/cabinet-favorites':
            return self.respond(403, {'error': 'disabled'})
        if self.path == '/api/favorites':
            try:
                payload = self.read_json(512_000)
                if (not isinstance(payload, dict) or set(payload) != {'ids', 'sort', 'page'}
                        or not isinstance(payload['ids'], list)
                        or not all(isinstance(i, str) and re.fullmatch(ID, i) for i in payload['ids'])
                        or not all(isinstance(payload[k], str) for k in ('sort', 'page'))):
                    raise LaunchError(400, 'body')
                catalog = self.server.native_view[0]
                games = [catalog.games[i] for i in dict.fromkeys(payload['ids']) if i in catalog.games]
                return self.respond(200, catalog.browse(payload, games))
            except LaunchError as error:
                return self.respond(error.status, {'error': error.code})
        if self.path != '/api/launch':
            return self.respond(404, {'error': 'not-found'})
        if not pilot and self.server.launcher.adapter is None:
            return self.respond(403, {'error': 'disabled'})
        if not pilot:
            supplied = self.headers.get('Authorization', '').encode()
            if not hmac.compare_digest(supplied, b'Bearer ' + self.server.token.encode()):
                return self.respond(401, {'error': 'authentication'})
        try:
            payload = self.read_json(256)
            if (not isinstance(payload, dict) or set(payload) != {'id'}
                    or not isinstance(payload['id'], str) or not re.fullmatch(ID, payload['id'])):
                raise LaunchError(400, 'body')
        except LaunchError as error:
            return self.respond(error.status, {'error': error.code})
        try:
            if pilot:
                result = pilot.launch(payload['id'], self.headers.get_all('X-Arcade-PIN', []))
            else:
                result = self.server.launcher.launch(payload['id'])
            self.respond(200, result)
        except LaunchError as error:
            self.respond(error.status, {'error': error.code})


class Server(ThreadingHTTPServer):
    def __init__(self, port, catalog, launcher, token='', manuals=None, shared=None, documents=None,
                 admin=None, cheats=None, *, lan=None, launch_pilot=None, document_activity=None, guide_index=None):
        self.lan_read_only = lan is not None
        if self.lan_read_only and (admin is not None or launcher.adapter is not None or token):
            raise ValueError('LAN library cannot run admin or launch')
        if launch_pilot is not None and (not self.lan_read_only or os.geteuid() == 0):
            raise ValueError('Launch pilot requires an unprivileged LAN listener')
        self.launch_pilot = launch_pilot
        address = lan_address(lan) if self.lan_read_only else '127.0.0.1'
        super().__init__((address, port), Handler)
        self.authority = address if self.lan_read_only and self.server_port == 80 else f'{address}:{self.server_port}'
        self.native_view = (catalog, shared, documents)
        self.guide_index = guide_index
        self.document_maintenance = None
        if document_activity is not None:
            collect, contended = document_activity
            self.document_maintenance = InstalledDocumentMaintenance(MaintenanceObserver(collect), contended)
        self.launcher, self.token = launcher, token
        self.manuals = manuals or ManualStore(None, ())
        self.shared_slots = BoundedSemaphore(2)
        self.image_slots = BoundedSemaphore(4)
        self.image_admission = BoundedSemaphore(12)
        self.admin, self.cheats = admin, cheats
        self.manual_slots = BoundedSemaphore(2)
        self.settings_slots = BoundedSemaphore(2)
        self.scraper_progress_slot = BoundedSemaphore(1)

    def server_bind(self):
        if not self.lan_read_only:
            return super().server_bind()
        # Use the numeric address throughout, with no reverse DNS lookup at startup.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address

    refresh_pending = False
    refresh_native = None

    def request_native_refresh(self, *_):
        self.refresh_pending = True

    def service_actions(self):
        if self.refresh_native and self.refresh_pending:
            self.refresh_pending = False
            try:
                view = self.refresh_native()
            except (OSError, ValueError, RecursionError) as error:
                print(f'Native refresh rejected: {error}', file=sys.stderr, flush=True)
            else:
                self.native_view = view
                print(f'Native refresh adopted: {view[0].native["generation"]}', file=sys.stderr, flush=True)

    def inventory_native_document(self, game_id, target, kind, settings):
        """Private entry point for a caller with an accepted activity source."""
        if self.document_maintenance is None:
            return Inventory('observer-unavailable')
        view = self.native_view
        result = self.document_maintenance.step(view[0], game_id, target, kind, settings)
        return result if self.native_view is view else Inventory('incomplete')

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(5)
        return connection, address


def local_key(state_dir=None):
    return state_key(state_dir or ROOT / '.state')


def catalog_for_args(args, key):
    """Build the normal catalog, using archived enrichment only when explicitly selected."""
    media = None if args.shared_index or args.native_fixture or getattr(args, 'installed_cache_only', False) else args.media
    return Catalog(args.database, key, media, args.archive_evidence)


def main(*, launch_pilot_factory=None, document_activity=None,
         document_settings=Settings(), document_fetch=None):
    """An installed caller may supply a cabinet collector, contention check and policy."""
    parser = argparse.ArgumentParser()
    parser.add_argument('--local-provider-admin', action='store_true')
    parser.add_argument('--allow-weak-admin-password', action='store_true')
    parser.add_argument('--guide-index', nargs=2, metavar=('JSON', 'SHA256'),
                        help='Optional pinned, locally reviewed guide links')
    parser.add_argument('--cheat-fixture', nargs=2, metavar=('JSON', 'SHA256'))
    parser.add_argument('--cheat-snapshots', nargs=2, metavar=('JSON', 'SHA256'))
    parser.add_argument('--archive-review', nargs=4, metavar=('GAME_ID', 'PROVIDER_ID', 'JSON', 'SHA256'))
    parser.add_argument('--archive-search-review', nargs=5,
                        metavar=('GAME_ID', 'PROVIDER_ID', 'REQUEST_URL', 'JSON', 'SHA256'))
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--lan-address', metavar='PRIVATE_IPV4', type=lan_address,
                        help='Bind only this assigned private IPv4 address and serve the read-only library')
    parser.add_argument('--database', type=Path, default=SIBLING / 'controls.sqlite')
    parser.add_argument('--archive-evidence', type=Path,
                        help='Explicitly enable pinned LCD archived enrichment from this evidence directory')
    add_arguments(parser)
    parser.add_argument('--media', type=Path, default=ROOT / 'media')
    parser.add_argument('--manual-store', type=Path, default=ROOT / 'manual-store')
    parser.add_argument('--manual-audit', action='store_true', help='Audit manual coverage without starting HTTP')
    parser.add_argument('--document-queue', choices=('sync', 'status'),
                        help='Reconcile or inspect the private offline document queue')
    parser.add_argument('--native-document-approvals', nargs=2, metavar=('JSON', 'SHA256'))
    parser.add_argument('--document-inventory', action='store_true',
                        help='Include private per-game acquisition inventory in the offline manual audit')
    parser.add_argument('--document-planned-bytes', type=int, default=0,
                        help='Additional peak bytes, including staging, to check during the offline audit')
    parser.add_argument('--mock-launch', action='store_true')
    installed = parser.add_mutually_exclusive_group()
    installed.add_argument('--installed-gamelists', action='store_true',
                           help='Read saved native gamelists once at authorized quiet-menu startup')
    installed.add_argument('--installed-cache-only', action='store_true',
                           help='Serve the saved gamelist cache without probing native sources')
    parser.add_argument('--native-fixture', type=Path)
    parser.add_argument('--native-sha256')
    parser.add_argument('--native-delta', action='append', nargs=2, default=[],
                        metavar=('MANIFEST', 'SHA256'))
    parser.add_argument('--native-refresh', type=Path, metavar='DESCRIPTOR',
                        help='Optional local pinned export descriptor, adopted at startup and on SIGHUP')
    parser.add_argument('--shared-index', type=Path)
    parser.add_argument('--shared-sha256')
    parser.add_argument('--shared-root', action='append', nargs=2, default=[],
                        metavar=('CABINET_SYSTEM_DIR', 'LOCAL_SYSTEM_DIR'))
    args = parser.parse_args()
    validate_arguments(args, parser)
    try:
        admin_hash = ''
        if args.local_provider_admin:
            admin_hash = os.environ.get('ARCADE_ADMIN_PASSWORD_HASH', '')
            ProviderAdmin.check_password_hash(admin_hash)
        with selected_state(args, ROOT / '.state') as state:
            run(args, parser, state, admin_hash, launch_pilot_factory=launch_pilot_factory,
                document_activity=document_activity, document_settings=document_settings,
                document_fetch=document_fetch)
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.error(str(error))


def validate_arguments(args, parser):
    if (args.installed_gamelists or args.installed_cache_only) and (
            not args.lan_address or not args.trusted_share
            or Path(args.trusted_share[0]) != Path('/recalbox/share')
            or args.native_fixture or args.shared_index):
        parser.error('Installed gamelists require the trusted-share LAN stage without pinned catalog inputs')
    if args.lan_address and any((
            args.local_provider_admin, args.allow_weak_admin_password, args.mock_launch,
            args.document_queue, args.manual_audit, args.archive_review, args.archive_search_review,
            args.native_refresh, args.cheat_fixture, args.cheat_snapshots)):
        parser.error('LAN library requires a read-only server without admin, launch, reviews, queues, cheats or refresh')
    if args.trusted_share and (args.mock_launch or args.cheat_snapshots):
        parser.error('Trusted-share state does not support mock launch or imported cheat snapshots')
    if args.allow_weak_admin_password and not args.local_provider_admin:
        parser.error('Weak password opt-in requires --local-provider-admin')
    if bool(args.native_fixture) != bool(args.native_sha256):
        parser.error('Native library requires a fixture and its pinned SHA-256')
    if args.native_refresh and (not args.native_fixture or args.document_queue or args.manual_audit):
        parser.error('Native refresh requires a pinned native server catalog')
    if args.native_delta and not args.native_fixture:
        parser.error('Native deltas require a pinned base fixture')
    if (bool(args.shared_index) != bool(args.shared_sha256)
            or (args.shared_root and not (args.shared_index or args.native_fixture))):
        parser.error('Shared media requires a pinned index or native fixture')
    if args.native_fixture and args.shared_index:
        parser.error('The native fixture supplies its own shared media metadata')
    if args.native_document_approvals and not (args.native_fixture or args.shared_index or args.installed_gamelists):
        parser.error('Document approvals require native metadata')
    if ((args.document_inventory or args.document_planned_bytes) and not args.manual_audit
            or args.document_planned_bytes < 0):
        parser.error('Document inventory and nonnegative planned bytes require --manual-audit')
    if args.document_queue == 'sync' and not args.native_fixture:
        parser.error('Document queue sync requires a pinned native fixture')
    if args.document_queue and (args.manual_audit or args.mock_launch):
        parser.error('Document queue commands run independently of audit and launch')
    if args.cheat_snapshots and not args.cheat_fixture:
        parser.error('Cheat snapshots require separately pinned runtime evidence via --cheat-fixture')
    if args.archive_search_review:
        if any((args.archive_review, args.document_queue, args.manual_audit, args.mock_launch,
                args.local_provider_admin, args.cheat_fixture, args.cheat_snapshots,
                args.native_fixture, args.native_sha256, args.native_delta,
                args.shared_index, args.shared_sha256, args.shared_root,
                args.native_document_approvals, args.document_inventory,
                args.document_planned_bytes)):
            parser.error('Archive search review runs independently of HTTP, audit, acquisition and queue sync')
    if args.archive_review:
        if any((args.document_queue, args.manual_audit, args.mock_launch,
                args.local_provider_admin, args.cheat_fixture, args.cheat_snapshots,
                args.native_fixture, args.shared_index)):
            parser.error('Archive review runs independently of HTTP, audit and queue sync')


@contextmanager
def scraper_storage(state, *, enabled):
    storage = SharePayloads(state.mount, state.source) if enabled and state.trusted else None
    with ExitStack() as stack:
        if storage is not None and os.geteuid() == 0:
            try:
                stack.enter_context(storage.writer())
            except OSError as error:
                print(f'Scraper payload writer unavailable: {error}', file=sys.stderr)
        yield storage


def run(args, parser, state, admin_hash, *, launch_pilot_factory=None, document_activity=None,
        document_settings=Settings(), document_fetch=None):
    queue = DocumentQueue(state.queue_path, state=state if state.trusted else None)
    if not args.lan_address:
        queue.verify_state()
    queue_path = queue.path
    if args.archive_search_review:
        game_id, provider_id, request_url, path, pin = args.archive_search_review
        try:
            if not queue_path.is_file():
                raise ValueError('Sync a pinned native catalog first')
            report = queue.review_archive_search(
                game_id, provider_id, request_url, Path(path), pin)
        except (ValueError, OSError) as error:
            parser.error(f'Archive search review: {error}')
        print(json.dumps(report))
        return
    if args.archive_review:
        game_id, provider_id, path, pin = args.archive_review
        try:
            if not queue_path.is_file():
                raise ValueError('Sync a pinned native catalog first')
            report = queue.review_archive(game_id, provider_id, Path(path), pin)
        except (ValueError, OSError) as error:
            parser.error(f'Archive review: {error}')
        print(json.dumps(report))
        return
    if args.document_queue == 'status':
        report = queue.status() if queue.trusted or queue_path.exists() else {'counts': {}, 'jobs': []}
        print(json.dumps(report))
        return
    key = state.key()
    base_catalog = catalog = catalog_for_args(args, key)
    roots = [(scope, Path(root)) for scope, root in args.shared_root]
    shared = None
    if args.native_fixture:
        snapshots = [(args.native_fixture, args.native_sha256)]
        snapshots.extend((Path(path), pin) for path, pin in args.native_delta)
        catalog, shared, report = reconcile_native_library(catalog, key, snapshots, roots)
        print(json.dumps({'generation': catalog.native['generation'], **report}), file=sys.stderr)
    if args.shared_index:
        shared = SharedMedia(catalog, args.shared_index, args.shared_sha256, roots)
    if args.installed_gamelists or args.installed_cache_only:
        shared = load_installed_gamelists(catalog, state, cache_only=args.installed_cache_only)
        print(json.dumps({'savedNative': catalog.saved_native}), file=sys.stderr)
    store = ManualStore(None if args.installed_cache_only else args.manual_store,
                        catalog.games, verify=args.manual_audit)
    approvals = {}
    if args.native_document_approvals:
        path, pin = args.native_document_approvals
        approvals = read_approvals(Path(path), pin)
    documents = NativeDocuments(catalog, shared, approvals, store.bytes, audit=args.manual_audit or args.document_queue == 'sync')
    if args.document_queue == 'sync':
        queue.sync(catalog, documents)
        print(json.dumps(queue.status()))
        return
    if args.manual_audit:
        native_ids = {game_id for game_id, kind in documents.entries if kind == 'nativeManual'}
        local = native_ids | store.entries.keys()
        external = set(catalog.manuals) - local
        missing = set(catalog.games) - local - external
        storage_roots = [args.manual_store, *(root for _, root in roots)]
        capacity_roots = [next(parent for parent in (root, *root.absolute().parents) if parent.exists())
                          for root in storage_roots]
        total, disks = documents.audit_storage(shared, store.bytes, capacity_roots)
        enforce_budget(total, planned=args.document_planned_bytes)
        headroom = all(has_headroom(disk['freeBytes'], disk['totalBytes'], args.document_planned_bytes)
                       for disk in disks)
        indexed_hashes = Counter(documents.digests.values())
        indexed_hashes.update(store.digests)
        print(json.dumps({
            'activeGamesChecked': len(catalog.games), 'localCoverage': len(local),
            'externalOnlyCoverage': len(external), 'missingCoverage': len(missing),
            'uniqueFiles': store.unique_files + documents.unique_files,
            'uniqueIndexedContentHashes': len(indexed_hashes),
            'duplicateIndexedFileCopies': sum(count - 1 for count in indexed_hashes.values()),
            'aggregateStoreBytes': total, 'budgetBytes': BUDGET,
            'minimumFreePercent': MIN_FREE_PERCENT, 'headroomMet': headroom, 'auditDisks': disks,
            'plannedPeakAdditionalBytes': args.document_planned_bytes,
            'nativeDocumentCoverage': documents.counts,
            'nativeIndexedFiles': documents.unique_files, 'nativeIndexedBytes': documents.indexed_bytes,
            'externalSourceStatus': 'Manufacturer manuals on public archive sites; local hosting permission and exact ROM revision coverage unverified',
            'missingReason': 'No authorized available local manual or archived external link',
            'missingIds': sorted(missing),
            **({'acquisitionInventory': {
                game_id: {**row, 'supplementalLocal': game_id in store.entries,
                          'externalReference': catalog.manuals.get(game_id)}
                for game_id, row in documents.inventory.items()
            }} if args.document_inventory else {}),
        }))
        if not headroom:
            raise SystemExit('Document storage requires at least 15 percent free capacity')
        return
    admin = None
    registry = None
    if args.local_provider_admin or (args.cheat_fixture and queue_path.exists()):
        registry = queue.providers
    if args.local_provider_admin:
        admin = ProviderAdmin(admin_hash, registry, allow_weak=args.allow_weak_admin_password)
    cheats = None
    if args.cheat_fixture:
        path, pin = args.cheat_fixture
        try:
            cheats = load_inventory(Path(path), pin, catalog.targets,
                                    registry.list() if registry else (),
                                    snapshots=(Path(args.cheat_snapshots[0]), args.cheat_snapshots[1])
                                    if args.cheat_snapshots else None)
            if registry and args.cheat_snapshots:
                cheats = ImportedCheatView(cheats, registry)
        except (ValueError, OSError, RecursionError) as error:
            parser.error(f'Cheat inventory: {error}')
    token = secrets.token_urlsafe(32) if args.mock_launch else ''
    launcher = Launcher(catalog.targets, FakeAdapter() if args.mock_launch else None)
    launch_options = {}
    if launch_pilot_factory is not None:
        if not args.lan_address or os.geteuid() == 0:
            raise ValueError('Launch pilot requires an unprivileged LAN process')
        launch_options['launch_pilot'] = launch_pilot_factory(catalog.targets)
    installed_scrapers = args.installed_cache_only and args.lan_address and document_activity is None
    guide_index = GuideIndex(GUIDE_SEED) if installed_scrapers else None
    if args.guide_index:
        guide_index = None
        path, pin = args.guide_index
        try:
            guide_index = GuideIndex.load(Path(path), pin)
        except (OSError, ValueError):
            print('Guide index unavailable. Check local file, review schema and SHA-256.', file=sys.stderr)
    with scraper_storage(state, enabled=installed_scrapers) as storage, Server(
            args.port, catalog, launcher, token, store, shared, documents,
            admin=admin, cheats=cheats, lan=args.lan_address, guide_index=guide_index,
            document_activity=document_activity if args.installed_cache_only else None,
            **launch_options) as server:
        if args.native_refresh:
            def refresh():
                pins = refresh_descriptor(args.native_refresh)
                staged, media, _ = reconcile_native_library(
                    base_catalog, key, snapshots, roots, refresh=pins['delta'])
                reviewed = read_approvals(*pins['approvals']) if 'approvals' in pins else approvals
                updated = NativeDocuments(staged, media, reviewed, store.bytes)
                active_documents = server.native_view[2]
                updated.verified.update((stamp, sha256) for _, _, stamp, sha256 in updated.entries.values()
                                        if (stamp, sha256) in active_documents.verified)
                return staged, media, updated

            server.refresh_native = refresh
            previous_hup = signal.signal(signal.SIGHUP, server.request_native_refresh)
        discovery = None
        if storage is not None and os.geteuid() != 0:
            discovery = Scrapers(Path('/overlay/arcade-scrapers'), lambda: server.native_view,
                                 key, lambda: scraper_activity(server.authority), use_registry=True,
                                 storage=storage, guide_index=guide_index if not args.guide_index else None)
            server.scrapers = discovery
            if discovery.guides is not None:
                server.guide_index = discovery.guides
        elif document_settings.enabled and getattr(server, 'document_maintenance', None) is not None:
            discovery = InstalledDiscovery(server.document_maintenance, queue, lambda: server.native_view,
                                           document_settings, fetch=document_fetch)
        previous_int = signal.getsignal(signal.SIGINT)
        try:
            # Background launchers can pass down SIG_IGN for SIGINT.
            signal.signal(signal.SIGINT, signal.default_int_handler)
            print(f'Arcade Companion http://{server.authority}', flush=True)
            if token:
                print(f'Mock-only access token: {token}', flush=True)
            if args.native_refresh and args.native_refresh.exists():
                server.request_native_refresh()
                server.service_actions()
            if discovery is not None:
                discovery.thread.start()
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            if discovery is not None and discovery.thread.ident is not None:
                discovery.stop.set()
                discovery.thread.join()
            signal.signal(signal.SIGINT, previous_int)
            if args.native_refresh:
                signal.signal(signal.SIGHUP, previous_hup)


if __name__ == '__main__':
    main()
