#!/usr/bin/env python3
"""在管理员的 Mac 上安装和管理跳板机、Claude 服务器、GPU 服务器。只用标准库和系统自带的 SSH。

  python3 tp-admin.py setup            首次安装；中途停下后再执行一次，会接着做
  python3 tp-admin.py add              加用户：贴上同事码，得到要交给本人的连线码
  python3 tp-admin.py remove <名称>    移除用户
  python3 tp-admin.py check            检查四台，不做修复
  python3 tp-admin.py selftest         在这台 Mac 上自检，不连接任何服务器

它经 SSH 在每台服务器上执行角色包里原来的设定脚本，代替管理员回答脚本的提问，并在各台之间转交代码。
开始前要准备什么、每一步做什么、哪些提问一定由管理员回答，见同一个文件夹里的 README.md。
"""
import argparse
import base64
import contextlib
import fcntl
import getpass
import hashlib
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import termios
import time
import traceback
import unicodedata
import zipfile

HERE = Path(__file__).resolve().parent
CONF = Path.home() / ".tp-admin"        # 设置、直连用的 SSH 设置、日志。只有管理员读得到，没有密码和代码
SPARE = f"tp-admin-{hashlib.sha256(str(CONF).encode()).hexdigest()[:8]}-"      # 家目录的路径太长时，共用连接的插口改放在 /tmp
SSH = "/usr/bin/ssh"                    # 系统自带的：~/.ssh/config 里可能有只有它认得的选项（例如 UseKeychain）

ALL = ("jump", "claude", "gpu", "vm")
NAMES = {"jump": "跳板机", "claude": "Claude 服务器", "gpu": "GPU 服务器", "vm": "VM"}
SCRIPTS = {"jump": "claude-side.py", "claude": "claude-side.py", "gpu": "gpu-side.py", "vm": "gpu-side.py"}
CODES = {"USER": "同事码", "APPLY": "申请码", "GRANT": "开通码", "ACCESS": "连线码",
         "DKEY": "直连金钥码", "DIRECT": "直连码", "SITE": "设定码"}
CODE = re.compile(r"(TPGPU1-([A-Z]+))-([A-Z2-7]+)-([0-9A-F]{8})")
USER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,31}")      # 角色包收的用户名称
VM_LOGIN = "tpadmin@172.31.251.2"       # 从 GPU 服务器登录 VM 用的，角色包里固定。要用别的登录方式时，在 settings.json 加上 "vm"
ADMIN_PORT = 26022                      # 直连接上以后，跳板机本机的这个端口通到 GPU 服务器的 SSH

# ---- 角色包 ----
MASTER, MASTER_SHA = "tp-gpu-kit-r2.3.6.zip", "900c3e05fb36c68176d575a3a4a1be09476f2b807a99dd9a4de77b119c0115ba"
PACKS = {"jump": "e002d95d421f532f0a44d60585037d39a8205b8d640b1e2549d06bc96584a5c2",
         "gpu": "9c0adabf521102dccf4632e77a04bce62940ec8bc44eea3970dd75ce177a43d5",
         "claude": "6f9004a935d36295e53bbe2ae12d636c9896fa180d1d65ee33654470b89ee5c0"}
FOLDER = "tp-r2.3.6"                    # 服务器上放角色包的文件夹，和 distribute.py 用的相同；VM 固定用 ~/tp-gpu-kit

# ---- 答案表 ----
# 只认这几个脚本。换了角色包，要重新核对下面的表，再改这里；没有改以前，所有提问都交给管理员。
KNOWN = {"jump": "9281b5ee13e4feb9197f1b7ba1876c47e2731d9da72970d6c2fb7e7c08955b69",
         "claude": "06c306fcc3d706591fc41559f59ec04aa7147aa1a6c6ebd5ac90ddad33e98ff1",
         "gpu": "8b25c68c362cf7c336d32f62bcf7ba5906a112a909ea85e976a265e926ad364f"}
# 每次执行一台的脚本，只自动回答列在这里的提问：(脚本里问它的那一步, 提问的开头, 回答)。提问的开头是正则。
# 回答里的 {…} 换成设置里的值；是非题写 y、n；选择题选开头相同的那一项。一次执行里每一条只用一次：
# 同一个问题问第二次，表示服务器没有接受刚才的回答。选单和代码由每次执行另外指定。
# 其他的提问一律显示脚本的原文，由管理员回答。
ANSWERS = {
    "dkey": [("direct_begin", "這台的出口 IP", "{gpu_from}"),
             ("direct_begin", r"\S+ 是私有位址", "y"),                  # 只有一个地址时：预检核对过，跳板机看到的就是它（见 install）
             ("direct_begin", "兩條連線的金鑰都已經有了。換成新的", "n")],
    "jump": [("jp_route", "這台到 GPU 伺服器走哪條路線", "直連"),
             ("jp_claude", "Claude Code 伺服器的 IP", "{claude_from}"),
             ("jp_direct_setup", "GPU 伺服器連到這台用的 IP", "{gpu_to}"),
             ("jp_direct_setup", "GPU 伺服器連到這台用的 SSH 埠", "{gpu_port}"),
             ("jp_direct_setup", "執行？", "y"),
             ("jp_site", "這台跳板的位址", "{claude_to}"),
             ("jp_site", "這台跳板的 SSH 埠", "{claude_port}"),
             ("jp_show_site", "確認只屬於跳板且與後端分離", "y")],
    "link": [("direct_connect", "執行？", "y")],
    "claude": [("cl_tools", "安裝（apt-get install", "y")],
    "create": [("vm_add", "建立？", "y")],
    "grant": [("grant_direct", "執行？", "y")],
    "revoke": [("jp_remove", "要移除誰", "{name}"), ("jp_remove", "(接著)?移除 {name}？", "y")],
    "stop": [("pick_user", "要移除誰", "{name}"), ("vm_remove", "停止並移除 {name} 的容器？", "y")],
}
# 检查时，脚本里的这几步会提议修复：一律回答 n，把提议列出来
REPAIRS = ("leftovers", "direct_check", "switch_check")
# 一定由管理员决定、事先知道会遇到的提问：同时显示这里的说明
NOTES = [
    ("gpu_kit", "執行？", "上面是 GPU 服务器要换的文件。换转送端口或直连的服务时，正在用的连接会断一次。"),
    ("vm_kit", "執行？", "VM 换成这一版的设定包。要不要重启容器，之后另外问。"),
    ("restart_containers", "", "重启会中断容器里正在执行的程序，文件不受影响。没有先通知用户的话，先不要重启，以后再做。"),
    ("offer_extra_clear", "", "清掉以后，容器里就没有这些另外加装的套件了。"),
    ("vm_add", "換成這把新的", "从换金钥那一刻起，旧的 Claude 服务器就连不上这个容器了。先和本人约好时间，并核对新的指纹。"),
    ("vm_add", "恢復這個容器", "以前移除过这位用户，文件还留着。确认是同一个人，才接回原来的文件。"),
    ("jp_register", "換成這把新的", "同一个人换金钥时才选 y，先和本人核对指纹。旧的金钥马上失效，正在用的连接会中断。"),
    ("relay_register", "", "跳板机上原来的登记和这次的不同。先确认是同一个人。"),
    ("vm_remove", "也刪除", "删掉就救不回来。不确定就选 n：文件留在 VM 里，以后要删就登录 VM，手工删掉上面写的那个文件夹。"),
    ("leftovers", "", "这是以前留下的、没有分给任何用户的入口或登录。"),
    ("direct_begin", "", "预检只看得到现在用的出口 IP，这里面还有别的。请网络管理员确认：换过去以后，跳板机看到的真的会是它。"),
    ("jp_direct_setup", "", "跳板机上登记的 GPU 服务器和现在的不同，例如它重装过，或产生了新的直连金钥。确认是同一台，再往下做。"
                            "金钥换了的话，所有用户正在用的直连会断一次，GPU 服务器用新的金钥重新连上才恢复。"),
    ("direct_mend", "", "GPU 服务器上直连的设定文件不完整，或被改过。补回来不会中断现在的连接。"),
    ("direct_replace", "", "这台已经接上过一台跳板机，先看清楚上面写的从哪里换到哪里。地址不变的，多半是跳板机重装过，或换了主机金钥。选 n 就停在这里。"),
    ("direct_connect", "放棄原來的設定", "原来的设定文件补不回来。确认原来那台跳板机已经不用了，才选 y。"),
    ("configure_server", "", "这台以前的设定里没有记下它的 VPN 地址。照原来部署时用的填。"),
    ("other_setup", "", "那台还开着另一个设定脚本，停在提问。是上次断线留下的（例如 Mac 睡眠了），就选 y 停止它；是别人正在用的，选 n。"),
]


class Halt(Exception):
    """不能再往下做：说明原因，由管理员处理好再执行一次。said 是服务器送来的原文，显示时和工具自己的话分开（见 explain）。"""

    def __init__(self, why, said=""):
        super().__init__(why)
        self.said = said


class Lost(Halt):
    """登录不了那台、连接断了，或这次看不清楚：等一下也许就好了。given：断线以前，管理员对脚本是非题的回答（见 Talk）。"""
    given = {}


class Quit(Exception):
    """管理员选择先停下。"""


# ---- 画面和日志 ----
VERBOSE = STEP = False
LOG = None


