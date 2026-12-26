#!/usr/bin/env python3
"""在管理电脑上提取和分发 tp-gpu-kit R2.3.6。仅用标准库和系统 OpenSSH。"""
import argparse
from contextlib import ExitStack
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import secrets
import select
import shlex
import stat
import subprocess
import sys
import tempfile
import time
from zipfile import BadZipFile, ZipFile

HERE = Path(__file__).resolve().parent
MASTER = "tp-gpu-kit-r2.3.6.zip"
MASTER_SHA = "900c3e05fb36c68176d575a3a4a1be09476f2b807a99dd9a4de77b119c0115ba"
# 固定为此次发布的五个 ZIP。不会根据源目录中可被替换的清单自动信任新包。
PACKAGES = {
    "jump":   ("跳板机", "e002d95d421f532f0a44d60585037d39a8205b8d640b1e2549d06bc96584a5c2", "sudo python3 -I claude-side.py jump"),
    "switch": ("Switch 服务器", "a13dd8bb43034ea6a77753cec71f0e281949ed5bd54135678f4301f38c2baddb", "sudo python3 -I gpu-side.py switch"),
    "build":  ("镜像构建机", "f61daaaaffe70389eed4c6dd13bc50fc13b8c1cfed8892412ee99d18649a03f1", "python3 -I gpu-side.py build"),
    "gpu":    ("GPU 宿主机", "9c0adabf521102dccf4632e77a04bce62940ec8bc44eea3970dd75ce177a43d5", "sudo python3 -I gpu-side.py gpu"),
    "claude": ("Claude 服务器", "6f9004a935d36295e53bbe2ae12d636c9896fa180d1d65ee33654470b89ee5c0", "sudo python3 -I claude-side.py claude"),
}
SSH = ["/usr/bin/ssh", "-T", "-oStrictHostKeyChecking=yes", "-oUpdateHostKeys=no",
       "-oForwardAgent=no", "-oForwardX11=no", "-oClearAllForwardings=yes",
       "-oPermitLocalCommand=no", "-oRemoteCommand=none", "-oControlPath=none",
       "-oControlMaster=no", "-oConnectTimeout=15", "-oConnectionAttempts=1",
       "-oServerAliveInterval=15", "-oServerAliveCountMax=2"]
HOST = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_+.~-]{0,63}@)?[A-Za-z0-9_][A-Za-z0-9_.+-]{0,252}")
ROOT = "tp-gpu-kit/"
LIMIT = 2 * 1024 * 1024


class Error(Exception):
    pass


def filename(role):
    return "tp-" + role + ".zip"


def read_file(p):
    if p.is_symlink() or not p.is_file() or p.stat().st_size > LIMIT:
        raise Error("不是预期的 R2.3.6 文件，已停止。请检查 " + str(p))
    with p.open("rb") as f:
        return f.read(LIMIT + 1)


def find_source(value):
    if value:
        p = Path(value).expanduser().absolute()
        if p.is_file():
            return p
        bases = [p]
    else:
        bases = [HERE, Path.cwd()]
    for base in bases:
        if (base / MASTER).is_file():
            return base / MASTER
        for sub in ("tp-gpu-kit/packages", "packages", ""):
            if (base / sub / "tp-claude.zip").is_file():
                return base / sub
    raise Error("未找到 R2.3.6。请把原版 R2.3.6 总包放在脚本旁边，或用 --source 指定总包或 packages 目录。")


