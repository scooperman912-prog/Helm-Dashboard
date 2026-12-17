"""Helm storage sizer — works out how much disk each app takes up.

Runs in its own small container (helm-sizer) as root with the host's / mounted
read-only, because app data is often owned by other users (www-data, postgres…)
that Helm's normal user can't read. It has no ports and no network beyond the
Docker socket proxy, and it only ever writes one file:

    JARVIS_DATA/storage_usage.json

How it attributes space:
  * Every container's writable bind mounts / volumes are measured with `du`.
  * Read-only mounts are ignored (reading data doesn't "take up" space), as is
    Helm itself, "/", top-level folders like /srv or /mnt, and system paths.
  * Containers are named by their compose project (immich_server +
    immich_machine_learning -> "immich"); standalone ones by container name.
  * A folder written by several apps (e.g. a media library shared by Jellyfin,
    Sonarr and Radarr) is shown once, listing all of them.
  * Nested folders are counted once: a parent's size excludes its children.
  * Docker's own images and container layers are shown as one item.
Results are grouped by filesystem (st_dev) so Helm can show them under the
right drive; anything not claimed shows as "Other" in the UI.

Rescans every STORAGE_SCAN_HOURS (default 6) or when Helm drops a
`storage_rescan` file in JARVIS_DATA.
"""
import os
import json
import time
import subprocess

DATA = os.environ.get("JARVIS_DATA", "/data")
OUT = os.path.join(DATA, "storage_usage.json")
TRIGGER = os.path.join(DATA, "storage_rescan")
HOST_ROOT = os.environ.get("HOST_ROOT", "/host/root").rstrip("/")
HOURS = float(os.environ.get("STORAGE_SCAN_HOURS", "6"))
SELF_PROJECT = os.environ.get("HELM_PROJECT", "helm")
IGNORE = {x.strip() for x in os.environ.get("STORAGE_IGNORE", "").split(",") if x.strip()}
DOCKER_ROOT = os.environ.get("DOCKER_DATA_ROOT", "/var/lib/docker")
SYSTEM_PREFIXES = ("/proc", "/sys", "/dev", "/run", "/var/run", "/etc", "/usr", "/lib", "/lib64",
                   "/bin", "/sbin", "/boot", "/tmp")


def log(*a):
    print(time.strftime("%H:%M:%S"), "[sizer]", *a, flush=True)


def host(p):
    return HOST_ROOT + p if HOST_ROOT else p


# ------------------------------------------------------------------ docker --
def containers():
    import docker
    base = os.environ.get("DOCKER_HOST")
    cl = docker.DockerClient(base_url=base, timeout=30) if base else docker.from_env()
    out = []
    for c in cl.api.containers(all=True):
        labels = c.get("Labels") or {}
        name = (c.get("Names") or ["?"])[0].lstrip("/")
        out.append({"name": name, "project": labels.get("com.docker.compose.project"),
                    "running": c.get("State") == "running", "mounts": c.get("Mounts") or []})
    return out


def usable(src):
    if not src or not src.startswith("/") or src == "/":
        return False
    if src.rstrip("/").count("/") < 2:          # /srv, /mnt, /home … too broad to attribute
        return False
    if any(src == p or src.startswith(p + "/") for p in SYSTEM_PREFIXES):
        return False
    if src == DOCKER_ROOT or src.startswith(DOCKER_ROOT + "/") and "/volumes/" not in src:
        return False
    return os.path.isdir(host(src))


def owners(cs):
    """host path -> set of app names writing to it"""
    own = {}
    for c in cs:
        if c["name"] in IGNORE or (c["project"] and c["project"] == SELF_PROJECT):
            continue
        for m in c["mounts"]:
            if not m.get("RW") or m.get("Type") not in ("bind", "volume"):
                continue
            src = (m.get("Source") or "").rstrip("/")
            if usable(src):
                own.setdefault(src, set()).add(c["project"] or c["name"])
    return own


# --------------------------------------------------------------------- du ---
_ionice = None


def du(path, exclude=()):
    global _ionice
    if _ionice is None:
        try:
            _ionice = subprocess.run(["ionice", "-c3", "true"], capture_output=True).returncode == 0
        except Exception:
            _ionice = False
    cmd = (["ionice", "-c3"] if _ionice else []) + ["nice", "-n", "19", "du", "-sx", "-B1"]
    cmd += [f"--exclude={e}" for e in exclude] + [path]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=4 * 3600)
        return int(r.stdout.split()[0])        # du still prints a total if some files were unreadable
    except Exception as e:
        log("du failed", path, e)
        return 0


# -------------------------------------------------------------------- scan --
def scan():
    t0 = time.time()
    cs = containers()
    own = owners(cs)
    paths = sorted(own)
    size = {p: du(host(p)) for p in paths}

    # nested folders: subtract each path's outermost children from it
    net = {}
    for p in paths:
        kids = [q for q in paths if q.startswith(p + "/")]
        outer = [q for q in kids if not any(q.startswith(k + "/") for k in kids)]
        net[p] = max(size[p] - sum(size[q] for q in outer), 0)

    # group paths with the same set of apps
    groups = {}
    for p in paths:
        key = tuple(sorted(own[p]))
        try:
            dev = os.stat(host(p)).st_dev
        except OSError:
            continue
        g = groups.setdefault((dev, key), {"apps": list(key), "paths": [], "bytes": 0})
        g["paths"].append(p)
        g["bytes"] += net[p]

    items = list(groups.items())
    # Docker's own images + container layers (named volumes are already counted above)
    droot = host(DOCKER_ROOT)
    if os.path.isdir(droot):
        b = du(droot, exclude=[os.path.join(droot, "volumes")])
        if b:
            items.append(((os.stat(droot).st_dev, ("docker",)),
                          {"apps": [], "label": "Docker images & containers", "paths": [DOCKER_ROOT], "bytes": b}))

    fs = {}
    for (dev, _), g in items:
        if g["bytes"] <= 0:
            continue
        fs.setdefault(str(dev), []).append(g)
    for v in fs.values():
        v.sort(key=lambda g: -g["bytes"])
    return {"generated": time.time(), "seconds": round(time.time() - t0, 1),
            "containers": len(cs), "filesystems": fs}


def write(obj):
    tmp = OUT + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.chmod(tmp, 0o644)
    os.replace(tmp, OUT)


def main():
    log(f"started; rescans every {HOURS:g} h")
    last = 0
    while True:
        due = time.time() - last >= HOURS * 3600
        if due or os.path.exists(TRIGGER):
            try:
                os.remove(TRIGGER)
            except OSError:
                pass
            try:
                prev = json.load(open(OUT)) if os.path.exists(OUT) else {}
            except Exception:
                prev = {}
            write({**prev, "scanning": True, "started": time.time()})
            try:
                res = scan()
                write(res)
                log(f"scan done in {res['seconds']}s")
            except Exception as e:
                log("scan failed:", e)
                write({**prev, "scanning": False, "error": str(e)})
            last = time.time()
        time.sleep(15)


if __name__ == "__main__":
    main()
