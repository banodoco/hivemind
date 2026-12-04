#!/usr/bin/env python3
"""Export one publicly visible channel as resumable, lossless-ID JSONL."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'executors'))
from _common import resolve_endpoint, resolve_anon_key

MAX_ID = 9223372036854775807
IDS = ('message_id', 'channel_id', 'guild_id', 'author_id', 'thread_id', 'reference_id')
SELECT = ','.join(f'{key}::text' for key in IDS) + ',created_at,content'


def snowflake(value, *, optional=False):
    if optional and value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(r'[1-9][0-9]{0,18}', value) or int(value) > MAX_ID:
        raise ValueError(f'invalid decimal Discord ID: {value!r}')
    return value


def get_rows(table, params):
    url = f'{resolve_endpoint()}/{table}?{urllib.parse.urlencode(params)}'
    req = urllib.request.Request(url, headers={'apikey': resolve_anon_key(), 'Accept': 'application/json'})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.load(resp)
            break
        except urllib.error.HTTPError as exc:
            if exc.code != 429 and exc.code < 500:
                raise
            if attempt == 2:
                raise RuntimeError(f'{table} request failed after 3 attempts (HTTP {exc.code}); checkpoint retained') from exc
            time.sleep(0.25 * (2 ** attempt))
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt == 2:
                raise RuntimeError(f'{table} request failed after 3 attempts; checkpoint retained') from exc
            time.sleep(0.25 * (2 ** attempt))
    if not isinstance(data, list):
        raise ValueError('API returned a non-array response')
    return data


def high_water(channel):
    rows = get_rows('message_filters', [('select', 'message_id::text'), ('channel_id', 'eq.' + channel), ('order', 'message_id.desc'), ('limit', '1')])
    return snowflake(rows[0]['message_id']) if rows else None


def page(channel, after, through, size):
    params = [('select', SELECT), ('channel_id', 'eq.' + channel), ('message_id', 'lte.' + through), ('order', 'message_id.desc'), ('limit', str(size))]
    if after:
        params.append(('message_id', 'lt.' + after))
    try:
        rows = get_rows('message_filters', params)
    except RuntimeError as original:
        # A sorted tail query can time out even when no rows remain. An
        # unordered existence query may prove exhaustion; it must never skip
        # rows when any eligible row still exists or the probe itself fails.
        probe = [(k, v) for k, v in params if k not in ('select', 'order', 'limit')]
        probe += [('select', 'message_id::text'), ('limit', '1')]
        try:
            remaining = get_rows('message_filters', probe)
        except Exception:
            raise original
        if remaining:
            raise original
        return []
    previous = int(after) if after else int(through) + 1
    for row in rows:
        for name in IDS:
            snowflake(row[name], optional=name in ('author_id', 'thread_id', 'reference_id', 'guild_id'))
        mid = int(row['message_id'])
        if row['channel_id'] != channel or not mid < previous or mid > int(through):
            raise ValueError('API returned a row outside the requested channel or cursor range')
        previous = mid
    if len(rows) > size:
        raise ValueError('API returned too many rows')
    return rows


def enrich(rows, channel):
    if not rows:
        return rows
    ids = [row['message_id'] for row in rows]
    names = get_rows('message_feed', [('select', 'message_id::text,author_name'), ('channel_id', 'eq.' + channel), ('message_id', 'in.(' + ','.join(ids) + ')'), ('limit', str(len(ids)))])
    known = {}
    for item in names:
        mid = snowflake(item['message_id'])
        if mid not in ids or mid in known:
            raise ValueError('unexpected or duplicate author hydration ID')
        known[mid] = item['author_name']
    # Absence may indicate a deletion or visibility change between the reads.
    # Abort rather than export content that may no longer be publicly eligible.
    if set(known) != set(ids):
        raise ValueError('a row disappeared during author lookup; retry the page')
    for row in rows:
        row['author_name'] = known[row['message_id']]
        row['url'] = (f"https://discord.com/channels/{row['guild_id']}/{row['thread_id'] or channel}/{row['message_id']}" if row['guild_id'] else None)
    return rows


def write_state(path, state):
    fd, tmp = tempfile.mkstemp(prefix='.hivemind-export-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(state, f, sort_keys=True)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def export(channel, output, state_path, size=20, max_pages=None):
    channel = snowflake(channel)
    if not 1 <= size <= 100:
        raise ValueError('page size must be 1..100')
    output, state_path = Path(output).resolve(), Path(state_path).resolve()
    if output == state_path:
        raise ValueError('output and checkpoint must be different files')
    lock_path = Path(str(state_path) + '.lock')
    with lock_path.open('a') as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        if state_path.exists():
            state = json.loads(state_path.read_text())
            if state.get('version') != 2 or state.get('direction') != 'desc' or state.get('channel_id') != channel or state.get('output') != str(output):
                raise ValueError('checkpoint does not match channel, output, or version')
        else:
            if output.exists():
                raise FileExistsError(f'output already exists: {output}')
            through = high_water(channel)
            fd, temp_name = tempfile.mkstemp(prefix='.hivemind-output-', dir=output.parent)
            temp_stat = os.fstat(fd)
            os.close(fd)
            state = {'version': 2, 'direction': 'desc', 'channel_id': channel, 'output': str(output), 'through': through, 'after': None, 'offset': 0, 'done': through is None, 'initial_output': temp_name, 'initial_dev': temp_stat.st_dev, 'initial_ino': temp_stat.st_ino}
            try:
                directory = os.open(output.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
                write_state(state_path, state)
            except BaseException:
                if not state_path.exists():
                    os.unlink(temp_name)
                raise

        through = snowflake(state.get('through'), optional=True)
        after = snowflake(state.get('after'), optional=True)
        done = state.get('done')
        offset = state.get('offset')
        if type(done) is not bool or type(offset) is not int or offset < 0:
            raise ValueError('invalid checkpoint status or offset')
        if (after and (not through or int(after) > int(through))) or (not through and (after or not done)):
            raise ValueError('contradictory checkpoint cursor')
        if (offset == 0) != (after is None):
            raise ValueError('checkpoint cursor and offset disagree')
        initial = state.get('initial_output')
        if initial is not None:
            source = Path(initial)
            if source.parent != output.parent or not source.name.startswith('.hivemind-output-') or offset != 0:
                raise ValueError('invalid initial output marker')
            expected = (state.get('initial_dev'), state.get('initial_ino'))
            if not all(type(v) is int for v in expected):
                raise ValueError('invalid initial output identity')
            if source.exists():
                info = source.stat()
                if (info.st_dev, info.st_ino) != expected or info.st_size != 0:
                    raise ValueError('initial output marker identity changed')
                try:
                    os.link(source, output)
                except FileExistsError:
                    if not os.path.samefile(source, output):
                        raise ValueError('output conflicts with pending initial checkpoint')
                source.unlink()
            if not output.is_file():
                raise ValueError('pending initial output missing')
            info = output.stat()
            if (info.st_dev, info.st_ino) != expected or info.st_size != 0:
                raise ValueError('pending initial output identity changed')
            directory = os.open(output.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            state['initial_output'] = None
            state['initial_dev'] = None
            state['initial_ino'] = None
            write_state(state_path, state)
        if not output.is_file() or output.stat().st_size < offset:
            raise ValueError('checkpoint output missing or shorter than committed offset')
        if offset:
            # Validate the committed prefix before discarding bytes written after it.
            with output.open('rb') as current:
                current.seek(offset - 1)
                if current.read(1) != b'\n':
                    raise ValueError('checkpoint offset is not at a JSONL boundary')
                position = offset - 1
                while position:
                    position -= 1
                    current.seek(position)
                    if current.read(1) == b'\n':
                        position += 1
                        break
                current.seek(position)
                try:
                    last_row = json.loads(current.read(offset - position))
                except (ValueError, UnicodeDecodeError) as exc:
                    raise ValueError('invalid last committed JSONL record') from exc
                if not isinstance(last_row, dict) or last_row.get('message_id') != after or last_row.get('channel_id') != channel:
                    raise ValueError('checkpoint does not match last committed record')
        with output.open('r+b') as out:
            out.truncate(state['offset'])  # discard a page written before a crash prior to checkpoint
            out.seek(state['offset'])
            pages = 0
            while not state['done'] and (max_pages is None or pages < max_pages):
                rows = enrich(page(channel, state['after'], state['through'], size), channel)
                if not rows:
                    state['done'] = True
                    write_state(state_path, state)
                    break
                payload = b''.join((json.dumps(row, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8') for row in rows)
                out.write(payload)
                out.flush()
                os.fsync(out.fileno())
                state['offset'] = out.tell()
                state['after'] = rows[-1]['message_id']
                state['done'] = False
                write_state(state_path, state)
                pages += 1
    return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--channel-id', required=True, help='decimal Discord channel ID')
    parser.add_argument('--output', required=True, help='new JSONL file; resumed using its checkpoint')
    parser.add_argument('--checkpoint', required=True, help='checkpoint file for this channel and output')
    parser.add_argument('--page-size', type=int, default=20)
    parser.add_argument('--max-pages', type=int, help='stop after this many pages, for a bounded pilot')
    args = parser.parse_args()
    if args.max_pages is not None and args.max_pages < 1:
        parser.error('--max-pages must be positive')
    try:
        state = export(args.channel_id, args.output, args.checkpoint, args.page_size, args.max_pages)
    except (OSError, ValueError, KeyError, RuntimeError, urllib.error.URLError) as exc:
        print(f'export failed: {exc}', file=sys.stderr)
        return 1
    print(json.dumps({k: state[k] for k in ('channel_id', 'through', 'after', 'done', 'offset')}), file=sys.stderr)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