def load_packages(src):
    result = {}
    if src.is_dir():
        for role in PACKAGES:
            result[role] = read_file(src / filename(role))
    else:
        raw = read_file(src)
        if sha256(raw).hexdigest() != MASTER_SHA:
            raise Error("总包与已核对的 R2.3.6 不符，未解压、未连接。请使用原始 R2.3.6 ZIP。")
        with ZipFile(BytesIO(raw)) as z:
            for role in PACKAGES:
                result[role] = z.read(ROOT + "packages/" + filename(role))
    for role, data in result.items():
        if sha256(data).hexdigest() != PACKAGES[role][1]:
            raise Error(filename(role) + " 校验不符，已停止。")
        with ZipFile(BytesIO(data)) as z:
            m = json.loads(z.read(ROOT + "release.json"))
            # R2.2.4 changed the Claude, jump and build roles; R2.2.5 and R2.2.6 change the GPU and Claude roles;
            # R2.3.5 and R2.3.6 change only the jump role, R2.2.7 and R2.3.2 to R2.3.4 only the GPU role, R2.3.0 and R2.3.1 both. Switch stays R2.2.2.
            expected_version = {"jump": "R2.3.6", "build": "R2.2.4", "gpu": "R2.3.4", "claude": "R2.2.6"}.get(role, "R2.2.2")
            if (m["role"], m["release"], m["protocol"]) != (role, expected_version, "TPGPU1"):
                raise Error("角色清单与 R2.3.6 不一致。")
            if set(z.namelist()) != {ROOT + f for f in m["files"]} | {ROOT + "release.json"}:
                raise Error("包内文件与角色清单不一致。")
            for name, digest in m["files"].items():
                if sha256(z.read(ROOT + name)).hexdigest() != digest:
                    raise Error("角色清单内文件校验失败。")
    return result


def extract(packages, out):
    content = {filename(k): v for k, v in packages.items()}
    content["SHA256SUMS"] = "".join(
        f"{sha256(v).hexdigest()}  {k}\n" for k, v in content.items()).encode("ascii")
    if out.is_symlink():
        raise Error("拒绝写入符号链接。")
    if out.exists():
        if out.is_dir() and all((out / n).is_file() and read_file(out / n) == b for n, b in content.items()):
            print("五个 ZIP 与校验文件已存在且一致，未重复写入。")
            return
        raise Error("输出目录已存在，未覆盖。请用 --out 指定新的目录。")
    out.mkdir(mode=0o700)
    for name, data in content.items():
        with (out / name).open("xb") as f:
            f.write(data)
        if read_file(out / name) != data:
            raise Error("本机写入后校验失败。")
    print("五个角色 ZIP 和 SHA256SUMS 已提取到", out)
    print("各管理员只接收对应 ZIP。请单独核对相应 SHA-256。")


