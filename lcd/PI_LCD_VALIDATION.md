# LCD hardware and transport

The optional USB path checks the Trofeo LY panel and descriptors before use.
It is scoped to a 1920 × 400 display with a 1920 × 440 wire canvas and uses
PyUSB and libusb. Installation and physical output require cabinet-specific
acceptance.

Transport provenance includes trofeo-lcd-rs at
`f9d40ca9623cfea54cb45eabdce229654c398670` and thermalright-trcc-linux at
`6e2580322355344c68558ed17632de2ff4e72c40`. The included
[GPL notice](LICENSE-TRANSPORT-GPL3.txt) covers the transport module.
