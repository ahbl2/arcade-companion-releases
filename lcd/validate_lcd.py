"""Query one scoped LY panel and optionally send one static validation frame."""

import argparse
import sys

from PIL import Image, ImageDraw, ImageFont

from transport import LY, WIRE_SIZE
from usb_link import USBLink, check_descriptors

def validation_pattern():
    width, height = WIRE_SIZE
    image = Image.new('RGB', WIRE_SIZE, 'black')
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, width - 1, height - 1), outline='white', width=8)
    font = ImageFont.load_default(size=42)
    draw.text((30, 24), 'TOP LEFT', font=font, fill='white')
    draw.text((width - 30, height - 24), 'BOTTOM RIGHT', anchor='rs', font=font, fill='white')
    draw.text((width // 2, 110), 'Arcade LCD   1920 x 440', anchor='mt', font=font, fill='white')
    for x, color in zip((240, 720, 1200), ('red', 'lime', 'blue')):
        draw.rectangle((x, 190, x + 479, 310), fill=color)
    return image


def validate(link, image=None):
    panel = LY(link, size=WIRE_SIZE)
    try:
        pm, sub = panel.open()
        print(f'LY model matched: PM={pm} SUB={sub}', flush=True)
        if image is not None:
            panel.send(image)
    finally:
        panel.close()
    if image is not None:
        print(f'One {WIRE_SIZE[0]}x{WIRE_SIZE[1]} frame sent; nonempty response received.')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--allow-usb', action='store_true', help='authorize the LY model query')
    parser.add_argument('--one-frame', action='store_true', help='send one frame after an exact model match')
    args = parser.parse_args(argv)
    if not args.allow_usb:
        parser.error('--allow-usb is required')
    try:
        image = validation_pattern() if args.one_frame else None
        validate(USBLink(enabled=True, check_descriptors=check_descriptors), image)
    except (ImportError, OSError, ValueError) as error:
        print(f'LCD validation stopped: {error}', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