# 此段只在接收端运行。每个 SSH 会话只带本角色的名称、摘要、长度及随机挑战。
# 目的主机检查通过之前不读安装包。禁止将本机的角色表、SSH 配置或总包加入这里。
RECEIVER = r'''
import hashlib, io, os, re, stat, sys, tempfile, zipfile
from pathlib import Path

role, digest, size, nonce = sys.argv[1:]
size = int(size)
home = Path.home()
dest = home / "tp-r2.3.6"
name = "tp-" + role + ".zip"
os.umask(0o077)

def stop(msg):
    print("R2ERR " + msg, flush=True)
    raise SystemExit(3)

def verify(blob):
    if len(blob) != size or hashlib.sha256(blob).hexdigest() != digest:
        stop("HASH")
    files = {}
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        for item in z.infolist():
            key = item.filename
            if (not key.startswith("tp-gpu-kit/") or set(key.split("/")) & {"", ".", ".."}
                or not stat.S_ISREG(item.external_attr >> 16) or key in files):
                stop("INVALID")
            files[key] = (z.read(item), 0o700 if (item.external_attr >> 16) & 0o111 else 0o600)
    files[name] = (blob, 0o600)
    return files

def compare(folder, files):
    pending = set(files)
    dirs = {p.as_posix() for k in files for p in Path(k).parents if p != Path(".")}
    for p in [folder] + list(folder.rglob("*")):
        st = p.lstat()
        if p.is_symlink() or st.st_uid != os.getuid() or st.st_mode & 0o022:
            stop("CONFLICT")
        if p == folder:
            continue
        rel = p.relative_to(folder).as_posix()
        if p.is_dir() and rel in dirs:
            continue
        if not p.is_file() or st.st_nlink != 1:
            stop("CONFLICT")
        if role == "build" and rel in ("tp-gpu-kit/tp-gpu-base.tar.gz", "tp-gpu-kit/tp-gpu-extra.tar.gz"):
            continue
        if rel not in files:
            stop("CONFLICT")
        data, mode = files[rel]
        if st.st_size != len(data) or st.st_mode & 0o700 != mode or p.read_bytes() != data:
            stop("CONFLICT")
        pending.discard(rel)
    if pending:
        stop("CONFLICT")

def main():
    if not re.fullmatch("[a-z]+", role) or not 0 < size <= 2097152:
        stop("INVALID")
    old_dirs = (home / "tp-r2", home / "tp-r2.1", home / "tp-r2.1.1", home / "tp-r2.1.2", home / "tp-r2.2",
                home / "tp-r2.2.1", home / "tp-r2.2.2", home / "tp-r2.2.3", home / "tp-r2.2.4", home / "tp-r2.2.5",
                home / "tp-r2.2.6", home / "tp-r2.2.7", home / "tp-r2.3.0", home / "tp-r2.3.1",
                home / "tp-r2.3.2", home / "tp-r2.3.3", home / "tp-r2.3.4", home / "tp-r2.3.5")
    if role != "claude" and (Path("/opt/tp-gpu/site.code").exists()
                             or any((d / "tp-claude.zip").exists() for d in old_dirs)):
        stop("ROLE")
    if role == "claude" and any(p.name != name for d in old_dirs for p in d.glob("tp-*.zip")):
        stop("ROLE")
    if role == "claude" and any(Path(p).exists() for p in
                              ("/etc/tp-tunnel", "/etc/ssh/tp-relay", "/srv/tp-gpu", "/srv/tp-vm")):
        stop("ROLE")
    ident = Path("/etc/machine-id")
    if not ident.is_file():
        stop("IDENTITY")
    mid = ident.read_bytes().strip()
    if not re.fullmatch(b"[a-fA-F0-9]{32}", mid) or mid == b"0" * 32:
        stop("IDENTITY")
    tag = hashlib.sha256(nonce.encode("ascii") + mid.lower()).hexdigest()
    state = "NEW"
    if os.path.lexists(dest):
        archive = dest / name
        if (dest.is_symlink() or not dest.is_dir() or archive.is_symlink()
            or not archive.is_file() or archive.stat().st_size != size):
            stop("CONFLICT")
        files = verify(archive.read_bytes())
        compare(dest, files)
        state = "SAME"
    print("R2READY", tag, state, flush=True)
    if sys.stdin.buffer.readline(32) != b"SEND\n":
        return
    if state == "NEW":
        files = verify(sys.stdin.buffer.read(size + 1))
        with tempfile.TemporaryDirectory(dir=home, prefix=".tp-delivery-") as work:
            tmp = Path(work)
            for rel, (data, mode) in files.items():
                p = tmp / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                with p.open("xb") as f:
                    f.write(data)
                p.chmod(mode)
            compare(tmp, files)
            # Exclusive mkdir reserves the final name. Never replace a previous installation.
            dest.mkdir(mode=0o700)
            (tmp / name).rename(dest / name)
            (tmp / "tp-gpu-kit").rename(dest / "tp-gpu-kit")
            compare(dest, files)
    else:
        if dest.is_symlink() or not dest.is_dir():
            stop("CONFLICT")
        compare(dest, files)
    print("R2OK", digest, state, flush=True)

try:
    main()
except FileExistsError:
    stop("CONFLICT")
except (OSError, ValueError, zipfile.BadZipFile):
    stop("IO")
'''

MESSAGES = {
    "CONFLICT": "~/tp-r2.3.6 已存在且不匹配、被修改或权限异常。未覆盖，请在该机核对。",
    "ROLE": "检测到与本角色冲突的服务，请核对主机。",
    "HASH": "远端安装包 SHA-256 或长度不符，请核对传输及已有文件。",
    "IDENTITY": "目标系统无法提供可比对的机器标识，无法排除重复主机。",
    "INVALID": "接收端拒绝了包结构或角色。",
    "IO": "远端检查或写入失败，请检查主目录权限、磁盘空间及机器标识。",
}


def hostpart(s):
    return s.rsplit("@", 1)[-1].lower().rstrip(".")


