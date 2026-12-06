"""Loopback-only provider operator authentication, separate from cabinet permissions."""
import getpass
import hashlib
import hmac
import re
import secrets
import sqlite3
from collections import deque
from threading import Lock
from time import monotonic

from document_providers import (
    ACCESS_STATUSES, CAPABILITIES, DESTINATIONS, access_allows_enablement, destination_approved,
)
from launch import LaunchError
from supplemental_maintenance import Maintenance

ITERATIONS = 600_000
SESSION_SECONDS = 1800
COOKIE = 'arcade_provider_session'


def digest(password, salt):
    return hashlib.pbkdf2_hmac('sha256', password.encode(), salt, ITERATIONS)


def password_hash(password):
    salt = secrets.token_bytes(16)
    return f'{salt.hex()}:{digest(password, salt).hex()}'


class ProviderAdmin:
    @staticmethod
    def check_password_hash(encoded):
        if not re.fullmatch(r'[0-9a-f]{32}:[0-9a-f]{64}', encoded):
            raise ValueError('Set ARCADE_ADMIN_PASSWORD_HASH to a privately generated hash')

    def __init__(self, encoded, registry, *, allow_weak=False, now=monotonic):
        self.check_password_hash(encoded)
        self.salt, self.expected = map(bytes.fromhex, encoded.split(':'))
        self.allow_weak = allow_weak
        self.registry = registry
        self.now = now
        self.lock = Lock()
        self.attempts = deque()
        self.sessions = {}

    def session(self, handler):
        cookies = [entry.strip().partition('=')[2]
                   for header in handler.headers.get_all('Cookie', [])
                   for entry in header.split(';')
                   if entry.strip().partition('=')[0] == COOKIE]
        token = cookies[0] if len(cookies) == 1 else ''
        session = self.sessions.get(token)
        if session is None or session[1] <= self.now():
            self.sessions.pop(token, None)
            raise LaunchError(401, 'Sign in to manage providers')
        return token, session[0]

    @staticmethod
    def set_cookie(handler, token, age):
        handler.response_cookie = (
            f'{COOKIE}={token}; Path=/api/admin; Max-Age={age}; Secure; HttpOnly; SameSite=Strict')

    def login(self, handler, payload):
        password = payload.get('password')
        if (set(payload) != {'password'} or not isinstance(password, str)
                or not password or len(password) > 256):
            raise LaunchError(400, 'Enter a password of up to 256 characters')
        now = self.now()
        while self.attempts and self.attempts[0] <= now - 60:
            self.attempts.popleft()
        if len(self.attempts) >= 5:
            raise LaunchError(429, 'Too many attempts. Try again in one minute.')
        self.attempts.append(now)
        try:
            valid = hmac.compare_digest(digest(password, self.salt), self.expected)
        except UnicodeError:
            valid = False
        if not valid:
            raise LaunchError(401, 'Incorrect password')
        if len(password) < 12 and not self.allow_weak:
            raise LaunchError(403, 'Short passwords require explicit local weak-password opt-in')
        try:
            previous, _ = self.session(handler)
            del self.sessions[previous]
        except LaunchError:
            pass
        self.sessions = {key: value for key, value in self.sessions.items() if value[1] > now}
        if len(self.sessions) >= 32:
            del self.sessions[next(iter(self.sessions))]
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        self.sessions[token] = (csrf, self.now() + SESSION_SECONDS)
        self.set_cookie(handler, token, SESSION_SECONDS)
        return {'csrf': csrf}

    def handle(self, handler, path, payload=None):
        try:
            with self.lock:
                result = self.dispatch(handler, path, payload)
        except LaunchError as error:
            return handler.respond(error.status, {'error': error.code})
        except ValueError as error:
            return handler.respond(400, {'error': str(error)})
        except (OSError, sqlite3.Error):
            return handler.respond(503, {'error': 'Provider registry unavailable. Try again shortly.'})
        return handler.respond(200, result)

    def dispatch(self, handler, path, payload):
        if path == '/api/admin/login' and payload is not None:
            return self.login(handler, payload)
        token, csrf = self.session(handler)
        if path == '/api/admin/providers' and payload is None:
            return {
                'csrf': csrf, 'capabilities': CAPABILITIES, 'accessStatuses': ACCESS_STATUSES,
                'destinations': {key: sorted(urls) for key, urls in DESTINATIONS.items()},
                'providers': [{**{key: value for key, value in row.items() if key != 'credential_ref'},
                               'destinationApproved': destination_approved(row),
                               'accessAllowsEnablement': access_allows_enablement(row)}
                              for row in self.registry.list()],
            }
        if path == '/api/admin/maintenance' and payload is None:
            return Maintenance(self.registry.queue).status()
        supplied = handler.headers.get_all('X-Arcade-CSRF', [])
        if len(supplied) != 1 or not hmac.compare_digest(supplied[0].encode(), csrf.encode()):
            raise LaunchError(403, 'Invalid CSRF token')
        if path == '/api/admin/maintenance' and payload is not None:
            return Maintenance(self.registry.queue).save(payload)
        if path == '/api/admin/logout' and payload == {}:
            del self.sessions[token]
            self.set_cookie(handler, '', 0)
            return {}
        if path == '/api/admin/providers' and payload is not None:
            action = payload.get('action')
            if action == 'reorder':
                if (set(payload) != {'action', 'capability', 'order'}):
                    raise LaunchError(400, 'Invalid provider reorder request')
                self.registry.reorder(payload['capability'], payload['order'])
                return {}
            changes = payload.get('changes', {})
            if (payload.keys() - {'action', 'id', 'changes', 'confirmed'}
                    or not isinstance(changes, dict) or 'credential_ref' in changes
                    or action not in ('add', 'edit', 'disable', 'delete')):
                raise LaunchError(400, 'Invalid provider request')
            self.registry.change(action, payload.get('id'), changes,
                                 confirmed=payload.get('confirmed', False))
            return {}
        raise LaunchError(404, 'Unknown admin route')


if __name__ == '__main__':
    password = getpass.getpass('Provider admin password: ')
    if not 1 <= len(password) <= 256 or password != getpass.getpass('Repeat password: '):
        raise SystemExit('Passwords must match and contain 1 to 256 characters.')
    print(password_hash(password))
