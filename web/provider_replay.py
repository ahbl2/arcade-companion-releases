"""Bounded readers for explicitly pinned, local provider evidence."""
import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from pathlib import PurePosixPath

SHA256 = re.compile(r'[a-f0-9]{64}')


@contextmanager
def local_file(path):
    # The operator selects the containing directory. Never follow a payload symlink
    # or wait on a pipe supplied in place of a regular file.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('Provider evidence must be a regular file')
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            yield stream
    finally:
        os.close(fd)


def pin_stream(stream, pin, limit):
    if not isinstance(pin, str) or not SHA256.fullmatch(pin):
        raise ValueError('Invalid provider evidence SHA-256')
    if os.fstat(stream.fileno()).st_size > limit:
        raise ValueError('Provider evidence exceeds size limit')
    digest = hashlib.sha256()
    remaining = limit
    while chunk := stream.read(min(65536, remaining + 1)):
        remaining -= len(chunk)
        if remaining < 0:
            raise ValueError('Provider evidence exceeds size limit')
        digest.update(chunk)
    if digest.hexdigest() != pin:
        raise ValueError('Provider evidence failed integrity check')
    stream.seek(0)


def pinned_bytes(path, pin, limit):
    if not isinstance(pin, str) or not SHA256.fullmatch(pin):
        raise ValueError('Invalid provider evidence SHA-256')
    if type(limit) is not int or limit <= 0:
        raise ValueError('Invalid provider evidence size limit')
    with local_file(path) as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit or hashlib.sha256(raw).hexdigest() != pin:
        raise ValueError('Provider evidence failed size or integrity check')
    return raw


def pinned_json(path, pin, limit):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError('Duplicate provider JSON key')
        return result

    def invalid_constant(value):
        raise ValueError('Invalid provider JSON constant')

    raw = pinned_bytes(path, pin, limit)
    try:
        return json.loads(raw.decode('utf-8'), object_pairs_hook=unique, parse_constant=invalid_constant)
    except RecursionError as error:
        raise ValueError('Provider JSON nesting exceeds limit') from error


def safe_parts(name):
    if (not isinstance(name, str) or not 0 < len(name) <= 512 or
            any(ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF
                or char in '\\:' for char in name)):
        raise ValueError('Unsafe provider member name')
    parts = name.split('/')
    if any(part in ('', '.', '..') or part != part.strip() for part in parts):
        raise ValueError('Unsafe provider member name')
    return parts


def sibling(manifest, name, suffix):
    if len(safe_parts(name)) != 1 or PurePosixPath(name).suffix != suffix:
        raise ValueError('Provider evidence requires a sibling ' + suffix + ' file')
    return manifest.parent / name
