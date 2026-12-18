#!/usr/bin/env python3
"""tp-gpu project environments. Used by tp: tp env, and before tp run, tp bg and tp sh.

A project lists what it needs at its root: requirements.txt (Python packages, PyPI wheels only)
and apt.txt (Ubuntu packages). tp env resolves them on this server against what the container
already has (Python packages with a pip of a fixed version, RESOLVER, which reads only their
metadata), downloads every file here (~/.cache/tp/env) and checks its SHA-256, sends the files
to the container (<TP_BASE>/.tp-cache/env) and builds the project's own environment there
(<project>/.tp/env/<id>): wheels go into a venv that still sees the container's packages, and
Ubuntu packages are unpacked into root/ without running their maintainer scripts and without
root rights. Nothing else in the container changes and the GPU server is not touched.
A new environment is checked before anything uses it (libraries, versions, imports, pip check,
a gcc that tp env installed, and the project's own tp-env-check.sh if it has one, where any line
or command of a pipeline that fails fails the check); if it fails it is removed again and
the environment in use stays as it was. So it does when tp env stops on this server (Ctrl-C, the
task is stopped, the connection drops): the container stops installing and checking as well.
Wheels built for a newer CUDA major version than the container's GPU driver supports stop tp env
before anything is downloaded (a newer minor version only gets a note).
tp-env.lock records the exact versions and checksums; it belongs in Git.

  tp-env.py check-local <root> run|bg|sh     offline: print the environment id tp should use
  tp-env.py env <root> <rdir> <tp_base> <tp_host> <tp_ssh> [--check] [--yes]
"""
import base64
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import zlib

FORMAT = 1
BUILDER = "3"               # bump when the container-side build or its checks change: environments are rebuilt
LOCK = "tp-env.lock"
REQ = "requirements.txt"
APT = "apt.txt"
CHECK = "tp-env-check.sh"   # optional: the project's own check, run with bash -e -o pipefail in every new environment
SPECS = (REQ, APT)
MB = 1024 * 1024
CHECK_MAX = 64 * 1024
GUARD = 500 * MB            # downloads or transfers above this need --yes
RESERVE = 1024 * MB         # this server keeps at least this much disk free after downloading
KEEP_DAYS = 60              # cached files unused this long are deleted, here and in the container
# Tests point these at this server; nobody else needs them.
BASE_PY = os.environ.get("TP_ENV_PYTHON") or "/opt/venv/bin/python3"
DPKG = os.environ.get("TP_ENV_DPKG") or "/var/lib/dpkg/status"
CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "tp" / "env"
LAUNCHPAD = "https://launchpad.net/ubuntu/+archive/primary/+files/"
# The pip that resolves requirements.txt (not this server's pip): from 25.3 on, pip install --dry-run reads the
# metadata file a package index publishes next to each wheel (PEP 658, PyPI and the PyTorch index do) instead of
# downloading the wheel, and one fixed version gives the same report everywhere. Downloaded once into CACHE/tools
# from PyPI and checked against this SHA-256 (PyPI's) before every use. It needs Python 3.10 or later.
RESOLVER = {"version": "26.2.2", "file": "pip-26.2.2-py3-none-any.whl", "size": 1819850,
            "sha256": "fd7f4dfa8190e014013b9f08f3e973f4e4c26ffd179a204895533a7254813a70",
            "url": "https://files.pythonhosted.org/packages/3f/06/3e4420302363fbb71be3c7f35ce042f54bfca330e3e66b3a2e3c4cca579f/"
                   "pip-26.2.2-py3-none-any.whl"}
SKIP = ("libc6", "libc-bin")  # the container's C library stays: its ld.so must match it
AGENT = {"User-Agent": "tp-env"}

NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?\Z")
VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+!_-]*\Z")
SHA = re.compile(r"[0-9a-f]{64}\Z")
WHEEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+!-]*\.whl\Z")
DEB = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+~-]*\.deb\Z")
ENV_ID = re.compile(r"[0-9a-f]{16}\Z")
OP = r"(?:===|~=|==|!=|<=|>=|<|>)\s*[A-Za-z0-9.*+!_-]+"
REQUIREMENT = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?\s*"
                         r"(?:\[\s*[A-Za-z0-9._-]+(?:\s*,\s*[A-Za-z0-9._-]+)*\s*\])?\s*"
                         r"(?:" + OP + r"(?:\s*,\s*" + OP + r")*)?\s*"
                         r"(?:;[A-Za-z0-9_.<>=!~'\"() \t-]*)?\Z")
INDEX = re.compile(r"(-i|--index-url)(?:\s*=\s*|\s+)(\S+)\Z")
HTTPS = re.compile(r"https://[A-Za-z0-9.-]+(?::\d+)?(?:/[A-Za-z0-9._~%/+-]*)?\Z")
APT_WORD = re.compile(r"[a-z0-9][a-z0-9+.-]+(?:=[0-9][A-Za-z0-9.+~:-]*)?\Z")
INST = re.compile(r"Inst (\S+) (?:\[([^\]]*)\] )?\((\S+) (.*?) ?\[([^\]]+)\]\)")


class Stop(Exception):
    """Print a message (unless empty) and exit with a code: 1 failure, 2 usage, 3 refused, 255 unreachable."""

    def __init__(self, message, code=1):
        super().__init__(message)
        self.code = code


def say(message, err=True):
    print("tp: " + message, file=sys.stderr if err else sys.stdout, flush=True)


def human(n):
    """Same units as tp's human(): powers of 1024."""
    units = ("B", "KB", "MB", "GB", "TB")
    b, i = float(n), 0
    while b >= 1024 and i < len(units) - 1:
        b /= 1024
        i += 1
    return "%d %s" % (b, units[i]) if i == 0 else "%.1f %s" % (b, units[i])


def norm(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def uncomment(line):
    """pip's rule: # at the start of a line or after whitespace starts a comment."""
    m = re.search(r"(?:^|\s)#", line)
    return (line[:m.start()] if m else line).strip()


def parse_requirements(text):
    reqs, opts, errors = [], [], []
    for no, raw in enumerate(text.splitlines(), 1):
        line = uncomment(raw)
        if not line:
            continue
        if line.startswith("-"):
            m = INDEX.match(line)
            if m and HTTPS.match(m.group(2)) and not opts:
                opts.append(("--index-url", m.group(2)))
            elif m and HTTPS.match(m.group(2)):
                errors.append(f"{REQ} 第 {no} 行：只能有一個 --index-url：{raw.strip()}")
            elif re.match(r"--extra-index-url\b", line):
                errors.append(f"{REQ} 第 {no} 行：不接受 --extra-index-url（兩個套件庫混用時，同名套件誰的版本號高就用誰的，"
                              f"可能被冒用）；要用 PyTorch 等其他套件庫時改寫 --index-url，所有套件都只從那裡裝：{raw.strip()}")
            else:
                errors.append(f"{REQ} 第 {no} 行：選項只接受 --index-url，網址要是 https、不含帳號密碼：{raw.strip()}")
            continue
        if REQUIREMENT.match(line):
            reqs.append(line)
        else:
            errors.append(f"{REQ} 第 {no} 行：只接受 PyPI 套件名稱加版本條件（例如 numpy==2.3.5），"
                          f"不接受網址、本機路徑、-e、-r、--hash：{raw.strip()}")
    return reqs, opts, errors


def parse_apt(text):
    words, errors = [], []
    for no, raw in enumerate(text.splitlines(), 1):
        for word in uncomment(raw).split():
            if APT_WORD.match(word):
                words.append(word)
            else:
                errors.append(f"{APT} 第 {no} 行：「{word}」不是 Ubuntu 套件名稱"
                              f"（一行一個或用空白分開，例如 gcc，或指定版本 gcc=4:13.2.0-7ubuntu1）")
    return words, errors


def spec_hash(root):
    h = hashlib.sha256()
    for name in SPECS + (CHECK,):
        h.update(name.encode() + b"\0")
        try:
            h.update(b"1" + (root / name).read_bytes())
        except FileNotFoundError:
            h.update(b"0")
        h.update(b"\0")
    return h.hexdigest()


def lock_id(lock):
    body = {"base": lock["base"]["fingerprint"],
            "pip": [[e["name"], e["version"], e["sha256"]] for e in lock["pip"]],
            "apt": [[e["name"], e["version"], e["arch"], e["sha256"]] for e in lock["apt"]]}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]


def env_id(lock):
    """The environment's directory in the container: what the lock lists, built by this version of the build steps.
    A new BUILDER gives every lock a new directory, so environments are rebuilt and checked without re-resolving."""
    return hashlib.sha256(f"{BUILDER}:{lock['id']}".encode()).hexdigest()[:16]


def entry_ok(kind, e):
    url = urllib.parse.urlsplit(e["url"])
    ok = (NAME.match(e["name"]) and VERSION.match(e["version"].replace(":", "").replace("~", ""))
          and SHA.match(e["sha256"]) and isinstance(e["size"], int) and e["size"] >= 0)
    if kind == "pip":
        return bool(ok and WHEEL.match(e["file"]) and url.scheme == "https")
    return bool(ok and DEB.match(e["file"]) and url.scheme in ("http", "https")
                and isinstance(e["installed"], int) and re.fullmatch(r"[a-z0-9-]+", e["arch"]))


def read_lock(root):
    """(lock, None), (None, None) when there is no lock, or (None, problem)."""
    try:
        data = json.loads((root / LOCK).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError) as e:
        return None, f"{LOCK} 讀不到或不是 JSON（{e}）"
    try:
        skipped = data.get("skipped", [])
        ok = (data["format"] == FORMAT and SHA.match(data["spec"]) and isinstance(data["base"]["fingerprint"], str)
              and all(entry_ok("pip", e) for e in data["pip"]) and all(entry_ok("apt", e) for e in data["apt"])
              and isinstance(skipped, list)
              and all(isinstance(s.get(k), str) for s in skipped for k in ("name", "container", "candidate"))
              and data["id"] == lock_id(data))
    except (KeyError, TypeError, AttributeError):
        ok = False
    if not ok:
        return None, f"{LOCK} 的格式不對或被手動改過"
    return data, None


def check_local(args):
    if len(args) != 2 or args[1] not in ("run", "bg", "sh"):
        raise Stop("用法：tp-env.py check-local <專案根目錄> run|bg|sh", 2)
    root, mode = Path(args[0]), args[1]
    specs = [n for n in SPECS if (root / n).exists()]
    if not specs and not (root / LOCK).exists():
        return 0
    lock, problem = read_lock(root)
    if lock and specs and lock["spec"] == spec_hash(root):
        print(env_id(lock))
        return 0
    if not specs:
        why = f"專案根目錄沒有 {REQ}、{APT}，卻有 {LOCK}"
    elif problem:
        why = problem
    elif not lock:
        why = f"{'、'.join(specs)} 還沒用 tp env 裝進容器"
    else:
        named = specs + ([CHECK] if (root / CHECK).exists() else [])
        why = f"{'、'.join(named)} 在上次 tp env 之後改過"
    if mode == "sh":
        if lock and specs:
            say(f"{why}；這次先用上次 tp env 裝好的環境（要更新請執行 tp env）。")
            print(env_id(lock))
        else:
            say(f"{why}；這次不使用套件環境（要使用請先執行 tp env）。")
        return 0
    raise Stop(f"{why}，容器裡的套件環境不是最新的：先執行 tp env，未執行。", 3)


# ---------------------------------------------------------------- container side
# These run in the container with its Python (BASE_PY -I, script on stdin). ARGS comes first.

COMMON = r'''
import json, os, re, subprocess, sys
A = json.loads(ARGS)
for _s in (sys.stdout, sys.stderr):
    _s.reconfigure(encoding="utf-8", errors="replace")

def probe_paths():
    # The dpkg database and every directory on the container Python's path: when one of them changes,
    # the administrator rebuilt the image or added packages, and the environment must be checked again.
    paths = [A["dpkg"]]
    for p in sys.path:
        if p and os.path.isdir(p) and p not in paths:
            paths.append(p)
    return paths

def probe_text(paths):
    # activate.sh runs the same stat command and compares its output with this text.
    r = subprocess.run(["stat", "-c", "%s %Y", "--"] + paths, stdin=subprocess.DEVNULL,
                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    return r.stdout.decode("utf-8", "replace").rstrip("\n")
'''

