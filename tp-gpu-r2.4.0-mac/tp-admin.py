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
import functools
import getopt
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
OFFSET = 24000                          # 直连接上以后，跳板机本机的这个端口加上容器的端口（2222 起），通到那个容器
LOOP = "127.0.0.1"                      # 经直连登录的，GPU 服务器看到的来源是它自己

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
    "rekey": [("vm_add", "換成這把新的", "y")],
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
    ("vm_add", "換成這把新的", "选 y 以后，原来那把金钥马上不能用：从旧的 Claude 服务器再也登录不了，已经开着的连接也会断开，开着的终端和"
                               "正在执行的 tp run 跟着停。文件和 tp bg 的任务不受影响。先和本人约好时间，并核对新的指纹。"),
    ("vm_add", "恢復這個容器", "以前移除过这位用户，文件还留着。确认是同一个人，才接回原来的文件。"),
    ("jp_register", "換成這把新的", "同一个人换金钥时才选 y，先和本人核对指纹。旧的金钥马上失效，正在用的连接会中断。"),
    ("relay_register", "", "跳板机上原来的登记和这次的不同。先确认是同一个人。"),
    ("vm_remove", "停止並移除", "VM 的记录里有他的容器，Docker 里却没有看到，可能是开通到一半停下的。先登录 VM 查明；确定不要了才选 y。"),
    ("vm_remove", "也刪除", "删掉就救不回来。不确定就选 n：文件留在 VM 里，以后要删就登录 VM，手工删掉上面写的那个文件夹。"),
    ("leftovers", "", "这是以前留下的、没有分给任何用户的入口或登录。选 n 的话，就不能确认都撤销干净了：移除用户会停在这里，不动容器。"),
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
    """登录不了那台、连接断了，或这次看不清楚：等一下也许就好了。given：断线以前，管理员对脚本是非题的回答（见 Talk）。
    lost：断线以前，那台没有执行成功的。"""
    given, lost = {}, ()


class Bare(Halt):
    """那台上没有角色包：还没有装过，或文件夹被删掉了。"""


class Quit(Exception):
    """管理员选择先停下。"""


# ---- 画面和日志 ----
VERBOSE = STEP = False
LOG = None
UNSURE = []                             # 途中没有执行成功、又照样往下做的，见 unsure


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


def unsure(why, lost):
    """服务器上没有执行成功的，说出来。后来都做完了，结束码也不是 0（见 main）。"""
    if lost:
        UNSURE.append(why)
        explain(Halt(why, "\n".join(lost)), "  ！")


def head(n, text):
    say(f"\n{n}/11 {text}")


def number(v):
    """服务器送来的整数。很长的一串，这台 Mac 的 Python 可能要算好几个小时，中途也停不下来。"""
    if len(str(v)) > 20:
        raise ValueError("数字太长")
    return int(v)


read_json = functools.partial(json.loads, parse_int=number, parse_float=number, parse_constant=number)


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
            return code, dict(read_json(data).items())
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
# 都由下面的 LOADER 收下、核对、在内存里执行，不在服务器上留下文件。双方一行一行地传 JSON；服务器送来的事件前面有这次才产生的记号，
# 不会和其他文字混在一起。环境变量 TP_SETUP_TEST 只给自动测试用（和角色包里的脚本相同），以 root 执行时不看。
# SSH 命令里只有这一小段（python3 -I -B -c），程序和它的参数由标准输入送来：整个程序放在命令里的话，在 macOS 上经共用的连接执行，
# 有的长度会失败（跳板机的预检 8092 字节，ssh 马上以 255 结束；更长的反而可以）。
# 它起动时 sudo 已经问完密码，才说可以送了；只读讲好的那么多字节，一个都不多读，后面的留给程序自己。少了、SHA-256 不对，就不执行。
# 五分钟还没有收完（Mac 睡眠了、断线了）就自己结束。
LOADER = r'''
import hashlib, json, os, signal, sys
nonce, size, digest = sys.argv[1:4]
print("\x1e" + nonce + json.dumps({"load": 1}), flush=True)
signal.alarm(300)
data = b""
while len(data) < int(size):
    part = os.read(0, int(size) - len(data))
    if not part:
        sys.exit("程序没有收完整，没有执行")
    data += part
signal.alarm(0)
if hashlib.sha256(data).hexdigest() != digest:
    sys.exit("收到的程序核对不符，没有执行")
data = json.loads(data)
sys.argv = ["-c", nonce, *data["args"]]
exec(compile(data["program"], "<string>", "exec"), {"__name__": "__main__", "__builtins__": __builtins__})
'''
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
def run(*cmd, most=40, **more):
    """(输出, 没有执行成功的话：是哪一条命令、为什么)。"""
    try:
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=most, **more)
    except subprocess.TimeoutExpired:
        return "", f"{' '.join(cmd)}（{most} 秒没有做完）"
    except OSError as e:
        return "", f"{' '.join(cmd)}（{'没有这个命令' if isinstance(e, FileNotFoundError) else e}）"
    said = "".join("，" + x for x in (r.stderr.strip() or r.stdout.strip()).splitlines()[-1:])
    return r.stdout, f"{' '.join(cmd)}（结束码 {r.returncode}{said}）" if r.returncode else ""
def out(*cmd):
    return run(*cmd)[0]
def scan(host, port):
    return sorted({" ".join(x.split()[1:3]) for x in out("ssh-keyscan", "-T", "10", "-p", str(port), host).splitlines()
                   if x[:1] != "#" and len(x.split()) > 2})
'''

# 那台的 tp-gpu-kit 和这台 Mac 核对过的角色包是不是一模一样：want 是 {文件: SHA-256}。每个文件只读一次，读到的内容放进 read
SAME = r'''
import grp, hashlib, os, pwd
from pathlib import Path
def differs(base, want, read=None):
    """第一个不同的地方；完全相同时是空的。"""
    kit = Path(base) / "tp-gpu-kit"
    have = {p.relative_to(base).as_posix(): p for p in (kit, *kit.rglob("*")) if p.is_symlink() or not p.is_dir()}
    for n in sorted(set(have) ^ set(want)):
        return f"{n}（{'多了' if n in have else '少了'}）"
    for n, p in sorted(have.items()):
        data = None if p.is_symlink() or not p.is_file() else p.read_bytes()
        if data is None or hashlib.sha256(data).hexdigest() != want[n]:
            return f"{n}（内容不同）"
        if read is not None:
            read[n] = data
    return ""
def shared(base):
    """别的账号也能改的第一个地方：核对过以后，还可能在执行以前换掉。自己的群组不算：Ubuntu 里和账号同名、没有别人的那一个。"""
    me = int(os.environ.get("SUDO_UID") or os.getuid())
    def others(gid):
        try:
            group, name = grp.getgrgid(gid), pwd.getpwuid(me).pw_name
            return group.gr_name != name or bool(set(group.gr_mem) - {name})
        except KeyError:
            return True
    kit = Path(base) / "tp-gpu-kit"
    for p in (Path(base), kit, *kit.rglob("*")):
        f = p.lstat()
        if f.st_uid not in (0, me) or f.st_mode & 0o002 or f.st_mode & 0o020 and others(f.st_gid):
            return p.name
    return ""
'''

# 登录以后先看：UID、家目录真正在哪里（它可能是链接，指到另一个磁盘）、从哪个 IP 连来、这台的 SSH 主机金钥
HELLO = TELL + r'''
import glob
link = (os.environ.get("SSH_CONNECTION") or "").split()
keys = scan(link[2], link[3]) if len(link) == 4 else []
keys = keys or [" ".join(text(p).split()[:2]) for p in glob.glob("/etc/ssh/ssh_host_*_key.pub")]
tell(uid=os.getuid(), home=os.path.realpath(os.environ.get("HOME", "")), seen=link[0] if link else "", keys=keys)
'''

# 读那台的一份 JSON 记录。不见了、是空的、读不到、格式不对，都不能当成里面什么都没有：各是什么原因，要说得出来
LOAD = r'''
unread = {}                             # {哪一个没有读到: 原因}
def load(path, must=False):
    """平常可以没有的，没有就是空的；有，却不能用的，停在这里。must：装好以后一定有的，没有也算。原因都放进 unread，由 Mac 判断。"""
    try:
        with open(P(path), encoding="utf-8") as f:
            said = f.read()
        if said.strip():
            data = {**json.loads(said)}
            done = data.get("done", [])                             # 进度记录里做完了的步骤
            if not (isinstance(done, list) and all(isinstance(x, str) for x in done)):
                raise TypeError("done 不是步骤的清单")
            return data
        why = "是空的"
    except FileNotFoundError:
        if not must:
            return {}
        why = "没有这个文件"
    except OSError as e:
        why = f"读不到：{e.strerror}"
    except (ValueError, TypeError, RecursionError) as e:
        why = f"格式不对，不是一份完整的记录：{e}"
    if not must:
        sys.exit(f"{path}（{why}）")
    unread[path] = why
    return {}
def listed(path):
    """这份记录里登记的用户；没有读到，或里面不是用户的清单，是 None。"""
    users = load(path, must=True).get("users")
    return users if isinstance(users, list) and all(isinstance(x, dict) for x in users) else None
'''

# 记着做完了的步骤，它写下的这几项也要在记录里：脚本和这个工具都要用。没有的话，脚本把做完的步骤退回去（也写进记录），或做到一半出错。
# 规则只有这一份：Mac 上预检、检查的最后汇总用它（见 gap），那台执行脚本以前再用它看一次（见 BRIDGE），两边才不会一个说好、一个说不好
HOLDS = r'''
def hollow(role, record):
    """这份进度记录记着做完了、里面却没有的是什么。没有这种情形是空的。"""
    done, direct = record.get("done", []), record.get("direct")
    steps = {"jump": {"claude": "claude", "relay": "tunnel"}, "claude": {"site": "site"}}.get(role, {})
    lacks = [f" {x} 这一项" if role == "jump" else "设定码" for step, x in steps.items() if step in done and not record.get(x)]
    if role == "jump" and "relay" in done and not record.get("switch"):             # 两条路线至少有一条
        direct = direct if isinstance(direct, dict) else {}
        more = "users", "admin", "first", "last"                                    # 八项是一次写下的：这四项只剩一部分的，也是坏了
        want = "from", "jump", "port", "hostkey", *(more if any(direct.get(x) for x in more) else ())
        lacks += [f" direct 的 {x}" for x in want if not direct.get(x)] if direct else [" direct 这一项"]
    return f"记着做完了，里面却没有{lacks[0]}" if lacks else ""
'''
exec(HOLDS)

# 用 sudo 只读查看：系统、磁盘、机器标识（加盐）、设定脚本的进度、不应该变的东西。不改任何东西。
# 中间接着这一台自己要看的（LOOK）：只送和它有关的，别台的事不送给它
PROBE = TELL + SAME + LOAD + r'''
import glob, shutil
role, home, folder, salt, want, runs, beside, whole = sys.argv[2:10]
base = os.path.join(home, folder)
def digest(data):
    return hashlib.sha256(data).hexdigest()
def untidy():
    """角色包的内容相同、都是登录的账号自己的，但是和刚传送好的不一样的地方。不是自己的动不了，就不列。"""
    me, kit, at, out = int(os.environ.get("SUDO_UID") or os.getuid()), Path(base) / "tp-gpu-kit", Path(base) / beside, []
    have, can = {p: p.lstat() for p in [*([Path(base)] if folder else []), kit, *kit.rglob("*")]}, json.loads(runs)
    if any(f.st_uid != me for f in have.values()):
        return []
    if any(f.st_mode & 0o022 or p.is_file() and f.st_mode & 0o700 != (0o700 if p.relative_to(base).as_posix() in can else 0o600)
           for p, f in have.items()):
        out.append("权限")
    if folder and (at.is_symlink() or not at.is_file() or at.stat().st_uid != me or at.stat().st_mode & 0o722 != 0o600
                   or digest(at.read_bytes()) != whole):
        out.append("旁边的 ZIP")
    return out
osr = dict(x.split("=", 1) for x in text("/etc/os-release").splitlines() if "=" in x)
machine = text("/etc/machine-id").strip()
# 不应该变的东西：{种类: {哪一个: 这一次启动的记号（没有就是空的）}}；没有读到的另外说，不能当成「没有」
kept, more = {}, {}
def keep(kind, *cmd, name=None):
    said, why = run(*cmd)
    if why:
        unread[kind] = why
    else:
        kept[kind] = {name(x) if name else x.strip(): x.strip() if name else "" for x in said.splitlines() if x.strip()}
# 设定脚本的进度记录。这一台自己的只读这一次，后面都用它；别的角色的，有就不对，不管里面是什么（脚本也这样看）
own = f"/var/lib/tp-gpu-setup/{role}.json"
state = {k: {} for k in ("jump", "claude", "gpu", "vm", "switch") if k != role and os.path.exists(P(f"/var/lib/tp-gpu-setup/{k}.json"))}
mine = load(own, must=True)
if own not in unread:
    state[role] = mine
elif unread[own].startswith("格式不对"):        # 被改坏了：不往下看
    sys.exit(f"{own}（{unread[own]}）")
@LOOK@
pack = differs(base, json.loads(want)) if os.path.lexists(os.path.join(base, "tp-gpu-kit")) else None     # None：没有
loose = shared(base) if pack == "" else ""
boot = text("/proc/sys/kernel/random/boot_id").strip()
if boot:
    kept["开机"] = {"": boot}
tell(root=os.geteuid() == 0, os=[osr.get(k, "").strip('"') for k in ("ID", "VERSION_ID", "PRETTY_NAME")],
     python=list(sys.version_info[:2]), systemd=os.path.isdir("/run/systemd/system"), free=shutil.disk_usage(home).free,
     id=machine and digest((salt + machine).encode()),
     pack=pack, loose=loose, untidy=untidy() if pack == "" and not loose else [],
     state=state, kept=kept, unread=unread, **more)
'''
LOOK = {"claude": r'''
more["files"] = {os.path.basename(p): digest(open(p, "rb").read()) for p in glob.glob(P("/opt/tp-gpu/") + "*") if os.path.isfile(p)}
''', "gpu": r'''
# 接到哪一台跳板机：背景刚换好、脚本还没有记下的，或它记下的（和脚本里的 direct_jump 相同）。没有读到它记下的，就看不出来
direct, last = mine.get("direct") or {}, load("/etc/tp-direct/last.json")
more["link"] = mine and (last.get("result") == "new" and last.get("id") != direct.get("seen") and last.get("jump") or direct.get("jump")) or {}
change = load("/etc/tp-direct/request/change.json") or load("/etc/tp-direct/change.json")
more["change"] = [change.get("new"), change.get("phase")]
more["undone"] = [last.get("id"), *(last.get("log") or [])] if last.get("result") in ("same", "back") else []   # 上一次没有换成的话：哪一次，经过
said, unread["boot"] = run("systemctl", "is-enabled", "tp-direct@users.service", "tp-direct@admin.service")     # 没有回答时才看原因
more["boot"] = said.split()
said, unread["guard"] = run("systemctl", "is-active", "tp-vm-guard.timer")
more["guard"] = said.strip()
def kind(p):                            # 一个网络接口的资料：读不到的，当成可能是 WireGuard；刚刚不见了的不算
    return text(p) or os.path.exists(P(p)) and "DEVTYPE=wireguard" or ""
if shutil.which("wg") or any("DEVTYPE=wireguard" in kind(p[len(P("")):]) for p in glob.glob(P("/sys/class/net/*/uevent"))):
    keep("WireGuard", "wg", "show", "all", "allowed-ips")
else:                                   # 从头就不使用 Switch 的，没有 WireGuard
    kept["WireGuard"] = {}
keep("路由", "ip", "-4", "route", "show")
if "路由" in kept:                       # linkdown：那个接口现在没有接上别的机器（例如 VM 都关着），不是路由变了
    kept["路由"] = {x.replace(" linkdown", ""): "" for x in kept["路由"]}
keep("VM", "virsh", "-c", "qemu:///system", "list", "--all", "--name")
''', "vm": r'''
# 设定过的 VM 一定有这个文件，没有用户也一样。没有读到，或里面没有用户的清单，是不知道（None），不能当成没有用户
users = listed("/srv/tp-gpu/users.json")
more["users"] = None if users is None else [
    {k: u.get(k) for k in ("name", "n", "key", "tunnel", "port", "hostkey", "provisioning", "active")} for u in users]
said, unread["容器"] = run("docker", "ps", "-a", "--format", "{{.Names}}")     # 停着的也要知道：登记里没有的话，登记就不是现在用的那一份
if not unread["容器"]:
    more["containers"] = said.split()
    keep("容器", "docker", "ps", "--format", "{{.Names}}")
if kept.get("容器"):
    keep("容器", "docker", "inspect", "--format", "{{.Name}} {{.Id}} {{.State.StartedAt}}", *kept.pop("容器"),
         name=lambda x: x.split()[0].lstrip("/"))
'''}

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
said, why = run("ss", "-Htn", "state", "established")
peers = [x.split()[-1].rsplit(":", 1)[0].strip("[]") for x in said.splitlines() if x.strip()]
tell(peers=collections.Counter(p[7:] if p.startswith("::ffff:") else p for p in peers), error=why)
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
found, before = {}, {}
for kind in sys.argv[2:]:
    end = time.monotonic() + 40
    found[kind] = login(kind, end)
    if found[kind] and time.monotonic() < end - 30 and not re.search("denied|verification failed|authentication failures", "\n".join(found[kind])):
        before[kind] = found[kind]
        time.sleep(3)
        found[kind] = login(kind, end)
tell(found=found, before=before)
'''

# 在跳板机上：沿着直连连到这个端口，收到的主机金钥
SCAN = TELL + "tell(keys=scan(sys.argv[2], sys.argv[3]))\n"

# 在跳板机上：从这些 IP 登录转送账号时，sshd 实际生效的允许和禁止名单
LIMITS = TELL + r'''
import shutil
sshd = shutil.which("sshd") or "/usr/sbin/sshd"
said = [run(sshd, "-T", "-C", "user=tp-relay,host=tp-check,addr=" + ip) for ip in sys.argv[2:]]
tell(limits=[[x for x in lines.splitlines() if x.startswith(("allowusers ", "allowgroups ", "denyusers ", "denygroups "))] for lines, _ in said],
     error=next((why for _, why in said if why), ""))
'''

# 在 VM 里：一位用户的容器在不在、有没有在执行、里面有哪些程序（init 和 sshd 不算）。有一条命令没有执行成功就是不知道，不能当成没有
TASKS = TELL + r'''
import re
svc = sys.argv[2]
def docker(*cmd):
    said, why = run("docker", *cmd)
    if why:
        tell(error=why)
        sys.exit()
    return said.splitlines()
one = ("--filter", f"name=^/{svc}$", "--format", "{{.Names}}")
there, on = svc in docker("ps", "-a", *one), svc in docker("ps", *one)
rows = [x.split(None, 2) for x in docker("top", svc, "-eo", "pid,etime,args")[1:]] if on else []
tell(there=there, on=on, programs=[x[1:] for x in rows if len(x) == 3 and not re.match(r"(\S*/)?(docker-init|tini|sshd:?)(\s|$)", x[2])])
'''

