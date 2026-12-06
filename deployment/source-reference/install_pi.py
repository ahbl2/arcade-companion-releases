#!/usr/bin/env python3
"""Inventory verified staged inputs and publish a stopped Phase 6.5 release."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import stat
import sys
import tarfile
import tempfile

from build_release import verify_bundle
import pi_service as service

MANAGER = Path(__file__).with_name('pi_service.py')
RESOURCES = 'deployment/runtime-resources-v1.json'
RUNTIME_907_SHA = 'b2116dd9d25cbf915882a97d073cfdc5cb572c1d9cd19e5e1141b416277e7d93'


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def pin(records, name, path):
    path = path.resolve(strict=True)
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError(f'Expected a regular staged input: {path}')
    records[name] = {'sha256': digest(path), 'size': path.stat().st_size}
    return path


def tree(path, destination, ancestors=()):
    path = path.resolve(strict=True)
    if path in ancestors:
        raise ValueError(f'Symlink cycle in staged inputs: {path}')
    if path.is_dir():
        for child in sorted(path.iterdir()):
            if child.name == '__pycache__' or child.suffix in ('.pyc', '.pyo'):
                continue
            yield from tree(child, destination / child.name, (*ancestors, path))
    else:
        yield destination.as_posix(), path


def inputs(args, resources):
    yield 'arcade-unified/lcd/controls.sqlite', args.catalog
    yield 'lcd-qr.json', args.qr
    for path, name in ((args.media, 'arcade-unified/lcd/media'),
                       (args.theme_cache, 'theme-cache'), (args.pyusb, 'pyusb')):
        if not path.is_dir():
            raise ValueError(f'Missing verified directory: {path}')
        yield from tree(path, PurePosixPath(name))
    evidence = next(item for item in resources['external_runtime_resources']
                    if item['id'] == 'lcd-pinned-mapping-and-direction-evidence')
    for name in evidence['paths']:
        path = args.evidence / PurePosixPath(name).name
        if path.exists():
            yield f'arcade-unified/{name}', path


def prepare(args, destination=None):
    with tempfile.TemporaryDirectory(prefix='arcade-verify-',
                                     dir=getattr(args, 'private_scratch', None)) as scratch:
        archive = Path(scratch) / args.source.name
        shutil.copyfile(args.source, archive)
        sidecar = args.source.with_name(args.source.name + '.sha256')
        shutil.copyfile(sidecar, archive.with_name(sidecar.name))
        if digest(archive) != args.source_sha256:
            raise ValueError('Source archive differs from independently supplied SHA-256')
        manifest = verify_bundle(archive)
        with tarfile.open(archive, 'r:gz') as tar:
            resources = json.load(tar.extractfile('arcade-unified/' + RESOURCES))
            if resources['schema'] != 'arcade-unified-runtime-resources-v1':
                raise ValueError('Unexpected source runtime resource schema')
            records = {f'arcade-unified/{name}': record for name, record in manifest['files'].items()}
            for member in tar:
                if destination is not None:
                    out = destination / member.name
                    out.parent.mkdir(parents=True, exist_ok=True)
                    with out.open('xb') as output:
                        shutil.copyfileobj(tar.extractfile(member), output)
                    if member.name in records and digest(out) != records[member.name]['sha256']:
                        raise ValueError(f'Copied source checksum mismatch: {member.name}')
                if member.name == 'arcade-unified/release-manifest.json':
                    data = tar.extractfile(member).read()
                    records[member.name] = {'sha256': hashlib.sha256(data).hexdigest(), 'size': len(data)}
        expected = [f'arcade-unified/{name}'
                    for item in resources['external_runtime_resources']
                    if item['id'] == 'lcd-pinned-mapping-and-direction-evidence'
                    for name in item['paths']]
        staged = {'pi_service.py': MANAGER}
        for name, path in inputs(args, resources):
            if name in records or name in staged:
                raise ValueError(f'Duplicate runtime input: {name}')
            staged[name] = path
        for name, path in staged.items():
            resolved = pin(records, name, path)
            if destination is not None:
                out = destination / name
                out.parent.mkdir(parents=True, exist_ok=True)
                with out.open('xb') as output, resolved.open('rb') as input_stream:
                    shutil.copyfileobj(input_stream, output)
                if digest(out) != records[name]['sha256']:
                    raise ValueError(f'Copied runtime checksum mismatch: {name}')
        if len({name.casefold() for name in records}) != len(records):
            raise ValueError('Case-insensitive exFAT file collision')
        for name in ('pyusb/usb/__init__.py', 'pyusb/usb/core.py',
                     'pyusb/usb/backend/libusb1.py', 'pyusb/LICENSE-PYUSB.txt',
                     'theme-cache/manifest.json'):
            if name not in records:
                raise ValueError(f'Missing staged dependency: {name}')
        if not any(name.startswith('arcade-unified/lcd/media/') for name in records):
            raise ValueError('Missing staged LCD media files')
        return {
            'schema': 'arcade-phase65-runtime-files-v1',
            'source_revision': manifest['source_revision'],
            'source_working_tree_state': manifest['working_tree_state'],
            'source_archive_sha256': args.source_sha256,
            'missing_conditional_lcd_evidence': sorted(set(expected) - records.keys()),
            'files': records,
        }


def validate_payload(destination):
    import PIL.ImageFont
    PIL.ImageFont.load_default(size=12)
    qr = json.loads((destination / 'lcd-qr.json').read_text())
    for name, value in {'url': f'http://{service.IP}:{service.PORT}', 'visibility': 'always',
                        'position': 'auto', 'size': 'extra-small', 'show_url': True}.items():
        if qr.get(name) != value:
            raise ValueError(f'Unexpected LCD QR setting: {name}')
    rows = qr.get('modules')
    if (not isinstance(rows, list) or len(rows) not in range(21, 62, 4)
            or any(not isinstance(row, str) or len(row) != len(rows) or set(row) - {'0', '1'}
                   for row in rows)):
        raise ValueError('Invalid LCD QR modules')
    database = destination / 'arcade-unified/lcd/controls.sqlite'
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as connection:
        if connection.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
            raise ValueError('Staged controls snapshot failed quick_check')
        connection.execute('SELECT path, system, title, players, metadata FROM game WHERE active=1 LIMIT 0')
        connection.execute('SELECT * FROM descriptor_capture LIMIT 0')


def install(args):
    if not service.ID.fullmatch(args.release):
        raise ValueError('Release ID must use lowercase ASCII letters, digits and hyphens')
    if not args.runtime_sha256:
        raise ValueError('Supply the SHA-256 of the reviewed runtime inventory')
    if any(Path(str(args.catalog) + suffix).exists() for suffix in ('-journal', '-wal', '-shm')):
        raise ValueError('Use a completed, sidecar-free staged SQLite backup')
    with service.control_lock():
        service.require_mount(service.ROOT.parent)
        service.require_mount(service.STATE)
        if not (service.STATE / 'catalog.key').is_file() or not (service.STATE / 'trusted-share-v1').is_file():
            raise ValueError('Existing initialized Phase 6.4 web state is required')
        releases = service.ROOT / 'releases'
        for path in (service.ROOT, releases):
            path.mkdir(exist_ok=True)
            service.require_mount(path)
        destination = releases / args.release
        if os.path.lexists(destination):
            raise ValueError('Release already exists; choose an unused ID')
        installed_manager = service.ROOT / MANAGER.name
        if os.path.lexists(installed_manager) and (installed_manager.is_symlink()
                                                   or digest(installed_manager) != digest(MANAGER)):
            raise ValueError('Installed manager differs; use a separately reviewed manager upgrade')
        candidate = Path(tempfile.mkdtemp(prefix='.stage-', dir=releases))
        try:
            inventory = encode(prepare(args, candidate))
            if hashlib.sha256(inventory).hexdigest() != args.runtime_sha256:
                raise ValueError('Staged files differ from reviewed runtime inventory')
            validate_payload(candidate)
            service.atomic(candidate / 'runtime-files.json', inventory)
            if not installed_manager.exists():
                service.atomic(installed_manager, (candidate / MANAGER.name).read_bytes())
            os.sync()
            candidate.rename(destination)
            service.sync_dir(releases)
        finally:
            if candidate.exists():
                shutil.rmtree(candidate)
    print(f'Staged {destination}. Select a release explicitly.')

SOURCE_921 = '961a7a96a29509650443e36ea300bc688f9e95f9eabe6e991e2078da698a7442'
SOURCE_907 = '758d992d10b9f1439c59913eb2456b6a8e3363c35a7cc09075e048ad3449b313'
SOURCE_921_REV = '3448183b6d0eec31660d6faae4aba42467011684'


def upgrade_inputs(args, prior, legacy=True):
    inventory_path = prior / 'runtime-files.json'
    if service.file_sha(inventory_path) != args.prior_runtime_sha256:
        raise ValueError('Prior runtime inventory differs from its independently recorded digest')
    inventory = json.loads(inventory_path.read_text())
    if (inventory['schema'] != 'arcade-phase65-runtime-files-v1'
            or (legacy and (inventory['source_working_tree_state'] != 'clean'
                            or inventory['source_archive_sha256'] != SOURCE_907
                            or inventory['files']['pi_service.py']['sha256'] != service.OLD_MANAGER_SHA))):
        raise ValueError('Prior inventory does not identify the approved persistent release')
    service.verify_membership(prior, inventory['files'])
    service.verify_runtime_files(prior, inventory['files'])
    lcd = prior / 'arcade-unified/lcd'
    args.catalog, args.evidence, args.media = lcd / 'controls.sqlite', lcd / 'evidence', lcd / 'media'
    args.qr, args.theme_cache, args.pyusb = prior / 'lcd-qr.json', prior / 'theme-cache', prior / 'pyusb'
    if any(args.catalog.with_name(args.catalog.name + suffix).exists()
           for suffix in ('-journal', '-wal', '-shm')):
        raise ValueError('Prior catalog must be a sidecar-free snapshot')
    return inventory['files']


def upgrade_907(args):
    if args.source_sha256 != SOURCE_921:
        raise ValueError('Expected the exact clean 921 archive digest')
    upgrade(args, '921', mode='legacy')


def upgrade(args, target, *, mode, quiet=None):
    legacy = mode == 'legacy'
    quiet = service.confirm_quiet if quiet is None else quiet
    if not service.ID.fullmatch(target) or target == '907':
        raise ValueError('Choose a new release ID')
    with service.control_lock():
        service.upgrade_boot_contract()
        service.require_mount(service.STATE)
        for name in ('catalog.key', 'trusted-share-v1'):
            service.file_sha(service.STATE / name)
        installed = service.ROOT / MANAGER.name
        record = service.read_upgrade()
        service.file_sha(service.ROOT / 'selected.json')
        prior_selection = service.selection()
        prior_id = prior_selection[0]
        prior_manager = service.file_sha(installed)
        from_907 = prior_id == '907'
        if from_907:
            if not legacy and args.prior_runtime_sha256 != RUNTIME_907_SHA:
                raise ValueError('Expected the owner-recorded 907 runtime inventory SHA-256')
            if record or prior_manager != service.OLD_MANAGER_SHA:
                raise ValueError('Expected the exact 907 service manager and no existing trial')
        elif (legacy or not record or record['phase'] != 'committed'
              or prior_selection != service.upgrade_selection(record)
              or prior_manager != digest(MANAGER) or prior_manager != record['new_manager']):
            raise ValueError('Expected a confirmed release running this exact manager')
        if target in prior_selection:
            raise ValueError('Release ID is already selected or reserved for rollback')
        if not legacy:
            receipt = service.read_update()
            if mode == 'apply' and (not receipt or receipt['phase'] != 'staged'
                                    or (receipt['current'], receipt['target']) != (prior_id, target)):
                raise ValueError('Stage this exact release in the current boot before activating it')
            quiet('stage' if mode == 'stage' else 'verify', target)
        prior = service.release_path(prior_id)
        prior_files = upgrade_inputs(args, prior, from_907)
        if prior_files[MANAGER.name]['sha256'] != prior_manager:
            raise ValueError('Prior release and installed manager differ')
        releases = prior.parent
        destination = releases / target
        if getattr(args, 'private_scratch', None) is not None:
            block = os.statvfs(releases).f_frsize
            prior_allocation = sum(((entry['size'] + block - 1) // block) * block
                                   for entry in prior_files.values())
            service.require_update_capacity(
                releases, prior_allocation + args.expanded_limit, 64 * 1024 * 1024)
        with tempfile.TemporaryDirectory(prefix='.stage-', dir=releases) as directory:
            candidate = Path(directory) / target
            candidate.mkdir()
            inventory = prepare(args, candidate)
            if legacy and (inventory['source_revision'] != SOURCE_921_REV
                           or inventory['source_working_tree_state'] != 'clean'):
                raise ValueError('Expected clean revision 3448183')
            with (candidate / 'arcade-unified/release-manifest.json').open() as stream:
                source_files = json.load(stream)['files']
            copied = {name: record for name, record in inventory['files'].items()
                      if name not in (MANAGER.name, 'arcade-unified/release-manifest.json')
                      and name.removeprefix('arcade-unified/') not in source_files}
            resources = json.loads((candidate / 'arcade-unified' / RESOURCES).read_text())
            evidence = next(item['paths'] for item in resources['external_runtime_resources']
                            if item['id'] == 'lcd-pinned-mapping-and-direction-evidence')
            reused = {'arcade-unified/lcd/controls.sqlite', 'lcd-qr.json',
                      *(f'arcade-unified/{name}' for name in evidence)}
            expected = {name: record for name, record in prior_files.items()
                        if name in reused or name.startswith(
                            ('arcade-unified/lcd/media/', 'theme-cache/', 'pyusb/'))}
            if copied != expected:
                raise ValueError('Candidate runtime inputs differ from the verified prior files')
            validate_payload(candidate)
            runtime = encode(inventory)
            service.atomic(candidate / 'runtime-files.json', runtime)
            if os.path.lexists(destination):
                service.release_path(target)
                if (destination / 'runtime-files.json').is_symlink() or (
                        destination / 'runtime-files.json').read_bytes() != runtime:
                    raise ValueError('Existing release does not match the staged inventory')
                service.verify_membership(destination, inventory['files'])
                service.verify_runtime_files(destination, inventory['files'])
            else:
                os.sync()
                candidate.rename(destination)
                service.sync_dir(releases)

        manager_bytes = MANAGER.read_bytes()
        trial = {'phase': 'pending', 'prior': prior_selection,
                 'new_manager': inventory['files'][MANAGER.name]['sha256'],
                 'running': [name for name in service.SERVICES if service.locked(name)]}
        if hashlib.sha256(manager_bytes).hexdigest() != trial['new_manager']:
            raise ValueError('Kit manager changed after verification')
        if not legacy:
            notes_file = service.RELEASE_NOTES
            if inventory['files'].get(notes_file, {}).get('size', 0) not in range(1, 4097):
                raise ValueError('Release must include bounded release notes')
            notes = (destination / notes_file).read_bytes()
            if hashlib.sha256(notes).hexdigest() != inventory['files'][notes_file]['sha256']:
                raise ValueError('Release notes changed after verification')
            receipt = {'current': prior_id, 'target': target, 'notes': notes.decode('utf-8'),
                       'inventory': hashlib.sha256(runtime).hexdigest(), 'phase': 'staged'}
            if mode == 'stage':
                service.publish_update(receipt)
                print(f'{target} verified and staged for local installation.')
                print('Verified candidate runtime inventory SHA-256:', receipt['inventory'])
                return receipt
            if service.read_update() != receipt:
                raise ValueError('Stage this exact release in the current boot before activating it')
            trial.update(target=target, prior_manager=prior_manager, parent=record,
                         prior_inventory=args.prior_runtime_sha256, receipt=receipt)
            service.validate_upgrade(trial)
            quiet('install', target)
        service.switch_upgrade(trial, destination, manager_bytes)
    print(f'{target} trial selected. Verify service health, then run confirm-upgrade or rollback.')


def encode(inventory):
    return (json.dumps(inventory, indent=2, sort_keys=True) + '\n').encode()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('inventory', 'install', 'upgrade-907', 'stage-update', 'apply-update'))
    parser.add_argument('--source-sha256', required=True)
    parser.add_argument('--source', type=Path, required=True)
    for name in ('catalog', 'qr', 'media', 'theme-cache', 'pyusb', 'evidence'):
        parser.add_argument(f'--{name}', type=Path)
    parser.add_argument('--prior-runtime-sha256')
    parser.add_argument('--release')
    parser.add_argument('--runtime-sha256')
    args = parser.parse_args()
    if args.action in ('stage-update', 'apply-update'):
        if not args.release or not all(service.SHA.fullmatch(value or '') for value in
                                       (args.source_sha256, args.prior_runtime_sha256)):
            parser.error('Supply --release and independently trusted source and prior runtime SHA-256 values')
        if any(getattr(args, name) is not None for name in
               ('catalog', 'qr', 'media', 'theme_cache', 'pyusb', 'evidence', 'runtime_sha256')):
            parser.error('Updates reuse the selected release runtime inputs')
        upgrade(args, args.release, mode='stage' if args.action == 'stage-update' else 'apply')
        return
    if args.action == 'upgrade-907':
        if not args.prior_runtime_sha256:
            parser.error('upgrade-907 requires the independently recorded --prior-runtime-sha256')
        if any(getattr(args, name) is not None for name in
               ('catalog', 'qr', 'media', 'theme_cache', 'pyusb', 'evidence', 'release', 'runtime_sha256')):
            parser.error('upgrade-907 uses only the pinned releases and persistent 907 inputs')
        upgrade_907(args)
        return
    if any(getattr(args, name) is None for name in ('catalog', 'qr', 'media', 'theme_cache', 'pyusb', 'evidence')):
        parser.error('inventory and install require all staged resource paths')
    if args.action == 'inventory':
        sys.stdout.buffer.write(encode(prepare(args)))
    else:
        if args.release is None:
            parser.error('install requires --release')
        install(args)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, sqlite3.Error) as error:
        sys.exit(str(error))