PROBE = r'''
import base64, hashlib, platform, shutil, stat, sysconfig, zlib
from importlib import metadata

def norm(name):
    return re.sub(r"[-_.]+", "-", name).lower()

def distributions():
    out = {}
    for d in metadata.distributions():
        try:
            md = d.metadata
            name, version = md["Name"], d.version
        except Exception:
            continue
        if not name or not version or norm(name) in out:
            continue
        out[norm(name)] = {"name": name, "version": version, "requires": list(d.requires or []),
                           "requires_python": md.get("Requires-Python") or "",
                           "extras": list(md.get_all("Provides-Extra") or [])}
    return out

def installed(text):
    found = []
    for para in text.split("\n\n"):
        f = {}
        for line in para.splitlines():
            if line[:1] not in (" ", "\t") and ":" in line:
                k, _, v = line.partition(":")
                f[k] = v.strip()
        if f.get("Package") and f.get("Status", "").split()[-1:] == ["installed"]:
            found.append("%s:%s=%s" % (f["Package"], f.get("Architecture", ""), f.get("Version", "")))
    return sorted(found)

status = open(A["dpkg"], "rb").read()
dists = distributions()
h = hashlib.sha256()
h.update(("python %s\n" % platform.python_version()).encode())
for k in sorted(dists):
    h.update(("dist %s %s\n" % (k, dists[k]["version"])).encode())
for p in installed(status.decode("utf-8", "replace")):
    h.update(("deb %s\n" % p).encode())
osr = {}
try:
    with open("/etc/os-release", encoding="utf-8") as f:
        for line in f:
            k, _, v = line.rstrip("\n").partition("=")
            osr[k] = v.strip().strip('"')
except OSError:
    pass
try:
    arch = subprocess.run(["dpkg", "--print-architecture"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True).stdout.strip()
except OSError:
    arch = ""
cache = {}
for kind in ("pip", "apt"):
    d = os.path.join(A["cache"], kind)
    try:
        names = os.listdir(d)
    except OSError:
        names = []
    for n in names:
        try:
            st = os.lstat(os.path.join(d, n))
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            cache[kind + "/" + n] = st.st_size
envs = {}
edir = os.path.join(A["rdir"], ".tp", "env")
try:
    names = os.listdir(edir)
except OSError:
    names = []
current = probe_text(probe_paths())
def read(p):
    try:
        with open(p, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None
for n in names:
    if re.fullmatch(r"[0-9a-f]{16}", n):
        ready = (read(os.path.join(edir, n, "ready")) or "").strip() == n
        envs[n] = {"ready": ready, "probe_ok": ready and read(os.path.join(edir, n, "probe")) == current}

def driver_cuda():
    # The newest CUDA version the GPU driver supports, from the driver library itself; "" without a GPU driver.
    if A.get("driver_cuda") is not None:        # tests
        return A["driver_cuda"]
    try:
        import ctypes
        v = ctypes.c_int(0)
        if ctypes.CDLL("libcuda.so.1").cuDriverGetVersion(ctypes.byref(v)) == 0 and v.value > 0:
            return "%d.%d" % (v.value // 1000, v.value % 1000 // 10)
    except Exception:
        pass
    return ""

where = A["rdir"] if os.path.isdir(A["rdir"]) else A["base"]
out = {"python": platform.python_version(), "libc": " ".join(platform.libc_ver()), "machine": platform.machine(),
       "os": {k: osr.get(k, "") for k in ("ID", "VERSION_ID", "VERSION_CODENAME")}, "dpkg_arch": arch,
       "multiarch": sysconfig.get_config_var("MULTIARCH") or "", "dists": dists, "fingerprint": h.hexdigest(),
       "cache": cache, "envs": envs, "free": shutil.disk_usage(where).free, "driver_cuda": driver_cuda()}
if A["want_status"]:
    out["status_z"] = base64.b64encode(zlib.compress(status, 9)).decode()
print("TP-ENV-JSON:" + json.dumps(out))
'''