def targets(args):
    answers = {}
    if args:
        for pair in args:
            role, eq, host = pair.partition("=")
            if not eq or role not in PACKAGES or role in answers or not host:
                raise Error("请按 --target 角色=SSH别名 指定，每个角色只填一次。")
            answers[role] = host
    else:
        print("\n输入管理电脑上已验证的 SSH 别名，也可以填写 user@host。回车跳过该角色。")
        print("GPU 只填写宿主机。VM 由宿主机按原流程交接。")
        for role, (title, _, _) in PACKAGES.items():
            host = input(f"  {title} [{role}]  ").strip()
            if host:
                answers[role] = host
    seen = set()
    for host in answers.values():
        if not HOST.fullmatch(host):
            raise Error("请输入 SSH 别名或 user@host。端口和跳板请在 ~/.ssh/config 中设置。")
        if hostpart(host) in seen:
            raise Error("多个角色指向同一个主机名，未分发。请逐一核对。")
        seen.add(hostpart(host))
    return answers


def preview(plan, offline, ssh, check=False):
    print("\n预检对象   只报告检查结果，不上传 ZIP" if check else "\n分发清单   每台只收对应 ZIP，目标目录为 ~/tp-r2.3.6/")
    endpoints, jumps = {}, {}
    for role, host in plan.items():
        print(f"  {PACKAGES[role][0]}   {filename(role)}  →  {host}")
        if offline:
            continue
        p = subprocess.run(ssh + ["-G", host], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, timeout=15, check=False)
        if p.returncode:
            raise Error("SSH 配置读取失败，请核对主机别名。")
        config = {}
        for line in p.stdout.decode(errors="replace").splitlines():
            k, _, v = line.partition(" ")
            if k in ("hostname", "user", "port", "proxyjump", "proxycommand"):
                config[k] = v.strip()
        if not all(config.get(k) for k in ("hostname", "user", "port")):
            raise Error("无法确认 SSH 连接目标，已停止。")
        key = (hostpart(config["hostname"]), config["port"])
        if key in endpoints.values():
            raise Error("不同 SSH 别名解析到同一主机和端口，未分发。")
        endpoints[role] = key
        jump = config.get("proxyjump", "none")
        jumps[role] = jump
        detail = "{user}@{hostname}  端口 {port}".format(**config)
        if jump != "none":
            detail += "  经 " + jump
        elif config.get("proxycommand", "none") != "none":
            detail += "  使用自定义 ProxyCommand，请手动核对实际路径"
        print("    " + "".join(c for c in detail if c.isprintable()))
    if not offline and "claude" in plan:
        forbidden = {hostpart(plan["claude"]), endpoints["claude"][0]}
        for r, jump in jumps.items():
            if r != "claude" and jump != "none" and any(
                    hostpart(h).split(":")[0] in forbidden for h in jump.split(",")):
                raise Error("有其他角色明确经过 Claude 服务器转发，已停止。请核对 SSH 路由。")


def refusal(line):
    code = line.decode("ascii", "ignore").strip().split(" ")
    if len(code) == 2 and code[0] == "R2ERR":
        return MESSAGES.get(code[1], "远端拒绝操作。")
    return "未收到预期回执。请检查 SSH 登录、已信任的主机密钥、远端 Python 3 和登录脚本输出。"


def ready(p):
    # SSH 普通登录提示留在本机终端。只接受一行固定格式的接收端回执。
    data = bytearray()
    deadline = time.monotonic() + 90
    while b"\n" not in data and len(data) < 256:
        if not select.select([p.stdout], [], [], max(0, deadline - time.monotonic()))[0]:
            raise Error("等待远端预检超时。")
        chunk = os.read(p.stdout.fileno(), 256)
        if not chunk:
            break
        data.extend(chunk)
    m = re.fullmatch(rb"R2READY ([0-9a-f]{64}) (NEW|SAME)\n", data)
    if not m:
        raise Error(refusal(bytes(data)))
    return m[1], m[2]


def close_ssh(p):
    if p.poll() is None:
        try:
            p.communicate(timeout=2)
        except (subprocess.TimeoutExpired, ValueError, OSError):
            p.kill()
            p.wait()
    for pipe in (p.stdin, p.stdout):
        if pipe:
            pipe.close()


