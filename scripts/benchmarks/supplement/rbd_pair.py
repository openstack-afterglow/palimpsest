"""B1 storage-only comparison. One private ext4 dataset and one SquashFS dataset.

Paired fresh CPU guests, not a bootable OS or CUDA readiness comparison.
Each mutation is attempted once; unresolved outcomes require manual reconciliation.
"""
import base64
import hashlib
import json
import os
import random
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

import openstack

PROJECT = 'a4da5d82465b44d5afda1dc0388b687d'
BASE = '2a57a904-fc77-46e6-851a-148e8cb0ca98'
NETWORK = 'd28b092d-71aa-44e5-83ef-2d2ea1c8f3ce'
FLAVOR = 'b9d8422a-ef0a-47e5-9e55-3cb01c7f0d68'
TYPE = 'a8075c40-bb0e-4d23-bb63-c1174397e0f5'
ARMS = ('ext4', 'squashfs')
GUEST = r'''
import hashlib,json,subprocess,time,os,sys
from pathlib import Path

def sh(*args):
    return subprocess.check_output(args, text=True).strip()

def measure(kind,vid):
    disks=json.loads(sh('lsblk','-Jb','-o','NAME,TYPE,SIZE,SERIAL,RO,MOUNTPOINT'))['blockdevices']
    disk,=[d for d in disks if d['serial'] in {vid,vid[:20],vid.replace('-','')[:20],vid.replace('-','')}]
    if disk['type']!='disk' or int(disk['size'])!=2**30 or disk['mountpoint'] or disk.get('children'):
        raise RuntimeError('unexpected device geometry or mount')
    dev='/dev/'+disk['name']
    device_ro=sh('blockdev','--getro',dev)
    stat=Path('/sys/class/block')/disk['name']/'stat'
    def writes():
        counters=stat.read_text().split()
        return [int(counters[i]) for i in (4,6,11,13)]
    before=writes()
    base=Path('/run')/kind
    base.mkdir()
    lower=base/'lower'; lower.mkdir()
    root=lower
    if kind=='squashfs':
        root=base/'view';root.mkdir()
        for d in ('upper','work'):(base/d).mkdir()
    os.sync();Path('/proc/sys/vm/drop_caches').write_text('3')
    start=time.monotonic_ns()
    sh('mount','-t',kind,'-o','ro,nodev,nosuid,noexec'+(',noload' if kind=='ext4' else ''),dev,str(lower))
    if kind=='squashfs':
        sh('mount','-t','overlay','overlay','-o',f'lowerdir={lower},upperdir={base}/upper,workdir={base}/work,nodev,nosuid,noexec',str(root))
    mounted=time.monotonic_ns()
    if 'ro' not in sh('findmnt','-no','OPTIONS','--mountpoint',str(lower)).split(','):
        raise RuntimeError('lower mount not read-only')
    read_start=time.monotonic_ns()
    times=[]
    for _ in range(2):
        h=hashlib.sha256();n=0
        for i in range(256):
            data=(root/f'f{i:03}').read_bytes();n+=len(data);h.update(data)
        if n!=67108864 or h.hexdigest()!=expected:raise RuntimeError('payload mismatch')
        times.append(time.monotonic_ns())
    options=sh('findmnt','-no','OPTIONS','--mountpoint',str(lower)).split(',')
    if 'ro' not in options:raise RuntimeError('lower mount not read-only')
    if root!=lower:sh('umount',str(root))
    sh('umount',str(lower))
    after=writes()
    if before!=after or any(after):raise RuntimeError('unexpected device writes or discards')
    return dict(volume=vid,device_ro=device_ro,lower_ro=True,writes=after,sha256=h.hexdigest(),size=n,mount_ms=(mounted-start)/1e6,first_ms=(times[0]-read_start)/1e6,warm_ms=(times[1]-times[0])/1e6)

try:
    rows={k:measure(k,v) for k,v in pairs}
    print('PAIR-'+marker+' '+json.dumps(rows),file=open('/dev/console','w'))
except Exception as exc:
    print('FAIL-'+marker+' '+type(exc).__name__+': '+str(exc)[:120],file=open('/dev/console','w'));raise
'''


def ceph(*args):
    command = 'sudo -n docker exec cinder_volume ' + ' '.join(args)
    raw = subprocess.check_output(['ssh', '-oBatchMode=yes', '-oStrictHostKeyChecking=yes', 'wireguard-dmslab',
                                   'ssh -oBatchMode=yes -oStrictHostKeyChecking=yes dms-controller1 ' + repr(command)], timeout=45)
    return json.loads(raw)


def health(*, extra_warnings=()):
    status = ceph('ceph', '--id', 'cinder', 'status', '-f', 'json')
    checks = sorted(status['health']['checks'])
    states = status['pgmap']['pgs_by_state']
    osds = status['osdmap']
    if (
        status['health']['status'] not in {'HEALTH_OK', 'HEALTH_WARN'}
        or set(checks) - {'BLUESTORE_SLOW_OP_ALERT', 'PG_NOT_DEEP_SCRUBBED', *extra_warnings}
        or not states
        or any(x['state_name'] != 'active+clean' for x in states)
        or not 0 < osds['num_osds'] == osds['num_up_osds'] == osds['num_in_osds']
    ):
        raise RuntimeError(f"Ceph health changed: {checks}; PG states {states}")
    return checks


