"""Pinned, stdin-only adapter for the installed trusted-share registry."""
import json
import os
from pathlib import Path
import resource
import re
import sys

STATE = Path('/recalbox/share/arcade-phase64-web-state')
SHARE = Path('/recalbox/share')
SOURCE = '/dev/mmcblk0p2'
MAX_REQUEST = 16384
MAX_RESULT = 131072
MAX_ROWS = 128
FIELDS = ('name', 'url', 'adapter', 'priority', 'systems', 'language',
          'rate_limit', 'enabled', 'access_notes', 'access_status', 'access_evidence')


def operate(state, request):
    from document_manager import DocumentQueue
    from document_providers import ProviderRegistry, candidate_url, validate

    capability = request['capability']
    action = request['operation']
    if capability not in ('manual', 'cheat'):
        raise ValueError('Unknown provider capability')

    class BoundedRegistry(ProviderRegistry):
        @staticmethod
        def records(db, ids=None):
            if db.execute('SELECT count(*) FROM (SELECT 1 FROM providers LIMIT ?)',
                          (MAX_ROWS + 1,)).fetchone()[0] > MAX_ROWS:
                raise ValueError('Registry exceeds browser row limit')
            if db.execute('SELECT 1 FROM providers WHERE length(CAST(config AS BLOB)) > ? LIMIT 1',
                          (MAX_REQUEST,)).fetchone():
                raise ValueError('Registry row exceeds browser size limit')
            for key, raw in db.execute('SELECT id, config FROM providers'):
                if json.loads(raw).get('id') != key:
                    raise ValueError('Saved provider identity is inconsistent')
            return ProviderRegistry.records(db, ids)

    queue = DocumentQueue(state.queue_path, state=state)
    registry = BoundedRegistry(queue)
    if action == 'reorder':
        registry.reorder(capability, request['order'])
        return {}
    if action == 'list':
        rows = []
        for record in registry.list():
            if record['capability'] != capability:
                continue
            if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', record['id']):
                raise ValueError('Invalid saved provider ID')
            # Omit credential references and refuse to render unsafe legacy URLs.
            public = {key: record[key] for key in FIELDS}
            if not candidate_url(public['url']):
                raise ValueError('Unsafe saved provider URL')
            validate({**public, 'capability': capability, 'id': record['id'],
                      'credential_ref': None})
            rows.append({'id': record['id'], 'config': public})
        return {'rows': rows}

    changes = request.get('changes', {}).copy()
    if changes.keys() - set(FIELDS):
        raise ValueError('Unsupported provider field')
    if action == 'add':
        changes['capability'] = capability
    provider_id = request.get('id')
    registry.check_change(action, changes, confirmed=request.get('confirmed'), trusted=True)
    with queue.exclusive(), queue.database() as db:
        rows = registry.records(db)
        if action == 'add':
            if len(rows) >= MAX_ROWS:
                raise ValueError('Registry is full')
        elif provider_id == 'screenscraper' or not any(
                row['id'] == provider_id and row['capability'] == capability for row in rows):
            raise ValueError('Provider is pinned or outside this capability')
        registry.apply_change(db, action, provider_id, changes)
    return {}


def main():
    # Only root-owned installed state has a reviewed execution path here.
    if os.getresuid() != (0, 0, 0) or os.getresgid() != (0, 0, 0):
        raise ValueError('Unreviewed state owner')
    resource.setrlimit(resource.RLIMIT_AS, (128 * 1024**2, 128 * 1024**2))
    resource.setrlimit(resource.RLIMIT_CPU, (6, 6))
    os.umask(0o022)
    sys.path.insert(0, str(Path(__file__).parent))
    from persistent_state import MARKER, State

    raw = sys.stdin.buffer.read(MAX_REQUEST + 1)
    if len(raw) > MAX_REQUEST:
        raise ValueError('Request exceeds helper limit')
    request = json.loads(raw)
    state = State(STATE, (SHARE, SOURCE))
    try:
        if state.check_directory().st_gid != 0 or not state.exists(MARKER):
            raise ValueError('Installed state ownership or marker differs from reviewed setup')
        state.key()
        result = json.dumps(operate(state, request)).encode()
        if len(result) > MAX_RESULT:
            raise ValueError('Registry result exceeds browser limit')
        sys.stdout.buffer.write(result)
    finally:
        state.close()


if __name__ == '__main__':
    try:
        main()
    except Exception:
        # Registry errors may include filesystem details or untrusted saved values.
        sys.exit(1)
