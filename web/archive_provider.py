"""Inspect Internet Archive public item metadata and replay captured reviews."""
import re
from pathlib import PurePosixPath
from urllib.parse import quote

from cheats import field
from document_providers import DESTINATIONS
from provider_replay import pinned_json, safe_parts
from shared_media import LIMITS

MAX_CAPTURE = 4 * 1024 * 1024
MAX_HITS = 100
MAX_FILES = 1000
IDENTIFIER = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}')
SHA1 = re.compile(r'[a-f0-9]{40}')


def search_hits(capture):
    response = capture.get('response') if isinstance(capture, dict) and 'error' not in capture else None
    if not isinstance(response, dict):
        raise ValueError('Invalid Archive search response')
    docs, count, start = (response.get(key) for key in ('docs', 'numFound', 'start'))
    if (not isinstance(docs, list) or len(docs) > MAX_HITS or type(count) is not int
            or type(start) is not int or not 0 <= start <= count or start + len(docs) > count):
        raise ValueError('Invalid Archive search window')
    identifiers = set()
    for doc in docs:
        identifier = doc.get('identifier') if isinstance(doc, dict) else None
        if not isinstance(identifier, str) or not IDENTIFIER.fullmatch(identifier) or identifier in identifiers:
            raise ValueError('Invalid or duplicate Archive identifier')
        identifiers.add(identifier)
    return identifiers, count, start


def restricted(record):
    for key in ('access-restricted-item', 'private', 'is_dark'):
        if key in record and not any(type(record[key]) is type(value) and record[key] == value
                                     for value in ('false', '0', False, 0)):
            return True
    return False


def public_pdfs(record, identifier):
    if record == []:  # Documented missing MDAPI record.
        return {}, {}
    metadata = record.get('metadata') if isinstance(record, dict) and 'error' not in record else None
    if not isinstance(metadata, dict) or metadata.get('identifier') != identifier:
        raise ValueError('Archive metadata identifier mismatch or unavailable response')
    files = record.get('files')
    if (not isinstance(files, list) or len(files) > MAX_FILES
            or ('files_count' in record and (type(record['files_count']) is not int
                                            or record['files_count'] != len(files)))):
        raise ValueError('Invalid or incomplete Archive file list')
    result, seen = {}, set()
    for row in files:
        if not isinstance(row, dict):
            raise ValueError('Invalid Archive file row')
        name = row.get('name')
        parts = safe_parts(name)
        if name in seen:
            raise ValueError('Duplicate Archive file row')
        seen.add(name)
        if (len(parts) != 1 or not name.lower().endswith('.pdf') or row.get('source') != 'original'
                or row.get('format') not in ('PDF', 'Text PDF') or restricted(row)):
            continue
        size, sha1 = row.get('size'), row.get('sha1')
        if (isinstance(size, str) and re.fullmatch(r'[1-9][0-9]{0,9}', size)
                and int(size) <= LIMITS['nativeManual'] and isinstance(sha1, str) and SHA1.fullmatch(sha1)):
            result[name] = {'size': int(size), 'sha1': sha1}
    return ({} if restricted(record) or restricted(metadata) or metadata.get('mediatype') != 'texts'
            else result), metadata


def replay(path, pin, provider, game_id, fingerprint, system):
    if (provider is None or provider['capability'] != 'manual' or provider['adapter'] != 'archive-api'
            or provider['url'] not in DESTINATIONS['archive-api']
            or provider.get('access_status') != 'api_metadata_only' or provider['enabled'] is not True
            or (provider['systems'] and system not in provider['systems'])):
        raise ValueError('No eligible enabled Internet Archive provider')
    bundle = pinned_json(path, pin, MAX_CAPTURE)
    if (not isinstance(bundle, dict) or bundle.get('schema') != 'archive-review-v1'
            or bundle.get('providerId') != provider['id'] or bundle.get('gameId') != game_id
            or bundle.get('queueFingerprint') != fingerprint or not field(bundle.get('captureEvidence'), 500)):
        raise ValueError('Invalid Archive capture or stale game binding')
    hits, count, start = search_hits(bundle.get('search'))
    items, reviews = bundle.get('metadata'), bundle.get('reviews')
    if (not isinstance(items, dict) or items.keys() - hits
            or not isinstance(reviews, list) or len(reviews) > MAX_HITS):
        raise ValueError('Invalid Archive capture metadata or reviews')
    parsed = {identifier: public_pdfs(record, identifier)
              for identifier, record in items.items()}
    reviewed = {}
    for review in reviews:
        if not isinstance(review, dict) or not field(review.get('identifier'), 100):
            raise ValueError('Invalid Archive item review')
        identifier, name = review['identifier'], review.get('file')
        safe_parts(name)
        files, _ = parsed.get(identifier, ({}, {}))
        if (name not in files or files[name]['sha1'] != review.get('sha1')
                or (identifier, name) in reviewed):
            raise ValueError('Archive review does not bind a unique eligible PDF')
        reviewed[identifier, name] = review
    rows = []
    for identifier, (files, metadata) in parsed.items():
        for name, info in files.items():
            if len(rows) >= MAX_FILES:
                raise ValueError('Too many Archive PDF leads')
            review = reviewed.get((identifier, name), {})
            evidence_fields = ('editionEvidence', 'rightsEvidence', 'retrievalEvidence')
            complete = (
                review.get('exactEdition') is True and review.get('storageAuthorized') is True
                and review.get('publicRetrieval') is True
                and all(field(review.get(key), 500) for key in evidence_fields)
                and (not provider['language'] or review.get('language') == provider['language'])
            )
            rows.append({
                'identifier': identifier, 'file': name, **info,
                'metadataEndpoint': 'https://archive.org/metadata/' + identifier,
                'licenseClaim': metadata['licenseurl'] if field(metadata.get('licenseurl'), 500) else None,
                'reviewComplete': complete,
                **{key: review[key] for key in evidence_fields if field(review.get(key), 500)},
            })
    complete = sum(row['reviewComplete'] for row in rows)
    return {
        'gameId': game_id, 'providerId': provider['id'], 'captureSha256': pin,
        'captureEvidence': bundle['captureEvidence'], 'searchStart': start,
        'searchTotal': count, 'recordedIdentifiers': sorted(hits),
        'status': 'ambiguous' if complete > 1 else 'reviewed-lead' if complete == 1 else 'review-required',
        'retrievalEnabled': False, 'leads': rows,
    }


