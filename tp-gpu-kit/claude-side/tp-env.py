#!/usr/bin/env python3
"""tp-gpu project environments. Used by tp: tp env, and before tp run, tp bg and tp sh.

A project lists what it needs at its root: requirements.txt (Python packages, PyPI wheels only)
and apt.txt (Ubuntu packages). tp env resolves them on this server against what the container
already has, downloads every file here (~/.cache/tp/env) and checks its SHA-256, sends the files
to the container (<TP_BASE>/.tp-cache/env) and builds the project's own environment there
(<project>/.tp/env/<id>): wheels go into a venv that still sees the container's packages, and
Ubuntu packages are unpacked into root/ without running their maintainer scripts and without
root rights. Nothing else in the container changes and the GPU server is not touched.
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
BUILDER = "1"               # bump when the container-side build changes, so environments are rebuilt
LOCK = "tp-env.lock"
REQ = "requirements.txt"
APT = "apt.txt"
SPECS = (REQ, APT)
MB = 1024 * 1024
GUARD = 500 * MB            # downloads or transfers above this need --yes
RESERVE = 1024 * MB         # this server keeps at least this much disk free after downloading
KEEP_DAYS = 60              # cached files unused this long are deleted, here and in the container
# Tests point these at this server; nobody else needs them.
BASE_PY = os.environ.get("TP_ENV_PYTHON") or "/opt/venv/bin/python3"
DPKG = os.environ.get("TP_ENV_DPKG") or "/var/lib/dpkg/status"
CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "tp" / "env"
LAUNCHPAD = "https://launchpad.net/ubuntu/+archive/primary/+files/"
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
INDEX = re.compile(r"(-i|--index-url|--extra-index-url)(?:\s*=\s*|\s+)(\S+)\Z")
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
            if m and HTTPS.match(m.group(2)):
                opts.append(("--index-url" if m.group(1) == "-i" else m.group(1), m.group(2)))
            else:
                errors.append(f"{REQ} 第 {no} 行：選項只接受 --index-url、--extra-index-url，網址要是 https、"
                              f"不含帳號密碼：{raw.strip()}")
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
    for name in SPECS:
        h.update(name.encode() + b"\0")
        try:
            h.update(b"1" + (root / name).read_bytes())
        except FileNotFoundError:
            h.update(b"0")
        h.update(b"\0")
    return h.hexdigest()


def lock_id(lock):
    body = {"builder": BUILDER, "base": lock["base"]["fingerprint"],
            "pip": [[e["name"], e["version"], e["sha256"]] for e in lock["pip"]],
            "apt": [[e["name"], e["version"], e["arch"], e["sha256"]] for e in lock["apt"]]}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]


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
        print(lock["id"])
        return 0
    if not specs:
        why = f"專案根目錄沒有 {REQ}、{APT}，卻有 {LOCK}"
    elif problem:
        why = problem
    elif not lock:
        why = f"{'、'.join(specs)} 還沒用 tp env 裝進容器"
    else:
        why = f"{'、'.join(specs)} 在上次 tp env 之後改過"
    if mode == "sh":
        if lock and specs:
            say(f"{why}；這次先用上次 tp env 裝好的環境（要更新請執行 tp env）。")
            print(lock["id"])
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
where = A["rdir"] if os.path.isdir(A["rdir"]) else A["base"]
out = {"python": platform.python_version(), "libc": " ".join(platform.libc_ver()), "machine": platform.machine(),
       "os": {k: osr.get(k, "") for k in ("ID", "VERSION_ID", "VERSION_CODENAME")}, "dpkg_arch": arch,
       "multiarch": sysconfig.get_config_var("MULTIARCH") or "", "dists": dists, "fingerprint": h.hexdigest(),
       "cache": cache, "envs": envs, "free": shutil.disk_usage(where).free}
if A["want_status"]:
    out["status_z"] = base64.b64encode(zlib.compress(status, 9)).decode()
print("TP-ENV-JSON:" + json.dumps(out))
'''

BUILD = r'''
import fcntl, hashlib, shlex, shutil, site, stat, sysconfig, tarfile, time

def say(msg):
    print("tp: " + msg, file=sys.stderr, flush=True)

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
    libs = [d for d in (os.path.join(ROOT, "usr", "lib", TRIPLET), os.path.join(ROOT, "usr", "lib")) if os.path.isdir(d)]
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

paths = probe_paths()
probe = probe_text(paths)
try:
    with open(os.path.join(ENV, "ready"), encoding="utf-8") as f:
        ready = f.read().strip() == EID
except OSError:
    ready = False
if ready:
    write_activate(paths, probe)
    clean_up()
    say("容器裡已經有這個套件環境，更新了檢查記錄。")
    sys.exit(0)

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

if os.path.lexists(ENV):
    shutil.rmtree(ENV)
os.makedirs(ENV)
started = time.monotonic()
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

r = subprocess.run([sys.executable, "-I", "-m", "venv", "--without-pip", VENV], stdin=subprocess.DEVNULL)
if r.returncode:
    fail("建立 venv 失敗（結束碼 %d）" % r.returncode)
if A["pip"]:
    say("安裝 %d 個 Python 套件…" % len(A["pip"]))
    wheels = [os.path.join(CACHE, "pip", e["file"]) for e in A["pip"]]
    r = subprocess.run([sys.executable, "-I", "-m", "pip", "--python", os.path.join(VENV, "bin", "python"), "install",
                        "--no-index", "--no-deps", "--no-cache-dir", "--disable-pip-version-check", "--no-input",
                        "--no-warn-script-location", "--only-binary=:all:", "--progress-bar", "off", "-q"] + wheels,
                       stdin=subprocess.DEVNULL, env=PIP_ENV)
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
write_activate(paths, probe)
with open(os.path.join(ENV, "ready"), "w", encoding="utf-8") as f:
    f.write(EID + "\n")
clean_up()
say("容器裡的安裝完成（%d 秒）。" % round(time.monotonic() - started))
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
                                 "want_status": want_status}, capture=True)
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


def resolve_pip(reqs, opts, info, old, tmp):
    shadow = tmp / "shadow"
    subprocess.run([sys.executable, "-I", "-m", "venv", "--without-pip", str(shadow)], check=True,
                   stdin=subprocess.DEVNULL)
    shadow_py = shadow / "bin" / "python"
    sp = shadow / "lib" / ("python%d.%d" % sys.version_info[:2]) / "site-packages"
    for d in info["dists"].values():
        write_stub(sp, d)
    reqfile = tmp / "requirements.txt"
    reqfile.write_text("".join(f"{o} {u}\n" for o, u in opts) + "".join(r + "\n" for r in reqs), encoding="utf-8")
    report = tmp / "report.json"
    env = pip_environment()
    cmd = [sys.executable, "-I", "-m", "pip", "--python", str(shadow_py), "install", "--dry-run",
           "--only-binary=:all:", "--disable-pip-version-check", "--no-input", "--progress-bar", "off", "-q",
           "--report", str(report), "-r", str(reqfile)]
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
    else:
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
    # Conflicts with the container's packages (for example torch wanting another numpy): warn, do not stop.
    before = pip_check(shadow_py, env)
    for e in items:
        for p in sp.glob("*.dist-info"):
            if norm(p.name.rsplit("-", 1)[0]) == norm(e["name"]):
                shutil.rmtree(p)
        req, rp = requires[e["name"]]
        write_stub(sp, {"name": e["name"], "version": e["version"], "requires": req, "requires_python": rp})
    warnings = sorted(pip_check(shadow_py, env) - before)
    items.sort(key=lambda e: norm(e["name"]))
    return items, warnings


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


def describe(lock, old, info, reused, warnings):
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
    for w in warnings:
        lines.append(f"  注意（pip check）：{w}")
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
    keep = {(k, e["file"]) for k, e in entries(lock)}
    old = time.time() - KEEP_DAYS * 86400
    for kind in ("pip", "apt"):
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
    if not texts:
        if (root / LOCK).exists() and not check:
            (root / LOCK).unlink()
            say(f"專案根目錄沒有 {REQ}、{APT}：已刪除 {LOCK}，之後 tp run、tp bg 不使用套件環境。", err=False)
        else:
            say(f"專案根目錄沒有 {REQ}、{APT}，沒有要裝的套件。", err=False)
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
    warnings = []
    if reused:
        lock = dict(old)
    else:
        say("解析套件（在這台，用容器現有的套件版本比對）…")
        with tempfile.TemporaryDirectory(prefix="tp-env.") as tmp:
            pip_items, warnings = resolve_pip(reqs, opts, info, old, Path(tmp)) if reqs else ([], [])
            apt_items, skipped = resolve_apt(words, info, Path(tmp)) if words else ([], [])
        lock = {"format": FORMAT, "id": "", "spec": spec,
                "base": {"python": info["python"], "os": " ".join(info["os"][k] for k in ("ID", "VERSION_ID", "VERSION_CODENAME")),
                         "arch": info["machine"], "fingerprint": info["fingerprint"]},
                "pip": pip_items, "apt": apt_items, "skipped": skipped}
        lock["id"] = lock_id(lock)
    lock["_specs"], lock["_apt_words"] = tuple(texts), words
    eid = lock["id"]
    state = info["envs"].get(eid, {})
    ready = bool(state.get("ready"))
    # Only files the container does not have yet are sent, and only those are downloaded if missing here.
    send = [] if ready else [(k, e) for k, e in entries(lock) if info["cache"].get(f"{k}/{e['file']}") != e["size"]]
    download = [(k, e) for k, e in send if not cached(k, e)]
    down_bytes = sum(e["size"] for k, e in download)
    send_bytes = sum(e["size"] for k, e in send)
    disk = sum(e["installed"] for e in lock["apt"]) + 3 * sum(e["size"] for e in lock["pip"])
    say(f"tp env：{root}（容器的 {t.rdir}/.tp/env/{eid}）", err=False)
    for line in describe(lock, old, info, reused, warnings):
        print(line)
    if ready:
        print("  容器裡已經裝好這個環境" + ("" if state.get("probe_ok") else "，但容器的基礎環境變了，要更新檢查記錄（不用重裝）"))
    else:
        print(f"  下載到這台：{human(down_bytes)}（{len(download)} 個檔案，已下載過的不再下載）")
        print(f"  傳到容器：{human(send_bytes)}（{len(send)} 個檔案，容器裡已有的不再傳）")
        print(f"  裝好後約佔容器的磁碟 {human(disk)}（容器的 {t.tp_base} 還剩 {human(info['free'])}）")
    sys.stdout.flush()
    if check:
        say("--check：只列出要裝什麼、要傳多少，未下載、未傳送、未安裝。", err=False)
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
    if not (ready and state.get("probe_ok")):
        build = {"dpkg": DPKG, "rdir": t.rdir, "cache": t.cache, "id": eid, "keep_days": KEEP_DAYS,
                 "pip": [{"file": e["file"], "sha256": e["sha256"], "size": e["size"]} for e in lock["pip"]],
                 "apt": [{"name": e["name"], "file": e["file"], "sha256": e["sha256"], "installed": e["installed"]}
                         for e in lock["apt"]]}
        r = remote_python(t, BUILD, build, capture=False)
        if r.returncode:
            raise Stop("", r.returncode if r.returncode in (1, 3) else 1)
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
        say("已中斷。再執行一次 tp env 會接著做（下載完、傳完的檔案不會重來）。")
        return 130


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
