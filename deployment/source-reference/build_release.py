#!/usr/bin/env python3
"""Build and verify a reproducible, source-only Arcade runtime bundle.

This artifact is a packaging fixture. It does not certify Raspberry Pi
compatibility, install dependencies, choose service paths, or deploy software.
"""
import argparse
import gzip
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile

RELEASE_NOTES = "deployment/APPLICATION_RELEASE_NOTES.txt"
REPOSITORY_FILES = (
    RELEASE_NOTES,
    "deployment/PI_STATE_ACCEPTANCE.md",
    "deployment/README.md",
    "deployment/runtime-resources-v1.json",
    "docs/MIGRATION_BASELINE.md",
    "lcd/LICENSE-TRANSPORT-GPL3.txt",
    "lcd/DEPLOYMENT.md",
    "lcd/browse_render.py",
    "lcd/build_theme_cache.py",
    "lcd/command_index.py",
    "lcd/companion_picker.py",
    "lcd/config_evidence.py",
    "lcd/content_policy.py",
    "lcd/direction_evidence.py",
    "lcd/direction_policy.py",
    "lcd/display_attachment.py",
    "lcd/validate_lcd.py",
    "lcd/PI_LCD_VALIDATION.md",
    "lcd/events.py",
    "lcd/foundation.py",
    "lcd/gameplay_render.py",
    "lcd/layout_policy.py",
    "lcd/menu_context.py",
    "lcd/monitor.py",
    "lcd/native_documents.py",
    "lcd/native_theme.py",
    "lcd/panel_geometry.json",
    "lcd/runtime_evidence.py",
    "lcd/runtime_health.py",
    "lcd/runtime_mapping.py",
    "lcd/service.py",
    "lcd/supervisor.py",
    "lcd/transport.py",
    "lcd/usb_link.py",
    "lcd/usb_output.py",
    "lcd/verified_guidance.py",
    "shared/__init__.py",
    "shared/game_identity.py",
    "shared/identity_bridge.py",
    "web/app.py",
    "web/archive_discovery.py",
    "web/archive_provider.py",
    "web/cabinet_contract.py",
    "web/catalog.py",
    "web/cheats.py",
    "web/config/document-providers-v1.json",
    "web/document_manager.py",
    "web/document_providers.py",
    "web/enrichment.py",
    "web/imported_cheats.py",
    "web/launch.py",
    "web/launch_journal.py",
    "web/launch_pilot.py",
    "web/manual_acquisition.py",
    "web/manuals.py",
    "web/maintenance_admission.py",
    "web/moves.py",
    "web/native_documents.py",
    "web/native_inventory.py",
    "web/native_launch.py",
    "web/native_library.py",
    "web/installed_gamelists.py",
    "web/installed_media_audit.py",
    "web/collect_native_evidence.py",
    "web/persistent_state.py",
    "web/provider_admin.py",
    "web/provider_replay.py",
    "web/shared_identity.py",
    "web/shared_media.py",
    "web/supplemental_maintenance.py",
    "web/static/admin.html",
    "web/static/admin.js",
    "web/static/app.js",
    "web/static/index.html",
    "web/static/style.css",
)
PUBLIC_DOCS = frozenset({
    "deployment/PI_STATE_ACCEPTANCE.md",
    "deployment/README.md",
    "docs/MIGRATION_BASELINE.md",
    "lcd/DEPLOYMENT.md",
    "lcd/PI_LCD_VALIDATION.md",
})
FORMAT = "arcade-unified-source-bundle-v1"
ARCHIVE_ROOT = "arcade-unified"
MANIFEST_PATH = f"{ARCHIVE_ROOT}/release-manifest.json"
ENTRYPOINTS = ("lcd/monitor.py", "lcd/supervisor.py", "web/app.py")
FORBIDDEN_PARTS = {
    ".git", ".state", "state", "tests", "test", "fixtures", "fixture",
    "research", "roms", "bios", "cache", "__pycache__", "dist",
}
FORBIDDEN_SUFFIXES = {".sqlite", ".sqlite3", ".db", ".rom", ".zip", ".pyc"}
REVISION_RE = re.compile(r"[0-9a-f]{7,64}|unknown")