def clean(text):
    """服务器送来的内容只当作文字显示：去掉控制字符和看不见的格式字符。"""
    text = re.sub(r"\x1b(\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(\x07|\x1b\\)?|.)?", "", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return "".join(c for c in text if c in "\n\t" or unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"))


def tidy(value, lines):
    """服务器送来的事件，里面的文字也一样。除了提问（lines），都不能换行，免得冒充工具自己的话。"""
    if isinstance(value, str):
        return clean(value) if lines else clean(value).replace("\n", " ")
    if isinstance(value, list):
        return [tidy(x, lines) for x in value]
    return {tidy(k, lines): tidy(x, lines) for k, x in value.items()} if isinstance(value, dict) else value


def hide(text):
    """代码只留种类，不留内容。断线时可能只收到前半个，也一样。"""
    return re.sub(r"(TPGPU1-[A-Z]+)-[A-Z2-7]+(-[0-9A-F]*)?", r"\1-…", text)


def log(text):
    if LOG:
        LOG.write(time.strftime("%H:%M:%S ") + hide(text).replace("\n", "\n         ") + "\n")
        LOG.flush()


def spaced(text):
    """中文和英文、数字之间补一个空格：句子里的服务器名称有的是中文，有的是英文。"""
    return re.sub(r"(?<=[\u4e00-\u9fff])(?=[A-Za-z0-9])|(?<=[A-Za-z0-9])(?=[\u4e00-\u9fff])", " ", text)


def say(text=""):
    """工具自己的话。先写进日志：终端窗口关掉以后，画面上写不了东西。"""
    text = spaced(text)
    log(text)
    print(text, flush=True)


def explain(why, lead="  ✗ "):
    """一个问题。工具自己的话照常显示，服务器送来的原文放在线的右边。"""
    say(f"{lead}{why}")
    said = clean(getattr(why, "said", ""))
    if said:
        log(said)
        quote(said)


def head(n, text):
    say(f"\n{n}/11 {text}")


@contextlib.contextmanager
def answers(key):
    """那一台送来的内容少了一部分，或种类不对：算是那台的问题，其他几台照样看。经过写进日志。"""
    try:
        yield
    except (KeyError, TypeError, ValueError, AttributeError, IndexError, RecursionError):
        log(traceback.format_exc())
        raise Halt(f"{NAMES[key]}送来的内容看不懂。可能是那台的设定记录坏了，或被改过；是哪一项，看完整的记录") from None


def cells(text):
    """显示时占几格：一个汉字占两格。"""
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


LINES = 400                             # 一次最多显示几行原文：再多就把工具自己的话挤出画面了


def quote(text):
    """服务器送来的原文，每行前面加一道线。太长的自己折行：由终端折的话，折下来的就跑到线的左边，像工具自己的话。
    有些符号占几格，各个终端不同，都当成两格。太多时只显示最后的：提问在那里。"""
    width, lines = max(30, shutil.get_terminal_size().columns - 8), []
    for line in hide(clean(text)).expandtabs(4).strip("\n").split("\n"):
        part, used = "", 0
        for c in line:
            n = 1 if ord(c) < 0x1100 and unicodedata.east_asian_width(c) != "A" else 2
            if used + n > width:
                lines.append(part)
                part, used = "", 0
            part, used = part + c, used + n
        lines.append(part)
    if len(lines) > LINES:
        print(f"    （前面还有 {len(lines) - LINES} 行，看完整的记录）")
    print("\n".join("    │ " + x for x in lines[-LINES:]), flush=True)


def pad(text, width=15):
    """补空格到固定的显示宽度。"""
    return text + " " * max(1, width - cells(text))


def enter(prompt):
    """请管理员输入一行。等待时多按的、和代码一起贴上的，先丢掉，免得被当成这个问题的回答。"""
    termios.tcflush(sys.stdin, termios.TCIFLUSH)
    return input(spaced(prompt))


def ask(prompt, default=None, check=str):
    while True:
        v = enter(f"  {prompt}" + (f" [{default}]" if default else "") + "：").strip() or str(default or "")
        try:
            v = check(v)
        except ValueError as e:
            print(f"    {e}")
            continue
        log(f"{prompt} → {v}")
        return v


def yes(prompt):
    while True:
        v = enter(f"{prompt}[y/N]：").strip().lower()
        if v in ("", "n", "no", "y", "yes"):
            log(f"{prompt} → {v or 'n'}")
            return v in ("y", "yes")


class Held:
    """服务器正在做一步时按 Ctrl-C：等这一步做完再停。再按一次就断开；那一步在服务器上还是会做完。"""

    def __enter__(self):
        self.pressed = 0
        self.before = signal.signal(signal.SIGINT, self.press)
        return self

    def press(self, *_):
        self.pressed += 1
        if self.pressed > 1:
            raise KeyboardInterrupt
        print("\n    （等这一步做完就停下。再按一次 Ctrl-C 就不等了）", flush=True)

    def __exit__(self, *_):
        signal.signal(signal.SIGINT, self.before)


def at_prompt(ask_it):
    """等管理员输入时，Ctrl-C 照平常的方式处理。"""
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        return ask_it()
    finally:
        signal.signal(signal.SIGINT, before)


# ---- 代码 ----

def fingerprint(key):
    return "SHA256:" + base64.b64encode(hashlib.sha256(base64.b64decode(key.split()[1])).digest()).decode().rstrip("=")


def decode(text, want):
    """(代码, 内容)。格式和核对码同角色包里的脚本；内容合不合规，由服务器上的脚本检查。不对时丢出 ValueError。"""
    s = "".join(c for c in unicodedata.normalize("NFKC", text) if unicodedata.category(c) != "Cf")
    s = re.sub(r"\s+", "", re.sub("[\u2010-\u2015\u2212]", "-", s)).upper()
    found = {m.group(0): m for m in CODE.finditer(s)}
    if len(found) != 1:
        raise ValueError("里面有不只一个代码，一次贴一个" if found else "代码不完整，或不是代码。请重新复制整行")
    code, m = found.popitem()
    kind, body = m.group(2), m.group(3)
    if kind != want:
        raise ValueError(f"这是{CODES.get(kind, '别的代码')}，这里要的是{CODES[want]}")
    try:
        data = base64.b32decode(body + "=" * (-len(body) % 8))
        if hashlib.sha256(f"{m.group(1)}-".encode() + data).hexdigest()[:8].upper() == m.group(4):
            return code, dict(json.loads(data).items())
    except (ValueError, AttributeError, RecursionError):
        pass
    raise ValueError("代码有误（核对码不符）：复制时可能少了或改了字符。请重新复制整行")


def read_code(want):
    """请管理员贴上代码。聊天软件把它断成几行也可以。"""
    print(f"  贴上{CODES[want]}，再按 Enter：")
    text, line = "", enter("  > ")
    while True:
        text = text + line if line.strip() else ""
        try:
            if text:
                return decode(text, want)
        except ValueError as e:
            flat = re.sub(r"\s+", "", text).upper()
            if flat.startswith("TPGPU1-") and not CODE.search(flat):
                print("    还没有完整，接着贴剩下的部分（直接按 Enter 就从头再贴）")
            else:
                print(f"    {e}")
                text = ""
        line = input("  > ")            # 断成几行的，后面几行已经在等了，不能丢掉


# ---- 送到服务器上执行的程序 ----
# 都用 python3 -I -B -c 执行，不在服务器上留下文件。双方一行一行地传 JSON；服务器送来的事件前面有这次才产生的记号，
# 不会和其他文字混在一起。环境变量 TP_SETUP_TEST 只给自动测试用（和角色包里的脚本相同），以 root 执行时不看。
TELL = r'''
import json, os, subprocess, sys
def tell(**event):
    data = ("\x1e" + sys.argv[1] + json.dumps(event) + "\n").encode()
    while data:
        data = data[os.write(1, data):]
def P(path):
    return (os.environ.get("TP_SETUP_TEST") or "") + path if os.getuid() else path
def text(path):
    try:
        with open(P(path), encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""
def out(*cmd):
    try:
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=40).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""
def scan(host, port):
    return sorted({" ".join(x.split()[1:3]) for x in out("ssh-keyscan", "-T", "10", "-p", str(port), host).splitlines()
                   if x[:1] != "#" and len(x.split()) > 2})
'''

# 登录以后先看：UID、家目录在哪里、从哪个 IP 连来、这台的 SSH 主机金钥
HELLO = TELL + r'''
import glob
link = (os.environ.get("SSH_CONNECTION") or "").split()
keys = scan(link[2], link[3]) if len(link) == 4 else []
keys = keys or [" ".join(text(p).split()[:2]) for p in glob.glob("/etc/ssh/ssh_host_*_key.pub")]
tell(uid=os.getuid(), home=os.environ.get("HOME", ""), seen=link[0] if link else "", keys=keys)
'''

# 用 sudo 只读查看：系统、磁盘、机器标识（加盐）、设定脚本的进度、不应该变的东西。不改任何东西
PROBE = TELL + r'''
import glob, hashlib, shutil
role, home, script, salt = sys.argv[2:6]
def digest(data):
    return hashlib.sha256(data).hexdigest()
def load(path, empty="{}"):
    return json.loads(text(path) or empty)
osr = dict(x.split("=", 1) for x in text("/etc/os-release").splitlines() if "=" in x)
machine = text("/etc/machine-id").strip()
users = load("/srv/tp-gpu/users.json").get("users", []) if role == "vm" else []
# GPU 服务器接到哪一台跳板机：背景刚换好、脚本还没有记下的，或它记下的（和脚本里的 direct_jump 相同）
direct, last = load("/var/lib/tp-gpu-setup/gpu.json").get("direct") or {}, load("/etc/tp-direct/last.json") or {}
link = last.get("result") == "new" and last.get("id") != direct.get("seen") and last.get("jump") or direct.get("jump") or {}
change = load("/etc/tp-direct/request/change.json") or load("/etc/tp-direct/change.json")
undone = [last.get("id"), *(last.get("log") or [])] if last.get("result") in ("same", "back") else []     # 上一次没有换成的话：哪一次，经过
kept = {"gpu": [("WireGuard", ("wg", "show", "all", "allowed-ips")), ("路由", ("ip", "-4", "route", "show")),
                ("VM", ("virsh", "-c", "qemu:///system", "list", "--all", "--name"))],
        "vm": [("容器", ("docker", "ps", "--format", "{{.Names}}"))]}.get(role, [])
tell(root=os.geteuid() == 0, os=[osr.get(k, "").strip('"') for k in ("ID", "VERSION_ID", "PRETTY_NAME")],
     python=list(sys.version_info[:2]), systemd=os.path.isdir("/run/systemd/system"), free=shutil.disk_usage(home).free,
     id=machine and digest((salt + machine).encode()), script=digest(open(script, "rb").read()) if os.path.isfile(script) else "",
     state={k: load(f"/var/lib/tp-gpu-setup/{k}.json") for k in ("jump", "claude", "gpu", "vm", "switch")
            if text(f"/var/lib/tp-gpu-setup/{k}.json")},
     change=[change.get("new"), change.get("phase")], undone=undone, link=link if role == "gpu" else {},
     boot=out("systemctl", "is-enabled", "tp-direct@users.service", "tp-direct@admin.service").split() if role == "gpu" else [],
     files={os.path.basename(p): digest(open(p, "rb").read()) for p in glob.glob(P("/opt/tp-gpu/") + "*") if role == "claude" and os.path.isfile(p)},
     users=[{k: u.get(k) for k in ("name", "n", "key", "active")} for u in users],
     kept={name: sorted(x.strip() for x in out(*cmd).splitlines() if x.strip()) for name, cmd in kept})
'''

# 从 GPU 服务器或 Claude 服务器连到跳板机：开几条连接，等 Mac 去跳板机数是从哪个 IP 来的；再看主机金钥
KNOCK = TELL + r'''
import socket
host, port, n = sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
try:
    links = [socket.create_connection((host, port), timeout=10) for _ in range(n)]
    if not all(c.recv(4) == b"SSH-" for c in links):
        raise OSError("not SSH")
except OSError as e:
    tell(error=str(e))
    sys.exit()
tell(open=n)
sys.stdin.readline()
for c in links:
    c.close()
tell(keys=scan(host, port))
'''

# 在跳板机上：现在每个来源 IP 有几条连接
COUNT = TELL + r'''
import collections
peers = [x.split()[-1].rsplit(":", 1)[0].strip("[]") for x in out("ss", "-Htn", "state", "established").splitlines() if x.strip()]
tell(peers=collections.Counter(p[7:] if p.startswith("::ffff:") else p for p in peers))
'''

# 在 GPU 服务器上：用直连现在的设定和金钥，另外登录跳板机一次，不开任何端口，成功就断开。不成功的，送回 ssh 说的最后几行。
# 十秒以内就断了的，可能只是刚好断了一次，再试一次。明确拒绝了的不再试：结果一样，还可能被跳板机的 fail2ban 挡下来
RELOGIN = TELL + r'''
import re, select, time
def login(kind, end):
    who = dict(user="tp-direct", group="tp-direct", extra_groups=[]) if os.getuid() == 0 else {}
    p = subprocess.Popen(["ssh", "-v", "-F", P(f"/etc/tp-direct/{kind}.conf"), "-oClearAllForwardings=yes", "-N", "tp-jump"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, **who)
    said = b""
    while b"\nAuthenticated to " not in said and select.select([p.stderr], [], [], max(0, end - time.monotonic()))[0]:
        data = os.read(p.stderr.fileno(), 65536)
        if not data:
            break
        said += data
    p.kill()
    p.wait()
    lines = [x.strip() for x in said.decode("utf-8", "replace").splitlines() if x.strip() and not re.match("debug|OpenSSH_", x)]
    return [] if b"\nAuthenticated to " in said else lines[-3:] or ["ssh: no answer"]
found = {}
for kind in sys.argv[2:]:
    end = time.monotonic() + 40
    found[kind] = login(kind, end)
    if found[kind] and time.monotonic() < end - 30 and not re.search("denied|verification failed|authentication failures", "\n".join(found[kind])):
        time.sleep(3)
        found[kind] = login(kind, end)
tell(**found)
'''

# 在跳板机上：从这些 IP 登录转送账号时，sshd 实际生效的允许和禁止名单
LIMITS = TELL + r'''
import shutil
sshd = shutil.which("sshd") or "/usr/sbin/sshd"
tell(limits=[[x for x in out(sshd, "-T", "-C", "user=tp-relay,host=tp-check,addr=" + ip).splitlines()
              if x.startswith(("allowusers ", "allowgroups ", "denyusers ", "denygroups "))] for ip in sys.argv[2:]])
'''

# 收下角色包，核对后解开。已经有相同的就不动；VM 上旧的那一份改名保留，其他三台已经有不同内容时停下
PUT = TELL + r'''
import base64, hashlib, io, tempfile, time, zipfile
from pathlib import Path
home, folder, name, digest = Path(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5]
os.umask(0o077)
base = home / folder
kit = base / "tp-gpu-kit"
def put(blob):
    if hashlib.sha256(blob).hexdigest() != digest:
        return dict(error="收到的内容不完整")
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        want = {i.filename: z.read(i) for i in z.infolist()}
    if any(not n.startswith("tp-gpu-kit/") or set(n.split("/")) & {"", ".", ".."} for n in want):
        return dict(error="角色包里的文件名不对")
    def wrong():
        """现有的这一份哪里不对。"""
        found = [kit, *kit.rglob("*")]
        have = {p.relative_to(base).as_posix(): p for p in found if p.is_symlink() or not p.is_dir()}
        for n in sorted(set(have) ^ set(want)):
            return f"{n}（{'多了' if n in have else '少了'}）"
        for n, p in sorted(have.items()):
            if p.is_symlink() or not p.is_file() or p.read_bytes() != want[n]:
                return f"{n}（内容不同）"
        for p in found:                 # 内容相同：别的账号也能改的话，是自己的就收紧
            f = p.lstat()
            if f.st_uid == os.getuid() and f.st_mode & 0o022:
                p.chmod(f.st_mode & 0o7755)
            elif f.st_uid not in (0, os.getuid()) or f.st_mode & 0o022:
                return f"{p.relative_to(base)}（内容相同，但是别的账号也能改）"
    old = ""
    if os.path.lexists(kit):
        bad = wrong()
        if not bad:
            return dict(done="same")
        if folder:
            return dict(error=f"{kit} 已经有了，和这一版的角色包不同：{bad}。没有覆盖。先查明是谁放的，再把它改名")
        old = "tp-gpu-kit.old-" + time.strftime("%Y%m%d-%H%M%S")
    with tempfile.TemporaryDirectory(dir=home, prefix=".tp-delivery-") as tmp:
        for n, data in want.items():
            p = Path(tmp) / n
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        if folder:
            base.mkdir(exist_ok=True)
            (base / name).write_bytes(blob)
        if old:
            kit.rename(home / old)
        (Path(tmp) / "tp-gpu-kit").rename(kit)
    bad = wrong()
    return dict(error=f"写入以后核对不符：{bad}") if bad else dict(done="new", old=old)
tell(ready=1)
try:
    tell(**put(base64.b64decode(json.loads(sys.stdin.readline())["zip"])))
except OSError as e:
    tell(error=str(e))
'''

# 执行角色包里原来的脚本，一个字节都不改：只把「从键盘读一行」换成向 Mac 要一个答案，并说明是脚本的哪一步在问。
# 上半部只转送画面：SSH 断了它照样读完，所以做到一半的步骤不会被中断；下一个提问读不到答案，脚本就自己保存进度停下。
# 第一行是给人看的：在服务器上查谁在执行设定脚本时，看到的就是这一行（要够长，后面的程序才不会一起显示出来）。
BRIDGE = r'''# tp-gpu setup, run by the administrator with tp-admin.py on a Mac. It answers the questions of the script over SSH.
import hashlib, json, os, runpy, sys
nonce, script = sys.argv[1:3]
answers = os.fdopen(os.dup(0), "r", encoding="utf-8", newline="\n")
null = os.open(os.devnull, os.O_RDONLY)
os.dup2(null, 0)
out, into = os.pipe()
child = os.fork()
if child:
    os.close(into)
    answers.close()
    up = True
    while True:
        data = os.read(out, 65536)
        if not data:
            break
        while data and up:
            try:
                data = data[os.write(1, data):]
            except OSError:
                up = False
    os._exit(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) & 255)
os.close(out)
os.dup2(into, 1)
os.dup2(into, 2)
os.close(into)
for f in (sys.stdout, sys.stderr):
    f.reconfigure(encoding="utf-8", errors="backslashreplace", line_buffering=True)
def tell(**event):
    sys.stdout.flush()
    sys.stderr.flush()
    data = ("\x1e" + nonce + json.dumps(event) + "\n").encode()
    while data:
        data = data[os.write(1, data):]
def ask(prompt=""):
    f = sys._getframe(1)
    q, chain = {k: f.f_locals.get(k) for k in ("title", "default", "want")}, []
    q = {k: v if isinstance(v, (str, bool, int, type(None))) else str(v) for k, v in q.items()}
    q["options"] = [[str(x) for x in o[:2]] for o in f.f_locals.get("options") or []]
    while f and f.f_code.co_filename == script:
        chain.append(f.f_code.co_name)
        f = f.f_back
    tell(q=str(prompt), chain=chain, **q)
    line = answers.readline()
    if not line:
        raise EOFError
    answer = json.loads(line)
    if "stop" in answer:
        raise KeyboardInterrupt
    return answer["a"]
if not os.path.isfile(script):
    tell(missing=script)
    sys.exit(2)
with open(script, "rb") as f:
    tell(sha=hashlib.sha256(f.read()).hexdigest())
sys.argv = sys.argv[2:]
rc = 1
try:
    runpy.run_path(script, {"input": ask}, "__main__")
    rc = 0
except SystemExit as e:
    rc = e.code if isinstance(e.code, int) else 0 if e.code is None else 1
finally:
    tell(end=rc)
sys.exit(rc)
'''


# ---- SSH ----
OPTIONS = ["-T", "-oStrictHostKeyChecking=yes", "-oUpdateHostKeys=no", "-oForwardAgent=no", "-oForwardX11=no",
           "-oClearAllForwardings=yes", "-oPermitLocalCommand=no", "-oRemoteCommand=none", "-oControlPersist=no",
           "-oPasswordAuthentication=no", "-oKbdInteractiveAuthentication=no",      # 只用金钥：服务器不能自己在终端问任何东西
           "-oConnectTimeout=15", "-oConnectionAttempts=1", "-oServerAliveInterval=15", "-oServerAliveCountMax=4"]
APART = "import os, sys; os.setsid(); os.execv(sys.argv[1], sys.argv[1:])"


def put_out(p):
    """停下这个还没有登录好的 ssh，和 ProxyJump 让它起动的那些。哪一个都可能正在问私钥的密码：让它自己把终端恢复原样。"""
    before, family = signal.signal(signal.SIGINT, signal.SIG_IGN), [p.pid]      # 这时再按 Ctrl-C 没有作用
    try:
        for x in family:                # 一边找一边加
            family += map(int, subprocess.run(["pgrep", "-P", str(x)], stdin=subprocess.DEVNULL, capture_output=True, text=True).stdout.split())
    finally:
        for x in family:
            with contextlib.suppress(ProcessLookupError):
                os.kill(x, signal.SIGTERM)
        p.wait()
        signal.signal(signal.SIGINT, before)


class Server:
    """一台服务器。只登录一次，后面的命令都共用这条连接。"""

    def __init__(self, key, target, sock, config=(), via=None, by_hand=""):
        self.key, self.name, self.target, self.sock = key, NAMES[key], target, sock
        self.config, self.via = list(config), via           # via：经过哪一台，用它已经登录好的连接
        self.by_hand = by_hand or f"ssh {target}"           # 管理员在终端手工登录的写法
        self.password = self.facts = self.uid = None
        self.user = self.home = self.seen = self.checked = ""
        self.keys = []                                      # 这台的 SSH 主机金钥；checked 是 Mac 登录时核对过的那一把
        self.changed = self.busy = False                    # 脚本动过这台的 SSH 设定（见 touched）；脚本还没有结束
        folder = "" if key == "vm" else FOLDER + "/"
        self.script = f"{folder}tp-gpu-kit/{SCRIPTS[key]}"

    def ssh(self, *more):
        return [SSH, *self.config, *OPTIONS, f"-oControlPath={self.sock}", *more]

    def open(self):
        """登录，留着连接。私钥有密码时，由 ssh 自己在终端问。"""
        if alive(self.sock):
            return self
        if self.via:
            self.via.open()
        seen, other = self.sock.with_suffix(".log"), self.sock.with_suffix(".err")
        for p in (self.sock, seen):
            if p.exists():
                p.unlink()
        cmd = self.ssh("-oControlMaster=yes", "-N", "-f", "-v", "-E", str(seen))
        if self.via:                    # 经过中间那台的这一段自己一组：不然在终端按 Ctrl-C，它先断，连接就跟着断
            cmd.append("-oProxyCommand=" + shlex.join([sys.executable, "-I", "-c", APART, *self.via.ssh("-oControlMaster=no"), "-W", "%h:%p",
                                                       self.via.target]))
        with other.open("w") as f:      # Ctrl-C 由工具处理。~/.ssh/config 里写了 ProxyJump 的，它起动的那一段也照着不理，不会先断
            p = subprocess.Popen([*cmd, self.target], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=f,
                                 preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_IGN))
        try:
            p.wait(max(1, min(SILENT, UNTIL - time.monotonic())))
        except subprocess.TimeoutExpired:
            raise Lost(f"登录 {self.name}等了很久还没有好，先不等了。手工登录试试：{self.by_hand}") from None
        finally:
            if p.poll() is None:
                put_out(p)
        said = seen.read_text(errors="replace") if seen.exists() else ""
        if p.returncode:
            raise self.refused(said + "\n" + other.read_text(errors="replace"))
        try:
            self.greet(re.findall(r"Server host key: \S+ (SHA256:\S+)", said))
        except Halt:
            self.close()                # 没有核对完的连接，后面的步骤不能用
            raise
        return self

    def greet(self, prints):
        """刚登录时：收下这台自己的资料，看它的主机金钥里有没有 ssh 登录时核对过的那一把（prints 是指纹）。"""
        with answers(self.key):
            hello = self.call(HELLO, root=False)
            uid, home, seen, keys = (hello[k] for k in ("uid", "home", "seen", "keys"))
            if not (type(uid) is int and re.fullmatch(r"/[^\n]{0,200}", home) and re.fullmatch(r"[\w.:%-]{0,60}", seen, re.A)
                    and all(re.fullmatch(r"[\w@.-]{1,60} [\w+/=]{1,4000}", k, re.A) for k in keys)):
                raise ValueError("不像一台服务器自己的资料")
            checked = next((k for k in keys if fingerprint(k) in prints), "")
        if not checked:
            raise Halt(f"{self.name}自己回报的主机金钥里，没有登录时核对过的那一把。先查明登录的是不是这一台")
        self.uid, self.home, self.seen, self.keys, self.checked = uid, home, seen, keys, checked
        self.user = resolve(self.target, self.config)["user"][0]        # 问密码时要显示：以这台 Mac 的设置为准

    def refused(self, said):
        """登录不了的原因。最后两行原文是 ssh 或那一台说的。"""
        said = clean(said)
        if "HAS CHANGED" in said:
            return Halt(f"{self.name}的主机金钥和这台 Mac 记录的不同，没有登录。可能是它重装过，也可能连到了别的机器。"
                        f"先查明原因；确认是重装过，才照 README 第 9 节换掉记录。这次登录用的是：{self.by_hand}")
        if "Host key verification failed" in said:
            return Halt(f"这台 Mac 还没有核对过主机金钥（{self.name}）。先在终端手工登录一次，并核对指纹：{self.by_hand}")
        why = ("金钥或账号不对（工具只用金钥登录，不输入密码或验证码）" if "Permission denied" in said else
               "找不到这个名称。看 ~/.ssh/config 里的别名" if "Could not resolve" in said else
               "连不到。看地址、端口和防火墙" if re.search("timed out|refused|unreachable|No route|is down", said) else "SSH 没有登录成功")
        lines = [x.strip() for x in said.splitlines() if x.strip() and not re.match(r"debug\d:|OpenSSH_|Authenticated to", x.strip())]
        return Lost(f"登录不了 {self.name}：{why}。手工登录试试：{self.by_hand}", "\n".join(lines[-2:]))

    def close(self):
        if self.sock.exists():
            subprocess.run([*self.ssh("-O", "exit"), self.target], stdin=subprocess.DEVNULL, capture_output=True)

    def secret(self):
        if self.password is None:
            self.password = getpass.getpass(f"  {self.name}上 {self.user} 的 sudo 密码（输入时不显示）：")
        return self.password

    def start(self, program, *args, root=True, most=float("inf")):
        return Remote(self, program, args, root and self.uid != 0, most)

    def call(self, program, *args, root=True, send=None, most=240):
        """执行一段程序，返回它送来的最后一个事件。最多等 most 秒。"""
        remote, last = self.start(program, *args, root=root, most=most), None
        while True:
            event = remote.read(120)[1]
            if event == "idle":
                remote.cut()
                raise Lost(f"{self.name}超过两分钟没有回应")
            if event is None:
                if last is None or remote.p.returncode:         # 没有执行到最后：已经收到的不算
                    raise remote.why()
                return last
            last = event
            if send and "ready" in event:
                remote.send(**send)

    def touched(self):
        """脚本可能动了跳板机的 SSH 设定：在确认 Mac 还登录得了以前（见 Site.locked_out），这条连接一直留着，工具突然被关掉也一样。"""
        if self.key == "jump" and not self.changed:
            self.changed = True
            (self.sock.parent / "keep").touch()

    def probe(self):
        self.open()                     # 家目录要登录以后才知道
        self.facts = self.call(PROBE, self.key, self.home, f"{self.home}/{self.script}", SALT)
        return self.facts


SALT = secrets.token_hex(8)             # 比较是不是同一台用：机器标识加盐以后才送回来
MOST = 50 << 20                         # 执行一段程序，最多收这么多：不让一台服务器塞满 Mac 的内存和磁盘
SILENT, LONGEST = 300, 900              # 登录和检查时，一台多久没有动静、总共多久没有做完，就不等了（秒）：不让它耽误其他几台
UNTIL = float("inf")                    # 检查一台时，不管执行几段程序，最多做到这个时候（见 examine）


class Remote:
    """在一台服务器上执行一段程序。sudo 真的问密码时才把密码送过去；密码只在内存里。"""

    def __init__(self, server, program, args, sudo, most):
        if server.uid is not None:      # 还在登录的时候（open 里面）不用
            server.open()
        nonce = secrets.token_hex(8)
        self.server, self.mark, self.prompt, self.sent = server, b"\x1e" + nonce.encode(), f"[tp-sudo-{nonce}]".encode(), False
        words = [*(["sudo", "-k", "-S", "-p", self.prompt.decode()] if sudo else []),
                 "python3", "-I", "-B", "-c", program, nonce, *map(str, args)]
        # 自己一组：在终端按 Ctrl-C 时，这条 SSH 不会跟着断
        self.p = subprocess.Popen([*server.ssh("-oControlMaster=no"), server.target, shlex.join(words)], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        self.buf, self.err, self.size, self.most = b"", b"", 0, most
        self.open = [self.p.stdout, self.p.stderr]
        self.began = self.heard = time.monotonic()      # 最多做 most 秒，从 began 算起；heard 是上次有动静。等管理员输入密码的时间都不算

    def read(self, wait):
        """(文字, 事件)。事件是一个提问或结果；等了 wait 秒没有时是 "idle"；程序结束或连接断了是 None。"""
        limit = time.monotonic() + wait
        while True:
            now, ends = time.monotonic(), min(self.began + self.most, UNTIL)
            if now > ends:
                self.cut()
                raise Lost(f"{self.server.name}超过 {(LONGEST if ends == UNTIL else self.most) // 60} 分钟还没有做完，已经断开")
            at = self.buf.find(self.mark)
            if at >= 0 and b"\n" in self.buf[at:]:
                text = self.buf[:at]
                line, self.buf = self.buf[at + len(self.mark):].split(b"\n", 1)
                try:
                    event = json.loads(line)
                    if isinstance(event, dict):
                        return clean(text.decode("utf-8", "replace")), tidy(event, "q" in event)
                except (ValueError, RecursionError):
                    pass
                self.cut()
                raise Halt(f"{self.server.name}送来的内容看不懂，已经断开")
            left = min(limit, ends + .1) - now
            ready = select.select(self.open, [], [], left)[0] if self.open and left > 0 else []
            if not ready:
                if self.open and time.monotonic() < limit:      # 到了总共的时限：上面会说
                    continue
                at = len(self.buf) if not self.open else at if at >= 0 else self.buf.rfind(b"\n") + 1
                text, self.buf = self.buf[:at], self.buf[at:]
                if not self.open:
                    self.p.wait()
                return clean(text.decode("utf-8", "replace")), "idle" if self.open else None
            for f in ready:
                data = os.read(f.fileno(), 65536)
                self.size, self.heard = self.size + len(data), time.monotonic()
                if self.size > (MOST if self.most > LONGEST else MOST // 10):       # 有时限的都不长
                    self.cut()
                    raise Halt(f"{self.server.name}送来的内容多得不正常，已经断开")
                if not data:
                    self.open.remove(f)
                elif f is self.p.stdout:
                    self.buf += data
                    if b"/etc/ssh/" in self.buf[-len(data) - 8:]:       # 一收到就记下，不等这一段读完：工具随时可能被关掉
                        self.server.touched()
                else:
                    self.err += data
                    if self.prompt in self.err:
                        self.err = self.err.replace(self.prompt, b"")
                        self.unlock()
                        limit = time.monotonic() + wait

    def unlock(self):
        global UNTIL
        if self.sent:
            self.cut()
            self.server.password = None
            raise Halt(f"{self.server.name}的 sudo 密码不对。只试一次就停下，以免账号被锁；再执行一次重新输入")
        asked = time.monotonic()
        try:
            password = at_prompt(self.server.secret)
        except BaseException:
            self.cut()
            raise
        self.sent, self.heard = True, time.monotonic()
        self.began, UNTIL = self.began + self.heard - asked, UNTIL + self.heard - asked
        self.write(password.encode() + b"\n")

    def write(self, data):
        try:
            if not select.select([], [self.p.stdin], [], SILENT / 10)[1]:       # 那台一直不收：不等了
                self.cut()
            self.p.stdin.write(data)
            self.p.stdin.flush()
        except OSError:                 # 连接断了：接下来 read 会说
            pass

    def send(self, **answer):
        self.write((json.dumps(answer) + "\n").encode())

    def cut(self):
        self.p.kill()
        self.p.wait()

    def why(self, then=""):
        """没有执行完的原因。then：连接断了的话，接着要说的。"""
        said = clean(self.err.decode("utf-8", "replace")).strip()
        if self.p.returncode == 255:
            return Lost(f"{self.server.name}的连接断了{then}")
        if re.search("not in the sudoers|may not run sudo|not allowed to execute", said):
            return Halt(f"{self.server.name}的账号 {self.server.user} 不能用 sudo")
        return Halt(f"{self.server.name}上的程序没有执行完", "\n".join(said.splitlines()[-4:]))


# ---- 执行一台的设定脚本 ----
PATIENCE = 900                          # 另一个设定脚本正在做一步时，最多等多久（秒，检查时是 SILENT）；它停在提问时不用等，交给管理员决定
OTHER = "另一個 tp-gpu 設定腳本正在這台執行"


class Talk:
    """执行一次角色包里的脚本：照答案表回答，其余的交给管理员。做完以后，画面上的文字在 text。

    menu   要选的选单项目，照顺序写开头的文字；">" 开头的在下一层选单。(项目, 条件) 是条件成立才选
    codes  可以交给这台的代码：{种类: 代码}
    strict 脚本有失败的地方，或选单没有选完，就停下
    ask    False：不问管理员，遇到不会答的就离开（检查用）"""

    def __init__(self, server, table=(), menu=(), codes=None, values=None, strict=True, ask=True):
        self.server, self.strict, self.may_ask = server, strict, ask
        values = {k: str(v) for k, v in (values or {}).items()}
        name = re.escape(values.get("name", ""))
        self.rules = [(step, start.replace("{name}", name), answer.format(**values)) for step, start, answer in table]
        self.plan = [x if isinstance(x, tuple) else (x, None) for x in menu]
        self.have = dict(codes or {})
        self.offers, self.given, self.stuck = [], {}, ""       # given：管理员对是非题的回答 {脚本的哪一步: 是不是 y}
        began, told, idle = time.monotonic(), False, 0
        while self.once(idle < 5 and time.monotonic() - began < (PATIENCE if ask else SILENT)):
            idle = idle + 1 if "在等人輸入" in self.text else 0
            if not told:
                say("    另一个设定脚本还在那台执行，多半是上次断线时没做完的那一步。等它做完…")
                told = True
            time.sleep(3)

    def once(self, patient):
        """执行一次。另一个设定脚本还没结束、要再等时返回 True。"""
        server = self.server
        self.menu, self.codes, self.used, self.text, self.new = list(self.plan), dict(self.have), set(), "", ""
        self.busy, self.patient, self.trusted, self.end, stopped = False, patient, True, None, False
        server.open()                                           # 家目录要登录以后才知道
        remote = server.start(BRIDGE, f"{server.home}/{server.script}", server.key, most=float("inf") if self.may_ask else LONGEST)
        quiet = remote.began                                    # 画面上一次有变化
        with Held() as held:
            while True:
                try:
                    text, event = remote.read(2)
                except KeyboardInterrupt:
                    remote.cut()
                    raise Quit("已经断开。那台会把做到一半的这一步做完，再停在下一个提问") from None
                self.hear(text)
                now = time.monotonic()
                if now - remote.heard > SILENT and not self.may_ask:
                    remote.cut()
                    raise Halt(f"{server.name}超过 {SILENT // 60} 分钟没有回应，没有检查完")
                if now - max(quiet, remote.began) > 30:
                    quiet = now
                    last = next((x.strip() for x in reversed(self.text.splitlines()) if x.strip()), "")
                    print(spaced(f"    …{server.name}还在执行"), flush=True)
                    quote(last[:60])
                if event == "idle":
                    continue
                if self.may_ask:
                    quiet = now
                if event is None:
                    why = remote.why("。做到一半的那一步，会在那台自己做完")
                    why.given = {} if held.pressed else self.given
                    raise why
                if "missing" in event:
                    raise Halt(f"{server.name}上没有角色包（~/{server.script}）：先执行 setup")
                if "sha" in event:
                    server.busy = True
                    self.trusted = event["sha"] == KNOWN["gpu" if server.key == "vm" else server.key]
                    if not self.trusted and self.may_ask:
                        say(f"    ！{server.name}上的设定脚本不是答案表认得的那一版：每个提问都由你回答")
                elif "end" in event:
                    server.busy, self.end = False, event["end"]
                    break
                else:
                    answer = None if stopped or held.pressed else self.answer(event)
                    stopped = answer is None
                    remote.send(**({"stop": 1} if stopped else {"a": answer}))
        remote.cut()
        if held.pressed or stopped and self.may_ask:
            raise Quit("已经停下，做过的都保存了")
        if patient and (self.busy or self.end == 3 and OTHER in self.text):
            return True
        self.warn()
        failed = self.end or any(x.startswith("✗") for x in self.text.splitlines())
        if self.strict and (failed or self.trusted and self.menu):
            if not VERBOSE:
                quote("\n".join(self.text.rstrip().splitlines()[-25:]))
            raise Halt(f"{server.name}上的脚本没有做完，原因在上面")
        return False

    def hear(self, text):
        """收下脚本印出来的文字。平时只显示警告，完整的在日志里。"""
        if text:
            self.text += text
            self.new += text
            log(f"[{self.server.name}] " + text.strip("\n"))
            if VERBOSE:
                quote(text)

    def warn(self):
        """把上一个提问以后的警告显示出来，连同下面缩进的说明。"""
        found = warnings(self.new)
        if found and self.may_ask and not VERBOSE:
            quote("\n".join(found))
        self.new = ""

    def answer(self, q):
        """一个提问的回答；None 是停下。"""
        helper, step = (q["chain"] + ["", ""])[:2]
        title = clean(str(q["title"] or q["q"]))
        if step == "other_setup" and self.patient:
            self.busy = True
            return "n"
        found = self.known(q, helper, step, title) if self.trusted else None
        if found is None and not self.may_ask:
            self.stuck = title or "（没有文字的提问）"
            return None
        if found is None:
            return self.administrator(q, step, title)
        value, shown = found
        if not shown or not self.may_ask:
            return value
        if STEP and not VERBOSE:
            quote(self.new + title)
            self.new = ""
        self.warn()
        say(f"    · {shown}")
        if STEP:
            try:
                if at_prompt(lambda: enter("      按 Enter 送出，输入 s 停下：")).strip():
                    return None
            except (KeyboardInterrupt, EOFError):
                return None
        return value

    def known(self, q, helper, step, title):
        """(回答, 画面上显示的)；不在答案表里的是 None。显示的都是工具自己的字，不是那台送来的。"""
        if helper == "code_read":
            code = self.codes.pop(q["want"], None)
            q["again"] = not code and q["want"] in self.have
            return code and (code, f"贴上{CODES[q['want']]}")
        if step == "menu_loop":
            return self.pick(q)
        for i, (where, start, value) in enumerate(self.rules):
            if where == step and re.match(start, title):
                if i in self.used:
                    q["again"] = True
                    continue
                self.used.add(i)
                asked = re.split(r"[（？：]", re.sub(r"\(.*?\)\?|\\S\+|\\", "", start))[0].strip()
                if helper != "choose":
                    return value, f"{asked} → {value}"
                keys = choices(q, value)
                return (keys[0], f"{asked} → {value}") if len(keys) == 1 else None
        if helper == "yes" and step in REPAIRS and not self.may_ask:
            self.offers.append(re.split(r"[？ ]", title)[0])
            return "n", None
        return None

    def pick(self, q):
        """选单：选下一个要做的；这一层没有要做的，就按 Enter 离开。"""
        while self.menu:
            item, wanted = self.menu[0]
            if wanted and not wanted(self):
                self.menu.pop(0)
                continue
            name = item.lstrip(">")
            if len(item) - len(name) + 1 != q["chain"].count("menu_loop"):
                break
            keys = choices(q, name)
            if len(keys) != 1:
                return None
            self.menu.pop(0)
            return keys[0], f"选单 → {name}"
        return "", None

    def administrator(self, q, step, title):
        """显示脚本的原文，由管理员输入；输入的内容照样送过去，等于远程键盘。

        脚本的文字都放在线的右边，等输入的那一行一定是工具自己写的，并说明送到哪一台：不然被入侵的服务器可以把提问
        写成「另一台的 sudo 密码」。是非题一定要输入 y 或 n，不用脚本的预设值：有的预设是「重新启动」。"""
        helper = (q["chain"] + [""])[0]
        note = ("答案表不认得这一版脚本，照它的说明回答。" if not self.trusted else
                "自动送出的回答没有被接受，原因在上面。" if q.get("again") else
                next((n for where, start, n in NOTES if where == step and title.startswith(start)), "答案表里没有这个提问。"))
        say(f"\n  ▶ {self.server.name}的脚本在问，由你决定。它的原文：")
        quote(("" if VERBOSE else self.new) + q["q"])
        self.new = ""
        say(f"    {note}")
        v = ""
        while not v:
            try:
                v = at_prompt(lambda: enter(f"    你的回答，送到{self.server.name}{'（y 或 n）' if helper == 'yes' else ''}："))
            except (KeyboardInterrupt, EOFError):
                return None
            if helper != "yes":
                break
            v = {"y": "y", "yes": "y", "n": "n", "no": "n"}.get(v.strip().lower(), "")
        log(f"由管理员回答：{title} → {v if helper in ('yes', 'choose') else '（输入的内容不记录）'}")
        if helper == "yes":
            self.given[step] = v == "y"
            if step == "vm_kit" and v == "y" and self.server.key == "vm":
                (CONF / "vm-half").touch()      # 做完才删掉，见 renew
        return v

    def code(self, kind):
        """脚本印出来的代码和它的内容。"""
        found = {m.group(0) for m in CODE.finditer(self.text) if m.group(2) == kind}
        if len(found) != 1:
            if not all(self.given.values()):
                raise Quit("你选了不做，后面的都没有做")
            raise Halt(f"{self.server.name}没有印出{CODES[kind]}")
        return decode(found.pop(), kind)


def choices(q, start):
    """选单和选择题里，开头是 start 的那几项的编号。"""
    return [str(k) for k, text in q["options"] if text.startswith(start)]


# 跳板机的脚本每次启动都会核对「从 Claude 服务器的 IP 只能登录转送账号」，不见了就补回。它不当成警告，这里要显示
PUT_BACK = ("這一版新增：從 Claude Code 伺服器", "確認 sshd 已載入")


def warnings(text):
    """脚本印出来的警告，连同下面缩进的说明。「  $ 」开头的是它接着执行的命令，不算。
    换直连设定的经过，每一行都多缩进两格，有的上面有标题：没有换成的整段都算；换好了的，中间试过什么不用再说。"""
    blocks, out = [], []
    for line in text.splitlines():
        if blocks and line[:1] in (" ", "\u3000"):
            blocks[-1].append(line)
        else:
            blocks.append([line])
    for block in blocks:
        if block[0].startswith(("！", "✗", *PUT_BACK)):
            out += block[:next((i for i, x in enumerate(block) if x.startswith("  $ ")), None)]
        elif any(x.startswith("  ✓ 直連換好了") for x in block):
            out += [x for x in block if x.startswith("  ！沒有設成開機時自動連線")]
        elif any(x.startswith(("  ！", "  ✗")) for x in block):
            title = block[0][:1] in (" ", "\u3000") or block[0].endswith("：")
            out += [x for x in block[0 if title else 1:] if not x.startswith("  $ ")]
    known = in_use(out)
    return [x for x in out if x not in known]


def in_use(lines):
    """GPU 服务器的脚本有一个误报：有用户正经 Switch 连着时，说转送端口少了几个、被「別的程式」占用。
    列出来的都是 systemd 自己的转送，加起来数目也对，就是这两行；其他情况照样显示。"""
    few = next((x for x in lines if re.match(r"！轉送埠：\d+ 個在等連線（應該是 \d+ 個）", x)), "")
    other = next((x for x in lines if re.match(r"！\d+–\d+ 埠有別的程式在等連線（[^（）]*）：", x)), "")
    ports = other.split("）：", 1)[-1].split("、")
    ours = [x for x in ports if re.fullmatch(r'[\d.]+:\d+（users:\(\("systemd-socket-",pid=\d+,fd=\d+\),\("systemd",pid=1,fd=\d+\)\)）', x)]
    n, want = map(int, re.findall(r"\d+", few) or (0, 0))
    return [few, other] if ours == ports and n + len(ours) == want else []


# ---- 角色包 ----

def packs():
    """{角色: (ZIP 的内容, 版本, 设定脚本的 SHA-256)}。只信任写在这个文件里的校验值，不信任文件夹里的清单。"""
    path = HERE / MASTER
    if not path.is_file():
        raise Halt(f"找不到 {path}：请保留整个文件夹，不要只复制 tp-admin.py")
    raw, out = path.read_bytes(), {}
    if hashlib.sha256(raw).hexdigest() != MASTER_SHA:
        raise Halt(f"{MASTER} 的 SHA-256 不对，没有连接任何服务器。请重新下载 Mac 管理包")
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        for role, digest in PACKS.items():
            blob = z.read(f"tp-gpu-kit/packages/tp-{role}.zip")
            if hashlib.sha256(blob).hexdigest() != digest:
                raise Halt(f"tp-{role}.zip 的 SHA-256 不对，没有连接任何服务器。请重新下载 Mac 管理包")
            with zipfile.ZipFile(io.BytesIO(blob)) as pack:
                out[role] = (blob, json.loads(pack.read("tp-gpu-kit/release.json"))["release"],
                             hashlib.sha256(pack.read("tp-gpu-kit/" + SCRIPTS[role])).hexdigest())
    return out


def same_script(server):
    """那台上的设定脚本，就是这一版角色包里的那一个。"""
    return server.facts["script"] == packs()["gpu" if server.key == "vm" else server.key][2]


# ---- 设置 ----
SETTINGS = {"jump": "跳板机的 SSH 别名", "claude": "Claude 服务器的 SSH 别名", "gpu": "GPU 服务器的 SSH 别名",
            "gpu_from": "GPU 服务器的出口 IP", "claude_from": "Claude 服务器的出口 IP",
            "gpu_to": "跳板机给 GPU 服务器连的 IP", "gpu_port": "跳板机给 GPU 服务器连的 SSH 端口",
            "claude_to": "跳板机给 Claude 服务器连的地址", "claude_port": "跳板机给 Claude 服务器连的 SSH 端口"}


def check_ip(v):
    try:
        if str(ipaddress.IPv4Address(v)) == v:
            return v
    except ValueError:
        pass
    raise ValueError("要是 IPv4 地址，例如 203.0.113.10")


def check_from(v):
    v = ",".join(x for x in re.split(r"[\s,，、]+", v) if x)
    try:
        if all(8 <= ipaddress.IPv4Network(x).prefixlen for x in v.split(",")):
            return v
    except ValueError:
        pass
    raise ValueError("要是 IPv4 地址或网段，多个用逗号分开，例如 203.0.113.7 或 203.0.113.0/28")


def check_host(v):
    if re.fullmatch(r"[0-9.]+", v):
        return check_ip(v)
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if re.fullmatch(rf"{label}(?:\.{label})*", v) and len(v) <= 253:
        return v
    raise ValueError("要是 IPv4 地址或主机名（小写）")


def check_port(v):
    if re.fullmatch("[0-9]{1,5}", v) and 1 <= int(v) <= 65535:
        return str(int(v))
    raise ValueError("要是 1–65535 的数字")


def within(ip, nets):
    try:
        return any(ipaddress.IPv4Address(ip) in ipaddress.IPv4Network(n) for n in nets.split(","))
    except ValueError:                  # 没有取得，或是 IPv6
        return False


def parts(v):
    """逗号分开的几个地址，先后不重要。"""
    return set(str(v).split(","))


def resolve(target, config=()):
    """ssh 对这个别名的有效设定：{选项: [值…]}。只读设定文件，不连接。"""
    r = subprocess.run([SSH, *config, "-G", target], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    out = {}
    for line in r.stdout.splitlines():
        k, _, v = line.partition(" ")
        out.setdefault(k.lower(), []).append(v.strip())
    if r.returncode or not out.get("hostname"):
        raise ValueError("ssh 读不懂这个别名：" + (clean(r.stderr).strip().splitlines() or [""])[-1])
    return out


def write_private(path, text):
    tmp = path.with_name(path.name + ".new")
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def load(name):
    try:
        data = json.loads((CONF / name).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except ValueError:
        raise Halt(f"{CONF / name} 的内容坏了。把它删掉，再执行一次 setup") from None


def save(name, data):
    write_private(CONF / name, json.dumps(data, ensure_ascii=False, indent=1) + "\n")


def fill(old, config):
    """请管理员填设置。直接按 Enter 用原来的值。"""
    def alias(v):
        if not re.fullmatch(r"(?:[A-Za-z0-9_][\w+.~-]*@)?[A-Za-z0-9_][\w.+-]*", v):
            raise ValueError("要是 ~/.ssh/config 里的别名，或 账号@主机。端口和跳转写在 ~/.ssh/config")
        resolve(v, config)
        return v
    s = {k: old[k] for k in ("vm",) if old.get(k)}
    for key in ("jump", "claude", "gpu"):
        s[key] = ask(SETTINGS[key] + ("（现在登录它用的）" if key == "gpu" else ""), old.get(key), alias)
    here = resolve(s["jump"], config)
    ip = here["hostname"][0] if re.fullmatch(r"[0-9.]+", here["hostname"][0]) else ""
    while True:
        s["gpu_from"] = ask(SETTINGS["gpu_from"] + "（跳板机看到的来源；和内网隔离以后会变的话，两个都填，用逗号分开）", old.get("gpu_from"), check_from)
        s["claude_from"] = ask(SETTINGS["claude_from"] + "（跳板机看到的来源；多个用逗号分开）", old.get("claude_from"), check_from)
        s["gpu_to"] = ask(SETTINGS["gpu_to"], old.get("gpu_to") or ip, check_ip)
        s["gpu_port"] = ask(SETTINGS["gpu_port"], old.get("gpu_port") or here["port"][0], check_port)
        s["claude_to"] = ask(SETTINGS["claude_to"] + "（IP 或主机名）", old.get("claude_to") or s["gpu_to"], check_host)
        s["claude_port"] = ask(SETTINGS["claude_port"], old.get("claude_port") or s["gpu_port"], check_port)
        nets = [[ipaddress.IPv4Network(x) for x in s[k].split(",")] for k in ("gpu_from", "claude_from")]
        if any(a.overlaps(b) for a in nets[0] for b in nets[1]):
            print("    GPU 服务器和 Claude 服务器的出口 IP 重叠了：从 Claude 服务器的 IP 只能登录转送账号，直连会连不上。请重填")
        elif within(s["gpu_to"], s["gpu_from"]):
            print("    跳板机的 IP 和 GPU 服务器的出口 IP 相同。请重填")
        else:
            return s


# ---- 四台服务器 ----

class Site:
    def __init__(self, s, config):
        self.s, self.config, self.direct, self.lost = s, list(config), False, False     # lost：原来有直连，这次用不了
        self.dir = Path(tempfile.mkdtemp(prefix="c", dir=CONF))        # 共用连接的插口，结束时删掉
        if len(str(self.dir)) > 70:     # macOS 的插口路径最长 104 个字，ssh 建立时还要另加 17 个
            shutil.rmtree(self.dir)
            self.dir = Path(tempfile.mkdtemp(prefix=SPARE, dir="/tmp"))
        self.servers = {k: Server(k, s[k], self.dir / k, config) for k in ("jump", "claude", "gpu")}
        vm = s.get("vm") or VM_LOGIN
        self.servers["vm"] = Server("vm", vm, self.dir / "vm", config, self["gpu"], f"ssh -J {s['gpu']} {vm}")
        self.old = {k: self[k] for k in ("gpu", "vm")}
        self.masters = list(self.servers.values())
        if s.get("route") == "direct":
            self.go_direct()

    def __getitem__(self, key):
        return self.servers[key]

    def go_direct(self):
        """GPU 服务器和 VM 改成经跳板机和直连登录。"""
        for key, target, via in (("gpu", "tp-gpu-host", "jump"), ("vm", "tp-gpu-vm", "gpu")):
            path = CONF / "ssh_config"
            sock = self.dir / f"{key}{len(self.masters)}"           # 每次都用新的连接，不沿用改设定以前的
            self.servers[key] = Server(key, target, sock, ["-F", str(path)], self[via], f"ssh -F {path} {target}")
            self.servers[key].password = self.old[key].password
            self.masters.append(self.servers[key])
        self.direct, self.lost = True, False

    def open(self, *keys):
        """登录这几台。直连用不了、原来的登录方式可以的话，改用原来的，并说出来。"""
        for key in keys:
            kept = [d / "jump" for d in runs(True, self.dir)] if key == "jump" else []
            try:
                self[key].open()
                if kept:                # 上次没有确认完：这次结束以前再确认一次
                    self[key].touched()
            except Halt as e:
                if kept:
                    ways = "".join(map(way_in, filter(alive, kept)))
                    raise Halt(f"{e}\n  上次停下的时候，正在改跳板机的 SSH 设定。" + (
                        f"那时留着的连接还能用，可以从它进去处理：{ways}" if ways else
                        "那时留着的连接也断了：网络没有问题的话，就从云端控制台进去处理"), e.said) from None
                if key not in self.old or not self.direct or "主机金钥" in str(e):
                    raise
                try:
                    self.old[key].open()
                except Halt as old:                         # 两条路都不行，就不是直连的问题：不换
                    raise Halt(f"{e}\n    改用原来的登录方式也不行：{old}" + (
                        "\n    GPU 服务器登录得了的话，先在那台看 VM 有没有在执行：sudo virsh list --all" if key == "vm" else ""), e.said) from None
                explain(e, "  ！经直连")
                say("    改用原来的登录方式。")
                for k, server in self.old.items():          # 经直连看过的，不用再看一次
                    server.facts = server.facts or self[k].facts
                self.servers.update(self.old)
                self.direct, self.lost = False, True
                self.s.pop("route", None)                   # 只改内存里的：setup 会重新设好直连的登录方式，再确认一次
                self[key].open()

    def locked_out(self):
        """跳板机的 SSH 设定可能动过了：用一条新的连接确认 Mac 还登录得了。不能确认时返回说明，旧的那一条留着。"""
        jump, why = self["jump"], None
        if not jump.changed:
            return None
        fresh = Server("jump", jump.target, self.dir / "again", self.config)
        try:
            if jump.busy:
                why = Halt("停下的时候，跳板机可能还在改它的 SSH 设定，没有办法确认 Mac 以后还登录得了。")
            else:
                fresh.open()
        except Halt as e:
            why = Halt(f"Mac 用新的连接登录不了跳板机。{e}", e.said)
        except KeyboardInterrupt:
            why = Halt("还没有确认完 Mac 能不能用新的连接登录跳板机。")
        finally:
            fresh.close()
        jump.changed = False
        if why and not alive(jump.sock):
            (self.dir / "keep").unlink(missing_ok=True)
            return Halt(f"{why}\n  旧的那条连接也断了。网络恢复以后马上再执行一次；还是登录不了，就从云端控制台进去处理", why.said)
        sweep(True, self.dir)           # 更早留下的用不到了：登录得了，或有现在这一条
        if why:
            return Halt(f"{why}\n  旧的那条连接先留着，可以用它进跳板机处理。下次确认登录得了，工具会关掉它；在那以前不要让 Mac 睡眠："
                        + way_in(jump.sock), why.said)
        (self.dir / "keep").unlink(missing_ok=True)

    def close(self):
        problem = self.locked_out()
        keep = (self.dir / "keep").exists()
        for server in reversed(self.masters):
            if not (keep and server.key == "jump"):
                server.close()
        if not keep:
            shutil.rmtree(self.dir, ignore_errors=True)
        if problem:
            explain(problem, "\n！")


def alive(sock):
    """这条共用的连接还通。"""
    return sock.exists() and subprocess.run([SSH, "-F", "none", "-O", "check", f"-oControlPath={sock}", "x"], stdin=subprocess.DEVNULL,
                                            capture_output=True).returncode == 0


def way_in(sock):
    """用留着的连接进跳板机的命令。"""
    return f"\n    ssh -F none -S {shlex.quote(str(sock))} jump"


def runs(kept, mine=None):
    """以前每次执行留下的文件夹，里面是共用连接的插口：特意留着连接的（见 Server.touched），或其他的。"""
    return [d for d in (*CONF.glob("c????????"), *Path("/tmp").glob(SPARE + "????????"))
            if d != mine and not d.is_symlink() and d.stat().st_uid == os.getuid() and (d / "keep").exists() == kept]


def sweep(kept=False, mine=None):
    """关掉上次没有正常结束时留下的连接。特意留着的，等确认 Mac 登录得了跳板机再关。"""
    for old in runs(kept, mine):
        for sock in old.iterdir():
            if sock.is_socket():
                subprocess.run([SSH, "-F", "none", "-O", "exit", f"-oControlPath={sock}", "x"], stdin=subprocess.DEVNULL, capture_output=True)
        shutil.rmtree(old, ignore_errors=True)


# ---- 预检 ----
STEPS = {"jump": {"claude", "relay", "site"}, "claude": {"tools", "site"}, "gpu": {"handoff"}, "vm": {"build"}}


def complete(site, key):
    """这台的设定步骤都做完了（脚本自己的进度记录）。"""
    return STEPS[key] <= set(site[key].facts["state"].get(key, {}).get("done", []))


def hops(target, config, depth=0):
    """登录这台会经过哪些机器：别名和主机名都列出来。"""
    c, out = resolve(target, config), set()
    for hop in c.get("proxyjump", ["none"])[0].split(","):
        host = re.sub(r":\d+$", "", hop.rsplit("@", 1)[-1]).strip("[]")       # ssh -G 把数字的地址放在方括号里
        if host != "none":
            out |= {host, resolve(host, config)["hostname"][0]}
            if depth < 5:
                out |= hops(host, config, depth + 1)
    return out | set(re.findall(r"[\w.-]+", " ".join(c.get("proxycommand", []))))


def routes(s, config):
    """登录路径有没有问题（只看 SSH 设定，不连接）。"""
    at = {k: resolve(s[k], config) for k in ("jump", "claude", "gpu")}
    claude = {s["claude"].rsplit("@", 1)[-1], at["claude"]["hostname"][0]}
    out = [f"登录{NAMES[k]}会经过 Claude 服务器：改掉 ~/.ssh/config 里的跳转。能登录 Claude 服务器的人，不应该有机会碰到这条连接"
           for k in ("jump", "gpu") if hops(s[k], config) & claude]
    if len({(c["hostname"][0], c["port"][0]) for c in at.values()}) < 3:
        out.append("三个 SSH 别名里，有两个指到同一台")
    return out


def system(facts):
    """那台自己报的系统名称。和工具自己的话排在同一行，所以只收平常的字。"""
    return facts["os"][2] if re.fullmatch(r"[\w .()/+-]{1,40}", facts["os"][2], re.A) else "（系统名称不明）"


def recorded(site):
    """跳板机上装好的地址和设置里的不同时，说明有哪几项。"""
    state, have = site["jump"].facts["state"].get("jump", {}), {}
    done, direct = set(state.get("done", [])), dict(state.get("direct") or {})
    if "claude" in done:
        have["claude_from"] = state.get("claude")
    if "relay" in done and direct:
        have.update(gpu_from=direct["from"], gpu_to=direct["jump"], gpu_port=str(direct["port"]))
    if "site" in done:
        have.update(claude_to=state.get("hop1"), claude_port=str(state.get("hop1_port")))
    diff = [f"{SETTINGS[k]}：装好的是 {v}，设置里是 {site.s[k]}" for k, v in have.items() if parts(v) != parts(site.s[k])]
    return [Halt("装好的和设置不同。填错了就执行 setup --edit 改设置；地址真的改了，照 README 的「地址改了」做", "\n".join(diff))] if diff else []


def look(site, key):
    """这一台不合条件的地方：文字，或 Halt（附上那一台的原文）。"""
    f, out = site[key].facts, []
    state, done = f["state"].get(key, {}), complete(site, key)      # 进度记录读不懂的话，在这里就看得出是哪一台

    def need(good, text):
        if not good:
            out.append(text)
    need(f["root"], "sudo 没有取得 root 权限")
    need(key in ("gpu", "vm") or f["os"][0] == "ubuntu" and f["os"][1] in ("22.04", "24.04"),
         f"系统是 {system(f)}，要是 Ubuntu 22.04 或 24.04")
    need(f["systemd"] and f["python"] >= [3, 10], "要有 systemd 和 Python 3.10 以上")
    need(f["free"] > 300 << 20, "家目录所在的磁盘剩不到 300 MB")
    need(f["id"], "读不到 /etc/machine-id，看不出是不是同一台")
    need(key == "vm" or not f["script"] or same_script(site[key]),
         f"~/{FOLDER} 里已经有不同的设定包。先查明是谁放的，再把这个文件夹改名")
    others = "、".join(NAMES.get(k, "Switch") for k in f["state"] if k != key)
    need(not others, f"这台已经设定成{others}，不能再当{NAMES[key]}")
    if key == "jump":
        need(not (state.get("switch") or state.get("from") or state.get("route") == "switch"),
             "这台设定的是经 Switch 的路线，这个工具只处理直连。照 README 的「多位管理员分工」做")
        out += recorded(site)
    if key == "gpu":
        need(done, "GPU 服务器还没有部署完。先照 GPU 手册装好它和 VM")
        joined(site)                    # 只看读不读得懂，下面的 pasted、stale 也是；换了跳板机的，列在计划里
    if key == "vm":
        need(done, "VM 还没有设定完。先照 GPU 手册做完")
        want = site["gpu"].facts["state"].get("gpu", {}).get("vm_hostkey")
        need(not want or want in site[key].keys, "Mac 登录到的 VM，不是这台 GPU 服务器里的那一个（SSH 主机金钥不同）")
    if key == "claude":
        stale(site)
        try:
            pasted(site)
        except ValueError as e:
            out.append(f"读不懂这台装着的设定码：{e}")
    return out


def pasted(site):
    """Claude 服务器装着的设定码，是哪一台跳板机的：(地址, 端口, 主机金钥)；还没有时是空的。"""
    code = site["claude"].facts["state"].get("claude", {}).get("site")
    d = decode(code, "SITE")[1] if code else {}
    return (check_host(str(d.get("hop1"))), check_port(str(d.get("hop1_port"))), d.get("hop1_key")) if code else ()


def joined(site):
    """GPU 服务器的直连接到哪一台跳板机，写法同上。"""
    d = site["gpu"].facts["link"]
    return (check_ip(str(d["jump"])), check_port(str(d["port"])), d["hostkey"]) if d else ()


def another(site, key):
    """GPU 服务器或 Claude 服务器记着的跳板机，不是现在这一台：(哪里不同, 原来的地址)。相同、还没有记，或不知道时是空的。"""
    there, here = (joined if key == "gpu" else pasted)(site), (site.s[key + "_to"], site.s[key + "_port"])
    if not there or not site["jump"].keys or there[:2] == here and there[2] in site["jump"].keys:
        return ()
    return "主机金钥换了" if there[:2] == here else "地址改了" if there[2] in site["jump"].keys else "换了一台", ":".join(there[:2])


def stale(site):
    """Claude 服务器给用户用的文件里，和这一版不同的。"""
    with zipfile.ZipFile(io.BytesIO(packs()["claude"][0])) as z:
        want = {n.rsplit("/", 1)[1]: hashlib.sha256(z.read(n)).hexdigest() for n in z.namelist() if n.startswith("tp-gpu-kit/claude-side/")}
    return [n for n, sha in sorted(want.items()) if site["claude"].facts["files"].get(n) != sha]


def source(site, key):
    """从这台连到跳板机：主机金钥对不对、跳板机看到的来源是不是设置里的。返回来源；有问题时丢出 Halt。

    看来源的方法：从那台同时开几条连接，跳板机上哪个 IP 的连接数跟着多了、又跟着少了，就是它。
    同一时间刚好有用户连上或断开时，那一次看不清楚：要有两次看得清楚才算，最多看八次。"""
    s, name, n, rounds = site.s, NAMES[key], 4, []
    host, port, allowed = (s[f"{key}_{k}"] for k in ("to", "port", "from"))

    def count():
        with answers("jump"):
            peers = site["jump"].call(COUNT, root=False)["peers"]
            return {ip: int(k) for ip, k in peers.items() if re.fullmatch("[0-9A-Fa-f.:]{2,45}", ip)}

    def heard():
        """那台的下一个回答。连接断了就说断了，不当成跳板机的问题。"""
        event = remote.read(60)[1]
        if event == "idle":
            remote.cut()
            raise Lost(f"{name}没有动静了，可能是网络断了。再执行一次")
        if event is None:
            raise remote.why()
        return event

    def clear(mine):
        """看得清楚的那几次：几条连接都来自设置里的 IP（mine 是 True），或都来自别的 IP。"""
        return [r for r in rounds if sum(k for ip, k in r.items() if within(ip, allowed) == mine) >= n]
    while len(rounds) < 8 and len(clear(True)) < 2 and len(clear(False)) < 2:
        before = count()
        remote = site[key].start(KNOCK, host, port, n, root=False)
        event = heard()
        if "open" not in event:
            remote.cut()
            raise Halt(f"{name}连不到跳板机的 {host}:{port}：看跳板机的云端防火墙有没有对 {allowed} 开放 SSH 端口，再看设置里的地址和端口",
                       str(event.get("error", ""))[:200])
        during = count()
        remote.send(close=1)
        keys = set(heard().get("keys", []))
        remote.cut()
        if not keys:
            raise Lost(f"{name}没有收到 {host}:{port} 的主机金钥。再执行一次")
        if not keys & set(site["jump"].keys):
            raise Halt(f"{name}连到 {host}:{port} 看到的主机金钥，不是跳板机的：地址或端口填错了，或中间有别的机器")
        time.sleep(.5)
        after = count()
        more = {ip: k - max(before.get(ip, 0), after.get(ip, 0)) for ip, k in during.items()}
        rounds.append({ip: k for ip, k in more.items() if k > 0})
    seen = [ip for ip in dict.fromkeys(ip for r in rounds for ip in r) if sum(ip in r for r in rounds) > 1]
    good = [ip for ip in seen if within(ip, allowed)]
    if len(clear(True)) == 2:
        return "、".join(good)
    seen = [ip for ip in seen if ip not in good][:5]
    if not seen:
        raise Lost(f"看不出{name}是从哪个 IP 连到跳板机的。再执行一次；还是一样的话，请网络管理员确认它的出口 IP")
    raise Halt(f"跳板机看到{name}的来源是 {'、'.join(seen)}，设置里是 {allowed}。执行 setup --edit 改设置，云端防火墙也要一起改")


def along(site):
    """这台 Mac 是沿着直连登录 GPU 服务器的：直连一断，它的登录也断。"""
    return site["gpu"].seen.startswith("127.")


def shut_out(site, *kinds):
    """GPU 服务器用直连现在的设定和金钥，再登录跳板机一次：登录不了的那几条，和 ssh 说的。"""
    return {k: "\n".join(map(str, said)) for k, said in site["gpu"].call(RELOGIN, *kinds).items() if said}


def precheck(site):
    """只读，不改任何东西。全部通过才往下做。"""
    s, bad = site.s, 0

    def line(good, problems=(), who=""):
        nonlocal bad
        bad += len(problems)
        for p in problems:
            explain(p, f"  ✗ {who}")
        if not problems:
            say("  ✓ " + good)
    problems = routes(s, site.config)
    if problems:
        line("", problems)
        raise Halt("预检没有通过，还没有登录任何服务器")
    for key in ALL:
        if key == "vm" and not site["gpu"].facts:
            continue
        try:
            with answers(key):
                site.open(key)
                site[key].probe()
                line(pad(NAMES[key]) + "登录、sudo、" + system(site[key].facts), look(site, key), f"{NAMES[key]}：")
        except Halt as e:
            site[key].facts = None
            line("", [e])
    there = [k for k in ALL if site[k].facts]
    twins = [f"{NAMES[a]}和{NAMES[b]}是同一台机器，或是从同一台复制出来的（机器标识或 SSH 主机金钥相同）。复制出来的，先在其中一台重新产生"
             for i, a in enumerate(there) for b in there[i + 1:]
             if site[a].facts["id"] and site[a].facts["id"] == site[b].facts["id"] or set(site[a].keys) & set(site[b].keys)]
    if twins:
        line("", twins)
    elif "jump" in there:
        for key in [k for k in ("gpu", "claude") if k in there]:
            try:
                with answers(key):
                    line(f"{NAMES[key]}连得到跳板机，来源 {source(site, key)}，和设置相符")
            except Halt as e:
                line("", [e])
        line("这台 Mac 的来源 IP 和 Claude 服务器不同", [
            f"这台 Mac 和 Claude 服务器用同一个来源 IP（{site['jump'].seen}）连到跳板机。装好以后，从这个 IP 只能登录转送账号，"
            "Mac 会登录不了跳板机：先换掉其中一个的出口 IP"] if within(site["jump"].seen, s["claude_from"]) else [])
        if "gpu" in there and not along(site) and within(site["gpu"].seen, s["claude_from"]):
            line("", ["登录 GPU 服务器的连接，是从 Claude 服务器的 IP 过去的。登录路径不能经过 Claude 服务器"])
    if bad:
        raise Halt("预检没有通过，没有改任何东西")


# ---- 首次安装 ----

def deliver(server):
    """传送这一台的角色包。返回画面上显示的说明。"""
    role = "gpu" if server.key == "vm" else server.key
    r = server.call(PUT, server.home, "" if server.key == "vm" else FOLDER, f"tp-{role}.zip", PACKS[role], root=False,
                    send={"zip": base64.b64encode(packs()[role][0]).decode()}, most=900)
    if "error" in r:
        raise Halt(f"{server.name}没有收下角色包", r["error"][:400])
    if r["done"] == "same":
        return "已经有了，内容相同"
    old = re.fullmatch(r"tp-gpu-kit\.old-[0-9-]{15}", r["old"])
    return "传送好了，内容核对相同" + (f"；旧的设定包改名为 ~/{old[0]}" if old else "")


def renew(server):
    """GPU 服务器或 VM 装着的文件和这一版不同时，换成这一版。要换什么，由管理员看过再确认。"""
    gpu, half = server.key == "gpu", CONF / "vm-half"
    if not gpu and half.exists():
        # 脚本只比对文件：文件换了、映像还没有重建时，它看不出来
        say("  ！上次 VM 换到一半停下了：映像可能还没有重建，容器可能还没有重启。先登录 VM，执行下面这一条，再用选单「重新啟動容器」重启：\n"
            f"      {server.by_hand}\n      sudo sh -c 'cd /srv/tp-gpu/build && docker compose build'")
        if not yes("    都做好了？"):
            raise Quit("VM 还没有换完")
        half.unlink()
    # GPU 服务器的这一项没有东西要换时会直接说「相同」，所以每次都选；VM 的一定会先问，有不同才选
    talk = Talk(server, menu=["套用新版的設定包" if gpu else ("套用新版的設定包", lambda t: "要換成這一版的話選" in t.text)])
    done = talk.given.get("gpu_kit" if gpu else "vm_kit")
    if done is False:
        raise Quit(f"{server.name}没有换成这一版。换好以后才能接着做")
    if gpu and not any(x in talk.text for x in ("✓ 這台裝的檔案和這份設定包相同", "✓ 這台換成這一版的設定包了")):
        raise Halt(f"{server.name}的脚本没有确认装着的是这一版")
    if not gpu:
        half.unlink(missing_ok=True)
    say(f"  ✓ {pad(server.name)}" + ("换成这一版了" if done else "已经是这一版，不用换"))
    if "先不重新啟動" in talk.text or "的容器還沒有：程式跑完後" in talk.text:
        say("    容器还没有全部重启：新的设定要到重启以后才生效。通知用户以后，用 VM 的选单「重新啟動容器」重启")


def agree(kind, **checks):
    """代码里的内容和 Mac 核对过的相同，才往下转交。"""
    wrong = [k for k, good in checks.items() if not good]
    if wrong:
        raise Halt(f"{CODES[kind]}里的{'、'.join(wrong)}和这台 Mac 核对过的不同，没有往下转交。先查明原因")


def linked(site):
    """跳板机看到的直连：(两条都连上了, 脚本的原文)。"""
    text = Talk(site["jump"], menu=["直連"], strict=False, ask=False).text
    return "管理用的連線：連上了，主機金鑰是 GPU 伺服器的" in text and "同事用的連線：連上了" in text, text


def write_route(site):
    """直连用的 SSH 设定，只认原来那条路上核对过的主机金钥。在终端手工登录也用得到。"""
    config, known = CONF / "ssh_config", CONF / "known_hosts"
    lines = ["# tp-admin.py 写的：经跳板机和直连登录 GPU 服务器和 VM。手工登录：",
             f"#   ssh -F {config} tp-gpu-host",
             f"#   ssh -F {config} tp-gpu-vm"]
    for key, host, via in (("gpu", "tp-gpu-host", site.s["jump"]), ("vm", "tp-gpu-vm", "tp-gpu-host")):
        c = resolve(site.old[key].target, site.config)
        lines += [f"Host {host}", f"    HostName {'127.0.0.1' if key == 'gpu' else c['hostname'][0]}",
                  f"    Port {ADMIN_PORT if key == 'gpu' else c['port'][0]}", f"    User {c['user'][0]}", f"    ProxyJump {via}",
                  f"    HostKeyAlias {host}", f'    UserKnownHostsFile "{known}"', "    GlobalKnownHostsFile none",
                  "    StrictHostKeyChecking yes"]
        lines += [f'    {name} "{x}"' for name in ("IdentityFile", "CertificateFile", "IdentityAgent", "IdentitiesOnly")
                  for x in c.get(name.lower(), []) if name != "IdentityFile" or "%" in x or Path(x).expanduser().exists()]
    include = site.config[1] if site.config else str(Path.home() / ".ssh" / "config")
    write_private(config, "\n".join([*lines, "Host *", f'    Include "{include}"']) + "\n")
    write_private(known, f"tp-gpu-host {site.old['gpu'].checked}\ntp-gpu-vm {site.old['vm'].checked}\n")


def plan(site):
    """{哪一台: 会改什么}。已经装好、只要核对的是空的。"""
    s, version = site.s, {k: v[1] for k, v in packs().items()}
    kit = {k: "" if same_script(site[k]) else f"传送 {version[r]} 的角色包"
           for k, r in (("jump", "jump"), ("claude", "claude"), ("gpu", "gpu"), ("vm", "gpu"))}
    if s.get("installed") != FOLDER:    # 上次停在第 5 步的话，角色包传送了，装着的还没有换
        for k in ("gpu", "vm"):
            kit[k] += (kit[k] and "；") + "装着的和这一版不同时换成这一版，变更清单到时另外确认"
    elif (CONF / "vm-half").exists():
        kit["vm"] += (kit["vm"] and "；") + "上次换成这一版时换到一半，接着做完"
    more = {"jump": "" if complete(site, "jump") else f"新增账号 tp-relay、tp-direct、tp-tunnel 和用户入口的单元 tp-entry@；"
                                                      f"从 {s['claude_from']} 只能登录 tp-relay",
            "claude": "安装 /opt/tp-gpu", "gpu": "" if joined(site) else "新增直连的两个服务，WireGuard 不动", "vm": ""}
    if complete(site, "claude"):
        new = another(site, "claude")
        more["claude"] = "；".join(x for x in (
            f"换上跳板机的新设定码（{new[0]}）" if new else "",
            f"/opt/tp-gpu 里和这一版不同的换成这一版：{'、'.join(stale(site))}" if stale(site) else "") if x)
    new = another(site, "gpu")
    if new:
        more["gpu"] = f"直连改接到现在这台跳板机（{new[0]}），到时另外确认"
    jump = site["jump"].facts["state"].get("jump", {})
    if "relay" in jump.get("done", []) and jump.get("direct"):         # 跳板机记着的还是以前的：和 install 里的 again 一样
        new = ["直连金钥"] * (site["gpu"].facts["change"] == ["wait", "wait"])
        new += ["主机金钥"] * (dict(jump["direct"]).get("hostkey") not in site["gpu"].keys)
    else:
        new = []
    if new:
        more["jump"] += (more["jump"] and "；") + f"改收 GPU 服务器新的{'和'.join(new)}，到时另外确认"
    if s.get("route") != "direct":
        more["gpu"] += (more["gpu"] and "；") + "这台 Mac 以后经跳板机和直连登录它"
    return {k: "；".join(x for x in (kit[k], more[k]) if x) for k in ALL}


REASONS = "地址和端口有没有开放、AllowUsers 里有没有 tp-direct、GPU 服务器的出口 IP 有没有登记；细节在跳板机的 sudo journalctl -u ssh -n 30"


def settle(site, want=None):
    """GPU 服务器正在背景换直连的设定时，等它换完。Mac 沿着直连登录的话会跟着断一次，也等它连回来。

    want：跳板机刚改收了它新的金钥。它认得这台跳板机（主机金钥相同）的话，会自己换过去、连回来，再看一阵子才算换好，约一分钟；
    在那以前它的脚本不收直连码。"""
    began, told = time.monotonic(), False
    while True:
        keys = problem = None
        try:
            new, phase = site["gpu"].probe()["change"]
            keys = [new, phase] == ["wait", "wait"] and want and joined(site)[2:] == want[2:]
            if not keys and phase in (None, "wait"):            # wait：不是几分钟内会有结果的
                return
        except Lost as e:
            problem = e
        if time.monotonic() - began > (180 if keys else 420):
            break
        if not told:
            say("    等 GPU 服务器在背景换好直连、连回来。通常一两分钟，最多约 6 分钟…")
            told = True
        time.sleep(3)
    if problem and want and site["gpu"].facts["change"] == ["wait", "wait"]:
        raise Halt(f"{problem}\n    跳板机已经改收 GPU 服务器新的直连金钥。它还没有连回来的话，会一直再试，在跳板机处理好原因就自己连上："
                   f"看 GPU 服务器记着的{REASONS}", problem.said)
    if problem:
        raise problem


def join(site, code, want):
    """GPU 服务器贴上直连码。它记下的跳板机就是 want（地址、端口、主机金钥），而且两条都连上，才算接好。

    只看连上了没有还不够：跳板机换了主机金钥时，原来连着的不会断。GPU 服务器没有改认新的，要到下次断线才看得出来。"""
    talk, before, kept = None, site["gpu"].facts["undone"][:1], load("settings.json")

    def remember():
        """这台 Mac 可能是沿着原来的直连登录的，改接以后那条路就断了。先把新的那条写好、记下来：不管停在哪里，下次都先试它，不通再用原来的。"""
        write_route(site)
        save("settings.json", {**kept, "route": "direct"})

    def taken():
        settle(site)
        if joined(site) != want:
            seen, undone = talk and warnings(talk.text), site["gpu"].facts["undone"]       # 断线以后的经过，画面上看不到
            raise Halt("GPU 服务器还没有改接到现在这台跳板机。" + ("原因在上面" if seen else "换的经过："),
                       "" if seen else "\n".join(map(str, undone[1:])) if undone[:1] != before else "（没有留下记录）")
    settle(site, want)
    if joined(site) and not site.direct:
        remember()
    try:
        talk = Talk(site["gpu"], ANSWERS["link"], ["直連", ">貼上直連碼"], {"DIRECT": code})
        if not all(talk.given.get(k, True) for k in ("direct_replace", "direct_connect")):
            save("settings.json", kept)
            raise Quit("你选了不改接：GPU 服务器的直连照旧，后面的步骤都没有做")
        taken()
    except Lost as e:
        if talk or not e.given.get("direct_replace"):
            raise
        say("    登录 GPU 服务器的连接断了：沿着直连登录的话，换的时候本来就会断一次。等它连上现在这台跳板机，最多约 6 分钟…")
    end = time.monotonic() + (45 if talk else 420)
    while True:
        up = lost = None
        try:
            up, text = linked(site)
        except Lost as e:               # 这台 Mac 和跳板机之间断了一下：过一会儿再登录看看
            lost = e
        if up or time.monotonic() > end:
            break
        time.sleep(3)
    if lost:
        raise lost
    if not up:
        raise Halt("直连没有接上：" if talk else "GPU 服务器还没有连上现在这台跳板机。没有换成的话，它会自己换回原来的设定。过几分钟再执行一次",
                   "\n".join([*warnings(talk.text if talk else ""), *warnings(text)]))
    if not talk:
        if not site.direct:
            remember()
            site.go_direct()
        taken()


def install(site):
    s, jump, claude = site.s, site["jump"], site["claude"]

    head(4, "传送角色包")
    for key in ALL:
        say(f"  ✓ {pad(NAMES[key])}{deliver(site[key])}")

    head(5, "GPU 服务器和 VM 换成这一版的角色包")
    renew(site["gpu"])
    renew(site["vm"])

    head(6, "GPU 服务器产生直连用的金钥")
    state = jump.facts["state"].get("jump", {})
    old = state.get("direct") or {}
    # 填了几个出口 IP 时，预检只看得到现在用的那一个：里面有私有地址的话，由管理员确认。跳板机上已经登记的不用再问
    settled = "," not in s["gpu_from"] or parts(old.get("from")) == parts(s["gpu_from"])
    table = [r for r in ANSWERS["dkey"] if settled or "私有" not in r[1]]
    dkey, d = Talk(site["gpu"], table, ["直連", ">產生直連金鑰碼"], values=s).code("DKEY")
    agree("DKEY", 主机金钥=d["hostkey"] in site["gpu"].keys, 出口IP=d["from"] == s["gpu_from"])
    say("  ✓ 拿到直连金钥码")

    head(7, "跳板机")
    jump.touched()                      # 这一步不管怎么结束，都要确认 Mac 还登录得了跳板机
    # 上次已经设定过直连，但 GPU 服务器的金钥不是同一组：要重贴直连金钥码，由管理员确认
    again = "relay" in state.get("done", []) and any(parts(old.get(k)) != parts(v) for k, v in d.items())
    if again and any(old.get(k) != d[k] for k in ("users", "admin")) and along(site) and "管理用的連線：沒有連上" not in linked(site)[1]:
        # 跳板机一改收新的金钥，直连就断，这台 Mac 也跟着断：GPU 服务器要自己连得回来，才往下做
        there, cut = joined(site), "现在让跳板机改收新的直连金钥，直连会断，而且连不回来"
        if there and there[2] not in jump.keys:
            raise Halt(f"跳板机的主机金钥和 GPU 服务器的直连金钥都换了，这台 Mac 又是沿着直连登录 GPU 服务器的。{cut}：GPU 服务器只认得"
                       "跳板机以前的主机金钥。没有往下做，直连照旧。照 README 第 9 节「两种金钥都换了」做")
        said = shut_out(site, "admin")
        if said:
            raise Halt(f"开着的直连还没有断，但是 GPU 服务器已经登录不了它记着的跳板机{'（' + ':'.join(there[:2]) + '）' if there else ''}。{cut}。"
                       f"没有往下做，直连照旧。先在跳板机处理好原因，再执行一次：看这个{REASONS}", said["admin"])
    talk = Talk(jump, [r for r in ANSWERS["jump"] if not (again and r[1] == "執行？")],
                [("直連", missing("DIRECT")), (">設定或更新直連" if again else ">再印一次直連碼", missing("DIRECT")),
                 ("再印一次設定碼", missing("SITE"))], {"DKEY": dkey}, s)
    direct, d = talk.code("DIRECT")
    want = d["jump"], str(d["port"]), d["hostkey"]
    agree("DIRECT", 跳板机地址=want[:2] == (s["gpu_to"], s["gpu_port"]), 主机金钥=want[2] in jump.keys)
    code, d = talk.code("SITE")
    agree("SITE", 跳板机地址=(d["hop1"], str(d["hop1_port"])) == (s["claude_to"], s["claude_port"]), 主机金钥=d["hop1_key"] in jump.keys)
    say("  ✓ 拿到直连码和设定码")
    problem = site.locked_out()
    if problem:
        raise problem
    say("  ✓ Mac 用新的连接登录得了跳板机")

    head(8, "GPU 服务器接上直连")
    join(site, direct, want)
    say("  ✓ 跳板机看到两条连接都连上了，另一头确实是这台 GPU 服务器")

    head(9, "Claude 服务器")
    state = claude.facts["state"].get("claude", {})
    menu = [("更新 /opt/tp-gpu 的檔案", lambda t: "要換成這一版的話選" in t.text)]
    if complete(site, "claude") and state.get("site") != code:
        menu.append("貼上新的設定碼")
    talk = Talk(claude, ANSWERS["claude"], menu, {"SITE": code})
    say("  ✓ /opt/tp-gpu 装好了")
    if "已經安裝過的同事也要再執行一次" in talk.text:
        say("    已经在用的用户，要各自再执行一次 python3 -I /opt/tp-gpu/install-tp.py，才会改用新的")

    head(10, "改走直连")
    if not site.direct:
        write_route(site)
        site.go_direct()
    for key in ("gpu", "vm"):
        site[key].open()                # 不用 Site.open：这里一定要走得通直连
        say(f"  ✓ {pad(NAMES[key])}经跳板机和直连登录，主机金钥和原来那条路看到的相同")
    s.update(route="direct", installed=FOLDER)
    save("settings.json", s)
    say(f"    以后手工登录：ssh -F {CONF / 'ssh_config'} tp-gpu-host；VM 是 tp-gpu-vm")


def missing(kind):
    """选单项目的条件：脚本还没有印出这种代码。"""
    return lambda talk: f"TPGPU1-{kind}-" not in talk.text


KEPT = {"gpu": ("WireGuard", "路由", "VM"), "vm": ("容器",)}      # 见 PROBE


def compare(site):
    """安装前记下的 WireGuard、路由、VM 和容器，和现在的比对。返回有几处不同。

    有不同时，管理员说清楚以前都留着记录，之后每次检查都再比对。"""
    bad, same, all_seen = 0, [], True
    for key, kept in load("before.json").items():
        if site[key].uid is None:       # 登录不了，原因上面说过了
            bad, all_seen = bad + 1, False
            say(f"  ✗ {NAMES[key]}登录不了，没有和安装前的比对")
            continue
        try:
            with answers(key):
                site.open(key)
                now = site[key].probe()["kept"]
                now = {what: set(now[what]) for what in kept}
        except Halt as e:
            bad, all_seen = bad + 1, False
            explain(e, "  ✗ 没有和安装前的比对：")
            continue
        for what, old in kept.items():
            same.append(f"{what} {len(old)} 项")
            for word, items in (("少了", set(old) - now[what]), ("多了", now[what] - set(old))):
                if items:
                    bad += 1
                    explain(Halt(f"{NAMES[key]}的{what}和安装前不同，{word}：", "\n".join(sorted(items))), "  ！")
    if not bad:
        say("  ✓ 都和安装前相同：GPU 服务器的 WireGuard、路由和 VM，以及 VM 里的容器（" + "、".join(same) + "）")
    if not bad or all_seen and yes("  这些不同都查明了，是正常的？选 y 以后就不再比对。"):
        (CONF / "before.json").unlink()
        return 0
    return bad


def setup(site, args):
    head(2, "预检（只读，不改任何东西）")
    precheck(site)
    head(3, "计划")
    todo = plan(site)
    for key in ALL:
        say(f"  {pad(NAMES[key])}{todo[key] or '已经装好，只核对'}")
        if key in ("claude", "gpu") and another(site, key):
            quote(f"原来的跳板机：{another(site, key)[1]}")
            if key == "gpu" and site[key].facts["undone"]:
                say("    上次没有换成，经过是：")
                quote("\n".join(map(str, site[key].facts["undone"][1:])))
    if args.check_only:
        say("\n预检通过，没有改任何东西。")
        return 0
    if any(todo.values()):
        if not yes("\n开始？"):
            raise Quit("没有开始，没有改任何东西")
        if not load("before.json"):
            save("before.json", {k: {what: site[k].facts["kept"][what] for what in KEPT[k]} for k in ("gpu", "vm")})
        install(site)
    head(11, "检查")
    bad = examine(site)
    if bad:
        say("\n装好了，但是有要处理的地方，见上面。处理好以后执行 check 再看一次。")
        return 1
    if any(todo.values()):
        say("\n装好了。接着执行 add，加第一位测试用户。")
    else:
        say("\n四台都装好了，没有要处理的地方。")
    return 0


# ---- 检查 ----
CHECKS = {"jump": "檢查設定", "claude": "檢查", "gpu": "檢查", "vm": "檢查"}
# 正常时一定会印出来的。没有看到，就是那一项没有检查成：脚本执行不了某个检查时，不一定会说「有问题」
SOUND = {"jump": {"转送账号的设定": "設定都生效，和 setup 一致", "管理用的直连": "✓ 管理用的連線：連上了", "用户用的直连": "✓ 同事用的連線：連上了"},
         "claude": {"从这台连到跳板机": "✓ 從這台連得到跳板機"},
         "gpu": {"防火墙": "規則都在，和設定一致", "管理用的直连": "✓ 管理用的連線：連上跳板機了", "用户用的直连": "✓ 同事用的連線：連上跳板機了"},
         "vm": {"防火墙": "規則都在，和設定一致", "容器的服务": "✓ tp-gpu.service：執行中"}}
# 除了「！」「✗」开头的行，这几种也表示有问题（正常时不会印出来）：各个检查程序自己的话，例如「python3: can't open file」
DIFFERS = "要換成這一版的話選"
TROUBLE = re.compile(rf"\s*[a-z][a-z0-9_./-]*(: |：)|.*(規則不在|（沒有這張表）|{DIFFERS})|Traceback \(|\s*[\w.]*(Error|Exception)\b")
# sshd 有 AllowUsers 时，跳板机的脚本每次都只提醒、不判断：它看的是从不相干的 IP 登录时的设定。工具从 Claude 服务器的 IP 再看一次
BLOCKED = "請確認 tp-relay 沒有被擋掉"


def comes_back(site, key, text, own):
    """开着的连接都好好的，断了以后连不连得回来：记着的是不是现在这台跳板机，再真的连一次。要处理的加进 own。

    云端防火墙关了、出口 IP 变了、跳板机不再收那把金钥，开着的连接都不会断，只有再连一次才看得出来。"""
    facts, there = site[key].facts, (joined if key == "gpu" else pasted)(site)
    what, old = another(site, key) or ("", "")
    if what:
        own.append(Halt(f"直连记着的跳板机，和现在这台不同（{what}）：现在的连接断了，可能就连不回来。执行 setup 换上" if key == "gpu" else
                        f"装着的设定码，不是现在这台跳板机的（{what}）。执行 setup 换上", f"记着的：{old}"))
    if key == "claude":
        if there and site["jump"].uid is not None:
            source(site, key)
        return
    new, phase = facts["change"]
    if new == phase == "wait":
        own.append("产生了新的直连金钥，跳板机还没有改收，用的还是原来的。执行 setup 换上")
    up = [k for k, name in (("users", "同事用"), ("admin", "管理用")) if f"✓ {name}的連線：連上跳板機了" in text]
    if up and facts["boot"] != ["enabled"] * 2:
        own.append("直连的两个服务没有都设成开机时启动：GPU 服务器重新开机以后，直连不会连回来。登录那台执行 "
                   "sudo systemctl enable tp-direct@users tp-direct@admin")
    if what or not up or phase not in (None, "wait"):       # 没有连上的、正在背景换的，脚本自己会说
        return
    said = shut_out(site, *up)
    if said:
        hint = f"。看它的{REASONS}"
        why = f"GPU 服务器用直连的金钥（{'、'.join({'users': '用户用的', 'admin': '管理用的'}[k] for k in said)}）登录不了跳板机"
        try:                            # 说得出是防火墙、地址、主机金钥，还是来源 IP 的话，就用它的
            if there and site["jump"].uid is not None:
                source(site, key)
        except Lost:
            pass
        except Halt as e:
            why, hint = str(e), ""
        own.append(Halt(f"{why}。现在的直连断了的话，可能就连不回来{hint}", "\n".join(dict.fromkeys("\n".join(said.values()).split("\n")))))


def findings(site, server, talk):
    """这一台要处理的：(脚本的原文, 工具自己看出来的)。"""
    key, own = server.key, []
    by_hand = f"{server.by_hand}，进 {os.path.dirname(server.script)}，执行 sudo python3 -I {SCRIPTS[key]} {key}"
    found = warnings(talk.text)
    seen = set(found)
    found += [x for x in talk.text.splitlines() if TROUBLE.match(x) and x not in seen]
    if talk.stuck or talk.menu:
        own.append("角色包不是这个工具认得的那一版" if not talk.trusted else "另一个设定脚本还开着，这次没有检查" if OTHER in talk.text
                   else "还没有装完，脚本停在上面这个提问" if talk.stuck else "还没有装完")
        found += [talk.stuck] * bool(talk.stuck)
    else:
        lacking = [what for what, line in SOUND[key].items() if line not in talk.text]
        own += [f"没有确认是好的：{'、'.join(lacking)}"] * bool(lacking)
        own += ["脚本没有正常结束，原因看完整的记录"] * bool(talk.end and not found and not lacking)
    try:
        with answers(key):
            if any(BLOCKED in x for x in found):
                limits = server.call(LIMITS, *(x.split("/")[0] for x in site.s["claude_from"].split(",")))["limits"]
                found = [x for x in found if BLOCKED not in x or any(x != ["allowusers tp-relay"] for x in limits)]
            server.probe()
            if key == "jump":
                own += recorded(site)
            elif key != "vm":
                comes_back(site, key, talk.text, own)
    except Halt as e:
        own.append(e)
    if key == "vm" and (CONF / "vm-half").exists():
        own.append("上次换成这一版时换到一半停下了：映像可能还没有重建，容器可能还没有重启。执行 setup，照它的说明做完")
    if any(x.startswith(PUT_BACK[0]) for x in found):
        own.append("这条限制不见了或被改过，脚本每次启动都会补回。先查明是谁改的")
    elif any(x.startswith(PUT_BACK[1]) for x in found):
        own.append("上次没有确认 sshd 载入了这条限制，这次补做了")
    if any(DIFFERS in x for x in found):
        own.append(f"装着的文件和这一版不同：被改过，或上次没有换完。要换的话：{by_hand}，照上面说的选")
    if talk.offers:
        own.append(Halt(f"脚本提议修复，这次没有做。要做的话：{by_hand}，选「{CHECKS[key]}」", "\n".join(talk.offers)))
    return found, own


def unregistered(site):
    """VM 里有容器、跳板机没有登记的用户：还没有从旧的那台换过来，或跳板机重装过、换过一台。"""
    jump, vm = site["jump"].facts, site["vm"].facts
    known = (jump["state"].get("jump", {}).get("users") or {}) if jump else {}
    return sorted(str(x["name"]) for x in vm["users"] if x["active"] and x["name"] not in known) if jump and vm else []


def examine(site):
    """四台依次执行脚本自己的检查。每台一行结论，有问题的才展开。返回有几台要处理。"""
    global UNTIL
    bad = 0
    for key, item in CHECKS.items():
        if key == "vm" and site["gpu"].uid is None:
            bad += 1
            explain("VM 要经过 GPU 服务器登录，这次没有检查")
            continue
        UNTIL = time.monotonic() + LONGEST
        try:
            with answers(key):
                site.open(key)
                found, own = findings(site, site[key], Talk(site[key], menu=[item], strict=False, ask=False))
        except Halt as e:
            bad += 1
            explain(e)
            continue
        finally:
            UNTIL = float("inf")
        if not found and not own:
            say(f"  ✓ {pad(NAMES[key])}没有警告")
            continue
        bad += 1
        explain(Halt(f"{pad(NAMES[key])}要处理的", "\n".join(found)), "  ！")
        for text in own:
            explain(text, "      ")
    waiting = []
    with contextlib.suppress(Halt), answers("vm"):      # 看不懂的话，上面说过了
        waiting = unregistered(site)
    if waiting:
        say("  VM 里有容器、现在这台跳板机没有登记的用户，走直连要先登记（README 第 3 节）：")
        quote("、".join(waiting))
    if site.lost and site["jump"].uid is not None:      # 跳板机也登录不了的话，先处理它
        bad += 1
        say(f"  ！{pad('这台 Mac')}经直连登录不了，原因在上面。和内网隔离以后只剩这条路：执行 setup，它会重新设好，再确认一次")
    if load("before.json"):
        bad += compare(site)
    return bad


def check(site, args):
    say("检查四台（不做修复）")
    return 1 if examine(site) else 0


# ---- 用户 ----

def installed(site):
    """跳板机和 VM 都装好了，才能加、移除用户。返回 (跳板机登记的, VM 登记的)。"""
    site.open("jump", "gpu", "vm")
    for key in ("jump", "vm"):
        with answers(key):
            site[key].probe()
            if not complete(site, key) or not same_script(site[key]):
                raise Halt(f"{NAMES[key]}还没有装好这一版：先执行 setup")
    return site["jump"].facts["state"]["jump"].get("users", {}), site["vm"].facts["users"]


def add(site, args):
    code, u = read_code("USER")
    name, key = str(u.get("name")), str(u.get("key"))
    try:
        finger = fingerprint(key)
    except (ValueError, IndexError):
        raise Halt("同事码里的金钥不对，请本人重新产生一次") from None
    if not USER.fullmatch(name):
        raise Halt("同事码里的名称不能用：只收英文、数字和 . _ -，最多 32 个字。请本人重新产生一次")
    _, users = installed(site)
    mine = next((x for x in users if x["name"] == name), None)
    near = [x["name"] for x in users if x["name"] != name and x["name"].lower() == name.lower()]
    say(f"\n  名称  {name}\n  指纹  {finger}")
    if not mine:
        say("  新用户：会建立新的容器")
    elif not mine["active"]:
        say("  以前移除过，文件还留着：等一下会问要不要接回原来的容器和文件")
    elif mine["key"] == key:
        say("  已经有这位用户的容器，金钥也相同：接着做没做完的，或再拿一次连线码")
    else:
        say(f"  已经有这位用户的容器，金钥不同（原来的指纹 {fingerprint(mine['key'])}）：换到新的 Claude 服务器，或换了金钥。等一下会问要不要换")
    if near:
        say(f"  ！已经有只差大小写的名称：{'、'.join(near)}。是同一个人的话，请本人用原来的名称重新产生同事码，否则会多一个容器")
    if not yes("\n和本人核对过名称和指纹了，开始？"):
        raise Quit("没有开始，没有改任何东西")

    say("\n1/3 跳板机：登记")
    code, a = Talk(site["jump"], menu=["登記同事"], codes={"USER": code}).code("APPLY")
    agree("APPLY", 名称=a["name"] == name, 金钥=a["key"] == key)
    say("2/3 VM：准备容器")
    code, g = Talk(site["vm"], ANSWERS["create"], ["新增同事"], {"APPLY": code}).code("GRANT")
    agree("GRANT", 名称=g["name"] == name, 金钥=(g["key"], g["tunnel"]) == (key, a["tunnel"]))
    say("3/3 跳板机：开通")
    talk = Talk(site["jump"], ANSWERS["grant"], ["開通同事"], {"GRANT": code})
    code, c = talk.code("ACCESS")
    agree("ACCESS", 名称=c["name"] == name, 金钥=c["key"] == key, 容器的主机金钥=c["hostkey"] == g["hostkey"])
    if "主機金鑰和開通碼裡的相同" not in talk.text:
        raise Halt("跳板机没有确认连得到这个容器")
    say("  ✓ 从跳板机连得到这个容器，主机金钥相同")
    say(f"\n把下面这一行交给 {name}，只经确认过是本人的渠道。对方在 Claude 服务器上再执行一次同一条命令，问连线码时贴上就能用：\n")
    print(code + "\n", flush=True)
    if shutil.which("pbcopy") and yes("放进剪贴板？"):
        subprocess.run(["pbcopy"], input=code.encode())
    return 0


def remove(site, args):
    name = args.name
    known, users = installed(site)
    mine = next((x for x in users if x["name"] == name and x["active"]), None)
    if mine:
        lines = Talk(site["vm"], menu=["列出同事和容器"], strict=False, ask=False).text.splitlines()
        at = next((i for i, x in enumerate(lines) if x.split()[:1] == [name]), len(lines))
        end = next((i for i in range(at + 1, len(lines)) if not lines[i].startswith("      ")), len(lines))
        say("容器和里面正在执行的程序：")
        quote("\n".join(lines[at:end]))
    if mine or name in known:
        say(f"移除以后 {name} 马上连不上，容器和里面正在执行的程序会停掉。文件先留着，要不要删另外问。其他用户不受影响。")
        question = f"\n移除 {name}？"
    else:
        there = sorted({*known, *(x["name"] for x in users if x["active"])})
        say(f"跳板机的记录和 VM 里都没有 {name}。现在有：")
        quote("、".join(there) or "（没有用户）")
        question = f"\n名称没有打错？选 y，跳板机的脚本再核对授权清单和入口，记录以外还留着 {name} 的话也移除。"
    if not yes(question):
        raise Quit("没有移除，没有改任何东西")
    values = {"name": name}
    say("\n1/2 跳板机：撤销授权、关掉入口、中断连接")
    talk = Talk(site["jump"], ANSWERS["revoke"], ["移除同事"], values=values)
    gone = f"已完全移除 {name} 經過這台的權限" in talk.text
    if not gone and not any(x in talk.text for x in (f"這台沒有 {name} 的登記", "（還沒有登記任何人）")):
        raise Halt(f"跳板机没有确认 {name} 已经完全移除，VM 上的容器还没有动")
    say("  ✓ 已完全移除" if gone else f"  ✓ 跳板机上没有 {name} 的授权和入口")
    say("2/2 VM：停止并移除容器")
    if mine:
        Talk(site["vm"], ANSWERS["stop"], ["移除同事"], values=values)
        if any(x["name"] == name and x["active"] for x in site["vm"].probe()["users"]):
            raise Halt(f"VM 上 {name} 的容器还在")
    say("  ✓ 容器已经移除" if mine else "  ✓ VM 上没有这位用户的容器")
    say(f"\n{name} 已经移除。" if gone or mine else f"\n本来就没有 {name}"
        + ("。以前留下的入口或登录，照你的回答处理了。" if any(talk.given.values()) else "，什么都没有改。"))
    return 0


# ---- 自检 ----
# 角色包的脚本产生的一个同事码，名称是 test，金钥全是 0
SAMPLE_CODE = ("TPGPU1-USER-PMRGWZLZEI5CE43TNAWWKZBSGU2TCOJAIFAUCQKDGNHHUYKDGFWFURCJGFHFIRJVIFAUCQKJIFAUCQKBIFAUCQKBIFAUCQKBIF"
               "AUCQKBIFAUCQKBIFAUCQKBIFAUCQKBIFAUCQKBIFAUCIRMEJXGC3LFEI5CE5DFON2CE7I-B979323F")
SAMPLE = r'''
def ask(prompt, default=None):
    return input(f"{prompt} [{default}]：") or default
def yes(prompt, default=True):
    return (input(prompt + (" [Y/n]：" if default else " [y/N]：")) or "yn"[not default]) == "y"
def choose(title, options):
    print(title)
    return input("請選擇：")
def code_read(want, prompt="貼上同事碼："):
    return input(prompt)
def menu_loop(title, items):
    while True:
        pick = choose(title, [(k, text) for k, text, _ in items])
        if not pick:
            return
        dict((k, f) for k, _, f in items)[pick]()
def jp_site():
    print("！警告")
    print("位址", ask("這台跳板的位址", "x"), yes("執行？", False))
def register():
    print("收到", code_read("USER"))
try:
    jp_site()
    menu_loop("要做什麼？", [("1", "檢查", print), ("2", "登記同事（貼上同事碼）", register)])
except EOFError:
    open(__file__ + ".stopped", "w").close()
    raise SystemExit(3)
'''


class Local(Server):
    """自检用：不经过 SSH，直接在这台执行。"""

    def ssh(self, *more):
        return ["/bin/sh", "-c", 'eval "$1"']

    def open(self):
        return self


def selftest():
    """核对这台 Mac 的系统工具，并在本机试一次完整的连接和提问。不连接任何服务器。"""
    bad, me = 0, getpass.getuser()

    def test(name, run):
        nonlocal bad
        try:
            say(f"  ✓ {name}" + (f"：{note}" if (note := run()) else ""))
        except Skip as e:
            say(f"  - {name}：跳过，{e}")
        except (Halt, Quit, AssertionError, OSError, ValueError, subprocess.SubprocessError) as e:
            bad += 1
            explain(e if str(e) else type(e).__name__, f"  ✗ {name}：")

    class Skip(Exception):
        pass
    tmp = Path(tempfile.mkdtemp(prefix="tp-selftest-", dir="/tmp"))
    KNOWN["jump"] = hashlib.sha256(SAMPLE.encode()).hexdigest()
    servers, daemon = [], []

    def sample(server):
        folder = tmp / FOLDER / "tp-gpu-kit"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / SCRIPTS["jump"]).write_text(SAMPLE, encoding="utf-8")
        server.home, server.uid = str(tmp), 0
        return folder / (SCRIPTS["jump"] + ".stopped")

    def talk(server):
        sample(server)
        t = Talk(server, [("jp_site", "這台跳板的位址", "{claude_to}"), ("jp_site", "執行？", "y")], ["登記同事"], {"USER": SAMPLE_CODE},
                 {"claude_to": "203.0.113.10"})
        assert "位址 203.0.113.10 True" in t.text and f"收到 {SAMPLE_CODE}" in t.text, "脚本收到的回答不对"

    def tools():
        assert sys.version_info >= (3, 9), "要 Python 3.9 以上"
        r = subprocess.run([SSH, "-V"], capture_output=True, text=True)
        resolve("localhost", OPTIONS)
        return f"Python {sys.version.split()[0]}，{(r.stderr or r.stdout).strip()}"

    def codes():
        assert decode("收到：" + SAMPLE_CODE[:60].lower() + "\n " + SAMPLE_CODE[60:] + "。", "USER")[1]["name"] == "test"
        assert hide(SAMPLE_CODE) == "TPGPU1-USER-…"

    def mac():
        if sys.platform != "darwin":
            raise Skip("这台不是 Mac")
        lacking = [x for x in ("caffeinate", "pbcopy") if not shutil.which(x)]
        assert not lacking, f"没有 {'、'.join(lacking)}"

    def login():
        sshd = shutil.which("sshd", path="/usr/sbin:/usr/local/sbin:/sbin")
        if not sshd:
            raise Skip("没有 sshd")
        for name in ("host", "other", "user"):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(tmp / name)], check=True, stdin=subprocess.DEVNULL)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        (tmp / "sshd_config").write_text(
            f"Port {port}\nListenAddress 127.0.0.1\nHostKey {tmp}/host\nAuthorizedKeysFile {tmp}/user.pub\nStrictModes no\n"
            "UsePAM no\nPasswordAuthentication no\nKbdInteractiveAuthentication no\nPidFile none\n")
        with (tmp / "sshd.log").open("w") as f:
            daemon.append(subprocess.Popen([sshd, "-D", "-e", "-f", str(tmp / "sshd_config")], stdout=f, stderr=f, start_new_session=True))
        for _ in range(50):
            time.sleep(.1)
            with socket.socket() as sock:
                if daemon[0].poll() is not None or not sock.connect_ex(("127.0.0.1", port)):
                    break
        if daemon[0].poll() is not None:
            raise Skip("用自己的账号开不了临时的 sshd。" + " ".join((tmp / "sshd.log").read_text(errors="replace").split())[-160:])
        (tmp / "config").write_text(f"Host tp-selftest\n  HostName 127.0.0.1\n  Port {port}\n  User {me}\n  IdentityFile {tmp}/user\n"
                                    f"  IdentitiesOnly yes\n  UserKnownHostsFile {tmp}/known\n  HostKeyAlias tp-selftest\n")
        (tmp / "known").write_text("tp-selftest " + (tmp / "host.pub").read_text())
        try:
            servers.append(Server("jump", "tp-selftest", tmp / "a", ["-F", str(tmp / "config")]).open())
        except Halt as e:               # 临时的 sshd 有问题，不是这台的 ssh 不能用
            if "xcode-select" in e.said:
                raise Skip("经 SSH 登录这台时，python3 只是 macOS 的占位程序。装了 Command Line Tools 才试得了") from None
            if daemon[0].poll() is not None or isinstance(e, Lost) and not e.said or re.search("closed by|reset by|Broken pipe", e.said):
                raise Skip("临时的 sshd 不能用自己的账号执行。" + " ".join((tmp / "sshd.log").read_text(errors="replace").split())[-160:]) from None
            raise
        servers.append(Server("jump", "tp-selftest", tmp / "b", ["-F", str(tmp / "config")], via=servers[0]).open())
        talk(servers[1])

    def cut():
        if len(servers) < 2:
            raise Skip("要先登录得了")
        stopped = sample(servers[0])
        remote = servers[0].start(BRIDGE, f"{tmp}/{servers[0].script}", "jump")
        while "q" not in (remote.read(20)[1] or {"q": 1}):
            pass
        servers[0].close()
        for _ in range(100):
            if stopped.exists():
                break
            time.sleep(.1)
        assert remote.read(10)[1] is None and stopped.exists(), "断线以后，那一头的脚本没有停下"

    def stranger():
        if len(servers) < 2:
            raise Skip("要先登录得了")
        (tmp / "known").write_text("tp-selftest " + (tmp / "other.pub").read_text())
        try:
            Server("jump", "tp-selftest", tmp / "c", ["-F", str(tmp / "config")]).open()
        except Halt as e:
            assert "主机金钥" in str(e), str(e)
            return
        raise Halt("主机金钥不同，还是登录了")

    say("自检（不连接任何服务器）")
    try:
        test("系统工具", tools)
        test("角色包的校验值", lambda: "、".join(f"{NAMES[k]} {v[1]}" for k, v in packs().items()))
        test("代码的核对和隐藏", codes)
        test("自动回答一个脚本的提问", lambda: talk(Local("jump", "local", tmp / "local")))
        test("经 SSH 登录、共用连接、再经它登录下一台", login)
        test("提问时断线，脚本自己停下", cut)
        test("主机金钥不同时不登录", stranger)
        test("防止闲置睡眠和剪贴板", mac)
    finally:
        for server in reversed(servers):
            server.close()
        for p in daemon:
            p.terminate()
        shutil.rmtree(tmp, ignore_errors=True)
    say("\n自检没有通过，见上面。" if bad else "\n自检通过。")
    return 1 if bad else 0


# ---- 命令 ----

def arguments():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-v", "--verbose", action="store_true", help="显示每台脚本的完整原文（平时只显示警告，完整的在日志里）")
    common.add_argument("-F", dest="config", metavar="文件", help="用这个 SSH 设定文件，不用 ~/.ssh/config")
    step = argparse.ArgumentParser(add_help=False)
    step.add_argument("--step", action="store_true", help="逐步模式：每个自动回答先显示出来，按 Enter 才送出")
    p = argparse.ArgumentParser(prog="tp-admin.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True, metavar="命令")
    x = sub.add_parser("setup", parents=[common, step], help="首次安装；中途停下后再执行一次，会接着做")
    x.add_argument("--check-only", action="store_true", help="只做预检，不改任何东西")
    x.add_argument("--edit", action="store_true", help="重新填写设置")
    sub.add_parser("add", parents=[common, step], help="加用户")
    sub.add_parser("remove", parents=[common, step], help="移除用户").add_argument("name", metavar="名称")
    sub.add_parser("check", parents=[common], help="检查四台，不做修复")
    sub.add_parser("selftest", parents=[common], help="在这台 Mac 上自检，不连接任何服务器")
    return p.parse_args()


def settings(args, config):
    """读设置；setup 时没有填过、或要改，就请管理员填。"""
    s = load("settings.json")
    full = all(s.get(k) for k in SETTINGS)
    if args.command != "setup":
        if not full:
            raise Halt("还没有设置：先执行 python3 tp-admin.py setup")
        return s
    head(1, "设置")
    if full and not args.edit:
        for k, what in SETTINGS.items():
            say(f"  {pad(what, 36)}{s[k]}")
        say("  （要改的话，执行 setup --edit）")
        return s
    say(f"  存在 {CONF}，以后不再问。直接按 Enter 用 [ ] 里的值。")
    new = fill(s, config)
    if all(new[k] == s.get(k) for k in ("jump", "gpu")):
        new.update({k: s[k] for k in ("route", "installed") if k in s})
    save("settings.json", new)
    return new


def leave(sig, _):
    """终端窗口关掉了，或被要求停下：收拾好共用的连接再结束。只收拾一次，中途再来的信号不理。"""
    for x in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(x, signal.SIG_IGN)
    if sig == signal.SIGHUP:            # 画面没有了。接下来说的，日志里都有
        null = os.open(os.devnull, os.O_WRONLY)
        os.dup2(null, 1)
        os.dup2(null, 2)
    sys.exit(1)


def main():
    global VERBOSE, STEP, LOG
    args = arguments()
    if os.environ.get("CLAUDECODE"):
        sys.exit("这个工具拿得到所有服务器的管理权限，请在 Mac 自己的终端执行，不要在 Claude Code 里执行。")
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        sys.exit("请直接在终端执行，不要接管道或转存输出。完整的记录在 ~/.tp-admin/log。")
    if os.geteuid() == 0:
        sys.exit("请用自己平常的账号执行，不要用 sudo。")
    VERBOSE, STEP = args.verbose, getattr(args, "step", False)
    os.umask(0o077)
    (CONF / "log").mkdir(parents=True, exist_ok=True)
    CONF.chmod(0o700)
    lock = open(CONF / "lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("另一个 tp-admin.py 正在执行，等它结束再来。")
    for old in sorted((CONF / "log").glob("*.log"))[:-29]:
        old.unlink()
    LOG = open(CONF / "log" / (time.strftime("%Y%m%d-%H%M%S-") + args.command + ".log"), "a", encoding="utf-8")
    log(f"tp-admin.py {args.command}，{MASTER}")
    signal.signal(signal.SIGINT, signal.default_int_handler)        # 启动它的程序可能把 Ctrl-C 关掉了
    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, leave)
    if Path("/usr/bin/caffeinate").exists():
        subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())], stdin=subprocess.DEVNULL, start_new_session=True)
    config = ["-F", os.path.abspath(os.path.expanduser(args.config))] if args.config else []
    try:
        if args.command == "selftest":
            return selftest()
        packs()                         # 校验值不对时，不连接任何服务器
        s = settings(args, config)
        sweep()
        site = Site(s, config)
        try:
            return {"setup": setup, "add": add, "remove": remove, "check": check}[args.command](site, args)
        finally:
            site.close()
    except Halt as e:
        explain(e, "\n✗ ")
        say("  处理好以后，再执行一次同一条命令。")
        code = 1
    except Quit as e:
        say(f"\n{e}。要接着做，再执行一次同一条命令。")
        code = 3
    except (KeyboardInterrupt, EOFError):
        say("\n已经停下。要接着做，再执行一次同一条命令。")
        code = 130
    except Exception as e:              # 没有料到的：完整的写进记录
        log(traceback.format_exc())
        explain(Halt("工具自己出错了，或服务器送来的内容不对。服务器上做过的都保存了，可以再执行一次，或照手册手工接着做。",
                     f"{type(e).__name__}：{clean(str(e))[:200]}"), "\n✗ ")
        code = 1
    print(f"  完整的记录：{LOG.name}", flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