BUILD = r'''
import errno, fcntl, hashlib, select, shlex, shutil, signal, site, stat, sysconfig, tarfile, threading, time
from concurrent.futures import ThreadPoolExecutor
from importlib import machinery

# Messages go to stderr; stdout carries only the result line for tp env on the other server.
def say(msg):
    try:
        print("tp: " + msg, file=sys.stderr, flush=True)
    except OSError:     # tp env on the other side has gone: finish anyway, the next tp env checks the result
        pass

def result(ok, **more):
    more["ok"] = ok
    try:
        print("TP-ENV-RESULT:" + json.dumps(more), flush=True)
    except OSError:
        pass

def fail(msg, code=1):
    say(msg)
    sys.exit(code)

def human(n):
    b, i, units = float(n), 0, ("B", "KB", "MB", "GB", "TB")
    while b >= 1024 and i < 4:
        b /= 1024
        i += 1
    return "%d %s" % (b, units[i]) if i == 0 else "%.1f %s" % (b, units[i])

def q(s):
    return "'" + s.replace("'", "'\\''") + "'"

EID = A["id"]
ENVS = os.path.join(A["rdir"], ".tp", "env")
ENV = os.path.join(ENVS, EID)
ROOT = os.path.join(ENV, "root")
VENV = os.path.join(ENV, "venv")
CACHE = A["cache"]
TRIPLET = sysconfig.get_config_var("MULTIARCH") or "x86_64-linux-gnu"
MERGED = {"bin": "usr/bin", "sbin": "usr/sbin", "lib": "usr/lib", "lib32": "usr/lib32", "lib64": "usr/lib64",
          "libx32": "usr/libx32"}
PIP_ENV = {k: v for k, v in os.environ.items() if not k.startswith(("PIP_", "PYTHON"))}
PIP_ENV["PIP_CONFIG_FILE"] = os.devnull

os.makedirs(ENVS, exist_ok=True)
guard = open(os.path.join(ENVS, ".lock"), "w")
try:
    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    fail("這個專案已經有另一個 tp env 在容器裡安裝，等它結束後再執行。", 3)

def parts_of(name):
    parts = [p for p in name.split("/") if p not in ("", ".")]
    return None if ".." in parts else parts

def merged(parts):
    """Ubuntu merged /bin, /lib ... into /usr: keep the same layout under root/."""
    if parts and parts[0] in MERGED:
        return MERGED[parts[0]].split("/") + parts[1:], True
    return parts, False

ROOT_REAL = None
SAFE = set()

def inside(path):
    # A deb must not write outside root/ through a symlink it unpacked earlier.
    d = os.path.dirname(path)
    if d in SAFE:
        return True
    real = os.path.realpath(d)
    ok = real == ROOT_REAL or real.startswith(ROOT_REAL + os.sep)
    if ok:
        SAFE.add(d)
    return ok

def unlink(path):
    if os.path.islink(path) or (os.path.lexists(path) and not os.path.isdir(path)):
        os.unlink(path)
        return True
    return not os.path.lexists(path)

def extract(deb):
    p = subprocess.Popen(["dpkg-deb", "--fsys-tarfile", deb], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
    count = 0
    try:
        with tarfile.open(fileobj=p.stdout, mode="r|") as tf:
            for m in tf:
                orig = parts_of(m.name)
                if orig is None:
                    say("略過 %s 裡不安全的路徑 %s" % (os.path.basename(deb), m.name))
                    continue
                if not orig:
                    continue
                parts, moved = merged(orig)
                dest = os.path.join(ROOT, *parts)
                if not inside(dest):
                    say("略過 %s 裡指到 root/ 外面的路徑 %s" % (os.path.basename(deb), m.name))
                    continue
                if m.isdir():
                    if os.path.isdir(dest):
                        continue
                    unlink(dest)
                    os.makedirs(dest, exist_ok=True)
                    os.chmod(dest, (m.mode & 0o777) | 0o700)
                    continue
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                if not unlink(dest):
                    say("略過 %s：%s 已經是資料夾" % (os.path.basename(deb), m.name))
                    continue
                if m.isreg():
                    src = tf.extractfile(m)
                    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                    with os.fdopen(fd, "wb") as f:
                        shutil.copyfileobj(src, f, 1 << 20)
                    os.chmod(dest, (m.mode & 0o777) | 0o600)     # no setuid or setgid bits
                    os.utime(dest, (m.mtime, m.mtime))
                    count += 1
                elif m.issym():
                    target = m.linkname
                    if moved and not target.startswith("/"):
                        # The link moved from /lib to /usr/lib: keep pointing at the same file.
                        target = os.path.normpath(os.path.join("/" + "/".join(orig[:-1]), target))
                    os.symlink(target, dest)
                    SAFE.clear()        # a new link can change where known directories lead
                elif m.islnk():
                    lp = parts_of(m.linkname)
                    if lp:
                        src = os.path.join(ROOT, *merged(lp)[0])
                        if inside(src) and os.path.isfile(src):
                            try:
                                os.link(src, dest)
                            except OSError:
                                shutil.copy2(src, dest)
                # devices, fifos: nothing to do without root rights
    finally:
        p.stdout.close()
        rc = p.wait()
    if rc:
        fail("解不開 %s（dpkg-deb 結束碼 %d）" % (os.path.basename(deb), rc))
    return count

def alternatives(deb):
    """update-alternatives --install lines with literal paths in the postinst (for example cc -> gcc)."""
    r = subprocess.run(["dpkg-deb", "-I", deb, "postinst"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.DEVNULL)
    if r.returncode:
        return []
    found = []
    text = r.stdout.decode("utf-8", "replace").replace("\\\n", " ")
    literal = lambda s: s.startswith("/") and not re.search(r"[$`*?\[]", s)
    for line in text.splitlines():
        if "update-alternatives" not in line:
            continue
        try:
            w = shlex.split(line, comments=True)
        except ValueError:
            continue
        i, prio = 0, None
        while i < len(w):
            if w[i] == "--install" and len(w) >= i + 5:
                link, name, path, pr = w[i + 1:i + 5]
                prio = int(pr) if pr.isdigit() and literal(link) and literal(path) else None
                if prio is not None:
                    found.append((name, link, path, prio))
                i += 5
            elif w[i] == "--slave" and prio is not None and len(w) >= i + 4:
                link, name, path = w[i + 1:i + 4]
                if literal(link) and literal(path):
                    found.append((name, link, path, prio))
                i += 4
            else:
                i += 1
    return found

def in_root(path):
    parts = parts_of(path)
    if parts is None:
        return None
    return os.path.join(ROOT, *merged(parts)[0])

def set_alternatives(found):
    best = {}
    for name, link, path, prio in found:
        target = in_root(path)
        if target and os.path.lexists(target) and (name not in best or prio > best[name][2]):
            best[name] = (link, target, prio)
    made = 0
    for name, (link, target, prio) in sorted(best.items()):
        dest = in_root(link)
        if dest and not os.path.lexists(dest) and inside(dest):
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            os.symlink(target, dest)
            made += 1
    return made

def fix_links():
    """Absolute links point into the container's /: point them into root/ when the target is there.
    Relative links whose target is not in root/ (libfoo.so -> libfoo.so.1 from a -dev package, when
    the container already has libfoo1): point them at the container's file."""
    fixed = 0
    for d, dirs, files in os.walk(ROOT):
        for n in dirs + files:
            p = os.path.join(d, n)
            if not os.path.islink(p):
                continue
            t = os.readlink(p)
            if t == ROOT or t.startswith(ROOT + os.sep):
                continue
            if t.startswith("/"):
                new = in_root(t)
                if not (new and os.path.lexists(new)):
                    continue
            else:
                if os.path.exists(p):
                    continue
                new = os.path.normpath(os.path.join("/", os.path.relpath(d, ROOT), t))
                if not os.path.exists(new):
                    continue
            os.unlink(p)
            os.symlink(new, p)
            fixed += 1
    return fixed

LD_SCRIPT = re.compile(rb"\b(?:GROUP|INPUT)\s*\(")
ABS_PATH = re.compile(rb"(?<![\w/.-])(/[^\s()]+)")

def fix_ld_scripts():
    # libc.so and friends are text files that name other files by absolute path.
    fixed = 0
    for top in ("usr/lib",):
        for d, dirs, files in os.walk(os.path.join(ROOT, top)):
            for n in files:
                if ".so" not in n:
                    continue
                p = os.path.join(d, n)
                try:
                    if os.path.islink(p) or os.path.getsize(p) > 65536:
                        continue
                    with open(p, "rb") as f:
                        data = f.read()
                except OSError:
                    continue
                if data.startswith(b"\x7fELF") or not LD_SCRIPT.search(data):
                    continue
                def repl(m):
                    new = in_root(m.group(1).decode("utf-8", "replace"))
                    return new.encode() if new and os.path.exists(new) else m.group(1)
                new = ABS_PATH.sub(repl, data)
                if new != data:
                    with open(p, "wb") as f:
                        f.write(new)
                    fixed += 1
    return fixed

def pkgconfig_dirs():
    return [d for d in (os.path.join(ROOT, "usr", "lib", TRIPLET, "pkgconfig"), os.path.join(ROOT, "usr", "lib", "pkgconfig"),
                        os.path.join(ROOT, "usr", "share", "pkgconfig")) if os.path.isdir(d)]

def fix_pkgconfig():
    for d in pkgconfig_dirs():
        for n in os.listdir(d):
            p = os.path.join(d, n)
            if not n.endswith(".pc") or os.path.islink(p):
                continue
            with open(p, encoding="utf-8", errors="surrogateescape") as f:
                lines = f.read().split("\n")
            for i, line in enumerate(lines):
                m = re.match(r"(\w+)=(/\S*)$", line)
                if m:
                    new = in_root(m.group(2))
                    if new and (m.group(1) == "prefix" or os.path.exists(new)):
                        lines[i] = "%s=%s" % (m.group(1), new)
            with open(p, "w", encoding="utf-8", errors="surrogateescape") as f:
                f.write("\n".join(lines))

def farm(dst, srcs):
    os.makedirs(dst, exist_ok=True)
    names = {}
    for s in srcs:
        if os.path.isdir(s):
            for n in sorted(os.listdir(s)):
                p = os.path.join(s, n)
                if p not in srcs:
                    names.setdefault(n, []).append(p)
    for n, paths in names.items():
        t = os.path.join(dst, n)
        if os.path.lexists(t):
            continue
        dirs = [p for p in paths if os.path.isdir(p)]
        if len(paths) > 1 and len(dirs) == len(paths):
            farm(t, dirs)
        else:
            os.symlink(paths[0], t)

def gcc_headers():
    # A gcc unpacked into root/ finds its own programs and libraries relative to itself, but looks for the C
    # library headers in the container's /usr/include. Its tool directory root/usr/<triplet>/include is
    # searched right after gcc's own headers: give it the headers from root/usr/include.
    # Cross compilers (for example arm-none-eabi-gcc) have their own directories and are not affected.
    if not os.path.isdir(os.path.join(ROOT, "usr", "lib", "gcc", TRIPLET)):
        return False
    inc = os.path.join(ROOT, "usr", "include")
    if not os.path.isdir(inc):
        return False
    farm(os.path.join(ROOT, "usr", TRIPLET, "include"), [os.path.join(inc, TRIPLET), inc])
    return True

def site_dirs():
    return [p for p in site.getsitepackages() if os.path.isdir(p)]

def write_activate(paths, probe):
    path = [os.path.join(VENV, "bin")] + [d for d in (os.path.join(ROOT, "usr", "bin"), os.path.join(ROOT, "usr", "sbin"))
                                          if os.path.isdir(d)]
    libs = lib_dirs()
    lines = [
        "# tp env：這個專案的套件環境（%s）。tp run、tp bg、tp sh 執行指令前自動載入；" % EID,
        "# 在容器的互動 shell 裡要用時執行：. %s" % q(os.path.join(ENV, "activate.sh")),
        "if [ \"$(stat -c '%%s %%Y' -- %s 2>/dev/null)\" != %s ]; then" % (" ".join(q(p) for p in paths), q(probe)),
        "  echo 'tp: 容器的基礎環境變了（管理員重建過映像或加裝了套件），這個專案的套件環境要重新確認：先執行 tp env' >&2",
        "  return 3 2>/dev/null || exit 3",
        "fi",
        "TP_ENV=%s; export TP_ENV" % q(ENV),
        "VIRTUAL_ENV=%s; export VIRTUAL_ENV" % q(VENV),
        "PATH=%s${PATH:+:$PATH}; export PATH" % q(":".join(path)),
    ]
    if libs:
        lines.append("LD_LIBRARY_PATH=%s${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}; export LD_LIBRARY_PATH" % q(":".join(libs)))
    pcs = pkgconfig_dirs()
    if pcs:
        lines.append("PKG_CONFIG_PATH=%s${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}; export PKG_CONFIG_PATH" % q(":".join(pcs)))
    if os.path.isdir(os.path.join(ENV, "xdg")):
        # matplotlib and fontconfig look for fonts in $XDG_DATA_HOME/fonts
        lines.append("XDG_DATA_HOME=%s; export XDG_DATA_HOME" % q(os.path.join(ENV, "xdg")))
        lines.append("MPLCONFIGDIR=%s; export MPLCONFIGDIR" % q(os.path.join(ENV, "mpl")))
    lines.append("hash -r 2>/dev/null || :")
    tmp = os.path.join(ENV, ".activate.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, os.path.join(ENV, "activate.sh"))
    with open(os.path.join(ENV, "probe"), "w", encoding="utf-8") as f:
        f.write(probe)

def in_use():
    used = set()
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open("/proc/%s/environ" % pid, "rb") as f:
                data = f.read()
        except OSError:
            continue
        for kv in data.split(b"\0"):
            if kv.startswith(b"TP_ENV="):
                used.add(kv[7:].decode("utf-8", "replace"))
    return used

def clean_up():
    used = in_use()
    for n in os.listdir(ENVS):
        p = os.path.join(ENVS, n)
        if n != EID and re.fullmatch(r"[0-9a-f]{16}", n) and p not in used:
            shutil.rmtree(p, ignore_errors=True)
    keep = {("pip", e["file"]) for e in A["pip"]} | {("apt", e["file"]) for e in A["apt"]}
    old = time.time() - A["keep_days"] * 86400
    for kind in ("pip", "apt"):
        d = os.path.join(CACHE, kind)
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for n in names:
            p = os.path.join(d, n)
            try:
                if (kind, n) in keep:
                    os.utime(p)
                elif os.path.isfile(p) and os.path.getmtime(p) < old:
                    os.unlink(p)
            except OSError:
                pass

LIBDIRS = os.path.join(ENV, "libdirs")
CHECKDIR = os.path.join(ENV, ".check")
WORK = os.path.join(CHECKDIR, "work")

def lib_dirs():
    dirs = [d for d in (os.path.join(ROOT, "usr", "lib", TRIPLET), os.path.join(ROOT, "usr", "lib")) if os.path.isdir(d)]
    try:
        with open(LIBDIRS, encoding="utf-8") as f:
            dirs += [d for d in f.read().splitlines() if d and d not in dirs and os.path.isdir(d)]
    except OSError:
        pass
    return dirs

def wrap_commands():
    """Commands of the container's Python (torchrun, f2py, pip ...) name that Python on their first line, so they
    would run without this project's packages. Each gets a wrapper in venv/bin, which comes first on PATH, that runs
    it with the environment's Python instead. Commands the project installed itself keep theirs."""
    base = sysconfig.get_path("scripts")
    std = {os.path.realpath(p) for p in site.getsitepackages() + [sysconfig.get_path("stdlib"), sysconfig.get_path("platstdlib")]}
    dirs = [base]
    for p in sys.path:      # packages the administrator added with --target keep their commands in <dir>/bin
        b = os.path.join(p, "bin")
        if p and os.path.realpath(p) not in std and os.path.isdir(b) and b not in dirs:
            dirs.append(b)
    vbin = os.path.join(VENV, "bin")
    taken = set(os.listdir(vbin))
    py = os.path.join(vbin, "python3")
    made = 0
    for d in dirs:
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for n in names:
            p = os.path.join(d, n)
            if n in taken or not n.isprintable() or not os.path.isfile(p) or not os.access(p, os.X_OK):
                continue
            try:
                with open(p, "rb") as f:
                    first = f.readline(1024)
            except OSError:
                continue
            if not first.startswith(b"#!"):
                continue
            interp, _, arg = first[2:].decode("utf-8", "replace").strip().partition(" ")
            if os.path.dirname(interp) != base or not os.path.basename(interp).startswith("python"):
                continue
            arg = arg.strip()       # the kernel passes the rest of the first line as one argument
            w = os.path.join(vbin, n)
            with open(w, "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\n# tp env：%s 第一行固定用容器的 Python，這裡改用這個專案環境的 Python 執行它。\n"
                        "exec %s %s%s \"$@\"\n" % (p, q(py), q(arg) + " " if arg else "", q(p)))
            os.chmod(w, 0o755)
            taken.add(n)
            made += 1
    return made

def elf_machine(path):
    try:
        with open(path, "rb") as f:
            h = f.read(20)
    except OSError:
        return None
    if len(h) < 20 or h[:4] != b"\x7fELF":
        return None
    kind = int.from_bytes(h[16:18], "little" if h[5] == 1 else "big")
    return h[18:20] if kind in (2, 3) else None        # programs and shared libraries, not object files

MACHINE = elf_machine(os.path.realpath(sys.executable))
EXT = tuple(s for s in machinery.EXTENSION_SUFFIXES if s != ".so")
DRIVER = re.compile(r"lib(?:cuda|nvidia-|nvcuvid|nvoptix)")
NOT_FOUND = re.compile(r"^\s*(\S+) => not found", re.M)

def elf_files():
    """What apt.txt unpacked that ldd can check: programs in usr/bin, usr/sbin and usr/libexec, libraries directly
    in usr/lib/<triplet>, and Python extension modules. Plugins in other directories are left out: what they need
    can be optional."""
    found = []
    def add(p):
        if not os.path.islink(p) and os.path.isfile(p) and MACHINE and elf_machine(p) == MACHINE:
            found.append(p)
    for sub in ("bin", "sbin", "libexec"):
        for d, dirs, files in os.walk(os.path.join(ROOT, "usr", sub)):
            for n in files:
                if os.access(os.path.join(d, n), os.X_OK):
                    add(os.path.join(d, n))
    lib = os.path.join(ROOT, "usr", "lib", TRIPLET)
    if os.path.isdir(lib):
        for n in os.listdir(lib):
            if ".so" in n:
                add(os.path.join(lib, n))
    for d, dirs, files in os.walk(os.path.join(ROOT, "usr", "lib", "python3", "dist-packages")):
        for n in files:
            if n.endswith(EXT):
                add(os.path.join(d, n))
    return found

def ldd(path, libs):
    env = dict(os.environ, LD_LIBRARY_PATH=":".join(libs + [p for p in os.environ.get("LD_LIBRARY_PATH", "").split(":") if p]))
    try:
        r = subprocess.run(["ldd", path], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           env=env, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return [], []
    text = r.stdout.decode("utf-8", "replace")
    return NOT_FOUND.findall(text), [l.strip() for l in text.splitlines() if "version `" in l and "not found" in l]

def check_libraries():
    """ldd everything elf_files() finds, with the environment's library path. A library that is in root/ but in a
    directory of its own (found through an absolute RUNPATH such as /usr/lib/<triplet>/pulseaudio, which points
    into the container instead) gets its directory added to the environment's library path."""
    files = elf_files()
    if not files:
        return {}, [], set()
    if not shutil.which("ldd"):
        say("容器裡沒有 ldd，沒檢查系統套件的動態函式庫。")
        return {}, [], set()
    def scan(paths, libs):
        with ThreadPoolExecutor(8) as pool:
            return dict(zip(paths, pool.map(lambda p: ldd(p, libs), paths)))
    libs = lib_dirs()
    res = scan(files, libs)
    wanted = {so for miss, vers in res.values() for so in miss}
    if wanted:
        where = {}
        for d, dirs, names in os.walk(ROOT):
            for n in names:
                if n in wanted and n not in where and os.path.exists(os.path.join(d, n)):
                    where[n] = d
        extra = sorted({d for d in where.values() if d not in libs})
        if extra:
            with open(LIBDIRS, "a", encoding="utf-8") as f:
                f.write("".join(d + "\n" for d in extra))
            libs = lib_dirs()
            res.update(scan([p for p, (miss, vers) in res.items() if miss], libs))
    missing, versions, driver = {}, [], set()
    for p, (miss, vers) in sorted(res.items()):
        rel = os.path.relpath(p, ENV)
        for so in miss:
            if DRIVER.match(so):
                driver.add(so)
            else:
                missing.setdefault(so, []).append(rel)
        versions += ["%s：%s" % (rel, v) for v in vers]
    return missing, versions, driver

def in_env(argv, timeout, capture):
    """Run argv the way tp run does (login shell, then activate.sh), in an empty folder; stop all of it on timeout."""
    script = '. "$1" >/dev/null || exit 3; cd "$2" || exit 4; shift 2; exec "$@"'
    p = subprocess.Popen(["bash", "-lc", script, "tp-env", os.path.join(ENV, "activate.sh"), WORK] + argv,
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE if capture else 2, start_new_session=True)
    try:
        out, _ = p.communicate(timeout=timeout)
    except BaseException:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        p.wait()
        raise
    return p.returncode, (out or b"").decode("utf-8", "replace")

def status(rc):
    return "結束碼 %d" % rc if rc >= 0 else "被 signal %d 停止" % -rc

def verify(gcc):
    """The checks every new environment must pass, run inside it (see VERIFY)."""
    path, args = os.path.join(CHECKDIR, "verify.py"), os.path.join(CHECKDIR, "verify.json")
    with open(path, "w", encoding="utf-8") as f:
        f.write(A["verify"])
    with open(args, "w", encoding="utf-8") as f:
        json.dump({"venv": VENV, "base_py": sys.executable, "pip": [{"name": e["name"], "version": e["version"]}
                   for e in A["pip"]], "direct": A["direct"], "gcc": gcc}, f)
    try:
        rc, out = in_env(["python3", path, args], 3600, True)
    except subprocess.TimeoutExpired:
        return ["檢查超過 1 小時沒有結束（已停止）"], []
    for line in reversed(out.splitlines()):
        if line.startswith("TP-ENV-VERIFY:"):
            res = json.loads(line[len("TP-ENV-VERIFY:"):])
            for n in res["notes"]:
                say("注意：" + n)
            return res["problems"], res["missing"]
    if rc == 3:
        return ["載入環境的 activate.sh 失敗（原因在上面）"], []
    return ["檢查程式沒有正常結束（%s，原因在上面）" % status(rc)], []

def run_check():
    """The project's own tp-env-check.sh, if it has one."""
    if A["check"] is None:
        return []
    path = os.path.join(CHECKDIR, "tp-env-check.sh")
    with open(path, "w", encoding="utf-8") as f:
        f.write(A["check"])
    say("執行專案的 tp-env-check.sh（用這個環境，在空的暫存資料夾）…")
    try:
        # -e: a line that fails stops the script and fails the check; pipefail: so does any command of a pipeline.
        # Plain bash would report only the last line, so a failed assert followed by a command that works would pass.
        rc, _ = in_env(["bash", "-e", "-o", "pipefail", path], 600, False)
    except subprocess.TimeoutExpired:
        return ["tp-env-check.sh 超過 10 分鐘沒有結束（已停止）"]
    return ["tp-env-check.sh 失敗（%s，輸出在上面）" % status(rc)] if rc else []

def fresh_checkdir():
    shutil.rmtree(CHECKDIR, ignore_errors=True)
    os.makedirs(WORK)

def report(problems):
    for p in problems:
        say("  " + p.replace("\n", "\n    "))

GONE = threading.Event()    # tp env on the other server has stopped: see watch()
FINISHING = False           # the environment passed: a signal no longer stops anything, see finish()
STOPPING = False            # a signal stopped the build: later ones let its clean-up finish

def on_signal(signum, frame):
    global STOPPING
    if FINISHING or STOPPING:
        return
    STOPPING = True
    raise SystemExit(128 + signum)

def watch():
    """tp env on the other server reads this program's output through ssh. When it stops (Ctrl-C, Claude Code stops
    the task, the connection drops), sshd closes those pipes even if nothing is written to them: stop here as SIGHUP
    would, so the install and the checks do not go on in the container. The same way as tp run (RUN_PY in tp)."""
    p = select.poll()
    for fd in (1, 2):
        p.register(fd, 0)       # only POLLERR, POLLHUP and POLLNVAL; a file or /dev/null never reports them
    while True:
        for fd, ev in p.poll():
            if ev & select.POLLNVAL:
                p.unregister(fd)
            elif ev & (select.POLLERR | select.POLLHUP):
                GONE.set()
                # To the main thread: it handles signals, and this wakes it from waiting for a check
                signal.pthread_kill(threading.main_thread().ident, signal.SIGHUP)
                return

def finish(message):
    """The environment passed every check: delete the project's environments not in use and report success. But when
    tp env on the other server has stopped, it did not record this environment in tp-env.lock, and tp run still uses
    the one recorded there: then delete nothing. The next tp env uses this environment without installing again."""
    global FINISHING
    FINISHING = True            # deleting must not stop halfway: an environment tp run uses would be left broken
    if GONE.is_set():
        say("tp env 已經停了：這個環境留在容器裡（再執行 tp env 會直接使用），其他環境都沒動。")
        sys.exit(129)
    clean_up()
    say(message)
    result(True)
    sys.exit(0)

def stopped(e, kept):
    """Exit after something went wrong while building or checking, saying what was left as it was."""
    if isinstance(e, SystemExit):           # fail() said why; or SIGTERM, SIGHUP
        code = e.code if isinstance(e.code, int) else 1
        say(("tp env 在容器裡被停止了（signal %d），" % (code - 128) if code > 128 else "") + kept)
        sys.exit(code)
    if isinstance(e, KeyboardInterrupt):
        say("tp env 在容器裡被中斷，" + kept)
        sys.exit(130)
    if isinstance(e, OSError) and e.errno in (errno.ENOSPC, errno.EDQUOT):
        fail("容器的磁碟滿了（%s），%s請清掉不用的檔案，或告訴使用者。" % (e, kept))
    fail("安裝時出了意料之外的錯誤（%s: %s），%s" % (type(e).__name__, e, kept))

def checks():
    """Every check an environment must pass before tp run and tp bg use it: the libraries of what apt.txt unpacked,
    then (VERIFY) the versions and imports of the Python packages, pip check and gcc, then the project's own check.
    Writes activate.sh for the current base, which the checks need. Returns (problems, missing libraries)."""
    gcc = os.path.isfile(os.path.join(ROOT, "usr", "bin", "gcc"))
    say("檢查環境：動態函式庫、Python 套件的版本和 import、pip check" + ("、用 gcc 編譯並執行小程式" if gcc else "") + "…")
    problems, missing = [], []
    lib_missing, versions, driver = check_libraries()
    write_activate(paths, probe)        # after check_libraries: it can add library directories
    for so, users in sorted(lib_missing.items()):
        problems.append("缺少動態函式庫 %s（%s%s 要用）" % (so, users[0], " 等 %d 個檔案" % len(users) if len(users) > 1 else ""))
    problems += ["動態函式庫的版本不合：" + v for v in versions[:10]]
    missing += sorted(lib_missing)
    if driver:
        say("注意：找不到 GPU 驅動的函式庫 %s（容器可能沒有接上 GPU），這部分沒檢查。" % "、".join(sorted(driver)))
    fresh_checkdir()
    try:
        more, gone = verify(gcc)
        problems += more
        missing += gone
        if not problems:
            problems += run_check()
    finally:
        shutil.rmtree(CHECKDIR, ignore_errors=True)
    return problems, sorted(set(missing))

def read_file(name):
    try:
        with open(os.path.join(ENV, name), "rb") as f:
            return f.read()
    except OSError:
        return None

def put_file(name, data):
    tmp = os.path.join(ENV, "." + name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, os.path.join(ENV, name))

signal.signal(signal.SIGTERM, on_signal)
signal.signal(signal.SIGHUP, on_signal)
threading.Thread(target=watch, daemon=True).start()

paths = probe_paths()
probe = probe_text(paths)
try:
    with open(os.path.join(ENV, "ready"), encoding="utf-8") as f:
        ready = f.read().strip() == EID
except OSError:
    ready = False
if ready:
    # Already built and checked. After the container's base changed (the administrator rebuilt the image or added
    # packages) it is checked again, and the project's check runs again when it changed. Until that passes, the
    # record of the base stays as it was, so tp run and tp bg keep refusing the environment; nothing is deleted.
    base_changed = read_file("probe") != probe.encode("utf-8")
    if base_changed or A["check"] is not None:
        saved = {n: read_file(n) for n in ("activate.sh", "probe")}
        try:
            if base_changed:
                wrap_commands()         # commands the container gained
                problems, missing = checks()
            else:
                write_activate(paths, probe)
                fresh_checkdir()
                try:
                    problems, missing = run_check(), []
                finally:
                    shutil.rmtree(CHECKDIR, ignore_errors=True)
            if problems:
                for n, data in saved.items():
                    if data is not None:
                        put_file(n, data)
        except BaseException as e:
            for n, data in saved.items():
                if data is not None:
                    put_file(n, data)
            stopped(e, "這個環境和它的檢查記錄都沒改。")
        if problems:
            say("容器裡的這個環境沒通過檢查（環境和它的檢查記錄都沒改）：")
            report(problems)
            result(False, problems=problems, missing=missing, kept=True)
            sys.exit(1)
    else:
        write_activate(paths, probe)
    finish("容器裡已經有這個套件環境，" + ("容器的基礎環境變了，重新檢查都通過，更新了檢查記錄。" if base_changed else
                                        "tp-env-check.sh 也通過了。" if A["check"] is not None else "更新了檢查記錄。"))

bad = []
for kind in ("pip", "apt"):
    for e in A[kind]:
        p = os.path.join(CACHE, kind, e["file"])
        h = hashlib.sha256()
        try:
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
        except OSError:
            bad.append(e["file"])
            continue
        if h.hexdigest() != e["sha256"]:
            bad.append(e["file"])
            try:
                os.unlink(p)
            except OSError:
                pass
if bad:
    fail("容器裡有 %d 個檔案缺少或校驗值不符（已刪除不符的）：%s。再執行一次 tp env 會重新傳送。"
         % (len(bad), "、".join(bad[:5]) + ("…" if len(bad) > 5 else "")))

need = sum(e["installed"] for e in A["apt"]) + 3 * sum(e["size"] for e in A["pip"]) + (1 << 30)
free = shutil.disk_usage(ENVS).free
if free < need:
    fail("容器的磁碟剩 %s，這個環境裝好約要 %s（含保留 1 GB），未安裝。請清掉不用的檔案，或告訴使用者。"
         % (human(free), human(need)))

# From here on the new directory is removed again whatever goes wrong, and only an environment that passed every
# check gets its ready file: tp run and tp bg never load one that did not.
if os.path.lexists(ENV):
    shutil.rmtree(ENV)
os.makedirs(ENV)
started = time.monotonic()
problems, missing = [], []
try:
    if A["apt"]:
        os.makedirs(ROOT)
        ROOT_REAL = os.path.realpath(ROOT)
        say("解開 %d 個系統套件到 .tp/env/%s/root…" % (len(A["apt"]), EID))
        found = []
        for e in A["apt"]:
            deb = os.path.join(CACHE, "apt", e["file"])
            extract(deb)
            found += alternatives(deb)
        set_alternatives(found)
        for d, target in (("bin", "usr/bin"), ("sbin", "usr/sbin"), ("lib", "usr/lib"), ("lib64", "usr/lib64")):
            if os.path.isdir(os.path.join(ROOT, target)) and not os.path.lexists(os.path.join(ROOT, d)):
                os.symlink(target, os.path.join(ROOT, d))
        fix_links()
        fix_ld_scripts()
        fix_pkgconfig()
        gcc_headers()
        if os.path.isdir(os.path.join(ROOT, "usr", "share", "fonts")):
            os.makedirs(os.path.join(ENV, "xdg"))
            os.symlink(os.path.join(ROOT, "usr", "share", "fonts"), os.path.join(ENV, "xdg", "fonts"))
            os.makedirs(os.path.join(ENV, "mpl"))

    r = subprocess.run([sys.executable, "-I", "-m", "venv", "--without-pip", VENV], stdin=subprocess.DEVNULL, stdout=2)
    if r.returncode:
        fail("建立 venv 失敗（結束碼 %d）" % r.returncode)
    if A["pip"]:
        say("安裝 %d 個 Python 套件…" % len(A["pip"]))
        wheels = [os.path.join(CACHE, "pip", e["file"]) for e in A["pip"]]
        r = subprocess.run([sys.executable, "-I", "-m", "pip", "--python", os.path.join(VENV, "bin", "python"), "install",
                            "--no-index", "--no-deps", "--no-cache-dir", "--disable-pip-version-check", "--no-input",
                            "--no-warn-script-location", "--only-binary=:all:", "--progress-bar", "off", "-q"] + wheels,
                           stdin=subprocess.DEVNULL, stdout=2, env=PIP_ENV)
        if r.returncode:
            fail("pip 安裝失敗（結束碼 %d，原因在上面）" % r.returncode)
    # Written after pip install: otherwise pip would see the container's packages and try to remove them.
    # The container's packages come after the project's; Python modules from apt.txt come last.
    dirs = site_dirs()
    dist = os.path.join(ROOT, "usr", "lib", "python3", "dist-packages")
    if os.path.isdir(dist):
        dirs.append(dist)
    pth = ["import site; site.addsitedir(%r)" % d for d in dirs]
    purelib = os.path.join(VENV, "lib", "python%d.%d" % sys.version_info[:2], "site-packages")
    with open(os.path.join(purelib, "_tp_env.pth"), "w", encoding="utf-8") as f:
        f.write("\n".join(pth) + "\n")
    wrap_commands()
    problems, missing = checks()
    if not problems:
        FINISHING = True        # a stop from here on keeps the new environment (see finish)
        with open(os.path.join(ENV, "ready"), "w", encoding="utf-8") as f:
            f.write(EID + "\n")
except BaseException as e:
    shutil.rmtree(ENV, ignore_errors=True)
    stopped(e, "新環境已刪除，容器裡原有的環境沒動。")
if problems:
    shutil.rmtree(ENV, ignore_errors=True)
    say("新環境沒通過檢查，已刪除（容器裡原有的環境沒動）：")
    report(problems)
    result(False, problems=problems, missing=missing)
    sys.exit(1)
finish("容器裡的安裝和檢查都完成（%d 秒）。" % round(time.monotonic() - started))
'''

