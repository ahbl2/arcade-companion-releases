"""Read a pinned local command index for the archived six-button pilots."""
import hashlib
import re

SOURCE_HASH = 'bd1c65bec661c3a404df70b5a6b2385461babe5c4621308c41753c0f367fe67e'
BUTTONS = dict(zip(('^G', '^E', '_G', '^J', '^H', '@R-button'),
                   ('High Punch', 'Low Punch', 'Block', 'High Kick', 'Low Kick', 'Run')))
DIRECTIONS = dict(zip(('_1', '_2', '_3', '_4', '_6', '_7', '_8', '_9'), '↙↓↘←→↖↑↗'))
TOKENS = {**BUTTONS, **DIRECTIONS, '_+': '+'}
TOKEN = re.compile('|'.join(map(re.escape, TOKENS)))


def sequence(raw):
    compact = re.sub(r'\s+', '', raw)
    tokens = TOKEN.findall(compact)
    if not tokens or ''.join(tokens) != compact or tokens[0] == '_+' or tokens[-1] == '_+':
        return None
    if any(a == b == '_+' for a, b in zip(tokens, tokens[1:])):
        return None
    return ' · '.join(TOKENS[token] for token in tokens).replace(' · + · ', ' + ')


def load(source):
    try:
        with source.open('rb') as file:
            raw = file.read(8_000_001)
    except OSError:
        return {}
    if hashlib.sha256(raw).hexdigest() != SOURCE_HASH:
        return {}
    result = {}
    lines = raw.decode('utf-8-sig').splitlines()
    for alias, title in [('mk3', 'Mortal Kombat 3 (Rev 2.0/Rev 2.1)'), ('umk3', 'Ultimate Mortal Kombat 3')]:
        matches = [n for n, line in enumerate(lines) if line.startswith('$info=') and alias in line[6:].split(',')]
        if len(matches) != 1:
            continue
        start = matches[0] + 2
        end = lines.index('$end', start)
        entry = lines[start:end]
        if not entry[0].startswith(title):
            continue
        if any(not any(re.fullmatch(re.escape(k) + r'\s*:\s*' + label, line.strip())
                       for line in entry) for k, label in BUTTONS.items()):
            continue
        character = ''
        moves = []
        for number, line in enumerate(entry, start + 1):
            heading = re.fullmatch(r'- ([A-Z][A-Z -]+) -', line.strip())
            if heading:
                character = heading[1]
            elif line.strip() in ('Finishing Moves', 'Kombos'):
                character = ''
            elif character and character not in ('CONTROLS', 'HOW TO PLAY', 'COMMON COMMANDS',
                                                 'SECRET CHARACTERS', 'CHEATS'):
                item = re.fullmatch(r'_@ ([^\s].*?)\s{2,}(\S.*)', line)
                if item and (actions := sequence(item[2])):
                    moves.append({'character': character, 'name': item[1].strip(), 'sequence': actions, 'line': number})
        result[alias] = moves
    return result
