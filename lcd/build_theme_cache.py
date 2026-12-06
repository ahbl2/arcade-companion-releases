"""Build a staging cache from a local, owner-supplied Recalbox-next snapshot."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys

from native_theme import ASSETS, HARDWARE, LOGOS, MARQUEE_SIZE, PNG_LIMIT, SVG_LIMIT, local_file, static_svg, svg_bytes


def render():
    # The short-lived offline worker owns the native handles. The staged
    # runtime never loads these libraries.
    from ctypes import CDLL, CFUNCTYPE, Structure, byref, c_char_p, c_double
    from ctypes import c_int, c_size_t, c_uint, c_void_p, string_at

    class Viewport(Structure):
        _fields_ = [(name, c_double) for name in ('x', 'y', 'width', 'height')]

    def bind(library, name, result, *arguments):
        function = getattr(library, name)
        function.restype = result
        function.argtypes = arguments
        return function

    raw = static_svg(sys.stdin.buffer.read(SVG_LIMIT + 1))
    if not raw or len(raw) > SVG_LIMIT:
        raise ValueError('Unsupported SVG')
    rsvg = CDLL('librsvg-2.so.2')
    cairo = CDLL('libcairo.so.2')
    new_svg = bind(rsvg, 'rsvg_handle_new_from_data', c_void_p, c_char_p, c_size_t, c_void_p)
    draw_svg = bind(rsvg, 'rsvg_handle_render_document', c_int,
                    c_void_p, c_void_p, c_void_p, c_void_p)
    new_surface = bind(cairo, 'cairo_image_surface_create', c_void_p, c_int, c_int, c_int)
    new_context = bind(cairo, 'cairo_create', c_void_p, c_void_p)
    png_callback = CFUNCTYPE(c_int, c_void_p, c_void_p, c_uint)
    write_png = bind(cairo, 'cairo_surface_write_to_png_stream', c_int,
                     c_void_p, png_callback, c_void_p)

    @png_callback
    def write(_closure, data, length):
        try:
            sys.stdout.buffer.write(string_at(data, length))
            return 0
        except OSError:
            return 11  # CAIRO_STATUS_WRITE_ERROR

    handle = new_svg(raw, len(raw), None)
    surface = new_surface(0, *MARQUEE_SIZE)  # CAIRO_FORMAT_ARGB32
    viewport = Viewport(0, 0, *MARQUEE_SIZE)
    if not handle or not draw_svg(handle, new_context(surface), byref(viewport), None):
        raise ValueError('librsvg could not render asset')
    if write_png(surface, write, None) != 0:
        raise ValueError('Cairo could not encode the rendered asset')


def build(root, output):
    if root.name != 'recalbox-next' or not (root / 'theme.xml').is_file():
        raise ValueError('Expected a local recalbox-next theme root')
    if output.resolve().is_relative_to(root.resolve()):
        raise ValueError('Choose an output directory outside the theme snapshot')
    output.mkdir()
    entries = {}
    png_by_source = {}
    rejected = 0
    hardware = re.compile(r'[a-zA-Z0-9_-]+-(?:' + '|'.join(HARDWARE) + r')\.svg')
    logo = re.compile(r'[a-zA-Z0-9_-]+\.svg')
    for directory, names in ((ASSETS, hardware), (LOGOS, logo)):
        for path in sorted((root / directory).glob('*.svg')):
            if not names.fullmatch(path.name):
                continue
            relative = directory / path.name
            try:
                raw = svg_bytes(local_file(root, relative))
                if not raw:
                    raise ValueError('unsupported SVG')
                source_hash = sha256(raw).hexdigest()
                if source_hash not in png_by_source:
                    result = subprocess.run(
                        [sys.executable, '-B', __file__, '--render-stdin'],
                        input=raw, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        timeout=5, check=True)
                    png = result.stdout
                    if not png.startswith(b'\x89PNG\r\n\x1a\n') or len(png) > PNG_LIMIT:
                        raise ValueError('renderer did not return a bounded PNG')
                    (output / f'{source_hash}.png').write_bytes(png)
                    png_by_source[source_hash] = sha256(png).hexdigest()
                entries[relative.as_posix()] = {
                    'source_sha256': source_hash, 'png_sha256': png_by_source[source_hash],
                }
            except subprocess.CalledProcessError as error:
                rejected += 1
                detail = error.stderr.decode(errors='replace').strip().splitlines()
                print(f'{relative}: {detail[-1] if detail else error}', file=sys.stderr)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
                rejected += 1
                print(f'{relative}: {error}', file=sys.stderr)
    if not entries:
        raise ValueError('No SVG assets rendered')
    (output / 'manifest.json').write_text(json.dumps({
        'version': 1, 'theme': 'recalbox-next', 'assets': entries,
    }, indent=2) + '\n')
    print(f'Cached {len(entries)} assets ({rejected} skipped)')


def main():
    if sys.argv[1:] == ['--render-stdin']:
        render()
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('theme', type=Path)
    parser.add_argument('output', type=Path, help='New cache directory, outside the source theme')
    args = parser.parse_args()
    try:
        build(args.theme, args.output)
    except (OSError, ValueError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
