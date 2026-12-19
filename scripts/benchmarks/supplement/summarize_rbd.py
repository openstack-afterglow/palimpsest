"""Verify paired RBD evidence and report per-arm medians and paired differences."""
import json
import sys
from pathlib import Path
from statistics import median


def summarize(directory: Path) -> None:
    events = [json.loads(line) for line in (directory / 'events.jsonl').read_text().splitlines()]
    arms = ('ext4', 'squashfs')
    created = [e['id'] for e in events if e['event'] in ('image', 'server', 'volume')]
    removed = [e['id'] for e in events if e['event'] == 'absent']
    if len(set(created)) != 22 or sorted(created) != sorted(removed):
        raise ValueError('incomplete cleanup evidence')
    images = {e['name'].split('-')[-1]: e['id'] for e in events if e['event'] == 'image'}
    pairs = [e for e in events if e['event'] == 'pair']
    if [p['rep'] for p in pairs] != list(range(5)):
        raise ValueError('missing or duplicate pairs')
    ids = set()
    for p in pairs:
        if list(p['data']) != list(arms[::1 if p['rep'] % 2 == 0 else -1]):
            raise ValueError('order mismatch')
        for arm in arms:
            row = p['data'][arm]
            parent = row['parent']
            if parent['image'] != images[arm] or parent['pool'] != 'images' or not parent['snapshot']:
                raise ValueError('clone lineage mismatch')
            if row['sha256'] != events[0]['sha256'] or row['size'] != 2**26 or not row['lower_ro'] or row['writes'] != [0]*4:
                raise ValueError('guest check failed')
            ids.add(row['volume'])
    if ids != {e['id'] for e in events if e['event'] == 'parent'} or len(ids) != 10:
        raise ValueError('missing volume identity')
    print('|지표|ext4 중앙값|SquashFS + OverlayFS 중앙값|쌍별 차이 중앙값(레이어 − ext4)|')
    print('|---|---|---|---|')
    for key, label in [('create_s','Cinder 생성 s'),('mount_ms','마운트 ms'),('first_ms','최초 읽기·검증 ms'),('warm_ms','반복 읽기·검증 ms')]:
        a,b = ([p['data'][arm][key] for p in pairs] for arm in arms)
        print(f'|{label}|{median(a):.3f}|{median(b):.3f}|{median(y-x for x,y in zip(a,b,strict=True)):+.3f}|')
    print('\n|회차|먼저 읽은 형식|ext4 최초 ms|레이어 최초 ms|두 볼륨 연결 및 ACTIVE 확인 s|')
    print('|---|---|---|---|---|')
    attached = {e['rep']:e['seconds'] for e in events if e['event']=='both-attached-active'}
    for p in pairs:
        d=p['data']
        print(f"|{p['rep']+1}|{next(iter(d))}|{d['ext4']['first_ms']:.3f}|{d['squashfs']['first_ms']:.3f}|{attached[p['rep']]:.3f}|")


if __name__ == '__main__':
    summarize(Path(sys.argv[1]))
