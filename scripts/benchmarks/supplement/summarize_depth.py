"""Check a full sweep before reporting within-VM medians. No cloud access."""
import json
import sys
from pathlib import Path
from statistics import median


def summarize(directory: Path) -> str:
    state = json.loads((directory / 'state.json').read_text())
    envelope = json.loads((directory / 'envelope.json').read_text())
    if state['phase'] != 'cleaned' or envelope['exit_code'] or state['probe_exit_code']:
        raise ValueError('measurement or cleanup did not complete')
    data = envelope['result']
    env = data['environment']
    levels = [0, 1, 2, 4, 8, 16, 32, 64, 128]
    runs = data['runs']
    expected = {(level, rep) for level in levels for rep in range(5)}
    if len(runs) != len(expected) or {(row['level'], row['repetition']) for row in runs} != expected:
        raise ValueError('missing, unexpected or duplicate run')
    if not env['files'] or not env['source_bytes'] or any(
        row['regular_files'] != env['files'] or row['full_read_bytes'] != env['source_bytes'] for row in runs
    ):
        raise ValueError('file or byte count mismatch')
    lines = [f"대상: /usr 복사본, 파일 {env['files']:,}개, {env['source_bytes']:,}바이트. 단일 VM의 5회 중앙값이다.",
             '|층|마운트 s|초회 순회 s|재순회 s|열기+읽기 p99 ms|전체 MiB/s|import s|',
             '|---|---|---|---|---|---|---|']
    for level in levels:
        rows = [row for row in runs if row['level'] == level]
        values = [median(row[key] for row in rows) for key in (
            'mount_seconds', 'cold_walk_seconds', 'warm_walk_seconds', 'open_read4k_us_p99',
            'full_read_mib_s', 'cold_python_import_seconds')]
        values[3] /= 1000
        columns = [f'{v:.3f}' for v in values]
        if level == 0:
            columns[0] = '해당 없음'
        lines.append('|' + '|'.join([str(level), *columns]) + '|')
    return '\n'.join(lines)


if __name__ == '__main__':
    print(summarize(Path(sys.argv[1])))