def wait_health(*, extra_warnings=(), seconds=1800, interval=120):
    """Re-observe a degraded cluster (2026-12-18: transient SLOW_OPS/laggy PGs) before giving up.

    Read-only; no cloud mutation happens while waiting. Raises the last refusal after `seconds`.
    """
    end = time.monotonic() + seconds
    while True:
        try:
            return health(extra_warnings=extra_warnings)
        except (RuntimeError, subprocess.SubprocessError):
            if time.monotonic() + interval > end:
                raise
            time.sleep(interval)


def build(out):
    src = out / 'tree'
    src.mkdir()
    h = hashlib.sha256()
    rng = random.Random(20261216)
    for i in range(256):
        data = rng.randbytes(262144)
        h.update(data)
        (src / f'f{i:03}').write_bytes(data)
    subprocess.run(['/opt/homebrew/opt/e2fsprogs/sbin/mke2fs', '-t', 'ext4', '-q', '-d', str(src),
                    '-E', 'lazy_itable_init=0,lazy_journal_init=0', str(out/'ext4.raw'), '96M'], check=True)
    subprocess.run(['mksquashfs', str(src), str(out/'squashfs.raw'), '-comp', 'zstd', '-Xcompression-level', '3',
                    '-noappend', '-no-exports', '-no-xattrs', '-all-root', '-no-progress', '-quiet'], check=True)
    return h.hexdigest()


def _transient():
    import keystoneauth1.exceptions as ka
    import requests

    return (ka.connection.ConnectionError, ka.http.GatewayTimeout, ka.http.BadGateway,
            ka.http.ServiceUnavailable, requests.exceptions.ConnectionError)


TRANSIENT = _transient()


def until(fn, target, seconds=600):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            obj = fn()
        except TRANSIENT:  # a brief API/network outage is re-observed, never treated as a state
            time.sleep(10)
            continue
        if obj.status.lower() == target:
            return obj
        if obj.status.lower() in ('error', 'killed', 'error_deleting'):
            raise RuntimeError(obj.status)
        time.sleep(2)
    raise TimeoutError(target)


def absence(get, identity):
    for _ in range(120):
        try:
            get(identity)
        except openstack.exceptions.NotFoundException:
            return
        except TRANSIENT:
            time.sleep(10)
            continue
        time.sleep(3)
    raise TimeoutError('absence not verified')