# 在 VM 里：一位用户的容器现在开着哪些 SSH 连接，各是用哪一把金钥登录的；要断开的就断开。sshd 只在登录时看金钥，已经开着的（包括
# ControlMaster 的共用连接）不会自己断，还能一直开新的终端、执行程序。
# 哪些程序属于一条连接，看谁拿着它的 socket，不看程序叫什么；用的是哪一把，看容器的 sshd 登录时记下的指纹。容器、文件、tp bg 的
# 任务（没有拿着连接）和其他用户都不动。act：look 只看；old 断开用别的金钥登录的；unsure 连看不出来的也断开。line：他的金钥清单
# （authorized_keys）应该是哪一行
# old 后面可以接着写哪几条（见 tag）也要断开：看过一次以后，记录可能轮换掉，那时看得出来的，现在就看不出来了。写着 ? 的，现在看得出是
# 用这一把金钥登录的就留着。这里只知道这一次看到的：以前看得出来过的，不会再送来（见 add 的 fine）
CLOSE = TELL + r'''
import base64, datetime, hashlib, ipaddress, re, signal, time
n, act, line = sys.argv[2:5]
act, *named = act.split()
svc, tick, sure = f"tp-gpu-user{n}", os.sysconf("SC_CLK_TCK"), set()
GONE = FileNotFoundError, ProcessLookupError        # 刚好结束了的程序
def proc(pid, name):
    with open(f"/proc/{pid}/{name}", errors="replace") as f:
        return f.read()
def since(pid):
    """开机以后过了几秒，这个程序才起动。"""
    return int(proc(pid, "stat").rpartition(")")[2].split()[19]) / tick
def end_of(hexed):
    ip, port = hexed.split(":")
    ip = ipaddress.ip_address(b"".join(bytes.fromhex(ip[i:i + 8])[::-1] for i in range(0, len(ip), 8)))
    return str(getattr(ip, "ipv4_mapped", None) or ip), int(port, 16)
def links():
    """连到这个容器的 sshd 的每一条连接：{(对方的 IP, 端口, socket 的编号): {拿着它的 PID: 什么时候起动的}}。"""
    said, why = run("docker", "top", svc, "-eo", "pid,comm")
    if why:
        raise OSError(why)
    born, holds, sshd, rows = {}, {}, [], []
    for x in said.splitlines()[1:]:
        pid, name = (x.split(None, 1) + [""])[:2]
        try:
            born[int(pid)] = since(pid)
            for fd in os.listdir(f"/proc/{pid}/fd"):
                try:
                    holds.setdefault(os.readlink(f"/proc/{pid}/fd/{fd}"), set()).add(int(pid))
                except GONE:
                    pass
            rows = rows or [y.split() for x in ("net/tcp", "net/tcp6") if os.path.exists(f"/proc/{pid}/{x}") for y in proc(pid, x).splitlines()[1:]]
        except GONE:
            continue
        sshd += [int(pid)] * (name.strip() == "sshd")
    rows = [(end_of(x[1])[1], end_of(x[2]), x[3] == "0A", f"socket:[{x[9]}]") for x in rows]
    # 在等连线的那一个 sshd 容器启动时就有，是最早的；用户自己也可以另外执行一个
    first = min((p for _, _, waits, s in rows if waits for p in holds.get(s, ()) if p in sshd), key=born.get, default=None)
    if first is None:
        raise OSError(f"{svc} 里没有看到在等连线的 sshd")
    ports = {port for port, _, waits, s in rows if waits and first in holds.get(s, ())}
    found = {(*peer, s): {p: born[p] for p in holds.get(s, ()) if p != first} for port, peer, waits, s in rows if port in ports and not waits}
    return {k: v for k, v in found.items() if v}
def logins():
    """容器的 sshd 记下的登录：({(对方的 IP, 端口): [(什么时候, 金钥的指纹)]}, 记录从什么时候开始, 没有读到的原因)。

    容器里的程序也写得进这份记录。每一行开头的时间是 Docker 加的，所以只认真正的换行（\\r 不算，text=True 会算）。"""
    cmd, found = ["docker", "logs", "--timestamps", svc], {}
    try:
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {}, 0, f"{' '.join(cmd)}（{e if isinstance(e, OSError) else '60 秒没有做完'}）"
    said = r.stdout.decode(errors="replace")
    if r.returncode:
        return {}, 0, f"{' '.join(cmd)}（结束码 {r.returncode}，{(said.strip().splitlines() or [''])[-1][:200]}）"
    at = r"^([\d-]{10}T[\d:]{8})\S*(Z|[+-]\d\d:\d\d) "              # 旧版的 Docker 写的是那台的时区
    first, when = re.search(at, said, re.M), lambda x: datetime.datetime.fromisoformat(x[1] + x[2].replace("Z", "+00:00")).timestamp()
    for x in re.finditer(at + r"Accepted \S+ for \S+ from (\S+) port (\d{1,5}) ssh2: \S+ (SHA256:\S+)\s*$", said, re.M):
        found.setdefault((x[3], int(x[4])), []).append((when(x), x[5]))
    return found, when(first) if first else 0, ""
def judge(have):
    """({用别的金钥登录的}, {看不出来的}, 看不出来的原因)。不能确定的一律算看不出来，不猜。"""
    good = "SHA256:" + base64.b64encode(hashlib.sha256(base64.b64decode(line.split()[1])).digest()).decode().rstrip("=")
    written, now, old, unsure = float("inf"), time.time(), set(), set()
    try:
        with open(P(f"/srv/tp-gpu/user{n}/keys/authorized_keys"), "rb") as f:
            if f.read() == (line + "\n").encode():
                written = os.fstat(f.fileno()).st_mtime
    except OSError:                     # 清单不见了、被改过的，VM 的脚本会重新写好。是什么时候换的金钥就看不出来了
        pass
    booted = now - time.clock_gettime(time.CLOCK_BOOTTIME)              # 先算好：下面读记录可能要好几秒
    said, first, why = logins() if have else ({}, 0, "")
    for k, v in have.items():
        t = booted + min(v.values())                                    # 这条连接是什么时候开始的
        mine = [key for when, key in said.get(k[:2], ()) if t - 3 <= when <= t + 40]        # 同一个来源端口，以前的连接也可能用过；登录最多 30 秒
        if any(key != good for key in mine):
            old.add(k)
        # 清单写好以后才连来的，用的一定是里面的金钥。写好以前就连来的，记录说是里面的金钥也不算：容器里的程序写得进那份记录
        # （.05：两个时间都只准到百分之一秒左右）。
        # 没有它的登录记录时，要说得出为什么（刚连来，还没有登录好；或比留着的记录还早），否则就是时钟调过，时间不能算数。多留两秒，因为清单要写完才换上去
        elif not (t > written - .05 if mine else t > written + 2 and not why and (now - t < 40 or t < first and k[:2] not in said)):
            unsure.add(k)
        elif mine or now - t >= 40:     # 刚连来、还没有登录记录的不算确定：下次再看，应该有了
            sure.add(k)
    return old, unsure, why or ("authorized_keys 不见了或被改过，看不出是什么时候换的金钥" if written == float("inf") else
                                "它们在现在的金钥清单写好以前就连来了，或容器的记录里没有它们的登录、时间对不上")
def tag(k):
    """哪一条连接：对方的 IP、端口和 socket 的编号都相同，才是同一条。"""
    return f"{k[0]}/{k[1]}/{k[2][8:-1]}"
def stop(pid, born, how):
    try:
        fd = os.pidfd_open(pid)
        try:
            if since(pid) == born:          # 还是刚才看到的那一个：PID 会再给别的程序用
                signal.pidfd_send_signal(fd, how)
        finally:
            os.close(fd)
    except GONE:
        pass
try:
    have = links()
    old, unsure, why = judge(have)
    kinds = {tag(k): "old" if k in old else "unsure" if k in unsure else "sure" if k in sure else "new" for k in have}
    want = {"look": set(), "unsure": old | unsure}.get(act, old | {k for k in have if tag(k) in named or k in unsure and tag(k) + "?" in named})
    began, left = time.monotonic(), want
    while left and time.monotonic() < began + 15:
        for pid, born in {x for k in left for x in have[k].items()}:
            stop(pid, born, signal.SIGKILL if time.monotonic() > began + 5 else signal.SIGTERM)
        time.sleep(.3)
        have = links()
        left = want & set(have)
    tell(old=len(old), unsure=len(unsure), left=len(left), cut=[tag(k) for k in want - left], links=kinds, why=why if unsure else "")
except (OSError, ValueError, IndexError) as e:
    tell(error=str(e))
'''

# 收下角色包，核对后解开。已经有相同的就不动；VM 上旧的那一份改名保留，其他三台已经有不同内容时停下。
# 权限和 distribute.py 要的相同（ZIP 里能执行的是 0700，其他是 0600），两个工具才能随时换着用
PUT = TELL + SAME + r'''
import base64, io, tempfile, time, zipfile
home, folder, name, digest = Path(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5]
os.umask(0o077)
base = home / folder
kit = base / "tp-gpu-kit"
def put(blob):
    if hashlib.sha256(blob).hexdigest() != digest:
        return dict(error="收到的内容不完整")
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        files = {i.filename: z.read(i) for i in z.infolist()}
        modes = {i.filename: 0o700 if i.external_attr >> 16 & 0o111 else 0o600 for i in z.infolist()}
    if any(not n.startswith("tp-gpu-kit/") or set(n.split("/")) & {"", ".", ".."} for n in files):
        return dict(error="角色包里的文件名不对")
    def wrong():
        """现有的这一份哪里不对。"""
        bad = differs(base, {n: hashlib.sha256(x).hexdigest() for n, x in files.items()})
        if bad:
            return bad
        for p in ([base] if folder else []) + [kit, *kit.rglob("*")]:       # 内容相同：是自己的就把权限改对，不是的不能让别的账号也能改
            f = p.lstat()
            if f.st_uid == os.getuid():
                p.chmod(modes.get(p.relative_to(base).as_posix(), 0o700))
            elif f.st_uid or f.st_mode & 0o022:
                return f"{p.relative_to(home)}（内容相同，但是别的账号也能改）"
        beside, me = base / name, os.getuid()
        if folder and base.stat().st_uid == me:         # distribute.py 也要看到收下的这个 ZIP
            if beside.is_symlink() or not beside.is_file() or beside.stat().st_uid != me or beside.read_bytes() != blob:
                beside.unlink(missing_ok=True)
                beside.write_bytes(blob)
            beside.chmod(0o600)
    old = ""
    if os.path.lexists(kit):
        bad = wrong()
        if not bad:
            return dict(done="same")
        if folder:
            return dict(error=f"{kit} 已经有了，和这一版的角色包不同：{bad}。没有覆盖。先查明是谁放的，再把它改名")
        old = "tp-gpu-kit.old-" + time.strftime("%Y%m%d-%H%M%S")
    with tempfile.TemporaryDirectory(dir=home, prefix=".tp-delivery-") as tmp:
        for n, data in files.items():
            p = Path(tmp) / n
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        if folder:
            base.mkdir(exist_ok=True)
        if old:                         # 放进它自己的文件夹：完整的旧设定包放在同一层的话，角色包的脚本每次都会警告
            (home / old).mkdir()
            try:
                kit.rename(home / old / "tp-gpu-kit")
            except PermissionError:     # 是 root 的，只能在原地改名
                (home / old).rmdir()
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
# 先核对整个角色包和这台 Mac 上核对过的 ZIP 相同，有一个文件不同就什么都不执行；执行的就是核对时读进来的那一份，不再从磁盘读一次。
# 脚本接着执行的检查程序和防火墙脚本，有的在角色包里，有的装在那台（places，见 PLACES）：每一次都先和核对过的比对，不同就不执行；
# 脚本启动、停止的服务要执行它们的，也一样。那台的定时器每分钟自己执行的，不经过这里。
# 上半部只转送画面：SSH 断了它照样读完，所以做到一半的步骤不会被中断；下一个提问读不到答案，脚本就自己保存进度停下。
# 第一行是给人看的，也留在 SSH 命令里（见 Remote）：在服务器上查谁在执行设定脚本时，看到的就是这一行（要够长，后面的程序才不会一起显示出来）。
BRIDGE = r'''# tp-gpu setup, run by the administrator with tp-admin.py on a Mac. It answers the questions of the script over SSH.
import json, os, re, subprocess, sys, time, types
''' + SAME + LOAD + HOLDS + r'''
nonce, want, places, logins, script = sys.argv[1:6]
logins, *steps = logins.split()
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
kit, read = os.path.dirname(script), {}
if not os.path.lexists(kit):
    tell(missing=script)
    sys.exit(2)
bad = differs(os.path.dirname(kit), json.loads(want), read)
if bad:
    tell(differs=bad)
    sys.exit(2)
bad = shared(os.path.dirname(kit))
if bad:
    tell(loose=bad)
    sys.exit(2)
real, test = subprocess.run, "" if os.getuid() == 0 else os.environ.get("TP_SETUP_TEST") or ""
def P(path):
    return test + path
own = f"/var/lib/tp-gpu-setup/{sys.argv[6]}.json"
mine = load(own, must=True)
done = [*mine.get("done", []), *(x for x in steps if x.startswith("/") and listed(x) is not None)]      # 写着路径的：登记用户的那一份也要读得到
lacks = hollow(sys.argv[6], mine)
if lacks:
    done, unread[own] = [], lacks
# 装好过的（有 steps），这几步都要记着做完了。少了的话不执行脚本：它会接着装、从头装起（先写一份新的记录），或一开始就出错。
# 还没有装完的没有 steps，照常执行，由它接着装；记录里缺了东西的（lacks），是后来坏的，都不执行
if lacks or set(steps) - set(done):
    # 只送有没有，不送内容：Mac 判断只看这个（见 gap、by_switch）。里面别的内容也坏了时，才不会连原因都看不懂
    seen = {k: {x: bool(y) for x, y in v.items()} if isinstance(v, dict) else bool(v) for k, v in mine.items()}
    seen.update(done=[x for x in steps if x in done], route=str(mine.get("route") or "")[:20])
    tell(record={"state": {sys.argv[6]: seen}, "unread": unread})
    sys.exit(2)
places = {kit + "/": "", **{test + place: name for place, name in json.loads(places).items()}}
def programs(words):
    """这条命令要执行的，有哪些是角色包里的程序：[(在哪里, 角色包里的名称)]。启动、停止服务的话，是照角色包里的单元，服务那时要执行的那几个。"""
    if words[0] == "systemctl":
        units = [data.decode() for n, data in read.items() for x in words[2:] if n.endswith("/systemd/" + re.sub("@.*[.]", "@.", x))]
        act = {"enable": "start", "disable": "stop"}.get(words[1]) if "--now" in words else words[1]
        lines = {"start": "Exec", "restart": "Exec", "stop": "ExecStop"}.get(act)
        found = [test + x for x in re.findall(rf"^{lines}\S+ (?:-\S+ )*(/\S+)", "\n".join(units), re.M)] if lines else []
    else:
        found = [next((x for x in words[1:] if x[:1] != "-"), "") if os.path.basename(words[0]) in ("sh", "bash", "python3") else words[0]]
    return [(x, name + x[len(place):]) for x in found for place, name in places.items() if x.startswith(place)]
def wrong(path, name):
    """这个程序和核对过的不是同一份的话，是怎样不同。"""
    try:
        with open(path, "rb") as f:
            return "" if f.read() == read.get("tp-gpu-kit/" + name) and not os.path.islink(path) else "和这一版不同"
    except OSError as e:
        return "不见了" if isinstance(e, FileNotFoundError) else str(e.strerror)
refused = []
def start(cmd, *more, **kw):
    """脚本执行的命令都经过这里，开始和结束都告诉 Mac：脚本自己不一定看结束码，被系统强制结束的程序也不会说；一直没有做完的，才知道是哪一个。"""
    words = [str(x) for x in cmd]
    shown, uses = " ".join(words)[:500], programs(words)
    for path, name in uses:
        why = wrong(path, name)
        if why:
            refused.append((path, name))
            tell(runs=name, cmd=shown, why=os.path.basename(path) + " " + why)
            return subprocess.CompletedProcess(cmd, 126, "", "")
    tell(runs=uses[0][1] if uses and words[0] != "systemctl" else "", cmd=shown, why="")
    if words[0] == "ss":                        # 它会列出程序的名称，系统只留前 15 个字节，中文可能断在一个字的中间
        kw.setdefault("errors", "replace")
    try:
        r = real(cmd, *more, **kw)
    except Exception as e:
        tell(rc=None, said=f"{e.timeout} 秒没有做完" if isinstance(e, subprocess.TimeoutExpired) else
             f"没有 {e.filename}" if isinstance(e, FileNotFoundError) else "回答里有读不懂的字" if isinstance(e, UnicodeError) else str(e))
        raise
    said = [x for x in (r.stderr, r.stdout) if isinstance(x, str) and x.strip()]
    tell(rc=r.returncode if r.returncode >= 0 else 128 - r.returncode, said=said[0].strip().splitlines()[-1][:300] if said else "")
    return r
subprocess.run = start
def unknown():
    """跳板机上开着的用户登录里，不知道是用哪一把金钥登录的：日志里已经没有登录时的记录，授权清单后来又改过。脚本查得到，但是不会说。
    ([(这条登录, 连着谁的入口：没有连着，或有一个看不出是谁的，是空的)], 没有查成的话是为什么)"""
    def look():
        return {x["pid"]: x for x in scope["relay_logins"]() if not x["key"] and x["early"] and not x["new"]}
    try:
        found = look()
        if found:                   # 正在结束的，一时会看不出来：隔一下再看，两次都在的才算（脚本自己也等 3 秒）
            time.sleep(3)
            found = {pid: x for pid, x in look().items() if pid in found}
        whose = {scope["registered_port"](k): k["name"] for k in scope["listed"]()} if found else {}
        for x in found.values():    # 从这台自己连来的，脚本把它的来源也算成了连着的埠
            who = {whose.get(p) or "" for p in x["ports"] if f"{scope['ENTRY_HOST']}:{p}" != x["peer"]}
            x["who"] = "" if "" in who else "、".join(sorted(who))
        return [(f"从 {x['peer']} 连来的登录（PID {x['pid']}）", x["who"]) for x in found.values()], ""
    except Exception as e:
        return [], str(e) or type(e).__name__
tell(begin=1)
sys.argv = sys.argv[5:]
bridge, sys.modules["__main__"] = sys.modules["__main__"], types.ModuleType("__main__")
scope = vars(sys.modules["__main__"])
scope.update(__file__=script, __builtins__=__builtins__, input=ask)
rc = 1
try:
    exec(compile(read["tp-gpu-kit/" + os.path.basename(script)], script, "exec"), scope)
    rc = 0
