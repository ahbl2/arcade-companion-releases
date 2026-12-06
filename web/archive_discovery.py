"""Bounded Internet Archive manual metadata discovery."""
import json
import re
from time import monotonic
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from document_providers import DESTINATIONS

ENDPOINT = 'https://archive.org/advancedsearch.php'
MAX_RESPONSE_BYTES = 1_048_576
MAX_RESULTS = 25
MAX_TEXT = 2000
IDENTIFIER = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}')
FIELDS = 'identifier,title,creator,date,year,description,licenseurl,mediatype'


def build_request(provider, title, system, *, aliases=()):
    """Build a single-page, allowlisted metadata query without performing it."""
    if (not isinstance(provider, dict) or provider.get('capability') != 'manual'
            or provider.get('adapter') != 'archive-api'
            or provider.get('url') not in DESTINATIONS['archive-api']
            or provider.get('access_status') != 'api_metadata_only'
            or provider.get('enabled') is not True):
        raise ValueError('No eligible enabled Internet Archive provider')
    if (not isinstance(system, str) or not re.fullmatch(r'[a-z0-9_-]{1,40}', system)
            or (provider.get('systems') and system not in provider['systems'])):
        raise ValueError('Provider does not cover this native system')
    if len(aliases) > 4 or any(
            not isinstance(name, str) or not name.strip() or len(name) > 200
            or any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in name)
            for name in (title, *aliases)):
        raise ValueError('Invalid game title')
    def clause(name):
        phrase = name.strip().replace('\\', '\\\\').replace('"', '\\"')
        return f'title:"{phrase}"'

    titles = dict.fromkeys((title, *aliases))
    phrases = ' OR '.join(map(clause, titles))
    query = 'collection:arcademanuals AND mediatype:texts AND ' + (f'({phrases})' if aliases else phrases)
    params = urlencode({'q': query, 'fl[]': FIELDS, 'rows': MAX_RESULTS,
                        'page': 1, 'output': 'json'})
    return ENDPOINT + '?' + params


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, *_args):
        return None


def fetch_metadata(provider, title, system, check, *, clock=monotonic):
    """Fetch one fixed-endpoint page while the caller's admission remains valid."""
    url = build_request(provider, title, system)
    opener = build_opener(ProxyHandler({}), NoRedirects())
    check()
    deadline = clock() + 6
    payload = bytearray()
    request = Request(url, headers={'User-Agent': 'Arcade-Companion', 'Accept': 'application/json'})
    with opener.open(request, timeout=2) as response:
        while clock() < deadline:
            check()
            chunk = response.read1(min(16384, MAX_RESPONSE_BYTES + 1 - len(payload)))
            if not chunk:
                check()
                return bytes(payload)
            payload.extend(chunk)
            if len(payload) > MAX_RESPONSE_BYTES:
                raise ValueError('Archive metadata exceeds response limit')
    raise TimeoutError('Archive metadata deadline')


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate Archive search JSON key')
        result[key] = value
    return result


def _constant(_value):
    raise ValueError('Invalid Archive search JSON constant')


def _text(value, limit=MAX_TEXT):
    def clean(text):
        return ''.join(char for char in text
                       if ord(char) >= 32
                       and not 0x7F <= ord(char) <= 0x9F
                       and not 0xD800 <= ord(char) <= 0xDFFF).strip()

    if isinstance(value, str):
        value = clean(value)
        return value[:limit] if value else None
    if isinstance(value, list):
        parts = [clean(item) for item in value[:8]
                 if isinstance(item, str) and clean(item)]
        return ', '.join(parts)[:limit] if parts else None
    return None


def decode_metadata(payload):
    try:
        return json.loads(payload.decode('utf-8'), object_pairs_hook=_unique,
                          parse_constant=_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as error:
        raise ValueError('Invalid Archive metadata JSON') from error


def parse_response(payload, *, provider_id, game_id):
    """Return review-only candidates from one bounded Advanced Search response."""
    if (not isinstance(payload, bytes) or len(payload) > MAX_RESPONSE_BYTES
            or not isinstance(provider_id, str) or not 1 <= len(provider_id) <= 128
            or not isinstance(game_id, str) or not 1 <= len(game_id) <= 64):
        raise ValueError('Invalid Archive search capture')
    data = decode_metadata(payload)
    response = data.get('response') if isinstance(data, dict) else None
    docs = response.get('docs') if isinstance(response, dict) else None
    total = response.get('numFound') if isinstance(response, dict) else None
    start = response.get('start') if isinstance(response, dict) else None
    if (not isinstance(docs, list) or len(docs) > MAX_RESULTS
            or type(total) is not int or total < 0
            or type(start) is not int or not 0 <= start <= total
            or start + len(docs) > total):
        raise ValueError('Invalid Archive search window')

    candidates, seen = [], set()
    for row in docs:
        identifier = row.get('identifier') if isinstance(row, dict) else None
        if (not isinstance(identifier, str) or not IDENTIFIER.fullmatch(identifier)
                or identifier in seen):
            raise ValueError('Invalid or duplicate Archive identifier')
        seen.add(identifier)
        mediatype = _text(row.get('mediatype'), 40)
        if mediatype != 'texts':
            continue
        candidates.append({
            'providerId': provider_id,
            'gameId': game_id,
            'identifier': identifier,
            'title': _text(row.get('title'), 300),
            'creator': _text(row.get('creator'), 300),
            'year': _text(row.get('year') or row.get('date'), 80),
            'description': _text(row.get('description')),
            'licenseClaim': _text(row.get('licenseurl'), 500),
            'itemUrl': 'https://archive.org/details/' + identifier,
            'exactEditionVerified': False,
            'rightsVerified': False,
            'retrievalEnabled': False,
        })
    return {'total': total, 'start': start, 'candidates': candidates}
