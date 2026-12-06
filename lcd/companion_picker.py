"""Opt-in loopback picker. Its HTTP thread never touches monitor state."""

from concurrent.futures import Future, TimeoutError
from hashlib import sha256
import hmac
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from queue import Empty, Full, Queue
from secrets import token_bytes
from threading import Thread
from urllib.parse import parse_qs


class Picker:
    def __init__(self, terminal):
        self.terminal = terminal
        self.secret = token_bytes(32)

    def revision(self, session, roster):
        snapshot = json.dumps([session, roster]).encode()
        return hmac.new(self.secret, snapshot, sha256).hexdigest()

    def dispatch(self, selection=None):
        service = self.terminal.service
        available = self.terminal.sync_process()
        session, roster = service.character_options() if available else (None, ())
        revision = self.revision(session, roster)
        if selection is not None:
            token, fighter = selection
            if (session is None or not hmac.compare_digest(token.encode(), revision.encode())
                    or (fighter and fighter not in roster)
                    or not service.select_character(session, fighter or None)):
                return 409, self.render(session, roster, revision, 'The guide changed. Choose again.')
        return 200, self.render(session, roster, revision)

    def render(self, session, roster, revision, notice=''):
        service = self.terminal.service
        style = ('body{margin:auto;max-width:40rem;padding:1.25rem;background:#151922;color:#fff;'
                 'font:1rem/1.5 system-ui}a{color:#b9e2ff}fieldset{border:0;padding:0}'
                 'label{display:block;padding:.7rem;margin:.35rem 0;background:#273243;'
                 'border-radius:.4rem}button{font:inherit;padding:.65rem 1rem}'
                 ':focus-visible{outline:3px solid #ffd46b;outline-offset:3px}')
        head = ('<!doctype html><html lang="en"><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                '<title>Fighter guides</title><style>' + style + '</style>'
                '<main><h1>Fighter guides</h1><p><a href="/">Refresh guide status</a></p>')
        if notice:
            head += f'<p role="status">{escape(notice)}</p>'
        if session is None:
            message = ('Fighter guides are unavailable for this session.'
                       if service.state.mode == 'play' else
                       'Fighter guides will appear when a supported game starts.')
            return head + f'<p>{message}</p></main></html>'
        title = escape(service.guide_pages.args[0])
        current = escape(service.character or 'All fighters')
        pending = ' · Display update pending' if service.pending is not None else ''
        choices = []
        for fighter in (None, *roster):
            checked = ' checked' if service.character == fighter else ''
            value = escape(fighter or '', quote=True)
            label = escape(fighter or 'All fighters')
            choices.append(f'<label><input type="radio" name="fighter" value="{value}"'
                           f'{checked}> {label}</label>')
        return (head + f'<h2>{title}</h2><p>Current guide · {current} · '
                f'Page {service.page_index + 1}/{len(service.pages)}{pending}</p>'
                f'<form action="/" method="post"><input type="hidden" name="revision" value="{revision}">'
                '<fieldset><legend>Choose a guide for the shared display</legend>'
                + ''.join(choices) + '</fieldset><button>Show guide</button></form></main></html>')


class PickerHTTP(HTTPServer):
    def __init__(self, port, terminal):
        super().__init__(('127.0.0.1', port), PickerHandler)
        self.requests = Queue(maxsize=8)
        self.picker = Picker(terminal)
        self.thread = Thread(target=self.serve_forever, kwargs={'poll_interval': .1}, daemon=True)

    @property
    def address(self):
        return f'http://127.0.0.1:{self.server_port}'

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(.5)
        return connection, address

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.shutdown()
        self.thread.join()
        self.server_close()

    def drain(self):
        """Service one request from the monitor event loop, if any."""
        try:
            result, selection = self.requests.get_nowait()
        except Empty:
            return
        if result.set_running_or_notify_cancel():
            try:
                result.set_result(self.picker.dispatch(selection))
            except Exception as error:
                result.set_exception(error)
                raise


class PickerHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def respond(self, status, body='', location=None):
        data = body.encode()
        self.send_response(status)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Security-Policy',
                         "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'")
        if location is not None:
            self.send_header('Location', location)
        self.end_headers()
        self.wfile.write(data)

    def dispatch(self, selection=None):
        if self.path != '/':
            self.respond(404, 'Page unavailable.')
            return
        if self.headers.get_all('Host') != [f'127.0.0.1:{self.server.server_port}']:
            self.respond(403, 'Use the loopback picker address.')
            return
        future = Future()
        try:
            self.server.requests.put_nowait((future, selection))
            status, body = future.result(timeout=1)
        except Full:
            self.respond(503, 'The monitor is busy. Refresh the guide and try again.')
            return
        except TimeoutError:
            if future.cancel():
                self.respond(503, 'The monitor is busy. Refresh the guide and try again.')
            else:
                self.respond(202, 'The monitor is updating the guide. Refresh to check its status.')
            return
        if selection is not None and status == 200:
            self.respond(303, location='/')
        else:
            self.respond(status, body)

    def do_GET(self):
        self.dispatch()

    def do_POST(self):
        lengths = self.headers.get_all('Content-Length') or []
        origins = self.headers.get_all('Origin') or []
        if origins and origins != [self.server.address]:
            self.respond(403, 'Open the picker directly to change the guide.')
            return
        if (len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal()
                or len(lengths[0]) > 4 or not 0 < int(lengths[0]) <= 2048
                or self.headers.get_content_type() != 'application/x-www-form-urlencoded'
                or self.headers.get('Transfer-Encoding')):
            self.respond(400, 'Invalid guide request.')
            return
        try:
            length = int(lengths[0])
            data = self.rfile.read(length)
            if len(data) != length:
                raise ValueError('Incomplete guide request')
            fields = parse_qs(data.decode('ascii'), keep_blank_values=True, errors='strict',
                              strict_parsing=True, max_num_fields=2)
            if fields.keys() != {'revision', 'fighter'} or any(len(v) != 1 for v in fields.values()):
                raise ValueError('Invalid guide fields')
        except (UnicodeError, ValueError, TimeoutError):
            self.respond(400, 'Invalid guide request.')
            return
        self.dispatch((fields['revision'][0], fields['fighter'][0]))