# 只读预检。每次仅发送通用检查和当前角色的检查，不回传设备清单或网络地址。
COMMON_CHECK = r'''
import platform, shutil, subprocess
notes = []
def need(flag, label):
    if not flag:
        notes.append(label)

def tool(name):
    return shutil.which(name, path=os.environ.get("PATH","") + ":/usr/sbin:/sbin:/usr/bin:/bin")

def query(argv):
    try:
        r = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        return r.stdout.decode(errors="replace").strip() if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""

def contents(p):
    try:
        return p.read_text(errors="replace")
    except OSError:
        return ""

need(sys.platform == "linux", "LINUX")
need(sys.version_info >= (3, 10), "PY")
need(os.access(home,os.W_OK | os.X_OK), "HOME")
need(shutil.disk_usage(home).free > size * 4, "SPACE")
if role != "build":
    need(os.getuid() == 0 or tool("sudo"), "SUDO")
    need(tool("apt-get"), "APT")
    need(Path("/run/systemd/system").is_dir(), "SYSTEMD")
'''
RELAY_CHECK = r'''
need(tool("sshd") and tool("ssh-keygen") and tool("ssh"), "SSH")
need(Path("/etc/ssh/sshd_config").is_file(), "SSHD_CONFIG")
need(tool("ip"), "IPTOOL")
'''
ROLE_CHECKS = {
    "jump": RELAY_CHECK + '\nneed(tool("ssh-keyscan"), "KEYSCAN")\n',
    "switch": RELAY_CHECK,
    "claude": r'''
need(tool("rsync"), "RSYNC")
need(tool("ssh") and tool("ssh-keyscan") and tool("ssh-keygen"), "CLIENT")
''',
    "build": r'''
if not tool("docker"):
    notes.append("DOCKER")
else:
    arch = query(["docker","version","--format","{{.Server.Os}}/{{.Server.Arch}}"])
    if not arch:
        notes.append("ENGINE")
    else:
        need(arch in ("linux/amd64","linux/x86_64"), "ARCH")
        need(query(["docker","buildx","version"]), "BUILDX")
need(shutil.disk_usage(home).free >= 12*1024**3, "BUILDSPACE")
''',
    "gpu": r'''
need(platform.machine().lower() in ("amd64","x86_64"), "ARCH")
need(re.search(r"(?m)^flags\s*:.*\b(vmx|svm)\b", contents(Path("/proc/cpuinfo"))), "VIRT")
need(tool("ip"), "IPTOOL")
need(Path("/dev/kvm").exists(), "KVM")
controllers = set(contents(Path("/sys/fs/cgroup/cgroup.controllers")).split())
need({"cpuset", "hugetlb"} <= controllers, "CGROUP")
need(re.search(r"(?m)^Hugepagesize:\s+2048 kB$", contents(Path("/proc/meminfo"))), "PAGES")
try:
    need(any(contents(p/"vendor").strip() == "0x10de" and
             contents(p/"class").startswith(("0x0300","0x0302"))
             for p in Path("/sys/bus/pci/devices").iterdir()), "GPU")
    need(any(Path("/sys/kernel/iommu_groups").glob("*/devices/*")), "IOMMU")
except OSError:
    notes.append("PCI")
disk = Path("/var/lib/libvirt/images")
while not disk.exists():
    disk = disk.parent
need(shutil.disk_usage(disk).free >= 50*1024**3, "VMSPACE")
''',
}
ADVICE = {
    "LINUX":"目标须运行 Linux", "PY":"请确认目标提供 Python 3.10 或更高版本",
    "HOME":"家目录不可写", "SPACE":"家目录没有足够的安装包空间",
    "SUDO":"未找到 sudo，请核实管理员账号", "APT":"未找到 apt-get，请核实 Ubuntu 环境",
    "SYSTEMD":"未检测到运行中的 systemd，请核实目标系统",
    "SSH":"请核对 openssh-server 和 openssh-client", "SSHD_CONFIG":"未找到主 SSH 服务配置",
    "IPTOOL":"请检查 iproute2", "KEYSCAN":"缺少 ssh-keyscan，请核实 openssh-client",
    "RSYNC":"缺少 rsync，Claude 端安装器会提示安装", "CLIENT":"缺少 SSH 客户端工具，安装器会提示安装",
    "DOCKER":"构建机缺少 Docker：Ubuntu 22.04、24.04 分发后在构建机用 sudo 执行一次 build 即可补齐",
    "ENGINE":"当前账号无法使用 Docker 引擎：分发后在构建机用 sudo 执行一次 build 补齐，刚加进 docker 群组的请重新登录",
    "ARCH":"要使用 Linux amd64 主机或 Docker 引擎", "BUILDX":"请核实 Docker Buildx 组件",
    "BUILDSPACE":"家目录可用空间少于 12 GiB，请核对镜像导出空间",
    "VIRT":"未检测到 CPU 虚拟化标志，请核实 BIOS 或宿主机配置",
    "CGROUP":"缺少 cgroup v2 的 cpuset 或 hugetlb，宿主机安装会停在资源保留步骤",
    "PAGES":"未能确认宿主机支持当前脚本要求的 2 MiB 默认大页，请检查 /proc/meminfo",
    "KVM":"尚未检测到 /dev/kvm，请核实 KVM 支持",
    "GPU":"系统未列出可用的 NVIDIA 显示或计算卡", "IOMMU":"尚未检测到 IOMMU 分组，启用后须复核",
    "PCI":"无法核实 PCI 设备或 IOMMU 分组，请在宿主机检查",
    "VMSPACE":"默认镜像位置可用空间少于 50 GiB，请核对 VM 磁盘计划",
}