class BundleError(ValueError):
    """The input bundle or source tree violates the release boundary."""


def _check_relative(name):
    path = PurePosixPath(name)
    if (path.is_absolute() or not path.parts or path.as_posix() != name
            or any(part in ("", ".", "..") for part in path.parts)):
        raise BundleError(f"unsafe bundle path: {name!r}")
    lowered = [part.lower() for part in path.parts]
    if any(part in FORBIDDEN_PARTS for part in lowered) or path.suffix.lower() in FORBIDDEN_SUFFIXES:
        raise BundleError(f"forbidden release data path: {name}")
    return path


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _revision(root):
    try:
        value = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        value = "unknown"
    return value if REVISION_RE.fullmatch(value) else "unknown"


def _working_tree_state(root):
    try:
        output = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=normal"],
            check=True, capture_output=True, text=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return "dirty" if output.strip() else "clean"


def payload_source(name):
    return f"deployment/public-docs/{name}" if name in PUBLIC_DOCS else name


def _payload(root):
    result = {}
    for source_name in REPOSITORY_FILES:
        target = _check_relative(payload_source(source_name))
        source = root
        for part in target.parts[:-1]:
            source = source / part
            if source.is_symlink():
                raise BundleError(f"source parent must not be a symlink: {source_name}")
        source = source / target.parts[-1]
        if source.is_symlink() or not source.is_file():
            raise BundleError(f"required regular source file missing: {source_name}")
        result[source_name] = source.read_bytes()
    return result


def _check_output_paths(root, archive_path):
    sidecar = archive_path.with_name(archive_path.name + ".sha256").resolve()
    protected = {(root / name).resolve() for name in REPOSITORY_FILES}
    protected.update((root / payload_source(name)).resolve() for name in PUBLIC_DOCS)
    if archive_path.resolve() in protected or sidecar in protected:
        raise BundleError("archive and checksum output paths must not overwrite allowlisted source files")


def _manifest(payload, revision, working_tree_state):
    files = {
        name: {"sha256": _sha256(data), "size": len(data)}
        for name, data in sorted(payload.items())
    }
    return {
        "schema": FORMAT,
        "source_revision": revision if REVISION_RE.fullmatch(revision) else "unknown",
        "working_tree_state": working_tree_state,
        "components": {
            "lcd": {"entrypoints": ["lcd/monitor.py", "lcd/supervisor.py"]},
            "web": {"entrypoints": ["web/app.py"]},
        },
        "files": files,
        "license_notices": [
            {
                "path": "lcd/LICENSE-TRANSPORT-GPL3.txt",
                "scope": "transport component notice only",
            }
        ],
        "project_license_assertion": None,
        "pi_compatibility_verified": False,
        "service_paths_configured": False,
    }


def _tar_info(name, size, mode=0o644):
    info = tarfile.TarInfo(name)
    info.size = size
    info.mode = mode
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    info.mtime = 0
    info.type = tarfile.REGTYPE
    return info


def build_bundle(source_root, archive_path, *, revision=None):
    """Build the archive and its SHA-256 sidecar; return the manifest."""
    root = Path(source_root).resolve()
    archive_path = Path(archive_path).resolve()
    _check_output_paths(root, archive_path)
    payload = _payload(root)
    manifest = _manifest(
        payload,
        revision if revision is not None else _revision(root),
        _working_tree_state(root),
    )
    manifest_bytes = (json.dumps(manifest, sort_keys=True, indent=2) + "\n").encode()
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    raw = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=9) as zipped:
        with tarfile.open(fileobj=zipped, mode="w", format=tarfile.USTAR_FORMAT) as tar:
            for name, data in sorted(payload.items()):
                tar.addfile(_tar_info(f"{ARCHIVE_ROOT}/{name}", len(data)), io.BytesIO(data))
            tar.addfile(_tar_info(MANIFEST_PATH, len(manifest_bytes)), io.BytesIO(manifest_bytes))
    archive_bytes = raw.getvalue()
    archive_path.write_bytes(archive_bytes)
    sidecar = archive_path.with_name(archive_path.name + ".sha256")
    sidecar.write_text(f"{_sha256(archive_bytes)}  {archive_path.name}\n", encoding="ascii")
    return manifest


