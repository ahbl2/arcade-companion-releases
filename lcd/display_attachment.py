"""Read Linux USB enumeration metadata without opening a USB device."""

import argparse
import json
from pathlib import Path
import re

from usb_link import VID, PID

PORT = re.compile(r'[0-9]+-[0-9]+(?:\.[0-9]+)*')


def scan(root):
    devices = []
    for path in sorted(root.iterdir()):
        if not PORT.fullmatch(path.name):
            continue
        vendor = int((path / 'idVendor').read_text(), 16)
        product = int((path / 'idProduct').read_text(), 16)
        device = {
            'port': path.name, 'vid_pid': f'{vendor:04x}:{product:04x}',
            'bus': int((path / 'busnum').read_text()),
            'address': int((path / 'devnum').read_text()),
            'revision': (path / 'bcdDevice').read_text().strip(),
        }
        if (vendor, product) == (VID, PID):
            device['configuration'] = (path / 'bConfigurationValue').read_text().strip()
            device['interfaces'] = [
                {
                    'name': interface.name,
                    'class': (interface / 'bInterfaceClass').read_text().strip(),
                    'alternate_setting': (interface / 'bAlternateSetting').read_text().strip(),
                    'driver': ((interface / 'driver').readlink().name
                               if (interface / 'driver').is_symlink() else None),
                    'endpoints': [
                        {key: (endpoint / key).read_text().strip()
                         for key in ('bEndpointAddress', 'bmAttributes', 'wMaxPacketSize')}
                        for endpoint in sorted(interface.glob('ep_*'))
                    ],
                }
                for interface in sorted(root.glob(path.name + ':*'))
            ]
        devices.append(device)
    return devices


def inspect(root=Path('/sys/bus/usb/devices'), boot_path=Path('/proc/sys/kernel/random/boot_id')):
    boot = boot_path.read_text().strip()
    if not boot:
        raise ValueError('Missing boot identity')
    devices = scan(root)
    if devices != scan(root) or boot != boot_path.read_text().strip():
        raise ValueError('USB enumeration changed during inspection')
    candidates = [device['port'] for device in devices
                  if device['vid_pid'] == f'{VID:04x}:{PID:04x}']
    return {'boot_id': boot, 'devices': devices, 'ly_candidate_ports': candidates,
            'attachment': {0: 'absent', 1: 'candidate_only'}.get(len(candidates), 'ambiguous'),
            'usb_output_allowed': False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sysfs', type=Path, default=Path('/sys/bus/usb/devices'))
    args = parser.parse_args()
    try:
        report = inspect(args.sysfs)
    except (OSError, ValueError) as error:
        report = {'attachment': 'unavailable', 'usb_output_allowed': False, 'error': str(error)}
    print(json.dumps(report, indent=2))
    return 1 if report['attachment'] == 'unavailable' else 0


if __name__ == '__main__':
    raise SystemExit(main())