def receiver_command(role, size, nonce, check=False):
    body = RECEIVER
    if check:
        body += COMMON_CHECK + ROLE_CHECKS[role] + '\nprint("R21CHECK", ",".join(notes) or "OK")\n'
    return shlex.join(["/usr/bin/python3", "-I", "-B", "-u", "-c", body,
                       role, PACKAGES[role][1], str(size), nonce])


def check_only(plan, packages, ssh):
    nonce = secrets.token_hex(32)
    seen = set()
    pending = 0
    for role, host in plan.items():
        print("\n检查", PACKAGES[role][0], host, flush=True)
        try:
            cmd = receiver_command(role, len(packages[role]), nonce, True)
            # EOF before SEND guarantees the receiver cannot create its output directory.
            r = subprocess.run(ssh + [host, cmd], input=b"", stdout=subprocess.PIPE, timeout=90)
            match = re.fullmatch(rb"R2READY ([0-9a-f]{64}) (NEW|SAME)\nR21CHECK ([A-Z,]+)\n", r.stdout)
            if r.returncode or not match:
                raise Error(refusal(r.stdout))
            if match[1] in seen:
                raise Error("机器标识与其他目标重复，请核对主机或克隆配置。")
            seen.add(match[1])
            print("  SSH 已连接，" + ("目标目录可用于首次分发" if match[2] == b"NEW" else "已有同版文件并已核验"))
            values = match[3].decode("ascii")
            if values == "OK":
                print("  ✓ 已检查的基础条件通过")
            else:
                pending += 1
                for code in values.split(","):
                    print("  ·", ADVICE.get(code, "目标机有未识别的检查结果，请核实版本"))
        except (Error, OSError, subprocess.TimeoutExpired) as exc:
            pending += 1
            print("  ·", "SSH 超时" if isinstance(exc,subprocess.TimeoutExpired) else str(exc))
    print(f"\n已检查 {len(plan)} 个目标，{pending} 个有待核实项。未发送 ZIP、未安装。")
    print("仍需核实 sudo 权限、软件源和镜像下载、VPN、硬件直通及实际 GPU 计算。")
    if pending:
        raise SystemExit(1)



