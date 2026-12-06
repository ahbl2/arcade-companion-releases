"""Foreground single-instance supervisor for the LCD monitor."""

import argparse
import fcntl
from pathlib import Path
import signal
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent


def monitor_command(output, *, allow_usb=False, png_path=None, health_path=None,
                    usb_keepalive=None, theme_root=None, theme_cache=None,
                    all_games_art=None, trace_native=False, lcd_qr_config=None, menu_context=None,
                    trace_native_path=None):
    if output not in ('png', 'usb'):
        raise ValueError('Unsupported output')
    if output == 'usb' and not allow_usb:
        raise ValueError('--output usb requires --allow-usb')
    command = [sys.executable, str(ROOT / 'monitor.py'), '--output', output]
    if output == 'usb':
        command.append('--allow-usb')
        if usb_keepalive is not None:
            from usb_output import keepalive_interval
            command.extend(('--usb-keepalive', str(keepalive_interval(usb_keepalive))))
    for flag, path in (('--png-path', png_path), ('--health-path', health_path),
                       ('--theme-root', theme_root), ('--theme-cache', theme_cache),
                       ('--all-games-art', all_games_art), ('--lcd-qr-config', lcd_qr_config),
                       ('--menu-context', menu_context), ('--trace-native-path', trace_native_path)):
        if path is not None:
            command.extend((flag, str(Path(path).resolve())))

    if trace_native:
        command.append('--trace-native')
    return command


def run(output, *, allow_usb=False, png_path=None, health_path=None,
                    usb_keepalive=None, theme_root=None, theme_cache=None,
                    all_games_art=None, trace_native=False, lcd_qr_config=None, menu_context=None,
                    trace_native_path=None):
    command = monitor_command(output, allow_usb=allow_usb, png_path=png_path, health_path=health_path,
                              usb_keepalive=usb_keepalive, theme_root=theme_root, theme_cache=theme_cache,
                              all_games_art=all_games_art, trace_native=trace_native, lcd_qr_config=lcd_qr_config,
                              menu_context=menu_context, trace_native_path=trace_native_path)
    with (ROOT / 'supervisor.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 1
        stopped = False

        def stop(_signum, _frame):
            nonlocal stopped
            stopped = True

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        delay = 1
        while not stopped:
            start = time.monotonic()
            try:
                child = subprocess.Popen(command, cwd=ROOT)
            except OSError as error:
                reason = f'Monitor could not start: {error}'
            else:
                while child.poll() is None and not stopped:
                    time.sleep(.2)
                if stopped:
                    if child.poll() is None:
                        child.terminate()
                        try:
                            child.wait(timeout=7 if output == 'usb' else 5)
                        except subprocess.TimeoutExpired:
                            child.kill()
                            child.wait()
                    break
                reason = f'Monitor exited with status {child.returncode}'
                if time.monotonic() - start > 60:
                    delay = 1
            if stopped:
                break
            print(f'{reason}; retrying in {delay}s', file=sys.stderr, flush=True)
            deadline = time.monotonic() + delay
            while not stopped and time.monotonic() < deadline:
                time.sleep(min(.2, max(0, deadline - time.monotonic())))
            delay = min(30, delay * 2)
        return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', choices=('png', 'usb'), default='png')
    parser.add_argument('--allow-usb', action='store_true')
    from usb_output import keepalive_interval
    parser.add_argument('--usb-keepalive', type=keepalive_interval, metavar='SECONDS')
    parser.add_argument('--theme-root', type=Path, help='Installed Recalbox theme directory for native system artwork')
    parser.add_argument('--theme-cache', type=Path, help='Staged Recalbox-next raster cache directory')
    parser.add_argument('--all-games-art', type=Path, help='All Games raster beneath the LCD media directory')
    parser.add_argument('--lcd-qr-config', type=Path, help='Locally generated QR asset and display settings')
    parser.add_argument('--menu-context', type=Path)
    parser.add_argument('--trace-native-path', type=Path, help='Keep the latest 128 native transitions in a private file')
    parser.add_argument('--trace-native', action='store_true', help='Stream native transitions on stderr')
    parser.add_argument('--png-path', type=Path)
    parser.add_argument('--health-path', type=Path)
    args = parser.parse_args()
    if args.output == 'usb' and not args.allow_usb:
        parser.error('--output usb requires --allow-usb')
    png_path = args.png_path or ROOT / 'previews/current.png'
    lock_path = (ROOT / 'supervisor.lock').resolve()
    if png_path.resolve() == lock_path:
        parser.error('PNG path must be separate from supervisor lock')
    if args.health_path is not None and args.health_path.resolve() in (
            png_path.resolve(), lock_path):
        parser.error('Heartbeat path must be separate from PNG and supervisor lock')
    if args.lcd_qr_config is not None:
        output_paths = (png_path.resolve(), lock_path)
        if args.health_path is not None:
            output_paths += (args.health_path.resolve(),)
        if args.lcd_qr_config.resolve() in output_paths:
            parser.error('LCD QR configuration must be separate from runtime outputs')
    return run(args.output, allow_usb=args.allow_usb, png_path=args.png_path, health_path=args.health_path,
               usb_keepalive=args.usb_keepalive, theme_root=args.theme_root, theme_cache=args.theme_cache,
               all_games_art=args.all_games_art, trace_native=args.trace_native, lcd_qr_config=args.lcd_qr_config,
               menu_context=args.menu_context, trace_native_path=args.trace_native_path)


if __name__ == '__main__':
    raise SystemExit(main())
