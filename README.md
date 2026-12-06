# Arcade Companion release source

See [Release source and license](deployment/README.md) and
[LCD upstream credits](lcd/DEPLOYMENT.md). This release tree contains the
editable application and worker delivered in the matching update assets.
The GPL-3.0-or-later grant in the release documentation also covers the
Arcade contributions to the build and installation references here.
See [COPYING](COPYING) and the preserved notices under `upstream/`.

The application archive has 75 payload files plus `release-manifest.json`.
Use the manifest to identify the exact archive inputs. The worker is
delivered as the adjacent `worker.py` asset. The application and worker
depend on the existing compatible installation and local runtime inputs
described in [Runtime resources](deployment/runtime-resources-v1.json).

The build script in `deployment/source-reference/` uses the five public
document paths in its `PUBLIC_DOCS` constant. To rebuild in a scratch tree,
copy those documents from their archive paths to matching paths under
`deployment/public-docs/`. Run the builder's `build` command with that
scratch tree as `--source` and an output path outside it. The application's
manifest records the source revision and working-tree state. To reproduce
the delivered bytes, use the delivered manifest's values for both fields.

The installation references include the installer, service control and
provider helper used by the existing installation. The service control
reference uses the documentation address `192.0.2.1` for its site-specific
LAN value. The installed update path requires its already installed manager
with the expected digest. Use the cabinet's Settings update flow with the
matching release assets.