def run(out):
    os.umask(0o077)
    out.mkdir(mode=0o700, exist_ok=False)
    marker = 'b1-' + uuid.uuid4().hex[:12]
    ledger = out / 'events.jsonl'

    def record(event, **data):
        with ledger.open('a') as f:
            print(json.dumps(dict(event=event, marker=marker, timestamp=time.time(), **data)), file=f, flush=True)
            os.fsync(f.fileno())

    expected = build(out)
    c = openstack.connect(connect_retries=8, cloud='openstack', verify=True, interface='public', api_timeout=60)
    c.authorize()
    if c.current_project_id != PROJECT or c.compute.get_flavor(FLAVOR).name != 'cpu.4c_8g':
        raise RuntimeError('scope mismatch')
    record('begin', sha256=expected, health=health())
    images = {}
    vm = None
    volumes = {}
    results = []

    releasing = False

    def release():
        nonlocal vm, releasing
        releasing = True
        if vm:
            s = c.compute.get_server(vm)
            if s.project_id != PROJECT or s.metadata.get('palimpsest_proof') != marker or s.name != marker:
                raise RuntimeError('server ownership')
            record('delete-server', id=vm)
            c.compute.delete_server(vm, ignore_missing=False)
            absence(c.compute.get_server, vm)
            record('absent', id=vm)
            vm = None
        for name, vid in list(volumes.items()):
            v = until(lambda vid=vid: c.block_storage.get_volume(vid), 'available')
            if v.attachments or v.name != name or v.metadata.get('palimpsest_proof') != marker or v.project_id != PROJECT:
                raise RuntimeError('volume ownership')
            record('delete-volume', id=vid)
            c.block_storage.delete_volume(vid, ignore_missing=False)
            absence(c.block_storage.get_volume, vid)
            record('absent', id=vid)
            del volumes[name]
        releasing = False

    try:
        for arm in ARMS:
            name = marker + '-' + arm
            path = out / (arm + '.raw')
            record('image-intent', name=name)
            response = c.image.post('/images', json=dict(name=name, visibility='private', disk_format='raw', container_format='bare', tags=[marker]))
            response.raise_for_status()
            iid = str(uuid.UUID(response.json()['id']))
            images[arm] = iid
            record('image', id=iid, name=name)
            with path.open('rb') as stream:
                c.image.put('/images/' + iid + '/file', data=stream, headers={'Content-Type': 'application/octet-stream'}).raise_for_status()
            image = until(lambda iid=iid: c.image.get_image(iid), 'active')
            with path.open('rb') as f:
                if image.owner != PROJECT or image.visibility != 'private' or image.disk_format != 'raw' or image.size != path.stat().st_size or hashlib.file_digest(f, image.hash_algo).hexdigest() != image.hash_value:
                    raise RuntimeError('image binding')
            record('verified-image', id=iid, bytes=image.size, digest=image.hash_value)
        for rep in range(5):
            if time.time() > 1797368400:
                raise RuntimeError('stop before maintenance')
            record('round', rep=rep, health=health())
            order = ARMS[::1 if rep % 2 == 0 else -1]
            pair = {}
            ids = {}
            for arm in ('boot', *order):
                iid = BASE if arm == 'boot' else images[arm]
                name = f'{marker}-{rep}-{arm}'
                record('volume-intent', name=name, image=iid)
                start = time.monotonic()
                v = c.block_storage.create_volume(name=name, imageRef=iid, size=20 if arm=='boot' else 1,
                                                  volume_type=TYPE, metadata={'palimpsest_proof':marker})
                vid = str(uuid.UUID(v.id))
                ids[arm] = volumes[name] = vid
                record('volume', name=name, id=vid)
                v = until(lambda vid=vid: c.block_storage.get_volume(vid), 'available')
                elapsed = time.monotonic() - start
                if v.project_id != PROJECT or v.attachments or v.volume_type != 'ceph_hdd':
                    raise RuntimeError('volume binding')
                if arm != 'boot':
                    key = 'volumes/volume-' + vid
                    info = ceph('rbd','--id','cinder','info',key,'--format','json')
                    parent = info.get('parent') or {}
                    record('parent', id=vid, parent=parent)
                    if parent.get('pool') != 'images' or parent.get('image') != iid or not parent.get('snapshot'):
                        raise RuntimeError('direct RBD clone not established')
                    usage = ceph('rbd','--id','cinder','du',key,'--format','json')
                    c.block_storage.set_volume_readonly(vid, True)
                    if str(c.block_storage.get_volume(vid).metadata.get('readonly')).lower() != 'true':
                        raise RuntimeError('not readonly')
                    pair[arm] = dict(create_s=elapsed,parent=parent,du=usage)
            code = f'marker={marker!r}\nexpected={expected!r}\npairs={[(k,ids[k]) for k in order]!r}\n' + GUEST
            user_data = '#cloud-config\n' + json.dumps({'write_files':[{'path':'/opt/b1.py','permissions':'0600','content':code}], 'runcmd':[['python3','/opt/b1.py']]})
            bdm = [dict(uuid=vid,source_type='volume',destination_type='volume',boot_index=0 if arm=='boot' else -1,delete_on_termination=False) for arm,vid in ids.items()]
            record('server-intent', rep=rep)
            requested=time.monotonic()
            s = c.compute.create_server(name=marker, flavor_id=FLAVOR, networks=[{'uuid':NETWORK}], metadata={'palimpsest_proof':marker},
                                        user_data=base64.b64encode(user_data.encode()).decode(), block_device_mapping=bdm)
            vm = s.id
            record('server', id=vm)
            s = until(lambda vm=vm: c.compute.get_server(vm), 'active')
            if {v['id'] for v in s.attached_volumes} != set(ids.values()):
                raise RuntimeError('attachment mismatch')
            record('both-attached-active',rep=rep,seconds=time.monotonic()-requested)
            for _ in range(60):
                text = c.compute.get_server_console_output(vm, length=100)['output']
                match = re.search(r'(PAIR|FAIL)-'+marker+r' ([^\r\n]+)',text)
                if match:
                    record('guest-result',rep=rep,status=match[1],detail=match[2][:120] if match[1]=='FAIL' else '')
                    if match[1]=='FAIL':
                        raise RuntimeError('guest: '+match[2][:60])
                    rows = json.loads(match[2])
                    break
                time.sleep(8)
            else:
                raise TimeoutError('guest evidence missing')
            for arm in order:
                if rows[arm]['sha256'] != expected or rows[arm]['volume'] != ids[arm] or rows[arm]['size'] != 67108864:
                    raise RuntimeError('guest evidence mismatch')
                pair[arm].update(rows[arm])
            record('pair', rep=rep, data=pair, host=s.host_id)
            results.append(pair)
            release()
    finally:
        if not releasing:
            release()
            for arm,iid in images.items():
                img = c.image.get_image(iid)
                if img.owner != PROJECT or img.name != marker+'-'+arm or marker not in img.tags:
                    raise RuntimeError('image ownership')
                record('delete-image',id=iid)
                c.image.delete_image(iid,ignore_missing=False)
                absence(c.image.get_image,iid)
                record('absent',id=iid)
    (out/'results.json').write_text(json.dumps(results,indent=2))


if __name__ == '__main__':
    run(Path(sys.argv[1]))
