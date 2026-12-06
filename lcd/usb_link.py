# LY endpoint adaptation notice (Arcade Control Assistant, 2026-11-30).
# Credits: haven80 and contributors, sukualam and contributors, and Lexonight1
# and the TRCC Linux contributors. The upstream endpoint implementations are
# distributed under GNU GPL version 3 or later. See DEPLOYMENT.md for pinned
# source and LICENSE-TRANSPORT-GPL3.txt for the GNU GPL version 3 text.
# Arcade uses PyUSB, requires one unambiguous alternate-zero bulk pair and
# explicit opt-in, and adds native backend discovery and descriptor checks.
"""Trofeo LY bulk link using PyUSB/libusb, no OS installation.
Endpoint discovery follows trofeo-lcd-rs f9d40ca and TRCC Linux 6e25803.
No reset, configuration change or kernel-driver detach in this implementation.
"""
from pathlib import Path
VID, PID = 0x0416, 0x5408

def native_backend(get_backend):
    for path in ("/usr/lib/libusb-1.0.so.0", "/lib/libusb-1.0.so.0"):
        if Path(path).is_file():
            backend = get_backend(find_library=lambda name: path)
            if backend is not None:
                return backend
    backend = get_backend()
    if backend is None:
        raise OSError("Native libusb backend unavailable")
    return backend

def check_descriptors(device, config):
    if (device.bcdDevice, device.bcdUSB, device.bNumConfigurations) != (0x0115, 0x0210, 1):
        raise ValueError('USB device revision or configuration count differs from the scoped panel')
    interfaces = list(config)
    if (config.bConfigurationValue, len(interfaces)) != (1, 1):
        raise ValueError('Expected active configuration 1 with one interface and alternate')
    interface = interfaces[0]
    if (interface.bInterfaceNumber, interface.bAlternateSetting, interface.bInterfaceClass,
            interface.bInterfaceSubClass, interface.bInterfaceProtocol) != (0, 0, 0xff, 0, 0):
        raise ValueError('USB interface differs from the scoped panel')
    endpoints = sorted((ep.bEndpointAddress, ep.bmAttributes & 3, ep.wMaxPacketSize)
                       for ep in interface)
    if endpoints != [(0x09, 2, 512), (0x81, 2, 512)]:
        raise ValueError('USB endpoints differ from the scoped panel')


def bulk_pair(config):
    pairs = []
    for interface in config:
        if interface.bAlternateSetting != 0:
            continue
        bulk = [e.bEndpointAddress for e in interface if e.bmAttributes & 3 == 2]
        ins = [e for e in bulk if e & 128]
        outs = [e for e in bulk if not e & 128 and e]
        if len(ins) == len(outs) == 1:
            pairs.append((interface.bInterfaceNumber, ins[0], outs[0]))
    if len(pairs) != 1:
        raise OSError('Expected exactly one unambiguous bulk endpoint pair')
    return pairs[0]

class USBLink:
    def __init__(self, *, enabled=False, core=None, util=None, backend=None,
                 check_descriptors=None):
        self.enabled = enabled
        self.check_descriptors = check_descriptors
        if core is None or util is None:
            import usb.core
            import usb.util
            import usb.backend.libusb1
            core, util = usb.core, usb.util
            if backend is None:
                backend = native_backend(usb.backend.libusb1.get_backend)
        self.core, self.util = core, util
        self.backend = backend
        self.device = None
        self.claimed = False
    def discover(self):
        options = dict(find_all=True, idVendor=VID, idProduct=PID)
        if self.backend is not None: options["backend"] = self.backend
        return list(self.core.find(**options))
    def open(self):
        if not self.enabled:
            raise PermissionError('Explicit LCD output opt-in required')
        self.close()
        devices = self.discover()
        if len(devices) != 1:
            raise OSError('Expected exactly one candidate Thermalright LCD')
        self.device = devices[0]
        try:
            config = self.device.get_active_configuration()
            if self.check_descriptors is not None:
                self.check_descriptors(self.device, config)
            self.interface, self.ep_in, self.ep_out = bulk_pair(config)
            if self.check_descriptors is not None and self.device.is_kernel_driver_active(self.interface):
                raise OSError('LCD interface already has a kernel driver')
            self.util.claim_interface(self.device, self.interface)
            self.claimed = True
        except Exception:
            self.close()
            raise
    def present(self):
        if not self.claimed or self.device is None:return False
        identity=(self.device.bus,self.device.address)
        devices=self.discover()
        return len(devices)==1 and (devices[0].bus,devices[0].address)==identity
    def close(self):
        device, claimed = self.device, self.claimed
        self.device, self.claimed = None, False
        if device is not None:
            try:
                if claimed:
                    self.util.release_interface(device, self.interface)
            finally:
                self.util.dispose_resources(device)
    def write(self, data, timeout):
        if not self.claimed:
            raise OSError('LCD is not open')
        if self.device.write(self.ep_out, data, timeout=timeout) != len(data):
            raise OSError('Incomplete USB write')
    def read(self, size, timeout):
        if not self.claimed:
            raise OSError('LCD is not open')
        return bytes(self.device.read(self.ep_in, size, timeout=timeout))

if __name__ == '__main__':
    print('Matching LCD candidates:', len(USBLink().discover()))