# Runs inside a new environment, the way tp run would run a program (login shell, activate.sh, an empty folder),
# with the environment's python3. Prints what is wrong; BUILD decides.
VERIFY = r'''
import json, os, re, subprocess, sys
from importlib import machinery, metadata
for _s in (sys.stdout, sys.stderr):
    _s.reconfigure(encoding="utf-8", errors="replace")
with open(sys.argv[1], encoding="utf-8") as f:
    A = json.load(f)
problems, missing, notes = [], [], []
SONAME = re.compile(r"(lib[^\s/:()'\"]+?\.so(?:\.[0-9]+)*): cannot open shared object file")
SKIP = {"test", "tests", "testing", "doc", "docs", "example", "examples", "benchmark", "benchmarks"}
EXT = tuple(s for s in machinery.EXTENSION_SUFFIXES if s != ".so")   # a plain .so can be a library
IMPORT = "import importlib, sys\nfor m in sys.argv[1:]:\n    importlib.import_module(m)\n"

def run(argv, timeout, env=None):
    try:
        r = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return None, ""
    except OSError as e:
        return 127, str(e)
    return r.returncode, r.stdout.decode("utf-8", "replace")

def tail(text, n):
    lines = [l.rstrip() for l in text.strip().splitlines() if l.strip()]
    return "\n".join("  " + l for l in lines[-n:])

def tops(d):
    """The top-level modules a distribution installs: top_level.txt, or the files it lists."""
    text = d.read_text("top_level.txt")
    if text:
        names = [l.strip().replace("/", ".") for l in text.splitlines()]
    else:
        names = []
        for f in d.files or []:
            parts = f.parts
            if not parts or parts[0] in ("..", "__pycache__") or parts[0].endswith((".dist-info", ".data", ".egg-info")):
                continue
            if len(parts) > 1:
                if parts[0].isidentifier():     # not numpy.libs and the like: libraries, not modules
                    names.append(parts[0])
            elif parts[0].endswith(".py"):
                names.append(parts[0][:-3])
            else:
                names += [parts[0][:-len(x)] for x in EXT if parts[0].endswith(x)][:1]
    out = []
    for n in names:
        if (n and all(w.isidentifier() for w in n.split(".")) and not n.startswith("_") and n.split(".")[0] not in SKIP
                and n not in out):
            out.append(n)
    return out

def conflicts(argv):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PIP_")}
    env["PIP_CONFIG_FILE"] = os.devnull
    rc, out = run(argv + ["-m", "pip", "check", "--disable-pip-version-check"], 300, env)
    if rc is None or "No module named pip" in out:
        return None
    return {l.strip() for l in out.splitlines()
            if " has requirement " in l or " requires " in l or "is not supported on this platform" in l}

venv = os.path.realpath(A["venv"])
if os.path.realpath(sys.prefix) != venv:
    problems.append("載入環境後的 python3 不是這個環境的（sys.prefix 是 %s）" % sys.prefix)
else:
    # 1. Every package tp env installed is the one Python finds, at the locked version.
    for e in A["pip"]:
        try:
            d = metadata.distribution(e["name"])
        except metadata.PackageNotFoundError:
            problems.append("Python 找不到 %s %s" % (e["name"], e["version"]))
            continue
        where = os.path.realpath(str(d.locate_file("")))
        elsewhere = where != venv and not where.startswith(venv + os.sep)
        hint = "（可能是 PYTHONPATH 讓 Python 先讀別的目錄，例如容器裡 ~/.bashrc、~/.profile 的設定）" if elsewhere else ""
        if d.version != e["version"]:
            problems.append("Python 讀到的 %s 是 %s 版（%s），應該是 %s%s" % (e["name"], d.version, where, e["version"], hint))
        elif elsewhere:
            problems.append("Python 讀到的 %s 在 %s，不是這個環境裝的%s" % (e["name"], where, hint))
    # 2. What requirements.txt asks for imports, each in a Python of its own.
    for r in A["direct"]:
        try:
            d = metadata.distribution(r["name"])
        except metadata.PackageNotFoundError:
            if not r["marker"]:
                problems.append("Python 找不到 requirements.txt 寫的 %s" % r["name"])
            continue
        mods = tops(d)
        if not mods:
            continue
        rc, out = run([sys.executable, "-c", IMPORT] + mods, 300)
        if rc is None:
            problems.append("import %s 超過 5 分鐘沒有結束" % "、".join(mods))
        elif rc:
            problems.append("import %s 失敗（%s，requirements.txt 的 %s）：\n%s"
                            % ("、".join(mods), "結束碼 %d" % rc if rc > 0 else "被 signal %d 停止" % -rc, r["name"], tail(out, 6)))
            missing += SONAME.findall(out)
    # 3. pip check: conflicts the environment adds to those the container already has.
    if A["pip"]:
        mine, base = conflicts([sys.executable]), conflicts([A["base_py"], "-I"])
        if mine is None or base is None:
            notes.append("容器裡沒有 pip，沒做 pip check。")
        else:
            problems += ["pip check：" + l for l in sorted(mine - base)]
# 4. A gcc from apt.txt compiles and links a C program that runs.
if A["gcc"]:
    with open("tp_env_check.c", "w", encoding="utf-8") as f:
        f.write('#include <stdio.h>\n#include <math.h>\n'
                'int main(int argc, char **argv) { printf("%.1f\\n", sqrt(15.0 + argc)); return 0; }\n')
    rc, out = run(["gcc", "tp_env_check.c", "-o", "tp_env_check", "-lm"], 300)
    if rc is None:
        problems.append("gcc 編譯一個小程式超過 5 分鐘沒有結束")
    elif rc:
        hint = ""
        if re.search(r"stdio\.h|math\.h|crt1\.o|crti\.o|cannot find -lc\b|cannot find -lm\b", out):
            hint = ("\n  缺 C 標準函式庫的標頭檔或連結檔：apt.txt 要再加 libc6-dev"
                    "（gcc 只「建議」安裝它，tp env 不裝建議的套件）")
        problems.append("gcc 編譯一個小程式失敗：\n%s%s" % (tail(out, 8), hint))
        missing += SONAME.findall(out)
    else:
        rc, out = run(["./tp_env_check"], 60)
        if rc != 0 or out.strip() != "4.0":
            problems.append("gcc 編出的小程式執行結果不對（結束碼 %s）：\n%s" % (rc, tail(out, 5)))
            missing += SONAME.findall(out)
print("TP-ENV-VERIFY:" + json.dumps({"problems": problems, "missing": missing, "notes": notes}), flush=True)
'''


