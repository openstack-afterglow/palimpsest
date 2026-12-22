"""Runs as root inside an SSH session. Prints one JSON document describing what that session sees."""
import hashlib
import json
import os
import pathlib
import stat
import subprocess
import time


def sh(command, timeout=120):
    p = subprocess.run(["bash", "-c", command], capture_output=True, text=True, errors="replace", timeout=timeout)
    return (p.stdout + p.stderr).strip()


def files():
    """Every file on the root filesystem (no other mounts): mode, owner, size, content hash."""
    root_dev, out = os.lstat("/").st_dev, {}
    for base, dirs, names in os.walk("/"):
        dirs[:] = [d for d in dirs if os.path.islink(os.path.join(base, d)) or os.lstat(os.path.join(base, d)).st_dev == root_dev]
        for name in dirs + names:
            path = os.path.join(base, name)
            try:
                s = os.lstat(path)
                if s.st_dev != root_dev:
                    continue
                kind = stat.S_IFMT(s.st_mode)
                content = ""
                if stat.S_ISLNK(s.st_mode):
                    content = os.readlink(path)
                elif stat.S_ISREG(s.st_mode) and s.st_size < 200 * 2**20:
                    with open(path, "rb") as f:
                        content = hashlib.file_digest(f, "sha256").hexdigest()
                out[path] = [oct(s.st_mode), s.st_uid, s.st_gid, s.st_size if kind == stat.S_IFREG else 0, content]
            except OSError as error:
                out[path] = ["error", type(error).__name__]
    return out


def proc_cost(pid):
    rollup = {}
    for line in pathlib.Path(f"/proc/{pid}/smaps_rollup").read_text().splitlines()[1:]:
        k, v = line.split(":")
        rollup[k] = int(v.split()[0])
    stat_ = pathlib.Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return {"pss_kb": rollup["Pss"], "rss_kb": rollup["Rss"], "private_kb": rollup["Private_Clean"] + rollup["Private_Dirty"],
            "threads": int(stat_[17]), "cpu_ticks": int(stat_[11]) + int(stat_[12]),
            "ns_mnt": os.readlink(f"/proc/{pid}/ns/mnt"), "ns_pid": os.readlink(f"/proc/{pid}/ns/pid"),
            "ns_net": os.readlink(f"/proc/{pid}/ns/net"), "root": os.readlink(f"/proc/{pid}/root")}


view = {
    "uptime_s": float(open("/proc/uptime").read().split()[0]),
    "os": sh("cat /etc/os-release"), "kernel": sh("uname -a | cut -d' ' -f3-"), "cmdline": sh("sed 's/root=[^ ]*//' /proc/cmdline"),
    "pid1": sh("cat /proc/1/comm; readlink /proc/1/exe"),
    "root_mount": sh("findmnt -no SOURCE,FSTYPE,OPTIONS /"),
    "mounts": sh("findmnt -rno TARGET,FSTYPE,SOURCE"), "losetup": sh("losetup -a"), "lsblk": sh("lsblk -o NAME,SIZE,TYPE,MOUNTPOINTS"),
    "df": sh("df -B1 --output=target,used,avail /"), "free": sh("free -k"),
    "packages": sh("dpkg-query -W -f '${Package} ${Version} ${Status}\\n'"), "snaps": sh("snap list 2>/dev/null"),
    "running": sh("systemctl list-units --type=service --state=running --no-legend --plain | awk '{print $1}'"),
    "failed": sh("systemctl list-units --failed --no-legend --plain"), "system_state": sh("systemctl is-system-running"),
    "enabled": sh("systemctl list-unit-files --state=enabled --no-legend | awk '{print $1}'"),
    "listen": sh("ss -Htulnp | awk '{print $1,$5,$7}'"), "modules": sh("lsmod | awk 'NR>1{print $1}' | sort"),
    "users": sh("cat /etc/passwd"), "sysctl": sh("sysctl -a 2>/dev/null"), "routes": sh("ip route"), "addr": sh("ip -br a"),
    "processes": sh("ps -eo user,args --no-headers | grep -v '\\['"), "cloud_init": sh("cloud-init status --long"),
    "ssh_session": sh("ps -o ppid= -p $PPID; readlink /proc/self/ns/mnt /proc/1/ns/mnt /proc/self/root"),
    "ls_root": sh("ls -la / | awk '{print $1,$3,$4,$9,$10,$11}'"),
}
pid = sh("systemctl show -p MainPID --value palimpsest-instance.service")
if pid.isdigit() and int(pid):
    children = sh(f"pgrep -P {pid}").split()
    app = children[0]
    before, t = proc_cost(pid), time.time()
    time.sleep(60)
    after = proc_cost(pid)
    view["hub"] = {
        "unit": sh("systemctl cat palimpsest-instance.service"), "status": sh("systemctl status palimpsest-instance.service --no-pager | head -25"),
        "runner": after, "runner_cpu_s_in_60s": (after["cpu_ticks"] - before["cpu_ticks"]) / os.sysconf("SC_CLK_TCK"), "app": proc_cost(app),
        "cgroup_memory": sh("cat /sys/fs/cgroup/system.slice/palimpsest-instance.service/memory.{current,peak}; "
                            "grep -E '^(anon|file|kernel|slab) ' /sys/fs/cgroup/system.slice/palimpsest-instance.service/memory.stat"),
        "state_dir": sh("ls -la /var/lib/palimpsest-instance; du -sb --apparent-size /var/lib/palimpsest-instance/* 2>/dev/null; "
                        "du -s -B1 /var/lib/palimpsest-instance/writable.ext4"),
        "merged_from_ssh": sh("ls -la /var/lib/palimpsest-instance/merged"),
        "non_root": sh("runuser -u ubuntu -- ls /var/lib/palimpsest-instance; runuser -u ubuntu -- which layer-tool; echo rc=$?"),
        "layer_tool_from_ssh": sh("which layer-tool; ls -l /usr/local/bin/layer-tool /opt/e2e"),
        "port_from_ssh": sh("curl -s -m 5 http://127.0.0.1:8080/"),
        "app_visible_in_ps": sh(f"ps -o pid,ppid,user,args -p {pid},{app}"),
        "app_mounts": sh(f"nsenter -t {pid} -m findmnt -rno TARGET,FSTYPE,SOURCE | grep palimpsest"),
        "app_view": sh(f"nsenter -t {pid} -m chroot /var/lib/palimpsest-instance/merged /bin/sh -c "
                       "'grep PRETTY /etc/os-release; which layer-tool; layer-tool; ls /; ls /opt/e2e; ls /home; which systemctl bash apt; "
                       "echo HOSTNAME=$(hostname); echo NPROC=$(ls -d /proc/[0-9]* | wc -l); cat /proc/1/comm'"),
    }
    # Writes on either side: does the other side see them?
    sh("echo base > /srv/written-by-ssh")
    view["hub"]["write_isolation"] = sh(
        f"M=/var/lib/palimpsest-instance/merged; nsenter -t {pid} -m chroot $M /bin/sh -c 'ls /srv; echo app > /srv/written-by-app; ls /srv'; "
        "echo '-- ssh side'; ls /srv")
view["files"] = files()
print(json.dumps(view))