def send(plan, packages, ssh):
    nonce = secrets.token_hex(32)
    sessions, machines, done = {}, set(), []
    print("\n开始预检。所有目标通过前不发送安装包。", flush=True)
    try:
        with ExitStack() as stack:
            for role, host in plan.items():
                print("  正在检查", host, flush=True)
                # Only one role per remote process. Never transmit the local script itself.
                cmd = receiver_command(role, len(packages[role]), nonce)
                p = subprocess.Popen(ssh + [host, cmd], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
                stack.callback(close_ssh, p)
                tag, state = ready(p)
                if tag in machines:
                    raise Error("检测到多个目标的机器标识相同，未发送任何安装包。")
                machines.add(tag)
                sessions[role] = (p, state)
            if any(p.poll() is not None for p, _ in sessions.values()):
                raise Error("预检期间有连接中断，未开始分发。")
            for role, (p, state) in sessions.items():
                blob = packages[role] if state == b"NEW" else b""
                receipt, _ = p.communicate(b"SEND\n" + blob, timeout=90)
                expected = b"R2OK " + PACKAGES[role][1].encode("ascii") + b" " + state + b"\n"
                if p.returncode or receipt != expected:
                    raise Error(refusal(receipt))
                done.append(role)
                print("  ✓", filename(role), "已校验并展开" if blob else "已有相同版本，已校验并跳过", flush=True)
    finally:
        if len(done) != len(plan):
            print("未确认完成的角色  " + "、".join(k for k in plan if k not in done), file=sys.stderr)
            print("已有文件未自动移除。中断后可重新运行，内容一致的目标会跳过。", file=sys.stderr)
        if done:
            print("\n以下命令请在对应目标机上按 R2.3.6 文档的部署顺序手动运行。本次未执行安装。")
            for role in done:
                print(f"  {plan[role]}   cd ~/tp-r2.3.6/tp-gpu-kit && {PACKAGES[role][2]}")
            if "gpu" in done:
                print("  VM 请按宿主机脚本的提示接收同一 GPU 包，在 VM 内运行 sudo python3 -I gpu-side.py vm。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", metavar="PATH", help="原始 R2.3.6 总包或已解压的 packages 目录")
    parser.add_argument("-F", "--ssh-config", metavar="FILE", help="可选，指定可信的本机 SSH 配置文件")
    parser.add_argument("--target", metavar="ROLE=HOST", action="append",
                        help="可重复指定 jump、switch、build、gpu、claude。默认交互填写。")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--extract-only", action="store_true", help="只在本机提取，不连接主机")
    modes.add_argument("--check-only", action="store_true", help="逐台 SSH 只读检查，汇总安装前需要核对的条件，不发包")
    modes.add_argument("--dry-run", action="store_true", help="离线预览，不调用 SSH、不写入文件")
    parser.add_argument("--out", metavar="DIR", help="仅提取时指定一个新目录")
    args = parser.parse_args()
    if (args.extract_only and args.target) or (args.out and (args.target or args.dry_run or args.check_only)):
        parser.error("本地提取选项不能和分发目标或预览混用。")
    src = find_source(args.source)
    packages = load_packages(src)
    print("R2.3.6 已验证全部 5 个角色包。")
    local = args.extract_only or args.out
    if not local and not args.target and not args.dry_run and not args.check_only:
        choice = input("1  分发到指定服务器（默认）   2  仅提取到本机   3  只读预检（首次建议）   q  退出\n请选择  ").strip().lower()
        if choice == "q":
            return
        if choice not in ("", "1", "2", "3"):
            raise Error("选择无效。")
        local = choice == "2"
        args.check_only = choice == "3"
    if local:
        out = Path(args.out).expanduser().absolute() if args.out else HERE / "r2.3.6-packages"
        extract(packages, out)
        return
    plan = targets(args.target)
    if not plan:
        print("所有角色都已跳过，未连接任何服务器。")
        return
    ssh = SSH + (["-F", str(Path(args.ssh_config).expanduser().absolute())] if args.ssh_config else [])
    preview(plan, args.dry_run, ssh, args.check_only)
    if args.dry_run:
        print("离线预览完成。未解析 SSH 配置、未连接、未写入。")
        return
    print("\n请逐项核实角色和主机。其他角色的连接不得经 Claude 服务器中转。")
    if args.check_only:
        if input("确认通过 SSH 只读检查这些目标？[y/N] ").strip().lower() not in ("y", "yes"):
            print("已取消。")
            return
        check_only(plan, packages, ssh)
        return
    print("只分发并解压，不执行安装，不上传总包或主机清单。")
    if input("确认开始分发？[y/N] ").strip().lower() not in ("y", "yes"):
        print("已取消，未上传。")
        return
    send(plan, packages, ssh)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\n已退出。", file=sys.stderr)
        sys.exit(130)
    except (OSError, Error, BadZipFile, subprocess.TimeoutExpired) as e:
        print("操作停止。", "等待 SSH 响应超时。" if isinstance(e, subprocess.TimeoutExpired) else str(e),
              file=sys.stderr)
        sys.exit(1)
