"""Mirror logical previews to the scoped LY panel outside the event loop."""

from threading import Condition, Event, Thread
from time import monotonic

from PIL import Image, ImageChops

from transport import LY, PNG, SIZE, WIRE_SIZE
from usb_link import USBLink, check_descriptors


def wire_frame(frame):
    if frame.size != SIZE:
        raise ValueError('wrong logical dimensions')
    canvas = Image.new('RGB', WIRE_SIZE)
    canvas.paste(frame, (0, (WIRE_SIZE[1] - SIZE[1]) // 2))
    return canvas


def keepalive_interval(value):
    seconds = float(value)
    if not 0.5 <= seconds <= 2:
        raise ValueError("USB keepalive interval must be between 0.5 and 2 seconds")
    return seconds


def open_panel():
    return LY(USBLink(enabled=True, check_descriptors=check_descriptors), size=WIRE_SIZE, reuse_packets=True)


class USBOutput(PNG):
    """Publish PNG synchronously and coalesce USB work to one latest frame."""

    def __init__(self, path, *, panel_factory=open_panel, probe_seconds=5,
                 retry_seconds=1, keepalive_seconds=1):
        super().__init__(path)
        self._panel_factory = panel_factory
        self._probe_seconds = probe_seconds
        self._retry_seconds = retry_seconds
        self._keepalive_seconds = keepalive_interval(keepalive_seconds)
        self._condition = Condition()
        self._stop = Event()
        self._worker = None
        self._latest = None
        self._revision = 0
        self._delivered = 0
        self._connected = False
        self._error = None

    def open(self):
        super().open()
        if self._worker is None:
            self._worker = Thread(target=self._run, name='arcade-lcd-usb', daemon=True)
            self._worker.start()

    def send(self, frame):
        super().send(frame)
        # Service publishes finished images and replaces them on page changes.
        with self._condition:
            self._latest = frame
            self._revision += 1
            self._condition.notify()

    def usb_health(self):
        with self._condition:
            return {'connected': self._connected,
                    'frame_pending': self._revision != self._delivered,
                    'error': self._error}

    def close(self):
        with self._condition:
            self._stop.set()
            self._condition.notify()
        if self._worker is not None:
            self._worker.join(timeout=3)
            if self._worker.is_alive():
                raise OSError('USB worker did not shut down within 3 seconds')

    def _run(self):
        delay = self._retry_seconds
        while not self._stop.is_set():
            with self._condition:
                self._condition.wait_for(lambda: self._latest is not None or self._stop.is_set())
            if self._stop.is_set():
                return
            panel = None
            try:
                panel = self._panel_factory()
                panel.open()
                self._deliver(panel)
            except (ImportError, OSError, ValueError) as error:
                with self._condition:
                    if self._delivered:
                        delay = self._retry_seconds
                    self._connected = False
                    self._delivered = 0
                    self._error = str(error)
            finally:
                if panel is not None:
                    try:
                        panel.close()
                    except OSError as error:
                        with self._condition:
                            self._error = self._error or str(error)
                with self._condition:
                    self._connected = False
            self._stop.wait(delay)
            delay = min(30, delay * 2)

    def _deliver(self, panel):
        canvas = None
        revision = 0
        resend_at = monotonic()
        probe_at = resend_at + self._probe_seconds
        while not self._stop.is_set():
            with self._condition:
                self._condition.wait_for(
                    lambda: self._revision != revision or self._stop.is_set(),
                    timeout=max(0, min(probe_at, resend_at) - monotonic()))
            if self._stop.is_set():
                return
            if monotonic() >= probe_at:
                if not panel.present():
                    raise OSError('USB display disconnected')
                probe_at = monotonic() + self._probe_seconds
            # Sample after open/probe, which can block while previews change.
            with self._condition:
                frame = self._latest
                next_revision = self._revision
            changed = False
            if next_revision != revision:
                candidate = wire_frame(frame)
                changed = canvas is None or ImageChops.difference(canvas, candidate).getbbox() is not None
                if changed:
                    canvas = candidate
            if changed or monotonic() >= resend_at:
                panel.send(canvas, stopping=self._stop.is_set, write_timeout=1000)
                resend_at = monotonic() + self._keepalive_seconds
            revision = next_revision
            with self._condition:
                self._delivered = revision
                self._connected = True
                self._error = None