def verify_bundle(archive_path):
    """Verify sidecar, archive safety, exact manifest membership, and payload hashes."""
    archive_path = Path(archive_path)
    archive_bytes = archive_path.read_bytes()
    expected_sidecar = f"{_sha256(archive_bytes)}  {archive_path.name}\n"
    sidecar_path = archive_path.with_name(archive_path.name + ".sha256")
    if not sidecar_path.is_file() or sidecar_path.read_text(encoding="ascii") != expected_sidecar:
        raise BundleError("archive SHA-256 sidecar is missing or invalid")
    try:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tar:
            members = tar.getmembers()
            names = [member.name for member in members]
            if len(names) != len(set(names)):
                raise BundleError("duplicate archive member")
            content = {}
            for member in members:
                name = member.name
                if not name.startswith(ARCHIVE_ROOT + "/"):
                    raise BundleError(f"unexpected archive root: {name}")
                relative = name[len(ARCHIVE_ROOT) + 1:]
                _check_relative(relative)
                if not member.isfile() or member.issym() or member.islnk():
                    raise BundleError(f"non-regular archive member: {name}")
                stream = tar.extractfile(member)
                if stream is None:
                    raise BundleError(f"unreadable archive member: {name}")
                content[relative] = stream.read()
    except (tarfile.TarError, OSError) as exc:
        raise BundleError(f"invalid tar archive: {exc}") from exc
    manifest_bytes = content.pop("release-manifest.json", None)
    if manifest_bytes is None:
        raise BundleError("release manifest is missing")
    try:
        manifest = json.loads(manifest_bytes)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BundleError("release manifest is invalid JSON") from exc
    if not isinstance(manifest, dict):
        raise BundleError("release manifest must be a JSON object")
    if manifest.get("schema") != FORMAT:
        raise BundleError("unsupported release manifest schema")
    if manifest.get("working_tree_state") not in {"clean", "dirty", "unknown"}:
        raise BundleError("release manifest working-tree state is invalid")
    if manifest.get("pi_compatibility_verified") is not False or manifest.get("service_paths_configured") is not False:
        raise BundleError("release safety claims are invalid")
    if set(manifest.get("components", {}).get("lcd", {}).get("entrypoints", ())) != set(ENTRYPOINTS[:2]):
        raise BundleError("LCD entrypoints are incomplete")
    if manifest.get("components", {}).get("web", {}).get("entrypoints") != [ENTRYPOINTS[2]]:
        raise BundleError("web entrypoint is incomplete")
    records = manifest.get("files")
    if not isinstance(records, dict) or set(records) != set(content):
        raise BundleError("archive membership does not match manifest")
    if set(records) not in (set(REPOSITORY_FILES), set(REPOSITORY_FILES) - {RELEASE_NOTES}):
        raise BundleError("archive does not match the explicit runtime allowlist")
    for name, data in content.items():
        record = records[name]
        if record != {"sha256": _sha256(data), "size": len(data)}:
            raise BundleError(f"payload checksum or size mismatch: {name}")
    for entry in ENTRYPOINTS:
        if entry not in content:
            raise BundleError(f"runtime entrypoint missing: {entry}")
    if manifest.get("project_license_assertion") is not None:
        raise BundleError("bundle must not assert a project-wide license")
    if manifest.get("license_notices") != [{
            "path": "lcd/LICENSE-TRANSPORT-GPL3.txt",
            "scope": "transport component notice only",
    }]:
        raise BundleError("transport license notice metadata is incomplete")
    if "lcd/LICENSE-TRANSPORT-GPL3.txt" not in content:
        raise BundleError("transport license notice is missing")
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build", help="build a deterministic source-only archive")
    build.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    build.add_argument("--output", type=Path, required=True)
    build.add_argument("--revision")
    verify = commands.add_parser("verify", help="verify an archive and its checksum")
    verify.add_argument("archive", type=Path)
    args = parser.parse_args(argv)
    if args.command == "build":
        manifest = build_bundle(args.source, args.output, revision=args.revision)
        print(f"built {args.output} ({len(manifest['files'])} payload files)")
    else:
        manifest = verify_bundle(args.archive)
        print(f"verified {args.archive} ({len(manifest['files'])} payload files)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
