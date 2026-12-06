# LCD runtime

The supervisor runs the LCD monitor independently of the web application.
PNG is the default output. USB output requires explicit opt-in on supported
hardware and retains a PNG mirror. The monitor uses native frontend events
and local resources to render the current view. See
[Runtime resources](../deployment/runtime-resources-v1.json) for dependencies
and optional inputs.

## LY transport and USB credits

The LY implementation in `transport.py` and endpoint discovery in
`usb_link.py` draw on the following GPL upstreams.

- haven80 and the trofeo-lcd-rs contributors. The pinned implementation is
  [src/lib.rs](https://github.com/haven80/trofeo-lcd-rs/blob/f9d40ca9623cfea54cb45eabdce229654c398670/src/lib.rs).
  Its [upstream notice](https://github.com/haven80/trofeo-lcd-rs/blob/f9d40ca9623cfea54cb45eabdce229654c398670/NOTICE.md)
  credits [sukualam/trofeo-lcd](https://github.com/sukualam/trofeo-lcd)
  and the TRCC Linux protocol research by Lexonight1.
- Lexonight1 and the TRCC Linux contributors. The pinned source includes
  [LY framing and handshake](https://github.com/Lexonight1/thermalright-trcc-linux/blob/6e2580322355344c68558ed17632de2ff4e72c40/src/trcc/adapters/device/ly_lcd.py)
  and [PyUSB endpoint discovery](https://github.com/Lexonight1/thermalright-trcc-linux/blob/6e2580322355344c68558ed17632de2ff4e72c40/src/trcc/adapters/device/transport.py).

The [Rust package manifest](https://github.com/haven80/trofeo-lcd-rs/blob/f9d40ca9623cfea54cb45eabdce229654c398670/Cargo.toml)
and [TRCC package manifest](https://github.com/Lexonight1/thermalright-trcc-linux/blob/6e2580322355344c68558ed17632de2ff4e72c40/pyproject.toml)
declare GPL-3.0-or-later. The [GNU GPL version 3 text](LICENSE-TRANSPORT-GPL3.txt)
accompanies the source. The upstream GPL terms, including the no-warranty
provisions, apply to upstream material.

Arcade Control Assistant began the Python adaptation on 2026-11-30. It
uses an LY-only handshake and packetizer, Pillow JPEG encoding, and a
separate PNG preview. The PyUSB link requires a unique alternate-zero bulk
pair and explicit output opt-in. Arcade added panel descriptor checks,
native libusb discovery, cancellation and frame reuse.
