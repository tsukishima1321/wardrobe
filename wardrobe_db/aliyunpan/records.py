"""Read aliyunpan v0.4's flat sync.bolt '/' bucket without opening a writer."""
import fcntl
import json
import re
import struct
from functools import lru_cache


def _records(data):
    # Bolt v2, little endian. Follow the newest committed root. Scanning the
    # raw file for JSON would include obsolete records on freed pages.
    def unpack(fmt, offset):
        return struct.unpack_from('<' + fmt, data, offset)

    magic, version, size = unpack('III', 16)
    if magic != 0xED0CDAED or version != 2 or not 1024 <= size <= 65536:
        raise ValueError('Unsupported Bolt header')
    meta = max((0, size), key=lambda page: unpack('Q', page + 64))
    root, = unpack('Q', meta + 32)
    visited = set()

    def entries(offset):
        if offset in visited:
            raise ValueError('Repeated Bolt page')
        visited.add(offset)
        kind, count = unpack('HH', offset + 8)
        for index in range(count):
            element = offset + 16 * (index + 1)
            if kind == 1:  # branch
                child, = unpack('Q', element + 8)
                yield from entries(child * size)
            elif kind == 2:  # leaf
                flags, pos, klen, vlen = unpack('IIII', element)
                start = element + pos
                yield flags, data[start:start + klen], start + klen, vlen
            else:
                raise ValueError('Invalid Bolt page')

    for flags, key, value, length in entries(root * size):
        if key == b'/' and flags == 1:
            page, = unpack('Q', value)
            # A small bucket is stored inline after the 16-byte bucket header.
            for _, _, start, length in entries(page * size if page else value + 16):
                yield json.loads(data[start:start + length])
            return
    raise ValueError('No sync bucket')


def summarize(records):
    counts = dict(success=0, pending=0, uploading=0, failed=0, lastSuccess='')
    for record in records:
        if record['action'] != 'upload':
            continue
        state = {'create': 'pending', 'uploading': 'uploading', 'success': 'success'}.get(
            record['status'], 'failed')
        counts[state] += 1
        if state == 'success':
            counts['lastSuccess'] = max(counts['lastSuccess'], record['statusUpdateTime'])
    return counts


@lru_cache(maxsize=16)
def _read(path, modified):
    # The CLI takes an exclusive flock for each transaction. Hold a shared
    # lock only for the snapshot, never while decoding or serving the result.
    with path.open('rb') as file:
        fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
        data = file.read()
    return summarize(_records(data))


def task_records(folder, task_id):
    if not re.fullmatch(r'[\w-]+', task_id):
        return None
    path = folder / task_id / 'sync.bolt'
    try:
        return _read(path, path.stat().st_mtime_ns)
    except (OSError, ValueError, KeyError, TypeError, struct.error, RecursionError):
        return None