except SystemExit as e:
    rc = e.code if isinstance(e.code, int) else 0 if e.code is None else 1
except BaseException:           # 不接的话，Python 到最后才印出来：那时 Mac 已经收到 end，不再听了
    import traceback
    traceback.print_exc()
finally:
    tell(late=1)                # 从这里开始，执行的是工具自己要看的，不是脚本的
    tell(odd=unknown() if logins == "1" and rc == 0 else ([], ""),
         mended=[name for path, name in refused if not wrong(path, name)], end=rc)       # mended：没有执行的里面，这个脚本后来换成了这一版的
sys.exit(rc)
'''


# ---- SSH ----
OPTIONS = ["-T", "-oStrictHostKeyChecking=yes", "-oUpdateHostKeys=no", "-oForwardAgent=no", "-oForwardX11=no",
           "-oClearAllForwardings=yes", "-oPermitLocalCommand=no", "-oRemoteCommand=none", "-oControlPersist=no",
           # 只用金钥：服务器不能自己在终端问任何东西。只写后两个不够：8.7 以前的 OpenSSH（macOS 12 和更早的），键盘问答还会由另一个选项打开
           "-oPreferredAuthentications=publickey", "-oPasswordAuthentication=no", "-oKbdInteractiveAuthentication=no",
           "-oFingerprintHash=sha256",
           "-oConnectTimeout=15", "-oConnectionAttempts=1", "-oServerAliveInterval=15", "-oServerAliveCountMax=4"]
APART = "import os, sys; os.setsid(); os.execv(sys.argv[1], sys.argv[1:])"
# macOS 的 ssh 平常会把这台 Mac 的语言和地区送给服务器：不送。服务器上的命令也就不会改用别的语言回答
ENV = {k: v for k, v in os.environ.items() if k not in ("LANG", "LANGUAGE") and not k.startswith("LC_")}
# 每次登录都用这一份 SSH 设定：先写这几条，再接管理员自己的。ProxyJump 中途的那几段，ssh 只照它起动：不借用管理员自己开着的
# 共用连接（它可能是改设定以前建立的，看不出当时经过哪里），中途的服务器也不能在终端问密码
OURS = """Host *
    ControlMaster no
    ControlPath none
    StrictHostKeyChecking yes
    UpdateHostKeys no
    PreferredAuthentications publickey
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    Include "{}"
"""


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

    want = None                                             # 自检时，用来代替角色包的（见 expected）

    def __init__(self, key, target, sock, config=(), via=None, by_hand="", guard=None):
        self.key, self.name, self.target, self.sock = key, NAMES[key], target, sock
        self.role = "gpu" if key == "vm" else key           # 用哪一个角色包
        self.config, self.via = list(config), via           # via：经过哪一台，用它已经登录好的连接
        self.guard = guard                                  # 登录路径能不能用（见 Site.guard）：连线以前和登录以后各看一次
        self.by_hand = by_hand or f"ssh {target}"           # 管理员在终端手工登录的写法
        self.password = self.facts = self.uid = None
        self.user = self.home = self.seen = self.checked = ""
        self.keys = []                                      # 这台的 SSH 主机金钥；checked 是 Mac 登录时核对过的那一把
        self.wrong = None                                   # 登录以后才看出不能用的原因：这一次执行里不再试
        self.changed = self.busy = False                    # 脚本动过这台的 SSH 设定（见 touched）；脚本还没有结束
        self.folder = "" if key == "vm" else FOLDER         # 角色包放在家目录的哪里
        self.script = os.path.join(self.folder, "tp-gpu-kit", SCRIPTS[key])

    def ssh(self, *more):
        return [SSH, *self.config, *OPTIONS, f"-oControlPath={self.sock}", *more]

    def over(self, *more):
        """只用已经登录好的连接。它断了、或不收新的命令时就失败：ssh 自己重新连线的话，不会经过 open 里的检查。"""
        return self.ssh("-oControlMaster=no", "-oProxyCommand=false", *more)

    def open(self):
        """登录，留着连接。私钥有密码时，由 ssh 自己在终端问。只有这里会建立新的连接。"""
        if alive(self.sock):
            return self
        if self.wrong:
            raise self.wrong
        self.seen = ""                  # 上一次登录的，不算
        if self.via:
            self.via.open()
        elif self.guard:
            self.guard(self)
        seen, other = self.sock.with_suffix(".log"), self.sock.with_suffix(".err")
        for p in (self.sock, seen):
            if p.exists():
                p.unlink()
        cmd = self.ssh("-oControlMaster=yes", "-N", "-f", "-v", "-E", str(seen))
        if self.via:                    # 经过中间那台的这一段自己一组：不然在终端按 Ctrl-C，它先断，连接就跟着断
            cmd.append("-oProxyCommand=" + shlex.join([sys.executable, "-I", "-c", APART, *self.via.over("-W", "%h:%p"), self.via.target]))
        with other.open("w") as f:      # Ctrl-C 由工具处理。~/.ssh/config 里写了 ProxyJump 的，它起动的那一段也照着不理，不会先断
            p = subprocess.Popen([*cmd, self.target], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=f, env=ENV,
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
            self.greet(re.findall(r"Server host (?:key|certificate): \S+ (SHA256:[^\s,]+)", said))
            if self.guard and not self.via:
                self.guard(self)
        except Halt as e:
            self.uid = None             # 没有核对完的连接，后面的步骤不能用：当作没有登录
            self.wrong = None if isinstance(e, Lost) else e
            self.close()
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
        which = "\n".join(re.findall(r"(?m)^.*(?:has changed and you|is known for).*$", said))       # ssh 说的是哪一台：可能是中途的那一段
        if "HAS CHANGED" in said:
            return Halt(f"{self.name}的主机金钥和这台 Mac 记录的不同，没有登录。可能是它重装过，也可能连到了别的机器。"
                        f"先查明原因；确认是重装过，才照 README 第 9 节换掉记录。这次登录用的是：{self.by_hand}", which)
        if "Host key verification failed" in said:
            return Halt(f"这台 Mac 还没有核对过主机金钥（{self.name}）。先在终端手工登录一次，并核对指纹：{self.by_hand}", which)
        why = ("金钥或账号不对（工具只用金钥登录，不输入密码或验证码）" if "Permission denied" in said else
               "找不到这个名称。看 ~/.ssh/config 里的别名" if "Could not resolve" in said else
               "直连断了，或那台关机、断网了。check 里跳板机那一段会说原因" if self.key == "gpu" and self.via else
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

    def start(self, program, *args, root=True, most=float("inf"), shown=()):
        """shown：另外写在命令最后、给人看的，程序收不到。"""
        return Remote(self, program, args, root and self.uid != 0, most, shown)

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
        try:
            self.facts = self.call(PROBE.replace("@LOOK@", LOOK.get(self.key, "")), self.key, self.home, self.folder, SALT, json.dumps(expected(self)),
                                   json.dumps(packs()[self.role][3]), f"tp-{self.role}.zip", PACKS[self.role])
        except Halt as e:
            if re.search(rf"(?m)^/var/lib/tp-gpu-setup/{self.key}\.json（", e.said):     # 它自己的进度记录被改坏了，见 PROBE。前面可能有 sudo 的提醒
                raise mislaid(self.key, "不能用", e.said) from None
            raise
        return self.facts


SALT = secrets.token_hex(8)             # 比较是不是同一台用：机器标识加盐以后才送回来
MOST = 50 << 20                         # 执行一段程序，最多收这么多：不让一台服务器塞满 Mac 的内存和磁盘
SILENT, LONGEST = 300, 900              # 登录和检查时，一台多久没有动静、总共多久没有做完，就不等了（秒）：不让它耽误其他几台
UNTIL = float("inf")                    # 检查一台时，不管执行几段程序，最多做到这个时候（见 examine）


class Remote:
    """在一台服务器上执行一段程序。sudo 真的问密码时才把密码送过去；密码只在内存里。"""

    def __init__(self, server, program, args, sudo, most, shown=()):
        if server.uid is not None:      # 还在登录的时候（open 里面）不用
            server.open()
        nonce = secrets.token_hex(8)
        self.server, self.mark, self.prompt, self.sent = server, b"\x1e" + nonce.encode(), f"[tp-sudo-{nonce}]".encode(), False
        self.body = json.dumps({"program": program, "args": [str(x) for x in args]}).encode()       # 等 LOADER 说可以送了才送，见 read
        title = program.partition("\n")[0] if program[:1] == "#" else ""
        words = [*(["sudo", "-k", "-S", "-p", self.prompt.decode()] if sudo else []),
                 "python3", "-I", "-B", "-c", title + LOADER, nonce, str(len(self.body)), hashlib.sha256(self.body).hexdigest(), *shown]
        # 自己一组：在终端按 Ctrl-C 时，这条 SSH 不会跟着断
        self.p = subprocess.Popen([*server.over(), server.target, shlex.join(words)], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, env=ENV)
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
                    event = read_json(line)
                    if self.body:               # 第一个一定是 LOADER 的。这时 sudo 已经问完，程序还没有开始：送的不会和密码、回答混在一起
                        if event != {"load": 1}:
                            raise ValueError
                        body, self.body, self.buf = self.body, b"", text + self.buf
                        self.write(body)
                        if self.p.returncode is not None:
                            raise Lost(f"{self.server.name}一直没有收完要执行的程序，已经断开，没有执行它")
                        limit = time.monotonic() + wait
                        continue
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
        try:                            # 一次一小段：说可以写的时候，至少写得下这么多，不会卡在里面
            for i in range(0, len(data), 512):
                if not select.select([], [self.p.stdin], [], SILENT / 10)[1]:   # 那台一直不收：不等了
                    self.cut()
                    break
                os.write(self.p.stdin.fileno(), data[i:i + 512])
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
PLACES = {"gpu": {"/srv/tp-vm/": "host/"}, "vm": {"/srv/tp-gpu/build/": "container/"}}      # 角色包里的程序，照原样装在那台的哪里
KEPT = {"gpu": ("WireGuard", "路由", "VM", "开机"), "vm": ("容器", "开机")}       # 装以前记下来、装完再比对的，见 PROBE
PATIENCE = 900                          # 另一个设定脚本正在做一步时，最多等多久（秒，检查时是 SILENT）；它停在提问时不用等，交给管理员决定
OTHER = "另一個 tp-gpu 設定腳本正在這台執行"


class Talk:
    """执行一次角色包里的脚本：照答案表回答，其余的交给管理员。做完以后，画面上的文字在 text。

    ran    那台执行过的命令（见 program）
    menu   要选的选单项目，照顺序写开头的文字；">" 开头的在下一层选单。(项目, 条件) 是条件成立才选
    codes  可以交给这台的代码：{种类: 代码}
    steps  进度记录里要有的步骤：不齐全的话不执行脚本，就停下。没有指定的话，上次看的时候齐全的（VM 还有登记用户的那一份），
           开始执行的那一刻也要齐全：中间可能等了管理员好几分钟
    strict 脚本有失败的地方，或选单没有选完，就停下
    ask    False：不问管理员，遇到不会答的就离开（检查用）
    logins True：脚本做完以后，再看有没有不知道是用哪一把金钥登录的（只有跳板机有，见 BRIDGE 的 unknown），记在 odd 和 blind"""

    def __init__(self, server, table=(), menu=(), codes=None, values=None, strict=True, ask=True, logins=False, steps=None):
        if steps is None:
            steps = [*STEPS[server.key], *[USERS] * (server.key == "vm")] if server.facts and not gap(server.key, server.facts) else ()
        self.server, self.strict, self.may_ask, self.first = server, strict, ask, " ".join([str(int(logins)), *sorted(steps)])
        values = {k: str(v) for k, v in (values or {}).items()}
        name = re.escape(values.get("name", ""))
        self.rules = [(step, start.replace("{name}", name), answer.format(**values)) for step, start, answer in table]
        self.plan = [x if isinstance(x, tuple) else (x, None) for x in menu]
        self.have = dict(codes or {})
        self.offers, self.given, self.stuck = [], {}, ""       # given：管理员对是非题的回答 {脚本的哪一步: 是不是 y}
        began, told, idle = time.monotonic(), False, 0
        try:
            while self.once(idle < 5 and time.monotonic() - began < (PATIENCE if ask else SILENT)):
                idle = idle + 1 if "在等人輸入" in self.text else 0
                if not told:
                    say("    另一个设定脚本还在那台执行，多半是上次断线时没做完的那一步。等它做完…")
                    told = True
                time.sleep(3)
        except Quit:                    # 正在做的那一条不算：它会在那台自己做完
            self.warn()
            unsure(f"停下以前，{server.name}上有程序没有执行成功：", sum(self.lost(False), []))
            raise
        except Halt as e:
            if self.end is None:        # 断了，或一直没有动静：到那时为止没有执行成功的，照样要说。检查时，停在哪一条也要说
                e.lost = sum(self.lost(not self.strict), [])
                e.said = "\n".join(x for x in (e.said, *e.lost) if x)
            raise

    def once(self, patient):
        """执行一次。另一个设定脚本还没结束、要再等时返回 True。"""
        server = self.server
        self.menu, self.codes, self.used, self.text, self.new, self.ran = list(self.plan), dict(self.have), set(), "", "", []
        self.busy, self.patient, self.end, self.odd, self.blind, stopped, late = False, patient, None, [], "", False, 0
        want = expected(server)
        self.trusted = want["tp-gpu-kit/" + SCRIPTS[server.key]] == KNOWN[server.role]        # 答案表是照着这一版写的
        server.open()                                           # 家目录要登录以后才知道
        remote = server.start(BRIDGE, json.dumps(want), json.dumps(PLACES.get(server.key, {})), self.first,
                              f"{server.home}/{server.script}", server.key, most=float("inf") if self.may_ask else LONGEST,
                              shown=[f"{server.home}/{server.script}"])       # 在那台用 ps 找设定脚本的，照样找得到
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
                    raise Bare(f"{server.name}上没有角色包（~/{server.script}）：先执行 setup")
                if "differs" in event:
                    raise other_pack(server, event["differs"], "，没有执行它")
                if "loose" in event:
                    raise loose_pack(server, event["loose"], "，没有执行它")
                if "record" in event:
                    lacks, why = gap(server.key, event["record"]), event["record"]["unread"].get(USERS)
                    raise mislaid(server.key, *lacks) if lacks else Halt(NO_REGISTER, f"{USERS}（{why or '里面没有用户的清单'}）")
                if "begin" in event:            # 核对过了，从这里开始执行
                    server.busy = True
                    if not self.trusted and self.may_ask:
                        say(f"    ！{server.name}的设定脚本不是答案表认得的那一版：每个提问都由你回答")
                elif "runs" in event or "rc" in event:
                    self.program(event)
                elif "late" in event:
                    late = len(self.ran)
                elif "end" in event:
                    server.busy, self.end = False, event["end"]
                    if not any(reads(x) for x in self.ran[late:]):      # 它要的查询没有执行成功的话，看不出来是因为那一条
                        self.odd = [(str(x)[:200] + f"，连着 {str(who)[:200]} 的入口" * bool(who), bool(who)) for x, who in event["odd"][0]]
                        self.blind = str(event["odd"][1])[:300]
                    if self.strict:             # 以前的版本，这个脚本已经换成了这一版
                        self.ran = [x for x in self.ran if not x["why"] or x["own"] not in event["mended"]]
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
        refused, lost = self.lost()
        failed = self.end or refused or any(x.startswith("✗") for x in self.text.splitlines())
        if self.strict and (failed or self.trusted and self.menu):
            if not VERBOSE:
                quote("\n".join(self.text.rstrip().splitlines()[-25:]))
            if refused:
                unsure(f"{server.name}上另外有程序没有执行成功：", lost)
            raise Halt(f"{server.name}上的脚本没有做完，原因在上面" + (
                "。那台装着的程序和这一版不同，没有执行它。先查明是谁改的，再照 README 第 9 节换回来：" if refused else
                "。没有执行成功的有：" if lost else ""), "\n".join(refused or lost))
        if self.strict and lost:                                # 脚本没有看结束码，照样往下做了
            if any(x["own"] and (broken(x) or x["rc"] and not x["said"]) for x in self.ran):
                raise Halt(f"{server.name}上有程序没有执行成，状态未知，先停在这里。再执行一次同一条命令，会接着做：", "\n".join(lost))
            unsure(f"{server.name}上有程序没有成功，脚本照样往下做了：", lost)
        return False

    def program(self, event):
        """那台执行一条命令（见 BRIDGE 的 start）：开始时说一次，结束以后再说一次。记在 ran：{own: 是角色包里的哪一个程序（其他命令是空的）, cmd,
        why: 没有执行它的原因, over: 是不是结束了, rc: 结束码，没有执行起来、没有执行完的是 None, said: 它最后说的，或没有执行完的原因}。
        一个都不漏：同一个程序后来又成功了，也不能盖掉前面的失败。"""
        if "runs" in event:
            self.ran.append({"own": str(event["runs"]), "cmd": str(event["cmd"]), "why": str(event["why"]), "over": bool(event["why"]),
                             "rc": None, "said": "", "at": len(self.text)})
        x = self.ran[-1]
        if "rc" in event:
            if x["over"]:
                raise ValueError("没有开始过的命令")
            said = str(event["said"]) or next((y.strip() for y in reversed(self.text[x["at"]:].splitlines()) if y.strip()), "")
            x.update(over=True, rc=None if event["rc"] is None else number(event["rc"]), said=said[:300])
        if x["over"] and failure(x):
            log(f"[{self.server.name}] {failure(x)}")

    def lost(self, running=True):
        """已经知道没有执行成功的：(和这一版不同、没有执行的, 其他的)。running：还没有结束的那一条也算。
        安装、加用户、移除用户时，脚本常用「看不到就是还没有」的查询，结束码不是 0 是平常的，只算没有执行完的。"""
        rows = [x for x in self.ran if failure(x) and (x["over"] or running) and (x["own"] or broken(x) or not self.strict and reads(x))]
        return [failure(x) for x in rows if x["why"]], [failure(x) for x in rows if not x["why"]]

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


def broken(x):
    """这一条没有执行起来，或没有执行完：被系统强制结束，或超过了脚本给它的时间。255 是 ssh 自己说的失败，不算。"""
    return x["rc"] is None or 125 < x["rc"] != 255


def reads(x):
    """这一条要看的东西没有看到：没有执行完，或平常都会成功的（见 READS），这次没有成功。脚本不一定会说，还可能当成没有。"""
    return not x["own"] and (broken(x) or bool(x["rc"] and READS.fullmatch(f"{x['cmd']} {x['rc']}")))


def failure(x):
    """那台的一条命令（见 Talk.program）没有执行成功的话，是哪一条、怎么了；成功的是空的。"""
    said = x["said"] or "没有说明原因，状态未知"
    if x["said"] and x["rc"] and broken(x):                     # 它最后说的不是结论
        said = f"没有执行完，状态未知。最后说的是：{said}"
    why = (f"{x['why']}，没有执行它，状态未知" if x["why"] else "没有执行完，状态未知" + f"：{said}" * bool(x["said"]) if x["rc"] is None else
           f"结束码 {x['rc']}，{said}" if x["rc"] else "")
    return why and f"{x['cmd']}（{why}）"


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
    few = next((x for x in lines if re.match(r"！轉送埠：\d{1,5} 個在等連線（應該是 \d{1,5} 個）", x)), "")
    other = next((x for x in lines if re.match(r"！\d+–\d+ 埠有別的程式在等連線（[^（）]*）：", x)), "")
    ports = other.split("）：", 1)[-1].split("、")
    ours = [x for x in ports if re.fullmatch(r'[\d.]+:\d+（users:\(\("systemd-socket-",pid=\d+,fd=\d+\),\("systemd",pid=1,fd=\d+\)\)）', x)]
    n, want = map(int, re.findall(r"\d+", few) or (0, 0))
    return [few, other] if ours == ports and n + len(ours) == want else []


# ---- 角色包 ----

@functools.lru_cache(maxsize=None)
def packs():
    """{角色: (ZIP 的内容, 版本, {文件: SHA-256}, [能执行的文件])}。只信任写在这个文件里的校验值，不信任文件夹里的清单。"""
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
                             {n: hashlib.sha256(pack.read(n)).hexdigest() for n in pack.namelist()},
                             [i.filename for i in pack.infolist() if i.external_attr >> 16 & 0o111])
    return out


def expected(server):
    """这台的 tp-gpu-kit 应该是什么样子：{文件: SHA-256}。"""
    return server.want or packs()[server.role][2]


def other_pack(server, what, then=""):
    """那台放着的角色包，和这一版不同。what 是哪一个文件，由那台说的。"""
    return Halt(f"{server.name}上的角色包（~/{os.path.dirname(server.script)}）和这一版不同{then}。先查明是谁改的，再" + (
        f"把 ~/{server.folder} 改名，执行 setup 重新传送" if server.folder else "执行 setup：它会改名留着这一份，再传送一次"), str(what)[:200])


def loose_pack(server, what, then=""):
    """内容相同，但是别的账号也能改。"""
    return Halt(f"{server.name}上的角色包（~/{os.path.dirname(server.script)}），别的账号也能改{then}。先查明是谁改了权限，再执行 setup：它会改回来",
                str(what)[:200])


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
    """角色包只收 192.0.2.0/24 这种写法：写成 192.0.2.0/255.255.255.0 的，换成它收的。"""
    v = [x for x in re.split(r"[\s,，、]+", v) if x]
    try:
        if v and all(8 <= ipaddress.IPv4Network(x).prefixlen for x in v):
            return ",".join(str(ipaddress.IPv4Network(x)) if "/" in x else x for x in v)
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
    """逗号分开的几个地址，先后不重要。/32 就是单独一个地址。"""
    return {x.strip().removesuffix("/32") for x in str(v).split(",")}


def resolve(target, config=(), ssh=SSH):
    """ssh 对这个别名的有效设定：{选项: [值…]}。只读设定文件，不连接。target 后面还可以有别的参数。"""
    target = [target] if isinstance(target, str) else target
    r = subprocess.run([ssh, *config, "-G", *target], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    out = {}
    for line in r.stdout.splitlines():
        k, _, v = line.partition(" ")
        out.setdefault(k.lower(), []).append(v.strip())
    if r.returncode or not out.get("hostname"):
        raise ValueError("ssh 读不懂这个别名：" + (clean(r.stderr).strip().splitlines() or [""])[-1])
    return out


FLAGS = "1246ab:c:e:fgi:kl:m:no:p:qstvxAB:CD:E:F:GI:J:KL:MNO:P:Q:R:S:TVw:W:XYy"         # ssh 的参数，冒号表示后面接一个值


def split(args):
    """ssh 的参数：({参数: 值}, 主机, 要在那台执行的命令)。主机后面也可以再接参数。"""
    opts, words = getopt.getopt(args, FLAGS)
    more, then = getopt.getopt(words[1:], FLAGS)
    return dict(opts + more), words[0], then


# 把后面的整条命令拿去执行的程序。g 开头的是 Homebrew 装的 GNU 工具
RUNNERS = ("env", "exec", "command", "eval", "nohup", "nice", "time", "timeout", "caffeinate", "arch", "sudo", "doas", "setsid", "stdbuf", "script",
           "xargs", "which", "genv", "gnohup", "gnice", "gtimeout", "gstdbuf", "ssh-agent", "sshpass", "proxychains", "proxychains4", "torsocks",
           "torify")


def wrapped(command):
    """ProxyCommand 是不是把 ssh 写在别的命令里执行（sh -c '…'、env、|| 等）。cloudflared access ssh 里的 ssh 只是一个参数，不算。"""
    words = shlex.shlex(command.replace("`", ";"), posix=True, punctuation_chars=True)
    words.whitespace_split, words.commenters = True, ""
    first = last = ""                                   # 这条命令的程序；前一个字
    try:
        for word in words:
            if re.fullmatch("[();<>|&]+", word):        # 接下来是另一条命令。只是转向的，还是同一条；2> 的 2 不是程序
                if "(" in word or not re.search("[<>]", word) or first.isdigit():
                    first = ""
            elif re.search("[<>]", last) and "(" not in last:       # 转向到哪个文件
                pass
            elif re.search("[ \t\r\n]", word):          # 引号里的一整段，自己可能也是一条命令
                if wrapped(word):
                    return True
                first = first or word
            elif first or not re.match(r"\w+=|([!{]|if|then|elif|else|while|until|do)$", word):
                name = re.split("[/:=]", word)[-1]
                if name in ("ssh", "autossh") and (not first or first in RUNNERS or last == "--"):
                    return True
                # env、sudo 这些的后面，接着的那个才是程序；它们的选项和选项的值不算
                if not first or last == "--" or first in RUNNERS and not re.match(r"-|\d|\w+=", word) and last[:1] != "-":
                    first = name
            last = word
    except ValueError:                                  # 引号不成对
        return "ssh" in command
    return False


def way(args, ssh=SSH, depth=0):
    """用这些参数执行 ssh，会依序连到哪几台：[(怎么写的, ssh 对它的有效设定)…]，最后一个是要登录的那台。只读设定，不连接。

    照 OpenSSH 自己的做法一段一段展开：ProxyJump a,b 是先用 ssh -J a 登录 b；ProxyCommand 是 ssh … -W 要登录的那台 的，照它写的参数。
    其他的 ProxyCommand 看不出经过哪里，那一段的设定是 None；它是 ssh 的话，先经过的几台还是列出来。
    ssh 写在别的命令里，或跟不下去的，都不收：以后它改成经过哪里，工具看不到。"""
    opts, name, _ = split(args)
    c = resolve(args, ssh=ssh)
    jump, command = (c.get(k, ["none"])[0] for k in ("proxyjump", "proxycommand"))
    if jump == command == "none":
        return [(name, c)]
    if depth > 8:
        raise ValueError(f"{name} 的跳转绕了太多层")
    if jump != "none":
        before, _, last = jump.rpartition(",")
        user, _, last = last.rpartition("@")
        host, port = re.fullmatch(r"(\[.*\]|[^:]*)(?::(\d+))?", last).groups()       # ssh -G 把数字的地址放在方括号里
        hop = [x for o, v in (("-F", opts.get("-F")), ("-J", before), ("-l", user), ("-p", port)) if v for x in (o, v)] + [host.strip("[]")]
        return [*way(hop, ssh, depth + 1), (name, c)]
    told = {"%": "%", "h": c["hostname"][0], "p": c["port"][0], "r": c["user"][0], "n": name.rpartition("@")[2]}
    line = re.sub("%(.)", lambda m: told.get(m[1], m[0]), re.sub(r"^\s*exec\s|\s*2>\s*/dev/null\s*$", "", command))
    words = [] if re.search(r"[^\w\s@%+=:,./~'\"\[\]-]", line) else [os.path.expanduser(x) for x in shlex.split(line)]     # 其他的字，shell 另有用处
    hops, clear = [], False
    if words and os.path.basename(words[0]) == "ssh":
        with contextlib.suppress(getopt.GetoptError, IndexError):
            opts, _, then = split(words[1:])
            hops = way(words[1:], shutil.which(words[0]) or ssh, depth + 1)
            clear = not then and re.sub(r"[\[\]]", "", opts.get("-W", "")) == f"{told['h']}:{told['p']}"
    if not hops and wrapped(command):
        raise ValueError(f"{name} 的 ProxyCommand 里有 ssh，但是跟不出它经过哪里（写在别的命令里，或用了 $、>、& 这类字符）。改用 ProxyJump。"
                         f"现在写的是：{command}")
    return [*hops, *([] if clear else [(command, None)]), (name, c)]


def on_record(name, *files):
    """known_hosts 里这个名称的主机金钥。名称打乱过的（HashKnownHosts）也找得到。"""
    lines = [x.split() for f in files for x in subprocess.run([SSH + "-keygen", "-F", name, "-f", str(f)], stdin=subprocess.DEVNULL,
                                                              capture_output=True, text=True, errors="replace").stdout.splitlines()]
    return {" ".join(x[1:3]) for x in lines if len(x) > 2 and x[0][0] not in "#@"}


def noted(c):
    """known_hosts 里核对过的主机金钥：ssh 登录这一台时，会照这些核对。"""
    host, port = c["hostname"][0].lower(), c["port"][0]
    files = [os.path.expanduser(f) for k in ("userknownhostsfile", "globalknownhostsfile") for v in c.get(k, []) for f in re.split(r" (?=[/~])", v)]
    for name in c.get("hostkeyalias") or ([host] if port == "22" else [f"[{host}]:{port}", host]):
        found = on_record(name, *files)
        if found:
            return found
    return set()


def write_private(path, text):
    tmp = path.with_name(path.name + ".new")
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


# 这台 Mac 上的记录坏了时，删掉它就少知道了什么；没有列的，再填一次就好
DAMAGED = {"before.json": "安装前是怎样，没有东西可以比对了，状态未知。有备份就放回去；没有的话，先自己查过 GPU 服务器的路由、WireGuard 和 VM、VM 里的"
                          "容器都正常，再把它删掉",
           "unfinished.json": "里面记着哪几位的 add、remove 做到一半，现在看不出来了。把它删掉以后，最近处理过的用户，都再执行一次原来那条命令"}


def damaged(name):
    return Halt(f"{CONF / name} 的内容坏了。" + DAMAGED.get(name, "把它删掉，再执行一次 setup：设置要重新填一次，服务器上装好的不变"))


def load(name):
    """这台 Mac 上的一份记录；没有这个文件是空的。有，却不能用的，不当成没有。"""
    try:
        data = json.loads((CONF / name).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise Halt(f"{CONF / name} 读不到：{e.strerror}。内容可能还是好的，先不要删：看它的拥有者和权限，改到你自己读得到，再执行一次") from None
    except (ValueError, RecursionError):
        raise damaged(name) from None
    if not isinstance(data, dict):
        raise damaged(name)
    return data


def save(name, data):
    write_private(CONF / name, json.dumps(data, ensure_ascii=False, indent=1) + "\n")


def marked(kind):
    """做到一半、从服务器上看不出来的，记在这台 Mac 上：{名称: 说明}。
    remove：在跳板机上开始撤销了，容器还没有移除。close：由这个工具换了金钥（说明是新的指纹），连线码还没有给出去。
    cut：金钥不是由这次换的（说明是现在的指纹），用别的金钥登录、还开着的连接，要断开的还没有确认都断开。
    open：原来就有容器的，现在这台跳板机第一次替他开通（说明是现在的指纹），连线码、旧的那台怎么处理，都还没有说。"""
    found = load("unfinished.json")
    if not all(isinstance(x, dict) for x in found.values()):        # 不管问的是哪一种：做到一半才发现另一种坏了，就太晚了
        raise damaged("unfinished.json")
    return found.get(kind, {})


def mark(kind, name, what=None):
    """记下来；what 是空的：做完了，拿掉。"""
    if marked(kind).get(name) != what:
        rest = {k: v for k, v in marked(kind).items() if k != name}
        save("unfinished.json", {**load("unfinished.json"), kind: {**rest, name: what} if what else rest})


TYPED = (*SETTINGS, "vm", "sure")       # 管理员填的、确认过的。sure：看不出经过哪里的登录路径，和 VM 自己换过的主机金钥
# 另外记着的。claude_keys：见 adopt。former：换跳板机还没有做完时，原来的设置。route、installed：直连的登录方式设好了、装到哪一版


def typed(s):
    return {k: s[k] for k in TYPED if s.get(k)}


def whole(s):
    """每一项都有，没有手工改坏的。"""
    return bool(s) and all(s.get(k) for k in SETTINGS)


def alike(a, b):
    """两份设置登录的是同一台跳板机和 GPU 服务器：直连的登录方式、装到哪一版的记录都还能用。"""
    return all(a.get(k) == b.get(k) for k in ("jump", "gpu"))


def draft(s):
    """填好的先另外存着，只有 setup 会用：其他命令照旧用生效的那一份。和生效的相同就不用存。"""
    if typed(s) == typed(load("settings.json")):
        (CONF / "settings-new.json").unlink(missing_ok=True)
    else:
        save("settings-new.json", typed(s))


def adopt(site):
    """预检通过，管理员说开始：这次的设置从现在起生效。装到哪里的记录，照生效的那一份。"""
    s, old = site.s, load("settings.json")
    # Claude 服务器的主机金钥一直记着：换过一台、别名改了，也认得出哪条路径经过它
    s["claude_keys"] = list(dict.fromkeys([*s.get("claude_keys", []), site["claude"].checked]))
    done = {k: old[k] for k in ("route", "installed", "former") if k in old and alike(s, old)}
    if whole(old) and not alike(s, old):        # 做完以前（见 install 的第 10 步）停下的，再执行一次也认得原来那一台
        s["former"] = done["former"] = [typed(old), *old.get("former", [])]
    save("settings.json", {**typed(s), "claude_keys": s["claude_keys"], **done})
    (CONF / "settings-new.json").unlink(missing_ok=True)


def unused():
    """setup 停在开始以前时要说的：填的还没有生效。"""
    both = whole(load("settings.json")) and (CONF / "settings-new.json").exists()
    return "。这次填的设置还没有生效，其他命令照旧用原来的" if both else ""


def fill(old, config):
    """请管理员填设置。直接按 Enter 用原来的值。"""
    def alias(v):
        if not re.fullmatch(r"(?:[A-Za-z0-9_][\w+.~-]*@)?[A-Za-z0-9_][\w.+-]*", v):
            raise ValueError("要是 ~/.ssh/config 里的别名，或 账号@主机。端口和跳转写在 ~/.ssh/config")
        resolve(v, config)
        return v
    s = {k: old[k] for k in ("vm", "sure") if old.get(k)}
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
        elif within(s["gpu_to"], s["gpu_from"]) or within(s["claude_to"], s["gpu_from"]):
            print("    跳板机的 IP 和 GPU 服务器的出口 IP 相同。请重填")
        else:
            return s


# ---- 四台服务器 ----
UNCLEAR = ValueError, AttributeError, LookupError, getopt.GetoptError        # SSH 设定看不懂


class Site:
    def __init__(self, s, config, old=None):
        self.s, self.direct, self.lost = s, False, False                                # lost：原来有直连，这次用不了
        self.had = bool((old or s).get("route") or (old or s).get("former"))            # 装好过：GPU 服务器可能已经和内网隔离
        self.all = [s, *([old] if whole(old) and old is not s else []), *(old or s).get("former", [])]      # old：改设置时，现在还生效的那一份
        self.dir = Path(tempfile.mkdtemp(prefix="c", dir=CONF))        # 共用连接的插口，结束时删掉
        # macOS 的插口路径最长 104 个字，ssh 建立时还要另加 17 个；ssh 起动中途那一段时，设定文件的路径不加引号
        if len(str(self.dir)) > 70 or re.search(r"[^\w./-]", str(self.dir), re.A):
            shutil.rmtree(self.dir)
            self.dir = Path(tempfile.mkdtemp(prefix=SPARE, dir="/tmp"))
        self.mine = config[1] if config else str(Path.home() / ".ssh/config")           # 管理员自己的 SSH 设定
        write_private(self.dir / "config", OURS.format(self.mine) + ("" if config else "    Include /etc/ssh/ssh_config\n"))
        self.config = config = ["-F", str(self.dir / "config")]
        self.servers = {k: Server(k, s[k], self.dir / k, config, guard=self.guard) for k in ("jump", "claude", "gpu")}
        vm = s.get("vm") or VM_LOGIN
        self.servers["vm"] = Server("vm", vm, self.dir / "vm", config, self["gpu"], f"ssh -J {s['gpu']} {vm}")
        self.old = {k: self[k] for k in ("gpu", "vm")}
        self.masters, self.since = list(self.servers.values()), set()                   # since：见 clear
        if s.get("route") == "direct":
            self.go_direct()

    def __getitem__(self, key):
        return self.servers[key]

    def is_jump(self, c):
        """这一段就是跳板机：地址和端口相同，或核对过的主机金钥相同（用了另一个名称）。改设置时，原来那一台也算。"""
        there = [resolve(s["jump"], self.config) for s in self.all]
        mine = noted(c) if c and c["stricthostkeychecking"] != ["false"] else set()     # ssh 不核对的，不算
        return bool(c) and any(all(c[k] == j[k] for k in ("hostname", "port")) or mine & noted(j) for j in there)

    def path(self, target):
        """登录这台要走的路，只看 SSH 设定和 known_hosts，不连接：(每一段, 经过 Claude 服务器的几段, 分不出是不是经过它的几段)。"""
        claudes = [(resolve(s["claude"], self.config), s["claude_from"]) for s in self.all]
        claudes = [(c["hostname"][0].lower(), nets, noted(c)) for c, nets in claudes]
        known = [keys for *_, keys in claudes] + [{k} for k in self.s.get("claude_keys", [])]        # 以前登录时核对过的，每一把当成一台
        steps, bad, unsure, last = way([*self.config, *OPTIONS, target]), [], [], ("这台 Mac", {})
        for name, c in steps:
            if not c:
                unsure.append(f"ProxyCommand {name}")
                last = name, {}
                continue
            host, port, mine = c["hostname"][0].lower(), c["port"][0], noted(c)
            at, local = f"{host}:{port}", re.fullmatch(r"127\.[0-9.]+|localhost|::1", host)
            same = [keys for there, nets, keys in claudes if host == there or within(host, nets)]
            if any(mine & keys for keys in known):
                bad.append(f"{name}（{at}）")
            elif local and port == str(ADMIN_PORT) and self.is_jump(last[1]):   # 跳板机上的这个端口就是直连
                pass
            elif same:                  # 地址相同。没有核对过的金钥证明是另一台，就当成是它；证明了的，也可能是它转送的端口
                kinds = {k.split()[0] for k in mine} if c["stricthostkeychecking"] != ["false"] else set()      # 不核对的，证明不了
                if all(kinds & {k.split()[0] for k in keys} for keys in same):
                    unsure.append(f"{at}，地址和 Claude 服务器相同")
                else:
                    bad.append(f"{name}（{at}）")
            elif local:                 # 转送的端口：看不出另一头接到哪里
                unsure.append(f"{last[0]} 上的 {at}")
            elif c is not steps[-1][1] and not self.is_jump(c):     # 中途经过的别的机器：可能是工具没有听说过的、以前的那台 Claude 服务器
                unsure.append(f"{name}（{at}）")
            last = name, c
        return steps, bad, [f"{target}：{x}" for x in unsure]

    def clear(self, server):
        """登录这台要走的路能不能用，只看设定，不连接；不能用就停下。返回中途经不经过跳板机。"""
        try:
            steps, bad, unsure = self.path(server.target)
        except UNCLEAR as e:
            raise Halt(f"看不出登录{server.name}会经过哪里，没有登录：{e}") from None
        if server.key == "claude":      # 反过来，登录它一定要经过跳板机：它会记下每次登录的来源 IP
            if len(steps) < 2 or not self.is_jump(steps[-2][1]):
                how = "加一行" if len(steps) < 2 else "把现在的跳转换成"       # 只加在下面的话没有用：ssh 用先写的那一行
                raise Halt("登录 Claude 服务器没有经过跳板机，没有登录。那台会记下每次登录的来源 IP：这台 Mac 和 GPU 服务器在同一个网络时，那就是 "
                           f"GPU 服务器的出口 IP。在 ~/.ssh/config 的 {server.target} {how} ProxyJump {self.s['jump']}；"
                           "它的云端防火墙要对跳板机开放 SSH 端口")
            return True
        name, c = steps[-1]
        if bad == [f"{name}（{c['hostname'][0].lower()}:{c['port'][0]}）"]:         # 不是中途，是要登录的这一台自己
            raise Halt(f"{bad[0]}和 Claude 服务器的 SSH 主机金钥或地址相同，没有登录。别名指错了，就改 ~/.ssh/config。两台是从同一个镜像或快照"
                       "复制出来的，就用官方的系统镜像重新开其中一台。确定是另一台、只是地址相同的话，先手工登录它一次并核对指纹，工具就分得出来")
        if bad:
            raise Halt(f"登录{server.name}会经过 Claude 服务器：{'、'.join(bad)}，没有登录。改掉 ~/.ssh/config 里的跳转：能登录 Claude 服务器的人，"
                       "不应该有机会碰到这条连接。确定是另一台、只是地址相同的话，先手工登录它一次并核对指纹，工具就分得出来")
        if set(unsure) - set(self.s.get("sure", [])):
            raise Halt(f"看不出登录{server.name}会经过哪里，没有登录。先执行 setup，确认它不经过 Claude 服务器", "\n".join(unsure))
        # 自己写 ProxyCommand ssh … 的，那一段照管理员自己的设定，会借用开着的共用连接。这次执行才开的不算：就是照现在的设定开的
        held = {c["controlpath"][0] for _, c in steps[:-1] if c and c.get("controlpath", ["none"]) != ["none"]} - self.since
        open_now = {x for x in held if alive(Path(x))}
        if open_now:
            raise Halt(f"登录{server.name}会借用已经开着的共用连接，看不出它当时是经过哪里建立的，没有登录。先关掉它。~/.ssh/config 里改用 "
                       "ProxyJump 的话，就不会再借用：" + "".join(f"\n    ssh -F none -O exit -S {shlex.quote(x)} x" for x in sorted(open_now)))
        self.since |= held
        return any(self.is_jump(c) for _, c in steps[:-1])

    def guard(self, server):
        """GPU 服务器和 VM 的管理连接不能经过 Claude 服务器：能登录那台的人，不应该有机会碰到它。经跳板机去的，所以跳板机也一样。

        每次连线以前都看，SSH 设定改了、换回原来的登录方式也一样。登录以后再看一次：SSH 设定看不出来的，看那台见到的来源 IP。"""
        if not server.seen:
            if self.clear(server) and server.key != "jump":     # 那台只看得到跳板机的 IP：先登录跳板机，看它见到的来源对不对
                try:
                    self["jump"].open()
                except Halt as e:
                    raise type(e)(f"登录{server.name}要经过跳板机，跳板机没有登录成：{e}", e.said) from None
            return
        if server.key == "claude" or server.key == "gpu" and server.seen == LOOP:       # 后一种是沿着直连登录的（见 along）
            return
        if any(within(server.seen, s["claude_from"]) for s in self.all):
            raise Halt(f"登录{server.name}的连接，是从 Claude 服务器的 IP（{server.seen}）过去的，没有用它。登录路径不能经过 Claude 服务器" + (
                "。是这台 Mac 和它共用一个出口 IP 的话，也要先换掉其中一个：装好以后，从这个 IP 只能登录转送账号，Mac 会登录不了跳板机"
                if server.key == "jump" else "，也不能和它共用一个出口 IP"))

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
                over = True
                if key == "gpu" and self.had and not self.direct and isinstance(e, Lost):
                    with contextlib.suppress(Halt):         # 这时又看不出经过哪里的话，照样说原来的原因
                        over = self.clear(self[key])
                if not over:
                    raise Lost(f"{e}\n    GPU 服务器已经和内网隔离的话，~/.ssh/config 里的 {self[key].target} 要先改成经原来那台跳板机登录，"
                               "写法见 README 第 6 节最后", e.said) from None
                if key not in self.old or not self.direct or "主机金钥" in str(e):
                    raise
                try:
                    self.old[key].open()
                except Halt as old:                         # 两条路都不行，就不是直连的问题：不换
                    raise Halt(f"{e}\n    改用原来的登录方式也不行：{old}" + (
                        "\n    GPU 服务器登录得了的话，先在那台看 VM 有没有在执行：sudo virsh list --all" if key == "vm" else ""),
                        "\n".join(x for x in (e.said, old.said) if x)) from None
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
        fresh = Server("jump", jump.target, self.dir / "again", self.config, guard=self.guard)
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


USERS = "/srv/tp-gpu/users.json"
NO_REGISTER = f"VM 登记用户的文件（{USERS}）不见了，或不能用，不能当成没有用户。先登录 VM 查明，不要执行它的设定脚本：它会当成没有用户，原来的用户再加，就接不回自己的容器和文件"

# ---- 预检 ----
# 每台要记着做完的步骤。少了哪一步，脚本一启动就接着做哪一步，不管后面的做完了没有。跳板机另外还有 from，走直连的不用做
STEPS = {"jump": {"claude", "relay", "site"}, "claude": {"tools", "site"}, "vm": {"check", "driver", "docker", "versions", "image", "build"},
         "gpu": {"check", "packages", "vfio", "vfio_ok", "network", "switch_ip", "guard", "reserve", "image", "vm", "handoff"}}

GONE = "没有这个文件"                   # 那台说的，见 LOAD
SWITCH = "设定的是经 Switch 的路线，这个工具只处理直连。照 README 的「多位管理员分工」做"
VIA = "是经 Switch 的旧版"


def by_switch(state):
    """跳板机设定的是经 Switch 的路线，和它的脚本一样看：还没有装完的有 route；停用了 Switch、只走直连的，from 还留在记录里，不算。
    最早的版本不记 tunnel，正在用的也没有：不是坏了，不能叫人改名、从头设定。"""
    chosen = state.get("route") or "switch" * bool(state.get("from") and not state.get("direct"))
    return bool(state.get("switch")) or chosen == "switch"


def gap(key, facts):
    """这台的进度记录（设定脚本每做完一步写一次）有什么不对：(怎么了, 哪个文件、为什么)。设定步骤都做完了、该有的也在里面的是空的。"""
    state, file = facts["state"].get(key, {}), f"/var/lib/tp-gpu-setup/{key}.json"
    lost, left = hollow(key, state), sorted(STEPS[key] - set(state.get("done", [])))
    why = lost or left and facts.get("unread", {}).get(file)
    how = VIA if why and key == "jump" and by_switch(state) else "不见了" if why == GONE else "不能用" if why else "不完整"
    return (lost or left) and (how, f"{file}（{why or '没有记着做完：' + '、'.join(left)}）")


def complete(site, key):
    """这台的设定步骤都做完了。"""
    return not gap(key, site[key].facts)


def mislaid(key, how, what):
    """进度记录不齐全（见 gap）的这一台，接着怎么做。看不出是重装过、还没有装完，还是正在用的、记录后来不见了：两种都说，做法相反。
    不能用的，一定是后来坏的。改名要照着写：别的名称，设定脚本可能当成旧版的记录，又拿来用。"""
    if how == VIA:
        return Halt(NAMES[key] + SWITCH, what)
    fresh, again = {
        "jump": ("重装过、还没有装完的：执行 setup 接着装",
                 "执行 setup 从头设定这一台：VM 里的容器和文件都不受影响，用户要逐位再执行一次 add，重新登记"),
        "claude": ("重装过、还没有装完的：执行 setup 接着装", "执行 setup 重新装好"),
        "gpu": ("还没有装好、正在重装的：照 GPU 手册装好它和 VM", ""),
        "vm": ("还没有装好、正在重装的：照 GPU 手册装好", "")}[key]
    return Halt(NAMES[key] + ("没有设定脚本的进度记录" if how == "不见了" else f"设定脚本的进度记录{how}") + "。" + (
        f"{fresh}，不要放回旧的记录。已经在用、没有重装过的：" if how != "不能用" else "") + "先登录那台查明，有备份就放回去；没有的话，" + (
        f"把它改名成 {key}.json.bad，" * (how == "不能用") + again if again else "也不要执行它的设定脚本：它会当成还没有装好"), what)


def no_register(site):
    """VM 登记的用户没有读到，或不是现在用的那一份（例如放回了较早的备份），说明是哪一种。还没有装好的 VM 本来就没有这个文件，不算。"""
    f = site["vm"].facts
    why = f.get("unread", {}).get(USERS)
    if f["users"] is None:
        return Halt(NO_REGISTER, f"{USERS}（{why or '里面没有用户的清单'}）") if why != GONE or complete(site, "vm") else None
    known = {f"tp-gpu-user{number(u['n'])}" for u in f["users"] if u["active"]}         # 移除时先停掉容器，才改这份登记
    more = sorted(x for x in {*f["kept"].get("容器", ()), *f.get("containers", ())} if re.fullmatch(r"tp-gpu-user\d{1,5}", x) and x not in known)
    return Halt(NO_REGISTER, f"{USERS}（里面没有 {'、'.join(more)}，容器却还在：不是现在用的那一份，例如较早的备份）") if more else None


def confirmed(site, items):
    """管理员确认过的，记下来，不再问。"""
    site.s.setdefault("sure", []).extend(items)
    used = load("settings.json")
    if typed({**used, "sure": site.s["sure"]}) == typed(site.s):        # 其他的都和生效的相同：确认的就是现在用的，其他命令马上也能用
        save("settings.json", {**used, "sure": site.s["sure"]})
    draft(site.s)


def routes(site):
    """登录路径有没有问题（只看 SSH 设定，不连接）。分不出是不是经过 Claude 服务器的，由管理员确认一次，记下来；那一段改了才再问。"""
    out, sure, servers = [], site.s.setdefault("sure", []), (site["jump"], site["claude"], site.old["gpu"])
    try:                                # 地址相同、但是走不同的路去的（例如两边内网的 10.0.0.12），不一定是同一台
        ends = {tuple(map(str, (c.get(k) for k in ("hostname", "port", "proxyjump", "proxycommand"))))
                for c in (resolve(server.target, site.config) for server in servers)}
        ways = {server: site.path(server.target)[1:] for server in servers if server.key != "claude"}
    except UNCLEAR as e:
        return [f"看不懂 ~/.ssh/config 里的设置：{e}"]
    if len(ends) < 3:
        return ["三个 SSH 别名里，有两个指到同一台"]
    unsure = [x for _, more in ways.values() for x in more if x not in sure]
    if unsure and not any(bad for bad, _ in ways.values()):
        say("  登录路径上的这几段，工具分不出是不是经过 Claude 服务器：")
        quote("\n".join(unsure))
        if not yes("  都查过了，不经过 Claude 服务器（新的、旧的都算）？"):
            return ["先查明上面这几段经过哪里，或改掉 ~/.ssh/config 里的写法"]
        confirmed(site, unsure)
    for server in servers:
        try:
            if server.key == "claude" or ways[server][0] or not set(ways[server][1]) - set(sure):       # 还没有问的，下次再说
                site.clear(server)
        except Halt as e:
            out.append(e)
    return out


def system(facts):
    """那台自己报的系统名称。和工具自己的话排在同一行，所以只收平常的字。"""
    return facts["os"][2] if re.fullmatch(r"[\w .()/+-]{1,40}", facts["os"][2], re.A) else "（系统名称不明）"


def recorded(site):
    """跳板机上装好的地址和设置里的不同时，说明有哪几项。记录里缺了东西的，没有可以比的：缺什么由 gap 说。"""
    state, have = site["jump"].facts["state"].get("jump", {}), {}
    if hollow("jump", state):
        return []
    done, direct = set(state.get("done", [])), state.get("direct")
    if "claude" in done:
        have["claude_from"] = state.get("claude")
    if "relay" in done and isinstance(direct, dict) and direct:
        have.update(gpu_from=direct.get("from"), gpu_to=direct.get("jump"), gpu_port=direct.get("port"))
    if "site" in done:
        have.update(claude_to=state.get("hop1"), claude_port=state.get("hop1_port"))
    diff = [f"{SETTINGS[k]}：装好的是 {v or '（没有记着）'}，设置里是 {site.s[k]}" for k, v in have.items() if parts(v) != parts(site.s[k])]
    return [Halt("装好的和设置不同。填错了就执行 setup --edit 改设置；地址真的改了，照 README 的「地址改了」做", "\n".join(diff))] if diff else []


def steady(site, key):
    """这台不应该变的东西，现在是怎样：{种类: {哪一个: 这一次启动的记号}}。没有读到的不在里面：不能当成一个都没有。"""
    have = site[key].facts["kept"]
    return {what: {str(k): str(v) for k, v in have[what].items()} for what in KEPT.get(key, ()) if what in have}


def unread(site, key):
    """steady 里应该有、这次没有读到的：[(哪一种, 没有执行成功的是哪一条命令)]。"""
    return [(what, str(site[key].facts["unread"].get(what, "/proc/sys/kernel/random/boot_id"))[:300]) for what in KEPT.get(key, ())
            if what not in steady(site, key)]


def untidy(site, key):
    """角色包的内容都对，只有这几样和现在传送的不同：最早的一版这样留下的。那台说的（见 PROBE）只认这两个词，别的不显示。"""
    with answers(key):
        return "和".join(x for x in ("权限", "旁边的 ZIP") if x in site[key].facts["untidy"])


def look(site, key):
    """这一台不合条件的地方：文字，或 Halt（附上那一台的原文）。"""
    f, out = site[key].facts, []
    state = f["state"].get(key, {})

    def need(good, text):
        if not good:
            out.append(text)
    need(f["root"], "sudo 没有取得 root 权限")
    need(key in ("gpu", "vm") or f["os"][0] == "ubuntu" and f["os"][1] in ("22.04", "24.04"),
         f"系统是 {system(f)}，要是 Ubuntu 22.04 或 24.04")
    need(f["systemd"] and f["python"] >= [3, 10], "要有 systemd 和 Python 3.10 以上")
    need(f["free"] > 300 << 20, "家目录所在的磁盘剩不到 300 MB")
    need(f["id"], "读不到 /etc/machine-id，看不出是不是同一台")
    lacks = gap(key, f)
    if lacks and (key in ("gpu", "vm") or lacks[0] == "不能用"):     # 跳板机和 Claude 服务器还没有装的、没有装完的，setup 会装
        out.append(mislaid(key, *lacks))
    if key != "vm" and f["pack"]:       # VM 上不同的，传送时会改名留着
        out.append(other_pack(site[key], f["pack"]))
    for what, why in unread(site, key):
        out.append(Halt(f"没有读到{what}现在是怎样，装完以后就没有东西可以比对。没有执行成功的是：", why))
    others = "、".join(NAMES.get(k, "Switch") for k in f["state"] if k != key)
    need(not others, f"这台已经设定成{others}，不能再当{NAMES[key]}")
    if key == "jump":
        need(not by_switch(state), "这台" + SWITCH)
        out += recorded(site)
    if key == "gpu":
        joined(site)                    # 只看读不读得懂，下面的 pasted、stale 也是；换了跳板机的，列在计划里
    if key == "vm":
        want = site["gpu"].facts["state"].get("gpu", {}).get("vm_hostkey")
        if (want or complete(site, "gpu")) and want not in site[key].keys:      # 只在装 VM 的时候记过一次；后来自己换过的，由管理员核对，同样的只问一次
            pair = "VM 的主机金钥：GPU 服务器" + (f"记着 {fingerprint(want)}，登录时核对过的是 {fingerprint(site[key].checked)}" if want else
                                          f"没有记着，登录时核对过的是 {site[key].checked}")
            if pair not in site.s.get("sure", []):
                mine = "、".join(fingerprint(x) for x in site[key].keys if x.startswith("ssh-ed25519 "))
                say(f"  VM 的主机金钥，{'和 GPU 服务器装 VM 时记下的不同' if want else 'GPU 服务器的进度记录里没有记着'}。这台 Mac 登录到的是 {mine or '（没有 ed25519 的）'}。\n"
                    f"  在 GPU 服务器执行这一条，看里面的 VM 现在用的：ssh-keyscan -t ed25519 {VM_LOGIN.split('@')[1]} 2>/dev/null | ssh-keygen -lf -")
                same = yes("  指纹相同" + "，是 VM 自己换过主机金钥" * bool(want) + "？")
                need(same, "Mac 登录到的 VM，不是这台 GPU 服务器里的那一个（SSH 主机金钥不同）")
                if same:
                    confirmed(site, [pair])
        out += filter(None, [no_register(site)])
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
    want = {n.rsplit("/", 1)[1]: sha for n, sha in packs()["claude"][2].items() if n.startswith("tp-gpu-kit/claude-side/")}
    return [n for n, sha in sorted(want.items()) if site["claude"].facts["files"].get(n) != sha]


def source(site, key):
    """从这台连到跳板机：主机金钥对不对、跳板机看到的来源是不是设置里的。返回来源；有问题时丢出 Halt。

    看来源的方法：从那台同时开几条连接，跳板机上哪个 IP 的连接数跟着多了、又跟着少了，就是它。
    同一时间刚好有用户连上或断开时，那一次看不清楚：要有两次看得清楚才算，最多看八次。"""
    s, name, n, rounds = site.s, NAMES[key], 4, []
    host, port, allowed = (s[f"{key}_{k}"] for k in ("to", "port", "from"))

    def count():
        with answers("jump"):
            r = site["jump"].call(COUNT, root=False)
            if r["error"]:
                raise Lost(f"跳板机上看不到现在有哪些连接，所以不知道{name}是从哪个 IP 连来的，状态未知。没有执行成功的是：", str(r["error"])[:300])
            return {ip: number(k) for ip, k in r["peers"].items() if re.fullmatch("[0-9A-Fa-f.:]{2,45}", ip)}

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
            raise Halt(f"{name}连不到跳板机的 {host}:{port}：看跳板机的云端防火墙有没有对 {allowed} 开放 SSH 端口，再看设置里的地址和端口。"
                       "那台实际的出口 IP，在它上面执行 curl -4 https://ifconfig.me 看",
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
    return site["gpu"].seen == LOOP


def shut_out(site, *kinds):
    """GPU 服务器用直连现在的设定和金钥，再登录跳板机一次：登录不了的那几条，和 ssh 说的。第一次断了、再试就好了的，不算登录不了，但是要说。"""
    r = site["gpu"].call(RELOGIN, *kinds)
    for k in kinds:
        if r["before"].get(k) and not r["found"][k]:
            explain(Halt(f"GPU 服务器用直连的金钥（{ {'users': '用户用的', 'admin': '管理用的'}[k]}）登录跳板机，第一次断了，马上再试一次就好了。"
                         "常常这样的话，看网络稳不稳。第一次说的：", "\n".join(map(str, r["before"][k]))), "    ")
    return {k: "\n".join(map(str, said)) for k, said in r["found"].items() if said}


def precheck(site):
    """只读，不改任何东西。全部通过才往下做。"""
    bad = 0

    def line(good, problems=(), who=""):
        nonlocal bad
        bad += len(problems)
        for p in problems:
            explain(p, f"  ✗ {who}")
        if not problems:
            say("  ✓ " + good)
    problems = routes(site)
    if problems:
        line("", problems)
        raise Halt("预检没有通过，还没有登录任何服务器" + unused())
    for key in ALL:
        if key == "vm" and not site["gpu"].facts:
            say("  ！VM 这次没有检查：要先处理好 GPU 服务器")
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
    twins = [f"{NAMES[a]}和{NAMES[b]}是同一台机器，或是从同一台复制出来的（机器标识或 SSH 主机金钥相同）。复制出来的，最简单的是用官方的系统镜像重新开其中一台"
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
        line("登录路径不经过 Claude 服务器，这台 Mac 的来源 IP 也和它不同")      # 见 Site.guard：不是的话，上面就登录不了
    if bad:
        raise Halt("预检没有通过，没有改任何东西" + unused())


# ---- 首次安装 ----

def deliver(server):
    """传送这一台的角色包。返回画面上显示的说明。"""
    r = server.call(PUT, server.home, server.folder, f"tp-{server.role}.zip", PACKS[server.role], root=False,
                    send={"zip": base64.b64encode(packs()[server.role][0]).decode()}, most=900)
    if "error" in r:
        raise Halt(f"{server.name}没有收下角色包", r["error"][:400])
    if r["done"] == "same":
        return "已经有了，内容相同"
    old = re.fullmatch(r"tp-gpu-kit\.old-[0-9-]{15}", r["old"])
    return "传送好了，内容核对相同" + (f"；旧的设定包移到 ~/{old[0]}" if old else "")


def renew(site, key):
    """GPU 服务器或 VM 装着的文件和这一版不同时，换成这一版。要换什么，由管理员看过再确认。"""
    server, gpu, half = site[key], key == "gpu", CONF / "vm-half"
    halfway = not gpu and half.exists()
    if halfway:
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
    if not gpu and (done or halfway):   # 这一步重启过的容器，是管理员同意的：记下新的启动时间，以后和这个比对
        half.unlink(missing_ok=True)
        server.probe()
        with answers(key):
            before, now = earlier(), steady(site, key).get("容器", {})
            old = before[key]["容器"]
            again = sorted(x for x in old if x in now and old[x] is not None and now[x] != old[x])
            old.update({x: now[x] for x in again})
        save("before.json", before)
        if again:
            say("    这几个容器重新启动过：")
            quote("、".join(again))
    say(f"  ✓ {pad(server.name)}" + ("换成这一版了" if done else "没有要换的文件"))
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
        lines += [f'    {name} "{x}"' for name in ("IdentityFile", "CertificateFile", "IdentityAgent", "IdentitiesOnly", "PKCS11Provider",
                                                   "SecurityKeyProvider")
                  for x in c.get(name.lower(), []) if name != "IdentityFile" or "%" in x or Path(x).expanduser().exists()]
    write_private(config, "\n".join([*lines, "Host *", f'    Include "{site.mine}"']) + "\n")
    write_private(known, f"tp-gpu-host {site.old['gpu'].checked}\ntp-gpu-vm {site.old['vm'].checked}\n")


def plan(site):
    """{哪一台: 会改什么}。已经装好、只要核对的是空的。"""
    s, version = site.s, {k: v[1] for k, v in packs().items()}
    kit = {k: f"传送 {version[site[k].role]} 的角色包" if site[k].facts["pack"] != "" else
           "角色包的权限改回来（现在别的账号也能改）" if site[k].facts["loose"] else "" for k in ALL}
    if s.get("installed") != FOLDER:    # 上次停在第 5 步的话，角色包传送了，装着的还没有换
        for k in ("gpu", "vm"):
            kit[k] += (kit[k] and "；") + "装着的和这一版不同时换成这一版，变更清单到时另外确认"
    elif (CONF / "vm-half").exists():
        kit["vm"] += (kit["vm"] and "；") + "上次换成这一版时换到一半，接着做完"
    more = {"jump": "" if complete(site, "jump") else f"新增账号 tp-relay、tp-direct、tp-tunnel 和用户入口的单元 tp-entry@；"
                                                      f"从 {s['claude_from']} 只能登录 tp-relay",
            "claude": "安装 /opt/tp-gpu", "gpu": "" if joined(site) else "新增直连的两个服务，WireGuard 不动", "vm": ""}
    if more["jump"] and (s.get("installed") or joined(site)[2:] and joined(site)[2] in site["jump"].keys):
        more["jump"] += "。它以前装好过，进度记录却不齐全了（重装过的本来就是这样）：以前登记的用户，之后要逐位再执行一次 add"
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
        raise Halt(f"{problem}\n    跳板机已经改收 GPU 服务器新的直连金钥。它还没有连回来的话，会一直再试：在跳板机处理好原因，它一两分钟内就自己连上，"
                   f"再执行一次 setup。看 GPU 服务器记着的{REASONS}", problem.said)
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
        lacks = gap("gpu", site["gpu"].facts)
        if lacks:                       # 它记着什么没有读到：不知道改接了没有
            raise mislaid("gpu", *lacks)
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
        unsure("断开以前，GPU 服务器上有程序没有执行成功：", e.lost)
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
    renew(site, "gpu")
    renew(site, "vm")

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
    s.pop("former", None)
    save("settings.json", s)
    say(f"    以后手工登录：ssh -F {CONF / 'ssh_config'} tp-gpu-host；VM 是 tp-gpu-vm")


def missing(kind):
    """选单项目的条件：脚本还没有印出这种代码。"""
    return lambda talk: f"TPGPU1-{kind}-" not in talk.text


def earlier():
    """安装前记下的。最早的一版写的是清单，没有启动的记号（None）；路由后面还会有 linkdown，现在的不记它（见 PROBE）。"""
    try:
        kept = {key: {what: {k.replace(" linkdown", ""): v for k, v in (x if isinstance(x, dict) else dict.fromkeys(x)).items()}
                      for what, x in kept.items()} for key, kept in load("before.json").items()}
        good = set(kept) == set(KEPT) and all(set(KEPT[key]) - {"开机"} <= set(x) for key, x in kept.items())
    except (AttributeError, TypeError):
        good = False
    if not good:
        raise damaged("before.json")
    return kept


def compare(site):
    """安装前记下的，和现在的比对：WireGuard 允许的地址、IPv4 路由、VM 和容器，还有两台和容器是什么时候启动的。返回有几处不同，或不能判断。

    没有读到的不算相同。有不同或没有读到时留着记录，之后每次检查都再比对，到管理员说查明了为止。"""
    bad, same, all_seen, blank = 0, [], True, False
    for key, kept in earlier().items():
        blank |= "开机" not in kept or any(mark is None for old in kept.values() for mark in old.values())      # 最早的一版没有记
        if site[key].uid is None:       # 登录不了，原因上面说过了
            bad, all_seen = bad + 1, False
            say(f"  ✗ {NAMES[key]}登录不了，没有和安装前的比对")
            continue
        try:
            with answers(key):
                site.open(key)
                unread, now = dict(site[key].probe()["unread"]), steady(site, key)
        except Halt as e:
            bad, all_seen = bad + 1, False
            explain(e, "  ✗ 没有和安装前的比对：")
            continue
        for what, old in kept.items():
            new = now.get(what)
            if new is None:
                bad, all_seen = bad + 1, False
                explain(Halt(f"{NAMES[key]}的{what}没有读到，没有和安装前的比对。没有执行成功的是：", str(unread.get(what, ""))[:300]), "  ✗ ")
                continue
            if what == "开机":
                if old != new:
                    bad += 1
                    say(f"  ！{NAMES[key]}在装的时候或装完以后，重新开机过")
                continue
            same.append(f"{what} {len(old)} 项")
            for word, items in (("少了", old.keys() - new.keys()), ("多了", new.keys() - old.keys()),
                                ("重新启动过", [x for x in old if old[x] is not None and new.get(x, old[x]) != old[x]])):
                if items:
                    bad += 1
                    explain(Halt(f"{NAMES[key]}的{what}和安装前不同，{word}：", "\n".join(sorted(items))), "  ！")
    if not bad:
        say("  ✓ 和安装前记下的相同：GPU 服务器的 WireGuard 允许的地址、IPv4 路由和 VM，VM 里在执行的容器（" + "、".join(same) +
            "）" + ("" if blank else "。两台没有重新开机，容器也没有重新启动（第 5 步你同意的不算）"))
    if blank and all_seen:
        now = [f"{x} {mark.split()[-1][:19]}" for x, mark in sorted(steady(site, "vm")["容器"].items())]
        explain(Halt("两台有没有重新开机、容器有没有重新启动过：旧记录未保存启动信息，无法判断，状态未知。要查的话，两台各执行 uptime -s 看"
                     "是什么时候开机的；容器现在这一次的启动时间（UTC）是：", "\n".join(now) or "（没有容器）"), "  ！")
    if not (bad or blank) or all_seen and yes(f"  {'这些不同都查明了，是正常的' if bad else '看过了，没有问题'}？选 y 以后就不再比对。"):
        (CONF / "before.json").unlink()
        return 0
    return bad + blank


def setup(site, args):
    head(2, "预检（只读，不改任何东西）")
    precheck(site)
    head(3, "计划")
    todo, mend = plan(site), {k: x for k in ALL if (x := untidy(site, k))}
    for key in ALL:
        mended = f"补好角色包的{mend[key]}，内容不变" if key in mend else ""
        say(f"  {pad(NAMES[key])}{'；'.join(x for x in (mended, todo[key]) if x) or '已经装好，只核对'}")
        if key in ("claude", "gpu") and another(site, key):
            quote(f"原来的跳板机：{another(site, key)[1]}")
            if key == "gpu" and site[key].facts["undone"]:
                say("    上次没有换成，经过是：")
                quote("\n".join(map(str, site[key].facts["undone"][1:])))
    if args.check_only:
        say(f"\n预检通过，没有改任何东西{unused()}。")
        return 0
    if (any(todo.values()) or mend) and not yes("\n开始？"):
        raise Quit("没有开始，没有改任何东西" + unused())
    adopt(site)
    if any(todo.values()):
        if (CONF / "before.json").exists():
            earlier()                   # 坏了的话停在这里，不要装到一半才发现
        else:
            save("before.json", {k: steady(site, k) for k in KEPT})
        install(site)
    elif mend:                          # 装着的都不用动：只做传送那一步，它会补好
        head(4, "传送角色包")
        for key in mend:
            said = deliver(site[key])
            with answers(key):
                site[key].probe()
            if untidy(site, key):
                raise Halt(f"{NAMES[key]}的角色包没有补好：{untidy(site, key)}")
            say(f"  ✓ {pad(NAMES[key])}{said}，{mend[key]}补好了")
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
LACKING = "没有确认是好的："
# 脚本为了检查而执行、平常都会成功的命令（后面接着结束码）：没有成功的话，它们要看的就是不知道。
# is-active 的 1 是没有问到，3、4 才是没有在执行
READS = re.compile(r"((\S*/)?(docker|virsh|ss|ps|ip|wg|journalctl|sshd -T|systemctl (show|list-units))\s.*|systemctl is-active\s.*\s1)")
# 每次检查都一定会执行的检查程序（角色包里的名称）。它们正常时有的不印字，被系统强制结束时也不印：看的是结束码
OWN = {"jump": ["relay/setup-relay.sh"], "gpu": ["host/vm-firewall.sh", "host/tp-vm-check.py"],
       "vm": ["container/firewall.sh", "container/check-containers.py"]}
# 除了「！」「✗」开头的行，这几种也表示有问题（正常时不会印出来）：各个检查程序自己的话，例如「python3: can't open file」
DIFFERS = "要換成這一版的話選"
# 要看进度记录才核对得了的
NEEDS = {"jump": "装好的地址和设置是不是相同", "claude": "它记着的是不是现在这台跳板机", "gpu": "直连接到的是不是现在这台跳板机", "vm": "设定步骤有没有做完"}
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
    if not there and site.s.get("installed") and complete(site, key):       # 装好过的一定有这一项。整份没有读到的，findings 说过了
        own.append(f"设定脚本的进度记录里没有记着它接到哪一台跳板机，所以没有核对{NEEDS[key]}，状态未知。执行 setup，它会重新记下来，开着的连接不会断")
    if key == "claude":
        if there and site["jump"].uid is not None:
            source(site, key)
        return
    new, phase = facts["change"]
    if new == phase == "wait":
        own.append("产生了新的直连金钥，跳板机还没有改收，用的还是原来的。执行 setup 换上")
    up = [k for k, name in (("users", "同事用"), ("admin", "管理用")) if f"✓ {name}的連線：連上跳板機了" in text]
    if up and len(facts["boot"]) != 2:
        own.append(Halt("没有查到直连的两个服务是不是设成开机时启动，状态未知。没有执行成功的是：", str(facts["unread"]["boot"])[:300]))
    elif up and facts["boot"] != ["enabled"] * 2:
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


def start_by_hand(users):
    """在 VM 里启动这几位用户的容器，其他的不动。服务停着时不能这样启动：防火墙是由它先套用的。"""
    return ("sudo sh -c 'cd /srv/tp-gpu/build && systemctl is-active tp-gpu.service && docker compose up -d "
            + " ".join(f"tp-gpu-user{number(u['n'])}" for u in users) + " && python3 -I check-containers.py --stop'\n"
            "    印出 inactive 的话，是所有容器都停着：改用 VM 脚本的选单「重新啟動容器」启动")


def tenants(site, found, own):
    """VM 的脚本自己不会说的：登记不见了，或有容器停着。返回去掉误报的 found：还没有用户时，它不启动容器的服务，却说成有问题。"""
    f, unknown = site["vm"].facts, no_register(site)
    own[:0] = filter(None, [unknown])
    if unknown or f["users"] is None:
        return found
    users = [u for u in f["users"] if u["active"]]
    if not users:
        own[:] = [x for x in own if not str(x).startswith(LACKING + "容器的服务，")]
        return [x for x in found if x != "！tp-gpu.service：沒有在執行"]
    off = [u for u in users if not u["provisioning"] and f"tp-gpu-user{number(u['n'])}" not in f["kept"].get("容器", [])]
    if off and "容器" in f["kept"]:     # 没有读到的，findings 已经列出来了
        own.append(Halt(f"这几位用户的容器停着，他们现在连不上。先看是谁停的，再登录 VM 启动：\n      {site['vm'].by_hand}\n      "
                        + start_by_hand(off).replace("\n", "\n  "), "\n".join(str(u["name"]) for u in off)))
    return found


def findings(site, server, talk):
    """这一台要处理的：(脚本的原文, 工具自己看出来的)。检查以后再读一次这台的状态，读到了的话放在 talk.facts。"""
    key, own, talk.facts = server.key, [], None
    by_hand = f"{server.by_hand}，进 {os.path.dirname(server.script)}，执行 sudo python3 -I {SCRIPTS[key]} {key}"
    found = warnings(talk.text)
    seen = set(found)
    found += [x for x in talk.text.splitlines() if TROUBLE.match(x) and x not in seen]
    if talk.stuck or talk.menu:
        own.append("角色包不是这个工具认得的那一版，这次没有检查，状态未知" if not talk.trusted else
                   "另一个设定脚本还开着，这次没有检查，状态未知" if OTHER in talk.text else
                   "还没有装完，脚本停在上面这个提问" if talk.stuck else "脚本还没有到选单就结束了，所以没有检查，状态未知")
        found += [talk.stuck] if talk.stuck else [] if found else talk.text.rstrip().splitlines()[-8:]
        lost = []
    else:
        lacking = [what for what, line in SOUND[key].items() if line not in talk.text]
        own += [f"{LACKING}{'、'.join(lacking)}，状态未知。那台说了什么，看完整的记录"] * bool(lacking)
        own += ["脚本没有正常结束，没有检查完，状态未知。原因看完整的记录"] * bool(talk.end and not found and not lacking)
        lost = [f"{x}（脚本这次没有执行它，状态未知）" for x in OWN.get(key, ()) if x not in [y["own"] for y in talk.ran]]
    lost += [failure(x) for x in talk.ran if x["own"] and failure(x)]
    if lost:
        own.append(Halt("这些检查没有通过，或没有执行成：", "\n".join(lost)))
    if talk.odd:
        own.append(Halt("有开着的用户登录，不知道是用哪一把金钥登录的，状态未知：日志里已经没有登录时的记录，授权清单后来又改过。"
                        "可能是移除用户、换金钥时没有断开的。照 README 第 9 节的表查明是谁的：", "\n".join(x for x, _ in talk.odd)))
    if talk.blind:
        own.append(Halt("没有查成现在有哪些用户登录着，状态未知：", talk.blind))
    lost = dict.fromkeys(failure(x) for x in talk.ran if reads(x))
    if lost:
        own.append(Halt("脚本有命令没有执行成功，它们要看的状态未知" + "。上面说的问题不一定是真的，先不要照着改" * bool(found) + "：", "\n".join(lost)))
    try:
        with answers(key):
            if any(BLOCKED in x for x in found):
                r = server.call(LIMITS, *(x.split("/")[0] for x in site.s["claude_from"].split(",")))
                found = [x for x in found if BLOCKED not in x or any(x != ["allowusers tp-relay"] for x in r["limits"])]
                if r["error"]:
                    own.append(Halt("没有查到从 Claude 服务器登录时，sshd 实际生效的设定，状态未知。没有执行成功的是：", str(r["error"])[:300]))
            talk.facts = server.probe()
            lacks = gap(key, server.facts)
            if lacks and (lacks[0] == "不能用" or not (talk.stuck or talk.menu)):        # 到得了选单的，是装好的
                own.append(Halt(f"设定脚本的进度记录{lacks[0]}，所以没有核对{NEEDS[key]}，状态未知。再执行一次 check；还是一样的话，先登录那台查明，"
                                "有备份就放回去：", lacks[1]))
            own += [Halt(f"没有读到{what}现在是怎样，状态未知。没有执行成功的是：", why) for what, why in unread(site, key)]
            if key == "jump":
                own += recorded(site)
            elif key != "vm":
                comes_back(site, key, talk.text, own)
            if key == "gpu" and not server.facts["guard"]:
                own.append(Halt("没有查到每分钟一次的检查（tp-vm-guard.timer）有没有开着，状态未知。没有执行成功的是：",
                                str(server.facts["unread"]["guard"])[:300]))
            elif key == "gpu" and server.facts["guard"] != "active":
                own.append("每分钟一次的检查（tp-vm-guard.timer）停着：防火墙的规则不见了，不会自己补回。登录那台执行 "
                           "sudo systemctl enable --now tp-vm-guard.timer")
            if key == "vm":
                found = tenants(site, found, own)
    except Halt as e:
        own += [e, "所以其余的没有检查完，状态未知" + f"，包括{NEEDS[key]}" * (talk.facts is None)]
    if key == "vm" and (CONF / "vm-half").exists():
        own.append("上次换成这一版时换到一半停下了：映像可能还没有重建，容器可能还没有重启。执行 setup，照它的说明做完")
    if any(x.startswith(PUT_BACK[0]) for x in found):
        own.append("这条限制不见了或被改过，脚本每次启动都会补回。先查明是谁改的")
    elif any(x.startswith(PUT_BACK[1]) for x in found):
        own.append("上次没有确认 sshd 载入了这条限制，这次补做了")
    if any(str(x) == NO_REGISTER for x in own):         # 先放回登记。下面两种都要执行它的脚本，这时不能执行
        return found, own
    if any(DIFFERS in x for x in found):
        own.append(f"装着的文件和这一版不同：被改过，或上次没有换完。要换的话：{by_hand}，照上面说的选")
    if talk.offers:
        own.append(Halt(f"脚本提议修复，这次没有做。要做的话：{by_hand}，选「{CHECKS[key]}」", "\n".join(talk.offers)))
    return found, own


def apart(site):
    """登录到的跳板机、GPU 服务器和 VM 不是同一套时，说明哪里不对；没有问题是空的。另一套的角色包可能是同一版，用户却是别人的。"""
    with answers("jump"):
        mine = (site["jump"].facts["state"]["jump"].get("direct") or {}).get("hostkey")
        if not mine:
            return "跳板机的进度记录里没有直连的 GPU 服务器：还没有设定直连，或记录不完整。没有核对，状态未知。执行 setup"
        if mine not in site["gpu"].keys:
            return ("跳板机登记的 GPU 服务器，不是现在登录到的这一台（SSH 主机金钥不同）。先看是不是哪个 SSH 别名指到了另一套；"
                    "是 GPU 服务器重装过的话，执行 setup")
    # setup 时核对过，就是这台 GPU 服务器记着的那个 VM（见 look、write_route）
    if not on_record("tp-gpu-vm", CONF / "known_hosts") & set(site["vm"].keys):
        return "登录到的 VM，不是 setup 时核对过的那一个（SSH 主机金钥不同，或还没有核对过）。先执行 setup"
    return ""


def people(site):
    """跳板机和 VM 的登记对得上吗：({怎么了、接着做什么: [名称…]}, 现在这台跳板机还没有登记的 [名称…])。

    没有登记的，是还没有从旧的那台换过来，或跳板机重装过、换过一台。"""
    with answers("jump"):
        here = dict(site["jump"].facts["state"]["jump"].get("users") or {})
        here = {str(k): {**v, "removing": dict(v.get("removing") or {})} for k, v in here.items()}
    found, waiting, there = {}, [], {x["name"]: x for x in site["vm"].facts["users"] if x["active"]}
    for name in sorted({*here, *there}):
        j, v = here.get(name), there.get(name)
        stopped = j and j.get("removing")
        half = [k for k in ("close", "cut", *["open"] * bool(j)) if v and name in marked(k) and fingerprint(v["key"]) == marked(k)[name]]   # add 停在一半
        new = "close" in half           # VM 里换好了，连线码还没有给过
        if stopped:
            what = ("换金钥换到一半。再执行一次 add，贴这次的同事码" if stopped.get("rekey") else
                    "移除到一半。再执行一次 remove" if name in marked("remove") else        # 不是用 remove 做的，容器可能还有人在用
                    "在跳板机的选单移除到一半。在那里再选一次「移除同事」，会接着做；容器也要移除的，才执行 remove")
        elif j and not j.get("entry"):
            what = "登记了，还没有开通。再执行一次 add，贴同一个同事码。" + (
                "VM 里已经换成新的金钥：用原来的不能再登录，以前登录的连接还没有确认都断开，可能还能用。"
                "从旧的那台换过来、现在不换了的，照 README 第 3 节「要退回旧的那台」做" if new else
                "不要了的话：全新的用户执行 remove；本来就在用容器的，在跳板机的选单选「移除同事」，remove 会连容器一起移除")
        elif v and v["provisioning"]:
            what = "容器还没有建好。再执行一次 add，贴同一个同事码"
        elif not j and name in marked("remove"):
            what = "移除到一半：跳板机上已经没有他的登记，容器还没有移除。再执行一次 remove；不移除了，就在它问的时候选 n"
        elif not j and new:
            what = ("跳板机上没有登记，VM 里却已经换成新的金钥：对方现在新旧两边都不能再登录，以前登录的连接还没有确认都断开，可能还能用。执行 add，贴新的同事码；"
                    "从旧的那台换过来、现在不换了的，照 README 第 3 节「要退回旧的那台」做")
        elif half:
            what = "add 停在一半：以前登录的连接还没有确认都断开，或工具还没有印出连线码。再执行一次 add，贴同一个同事码（后来手工做完的也一样）"
        elif not j:
            waiting.append(name)
            continue
        elif not v:
            listed = "容器" in site["vm"].facts["kept"] or "containers" in site["vm"].facts
            what = "跳板机上开通了，VM 里没有他的容器。不要了就执行 remove，要接着用就执行 add" if listed else (
                "跳板机上开通了，VM 的登记里没有他。Docker 没有回答，不知道有没有他的容器，状态未知。处理好上面 VM 的问题，再执行一次 check")
        elif any(j.get(k) != v[k] for k in ("key", "port", "hostkey")):
            what = "跳板机和 VM 记的金钥、端口或容器的主机金钥不同。执行 add，贴本人现在用的同事码"
        else:
            continue
        found.setdefault(what, []).append(name if USER.fullmatch(name) else "（名称看不懂）")
    return found, waiting


def registers(site, talks):
    """跳板机和 VM 登记的用户对不对得上：显示要处理的。没有核对成的也算，不能当成对得上。返回 (有几处, 现在这台跳板机还没有登记的 [名称…])。"""
    jump, line = talks.get("jump"), f"  ！{pad('用户')}"
    with answers("jump"):
        how = gap("jump", jump.facts) if jump and jump.facts else None
        if not site.s.get("installed") and "jump" in talks and (not jump or how and how[0] != "不能用"):
            return 0, []                # 这台 Mac 还没有装好过，看得出跳板机也还没有装（完）：没有登记可以核对，要做什么上面说过了
        lacks = [] if how == [] else ["跳板机"]
    with answers("vm"):
        lacks += [] if talks.get("vm") and talks["vm"].facts and site["vm"].facts["users"] is not None and not no_register(site) else ["VM"]
        if not lacks:
            other = apart(site)
            found, waiting = people(site) if not other else ({}, [])
            if found or other:
                say(line + (other or "有没做完的，或跳板机和 VM 的登记对不上的："))
            for what, names in found.items():
                say(f"      {'、'.join(names)}：{what}")
            return int(bool(found or other)), waiting
    say(f"{line}跳板机和 VM 的登记没有核对，状态未知：{'和'.join(lacks)}的登记没有读到，或不能用，原因在上面")
    seen = [x for x in jump.text.splitlines() if x.startswith("等開通碼的同事：")] if jump else []
    if seen:
        say("      跳板机的脚本检查时提到的，也没有和 VM 核对过：")
        quote("\n".join(seen))
    return 1, []


def examine(site):
    """四台依次执行脚本自己的检查。每台一行结论，有问题的才展开。返回有几台要处理。"""
    global UNTIL
    bad, talks, waiting = 0, {}, []
    for key, item in CHECKS.items():
        if key == "vm" and site["gpu"].uid is None:
            bad += 1
            explain("VM 要经过 GPU 服务器登录，这次没有检查，状态未知")
            continue
        UNTIL = time.monotonic() + LONGEST
        try:
            with answers(key):
                site.open(key)
                # 进度记录要齐全，才执行脚本：检查的时候不接着装，也分得出记录不见了和还没有装。这台 Mac 还没有装好过的话，
                # 跳板机和 Claude 服务器本来就可能还没有装完；GPU 服务器和 VM 要先装好，才过得了预检、有设置
                steps = STEPS[key] if site.s.get("installed") or key in ("gpu", "vm") else ()
                talk = Talk(site[key], menu=[item], strict=False, ask=False, logins=key == "jump", steps=steps)
                found, own = findings(site, site[key], talk)
                talks[key] = talk
        except Halt as e:
            bad += 1
            if isinstance(e, Bare):
                talks[key] = None
            explain(e)
            say(f"    {NAMES[key]}这次没有检查完，状态未知" + "。其他几台记着的是不是它、现在连不连得到它，也没有核对" * (
                key == "jump" and site[key].uid is None))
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
    try:
        more, waiting = registers(site, talks)
        bad += more
    except Halt as e:
        bad += 1
        explain(e, f"  ！{pad('用户')}登记没有核对完，状态未知。")
    if waiting:
        say("  VM 里有容器、现在这台跳板机没有登记的用户，走直连要先登记（README 第 3 节）：")
        quote("、".join(waiting))
    if site.lost and site["jump"].uid is not None:      # 跳板机也登录不了的话，先处理它
        bad += 1
        say(f"  ！{pad('这台 Mac')}经直连登录不了，原因在上面。和内网隔离以后只剩这条路：执行 setup，它会重新设好，再确认一次")
    if (CONF / "before.json").exists():
        try:
            bad += compare(site)
        except Halt as e:
            bad += 1
            explain(e, "  ！没有和安装前的比对：")
    return bad


def check(site, args):
    say("检查四台（工具不做修复。各台的脚本自己会补回或清理几样小东西，见 README 第 5 节）")
    return 1 if examine(site) else 0


# ---- 用户 ----

def ready(site, key):
    """跳板机或 VM 装好了，放着的角色包也和这一版完全相同，才能加、移除用户。返回它登记的用户。"""
    site.open(*(("gpu", "vm") if key == "vm" else (key,)))
    with answers(key):
        facts = site[key].probe()
        lacks = gap(key, facts)
        if lacks and lacks[0] != "不能用" and key == "jump" and not site.s.get("installed"):
            raise Halt("跳板机还没有装好这一版：先执行 setup。急着移除用户的话，先到他们现在用的那台跳板机，照它的手册移除", lacks[1])
        if lacks:
            raise mislaid(key, *lacks)
        wrong = (Halt(f"{NAMES[key]}上没有角色包（~/{os.path.dirname(site[key].script)}）：执行 setup 再传一次") if facts["pack"] is None else
                 other_pack(site[key], facts["pack"]) if facts["pack"] else loose_pack(site[key], facts["loose"]) if facts["loose"] else
                 no_register(site) if key == "vm" else None)
        if wrong:
            raise Halt(f"{wrong}" + (f"。急着移除用户、setup 又过不了预检的话，这一台的可以单独传：python3 distribute.py --target jump={site[key].target}"
                                     if key == "jump" else ""), wrong.said)
        return list(facts["users"]) if key == "vm" else dict(facts["state"]["jump"].get("users") or {})


def container(site, user):
    """VM 里这位用户的容器现在怎样：(有没有, 有没有在执行, [(执行了多久, 里面的程序)…])。看不到就停下，不当成没有。"""
    with answers("vm"):
        r = site["vm"].call(TASKS, f"tp-gpu-user{number(user['n'])}")
        if "error" in r:
            raise Halt("VM 里的 Docker 没有回答，看不到容器现在怎样", str(r["error"])[:400])
        return bool(r["there"]), bool(r["on"]), [(str(a), str(b)) for a, b in r["programs"]]


def running(site):
    """VM 里有哪些容器在执行，要读得到：不然登记里没有这位用户，也分不出是真的没有，还是登记不是现在用的那一份（见 no_register）。"""
    why = dict(unread(site, "vm")).get("容器")
    if why:
        raise Halt("VM 里的 Docker 没有回答，看不到容器现在怎样，没有办法核对登记是不是现在用的那一份", why)


def logged_in(site, name, n, key, act, *named):
    """他的容器里开着的连接，见 CLOSE：({old、unsure、sure、new: {是这样的那几条}}, {这次断开了的}, 为什么有看不出来的)。
    看不到，或该断的没有断开，就停下。"""
    with answers("vm"):
        r = site["vm"].call(CLOSE, number(n), " ".join((act, *sorted(named))), f"{key} tp:{name}")
        if "error" in r or r["left"]:
            raise Halt(f"没有确认 {name} 换金钥以前登录的连接都断开了：旧的 Claude 服务器上开着的，可能还能用。所以先不开通" if act != "look" else
                       f"看不到 {name} 的容器里现在开着哪些连接，状态未知。没有改任何东西",
                       str(r.get("error") or f"{number(r['left'])} 条断不开")[:400])
        return {how: {x for x, k in r["links"].items() if k == how} for how in ("old", "unsure", "sure", "new")}, set(r["cut"]), str(r["why"])[:400]


def add(site, args):
    code, u = read_code("USER")
    name, key = str(u.get("name")), str(u.get("key"))
    try:
        finger = fingerprint(key)
    except (ValueError, IndexError):
        raise Halt("同事码里的金钥不对，请本人重新产生一次") from None
    if not USER.fullmatch(name):
        raise Halt("同事码里的名称不能用：只收英文、数字和 . _ -，最多 32 个字。请本人重新产生一次")
    known, users, other = ready(site, "jump"), ready(site, "vm"), apart(site)
    if other:
        raise Halt(other)
    first = not (known.get(name) or {}).get("entry") or name in marked("open")          # 现在这台跳板机还没有给他开通过，或上次停在开通那一步
    with answers("vm"):
        mine = next((x for x in users if x["name"] == name), None)
        near = [x["name"] for x in users if x["name"] != name and x["name"].lower() == name.lower()]
        there = mine and mine["active"]
        half, new = there and (mine["provisioning"] or not mine["hostkey"]), there and mine["key"] != key
        n, port, was = (number(mine["n"]), number(mine["port"]), fingerprint(mine["key"])) if there else (0, 0, "")
        waiting = sorted(x["name"] for x in users if x["active"] and x["name"] not in known)
        if not there:
            running(site)
    ours = marked("close").get(name) == finger              # VM 里的金钥是上次由这个工具换上的，还没有确认旧的连接都断开
    again = marked("cut").get(name) == finger               # 不是由它换上的，上次的 add 停在确认都断开以前
    say(f"\n  名称  {name}\n  指纹  {finger}")
    if not mine:
        say("  新用户：会建立新的容器")
        if waiting:
            say("    从旧的那台换过来的，名称要和原来的完全相同，才接得回原来的容器。还没有换过来的有：")
            quote("、".join(waiting))
    elif not there:
        say("  以前移除过，文件还留着：等一下会问要不要接回原来的容器和文件")
    elif mine["key"] == key:
        say("  已经有这位用户的容器，金钥也相同：接着做没做完的，或再拿一次连线码")
        if name not in known and not ours:
            say("  ！跳板机上没有这位用户。跳板机重装过、换过一台，或移除过又回来的，本来就是这样。现在才从旧的 Claude 服务器换过来、也没有在 VM 手工换过金钥的，\n"
                "    不应该相同：对方把原来的金钥也复制过来了，旧的那台以后照样连得上。先选 n，请对方照 手冊-用戶.md 的「換金鑰」产生新的，再贴新的同事码")
    else:
        say(f"  已经有这位用户的容器，金钥不同（原来的指纹 {was}）：换到新的 Claude 服务器，或换了金钥。等一下会问要不要换")
    if near:
        say(f"  ！已经有只差大小写的名称：{'、'.join(near)}。是同一个人的话，请本人先执行 python3 -I /opt/tp-gpu/install-tp.py --remove，"
            "再用原来的名称从头做，否则会多一个容器")
    kept = f"。没有改任何东西，{name} 原来怎么用的，现在照旧"
    stuck = Halt(f"{name} 的容器上次没有建好，记着的是另外的金钥，VM 的脚本不会替换。先执行 remove {name}（文件选不删），再执行 add")
    if half and new:
        raise stuck
    if there and not half and not container(site, mine)[1]:
        raise Halt(f"{name} 的容器没有在执行{kept}。先登录 VM 启动它，再执行一次 add：\n    {site['vm'].by_hand}\n    {start_by_hand([mine])}")
    if new:                             # 一换金钥，旧的那台就进不来了：先确认新的这条路走得到他的容器
        with answers("jump"):
            there_now = site["jump"].call(SCAN, LOOP, OFFSET + port, root=False)["keys"]
        if mine["hostkey"] not in there_now:
            raise Halt(f"现在从跳板机连不到 {name} 的容器，所以先不换金钥{kept}。" + (
                "连到的不是这个容器（SSH 主机金钥不同）" if there_now else "多半是直连没有接上") + "：执行 check 看原因，处理好以后再执行一次 add")
    # 他的容器里现在开着的连接，一条一条记（见 CLOSE 的 tag）：两次看之间，登录的记录可能轮换掉，只看条数分不出是不是同一条。
    # alien：看到过是用别的金钥登录的；fine：看到过确定是用这一把登录的，以后看不出来了也还是；odd：看不出来的，cut 是其中要断开的，
    # stay 是管理员选了留着的。cut 是在看不出来的时候决定的：有一次看得出来、留着了（proved），那个决定就不再算数
    alien, fine, odd, cut, stay, left, why = set(), set(), set(), set(), set(), set(), ""

    def settle_odd():
        """看不出是用哪一把金钥登录的那几条，由管理员决定。"""
        (cut if yes(f"  看不出是哪一把金钥的 {len(odd)} 条，也一起断开？金钥没有换过的选 n，照旧留着；换过、不确定都断开了的选 y，\n"
                    "  开着的终端和正在执行的 tp run 跟着停，文件和 tp bg 的任务不受影响。") else stay).update(odd)
    if there and not half and not new:  # 金钥没有换：正在用的连接不动，只断开用别的金钥登录、还开着的
        links, _, why = logged_in(site, name, n, key, "look")
        alien, odd, fine = links["old"], links["unsure"], links["sure"]
        if alien:
            say(f"  ！他的容器里有 {len(alien)} 条开着的连接，是用别的金钥登录的（在 VM 手工换过金钥，或上次换到一半）：这次会断开。\n"
                "    用现在这把金钥登录的不受影响")
        if odd and ours:
            cut |= odd
            say(f"  ！他的容器里{'另外' if alien else ''}有 {len(odd)} 条开着的连接，看不出是用哪一把金钥登录的，也会断开："
                "金钥是上次由这个工具换的，还没有确认旧的都断开")
        elif odd:
            explain(Halt(f"他的容器里有 {len(odd)} 条开着的连接，看不出是用哪一把金钥登录的，状态未知：", why), "  ！")
            say("    等一下会问要不要一起断开" + "。上次的 add 没有做完，还没有确认该断的都断开：可能就是这几条，不确定就选 y" * again)
    told = set(odd)                     # 开始以前说过的
    if not yes("\n和本人核对过名称和指纹了，开始？"):
        raise Quit("没有开始，没有改任何东西")
    if odd and not ours:
        settle_odd()
    if (alien or cut) and not ours:
        mark("cut", name, finger)       # 从这里到确认都断开了为止：停在中间的话，check 会说

    say("\n1/3 跳板机：登记")
    talk = Talk(site["jump"], menu=["登記同事"], codes={"USER": code})
    code, a = talk.code("APPLY")
    agree("APPLY", 名称=a["name"] == name, 金钥=a["key"] == key)
    if half and mine["tunnel"] != a["tunnel"]:
        raise stuck
    say("2/3 VM：准备容器")
    if new:
        mark("close", name, finger)
    # 跳板机刚问过换不换金钥、答了 y 的，VM 问的是同一件事
    talk = Talk(site["vm"], ANSWERS["create"] + ANSWERS["rekey"] * bool(talk.given.get("jp_register")), ["新增同事"], {"APPLY": code})
    code, g = talk.code("GRANT")
    agree("GRANT", 名称=g["name"] == name, 金钥=(g["key"], g["tunnel"]) == (key, a["tunnel"]))
    if there:                           # 原来就有的容器：换过金钥的话，以前登录好的连接还开着。都弄清楚了，才往下开通
        replaced, ended, proved = new or ours or "已經換成新的金鑰" in talk.text, set(), set()
        if replaced and not (new or ours):
            mark("cut", name, finger)
        while True:                     # 由这次换的：他还没有拿到连线码，看不出来的也都断开。不是的话，只断开用别的金钥登录的，和管理员说过要断开的
            links, gone, why = logged_in(site, name, n, key, "unsure" if new else "old", *alien, *(x + "?" for x in cut))
            alien, fine, ended = alien | links["old"], fine | links["sure"], ended | gone
            known = cut & (links["sure"] | links["new"])        # 说过断开的，这一次看得出来、留着了
            proved, cut = proved | known, cut - known
            left = links["unsure"] - gone - fine
            odd = left - stay
            if not odd:
                break
            if not (new or ours):
                mark("cut", name, finger)
            unsaid = "开始以前没有说过这几条，" * (not odd & told)
            explain(Halt(f"他的容器里有 {len(odd)} 条开着的连接，现在看不出是用哪一把金钥登录的，状态未知。{unsaid}所以先不开通：", why), "  ！")
            settle_odd()
        mark("cut", name)
        by_hand, replaced = not replaced, replaced or bool(alien)
        if ended and replaced and not left:
            say("  ✓ 换金钥以前登录的连接都断开了，旧的金钥进不来")
        else:
            for which, what in ((ended & alien, "用别的"), (ended - alien, "看不出是用哪一把")):
                if which:
                    say(f"  ✓ {what}金钥登录的 {len(which)} 条连接断开了")
        if stay & ended:
            say(f"  ！你选了留着的 {len(stay & ended)} 条，后来看得出是用别的金钥登录的，也断开了")
        if proved := proved & (links["sure"] | links["new"] | links["unsure"] & fine):
            say(f"  ✓ {'开始前' if proved <= told else '先前'}看不出来的 {len(proved)} 条，现在看得出是用这一把金钥登录的，留着")
        if left:
            say(f"  ！照你选的，留着 {len(left)} 条看不出是用哪一把金钥登录的，状态未知")
    say("3/3 跳板机：开通")
    if there and first:
        mark("open", name, finger)
    talk = Talk(site["jump"], ANSWERS["grant"], ["開通同事"], {"GRANT": code})
    code, c = talk.code("ACCESS")
    agree("ACCESS", 名称=c["name"] == name, 金钥=c["key"] == key, 容器的主机金钥=c["hostkey"] == g["hostkey"])
    if "主機金鑰和開通碼裡的相同" not in talk.text:
        raise Halt("跳板机没有确认连得到这个容器")
    say("  ✓ 从跳板机连得到这个容器，主机金钥相同")
    for kind in ("remove", "close", "cut", "open"):
        mark(kind, name)
    if there and first:                 # 旧的那台还进不进得来：金钥换过、旧的连接也都断开了，才说得出进不来。不是由这里换的，不知道旧的那台有没有现在这一把
        say(("    从旧的那台换过来的话：" if replaced else
             "    只是重新登记的（跳板机重装过、换过一台），或全新的用户，到这里就好了。现在才从旧的那台换过来的话：")
            + f"原来那台跳板机上还有 {name} 的登记，" + (
            "金钥没有换过的话，对方在旧的 Claude 服务器上仍然连得上。要断的话，马上" if not replaced else
            f"用旧的金钥不能再登录，但是上面留着的 {len(left)} 条，可能就是旧的 Claude 服务器上开着的，还能用。马上" if left else
            "用原来的金钥已经进不了这个容器（对方把现在这一把也放在旧的 Claude 服务器上的话，那台仍然连得上）。用新的确认好了，再" if by_hand else
            "已经进不了这个容器。用新的确认好了，再")
            + "到那台的选单选「移除同事」。只做这一步：VM 上的容器正在用，不要移除，也不要用这里的 remove")
    say(f"\n把下面这一行交给 {name}，只经确认过是本人的渠道。对方在 Claude 服务器上再执行一次同一条命令，问连线码时贴上就能用：\n")
    print(code + "\n", flush=True)
    if shutil.which("pbcopy") and yes("放进剪贴板？"):
        subprocess.run(["pbcopy"], input=code.encode())
    if left:
        explain(Halt(f"{name} 的容器里还有 {len(left)} 条开着的连接，看不出是用哪一把金钥登录的，状态未知，没有断开。" + (
            "金钥换过，要断开它们就" if replaced else "金钥换过的话，") + "再执行一次 add，贴同一个同事码，问到时选 y：", why), "  ！")
        return 1
    return 0


def revoke(site, name, kept):
    """在跳板机上撤销他的授权、入口和连接。True：查实撤销了；False：查实没有他的登记，也没有以前留下的入口和登录。
    其他的都是不能确认，停在这里：他可能还连得上，VM 上的容器不能动。
    kept：VM 里还有他的记录。他的号码（也就是入口）没有分给别人，所以连着别人入口的登录多半不是他的：显示出来，不停下。
    没有他的记录就难说：移除时连文件一起删掉的，号码会分给下一位新用户。"""
    none, lost = rf"^(?:這台沒有 {re.escape(name)} 的登記：|（還沒有登記任何人）$)", {}
    try:
        for ask_me in (True, False):    # 没有登记：有以前留下的，照管理员的回答处理；再从头查一次，这次只看不处理，查完了才算
            talk = Talk(site["jump"], ANSWERS["revoke"], ["移除同事"], values={"name": name}, strict=ask_me, ask=ask_me, logins=not ask_me)
            if f"已完全移除 {name} 經過這台的權限" in talk.text:
                return True
            lost = dict.fromkeys(failure(x) for x in talk.ran if reads(x))
            if lost and ask_me:         # 没有执行完的刚才说过了
                rest = [failure(x) for x in talk.ran if reads(x) and not broken(x)]
                explain(Halt("跳板机上有命令没有执行成功，它们要看的状态未知，再查一次" + "：" * bool(rest), "\n".join(rest)), "  ！")
    except Halt as e:
        raise Halt(f"{e}。还没有确认 {name} 完全撤销了，VM 上的容器没有动", e.said) from None
    said = re.split(none, talk.text, flags=re.M)
    odd, others = [[x for x, who in talk.odd if (who and kept) == other] for other in (False, True)]
    if others:
        explain(Halt(f"另外有开着的登录，看不出是用哪一把金钥登录的。它们连着别人的入口，多半不是 {name} 的，不影响这次移除。"
                     "做完以后执行 check，照它说的处理：", "\n".join(others)), "  ！")
    if len(said) > 1 and not (lost or odd or talk.blind or talk.end or talk.menu or talk.stuck or talk.offers
                              or re.search(r"^\s*[！✗]", said[-1], re.M)):
        UNSURE.clear()                  # 第一次没有查成的，第二次从头查过了
        return False
    why = ["有开着的用户登录，不知道是用哪一把金钥登录的，可能是他的。照 README 第 9 节的表查明、处理好，再执行一次"] * bool(odd)
    why += ["有命令没有执行成功，它们要看的状态未知"] * bool(lost) + ["没有查成现在有哪些用户登录着，状态未知"] * bool(talk.blind)
    raise Halt("。".join([f"跳板机没有确认 {name} 完全撤销了，VM 上的容器没有动", *why]) + "：" * bool(why),
               "\n".join(x for x in (*warnings(talk.text), *odd, *lost, talk.blind) if x))


def remove(site, args):
    name, known, mine, now, blind, read = args.name, ready(site, "jump"), None, None, None, False
    there, entry = set(known), (known.get(name) or {}).get("entry")
    elsewhere = f"{name} 要是还没有从旧的那台换过来，现在仍然连得上，这里拦不住：马上到旧的那台跳板机，照它的手册移除"
    try:                                # VM 里的情况看不清楚时，也要能先在跳板机上撤销：他马上连不上。容器等看清楚了再动
        users, other = ready(site, "vm"), apart(site)
        if other:
            raise Halt(other)
        with answers("vm"):
            there |= {x["name"] for x in users if x["active"]}
            mine, read = next((x for x in users if x["name"] == name and x["active"]), None), True
        if not site.direct:             # 不是沿着现在这台跳板机的直连登录的，例如换跳板机还没有做完
            site["gpu"].probe()
            with answers("gpu"):
                lacks, still = gap("gpu", site["gpu"].facts), another(site, "gpu")
            if lacks:                   # 不知道直连接到哪一台
                raise mislaid("gpu", *lacks)
            if still[:1] == ("换了一台",):
                entry = None
                raise Halt("GPU 服务器的直连还接在另一台跳板机，走直连的用户现在是经那台连的。先执行 setup 换过来", f"它接着的：{still[1]}")
        now = container(site, mine) if mine else running(site)
    except Halt as e:
        blind = e
    if blind:
        explain(blind, "  ！这次不能动 VM 上的容器：")
        say("所以这次只做跳板机那一步。容器和里面的程序先不动，处理好以后再执行一次，会接着移除。")
    elif mine:
        say("容器和里面正在执行的程序：")
        state = "执行中" if now[1] else "没有在执行" if now[0] else "VM 的记录里有，Docker 里没有看到"
        quote("\n".join([f"tp-gpu-user{mine['n']}（{state}）", *(f"  {what[:200]}（已经执行 {long}）" for long, what in now[2][:30]),
                         *([f"  另外还有 {len(now[2]) - 30} 个程序"] if len(now[2]) > 30 else [])]))
    if name in there:
        if entry or not blind:
            say(f"移除以后 {name} 马上连不上" + ("，容器和里面正在执行的程序会停掉。文件先留着，要不要删另外问。" if now and now[0] else "。") + "其他用户不受影响。")
        if not blind and name not in known:
            say(f"现在这台跳板机上没有 {name} 的登记，可能是经原来那台连的：那台上的登记，要另外照它的手册移除。")
        question = f"\n只在跳板机上撤销 {name}？" if blind else f"\n移除 {name}？"
    else:
        say(f"跳板机的记录{'和 VM ' if read else ''}里{'都' if read else ''}没有 {name}。现在有：")
        quote("、".join(sorted(there)) or "（没有用户）")
        question = f"\n名称没有打错？选 y，跳板机的脚本再核对授权清单和入口，记录以外还留着 {name} 的话也移除。"
    if blind and not entry:
        say(f"  ！{elsewhere}。")
    if not yes(question):
        mark("remove", name)
        raise Quit("没有移除，没有改任何东西")
    say("\n1/2 跳板机：撤销授权、关掉入口、中断连接")
    mark("remove", name, "container")   # 先记下来：停在这一步的话，跳板机会自己做完，以后从它那里就看不出来了
    gone = revoke(site, name, read and any(x["name"] == name for x in users))
    say("  ✓ 已完全移除" if gone else f"  ✓ 查过了，跳板机上没有 {name} 的授权和入口，也没有以前留下的")
    if blind:
        raise Halt(f"跳板机这一步做好了{'' if entry else '。但是' + elsewhere}。VM 上的容器还没有动，原因在上面")
    say("2/2 VM：停止并移除容器")
    if mine:
        # Docker 里没有看到他的容器时，不替管理员回答：由他看过脚本的原文再决定
        Talk(site["vm"], ANSWERS["stop"][:None if now[0] else 1], ["移除同事"], values={"name": name})
        with answers("vm"):
            users, wrong = site["vm"].probe()["users"], no_register(site)
            if users is None and wrong:
                raise Halt(f"没有确认 {name} 的容器移除了：{wrong}", wrong.said)
            if any(x["name"] == name and x["active"] for x in users) or container(site, mine)[0]:
                raise Halt(f"VM 上 {name} 的容器还在")
    for kind in ("remove", "close", "cut", "open"):         # 容器没有了，开着的连接也没有了
        mark(kind, name)
    say("  ✓ 容器已经移除" if mine else "  ✓ VM 上没有这位用户的容器")
    say(f"\n{name} 已经移除。" if gone or mine else f"\n本来就没有 {name}，跳板机和 VM 都查过了。")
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
    Server.want = {"tp-gpu-kit/" + SCRIPTS["jump"]: KNOWN["jump"]}
    servers, daemon = [], []

    def sample(server, before=""):
        folder = tmp / FOLDER / "tp-gpu-kit"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / SCRIPTS["jump"]).write_text(before + SAMPLE, encoding="utf-8")
        server.home, server.uid = str(tmp), 0
        return folder / (SCRIPTS["jump"] + ".stopped")

    def talk(server):
        sample(server)
        t = Talk(server, [("jp_site", "這台跳板的位址", "{claude_to}"), ("jp_site", "執行？", "y")], ["登記同事"], {"USER": SAMPLE_CODE},
                 {"claude_to": "203.0.113.10"})
        assert "位址 203.0.113.10 True" in t.text and f"收到 {SAMPLE_CODE}" in t.text, "脚本收到的回答不对"

    def changed():
        """放着的脚本和这台 Mac 核对过的不同：一行都不能执行。"""
        server, ran = Local("jump", "local", tmp / "local"), tmp / "ran"
        sample(server, f"open({str(ran)!r}, 'w').close()\n")
        try:
            Talk(server)
        except Halt as e:
            assert "没有执行它" in str(e) and not ran.exists(), str(e)
            return
        raise Halt("内容不同，还是执行了")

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

    def long():
        """各种长度的程序和参数：送过去的一个字节都不差，后面接着送的不混在一起，SSH 命令一直是短的。"""
        if len(servers) < 2:
            raise Skip("要先登录得了")
        program = TELL + "import hashlib\ntell(ready=1)\ntell(got=[hashlib.sha256(x.encode()).hexdigest() for x in (more, sys.argv[2], sys.stdin.readline())])\n"
        for server in servers:
            for size in (*range(7800, 8300, 50), 16 << 10, 32 << 10, 200 << 10):
                texts = ["程" + "p" * size, "参'" + "a" * size, json.dumps({"x": "i" * size}) + "\n"]
                remote = server.start(f"more = {texts[0]!r}\n" + program, texts[1])
                assert len(remote.p.args[-1].encode()) < 2048, "SSH 命令太长"
                event = remote.read(20)[1]
                if event == {"ready": 1}:
                    remote.send(x="i" * size)
                    event = remote.read(20)[1]
                if event is None:
                    raise remote.why()
                remote.cut()
                assert event == {"got": [hashlib.sha256(x.encode()).hexdigest() for x in texts]}, f"{size} 字节的没有原样送到"

    def cut():
        if len(servers) < 2:
            raise Skip("要先登录得了")
        stopped = sample(servers[0])
        remote = servers[0].start(BRIDGE, json.dumps(Server.want), "{}", "0", f"{tmp}/{servers[0].script}", "jump")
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
        test("和这一版不同的脚本不执行", changed)
        test("经 SSH 登录、共用连接、再经它登录下一台", login)
        test("长的程序和参数，经共用连接原样送到", long)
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
    """(这次用的设置, 现在生效的)。setup 时没有填过、或要改，就请管理员填：填的先不生效（见 draft、adopt），其他命令只用生效的那一份。"""
    s, new = load("settings.json"), load("settings-new.json")
    for x in (s, new):
        for k in ("gpu_from", "claude_from"):
            try:
                x[k] = check_from(x[k])
            except (KeyError, TypeError, ValueError):       # 没有填过，或手工改坏了：重新填
                x.pop(k, None)
    new = {} if typed(new) == typed(s) else new
    full = whole(s)
    if args.command != "setup":
        if not full:
            raise Halt("还没有装过，或设置不完整：先执行 python3 tp-admin.py setup")
        if new:
            say("（setup 时填的新设置还没有生效，这次用的是原来的）")
        return s, s
    head(1, "设置")
    if s and new:
        new = {**{k: v for k, v in new.items() if k != "vm"}, **{k: s[k] for k in ("vm",) if k in s}}
    use = new or s
    if args.edit or not whole(use):
        say(f"  存在 {CONF}，以后不再问。直接按 Enter 用 [ ] 里的值。")
        use = fill(use, config)
        draft(use)
    else:
        for k, what in SETTINGS.items():
            say(f"  {pad(what, 36)}{use[k]}" + (f"（还没有生效，现在是 {s[k]}）" if full and use[k] != s[k] else ""))
        say("  （要改的话，执行 setup --edit" + (f"；不要这次改的，就删掉 {CONF / 'settings-new.json'}）" if full and new else "）"))
    done = ("claude_keys", "route", "installed", "former") if alike(use, s) else ("claude_keys",)
    return {**typed(use), **{k: s[k] for k in done if k in s}}, s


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
        s, old = settings(args, config)
        sweep()
        site = Site(s, config, old)
        try:
            code = {"setup": setup, "add": add, "remove": remove, "check": check}[args.command](site, args)
        finally:
            site.close()
        if not code and UNSURE:
            say("\n做完了。但是途中有程序没有执行成功，上面列出来了：执行 check 再看一次。")
            code = 1
        if not code:
            return 0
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