# Identity is literal. The native filename supplies the region/revision, while the
# item title and system subject must identify the same edition independently.
REGION = r'(?:USA|Europe|Japan|World|Australia|Korea|Brazil|Canada|France|Germany|Spain|Italy|UK)'
EDITION = re.compile(rf'(.+) \({REGION}(?:, {REGION}){{0,3}}\)(?: \(Rev [0-9A-Z]+\))?')
MANUAL_POLICY = 'archive-open-manual-v1'
OPEN_LICENSE = re.compile(
    r'https?://creativecommons\.org/(?:publicdomain/(?:zero|mark)/1\.0|licenses/by(?:-sa)?/[234]\.0)/?'
)
SYSTEM_SUBJECTS = {
    'nes': 'Nintendo Entertainment System', 'snes': 'Super Nintendo Entertainment System',
    'gb': 'Game Boy', 'gbc': 'Game Boy Color', 'gba': 'Game Boy Advance',
    'n64': 'Nintendo 64', 'megadrive': 'Sega Mega Drive', 'mastersystem': 'Sega Master System',
    'gamegear': 'Sega Game Gear', 'psx': 'PlayStation', 'psp': 'PlayStation Portable',
    'saturn': 'Sega Saturn', 'dreamcast': 'Sega Dreamcast', 'pcengine': 'PC Engine',
    'nds': 'Nintendo DS', 'segacd': 'Sega CD', 'atari2600': 'Atari 2600',
    'atari5200': 'Atari 5200', 'atari7800': 'Atari 7800', 'atarilynx': 'Atari Lynx',
    'atarijaguar': 'Atari Jaguar',
}


def manual_edition(target, title):
    edition = PurePosixPath(target[1]).stem
    match = EDITION.fullmatch(edition)
    if target[0] in SYSTEM_SUBJECTS and match and title in (match[1], edition):
        return edition


def manual_title(title, edition):
    return title in (edition + ' Manual', edition + ' - Manual', 'Manual - ' + edition)


def licensed_manual(record, identifier, system, edition, language):
    files, metadata = public_pdfs(record, identifier)
    if len(files) != 1:
        return None
    name, info = next(iter(files.items()))
    row = next(row for row in record['files'] if row['name'] == name)
    license_url = metadata.get('licenseurl')
    subjects = metadata.get('subject')
    if isinstance(subjects, str):
        subjects = [value.strip() for value in subjects.split(';')]
    if (sum(row.get('source') == 'original' and row['name'].lower().endswith('.pdf')
            for row in record['files']) != 1
            or not isinstance(license_url, str) or not OPEN_LICENSE.fullmatch(license_url)
            or not isinstance(subjects, list) or not all(isinstance(value, str) for value in subjects)
            or SYSTEM_SUBJECTS[system].casefold() not in {value.casefold() for value in subjects}
            or not manual_title(metadata.get('title'), edition)
            or row.get('licenseurl', license_url) != license_url
            or metadata.get('rights') or row.get('rights')
            or not field(metadata.get('creator'), 180)):
        return None
    document_language = metadata.get('language')
    # MDAPI commonly stores ISO 639-2 codes.
    languages = {'eng': 'en', 'jpn': 'ja', 'fre': 'fr', 'fra': 'fr', 'ger': 'de',
                 'deu': 'de', 'ita': 'it', 'por': 'pt', 'spa': 'es'}
    if language and (not isinstance(document_language, str)
                     or languages.get(document_language, document_language).casefold() != language.casefold()):
        return None
    source = 'https://archive.org/details/' + identifier
    return dict(url='https://archive.org/download/' + identifier + '/' + quote(name),
                sha1=info['sha1'], bytes=info['size'], source=source,
                rights=f"{metadata['creator']} · {license_url}",
                validationEvidence='Original PDF and checksum from Internet Archive metadata')
