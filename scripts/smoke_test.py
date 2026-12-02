#!/usr/bin/env python3
"""Check GateStream ranges and compare the three hops without logging the file code."""
import argparse
from getpass import getpass
from hashlib import sha256
from http.client import HTTPException
import os
import random
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

MIB = 1024 * 1024
TIMEOUT = 30
WINDOW_DEADLINE = 150


class SmokeError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = build_opener(ProxyHandler({}), NoRedirect())


def request(url, method='GET', range_header=None):
    headers = {'Accept-Encoding': 'identity', 'Cache-Control': 'no-cache'}
    if range_header is not None:
        headers['Range'] = range_header
    try:
        return OPENER.open(Request(url, method=method, headers=headers), timeout=TIMEOUT)
    except HTTPError as error:
        error.close()
        raise SmokeError(f'{method} returned HTTP {error.code}') from None
    except (URLError, OSError):
        raise SmokeError(f'{method} failed to reach the endpoint') from None


def check_endpoint(endpoint, media_url):
    with request(endpoint + '/health') as response:
        if response.status != 200 or response.read(16).strip() != b'OK':
            raise SmokeError('Unhealthy /health response')
        version = response.headers.get('X-GateStream-Version', '?')
    with request(media_url, method='HEAD') as response:
        size = response.headers.get('Content-Length', '')
        if response.status != 200 or not size.isascii() or not size.isdecimal() or len(size) > 18:
            raise SmokeError('Expected a full HEAD response with a file length')
        if response.headers.get('Accept-Ranges', '').lower() != 'bytes':
            raise SmokeError('HEAD did not advertise byte ranges')
    return version, int(size)


def read_range(url, start, length, size, *, fingerprint=False, suffix=False):
    started = time.monotonic()
    end = start + length - 1
    expected = f'bytes {start}-{end}/{size}'
    received = 0
    first_byte = None
    digest = sha256() if fingerprint else None
    range_header = f'bytes=-{length}' if suffix else f'bytes={start}-{end}'
    with request(url, range_header=range_header) as response:
        if response.status != 206 or response.headers.get('Content-Range') != expected:
            raise SmokeError(f'Expected HTTP 206 with Content-Range: {expected}')
        if response.headers.get('Content-Length') != str(length):
            raise SmokeError('Unexpected range Content-Length')
        if response.headers.get('Content-Encoding', 'identity').lower() != 'identity':
            raise SmokeError('The range response changed the content encoding')
        cache = response.headers.get('CF-Cache-Status', '-')
        while received < length:
            if time.monotonic() - started >= WINDOW_DEADLINE:
                raise SmokeError(f'Range exceeded {WINDOW_DEADLINE}s after {received:,} bytes')
            chunk = response.read1(min(64 * 1024, length - received))
            if not chunk:
                raise SmokeError(f'Truncated range: received {received:,} of {length:,} bytes')
            if first_byte is None:
                first_byte = time.monotonic() - started
            received += len(chunk)
            if digest is not None:
                digest.update(chunk)
    return first_byte, time.monotonic() - started, cache, digest.hexdigest() if digest else None


def benchmark_offsets(file_size, window, count):
    # Keep benchmarks out of the origin's first 4 MiB and last 2 MiB disk cache.
    slots = (file_size - 6 * MIB) // window
    if slots < count:
        raise SmokeError('The file is too small for disjoint benchmark ranges. Use a larger file or a smaller window.')
    return [4 * MIB + slot * window for slot in random.sample(range(slots), count)]


def endpoint(value):
    parsed = urlsplit(value)
    if (parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username
            or parsed.password or parsed.path not in ('', '/') or parsed.query or parsed.fragment):
        raise argparse.ArgumentTypeError('Use a bare HTTP(S) origin URL')
    return value.rstrip('/')


def measure(endpoints, code, window, trials):
    targets = []
    known_size = None
    known_hash = None
    for label, base in endpoints:
        media_url = base + '/dl/' + code
        try:
            version, size = check_endpoint(base, media_url)
            if known_size is not None and size != known_size:
                raise SmokeError('File size differs from loopback')
            if not size:
                raise SmokeError('The test file is empty')
            length = min(65536, size)
            _, _, _, head = read_range(media_url, 0, length, size, fingerprint=True)
            _, _, _, tail = read_range(media_url, size - length, length, size, fingerprint=True, suffix=True)
            digest = (head, tail)
            if known_hash is not None and digest != known_hash:
                raise SmokeError('Sample bytes differ from loopback')
        except (SmokeError, OSError, HTTPException) as error:
            detail = str(error) if isinstance(error, SmokeError) else type(error).__name__
            raise SmokeError(f'{label}: {detail}') from None
        known_size, known_hash = size, digest
        targets.append((label, media_url))
        print(f'{label}: health OK · origin v{version} · {size:,} bytes · sample verified', flush=True)

    offsets = iter(benchmark_offsets(known_size, window, trials * len(targets)))
    print('Path       Trial  Range start      Bytes    First byte   Total      MiB/s  Edge cache', flush=True)
    for trial in range(trials):
        for label, media_url in targets[trial % len(targets):] + targets[:trial % len(targets)]:
            offset = next(offsets)
            try:
                first, elapsed, cache, _ = read_range(media_url, offset, window, known_size)
            except (SmokeError, OSError, HTTPException) as error:
                detail = str(error) if isinstance(error, SmokeError) else type(error).__name__
                raise SmokeError(f'{label}: {detail}') from None
            throughput = window / MIB / elapsed
            print(f'{label:<10} {trial + 1:5d}  {offset:11,d}  {window:10,d}  '
                  f'{first * 1000:8.0f} ms  {elapsed:6.2f}s  {throughput:7.2f}  {cache}', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--local', required=True, type=endpoint, help='Serv00 loopback URL')
    parser.add_argument('--origin', required=True, type=endpoint, help='Public Serv00 HTTPS URL')
    parser.add_argument('--worker', required=True, type=endpoint, help='Public Cloudflare Worker URL')
    parser.add_argument('--range-mib', type=int, default=8, metavar='MIB')
    parser.add_argument('--trials', type=int, default=1)
    args = parser.parse_args()
    if not 1 <= args.range_mib <= 64 or not 1 <= args.trials <= 10:
        parser.error('Use 1–64 MiB per range and 1–10 trials')
    if len({args.local, args.origin, args.worker}) != 3:
        parser.error('Supply three distinct endpoints')
    try:
        code = os.environ.get('GATESTREAM_SMOKE_FILE_CODE') or getpass('GateStream test file code: ')
    except (EOFError, KeyboardInterrupt):
        parser.exit(1, 'Supply a test file code when prompted or through GATESTREAM_SMOKE_FILE_CODE.\n')
    if re.fullmatch(r'[A-Za-z0-9_-]+', code) is None:
        parser.error('Provide only the file code from the end of the /dl/ link')

    targets = [('Loopback', args.local), ('Origin', args.origin), ('Worker', args.worker)]
    try:
        measure(targets, code, args.range_mib * MIB, args.trials)
    except SmokeError as error:
        parser.exit(1, f'Smoke test failed: {error}\n')


if __name__ == '__main__':
    main()
