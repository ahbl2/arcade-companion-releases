"""Single-flight launch policy and in-memory test adapter."""
from threading import Lock
from uuid import uuid4


class LaunchError(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


class FakeAdapter:
    def status(self):
        return 'idle'

    def request(self, target, attempt):
        return (target, attempt)


class Launcher:
    def __init__(self, targets, adapter=None):
        self.targets = dict(targets)
        self.adapter = adapter
        self.lock = Lock()
        self.uncertain = False

    def state(self):
        if self.adapter is None:
            return 'disabled'
        if self.uncertain:
            return 'unknown'
        if self.lock.locked():
            return 'busy'
        return 'mock-ready'

    def launch(self, game_id):
        if self.adapter is None:
            raise LaunchError(403, 'disabled')
        if game_id not in self.targets:
            raise LaunchError(404, 'unknown-game')
        if not self.lock.acquire(blocking=False):
            raise LaunchError(409, 'busy')
        try:
            if self.uncertain:
                raise LaunchError(503, 'state-unknown')
            try:
                state = self.adapter.status()
            except Exception:
                raise LaunchError(503, 'state-unknown') from None
            if state == 'busy':
                raise LaunchError(409, 'busy')
            if state != 'idle':
                raise LaunchError(503, 'state-unknown')
            target, attempt = self.targets[game_id], uuid4().hex
            try:
                observed = self.adapter.request(target, attempt)
            except Exception:
                observed = None
            if observed != (target, attempt):
                self.uncertain = True
                raise LaunchError(504, 'unconfirmed')
            return {'state': 'simulated', 'id': game_id}
        finally:
            self.lock.release()
