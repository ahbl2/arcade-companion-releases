"""Publish or read a monitor heartbeat without probing the display."""

import argparse
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
from time import monotonic

from runtime_evidence import start_ticks

INTERVAL = 5
MAX_AGE = 15


def boot_id(proc):
    return (proc / 'sys/kernel/random/boot_id').read_text().strip()


class Heartbeat:
    def __init__(self, path):
        self.path = path
        proc = Path('/proc')
        pid = os.getpid()
        self.identity = {'boot_id': boot_id(proc), 'pid': pid,
                         'start_ticks': start_ticks(proc / str(pid))}
        self.due = 0
        self.write_error = False
        self.reported_ready = False

    def update(self, service, subscriber_alive):
        now = monotonic()
        frame_pending = service.pending is not None
        ready = (subscriber_alive and service.connected and not frame_pending
                 and service.last_error is None)
        # The first regular sample may precede the debounced startup frame.
        # Publish readiness once as soon as that frame has been sent.
        first_ready = ready and not self.reported_ready and not self.write_error
        if now < self.due and not first_ready:
            return
        self.due = now + INTERVAL
        report = {**self.identity, 'monotonic_seconds': now,
                  'subscriber_alive': subscriber_alive, 'mode': service.state.mode,
                  'png_connected': service.connected, 'frame_pending': frame_pending,
                  'output_error': service.last_error}
        if hasattr(getattr(service, 'display', None), 'usb_health'):
            report['usb'] = service.display.usb_health()
        scratch = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', dir=self.path.parent, delete=False) as stream:
                scratch = Path(stream.name)
                json.dump(report, stream)
            scratch.replace(self.path)
            self.write_error = False
            self.reported_ready = self.reported_ready or ready
        except OSError as error:
            if not self.write_error:
                print(f'Health publication failed: {error}', file=sys.stderr, flush=True)
            self.write_error = True
        finally:
            if scratch is not None:
                try:
                    scratch.unlink(missing_ok=True)
                except OSError:
                    pass


def check(path, *, proc=Path('/proc'), now=monotonic):
    def opener(filename, flags):
        return os.open(filename, flags | os.O_NONBLOCK | os.O_NOFOLLOW)

    with open(path, 'rb', opener=opener) as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError('Heartbeat is not a regular file')
        data = stream.read(8193)
    if len(data) > 8192:
        raise ValueError('Heartbeat exceeds size limit')
    report = json.loads(data)
    if not isinstance(report, dict):
        raise ValueError('Invalid heartbeat')
    pid = report['pid']
    if (type(pid) is not int or pid <= 0 or report['boot_id'] != boot_id(proc)
            or type(report['start_ticks']) is not int or report['start_ticks'] != start_ticks(proc / str(pid))):
        raise ValueError('Monitor process identity changed')
    age = now() - report['monotonic_seconds']
    if not 0 <= age <= MAX_AGE:
        raise ValueError('Heartbeat is stale or has an invalid timestamp')
    healthy = (report['subscriber_alive'] is True and report['png_connected'] is True
               and report['frame_pending'] is False and report['output_error'] is None)
    return {**report, 'heartbeat_age_seconds': age, 'healthy': healthy}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('heartbeat', type=Path)
    args = parser.parse_args()
    try:
        report = check(args.heartbeat)
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as error:
        report = {'healthy': False, 'error': str(error)}
    print(json.dumps(report, indent=2))
    return 0 if report['healthy'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
