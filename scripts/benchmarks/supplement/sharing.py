"""Measure digest reuse vs independently packed, identical-content SquashFS trees."""
import hashlib
import json
import random
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def pack(source: Path, target: Path) -> tuple[str, int]:
    subprocess.run(['mksquashfs', str(source), str(target), '-noappend', '-no-exports',
                    '-comp', 'zstd', '-Xcompression-level', '3', '-all-time', '0',
                    '-mkfs-time', '0', '-no-xattrs', '-processors', '1', '-all-root', '-no-progress', '-quiet'], check=True)
    with target.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest(), target.stat().st_size


def measure(root: Path, common: int) -> dict:
    # Fixed 20 x 256 KiB per variant. Private bytes vary by variant, not by ratio.
    base = root / 'common'
    base.mkdir()
    blobs = {}
    samples = []
    for variant in range(8):
        delta = root / f'delta{variant}'
        full = root / f'full{variant}'
        delta.mkdir()
        full.mkdir()
        for i in range(20):
            path = (base if i < common else delta) / f'{i:02}.bin'
            if not path.exists():
                path.write_bytes(random.Random(20261215 + 20 * variant + i).randbytes(262144))
            (full / path.name).hardlink_to(path)
        if common and not variant:
            digest, size = pack(base, root / 'base.sqsh')
            blobs[digest] = size
        if common < 20:
            digest, size = pack(delta, root / f'{variant}.sqsh')
            blobs[digest] = size
        mono_hash, mono_size = pack(full, root / f'm{variant}.sqsh')
        samples.append({'n': variant + 1, 'mono_sha256': mono_hash, 'mono_bytes': mono_size,
                        'unique_bytes': sum(blobs.values()), 'unique_blobs': len(blobs)})
    return {'common_pct': common * 5, 'samples': samples, 'blobs': blobs}


if __name__ == '__main__':
    with Path(sys.argv[1]).open('x') as output:
        for shared in (0, 5, 10, 15, 19, 20):
            with TemporaryDirectory() as tmp:
                print(json.dumps(measure(Path(tmp), shared)), file=output, flush=True)
