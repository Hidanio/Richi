#!/usr/bin/env python3
"""Compare lossless artifact encodings on twelve synthetic report versions.

Run python3 evals/benchmark_artifact_compression.py from the checkout.
The script needs only Python 3.9+ and writes disposable files to measure
allocation. CPython 3.14+ also compares Zstandard when the module is present.
"""
from collections import Counter
import gzip
import hashlib
from io import BytesIO
import json
from pathlib import Path
import platform
import random
import statistics
import struct
import tempfile
import time
import zipfile
import zlib

try:
    import bz2
except ImportError:
    bz2 = None
try:
    import lzma
except ImportError:
    lzma = None
try:
    from compression import zstd
except ImportError:
    zstd = None


def noise_png(rng):
    def chunk(tag, data):
        crc = zlib.crc32(tag + data)
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', crc)

    size = 128
    header = struct.pack('>IIBBBBB', size, size, 8, 2, 0, 0, 0)
    pixels = b''.join(b'\0' + rng.randbytes(3 * size) for _ in range(size))
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', header) + chunk(b'IDAT', zlib.compress(pixels)) + chunk(b'IEND', b'')


def snapshots():
    rng = random.Random(17823)
    records = []
    lines = []
    report = ['# Build observations\n\n']
    for i in range(1536):
        service = rng.choice(('worker', 'queue', 'index', 'cache', 'router'))
        trace = '%016x' % rng.getrandbits(64)
        elapsed = rng.randrange(10000)
        records.append(dict(trace=trace, service=service, elapsed_ms=elapsed, sequence=i))
        lines.append('2026-03-01T12:%02d:%02dZ INFO %s trace=%s elapsed_ms=%d\n' %
                     ((i // 60) % 60, i % 60, service, trace, elapsed))
        report.append('| %d | %s | %s | %d ms | pending |\n' % (i, service, trace, elapsed))
    metrics = json.dumps(records, indent=2).encode()
    archive = BytesIO()
    with zipfile.ZipFile(archive, 'w') as bundle:
        member = zipfile.ZipInfo('metrics.json', (2026, 3, 1, 0, 0, 0))
        bundle.writestr(member, metrics, compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)
    gzipped = BytesIO()
    with gzip.GzipFile(fileobj=gzipped, mode='wb', compresslevel=9, mtime=0) as stream:
        stream.write(metrics)
    fixed = [
        ('json', metrics), ('log', ''.join(lines).encode()), ('gzip', gzipped.getvalue()),
        ('zip', archive.getvalue()), ('png', noise_png(rng)), ('random', rng.randbytes(128 * 1024)),
    ]
    fixed.extend(('tiny', ('job %d complete\n' % i).encode()) for i in range(24))
    for _ in range(12):
        # Three dispersed line edits leave the rest of the report unchanged.
        for index in rng.sample(range(1, len(report)), 3):
            report[index] = '| %d | reviewed | evidence %016x |\n' % (index, rng.getrandbits(64))
        yield fixed + [('markdown', ''.join(report).encode())]


def index_snapshots():
    objects, versions = {}, []
    for snapshot in snapshots():
        keys = []
        for kind, raw in snapshot:
            key = hashlib.sha256(raw).digest()
            objects.setdefault(key, (kind, raw))
            keys.append(key)
        versions.append(keys)
    return objects, versions


def compare(objects, versions, encode, decode):
    counts, raw_bytes, stored_bytes = Counter(), Counter(), Counter()
    encode_times, decode_times = [], []
    for _ in range(3):
        packed = {}
        start = time.process_time_ns()
        for key, (_, raw) in objects.items():
            if encode and len(raw) >= 1024:
                data = encode(raw)
                minimum_gain = max(64, (2 * len(raw) + 99) // 100)
                if len(raw) - len(data) >= minimum_gain:
                    packed[key] = data
        encode_times.append(time.process_time_ns() - start)
        start = time.process_time_ns()
        decoded = {key: decode(data) for key, data in packed.items()}
        decode_times.append(time.process_time_ns() - start)
        for key, data in decoded.items():
            if data != objects[key][1]:
                raise ValueError('Codec failed byte-for-byte reconstruction')
    sizes = {}
    allocated = 0
    with tempfile.TemporaryDirectory() as directory:
        for key, (kind, raw) in objects.items():
            payload = packed.get(key, raw)
            path = Path(directory) / key.hex()
            path.write_bytes(payload)
            allocated += path.stat().st_blocks * 512
            raw_bytes[kind] += len(raw)
            stored_bytes[kind] += len(payload)
            counts[kind] += int(key in packed)
            sizes[key] = len(payload)
    previous = {key for version in versions[:-1] for key in version}
    last = set(versions[-1])
    return dict(
        stored_bytes=sum(sizes.values()), allocated_file_bytes=allocated, encoded_objects=len(packed),
        cold_all_versions_payload_bytes=sum(sizes.values()),
        cold_last_version_payload_bytes=sum(sizes[key] for key in last),
        warm_last_version_payload_bytes=sum(sizes[key] for key in last - previous),
        encode_cpu_ms=round(statistics.median(encode_times) / 1e6, 2),
        decode_cpu_ms=round(statistics.median(decode_times) / 1e6, 2),
        by_kind={k: dict(raw_bytes=raw_bytes[k], stored_bytes=stored_bytes[k], encoded_objects=counts[k])
                 for k in sorted(raw_bytes)},
    )


def main():
    objects, versions = index_snapshots()
    codecs = [
        ('raw', None, None),
        ('zlib-6', lambda data: zlib.compress(data, 6), zlib.decompress),
        ('zlib-9', lambda data: zlib.compress(data, 9), zlib.decompress),
    ]
    if bz2 is not None:
        codecs.append(('bzip2-9', lambda data: bz2.compress(data, compresslevel=9), bz2.decompress))
    if lzma is not None:
        codecs.append(('xz-6', lambda data: lzma.compress(data, preset=6), lzma.decompress))
    if zstd is not None:
        codecs.extend([
            ('zstd-3', lambda data: zstd.compress(data, level=3), zstd.decompress),
            ('zstd-9', lambda data: zstd.compress(data, level=9), zstd.decompress),
        ])
    print(json.dumps(dict(
        python=platform.python_version(), platform=platform.platform(), versions=len(versions),
        references=sum(map(len, versions)), unique_objects=len(objects),
        referenced_raw_bytes=sum(len(objects[key][1]) for version in versions for key in version),
        unique_raw_bytes=sum(len(raw) for _, raw in objects.values()),
        policy='Encode inputs >=1024 bytes only if savings >=64 bytes and >=2% (rounded up).',
        transfer_model=('Copy each absent payload once by raw SHA-256, with no outer compression, '
                        'metadata or protocol overhead. Cold starts empty. Warm has all preceding versions.'),
        measurement=('Median CPU time over three in-memory runs, excluding I/O and verification. '
                     'Allocation sums st_blocks * 512 for separate temporary files, excluding directories.'),
        codecs={name: compare(objects, versions, enc, dec) for name, enc, dec in codecs},
    ), indent=2))


if __name__ == '__main__':
    main()
