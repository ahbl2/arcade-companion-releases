# Arcade Companion source release

Arcade Companion runs the LCD and browser services on a Recalbox cabinet.
The services are supervised independently. The LCD continues when the web
service is unavailable. Recalbox owns the library, media and saved settings.
RetroArch and its cores own gameplay, input and cheat activation.

This source archive requires an existing compatible installation and local
runtime inputs. See [Runtime resources](runtime-resources-v1.json) for the
file and dependency contract and [Release notes](APPLICATION_RELEASE_NOTES.txt)
for user-visible changes.

Use Application Updates in the cabinet's existing Settings page for signed
updates and coordinated rollback. Leave the cabinet at the menu, in the video
screensaver, or asleep during maintenance. After an update, check the library
and LCD before confirming the trial.

Use Settings only on a trusted private LAN. The single admin password defaults
to `admin` and prevents accidental entry. HTTP offers no confidentiality or
strong authentication. Keep the cabinet off the public internet.

## Release source

Download `release.tar.gz` for the editable application source, browser UI,
runtime configuration and documentation. The matching `worker.py` release
asset is the editable update worker source. Use both files from the same
release. See [LY transport and USB credits](../lcd/DEPLOYMENT.md#ly-transport-and-usb-credits)
and the bundled [GNU GPL version 3 text](../lcd/LICENSE-TRANSPORT-GPL3.txt).

## License

Arcade Companion's copyright holders license their contributions to the
shipped LCD and web applications, shared modules, update worker, and accompanying
release documentation and configuration under the GNU General Public License,
version 3 or (at your option) any later version (GPL-3.0-or-later).
The combined LCD application is distributed under those terms. Existing
upstream copyrights, notices and license terms continue to apply. See the
[bundled license text](../lcd/LICENSE-TRANSPORT-GPL3.txt).

The matching release source tag includes the two editable payloads, upstream
notices and build and installation source notes. Recalbox, its native assets
and game content, system packages, fonts and cabinet data are separate inputs.