# ---------------------------------------------------------------- this server

class Target:
    def __init__(self, root, rdir, tp_base, host, tp_ssh):
        self.root, self.rdir, self.tp_base, self.host = Path(root), rdir, tp_base, host
        self.ssh = tp_ssh.split()
        if not self.ssh:
            raise Stop("TP_SSH 是空的", 2)
        for value in (rdir, tp_base):
            if not re.fullmatch(r"/[^\s'\"\\$`;&|<>()*?]*", value):
                raise Stop(f"容器裡的路徑不能用：{value}", 2)
        self.cache = tp_base.rstrip("/") + "/.tp-cache/env"


def unreachable(t):
    raise Stop(f"連不上 {t.host}（結束碼 255）。執行 tp up 重新連線後再試；tp up 也失敗時會逐站檢查，指出卡在哪裡。", 255)


def remote_python(t, script, args, capture):
    payload = "ARGS = %r\n" % json.dumps(args) + COMMON + script
    cmd = t.ssh + [t.host, "exec %s -I -" % shlex.quote(BASE_PY)]
    r = subprocess.run(cmd, input=payload.encode("utf-8"), stdout=subprocess.PIPE if capture else None)
    if r.returncode == 255:
        unreachable(t)
    if r.returncode == 127:
        raise Stop(f"容器裡沒有 {BASE_PY}，tp env 用不了（請使用者轉告管理員）。")
    return r


def probe(t, want_status):
    r = remote_python(t, PROBE, {"dpkg": DPKG, "rdir": t.rdir, "base": t.tp_base, "cache": t.cache,
                                 "want_status": want_status, "driver_cuda": os.environ.get("TP_ENV_DRIVER_CUDA")},
                      capture=True)
    if r.returncode:
        raise Stop(f"讀不到容器的環境資訊（結束碼 {r.returncode}，原因在上面）。")
    for line in reversed(r.stdout.decode("utf-8", "replace").splitlines()):
        if line.startswith("TP-ENV-JSON:"):
            return json.loads(line[len("TP-ENV-JSON:"):])
    raise Stop("讀不到容器的環境資訊（沒有收到結果）。")


def local_os():
    osr = {}
    try:
        for line in Path("/etc/os-release").read_text(encoding="utf-8").splitlines():
            k, _, v = line.partition("=")
            osr[k] = v.strip().strip('"')
    except OSError:
        pass
    return osr


def check_compatible(info, need_pip, need_apt):
    import platform
    here = local_os()
    there = info["os"]
    problems = []
    if need_pip:
        mine = "%d.%d" % sys.version_info[:2]
        if info["python"].rsplit(".", 1)[0] != mine:
            problems.append(f"Python：這台 {mine}、容器 {info['python']}")
        if " ".join(platform.libc_ver()) != info["libc"] or platform.machine() != info["machine"]:
            problems.append(f"C 函式庫：這台 {' '.join(platform.libc_ver())} {platform.machine()}、"
                            f"容器 {info['libc']} {info['machine']}")
    if need_apt:
        if (here.get("ID"), here.get("VERSION_CODENAME")) != (there["ID"], there["VERSION_CODENAME"]):
            problems.append(f"系統：這台 {here.get('ID')} {here.get('VERSION_CODENAME')}、"
                            f"容器 {there['ID']} {there['VERSION_CODENAME']}")
        mine = subprocess.run(["dpkg", "--print-architecture"], stdout=subprocess.PIPE, text=True).stdout.strip()
        if mine != info["dpkg_arch"]:
            problems.append(f"架構：這台 {mine}、容器 {info['dpkg_arch'] or '（讀不到）'}")
    if problems:
        raise Stop("tp env 要在這台解析、下載容器要用的套件，兩邊的版本要相同，現在不同：" + "；".join(problems)
                   + "。請使用者轉告管理員。")


