"""Audit an operator-provisioned, content-addressed PDF store."""
import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

BUDGET = 50_000_000_000
DIGEST = re.compile(r'[0-9a-f]{64}')
FIELDS = {'sha256', 'edition', 'source', 'rights', 'readability', 'editionEvidence',
          'storageAuthorized', 'storageRightsEvidence', 'displayAuthorized',
          'displayRightsEvidence'}


@dataclass(frozen=True)
class Manual:
    file: Path
    size: int
    edition: str
    source: str
    rights: str
    readability: str



def raise_walk_error(error):
    raise error


class ManualStore:
    def __init__(self, root, active_ids, *, verify=False, budget=BUDGET):
        self.entries = {}
        self.digests = set()
        self.bytes = 0
        self.unique_files = 0
        if root is None or not root.exists():
            return
        if root.is_symlink() or not root.is_dir():
            raise ValueError('Manual store requires a real directory')
        sizes = {}
        for directory, folders, files in os.walk(root, onerror=raise_walk_error):
            for name in folders + files:
                file = Path(directory) / name
                info = file.lstat()
                if stat.S_ISDIR(info.st_mode):
                    continue
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError('Manual store entries must be regular files')
                sizes[file] = info.st_size
                self.bytes += info.st_size
                if self.bytes > budget:
                    raise ValueError('Manual store exceeds aggregate byte budget')
        index = root / 'index.json'
        if index not in sizes:
            return
        if sizes[index] > 16_000_000:
            raise ValueError('Manual index is too large')
        records = json.loads(index.read_text())
        if not isinstance(records, dict):
            raise ValueError('Manual index must be an object')
        validated = set()
        for game_id, record in records.items():
            text_fields = FIELDS - {'storageAuthorized', 'displayAuthorized'}
            if (not isinstance(record, dict) or set(record) != FIELDS
                    or not all(isinstance(record[field], str) and record[field].strip()
                               for field in text_fields if field in record)
                    or record.get('storageAuthorized') is not True
                    or record.get('displayAuthorized') is not True
                    or not DIGEST.fullmatch(record.get('sha256', ''))):
                raise ValueError('Malformed manual record')
            file = root / (record['sha256'] + '.pdf')
            if not sizes.get(file):
                raise ValueError('Indexed PDF is missing')
            if verify and file not in validated:
                with file.open('rb') as data:
                    if not data.read(5) == b'%PDF-':
                        raise ValueError('Indexed file is not a PDF')
                    data.seek(0)
                    hasher = hashlib.sha256()
                    while chunk := data.read(65_536):
                        hasher.update(chunk)
                    digest = hasher.hexdigest()
                if digest != record['sha256']:
                    raise ValueError('PDF content digest mismatch')
            if game_id in active_ids:
                self.entries[game_id] = Manual(file, sizes[file], record['edition'], record['source'],
                                               record['rights'], record['readability'])
            validated.add(file)
            self.digests.add(record['sha256'])
        self.unique_files = len(validated)

    def metadata(self, game_id):
        if game_id not in self.entries:
            return None
        item = self.entries[game_id]
        return {'url': '/manual/' + game_id, 'edition': item.edition, 'source': item.source,
                'rights': item.rights, 'readability': item.readability, 'bytes': item.size}