def pip_environment():
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PIP_", "PYTHON"))}
    env["PIP_CONFIG_FILE"] = os.devnull     # PyPI only: no mirror or index from this server's pip settings
    return env


def check_tools(need_pip, need_apt):
    if need_pip:
        if sys.version_info < (3, 10):
            raise Stop(f"這台的 Python 是 {sys.version_info[0]}.{sys.version_info[1]}，解析 {REQ} 用的 "
                       f"pip {RESOLVER['version']} 要 3.10 以上。請使用者轉告這台的管理員。")
        # This server's own pip runs pip check (resolving uses RESOLVER)
        r = subprocess.run([sys.executable, "-I", "-m", "pip", "--version"], stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, text=True, env=pip_environment())
        m = re.match(r"pip (\d+)\.(\d+)", r.stdout)
        if r.returncode or not m or (int(m.group(1)), int(m.group(2))) < (22, 3):
            raise Stop("這台的 pip 太舊或沒有安裝（要 22.3 以上，Ubuntu 的 python3-pip 套件），"
                       "無法解析 requirements.txt。請使用者轉告這台的管理員。")
    if need_apt:
        missing = [c for c in ("apt-get", "apt-cache", "dpkg") if not shutil.which(c)]
        if missing:
            raise Stop(f"這台沒有 {'、'.join(missing)}，無法解析 apt.txt。")


def write_stub(site_packages, d):
    name, version = d["name"], d["version"]
    if not NAME.match(name) or not VERSION.match(version):
        return
    clean = lambda s: isinstance(s, str) and "\n" not in s and "\r" not in s and len(s) < 1000
    info = site_packages / f"{re.sub(r'[-_.]+', '_', name)}-{version}.dist-info"
    info.mkdir(exist_ok=True)
    lines = ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
    if clean(d.get("requires_python")) and d.get("requires_python"):
        lines.append(f"Requires-Python: {d['requires_python']}")
    lines += [f"Provides-Extra: {e}" for e in d.get("extras", []) if clean(e)]
    lines += [f"Requires-Dist: {r}" for r in d.get("requires", []) if clean(r)]
    (info / "METADATA").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (info / "INSTALLER").write_text("tp-env\n", encoding="utf-8")
    (info / "RECORD").write_text("", encoding="utf-8")


def pip_check(shadow_py, env):
    r = subprocess.run([sys.executable, "-I", "-m", "pip", "--python", str(shadow_py), "check",
                        "--disable-pip-version-check"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, text=True, env=env)
    return {line.strip() for line in r.stdout.splitlines() if " has requirement " in line or " requires " in line}


def head_size(url):
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, method="HEAD", headers=AGENT)
            with urllib.request.urlopen(req, timeout=30) as r:
                n = r.headers.get("Content-Length", "")
                if n.isdigit():
                    return int(n)
                last = "沒有 Content-Length"
        except OSError as e:
            last = e
        time.sleep(1 + attempt)
    raise Stop(f"讀不到 {url} 的大小（{last}）。")


def resolver():
    """RESOLVER's wheel, downloaded once (also by --check) and checked before every use."""
    p = CACHE / "tools" / RESOLVER["file"]
    try:
        if sha256_file(p) == RESOLVER["sha256"]:
            os.utime(p)                 # tidy_cache keeps it
            return p
        p.unlink()                      # changed or cut short: download it again
    except FileNotFoundError:
        pass
    p.parent.mkdir(parents=True, exist_ok=True)
    say(f"下載解析 {REQ} 用的 pip {RESOLVER['version']}（{human(RESOLVER['size'])}，只在第一次）到 {p.parent}…")
    fetch("tools", RESOLVER)
    return p


def whole_files(d):
    """Bytes of the package files (zip files: wheels) pip downloaded into its cache d while resolving. Only an index
    that does not publish the metadata files on their own makes it download them."""
    n = 0
    for p in d.rglob("*"):
        try:
            if p.is_file() and not p.is_symlink():
                with open(p, "rb") as f:
                    if f.read(4) == b"PK\x03\x04":
                        n += p.stat().st_size
        except OSError:
            pass
    return n


def resolve_pip(reqs, opts, info, old, tmp):
    shadow = tmp / "shadow"
    r = subprocess.run([sys.executable, "-I", "-m", "venv", "--without-pip", str(shadow)], stdin=subprocess.DEVNULL,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if r.returncode:
        raise Stop("這台建立暫用的 venv 失敗（python3 -m venv；Ubuntu 要有 python3-venv 套件，請使用者轉告這台的管理員）：\n"
                   + "\n".join("    " + l for l in r.stdout.strip().splitlines()[-5:]))
    shadow_py = shadow / "bin" / "python"
    sp = shadow / "lib" / ("python%d.%d" % sys.version_info[:2]) / "site-packages"
    for d in info["dists"].values():
        write_stub(sp, d)
    reqfile = tmp / "requirements.txt"
    reqfile.write_text("".join(f"{o} {u}\n" for o, u in opts) + "".join(r + "\n" for r in reqs), encoding="utf-8")
    report = tmp / "report.json"
    env = pip_environment()
    # pip runs from its wheel. Its cache is a temporary folder: it keeps nothing in this server's pip cache.
    cache = tmp / "pip-cache"
    cmd = [sys.executable, "-I", str(resolver() / "pip"), "--python", str(shadow_py), "install", "--dry-run",
           "--only-binary=:all:", "--disable-pip-version-check", "--no-input", "--progress-bar", "off", "-q",
           "--cache-dir", str(cache), "--report", str(report), "-r", str(reqfile)]
    attempts = [cmd]
    if old and old["pip"]:
        cons = tmp / "constraints.txt"
        cons.write_text("".join(f"{e['name']}=={e['version']}\n" for e in old["pip"]), encoding="utf-8")
        attempts.insert(0, cmd + ["-c", str(cons)])     # keep the locked versions when they still fit
    for n, c in enumerate(attempts):
        r = subprocess.run(c, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True, env=env)
        if r.returncode == 0:
            if n:
                say("tp-env.lock 原本的 Python 套件版本和新的要求不合，改用重新解出的版本。")
            break
    got = whole_files(cache)
    if got:
        say(f"解析時 pip 下載了 {human(got)} 的套件檔案來讀套件資訊（套件庫沒有另外提供），用完就刪除。")
    if r.returncode:
        tail = [l for l in r.stdout.strip().splitlines() if l.strip()][-20:]
        raise Stop("pip 解析 requirements.txt 失敗（tp env 只用 PyPI 上適合容器的 wheel，"
                   "需要編譯原始碼的套件不支援）：\n" + "\n".join("    " + l for l in tail))
    data = json.loads(report.read_text(encoding="utf-8"))
    items, requires = [], {}
    for it in data.get("install", []):
        md, di = it["metadata"], it["download_info"]
        ai = di.get("archive_info") or {}
        sha = (ai.get("hashes") or {}).get("sha256") or (ai.get("hash", "")[7:] if ai.get("hash", "").startswith("sha256=") else "")
        u = urllib.parse.urlsplit(di["url"])
        e = {"name": md["name"], "version": md["version"],
             "file": urllib.parse.unquote(u.path.rsplit("/", 1)[-1]), "sha256": sha, "size": 0,
             "url": urllib.parse.urlunsplit(u._replace(fragment=""))}
        if not entry_ok("pip", e):
            raise Stop(f"pip 解出的 {md['name']} {md['version']} 不是 https 的 wheel 或沒有 SHA-256：{di['url']}")
        items.append(e)
        requires[e["name"]] = (md.get("requires_dist") or [], md.get("requires_python") or "")
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        for e, size in zip(items, pool.map(lambda e: head_size(e["url"]), items)):
            e["size"] = size
    conflicts = added_conflicts(shadow_py, sp, items, requires, env)
    items.sort(key=lambda e: norm(e["name"]))
    return items, conflicts


def added_conflicts(shadow_py, sp, items, requires, env):
    """Conflicts with the container's packages (for example torch wanting another sympy) stop tp env before anything
    is downloaded; the container's own conflicts do not count. sp holds a stub of each of the container's packages;
    the stubs of what pip would install (requires: name -> (Requires-Dist, Requires-Python)) take their place."""
    before = pip_check(shadow_py, env)
    for e in items:
        for p in sp.glob("*.dist-info"):
            if norm(p.name.rsplit("-", 1)[0]) == norm(e["name"]):
                shutil.rmtree(p)
        req, rp = requires[e["name"]]
        write_stub(sp, {"name": e["name"], "version": e["version"], "requires": req, "requires_python": rp})
    return sorted(pip_check(shadow_py, env) - before)


def resolve_apt(words, info, tmp):
    status = tmp / "status"
    status.write_bytes(zlib.decompress(base64.b64decode(info["status_z"])))
    states = tmp / "extended_states"
    states.write_bytes(b"")
    env = dict(os.environ, LC_ALL="C")
    env.pop("LANGUAGE", None)
    r = subprocess.run(["apt-get", "-s", "-q", "-o", f"Dir::State::status={status}",
                        "-o", f"Dir::State::extended_states={states}", "-o", "Debug::NoLocking=1",
                        "-o", "APT::Install-Recommends=false", "-o", "APT::Install-Suggests=false", "install"] + words,
                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
    if r.returncode:
        tail = [l for l in r.stdout.splitlines() if l.strip() and not l.startswith(("NOTE:", "      "))][-20:]
        raise Stop("apt 解析 apt.txt 失敗（套件名稱打錯、Ubuntu 沒有這個套件，或這台的套件清單太舊）：\n"
                   + "\n".join("    " + l for l in tail))
    removes = [l.split()[1] for l in r.stdout.splitlines() if l.startswith("Remv ")]
    if removes:
        raise Stop(f"要裝 apt.txt 的套件得先移除容器裡的 {'、'.join(removes)}，tp env 不改容器的系統，未安裝。")
    native = info["dpkg_arch"]
    plan, skipped = [], []
    for line in r.stdout.splitlines():
        m = INST.match(line)
        if not m:
            continue
        name, current, version, origins, arch = m.groups()
        if name in SKIP:
            skipped.append({"name": name, "container": current or "", "candidate": version})
            continue
        if arch not in (native, "all"):
            raise Stop(f"{name} 是 {arch} 架構的套件，容器是 {native}。")
        if not any(o.strip().startswith("Ubuntu:") for o in origins.split(",")):
            raise Stop(f"{name} {version} 不是來自 Ubuntu 的套件庫（{origins.strip()}），tp env 只裝 Ubuntu 的公開套件。")
        plan.append((name, version, arch))
    if not plan:
        return [], skipped
    pairs = [f"{n}={v}" for n, v, a in plan]
    show = subprocess.run(["apt-cache", "show", "--no-all-versions"] + pairs, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    records = {}
    for para in show.stdout.split("\n\n"):
        f = {}
        for line in para.splitlines():
            if line[:1] not in (" ", "\t") and ":" in line:
                k, _, v = line.partition(":")
                f[k] = v.strip()
        if f.get("Package"):
            records.setdefault((f["Package"], f.get("Version")), f)
    uris = subprocess.run(["apt-get", "download", "--print-uris"] + pairs, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, cwd=tmp)
    urls = {}
    for line in uris.stdout.splitlines():
        try:
            w = shlex.split(line)
        except ValueError:
            continue
        if len(w) >= 2 and "://" in w[0]:
            urls[urllib.parse.unquote(urllib.parse.urlsplit(w[0]).path.rsplit("/", 1)[-1])] = w[0]
    items = []
    for name, version, arch in plan:
        f = records.get((name, version))
        if not f or not f.get("Filename") or not f.get("SHA256") or not f.get("Size", "").isdigit():
            raise Stop(f"這台的套件清單裡找不到 {name} {version} 的檔案資訊。")
        file = f["Filename"].rsplit("/", 1)[-1]
        e = {"name": name, "version": version, "arch": arch, "file": file, "sha256": f["SHA256"],
             "size": int(f["Size"]), "installed": int(f.get("Installed-Size", "0") or 0) * 1024,
             "url": urls.get(file) or LAUNCHPAD + urllib.parse.quote(file)}
        if not entry_ok("apt", e):
            raise Stop(f"{name} {version} 的檔案資訊不對：{file}")
        items.append(e)
    return items, skipped


def fetch(kind, e):
    dest = CACHE / kind / e["file"]
    part = dest.with_name(f"{dest.name}.{os.getpid()}.part")
    urls = [e["url"]]
    if kind == "apt":
        urls.append(LAUNCHPAD + urllib.parse.quote(e["file"]))   # old versions leave the mirrors, not Launchpad
    last = None
    for url in urls:
        for attempt in range(3):
            try:
                h = hashlib.sha256()
                req = urllib.request.Request(url, headers=AGENT)
                with urllib.request.urlopen(req, timeout=60) as r, open(part, "wb") as f:
                    for chunk in iter(lambda: r.read(1 << 20), b""):
                        h.update(chunk)
                        f.write(chunk)
                if h.hexdigest() == e["sha256"]:
                    os.replace(part, dest)
                    return
                last = "校驗值不符"
            except OSError as err:
                last = err
            time.sleep(1 + attempt)
    try:
        part.unlink()
    except OSError:
        pass
    raise Stop(f"下載 {e['file']} 失敗（{last}）。")


def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def entries(lock):
    return [("pip", e) for e in lock["pip"]] + [("apt", e) for e in lock["apt"]]


def cached(kind, e):
    try:
        return (CACHE / kind / e["file"]).stat().st_size == e["size"]
    except OSError:
        return False


def cuda_digits(d):
    """'126' -> (12, 6); '12' -> (12, None), a major version from 10 on; '92' -> (9, 2)."""
    if len(d) >= 3:
        return int(d[:-1]), int(d[-1])
    if len(d) == 2:
        return (int(d), None) if d[0] == "1" else (int(d[0]), int(d[1]))
    return None


TOOLKIT = re.compile(r"nvidia-(?:cuda-runtime|cuda-nvrtc|cuda-cupti|nvjitlink)(?:-cu\d+)?\Z")


def cuda_needed(items):
    """The CUDA versions the wheels about to be installed are built for: [((major, minor or None), "name version")].
    From local versions such as 2.7.1+cu126, from the CUDA runtime wheels whose versions follow the toolkit
    (nvidia-cuda-runtime-cu12 12.8.90), and from names such as cupy-cuda12x or nvidia-cublas-cu12 (major only)."""
    need = []
    for e in items:
        n, v = norm(e["name"]), e["version"]
        got = None
        m = re.search(r"\+cu(\d+)", v)
        if m:
            got = cuda_digits(m.group(1))
        elif TOOLKIT.match(n):
            p = v.split(".")
            if len(p) >= 2 and p[0].isdigit() and p[1].isdigit():
                got = (int(p[0]), int(p[1]))
        else:
            m = re.search(r"(?:^|-)cuda(\d+)(?=x|-|\Z)", n) or re.search(r"-cu(\d+)\Z", n)
            if m:
                got = cuda_digits(m.group(1))
        if got:
            need.append((got, f"{e['name']} {e['version']}"))
    return need


def check_cuda(items, info):
    """A wheel built for a newer CUDA major version than the container's GPU driver supports would install but could
    not use the GPU: that stops tp env before anything is downloaded. A newer minor version usually works (CUDA minor
    version compatibility): a note. Returns (notes, message that stops tp env or None)."""
    need = cuda_needed(items)
    if not need:
        return [], None
    drv = info.get("driver_cuda") or ""
    m = re.fullmatch(r"(\d+)\.(\d+)", drv)
    if not m:
        return [f"讀不到容器的 GPU 驅動支援哪個 CUDA 版本（可能沒接上 GPU），沒辦法確認 {need[0][1]} 等套件能不能用 GPU。"], None
    dmaj, dmin = int(m.group(1)), int(m.group(2))
    key = lambda x: (x[0][0], x[0][1] or 0)
    too_new = [x for x in need if x[0][0] > dmaj]
    if too_new:
        (vmaj, vmin), what = max(too_new, key=key)
        tips = []
        if any(norm(e["name"]) == "torch" for e in items):
            torch = info["dists"].get("torch")
            m = re.search(r"\+(cu\d+)", torch["version"]) if torch else None
            if torch:
                tips.append(f"不在 {REQ} 指定 torch 的版本，沿用容器原有的 torch {torch['version']}")
            tips.append(f"改裝給 CUDA {drv} 以下用的 torch：在 {REQ} 第一行寫 --index-url "
                        f"https://download.pytorch.org/whl/{m.group(1) if m else 'cu126'}"
                        "（網址最後的 cu 加上 CUDA 版本；之後所有套件都只從那裡找）")
        else:
            tips.append(f"改裝給 CUDA {drv} 以下用的版本")
        tips.append("請使用者轉告管理員更新 GPU 驅動")
        return [], (f"{what} 是給 CUDA {vmaj}{'.%d' % vmin if vmin is not None else ''} 用的，容器的 GPU 驅動只支援到 "
                    f"CUDA {drv}：裝了也用不了 GPU，未下載、未安裝。可以這樣處理：" + "；或".join(tips) + "。")
    newer = [x for x in need if x[0][0] == dmaj and x[0][1] is not None and x[0][1] > dmin]
    if newer:
        (vmaj, vmin), what = max(newer, key=key)
        return [f"{what} 是給 CUDA {vmaj}.{vmin} 用的，容器的 GPU 驅動支援到 CUDA {drv}。主版本相同時通常可以用"
                f"（CUDA 的次版本相容），但執行時才編譯 GPU 程式的功能可能不能用；要確定，可以在 {CHECK} 裡實際用一次 GPU。"], None
    return [], None


def lib_packages(sonames):
    """Guess the Ubuntu package of each missing library the way Debian names library packages (libfoo.so.1 ->
    libfoo1, libfoo2.so.0 -> libfoo2-0, with t64 since Ubuntu 24.04), keeping the guesses this server's package
    lists know. Returns [(soname, package)], [sonames without a guess]."""
    cands = {}
    for so in sonames:
        m = re.fullmatch(r"(lib[A-Za-z0-9_+.-]+?)\.so\.([0-9][0-9.]*)", so)
        names = []
        if m:
            for base in dict.fromkeys((m.group(1).lower(), m.group(1).lower().replace("-", ""))):
                name = base + ("-" if base[-1].isdigit() else "") + m.group(2)
                names += [name, name + "t64"]
        cands[so] = [n for n in names if APT_WORD.match(n)]
    known = set()
    every = sorted({n for ns in cands.values() for n in ns})
    if every and shutil.which("apt-cache"):
        r = subprocess.run(["apt-cache", "show", "--no-all-versions"] + every, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                           env=dict(os.environ, LC_ALL="C"))
        known = {l.split(":", 1)[1].strip() for l in r.stdout.splitlines() if l.startswith("Package:")}
    found, unknown = [], []
    for so in sonames:
        hit = next((n for n in cands[so] if n in known), None)
        if hit:
            found.append((so, hit))
        else:
            unknown.append(so)
    return found, unknown


def direct_names(reqs):
    """What requirements.txt names: the new environment must import these."""
    return [{"name": re.match(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?", r).group(0), "marker": ";" in r}
            for r in reqs]


def read_check(root):
    try:
        raw = (root / CHECK).read_bytes()
    except FileNotFoundError:
        return None
    except OSError as e:
        raise Stop(f"讀不到 {CHECK}（{e}）", 2)
    if len(raw) > CHECK_MAX:
        raise Stop(f"{CHECK} 超過 {CHECK_MAX // 1024} KB：只放檢查環境用的幾行指令。", 2)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Stop(f"{CHECK} 不是 UTF-8 文字。", 2)


def build_failed(res, rc, old, names, fallback=True):
    """What to say when the container did not finish a usable environment. fallback: the container has the
    environment of the lock as it was, ready and checked, for tp run to go back to if the lists are changed back."""
    lines = []
    if rc not in (0, 1):
        lines.append(f"容器裡的安裝沒有完成（結束碼 {rc}"
                     + ("，可能是記憶體不足、被系統強制結束" if rc in (137, -9) else "") + "），原因在上面。")
    if res and res.get("missing"):
        found, unknown = lib_packages(res["missing"])
        if found:
            lines.append("缺少的系統函式庫可能由這些 Ubuntu 套件提供，可以加進 apt.txt 再執行 tp env："
                         + "、".join(f"{pkg}（{so}）" for so, pkg in found))
        if unknown:
            lines.append("沒猜到哪個 Ubuntu 套件提供這些函式庫（可以在 packages.ubuntu.com 用檔名搜尋）：" + "、".join(unknown))
    if res and res.get("kept"):
        lines.append(f"{LOCK} 沒有更新，容器裡的環境也沒改；在 tp env 成功之前，tp run、tp bg 不會執行。"
                     f"修正後再執行 tp env（例如把缺的系統套件加進 {APT}，或修正 {CHECK}）。")
    elif old and not fallback:
        # Changing the lists back would not help: the container has no usable environment for the lock either
        # (never built here, removed, the base changed, or tp env's build steps changed since: BUILDER).
        lines.append(f"套件環境沒有裝好，{LOCK} 沒改。容器裡也沒有 {LOCK} 記下的環境可以沿用（還沒裝過、被刪掉了、"
                     "容器的基礎環境變了，或 tp env 更新後要照新的規則重新安裝和檢查）：在 tp env 成功之前，tp run、tp bg 不會執行。"
                     "照上面的原因修正後再執行 tp env。")
    elif old:
        lines.append(f"套件環境沒有更新，{LOCK} 也沒改；這次沒有動到容器裡原有的環境。修正後再執行 tp env；"
                     f"或把 {'、'.join(names)} 改回上次 tp env 成功時的內容（例如 git checkout -- {' '.join(names)}），"
                     "tp run、tp bg 就照舊使用原有的環境。")
    else:
        lines.append(f"這個專案還沒有可用的套件環境（沒有建立 {LOCK}）：修正後再執行 tp env。")
    return "\ntp: ".join(lines)


def describe(lock, old, info, reused, notes):
    lines = []
    if lock["pip"]:
        lines.append(f"  Python 套件（{REQ}）：裝 {len(lock['pip'])} 個")
        for e in lock["pip"]:
            base = info["dists"].get(norm(e["name"]))
            note = f"（容器原有 {base['version']}，這個專案改用這個版本）" if base else ""
            lines.append(f"    {e['name']} {e['version']}{note}")
    elif REQ in lock.get("_specs", ()):
        lines.append(f"  Python 套件（{REQ}）：容器原有的已經符合，不用另外裝")
    if lock["apt"] or lock.get("skipped"):
        asked = {w.split("=", 1)[0] for w in lock.get("_apt_words", [])}
        top = [e for e in lock["apt"] if e["name"] in asked]
        deps = [e for e in lock["apt"] if e["name"] not in asked]
        lines.append(f"  系統套件（{APT}）：裝 {len(lock['apt'])} 個" + (f"，其中 {len(deps)} 個是相依套件" if deps and asked else ""))
        for e in (top if asked else lock["apt"]):
            lines.append(f"    {e['name']} {e['version']}")
        if deps and asked:
            lines.append("    相依套件：" + "、".join(e["name"] for e in deps))
        present = sorted(asked - {e["name"] for e in lock["apt"]} - {s["name"] for s in lock.get("skipped", [])})
        if present:
            lines.append("    容器原有，不用裝：" + "、".join(present))
        for s in lock.get("skipped", []):
            lines.append(f"    略過 {s['name']} {s['candidate']}：沿用容器原有的 {s['container'] or '版本'}（C 函式庫要和容器的系統一致）")
    elif lock.get("_apt_words"):
        lines.append(f"  系統套件（{APT}）：容器原有的已經符合，不用另外裝")
    if reused:
        lines.append(f"  沿用 {LOCK} 記下的版本")
    elif old:
        before = {(k, norm(e["name"])): e["version"] for k, e in entries(old)}
        after = {(k, norm(e["name"])): e["version"] for k, e in entries(lock)}
        added = [n for (k, n) in after if (k, n) not in before]
        gone = [n for (k, n) in before if (k, n) not in after]
        changed = [f"{n} {before[(k, n)]} → {v}" for (k, n), v in after.items() if (k, n) in before and before[(k, n)] != v]
        diff = [f"新增 {'、'.join(added)}" if added else "", f"移除 {'、'.join(gone)}" if gone else "",
                f"版本改變 {'、'.join(changed)}" if changed else ""]
        diff = [d for d in diff if d]
        lines.append(f"  和 {LOCK} 相比：" + ("；".join(diff) if diff else "套件和版本都沒變"))
    for n in notes:
        lines.append(f"  注意：{n}")
    return lines


def save_lock(root, lock):
    data = {k: v for k, v in lock.items() if not k.startswith("_")}
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    p = root / LOCK
    try:
        if p.read_text(encoding="utf-8") == text:
            return False
    except OSError:
        pass
    tmp = root / f".{LOCK}.{os.getpid()}.tmp"
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, p)
    return True


def tidy_cache(lock):
    keep = {(k, e["file"]) for k, e in entries(lock)} | {("tools", RESOLVER["file"])}
    old = time.time() - KEEP_DAYS * 86400
    for kind in ("pip", "apt", "tools"):
        d = CACHE / kind
        if not d.is_dir():
            continue
        for p in d.iterdir():
            try:
                if (kind, p.name) in keep:
                    os.utime(p)
                elif p.stat().st_mtime < old or (p.name.endswith(".part") and p.stat().st_mtime < time.time() - 86400):
                    p.unlink()
            except OSError:
                pass


def cmd_env(args):
    if len(args) < 5 or any(a not in ("--check", "--yes") for a in args[5:]):
        raise Stop("用法：tp env [--check] [--yes]", 2)
    t = Target(*args[:5])
    check, yes = "--check" in args[5:], "--yes" in args[5:]
    root = t.root
    texts = {}
    for n in SPECS:
        try:
            texts[n] = (root / n).read_text(encoding="utf-8")
        except FileNotFoundError:
            pass
        except (OSError, UnicodeDecodeError) as e:
            raise Stop(f"讀不到 {n}（{e}）", 2)
    check_text = read_check(root)
    if not texts:
        if (root / LOCK).exists() and not check:
            (root / LOCK).unlink()
            say(f"專案根目錄沒有 {REQ}、{APT}：已刪除 {LOCK}，之後 tp run、tp bg 不使用套件環境。", err=False)
        else:
            say(f"專案根目錄沒有 {REQ}、{APT}，沒有要裝的套件。", err=False)
        if check_text is not None:
            say(f"{CHECK} 只在有 {REQ} 或 {APT} 時使用，這次沒有執行。", err=False)
        return 0
    reqs, opts, errors = parse_requirements(texts.get(REQ, ""))
    words, more = parse_apt(texts.get(APT, ""))
    errors += more
    if errors:
        raise Stop("\n".join(["請先修正：", *("  " + e for e in errors)]) + "\n（未下載、未傳送、未安裝）", 2)
    check_tools(bool(reqs), bool(words))
    spec = spec_hash(root)
    old, problem = read_lock(root)
    if problem:
        say(f"{problem}，重新解析。")
    info = probe(t, want_status=bool(words))
    check_compatible(info, bool(reqs), bool(words))
    reused = bool(old and old["spec"] == spec and old["base"]["fingerprint"] == info["fingerprint"])
    conflicts = []
    if reused:
        lock = dict(old)
    else:
        say("解析套件（在這台，用容器現有的套件版本比對）…")
        with tempfile.TemporaryDirectory(prefix="tp-env.") as tmp:
            pip_items, conflicts = resolve_pip(reqs, opts, info, old, Path(tmp)) if reqs else ([], [])
            apt_items, skipped = resolve_apt(words, info, Path(tmp)) if words else ([], [])
        lock = {"format": FORMAT, "id": "", "spec": spec,
                "base": {"python": info["python"], "os": " ".join(info["os"][k] for k in ("ID", "VERSION_ID", "VERSION_CODENAME")),
                         "arch": info["machine"], "fingerprint": info["fingerprint"]},
                "pip": pip_items, "apt": apt_items, "skipped": skipped}
        lock["id"] = lock_id(lock)
    lock["_specs"], lock["_apt_words"] = tuple(texts), words
    eid = env_id(lock)
    state = info["envs"].get(eid, {})
    ready = bool(state.get("ready"))
    # An environment that is ready and current is used as it is; the project's check runs again when the lists or
    # the check itself changed since the last tp env that succeeded.
    build_needed = not (ready and state.get("probe_ok")) or (check_text is not None and not reused)
    notes, cuda_stop = check_cuda(lock["pip"], info)
    # Only files the container does not have yet are sent, and only those are downloaded if missing here.
    send = [] if ready else [(k, e) for k, e in entries(lock) if info["cache"].get(f"{k}/{e['file']}") != e["size"]]
    download = [(k, e) for k, e in send if not cached(k, e)]
    down_bytes = sum(e["size"] for k, e in download)
    send_bytes = sum(e["size"] for k, e in send)
    disk = sum(e["installed"] for e in lock["apt"]) + 3 * sum(e["size"] for e in lock["pip"])
    say(f"tp env：{root}（容器的 {t.rdir}/.tp/env/{eid}）", err=False)
    for line in describe(lock, old, info, reused, notes):
        print(line)
    if check_text is not None:
        print(f"  {CHECK}：" + ("新環境裝好、內建檢查通過後執行" if not ready else
                                "容器裡的環境會再執行一次" if build_needed else "上次已經通過")
              + ("" if ready and not build_needed else "（任何一行失敗都算沒通過）"))
    if ready:
        print("  容器裡已經裝好這個環境" + ("" if state.get("probe_ok") else "，但容器的基礎環境變了，要重新檢查（不用重裝）"))
    else:
        print(f"  下載到這台：{human(down_bytes)}（{len(download)} 個檔案，已下載過的不再下載）")
        print(f"  傳到容器：{human(send_bytes)}（{len(send)} 個檔案，容器裡已有的不再傳）")
        print(f"  裝好後約佔容器的磁碟 {human(disk)}（容器的 {t.tp_base} 還剩 {human(info['free'])}）")
    sys.stdout.flush()
    if conflicts:
        raise Stop("裝了以後會和容器原有的套件衝突（pip check）：\n" + "\n".join("    " + c for c in conflicts)
                   + f"\ntp: 未下載、未安裝。可以放寬 {REQ} 的版本條件，或把衝突的另一個套件也寫進 {REQ}，讓 pip 一起挑出相容的版本。")
    if cuda_stop:
        raise Stop(cuda_stop)
    if check:
        say("--check：只列出要裝什麼、要傳多少，未下載套件、未傳送、未安裝。", err=False)
        return 0
    if max(down_bytes, send_bytes) > GUARD and not yes:
        raise Stop(f"這次要下載 {human(down_bytes)}、傳到容器 {human(send_bytes)}，超過 {human(GUARD)}，"
                   "未下載、未傳送。把上面的套件和大小告訴使用者，同意後執行：tp env --yes", 3)
    if download:
        CACHE.joinpath("pip").mkdir(parents=True, exist_ok=True)
        CACHE.joinpath("apt").mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(CACHE).free
        if free - down_bytes < RESERVE:
            raise Stop(f"這台的磁碟剩 {human(free)}，下載 {human(down_bytes)} 後會不到 1 GB，未下載。請使用者清出空間。")
        say(f"下載 {len(download)} 個檔案（{human(down_bytes)}）到 {CACHE}…")
        started = time.monotonic()
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            for f in [pool.submit(fetch, k, e) for k, e in download]:
                f.result()
        say(f"下載完成，校驗值都相符（{round(time.monotonic() - started)} 秒）。")
    for k, e in send:
        if sha256_file(CACHE / k / e["file"]) != e["sha256"]:
            (CACHE / k / e["file"]).unlink()
            raise Stop(f"這台快取的 {e['file']} 校驗值不符（已刪除），再執行一次 tp env 會重新下載。")
    if send:
        r = subprocess.run(t.ssh + [t.host, "mkdir -p %s %s" % (shlex.quote(t.cache + "/pip"), shlex.quote(t.cache + "/apt"))],
                           stdin=subprocess.DEVNULL)
        if r.returncode == 255:
            unreachable(t)
        if r.returncode:
            raise Stop(f"無法在容器建立 {t.cache}（結束碼 {r.returncode}），未傳送。")
        say(f"傳 {len(send)} 個檔案（{human(send_bytes)}）到容器的 {t.cache}（中斷了就再執行 tp env，傳完的不會重傳）…")
        with tempfile.NamedTemporaryFile("w", prefix="tp-env.", suffix=".list", encoding="utf-8") as lst:
            lst.write("".join(f"{k}/{e['file']}\n" for k, e in send))
            lst.flush()
            cmd = ["rsync", "-a", "--partial-dir=.rsync-partial", f"--files-from={lst.name}", "-e", " ".join(t.ssh)]
            if sys.stdout.isatty():
                cmd.append("--info=progress2")
            r = subprocess.run(cmd + [f"{CACHE}/", f"{t.host}:{t.cache}/"], stdin=subprocess.DEVNULL)
        if r.returncode == 255:
            unreachable(t)
        if r.returncode:
            raise Stop(f"傳到容器沒有完成（rsync 結束碼 {r.returncode}）。再執行一次 tp env 會接著傳。")
    if build_needed:
        build = {"dpkg": DPKG, "rdir": t.rdir, "cache": t.cache, "id": eid, "keep_days": KEEP_DAYS,
                 "pip": [{"name": e["name"], "version": e["version"], "file": e["file"], "sha256": e["sha256"],
                          "size": e["size"]} for e in lock["pip"]],
                 "apt": [{"name": e["name"], "file": e["file"], "sha256": e["sha256"], "installed": e["installed"]}
                         for e in lock["apt"]],
                 "direct": direct_names(reqs), "check": check_text, "verify": VERIFY}
        r = remote_python(t, BUILD, build, capture=True)
        res = None
        for line in reversed(r.stdout.decode("utf-8", "replace").splitlines()):
            if line.startswith("TP-ENV-RESULT:"):
                res = json.loads(line[len("TP-ENV-RESULT:"):])
                break
        if r.returncode == 3:
            raise Stop("", 3)
        if r.returncode or not (res and res.get("ok")):
            prior = info["envs"].get(env_id(old), {}) if old and not reused else {}
            raise Stop(build_failed(res, r.returncode, old, list(texts) + ([CHECK] if check_text is not None else []),
                                    bool(prior.get("ready") and prior.get("probe_ok"))))
    changed = save_lock(root, lock)
    tidy_cache(lock)
    say(f"套件環境已就緒（容器的 .tp/env/{eid}）：tp run、tp bg、tp sh 會自動使用。", err=False)
    if changed:
        say(f"已更新 {LOCK}（記下確切版本和校驗值），請和 {'、'.join(texts)} 一起提交到 Git。", err=False)
    return 0


def main(argv):
    for s in (sys.stdout, sys.stderr):
        s.reconfigure(encoding="utf-8", errors="replace")
    try:
        if argv[:1] == ["check-local"]:
            return check_local(argv[1:])
        if argv[:1] == ["env"]:
            return cmd_env(argv[1:])
        raise Stop("用法：tp-env.py check-local <專案根目錄> run|bg|sh，或 tp-env.py env …（由 tp 呼叫）", 2)
    except Stop as e:
        if str(e):
            say(str(e))
        return e.code
    except KeyboardInterrupt:
        say("已中斷。容器裡正在進行的安裝和檢查也會停下，原有的環境不動。"
            "再執行一次 tp env 會接著做（下載完、傳完的檔案不會重來）。")
        return 130
    except Exception as e:      # a bug or something unforeseen: one line instead of a traceback
        if os.environ.get("TP_ENV_DEBUG"):
            raise
        import traceback
        here = [f.lineno for f in traceback.extract_tb(e.__traceback__) if f.filename == __file__]
        say(f"tp env 出了意料之外的錯誤（{type(e).__name__}: {e}"
            + (f"；tp-env.py 第 {here[-1]} 行" if here else "") + "），沒有完成。請把這段訊息告訴使用者。")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
