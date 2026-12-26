#!/usr/bin/env python3
"""GPU 端的設定腳本：Switch、GPU 伺服器、VM、建置用的電腦都用這一支，它會做這台機器的步驟。
Switch 的管理員照「手冊-Switch伺服器.md」、GPU 伺服器的管理員照「手冊-GPU伺服器.md」，各自在自己的機器上執行。

用法（只把發佈好的對應角色包複製到相應機器上，在那個資料夾執行）：
  sudo python3 -I gpu-side.py                Switch、GPU 伺服器、VM。第一次會問這台是哪一台
  sudo python3 -I gpu-side.py switch|gpu|vm  直接指定這台是哪一台
  python3 -I gpu-side.py build               建置用的電腦：建置共用映像 tp-gpu-base，或打包加裝的 Python 套件
                                              （不用 sudo，要能執行 docker）
  python3 -I gpu-side.py put [資料夾]        GPU 伺服器：把這台的資料夾放進某位同事專案的 data/（用你自己的帳號，
                                              不要加 sudo；不寫資料夾時用選單選。見「手冊-GPU伺服器.md」的「放入資料」）
  sudo python3 -I gpu-side.py remove [switch|gpu|vm]
                                              移除這台的 tp 設定（也清掉舊版 GPU 偵錯工具 dbg-* 留下的）

每一步執行前，會先說明要改什麼並詢問；執行的指令和結果記在 /var/log/tp-gpu-setup.log。
需要別人的資料（跳板碼、申請碼）或要重新開機時，腳本會先停下來。進度存在 /var/lib/tp-gpu-setup/，
之後再執行一次，就從停下來的地方繼續。每一步在做什麼、為什麼，見 README-IT.md 的手動步驟。

只用 Python 標準函式庫（Ubuntu 22.04 的 Python 3.10 以上）。
"""
import base64
import binascii
import calendar
import fcntl
import gzip
import hashlib
import io
import ipaddress
import json
import os
import pwd
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import termios
import time
import unicodedata
import xml.etree.ElementTree as ET

# VPN 位址只在後端的本機受保護狀態檔保存，不寫入原始碼或發佈包。
SERVER = ""
SET_SERVER = False
PORT_FIRST, PORT_LAST = 2222, 2299   # 每位同事一個埠；Switch 只能轉送到這個範圍


# ==== 代碼：gpu-side.py、claude-side.py、claude-side/install-tp.py 共用這一段（三個檔案的這一段要完全相同）====
# 要交給別人的資料包成一行代碼：TPGPU1-<種類>-<內容>-<核對碼>。
# 內容是 JSON 經 base32 編碼，只有大寫英文、數字和 -，聊天軟體和 Email 不會改動它；
# 核對碼是 SHA-256 的前 8 碼，少複製或改動任何一個字元都會被發現（只防複製錯誤：有心人可以湊出同樣的 8 碼）。
# 電話核對碼是內容的 SHA-256 前 16 碼（64 位元），湊不出來：擔心代碼在傳送途中被換掉時，打電話唸這一組核對。
# 代碼裡只有 IP、埠、名稱和公開金鑰，沒有密碼或私鑰。
CODE_VER = "TPGPU1"
# 新增同事時代碼的順序：同事碼（同事 → 跳板機的管理員）→ 申請碼（→ GPU 伺服器的管理員）
# → 開通碼（在 VM 產生 → Switch 的管理員登記 → 跳板機的管理員）→ 連線碼（→ 同事）。
CODE_NAMES = {"JUMP": "跳板碼", "SWITCH": "Switch 碼", "SITE": "設定碼", "USER": "同事碼", "APPLY": "申請碼",
              "GRANT": "開通碼", "ACCESS": "連線碼"}
CODE_FROM = {
    "JUMP": "跳板機的管理員用 claude-side.py 產生",
    "SWITCH": "Switch 的管理員用 gpu-side.py 產生",
    "SITE": "跳板機的管理員用 claude-side.py 產生",
    "USER": "同事用 install-tp.py 產生",
    "APPLY": "跳板機的管理員用 claude-side.py 產生",
    "GRANT": "GPU 伺服器的管理員在 VM 裡用 gpu-side.py 產生",
    "ACCESS": "跳板機的管理員用 claude-side.py 產生",
}
HOSTKEY_TYPES = ("ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521", "ssh-rsa")


class CodeError(Exception):
    def __init__(self, msg, partial=False):
        super().__init__(msg)
        self.partial = partial          # 看起來是代碼的一部分：可能還有下一行


def cjk_gap(word):
    """接在中文後面的詞以英文開頭時，前面加一個空格（「這是 Switch 碼」「連到 Switch」）。"""
    return f" {word}" if word[:1].isascii() else word


def ssh_key(text, types=("ssh-ed25519",)):
    """「類型 金鑰 [註解]」→「類型 金鑰」。格式不對時丟出 ValueError。"""
    parts = str(text).split()
    if len(parts) < 2:
        raise ValueError("公開金鑰要寫成「類型 金鑰」，例如 ssh-ed25519 AAAA...")
    kind, blob = parts[0], parts[1]
    if kind not in types:
        raise ValueError(f"只接受 {'、'.join(types)} 的金鑰，這把是 {kind}")
    try:
        raw = base64.b64decode(blob, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("公開金鑰的內容不是正確的 base64") from None
    n = int.from_bytes(raw[:4], "big")
    if len(raw) < 4 or raw[4:4 + n] != kind.encode():
        raise ValueError("公開金鑰的內容和類型不符")
    if kind == "ssh-ed25519" and (len(raw) != 51 or raw[15:19] != b"\0\0\0\x20"):
        raise ValueError("ssh-ed25519 公開金鑰的長度不對")
    return f"{kind} {blob}"


def fingerprint(key):
    blob = base64.b64decode(key.split()[1])
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def valid_ipv4(s):
    try:
        return str(ipaddress.IPv4Address(s)) == s
    except ValueError:
        return False


def valid_host(s):
    """IPv4 位址或主機名稱。ssh 和 sshd 的 PermitOpen 都用字串比對，所以每個地方要寫得一模一樣；
    主機名稱只收小寫，因為 ssh 會把主機名稱轉成小寫再連線，PermitOpen 卻照字面比對。"""
    if not isinstance(s, str) or not 0 < len(s) <= 253:
        return False
    if re.fullmatch(r"[0-9.]+", s):
        return valid_ipv4(s)
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    return re.fullmatch(rf"{label}(?:\.{label})*", s) is not None


def valid_port(p):
    return isinstance(p, int) and not isinstance(p, bool) and 1 <= p <= 65535


def valid_name(s):
    """同事的名稱：跳板機上也拿來當檔名和 systemd 服務名稱（tp-tunnel@<名稱>），所以不能以 . 或 - 開頭。"""
    return isinstance(s, str) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,31}", s) is not None


def valid_from(s):
    """IPv4 位址或網段（前綴 8–32，要寫網路位址），多個用逗號分開：和 setup-relay.sh 的 --from 規則相同。"""
    if not isinstance(s, str) or not s:
        return False
    for item in s.split(","):
        if not re.fullmatch(r"[0-9.]+(/[1-9][0-9]?)?", item):
            return False
        try:
            net = ipaddress.IPv4Network(item)
        except ValueError:
            return False
        if str(net.network_address) != item.split("/")[0] or not 8 <= net.prefixlen <= 32:
            return False
    return True


def _key_field(types):
    def check(v):
        try:
            return ssh_key(v, types) == v
        except ValueError:
            return False
    return check


_ED25519 = _key_field(("ssh-ed25519",))
# Switch 碼：Switch 的位址、主機金鑰，GPU 伺服器的 VPN 私網 IP 和容器埠的範圍。只交給跳板機。
# 設定碼、連線碼裡沒有 Switch 和 GPU 伺服器的位址：Claude Code 伺服器只知道跳板機和自己的入口埠。
CODE_FIELDS = {
    "JUMP": {"from": valid_from},
    "SWITCH": {"switch": valid_host, "port": valid_port, "hostkey": _key_field(HOSTKEY_TYPES),
               "server": valid_host, "first": valid_port, "last": valid_port},
    "SITE": {"hop1": valid_host, "hop1_port": valid_port, "hop1_key": _key_field(HOSTKEY_TYPES), "user": valid_name},
    "USER": {"name": valid_name, "key": _ED25519},
    "APPLY": {"name": valid_name, "key": _ED25519, "tunnel": _ED25519},
    "GRANT": {"name": valid_name, "key": _ED25519, "tunnel": _ED25519, "server": valid_host,
              "port": valid_port, "hostkey": _ED25519, "user": valid_name},
    "ACCESS": {"name": valid_name, "key": _ED25519, "port": valid_port, "hostkey": _ED25519, "user": valid_name},
}


def _code_check(kind, payload):
    return hashlib.sha256(f"{CODE_VER}-{kind}-".encode() + payload).hexdigest()[:8].upper()


def code_encode(kind, data):
    fields = CODE_FIELDS[kind]
    if set(data) != set(fields) or not all(fields[k](data[k]) for k in fields):
        raise ValueError(f"{CODE_NAMES[kind]}的欄位或內容不合規")
    payload = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    body = base64.b32encode(payload).decode().rstrip("=")
    return f"{CODE_VER}-{kind}-{body}-{_code_check(kind, payload)}"


def code_decode(text, want):
    """從貼上的文字找出代碼並驗證，回傳 (種類, 資料, 核對碼)。want 是要的種類（一個，或幾個組成的 tuple）。
    有問題時丟出 CodeError，訊息可以直接給人看。"""
    wants = (want,) if isinstance(want, str) else tuple(want)
    s = unicodedata.normalize("NFKC", text)
    s = "".join(c for c in s if unicodedata.category(c) != "Cf")    # 看不見的格式字元：零寬空白、方向標記、軟連字號等
    s = re.sub(r"[\u2010-\u2015\u2212]", "-", s)
    s = re.sub(r"\s+", "", s).upper()    # 聊天軟體換行時可能插入空白或換行
    found = set(re.findall(r"TPGPU\d+-[A-Z]+-[A-Z2-7]+-[0-9A-F]{8}", s))
    if len(found) > 1:
        raise CodeError("貼上的內容裡有不只一個代碼，請一次貼一個")
    if not found:
        if "TPGPU" in s:
            raise CodeError("代碼不完整（可能少複製了一段），請重新複製整行", partial=True)
        raise CodeError(f"這不是代碼：代碼以 {CODE_VER}- 開頭")
    ver, kind, body, check = found.pop().split("-")
    if ver != CODE_VER:
        raise CodeError(f"代碼版本不符，這支腳本只認得 {CODE_VER}：請雙方使用同一版的設定包")
    if kind not in CODE_NAMES:
        raise CodeError(f"不支援的代碼種類：產生它的設定包和這一份可能不是同一版，請雙方使用同一版的設定包")
    if kind not in wants:
        need = "或".join(f"{cjk_gap(CODE_NAMES[w])}（{CODE_FROM[w]}）" for w in wants)
        raise CodeError(f"這是{cjk_gap(CODE_NAMES[kind])}（{CODE_FROM[kind]}），這裡要貼的是{need}")
    try:
        payload = base64.b32decode(body + "=" * (-len(body) % 8))
    except (binascii.Error, ValueError):
        raise CodeError("代碼不完整（中間可能少了一段），請重新複製整行") from None
    if _code_check(kind, payload) != check:
        raise CodeError("代碼有誤（核對碼不符）：複製時可能少了或改了字元，請重新複製整行")
    try:
        data = json.loads(payload.decode())
    except ValueError:
        data = None
    fields = CODE_FIELDS[kind]
    if not isinstance(data, dict) or set(data) != set(fields) or not all(fields[k](data[k]) for k in fields):
        raise CodeError(f"{CODE_NAMES[kind]}的內容不對：請對方用同一版的設定包重新產生")
    if code_encode(kind, data) != f"{ver}-{kind}-{body}-{check}":
        raise CodeError("代碼不是標準格式，請用同一版的設定包重發")
    return kind, data, check


def code_phone(kind, data):
    """電話核對碼：內容的 SHA-256 前 16 碼，兩邊各自從內容算出來。"""
    payload = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    h = hashlib.sha256(f"{CODE_VER}-{kind}-phone-".encode() + payload).hexdigest()[:16].upper()
    return "-".join(h[i:i + 4] for i in range(0, 16, 4))


def code_summary(kind, d):
    """代碼的內容，給人核對。"""
    if kind == "JUMP":
        return [f"跳板機的出口 IP（Switch 看到的來源）：{d['from']}"]
    if kind == "SWITCH":
        return [f"Switch：{d['switch']}，SSH 埠 {d['port']}",
                f"Switch 的主機金鑰：{d['hostkey'].split()[0]}，指紋 {fingerprint(d['hostkey'])}",
                f"GPU 伺服器：{d['server']}，容器埠 {d['first']}–{d['last']}"]
    if kind == "SITE":
        return [f"跳板機：{d['hop1']}，SSH 埠 {d['hop1_port']}，主機金鑰指紋 {fingerprint(d['hop1_key'])}",
                f"轉送帳號：{d['user']}"]
    if kind == "USER":
        return [f"名稱：{d['name']}", f"公開金鑰指紋：{fingerprint(d['key'])}"]
    lines = [f"名稱：{d['name']}（同事的公開金鑰指紋 {fingerprint(d['key'])}）"]
    if kind in ("APPLY", "GRANT"):
        lines.append(f"通道金鑰指紋：{fingerprint(d['tunnel'])}（跳板機上的通道服務用它登入 Switch）")
    if kind == "GRANT":
        lines.append(f"容器：{d['server']} 的 {d['port']} 埠，帳號 {d['user']}")
    if kind == "ACCESS":
        lines.append(f"入口：跳板機上的 127.0.0.1:{d['port']}（只通到這位同事的容器），容器帳號 {d['user']}")
    if kind != "APPLY":
        lines.append(f"容器的主機金鑰指紋：{fingerprint(d['hostkey'])}")
    return lines


def code_show(kind, data, to):
    """印出代碼。代碼自成一行，方便整行複製。"""
    code = code_encode(kind, data)
    print(f"\n===== {CODE_NAMES[kind]}（交給{cjk_gap(to)}）=====", flush=True)
    print(code)
    print("=" * 30)
    for line in code_summary(kind, data):
        print("  " + line)
    print(f"  電話核對碼 {code_phone(kind, data)}：對方貼上後會看到同一組。"
          "擔心代碼在傳送途中被換掉時，打電話唸這一組核對\n", flush=True)
    return code


def code_read(want, prompt):
    """讀使用者貼上的代碼（被拆成好幾行也可以）。want 同 code_decode。直接按 Enter 或沒有輸入時回傳 None。"""
    buf = ""
    while True:
        try:
            line = input(prompt if not buf else "（接著貼上剩下的部分；直接按 Enter 重來）：")
        except EOFError:
            print()
            return None
        if not line.strip():
            if not buf:
                return None
            print("✗ 代碼不完整，請重新複製整行")
            buf = ""
            continue
        buf += line
        try:
            kind, data, _ = code_decode(buf, want)
        except CodeError as e:
            if e.partial and len(buf) < 4000:
                continue
            print(f"✗ {e}")
            buf = ""
            continue
        if sys.stdin.isatty():
            termios.tcflush(sys.stdin, termios.TCIFLUSH)    # 丟掉一起貼上的多餘文字，免得被當成下一個回答
        print(f"{CODE_NAMES[kind]}的內容（電話核對碼 {code_phone(kind, data)}）：")
        for s in code_summary(kind, data):
            print("  " + s)
        return data
# ==== 代碼（結束）====


# ==== 介面、執行指令、狀態檔：gpu-side.py、claude-side.py 共用這一段（兩個檔案的這一段要完全相同）====
TEST = os.environ.get("TP_SETUP_TEST") if os.getuid() != 0 else None   # 測試用：系統路徑都改到這個目錄底下
KIT = os.path.dirname(os.path.realpath(__file__))
DEPLOY_ROLE = "source"  # 由 build-roles.py 產生各角色入口
LOG_FILE = "/var/log/tp-gpu-setup.log"
STATE_DIR = "/var/lib/tp-gpu-setup"
# 測試時，會改動系統的指令都要有假的（放在 $TP_SETUP_TEST/bin）；只有這些可以用真的
TEST_REAL = {"sh", "python3", "ssh-keyscan", "ssh-keygen", "sshd", "dpkg-query", "ip"}
ROLE = ""
STATE_NAME = ""
_LOCK = None
LOCK_FILE = "/run/tp-gpu-setup.lock"   # /run 只有 root 能寫（/run/lock 誰都能建檔，別人可以先佔住）
APT_LOCKS = ("/var/lib/dpkg/lock-frontend", "/var/lib/dpkg/lock", "/var/lib/apt/lists/lock", "/var/cache/apt/archives/lock")


class Stop(Exception):
    """先停在這裡：等別人的代碼、要重新開機，或選擇先不做。進度已儲存，之後再執行一次就從這裡繼續。"""


class Fail(Exception):
    """這一步失敗：修正後再執行一次，會從這一步重新開始。"""


def P(path):
    """系統路徑（測試時改到 TP_SETUP_TEST 底下）。"""
    return os.path.join(TEST, path.lstrip("/")) if TEST else path


def say(msg=""):
    print(msg, flush=True)


def ok(msg):
    say("✓ " + msg)


def warn(msg):
    say("！" + msg)


def log(msg):
    try:
        fd = os.open(P(LOG_FILE), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + f"[{ROLE}] {msg}\n")
    except OSError:
        pass


def read_text(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except (FileNotFoundError, NotADirectoryError):
        return None


def ask(prompt, default=None, check=None, empty_ok=False):
    """問一個值。check(值) 回傳錯誤訊息或 None。沒有輸入（EOF）時停下來。"""
    while True:
        shown = f"{prompt} [{default}]：" if default not in (None, "") else f"{prompt}："
        try:
            v = input(shown).strip()
        except EOFError:
            say()
            raise Stop("沒有輸入") from None
        if not v and default not in (None, ""):
            v = str(default)
        if not v:
            if empty_ok:
                return ""
            say("  不能是空的")
            continue
        err = check(v) if check else None
        if err:
            say("  " + err)
            continue
        return v


def yes(prompt, default=True):
    while True:
        try:
            v = input(f"{prompt} [{'Y/n' if default else 'y/N'}]：").strip().lower()
        except EOFError:
            say()
            raise Stop("沒有輸入") from None
        if not v:
            return default
        if v in ("y", "yes"):
            return True
        if v in ("n", "no"):
            return False
        say("  請輸入 y 或 n")


def choose(title, options):
    """options 是 [(鍵, 說明)]，回傳選到的鍵。直接按 Enter 或沒有輸入時回傳 q。"""
    say()
    say(title)
    for k, text in options:
        say(f"  {k}. {text}")
    keys = [k for k, _ in options]
    while True:
        try:
            v = input("請選擇：").strip().lower()
        except EOFError:
            say()
            return "q"
        if not v:
            return "q"
        if v in keys:
            return v
        say("  請輸入 " + "、".join(keys))


def check_host(v):
    return None if valid_host(v) else "要是 IPv4 位址或主機名稱（主機名稱用小寫），例如 203.0.113.10"


def check_port(v):
    return None if v.isdigit() and valid_port(int(v)) else "要是 1–65535 的數字"


def check_from(v):
    return None if valid_from(v) else "要是 IPv4 位址或網段（例如 203.0.113.5 或 198.51.100.0/28），多個用逗號分開"


def is_private(v):
    try:
        return any(ipaddress.IPv4Network(x.strip(), strict=False).is_private for x in v.split(","))
    except ValueError:
        return False


def run(cmd, check=True, capture=False, input=None, cwd=None, env=None, show=True, timeout=None):
    """執行指令；show 時先印出指令。check 時失敗就丟出 Fail。"""
    cmd = [str(c) for c in cmd]
    if TEST:
        if cmd[0] in ("sh", "python3"):        # 測試時，被呼叫的腳本有假的就用假的
            script = next((a for a in cmd[1:] if a.startswith("/")), None)
            fake = script and os.path.join(TEST, "bin", os.path.basename(script))
            if fake and os.path.exists(fake):
                cmd = [fake] + cmd[cmd.index(script) + 1:]
        name = os.path.basename(cmd[0])
        if not (os.path.exists(os.path.join(TEST, "bin", name)) or name in TEST_REAL or cmd[0].startswith(TEST)):
            raise Fail(f"測試模式：沒有假的 {cmd[0]}，不執行")
    text = " ".join(shlex.quote(c) for c in cmd)
    if show:
        say("  $ " + text)
    try:
        r = subprocess.run(cmd, input=input, text=True, capture_output=capture, cwd=cwd, env=env, timeout=timeout)
    except FileNotFoundError:
        log(f"$ {text} → 找不到指令")
        raise Fail(f"找不到指令 {cmd[0]}") from None
    except subprocess.TimeoutExpired:
        log(f"$ {text} → 逾時")
        raise Fail(f"指令超過 {timeout} 秒沒有結束：{text}") from None
    log(f"$ {text} → {r.returncode}")
    if check and r.returncode != 0:
        tail = ""
        if capture:
            lines = ((r.stderr or "") + (r.stdout or "")).strip().splitlines()[-8:]
            tail = "".join("\n    " + x for x in lines)
        raise Fail(f"指令失敗（結束碼 {r.returncode}）：{text}{tail}")
    return r


def state_file(name):
    return P(os.path.join(STATE_DIR, name + ".json"))


def old_state_files(name):
    """舊版設定包的進度紀錄，檔名前面多一段「名稱-」（例如 x-jump.json）：回傳找到的檔案。"""
    try:
        names = sorted(os.listdir(P(STATE_DIR)))
    except FileNotFoundError:
        return []
    return [f"{STATE_DIR}/{n}" for n in names if re.fullmatch(r"[a-z]+-" + re.escape(name) + r"\.json", n)]


def has_state(name):
    """這台有沒有這個角色的進度紀錄（舊版的檔名也算）。"""
    return os.path.exists(state_file(name)) or bool(old_state_files(name))


def adopt_old_state(name):
    """舊版的進度紀錄改用這一版的檔名，內容不變。在 begin() 取得鎖之後做。"""
    olds = old_state_files(name)
    if not olds:
        return
    new = f"{STATE_DIR}/{name}.json"
    if os.path.exists(P(new)):
        warn(f"這台還有舊版設定包留下的進度紀錄 {'、'.join(olds)}；這一版用的是 {new}，舊的不再使用。")
        if yes("刪掉舊的進度紀錄？"):
            for o in olds:
                rm_path(o)
        return
    if len(olds) > 1:
        raise Fail(f"找到好幾份舊版的進度紀錄（{'、'.join(olds)}），不知道這台用的是哪一份："
                   f"請只留下這台用的那一份（或把它改名為 {new}）再執行")
    os.replace(P(olds[0]), P(new))
    say("已轉換舊版進度紀錄檔名，未變更內容")
    log("已轉換舊版進度紀錄檔名")


def load_state():
    try:
        with open(state_file(STATE_NAME), encoding="utf-8") as f:
            st = json.load(f)
    except FileNotFoundError:
        st = {}
    st.setdefault("done", [])
    return st


def save_state(st):
    path = state_file(STATE_NAME)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + ".new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, path)


def _put(dst, data, mode, uid=0, gid=0, backup=False):
    p = P(dst)
    try:
        with open(p, "rb") as f:
            old = f.read()
    except FileNotFoundError:
        old = None
    if old == data:
        os.chmod(p, mode)
        if not TEST:
            os.chown(p, uid, gid)
        return False
    os.makedirs(os.path.dirname(p), exist_ok=True)
    if old is not None and backup and not os.path.exists(p + ".tp-bak"):
        shutil.copy2(p, p + ".tp-bak")
    tmp = p + ".tp-new"
    with open(tmp, "wb") as f:
        f.write(data)
    os.chmod(tmp, mode)
    if not TEST:
        os.chown(tmp, uid, gid)
    os.replace(tmp, p)
    say(f"  寫入 {dst}")
    log(f"寫入 {dst}")
    return True


def write_file(dst, text, mode=0o644, backup=False):
    """寫入系統檔案（屬於 root）。內容沒變就不動。backup：第一次改別人的檔案時留一份 .tp-bak。"""
    return _put(dst, text.encode(), mode, backup=backup)


def install_file(src, dst, mode=0o644, replace=()):
    with open(src, "rb") as f:
        data = f.read()
    for a, b in replace:
        data = data.replace(a.encode(), b.encode())
    return _put(dst, data, mode)


def mkdir(path, mode=0o755, uid=0, gid=0):
    p = P(path)
    os.makedirs(p, exist_ok=True)
    os.chmod(p, mode)
    if not TEST:
        os.chown(p, uid, gid)


def rm_path(path):
    """刪掉 path（檔案、連結或整個資料夾）；本來就沒有時不動。回傳有沒有刪。"""
    p = P(path)
    if os.path.islink(p) or os.path.isfile(p):
        os.remove(p)
    elif os.path.isdir(p):
        shutil.rmtree(p)
    else:
        return False
    say(f"  刪除 {path}")
    log(f"刪除 {path}")
    return True


def rmdir_empty(path):
    """path 是空的資料夾時刪掉它。"""
    try:
        os.rmdir(P(path))
    except OSError:
        return False
    log(f"刪除空的資料夾 {path}")
    return True


def user_exists(name):
    return run(["getent", "passwd", name], check=False, capture=True, show=False).returncode == 0


def drop_user(name):
    """停掉帳號 name 的程式（包括它的 SSH 連線），再刪除帳號（沒有家目錄要刪）。"""
    if user_exists(name):
        run(["pkill", "-u", name], check=False)
        time.sleep(0 if TEST else 1)
        run(["userdel", name])


def unit_wants(prefixes):
    """/etc/systemd/system/*.wants/ 裡名稱以 prefixes 開頭的連結（啟用的痕跡）。"""
    base, out = P("/etc/systemd/system"), []
    try:
        dirs = sorted(d for d in os.listdir(base) if d.endswith((".wants", ".requires")))
    except OSError:
        return out
    for d in dirs:
        try:
            names = sorted(os.listdir(os.path.join(base, d)))
        except OSError:
            continue
        out += [f"/etc/systemd/system/{d}/{n}" for n in names if n.startswith(tuple(prefixes))]
    return out


def remove_all(what, items, notes=()):
    """移除這台的 tp 設定：列出找到的（items：[(說明, 動作, 另外問的問題或 None)]），確認後依序執行。
    notes：不會動、要自己處理的事。回傳有沒有執行。"""
    if items:
        say(f"這台找到的 tp 設定（{what}），會依序移除：")
        for i, (label, _, q) in enumerate(items, 1):
            say(f"  {i}. {label}" + ("（會另外問要不要刪）" if q else ""))
    else:
        ok(f"這台沒有找到 tp 的設定（{what}）")
    if notes:
        say("不會動、要自己處理的：")
        for n in notes:
            say(f"  - {n}")
    if not items:
        return False
    if not yes("移除上面這些？", False):
        say("沒有移除任何東西。")
        return False
    todo = [(label, fn) for label, fn, q in items if not q or yes(q, False)]
    log(f"移除（{what}）：開始")
    for label, fn in todo:
        say(f"- {label}")
        fn()
    log(f"移除（{what}）：完成")
    ok(f"移除完成。執行過的指令記在 {LOG_FILE}")
    return True


def removed_state(name):
    """進度紀錄：最後才刪（移除到一半停下來時，再執行一次還認得這台）。"""
    paths = [f"{STATE_DIR}/{name}.json"] + old_state_files(name)
    return [(f"進度紀錄 {p}（{LOG_FILE} 留著）", lambda p=p: rm_path(p), None) for p in paths if os.path.exists(P(p))]


def no_notes(text, extra=None):
    """設定檔去掉說明以後的內容：# 開頭的行、行尾的「空白 # 說明」，還有符合 extra 的行（例如 unit 的 Description=）。
    用來判斷新舊兩版是不是只差在說明文字。"""
    out = []
    for line in (text or "").splitlines():
        if extra and re.match(extra, line):
            continue
        line = re.sub(r"(^|\s)#.*$", "", line).rstrip()
        if line:
            out.append(line)
    return out


def refresh_notes(dst, new, mode=0o644, uid=0, gid=0, extra=None):
    """dst 和這一版的內容 new 只差在說明文字時，換成 new（設定沒變，不用重新載入或重新啟動）。回傳有沒有換。"""
    cur = read_text(P(dst))
    if cur is None or cur == new or no_notes(cur, extra) != no_notes(new, extra):
        return False
    return _put(dst, new.encode(), mode, uid, gid)


KIT_MARKS = ("host/tp-vm-check.py", "container/Dockerfile", "relay/setup-relay.sh")


def other_kits():
    """和這份設定包放在同一層、也是設定包的資料夾（例如換新版以前的那一份）。"""
    parent = os.path.dirname(KIT)
    try:
        names = sorted(os.listdir(parent))
    except OSError:
        return []
    return [d for d in (os.path.join(parent, n) for n in names)
            if d != KIT and os.path.isdir(d) and not os.path.islink(d)
            and all(os.path.isfile(os.path.join(d, m)) for m in KIT_MARKS)]


def offer_remove_other_kits():
    if other_kits():
        if ROLE == "claude":
            raise Fail("同層有完整舊版設定包。請由管理員先在獨立環境保全及隔離舊資料，再啟用。")
        warn("同層有舊版設定包，請核實發佈版本。安裝程式不會移除其他資料夾。")


def os_release():
    out = {}
    for line in (read_text(P("/etc/os-release")) or "").splitlines():
        k, sep, v = line.partition("=")
        if sep:
            out[k] = v.strip().strip('"')
    return out


def pkg_installed(name):
    r = run(["dpkg-query", "-W", "-f=${db:Status-Abbrev}", name], check=False, capture=True, show=False)
    return r.returncode == 0 and r.stdout.startswith("ii")


def apt_busy():
    """正在安裝或更新套件的程式（拿著 apt、dpkg 的鎖）的 PID；沒有時是 None。"""
    for path in APT_LOCKS:
        for pid in lock_holders(P(path)):
            return pid
    return None


def wait_apt():
    """別的程式（例如 Ubuntu 每天的自動更新 unattended-upgrades）正在安裝套件時，等它做完，最多 10 分鐘。"""
    pid = apt_busy()
    if pid is None:
        return
    what = _show(_pcmd(pid))
    say(f"另一個程式正在安裝或更新套件（PID {pid}：{what}），等它做完（最多 10 分鐘）…")
    deadline = time.time() + (2 if TEST else 600)
    while apt_busy() is not None:
        if time.time() > deadline:
            raise Fail(f"等了 10 分鐘，PID {pid}（{what}）還在安裝套件。等它做完再執行一次"
                       f"（ps -fp {pid} 可以看它還在不在）")
        time.sleep(0.2 if TEST else 5)
    ok("它做完了，繼續")


def apt_get(*args):
    wait_apt()
    run(["apt-get", "-o", "DPkg::Lock::Timeout=600", *args], env=dict(os.environ, DEBIAN_FRONTEND="noninteractive"))


def apt_install(pkgs):
    apt_get("update")
    apt_get("install", "-y", *pkgs)


def local_ipv4s():
    r = run(["ip", "-4", "-o", "addr", "show", "scope", "global"], check=False, capture=True, show=False)
    return re.findall(r"\binet (\d+\.\d+\.\d+\.\d+)/", r.stdout or "")


def boot_id():
    return (read_text(P("/proc/sys/kernel/random/boot_id")) or "").strip()


def service_active(unit):
    return run(["systemctl", "is-active", "--quiet", unit], check=False, show=False).returncode == 0


def reboot_now(again):
    say("重新開機前請確認兩件事：這台上沒有別人正在用的服務；開不起來時有辦法處理"
        "（實體機要有人能用 BMC 或機房螢幕，VM 可以在 GPU 伺服器上用 sudo virsh console tp-gpu-vm）。")
    if yes("現在重新開機？", False):
        log("重新開機")
        run(["systemctl", "reboot"])
        raise Stop(f"重新開機中。開機後再執行一次 {again}")
    raise Stop(f"請重新開機後再執行一次 {again}")


def keyscan(host, port, kind):
    """用 ssh-keyscan 取得對方的主機金鑰（只取 kind 這一種），回傳 [「類型 金鑰」...]。"""
    t = {"ssh-ed25519": "ed25519", "ssh-rsa": "rsa"}.get(kind, "ecdsa")
    r = run(["ssh-keyscan", "-T", "10", "-p", str(port), "-t", t, host], check=False, capture=True, show=False)
    keys = []
    for line in (r.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 3 and not line.startswith("#"):
            keys.append(f"{parts[1]} {parts[2]}")
    return keys


def verify_hostkey(host, port, key, what, hint):
    """連到對方，核對主機金鑰和代碼裡的相同。無法核對時暫停設定。"""
    say(f"從這台連到{cjk_gap(what)}（{host} 的 {port} 埠），核對主機金鑰…")
    got = keyscan(host, port, key.split()[0])
    if key in got:
        ok(f"{what}{' ' if what[-1:].isascii() else ''}的主機金鑰和代碼裡的相同（指紋 {fingerprint(key)}）")
        return True
    if got:
        raise Fail(f"{what}（{host}:{port}）回傳的主機金鑰和代碼裡的不同（收到的指紋 "
                   f"{'、'.join(fingerprint(k) for k in got)}）。可能位址或埠寫錯，或連到了別台機器。"
                   "請先和對方電話核對指紋，不要繼續")
    warn(f"連不到{cjk_gap(what)}（{host}:{port}）的 SSH。{hint}")
    raise Stop(f"等連得到{cjk_gap(what)}並完成主機金鑰核對後，再執行一次。")


# ---- 另一個設定腳本正在執行時：說明是誰、在做什麼，可以在這裡停止它 ----
# 看的是真的 /proc（鎖和程式都是真的，測試時也一樣）。

def _read_proc(path):
    try:
        with open(path, "rb") as f:
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _pstat(pid):
    """(狀態, 父程式的 PID, 開機後第幾個 tick 開始)；程式已經不在時是 None。"""
    t = _read_proc(f"/proc/{pid}/stat")
    f = t[t.rfind(")") + 2:].split()
    return (f[0], int(f[1]), int(f[19])) if len(f) > 19 else None


def _pcmd(pid):
    return [a for a in _read_proc(f"/proc/{pid}/cmdline").split("\0") if a]


def _show(argv, n=120):
    """指令的簡短樣子：sh、python3 執行的腳本只顯示腳本；太長的截斷。"""
    if len(argv) > 1 and os.path.basename(argv[0]) in ("sh", "bash", "dash", "python3") and argv[1].startswith("/"):
        argv = argv[1:]
    t = " ".join(argv) or "?"
    return t if len(t) <= n else t[:n - 1] + "…"


def lock_holders(path):
    """拿著 path 這個檔案鎖（flock 或 fcntl）的程式的 PID（不知道是誰時是 -1），從 /proc/locks 找。"""
    try:
        s = os.stat(path)
    except OSError:
        return []
    ident = f"{os.major(s.st_dev):02x}:{os.minor(s.st_dev):02x}:{s.st_ino}"
    out = []
    for line in _read_proc("/proc/locks").splitlines():
        f = line.split()             # 「1: FLOCK  ADVISORY  WRITE 1234 00:1a:5678 0 EOF」；有「->」的是在等鎖的
        if len(f) > 5 and f[1] != "->" and f[5] == ident:
            out.append(int(f[4]) if re.fullmatch(r"\d+", f[4]) else -1)
    return out


def _descendants(pid):
    kids = {}
    for d in os.listdir("/proc"):
        s = _pstat(d) if d.isdigit() else None
        if s:
            kids.setdefault(s[1], []).append(int(d))
    out, todo = [], [pid]
    while todo:
        for c in kids.get(todo.pop(0), []):
            out.append(c)
            todo.append(c)
    return out


def _since(pid):
    """(「12-11 14:03」, 「2 小時 5 分鐘」)；查不到時是兩個空字串。"""
    s = _pstat(pid)
    m = re.search(r"^btime (\d+)$", _read_proc("/proc/stat"), re.M)
    if not s or not m:
        return "", ""
    t = int(m.group(1)) + s[2] / os.sysconf("SC_CLK_TCK")
    mins = max(0, int(time.time() - t) // 60)
    return (time.strftime("%m-%d %H:%M", time.localtime(t)),
            f"{mins // 60} 小時 {mins % 60} 分鐘" if mins >= 60 else f"{mins} 分鐘" if mins else "不到 1 分鐘")


def _tty(pid=None):
    """程式的終端機（例如 pts/3）；pid 是 None 時是這個程式自己的。"""
    try:
        t = os.readlink(f"/proc/{pid}/fd/0") if pid else os.ttyname(0)
    except OSError:
        return ""
    return t[5:] if re.fullmatch(r"/dev/(pts/\d+|tty\w*)", t) else ""


def _where(pid):
    """(程式是從哪裡執行的, 怎麼回到它)：tmux、screen、mosh、SSH。"""
    for _ in range(40):
        s = _pstat(pid)
        if not s or s[1] <= 1:
            break
        pid = s[1]
        name, cmd = _read_proc(f"/proc/{pid}/comm").strip(), " ".join(_pcmd(pid))
        if name.startswith("tmux"):
            return "在 tmux 裡", "用執行的人登入，執行 tmux attach"
        if name.lower() == "screen":
            return "在 screen 裡", "用執行的人登入，執行 screen -r"
        if name == "mosh-server":
            return "從 mosh 登入", ""
        if name in ("sshd", "sshd-session") and "@" in cmd:
            return f"從 SSH 登入（{cmd}）", ""
    return "", ""


WAIT_FOR = {"apt": "安裝套件", "apt-get": "安裝套件", "dpkg": "安裝套件", "ubuntu-drivers": "安裝套件",
            "update-initramfs": "更新開機設定", "mkinitramfs": "更新開機設定", "update-grub": "更新開機設定",
            "grub-mkconfig": "更新開機設定", "grub-install": "更新開機設定"}   # 正在做這些時，不要中途停止它


def _take_lock():
    try:
        fcntl.flock(_LOCK, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def other_setup(lock):
    """另一個設定腳本拿著鎖：說明是誰、在做什麼、怎麼處理，問要不要在這裡停止它。停止成功時鎖已經拿到。"""
    pids = [p for p in lock_holders(lock) if p > 0]
    if not pids:
        time.sleep(1)
        if _take_lock():                # 剛好結束了
            return
        raise Stop("另一個 tp-gpu 設定腳本正在這台執行，但查不到是哪一個程式。可以用 "
                   "ps -eo pid,user,stat,lstart,args | grep -E '[g]pu-side[.]py|[c]laude-side[.]py' 找出來")
    pid = pids[0]
    s = _pstat(pid) or ("?", 0, 0)
    env = dict(x.split("=", 1) for x in _read_proc(f"/proc/{pid}/environ").split("\0") if "=" in x)
    try:
        who = env.get("SUDO_USER") or pwd.getpwuid(os.stat(f"/proc/{pid}").st_uid).pw_name
    except (OSError, KeyError):
        who = "?"
    since, took = _since(pid)
    tty, mine = _tty(pid), _tty()
    where, back = _where(pid)
    kids = [c for c in _descendants(pid) if _pstat(c)]
    wait_for = next((WAIT_FOR[n] for c in kids
                     for n in [_read_proc(f"/proc/{c}/comm").strip()] + [os.path.basename(a) for a in _pcmd(c)[:2]]
                     if n in WAIT_FOR), "")
    stopped = s[0] == "T"
    say("另一個 tp-gpu 設定腳本正在這台執行（同一台一次只能執行一個，以免兩個同時改同一個設定）：")
    say(f"  程式      PID {pid}：{_show(_pcmd(pid))}")
    say(f"  執行的人  {who}" + ("（用 sudo）" if env.get("SUDO_USER") else ""))
    if since:
        say(f"  開始      {since}（{'' if took.startswith('不到') else '已經 '}{took}）")
    if tty or where:
        say("  終端機    " + "，".join(x for x in (tty, where) if x)
            + ("（就是你現在用的這個）" if tty and tty == mine else f"（你現在用的是 {mine}）" if mine else ""))
    if stopped:
        say("  狀態      被暫停了（在它的終端機按了 Ctrl-Z）")
    elif kids:
        took = _since(kids[0])[1]
        extra = "，".join(x for x in (wait_for, took and ("" if took.startswith("不到") else "已經 ") + took) if x)
        say(f"  狀態      正在執行 {_show(_pcmd(kids[0]))}" + (f"（{extra}）" if extra else ""))
    else:
        say("  狀態      在等人輸入（例如在問「執行？」）")
    say("處理方法：")
    if wait_for:
        say(f"  它正在{wait_for}：請等它做完再執行一次（通常幾分鐘）。中途停止的話，"
            + ("套件可能只裝了一半。" if wait_for == "安裝套件" else "下次開機可能會有問題。"))
        if stopped:
            say("  它被暫停了：" + ("就在這個終端機" if tty and tty == mine else "在它的終端機") + "輸入 fg，讓它做完。")
        say("  超過 30 分鐘還沒做完：照手冊「另一個設定腳本正在執行」那一節處理。")
        raise Stop(f"等另一個設定腳本（PID {pid}）{wait_for}做完")
    if stopped:
        say("  - " + ("就在這個終端機" if tty and tty == mine else "在它的終端機") + "輸入 fg 回到它，做完或按 Ctrl-C 結束它")
    else:
        say("  - 回到它的視窗" + (f"（{back}）" if back else "") + "，做完或按 Ctrl-C 結束它")
    say("  - 找不到它的視窗（例如 SSH 已經斷線）：在這裡停止它，等於在它的視窗按 Ctrl-C。"
        "已經完成的步驟不受影響，做到一半的那一步下次會從頭再做")
    if not yes(f"在這裡停止它（PID {pid}）？", False):
        raise Stop(f"另一個設定腳本（PID {pid}）還在執行")
    log(f"停止另一個設定腳本（PID {pid}）")
    os.kill(pid, signal.SIGINT)                        # 等於在它的視窗按 Ctrl-C
    for p in (pid, s[1]):
        if p > 1 and (_pstat(p) or "?")[0] == "T":
            os.kill(p, signal.SIGCONT)                 # 被 Ctrl-Z 暫停的要先繼續，才會處理 Ctrl-C
    say(f"已經送出 Ctrl-C（SIGINT）給 PID {pid}，等它結束…")
    for _ in range(30):
        time.sleep(0.5)
        if _take_lock():
            ok(f"PID {pid} 已經結束，繼續")
            return
    raise Fail(f"PID {pid} 15 秒內沒有結束。可以等一下再執行一次；還是不行，就強制結束它"
               f"（它正在執行的指令會直接中斷）：sudo kill -KILL {pid}")


def deployment_state(name):
    """Setup lock held. Preserve compatible progress and reject mixed roles or protocols."""
    if any(has_state(r) for r in ("switch", "gpu", "vm", "jump", "claude") if r != name):
        raise Fail("這台已有其他角色的紀錄，不允許同機混用。")
    if name == "claude" and old_state_files(name):
        raise Fail("偵測到舊版進度檔。先隔離歷史環境，再部署。舊檔未修改。")
    if old_state_files(name) and (len(old_state_files(name)) != 1 or os.path.exists(state_file(name))):
        raise Fail("需要由管理員核對多份進度紀錄。未刪除或顯示舊檔名。")
    adopt_old_state(name)
    st = load_state()
    version = st.get("profile")
    if version is not None and version != CODE_VER:
        raise Fail("既有部署使用其他通訊協定。未轉換原授權，請由管理員獨立核實。")
    if version is None:
        st["profile"] = CODE_VER
        save_state(st)


def verify_release():
    """Checks integrity against accidental mix-ups. Authenticate the archive separately."""
    try:
        def validate():
            with open(os.path.join(KIT, "release.json"), encoding="utf-8") as f:
                release = json.load(f)
            if (release["role"] != DEPLOY_ROLE or release["protocol"] != CODE_VER
                    or release["release"] != "R2.1.2"):
                return False
            listed = release["files"]
            actual = set()
            def walk_error(exc):
                raise exc
            for base, dirs, files in os.walk(KIT, onerror=walk_error):
                if any(os.path.islink(os.path.join(base, d)) for d in dirs):
                    return False
                for name in files:
                    path = os.path.join(base, name)
                    rel = os.path.relpath(path, KIT)
                    if os.path.islink(path) or not os.path.isfile(path):
                        return False
                    if rel == "release.json" or (DEPLOY_ROLE == "build" and rel in ("tp-gpu-base.tar.gz", "tp-gpu-extra.tar.gz")):
                        continue
                    if rel not in listed:
                        return False
                    with open(path, "rb") as f:
                        if hashlib.sha256(f.read()).hexdigest() != listed[rel]:
                            return False
                    actual.add(rel)
            return actual == set(listed) and os.path.basename(__file__) in actual
        return validate()
    except (OSError, KeyError, TypeError, ValueError):
        return False


def begin(name, title, removing=False):
    global ROLE, STATE_NAME, _LOCK
    ROLE = STATE_NAME = name
    lock = P(LOCK_FILE)
    os.makedirs(os.path.dirname(lock), exist_ok=True)
    _LOCK = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    if not _take_lock():
        other_setup(lock)
    say(f"==== {title} ====")
    if not removing:
        deployment_state(name)
    log("開始")


def run_steps(st, steps):
    """依序做還沒完成的步驟；每完成一步就存檔。步驟可以丟出 Stop（先停下來）或 Fail（失敗）。"""
    say("進度：")
    for key, text, _ in steps:
        say(f"  {'✓' if key in st['done'] else '·'} {text}")
    for key, text, fn in steps:
        if key in st["done"]:
            continue
        say()
        say(f"── {text}")
        fn(st)
        st["done"].append(key)
        save_state(st)
        log(f"完成：{text}")
    say()
    ok("這台的設定步驟都完成了")


def menu_loop(title, items):
    """設定完成後的選單：items 是 [(鍵, 說明, 函式)]。"""
    while True:
        c = choose(f"{title}：要做什麼？（直接按 Enter 離開）", [(k, t) for k, t, _ in items] + [("q", "離開")])
        if c == "q":
            return
        try:
            next(f for k, _, f in items if k == c)()
        except Fail as e:
            say(f"✗ {e}")
            log(f"失敗：{e}")


def prepare_env():
    os.umask(0o022)
    os.environ["LC_ALL"] = "C.UTF-8"
    if TEST:
        os.environ["PATH"] = os.path.join(TEST, "bin") + os.pathsep + os.environ.get("PATH", "")
    elif os.geteuid() == 0:
        os.environ["PATH"] = "/usr/sbin:/usr/bin:/sbin:/bin"


def wrap(fn):
    try:
        fn()
        return 0
    except Stop as e:
        say()
        say(f"先停在這裡{'：' + str(e) if str(e) else ''}。進度已儲存，之後再執行一次就從這裡繼續。")
        log(f"暫停：{e}")
        return 3
    except Fail as e:
        say()
        say(f"✗ {e}")
        say(f"修正後再執行一次，會從這一步重新開始。執行過的指令記在 {LOG_FILE}。")
        log(f"失敗：{e}")
        return 1
    except KeyboardInterrupt:
        say()
        say("已中斷。進度已儲存，之後再執行一次就從中斷的那一步繼續。")
        return 130
# ==== 介面（結束）====


# ==== 轉送帳號 tp-relay：gpu-side.py、claude-side.py 共用這一段（兩個檔案的這一段要完全相同）====
RELAY = os.path.join(KIT, "relay", "setup-relay.sh")


def relay_paths():
    """(sshd 設定檔, tp-relay 的 sshd 設定, 金鑰清單)。測試時用 setup-relay.sh 的 TP_RELAY_ 環境變數。"""
    env = os.environ if TEST else {}
    return (env.get("TP_RELAY_SSHD_CONFIG", "/etc/ssh/sshd_config"),
            env.get("TP_RELAY_CONF", "/etc/ssh/sshd_config.d/00-tp-relay.conf"),
            os.path.join(env.get("TP_RELAY_KEYDIR", "/etc/ssh/tp-relay"), "authorized_keys"))


def relay_user():
    return os.environ.get("TP_RELAY_USER", "tp-relay") if TEST else "tp-relay"


def relay(*args, check=True):
    if not os.path.exists(RELAY):
        raise Fail(f"找不到 {RELAY}：請只使用對應角色的完整發佈包")
    return run(["sh", RELAY, *args], check=check)


def relay_current():
    """setup 寫好的設定：(來源, [目的地...])；還沒 setup 時是 (None, [])。"""
    text = read_text(relay_paths()[1])
    if text is None:
        return None, []
    frm = re.search(r"^# tp-relay-from: (\S+)$", text, re.M)
    dst = re.search(r"^\s*PermitOpen (.+)$", text, re.M)
    return (frm.group(1) if frm else None), (dst.group(1).split() if dst else [])


def relay_keys():
    """已登記的金鑰：[{name, key, dest, from}]（沒有來源限制時 from 是 any）。"""
    out = []
    for line in (read_text(relay_paths()[2]) or "").splitlines():
        parts = line.split()
        if len(parts) == 4 and parts[3].startswith("tp:"):
            m = re.search(r'permitopen="([^"]*)"', parts[0])
            f = re.search(r'from="([^"]*)"', parts[0])
            out.append({"name": parts[3][3:], "key": f"{parts[1]} {parts[2]}", "dest": m.group(1) if m else "",
                        "from": f.group(1) if f else "any"})
    return out


def expand_dest(dest):
    host, _, ports = dest.rpartition(":")
    lo, _, hi = ports.partition("-")
    return [f"{host}:{p}" for p in range(int(lo), int(hi or lo) + 1)]


def relay_setup(frm, dests, retarget=None):
    """建立或更新 tp-relay。已登記的金鑰的來源限制和 frm 不同（來源改了，或上次做到一半中斷）時要重新 add；
    retarget：下一站改了，已登記的金鑰都改成轉送到這個目的地。"""
    relay("setup", "--from", frm, *dests)
    allowed = [d for x in dests for d in expand_dest(x)]
    redo = [k for k in relay_keys() if (retarget and k["dest"] != retarget) or k["from"] != frm]
    if redo:
        say("已登記的同事要重新登記，才會套用新的設定（上面如果有「不一致」的注意事項，指的就是他們）：")
    for k in redo:
        dest = retarget or k["dest"]
        if dest in allowed:
            relay("add", k["name"], dest, k["key"])
        else:
            warn(f"{k['name']} 登記的目的地 {k['dest']} 不在新的設定裡，請重新登記")
    relay("check")


def relay_register(name, key, dest):
    """登記一把金鑰。同名的已經有別的金鑰或目的地時，先問再取代。回傳登記是否完成。"""
    keys = relay_keys()
    for k in keys:
        if k["key"] == key and k["name"] != name:
            raise Fail(f"這把公開金鑰已經登記在 {k['name']} 名下：同一把金鑰不能登記兩個名稱，請確認沒有貼錯")
    cur = next((k for k in keys if k["name"] == name), None)
    if cur and cur["key"] == key and cur["dest"] == dest:
        if cur["from"] == relay_current()[0]:
            ok(f"{name} 已經登記過了（只能轉送到 {dest}）")
            return True
        say(f"{name} 登記時的來源限制（{cur['from']}）和目前的設定不同，重新登記：")
    elif cur and cur["key"] != key:
        warn(f"{name} 已經登記了另一把金鑰（指紋 {fingerprint(cur['key'])}）。")
        if not yes(f"換成這把新的（指紋 {fingerprint(key)}）？同一個人換金鑰時才選 y；不同的人請用另一個名稱", False):
            say("沒有變更。")
            return False
    elif cur:
        warn(f"{name} 目前登記的目的地是 {cur['dest']}。")
        if not yes(f"改成 {dest}？"):
            say("沒有變更。")
            return False
    relay("add", name, dest, key)
    return True


def relay_remove():
    keys = relay_keys()
    if not keys:
        say("（還沒有登記任何人）")
        return
    names = [k["name"] for k in keys]
    say("已登記：" + "、".join(names))
    name = ask("要移除誰（直接按 Enter 取消）", "", empty_ok=True,
               check=lambda v: None if v in names else "沒有這個名稱")
    if not name or not yes(f"移除 {name}？之後這位同事就不能經過這一站"):
        return
    relay("remove", name)
    say("已經連上的連線不會因此中斷。跳板機的管理員已經在跳板機移除這位同事的話，他的連線已經斷了，不用再中斷。")
    if yes("立刻中斷已經連上的連線？這會中斷所有經過這一站的連線（跳板機的通道約 10 秒後自動重連，"
           "其他人下一次執行 tp 時也會自動重連）", False):
        if TEST:
            say(f"  （測試模式：不執行 pkill -u {relay_user()}）")
        else:
            run(["pkill", "-u", relay_user()], check=False)


def sshd_settings():
    sshd = "/usr/sbin/sshd" if os.path.exists("/usr/sbin/sshd") else "sshd"
    r = run([sshd, "-T", "-f", relay_paths()[0], "-C", "user=root,host=tp-check,addr=192.0.2.1"],
            check=False, capture=True, show=False)
    if r.returncode != 0:
        raise Fail("sshd -T 失敗：" + (r.stderr or "").strip())
    out = {}
    for line in r.stdout.splitlines():
        k, _, v = line.partition(" ")
        out.setdefault(k, []).append(v)
    return out


def local_ssh_port():
    return int(sshd_settings().get("port", ["22"])[0])


def local_hostkey():
    """這台 sshd 的主機公開金鑰（有 ed25519 就用 ed25519）。"""
    keys = []
    for f in sshd_settings().get("hostkey", []):
        parts = (read_text(f + ".pub") or "").split()
        if len(parts) >= 2:
            try:
                keys.append(ssh_key(" ".join(parts[:2]), HOSTKEY_TYPES))
            except ValueError:
                pass
    keys.sort(key=lambda k: not k.startswith("ssh-ed25519 "))
    if not keys:
        raise Fail("讀不到這台 sshd 的主機金鑰（sshd -T 列出的 hostkey 沒有對應的 .pub 檔）")
    return keys[0]
# ==== 轉送帳號（結束）====


# ==== 舊版 GPU 偵錯工具（dbg-*）：gpu-side.py、claude-side.py 共用這一段（兩個檔案的這一段要完全相同）====
# 更早的設定包 setup-gpu-server（01_gpu_server.py、02_jumper.py、03_model_server.py）在 GPU 伺服器上直接跑容器，
# 經跳板反向連到跑 Claude Code 的伺服器。它的機器名稱和現在不同（gpu_server、jumper、model_server），
# 哪一台裝過哪一部分不一定，所以每台移除時都檢查全部，只動找到的。
DBG_UNITS = ("dbg-gpu-uplink.service", "dbg-gpu-sshd.service")
DBG_FILES = ("/etc/systemd/system/dbg-gpu-uplink.service", "/etc/systemd/system/dbg-gpu-sshd.service",
             "/etc/sudoers.d/dbg-gpu", "/usr/local/sbin/dbg-container-exec", "/usr/local/libexec/dbg-ssh-command")
DBG_DIRS = ("/etc/dbg-gpu", "/etc/dbg-uplink", "/var/lib/dbg-uplink", "/var/lib/dbg-run")
DBG_USERS = ("dbg-uplink", "dbg-run", "dbg-hop", "dbg-relay")
DBG_KEYS = "/etc/ssh/dbg-keys"
DBG_ALLOW = "/etc/ssh/sshd_config.d/10-gpu-debug-allow.conf"     # 舊版的說明請管理員自己建立的
DBG_LABEL = "local.gpu-debug.setup"                             # 舊版建立的容器都有這個標籤
SSHD_MAIN = "/etc/ssh/sshd_config"


def dbg_blocks(text):
    """sshd_config 裡舊版加的區塊（# BEGIN gpu-debug dbg-hop … # END gpu-debug dbg-hop，dbg-relay 也一樣）。"""
    return re.findall(r"^# BEGIN gpu-debug (dbg-hop|dbg-relay)$", text or "", re.M)


def dbg_strip(text):
    for who in ("dbg-hop", "dbg-relay"):
        text = re.sub(rf"^# BEGIN gpu-debug {who}\n(?:.*\n)*?# END gpu-debug {who}(?:\n|\Z)", "", text, flags=re.M)
    return text


def dbg_sudoers_tmp():
    """舊版寫 /etc/sudoers.d/dbg-gpu 寫到一半中斷時留下的暫存檔（sudo 也會讀它們）。"""
    try:
        names = sorted(os.listdir(P("/etc/sudoers.d")))
    except OSError:
        return []
    return [f"/etc/sudoers.d/{n}" for n in names
            if re.fullmatch(r"tmp\w{6,}", n) and "dbg-container-exec" in (read_text(P(f"/etc/sudoers.d/{n}")) or "")]


def dbg_sshd():
    """拿掉 sshd_config 裡舊版的區塊和 10-gpu-debug-allow.conf；sshd -t 不通過就還原。"""
    path = P(SSHD_MAIN)
    old = read_text(path)
    allow = read_text(P(DBG_ALLOW))
    new = dbg_strip(old or "")
    if old is not None and new != old:
        write_file(SSHD_MAIN, new, os.stat(path).st_mode & 0o7777)
    if allow is not None:
        rm_path(DBG_ALLOW)
    r = run(["sshd", "-t", "-f", path], check=False, capture=True, show=False)
    if r.returncode != 0:
        if old is not None and new != old:
            write_file(SSHD_MAIN, old, os.stat(path).st_mode & 0o7777)
        if allow is not None:
            write_file(DBG_ALLOW, allow)
        raise Fail("拿掉舊版的 sshd 設定後，sshd -t 不通過（已經還原）：" + ((r.stderr or "") + (r.stdout or "")).strip())
    run(["systemctl", "try-reload-or-restart", "ssh.service"], check=False)
    if dbg_blocks(new):
        warn(f"{SSHD_MAIN} 裡還有舊版的區塊（少了 # END gpu-debug … 那一行）：請手動刪掉那個 Match User 區塊")


def dbg_found():
    """這台上舊版 GPU 偵錯工具留下的東西：([(說明, 動作, None)], [不會動的說明])。"""
    items, notes = [], []
    units = [u for u in DBG_UNITS if os.path.exists(P(f"/etc/systemd/system/{u}"))]
    if units:
        items.append(("舊版的服務 " + "、".join(units) + "（反向通道、容器入口的 sshd）",
                      lambda: run(["systemctl", "disable", "--now", *units], check=False), None))
    names = []
    if shutil.which("docker"):
        r = run(["docker", "ps", "-a", "--filter", f"label={DBG_LABEL}", "--format", "{{.Names}}"],
                check=False, capture=True, show=False)
        names = sorted((r.stdout or "").split()) if r.returncode == 0 else []
    if names:
        items.append((f"舊版建立的容器：{'、'.join(names)}（裡面在跑的程式會停掉；掛進去的專案資料夾不會動）",
                      lambda: run(["docker", "rm", "-f", *names]), None))
    blocks = dbg_blocks(read_text(P(SSHD_MAIN)))
    if blocks or os.path.exists(P(DBG_ALLOW)):
        what = [f"{SSHD_MAIN} 裡的 Match User {b} 區塊" for b in blocks]
        what += [DBG_ALLOW] if os.path.exists(P(DBG_ALLOW)) else []
        items.append(("舊版的 sshd 設定：" + "、".join(what) + "（改完先用 sshd -t 檢查，不通過就還原）", dbg_sshd, None))
    users = [u for u in DBG_USERS if user_exists(u)]
    keys = [f"{DBG_KEYS}/{u}" for u in ("dbg-hop", "dbg-relay") if os.path.exists(P(f"{DBG_KEYS}/{u}"))]
    if users or keys:
        def drop():
            for u in users:
                drop_user(u)
            for k in keys:
                rm_path(k)
            rmdir_empty(DBG_KEYS)
        items.append(("舊版的帳號和金鑰：" + "、".join(users + keys) + "（它們的連線會中斷）", drop, None))
    files = [f for f in DBG_FILES + DBG_DIRS if os.path.exists(P(f))] + dbg_sudoers_tmp()
    if files:
        try:
            work = json.loads(read_text(P("/etc/dbg-gpu/settings.json")) or "{}").get("work")
        except (ValueError, AttributeError):
            work = None
        if work:
            notes.append(f"舊版的專案資料夾 {work} 和裡面的 debug/ 不會動（舊帳號刪掉以後，那些檔案的擁有者會顯示成數字）")

        def rm_files():
            for f in files:
                rm_path(f)
            run(["systemctl", "daemon-reload"])
        items.append(("舊版的檔案：" + "、".join(files), rm_files, None))
    if os.path.exists(P(SSHD_MAIN + ".before-gpu-debug")):
        notes.append(f"{SSHD_MAIN}.before-gpu-debug 是舊版第一次修改 sshd_config 前的備份，確認不需要以後可以刪掉")
    return items, notes
# ==== 舊版 GPU 偵錯工具（結束）====


ROLES_NAME = {"switch": "Switch（雲主機）", "gpu": "GPU 伺服器", "vm": "VM（tp-gpu-vm）", "build": "建置用的電腦"}
AGAIN = "sudo python3 -I gpu-side.py"

if TEST:      # 測試時，GPU 伺服器的位址改成測試環境的
    SERVER = os.environ.get("TP_TEST_SERVER", SERVER)


# ======================================================================
# Switch（雲主機）
# ======================================================================

def server_error(value):
    if valid_ipv4(value):
        addr = ipaddress.ip_address(value)
        if any(addr in ipaddress.ip_network(prefix) for prefix in (
                "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")):
            if addr not in ipaddress.ip_network("172.31.250.0/23"):
                return None
    return "請用 VPN 上 GPU 伺服器的私網 IPv4 位址，避免與 VM 或容器網段重疊"


def configure_server(st):
    global SERVER
    value = st.get("vpn_server")
    if TEST and os.environ.get("TP_TEST_SERVER"):
        SERVER = os.environ["TP_TEST_SERVER"]
        return
    if no_switch(st):                   # 只在 GPU 角色包：從頭就不使用 Switch 時，沒有 VPN 位址要填
        return
    if not value or SET_SERVER:
        first = ask("GPU 伺服器在 VPN 上的私網 IPv4（各後端角色必須相同）", check=server_error)
        if ROLE == "gpu" and first not in local_ipv4s():
            raise Fail("這台 GPU 伺服器尚未配置該位址，請先確認 VPN。")
        if not yes(f"僅在本機管理狀態保存 {first}，已獨立核對？", False):
            raise Stop("尚未確認地址，未變更設定")
        st["vpn_server"] = value = first
        save_state(st)
        if SET_SERVER:
            say("請繼續選單套用位址更新。主機選 4、Switch 選 9，VM 請核對新開通碼。")
    if server_error(value):
        raise Fail("本機 VPN 位址不合規，請用 --set-server 重新設定")
    SERVER = value


def switch_role():
    begin("switch", "Switch 伺服器")
    st = load_state()
    configure_server(st)
    offer_remove_other_kits()
    if "relay" not in st["done"]:
        st["tunnel"] = 1        # 這一版從頭設定
        save_state(st)
    elif not st.get("tunnel"):
        # 上一版登記的是同事自己的金鑰（Claude Code 伺服器直接登入這台）。這一版只登記跳板機的通道金鑰
        keys = relay_keys()
        say("這一版改成：由跳板機上的通道服務登入這台 Switch（用跳板機為每位同事產生的通道金鑰），"
            "同事自己的金鑰不再登記在這台；Switch 碼也多了 GPU 伺服器和容器埠的範圍，要產生新的 Switch 碼交給跳板機的管理員。")
        if keys:
            say("這台目前登記的是上一版的金鑰（同事自己的）：" + "、".join(k["name"] for k in keys))
            if not yes("全部移除？（之後每位同事會重新開通：GPU 伺服器的管理員送來他的開通碼時，在這裡選「登記同事」重新登記）"):
                raise Stop("選擇先不移除")
            for k in keys:
                relay("remove", k["name"])
        st["done"] = [k for k in st["done"] if k != "code"]
        st["tunnel"] = 1
        save_state(st)
    now = sorted({d.rpartition(":")[0] for d in relay_current()[1]})
    to = "、".join(now) if "relay" in st["done"] and now else SERVER    # 做過的話寫實際轉送到的位址
    run_steps(st, [
        ("relay", f"貼上跳板碼，建立轉送帳號 tp-relay：只接受跳板機，只能轉到 {to} 的 {PORT_FIRST}–{PORT_LAST} 埠",
         sw_relay),
        ("code", "產生 Switch 碼，交給跳板機的管理員", sw_code),
    ])
    mismatch = sw_server_mismatch()
    if mismatch:
        warn(mismatch + "。")
    menu_loop("Switch", [
        ("1", "登記同事（貼上 VM 產生的開通碼）", lambda: sw_grant()),
        ("2", "移除同事", relay_remove),
        ("3", "列出已登記的同事", lambda: relay("list", check=False)),
        ("4", "檢查設定", lambda: relay("check", check=False)),
        ("5", "送出測試連線給 GPU 伺服器（GPU 伺服器找 SWITCH_IP 時用）", sw_probe),
        ("6", "再印一次 Switch 碼", lambda: sw_show(st)),
        ("7", "跳板機的出口 IP 改了（貼上新的跳板碼）", lambda: sw_relay(st, again=True)),
        ("8", "這台 Switch 的位址或 SSH 埠改了（重新產生 Switch 碼）", lambda: sw_code(st)),
        ("9", "GPU 伺服器的位址改了（先用 --set-server 更新本機設定）", lambda: sw_server(st)),
    ])


def sw_server_mismatch():
    """轉送帳號轉送到的位址和本機設定的 VPN 位址 不同時（例如尚未套用更新），回傳說明。"""
    _, dests = relay_current()
    olds = sorted({d.rpartition(":")[0] for d in dests})
    if not olds or olds == [SERVER]:
        return None
    return (f"這台的轉送帳號轉送到 {'、'.join(olds)}，本機設定的 VPN 位址卻是 {SERVER}。換了新版的設定包以後，"
            "請用 --set-server 改回這台用的值；GPU 伺服器真的換了位址，才在用 --set-server 確認後選 9")


def sw_relay(st, again=False):
    mismatch = sw_server_mismatch()
    if mismatch:
        raise Fail(mismatch)
    data = code_read("JUMP", "貼上跳板碼（還沒拿到就直接按 Enter，先離開）：")
    if not data:
        if again:
            return
        raise Stop("等跳板機的管理員給的跳板碼")
    dest = f"{SERVER}:{PORT_FIRST}-{PORT_LAST}"
    say(f"接下來用 setup-relay.sh 建立轉送帳號 tp-relay：只能從 {data['from']} 登入，只能轉送到 {dest}。")
    say("它只改 tp-relay 這個帳號的 sshd 設定；套用前會比對 root 和其他帳號的有效設定，有任何不同就還原。")
    if not yes("執行？"):
        if again:
            return
        raise Stop("選擇先不執行")
    relay_setup(data["from"], [dest])
    st["from"] = data["from"]
    save_state(st)
    if again and st.get("public"):
        say(f"記得把雲端防火牆的 SSH（{st['port']}/tcp）改成只開放給 {data['from']}。")


def sw_code(st):
    mismatch = sw_server_mismatch()
    if mismatch:
        raise Fail(mismatch)
    public = ask("跳板機連到這台 Switch 用的位址（IPv4 或經核實的主機名稱）", st.get("public"), check=check_host)
    if public == SERVER:
        raise Fail("Switch 入口不能與 GPU 宿主機的位址相同。")
    st["public"] = public
    if is_private(st["public"]):
        warn(f"{st['public']} 是私有位址。跳板機要連得到這個位址；一般雲主機要填公開 IP。")
    st["port"] = int(ask("這台 Switch 的 SSH 埠", st.get("port") or local_ssh_port(), check=check_port))
    save_state(st)
    sw_show(st)
    say(f"還要做：雲端防火牆（安全群組）的 SSH（{st['port']}/tcp）只開放給跳板機的出口 IP（{st['from']}），"
        "以及你們管理 Switch 用的位址。")
    say("GPU 伺服器設定到「找出 SWITCH_IP」時，回到這台執行 gpu-side.py，選「送出測試連線」。")


def sw_show(st):
    mismatch = sw_server_mismatch()
    if mismatch:
        raise Fail(mismatch)
    key = local_hostkey()       # 每次重讀：重灌、還原快照或重新產生主機金鑰後，Switch 碼要帶新的
    if key != st.get("hostkey"):
        if st.get("hostkey"):
            warn("這台 Switch 的主機金鑰和上次產生 Switch 碼時不同（重灌、還原快照或重新產生過主機金鑰）。"
                 "下面的 Switch 碼已經換成目前的金鑰：交給跳板機的管理員重新貼上。在那之前，跳板機的通道會因為"
                 "主機金鑰不符而拒絕連線（不會自動接受新的金鑰）。同事那邊不用做什麼。")
        st["hostkey"] = key
        save_state(st)
    code_show("SWITCH", {"switch": st["public"], "port": st["port"], "hostkey": st["hostkey"], "server": SERVER,
                         "first": PORT_FIRST, "last": PORT_LAST}, "跳板機的管理員")
    say("跳板機的管理員會在跳板機上執行 claude-side.py，貼上 Switch 碼。Switch 碼裡有這台 Switch 的位址，只交給跳板機的管理員，"
        "請用公司核准的方式傳送。")


def sw_server(st):
    """GPU 伺服器的位址改了：轉送的範圍和已登記的同事都改到 SERVER（來源限制、每個人的容器埠不變），再產生 Switch 碼。"""
    frm, dests = relay_current()
    dest = f"{SERVER}:{PORT_FIRST}-{PORT_LAST}"
    moved = [k for k in relay_keys() if k["dest"].rpartition(":")[0] != SERVER]
    if dests == expand_dest(dest) and not moved:
        ok(f"這台已經是轉送到 {SERVER}，不用改。GPU 伺服器換了位址的話，先用 --set-server "
           "改成新的位址，再選一次。")
        return
    old = "、".join(sorted({d.rpartition(":")[0] for d in dests}))
    say(f"接下來把轉送帳號 tp-relay 能轉送的位址從 {old} 改成 {SERVER}"
        f"（埠一樣是 {PORT_FIRST}–{PORT_LAST}，一樣只接受跳板機 {frm}），")
    say(f"已登記的同事改成轉送到 {SERVER} 的同一個容器埠：{'、'.join(k['name'] for k in moved) or '（沒有）'}。")
    if not yes("執行？"):
        return
    relay("setup", "--from", frm, dest)
    if moved:
        say("改登記的同事（上面如果有「不一致」的注意事項，指的就是他們）：")
    for k in moved:
        relay("add", k["name"], f"{SERVER}:{k['dest'].rpartition(':')[2]}", k["key"])
    relay("check")
    sw_show(st)
    say("請跳板機的管理員在跳板機選「Switch 碼換了」，貼上上面的 Switch 碼。只是換了位址（VM 和容器沒有重建）的話，同事那邊不用做什麼。")


def sw_grant():
    """登記開通碼裡的通道金鑰：跳板機為這位同事產生的金鑰，只能轉送到他的容器（GPU 伺服器 IP:容器埠）。"""
    data = code_read("GRANT", "貼上開通碼（直接按 Enter 回到選單）：")
    if not data:
        return
    dest = f"{data['server']}:{data['port']}"
    if dest not in relay_current()[1]:
        hosts = "、".join(sorted({d.rpartition(":")[0] for d in relay_current()[1]})) or SERVER
        raise Fail(f"開通碼的目的地 {dest} 不在這台 Switch 能轉送的範圍（{hosts} 的 {PORT_FIRST}–{PORT_LAST} 埠）。"
                   "請確認 VM 和 Switch 上的 gpu-side.py 是同一版，設定的 VPN 位址 也相同")
    say(f"登記 {data['name']} 的通道金鑰（指紋 {fingerprint(data['tunnel'])}）：只能從跳板機登入，只能轉送到 {dest}。")
    if relay_register(data["name"], data["tunnel"], dest):
        code_show("GRANT", data, "跳板機的管理員")
        say("把上面的開通碼交給跳板機的管理員：對方在跳板機上選「開通同事」貼上，跳板會核對通道真的連到"
            f"{data['name']} 的容器，再產生連線碼給 {data['name']}。")


def sw_probe():
    say(f"連 {SERVER} 的 {PORT_FIRST} 埠三次。連不上沒關係，只是讓 GPU 伺服器看到從這台送出的封包。")
    for i in range(3):
        try:
            with socket.create_connection((SERVER, PORT_FIRST), timeout=5):
                r = "連上了"
        except ConnectionRefusedError:
            r = "被拒絕（GPU 伺服器收到了，但那個埠還沒有服務）"
        except socket.timeout:
            r = "逾時"
        except OSError as e:
            r = e.strerror or str(e)
        say(f"  第 {i + 1} 次：{r}")
        if i < 2:
            time.sleep(2)


# ======================================================================
# GPU 伺服器
# ======================================================================
VM_NAME = "tp-gpu-vm"
VM_IP = "172.31.251.2"
HOST_VM_IP = "172.31.251.1"
VIRSH = ["virsh", "-c", "qemu:///system"]
IMAGES = "/var/lib/libvirt/images"
DISK = f"{IMAGES}/tp-gpu-vm.qcow2"
SEED = f"{IMAGES}/tp-gpu-vm-seed.iso"
IMAGE_URL = "https://cloud-images.ubuntu.com/noble/current/"
IMAGE_FILE = "noble-server-cloudimg-amd64.img"
GRUB_DROPIN = "/etc/default/grub.d/90-tp-vfio.cfg"
MODPROBE_CONF = "/etc/modprobe.d/tp-vfio.conf"
INITRAMFS_MODULES = "/etc/initramfs-tools/modules"
APT_SITES = "archive.ubuntu.com:80 security.ubuntu.com:80 download.docker.com:443 nvidia.github.io:443"
HOST_PKGS = ["qemu-system-x86", "libvirt-daemon-system", "virtinst", "ovmf", "cloud-image-utils",
             "ubuntu-cloudimage-keyring", "nftables", "tcpdump", "qemu-utils", "libvirt-clients",
             "pciutils", "curl", "gpgv", "openssh-client"]
HOST_FILES = ["vm-firewall.sh", "tp-vm-check.py", "tp-gpu-vm", "tp-vm-network.xml",
              "cloud-init/user-data.yaml", "cloud-init/network-config.yaml", "cloud-init/meta-data.yaml",
              "systemd/tp-vm-guard.service", "systemd/tp-vm-guard.timer",
              "systemd/tp-vm-proxy@.service", "systemd/tp-vm-proxy@.socket"]
ADMIN_KEY_TYPES = ("ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521", "ssh-rsa")
RESERVE_CONF = "/etc/default/tp-vm-reserve"           # 保留給 VM 的 GPU、CPU、大分頁（hook 和 tp-vm-guard 照它檢查）
HUGEPAGES_CONF = "/etc/sysctl.d/90-tp-hugepages.conf"  # 開機時保留大分頁
HUGE_DIR = "/sys/kernel/mm/hugepages/hugepages-2048kB"
SLICES = ("system.slice", "user.slice", "init.scope")  # GPU 伺服器自己的程式都在這三個底下；VM 在 machine.slice
HOST_MIN_CPUS = 2                                      # GPU 伺服器自己至少留幾個 CPU
# 這個腳本寫的設定檔開頭的說明。換了新版的設定包時，「套用新版的設定包」只把說明換成這裡的，設定本身不動
GRUB_NOTE = ("# tp-gpu（gpu-side.py 寫入）：開啟 IOMMU，開機時把要直通給 VM 的 GPU 交給 vfio-pci。\n"
             "# 要恢復原狀：刪掉這個檔案，執行 sudo update-grub，再重新開機。\n")
MODPROBE_NOTE = "# tp-gpu（gpu-side.py 寫入）：vfio-pci 比顯示和音效的驅動先載入\n"
RESERVE_NOTE = (f"# tp-gpu（gpu-side.py 寫入）：保留給 {VM_NAME} 的 GPU、CPU、記憶體（2 MB 大分頁的數目）。\n"
                "# 要改請執行 sudo python3 -I gpu-side.py，選「VM 的 CPU 和記憶體」\n")


def hugepages_note(mem):
    return f"# tp-gpu（gpu-side.py 寫入）：開機時保留給 {VM_NAME} 的記憶體（{mem} GB）\n"


def gpu_role():
    begin("gpu", "GPU 伺服器")
    st = load_state()
    configure_server(st)
    offer_remove_other_kits()
    run_steps(st, [
        ("check", "確認這台是 GPU 伺服器", gpu_check),
        ("packages", "安裝套件：QEMU、libvirt、OVMF、cloud-image-utils、nftables、tcpdump", gpu_packages),
        ("vfio", "GPU 直通：開啟 IOMMU，開機時把 4090 交給 vfio-pci", gpu_vfio),
        ("vfio_ok", "重新開機，確認 4090 已經由 vfio-pci 接管", gpu_vfio_ok),
        ("network", "建立 VM 專用的隔離網路 tp-vm", gpu_network),
        ("switch_ip", "找出 SWITCH_IP（GPU 伺服器看到的 Switch 來源 IP）", gpu_switch_ip),
        ("guard", "防火牆、libvirt hook、每分鐘的檢查、轉送埠", gpu_guard),
        ("reserve", "保留給 VM 的 GPU、CPU、記憶體（GPU 伺服器其他的程式和其他 VM 都不能用）", gpu_reserve),
        ("image", "下載 Ubuntu 24.04 雲端映像，驗證後做成 VM 的磁碟", gpu_image),
        ("vm", f"建立並啟動 VM {VM_NAME}", gpu_vm),
        ("handoff", "等 VM 開機，印出進 VM 繼續設定的指令", gpu_handoff),
    ])
    direct_next(st)                     # 只在 GPU 角色包：從頭就不使用 Switch、還沒設定直連時提醒
    mismatch = gpu_server_mismatch()
    if mismatch:
        warn(mismatch + "。")
    elif any(gpu_kit_plan(st)):
        say("這台裝的檔案和這份設定包不同：要換成這一版的話選 6。")
    menu_loop("GPU 伺服器", [
        ("1", "檢查（防火牆、VM 的設定、轉送埠）", gpu_status),
        ("2", "再印一次進 VM 的指令", lambda: gpu_vm_hint(st, again=True)),
        ("3", "重新找 SWITCH_IP（Switch 的來源 IP 改了）", lambda: gpu_switch_ip(st, again=True)),
        ("4", "這台的位址改了（先用 --set-server 更新本機設定）", lambda: gpu_server(st)),
        ("5", "VM 的 CPU 和記憶體（保留給 VM、其他程式不能用的部分）", lambda: gpu_reserve(st, again=True)),
        ("6", "套用新版的設定包（換了這個資料夾的檔案以後）", lambda: gpu_kit(st)),
        ("7", "直連（這台主動連到跳板機，不經 Switch）", lambda: gpu_direct(st)),
    ])


def gpu_check(st):
    ips = local_ipv4s()
    if SERVER not in ips:
        raise Fail(f"這台沒有 {SERVER} 這個位址（目前有 {'、'.join(ips) or '沒有'}）。如果 GPU 伺服器的 IP 不是 {SERVER}，"
                   "請把各後端的 VPN 位址用 --set-server 改成正確的值")
    if not re.search(r"^flags\s*:.*\b(vmx|svm)\b", read_text(P("/proc/cpuinfo")) or "", re.M):
        raise Fail("CPU 的虛擬化功能沒有開：請在 BIOS 開啟 Intel VT-x（AMD 是 SVM），再執行一次")
    missing = [f for f in HOST_FILES if not os.path.exists(os.path.join(KIT, "host", f))]
    if missing:
        raise Fail(f"設定包不完整，少了 host/{'、host/'.join(missing)}。請核對並重新取得本版 GPU 角色包。")
    osr = os_release()
    if osr.get("VERSION_ID") != "22.04":
        warn(f"這份設定是照 Ubuntu 22.04 寫的，這台是 {osr.get('PRETTY_NAME', '不明')}")
    ok(f"{osr.get('PRETTY_NAME', 'Linux')}，有 {SERVER}，CPU 支援虛擬化")


def gpu_packages(st):
    missing = [p for p in HOST_PKGS if not pkg_installed(p)]
    if not missing:
        ok("需要的套件都已安裝")
        return
    say("要安裝：" + " ".join(missing))
    if not yes("執行 apt-get install？"):
        raise Stop("選擇先不安裝")
    st["pkgs"] = sorted(set(st.get("pkgs", [])) | set(missing))     # 移除時列出來（不自動移除）
    save_state(st)
    apt_install(missing)


def pci_devices():
    base = P("/sys/bus/pci/devices")
    out = {}
    for a in sorted(os.listdir(base)):
        vals = [(read_text(os.path.join(base, a, f)) or "").strip() for f in ("vendor", "device", "class")]
        if all(vals):
            out[a] = dict(zip(("vendor", "device", "class"), vals))
    return out


def find_gpus(devs):
    """NVIDIA 的顯示卡：每張卡是同一個插槽上的所有功能（顯示、音效…）。"""
    slots = {}
    for a, d in devs.items():
        if d["vendor"] == "0x10de":
            slots.setdefault(a.rsplit(".", 1)[0], []).append(a)
    return [sorted(fs) for _, fs in sorted(slots.items())
            if any(devs[f]["class"].startswith(("0x0300", "0x0302")) for f in fs)]


def describe(addr):
    r = run(["lspci", "-nn", "-s", addr], check=False, capture=True, show=False)
    return (r.stdout or "").strip() or addr


def driver_of(addr):
    link = P(f"/sys/bus/pci/devices/{addr}/driver")
    return os.path.basename(os.readlink(link)) if os.path.islink(link) else None


def pci_id(d):
    return f"{d['vendor'][2:]}:{d['device'][2:]}"


def nvidia_users():
    """開著 /dev/nvidia* 的程式：[(PID, 名稱)]。"""
    proc, out = P("/proc"), []
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError:
        return out
    for pid in pids:
        try:
            fds = os.listdir(f"{proc}/{pid}/fd")
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(f"{proc}/{pid}/fd/{fd}")
            except OSError:
                continue
            if target.startswith("/dev/nvidia"):
                out.append((int(pid), (read_text(f"{proc}/{pid}/comm") or "?").strip()))
                break
    return sorted(out)


def gpu_vfio(st):
    devs = pci_devices()
    gpus = find_gpus(devs)
    if not gpus:
        raise Fail("找不到 NVIDIA 的顯示卡（/sys/bus/pci/devices 裡沒有 vendor 0x10de 的顯示裝置）")
    funcs = gpus[0]
    if len(gpus) > 1:
        c = choose("有不只一張 NVIDIA 顯示卡，要直通哪一張？", [(str(i + 1), describe(g[0])) for i, g in enumerate(gpus)])
        if c == "q":
            raise Stop("沒有選要直通的顯示卡")
        funcs = gpus[int(c) - 1]
    ids = sorted({pci_id(devs[a]) for a in funcs})
    say("要直通給 VM 的裝置（同一張卡的所有功能）：")
    for a in funcs:
        say("  " + describe(a))
    st["gpu"] = {"addrs": funcs, "ids": ids}
    save_state(st)
    same = [a for a, d in devs.items() if a not in funcs and pci_id(d) in ids]
    if same:
        warn(f"這些裝置的 ID 一樣，開機時也會被 vfio-pci 接管：{'、'.join(same)}")
    if all(driver_of(a) == "vfio-pci" for a in funcs):
        ok("這些裝置已經由 vfio-pci 接管，不用修改")
        return
    if any((read_text(P(f"/sys/bus/pci/devices/{a}/boot_vga")) or "").strip() == "1" for a in funcs):
        warn("這張卡是開機時的顯示卡（boot_vga=1）：主機的開機畫面會佔住它的一段記憶體，交給 VM 之後，"
             "VM 可能用不了它（主機的 dmesg 會出現 vfio-pci … BAR … can't reserve）。"
             "最好在 BIOS 把開機顯示改成主機板內建的顯示或 BMC；做不到時，請看 README-IT.md 的「4090 是開機顯示卡」")
    now = {a: driver_of(a) for a in funcs}
    say("目前的驅動：" + "、".join(f"{a} {d or '沒有'}" for a, d in now.items()))
    if any(d not in (None, "vfio-pci") for d in now.values()):
        say("重新開機之後，這張卡就只給 VM 用：GPU 伺服器自己（包括上面的程式和其他 VM）都不能再用它。")
        users = nvidia_users()
        if users:
            warn("現在有程式開著 NVIDIA 的裝置檔（/dev/nvidia*）：" + "、".join(f"{n}（PID {p}）" for p, n in users)
                 + "。請先確認重新開機後它們不再需要這張卡")
        if not yes("確定要把這張卡只給 VM 用嗎？", False):
            raise Stop("選擇先不直通這張卡")
    intel = "GenuineIntel" in (read_text(P("/proc/cpuinfo")) or "")
    params = (["intel_iommu=on"] if intel else []) + ["iommu=pt", "vfio-pci.ids=" + ",".join(ids)]
    st["vfio_params"] = params
    save_state(st)
    say("BIOS 要先設定好（腳本改不了 BIOS）：")
    say("  - Intel VT-x 和 VT-d（AMD 是 SVM 和 IOMMU）：開啟")
    say("  - Above 4G Decoding：開啟；Resizable BAR：關閉")
    say("  - 開機時的顯示盡量用主機板內建的顯示或 BMC，不要用這張卡")
    if not yes("BIOS 都設定好了嗎？"):
        raise Stop("先設定 BIOS")
    say("接下來會：")
    say(f"  - 寫入 {GRUB_DROPIN}：開機參數加上 {' '.join(params)}")
    say(f"  - 寫入 {MODPROBE_CONF}：讓 vfio-pci 比顯示和音效的驅動先載入")
    say(f"  - 在 {INITRAMFS_MODULES} 加上 vfio、vfio_iommu_type1、vfio_pci")
    say("  - 執行 update-grub、update-initramfs -u -k all")
    if not yes("執行？"):
        raise Stop("選擇先不執行")
    write_file(GRUB_DROPIN, GRUB_NOTE + f'GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT {" ".join(params)}"\n')
    write_file(MODPROBE_CONF, MODPROBE_NOTE
               + "softdep nvidia pre: vfio-pci\nsoftdep nouveau pre: vfio-pci\nsoftdep snd_hda_intel pre: vfio-pci\n")
    mods = read_text(P(INITRAMFS_MODULES)) or ""
    add = [m for m in ("vfio", "vfio_iommu_type1", "vfio_pci") if not re.search(rf"^{m}\s*$", mods, re.M)]
    if add:
        sep = "" if not mods or mods.endswith("\n") else "\n"
        write_file(INITRAMFS_MODULES, mods + sep + "".join(m + "\n" for m in add), backup=True)
    run(["update-grub"])
    cfg = read_text(P("/boot/grub/grub.cfg"))
    if cfg is not None and not all(p in cfg for p in params):
        raise Fail(f"update-grub 之後，/boot/grub/grub.cfg 裡沒有 {' '.join(params)}。"
                   f"可能有其他設定蓋掉了 GRUB_CMDLINE_LINUX_DEFAULT，請檢查 /etc/default/grub 和 /etc/default/grub.d/")
    run(["update-initramfs", "-u", "-k", "all"])
    st["vfio_boot"] = boot_id()
    save_state(st)


def gpu_vfio_ok(st):
    addrs = st["gpu"]["addrs"]
    drivers = {a: driver_of(a) for a in addrs}
    if not all(d == "vfio-pci" for d in drivers.values()):
        if st.get("vfio_boot") and st["vfio_boot"] == boot_id():
            say("設定已經寫好，要重新開機才會生效。")
            reboot_now(AGAIN)
        cmdline = (read_text(P("/proc/cmdline")) or "").split()
        missing = [p for p in st.get("vfio_params", []) if p not in cmdline]
        if missing:
            raise Fail(f"開機參數沒有生效（少了 {' '.join(missing)}）：請看 {GRUB_DROPIN} 和 update-grub 的輸出，"
                       "再重新開機")
        groups = P("/sys/kernel/iommu_groups")
        if not os.path.isdir(groups) or not os.listdir(groups):
            raise Fail("IOMMU 沒有啟用：請確認 BIOS 的 VT-d（AMD 是 IOMMU）已經開啟")
        now = "、".join(f"{a} 是 {d or '沒有驅動'}" for a, d in drivers.items())
        raise Fail(f"顯示卡沒有交給 vfio-pci（{now}）。請看 lspci -nnk -d 10de: 和 sudo dmesg | grep -i vfio")
    devs = pci_devices()
    others = set()
    for a in addrs:
        grp = os.path.realpath(P(f"/sys/bus/pci/devices/{a}/iommu_group"))
        for m in os.listdir(os.path.join(grp, "devices")):
            if m not in addrs and not devs.get(m, {}).get("class", "").startswith("0x0604"):
                others.add(m)
    if others:
        raise Fail("顯示卡所在的 IOMMU 群組還有其他裝置，它們會一起被 VM 控制："
                   + "；".join(describe(m) for m in sorted(others))
                   + "。請把顯示卡換到別的插槽（不要用 ACS override 強制拆開群組）")
    ok("顯示卡由 vfio-pci 接管，它的 IOMMU 群組裡沒有其他裝置")


def net_info(name):
    r = run([*VIRSH, "net-info", name], check=False, capture=True, show=False)
    if r.returncode != 0:
        return None
    return {k: v for k, v in re.findall(r"^(\w+):\s+(\S+)", r.stdout, re.M)}


def domains():
    r = run([*VIRSH, "list", "--all", "--name"], check=False, capture=True, show=False)
    return [x.strip() for x in (r.stdout or "").splitlines() if x.strip()]


def domains_using_net(net):
    """接到 libvirt 網路 net 的 VM（看現在的設定，也看下次開機的設定）。"""
    users = []
    for dom in domains():
        xml = "".join(run([*VIRSH, "dumpxml", *opt, dom], check=False, capture=True, show=False).stdout or ""
                      for opt in ([], ["--inactive"]))
        if re.search(r"<source\s[^>]*\bnetwork=(['\"])" + re.escape(net) + r"\1", xml):
            users.append(dom)
    return users


def gpu_network(st):
    d = net_info("default")
    if d and (d.get("Active") == "yes" or d.get("Autostart") == "yes"):
        users = [x for x in domains_using_net("default") if x != VM_NAME]
        if users:
            warn(f"libvirt 預設的 NAT 網路 default 有別的 VM 在用（{'、'.join(users)}），不停用它。"
                 f"{VM_NAME} 不會接到它：VM 每次啟動前的檢查和每分鐘的檢查，都只允許 {VM_NAME} 接 tp-vm 網路")
        else:
            say("停用 libvirt 預設的 NAT 網路 default（沒有 VM 接到它），免得之後有 VM 不小心接上去。"
                "要恢復：sudo virsh net-autostart default && sudo virsh net-start default")
            if d.get("Active") == "yes":
                run([*VIRSH, "net-destroy", "default"])
            if d.get("Autostart") == "yes":
                run([*VIRSH, "net-autostart", "--disable", "default"])
            st["default_net_off"] = True        # 移除時改回來
            save_state(st)
    if net_info("tp-vm") is None:
        run([*VIRSH, "net-define", os.path.join(KIT, "host", "tp-vm-network.xml")])
    t = net_info("tp-vm") or {}
    if t.get("Autostart") != "yes":
        run([*VIRSH, "net-autostart", "tp-vm"])
    if t.get("Active") != "yes":
        run([*VIRSH, "net-start", "tp-vm"])
    xml = run([*VIRSH, "net-dumpxml", "tp-vm"], capture=True, show=False).stdout
    run(["python3", "-I", os.path.join(KIT, "host", "tp-vm-check.py"), "check", "-"], input=xml)
    addr = run(["ip", "-4", "-o", "addr", "show", "dev", "tpvm0"], check=False, capture=True, show=False).stdout
    if f"{HOST_VM_IP}/30" not in (addr or ""):
        raise Fail(f"tpvm0 沒有 {HOST_VM_IP}/30：請看 sudo virsh net-dumpxml tp-vm")
    ok(f"隔離網路 tp-vm：tpvm0 是 {HOST_VM_IP}/30，不轉送、不做 NAT、沒有 DHCP 和 DNS")


def check_switch_ip(v):
    try:
        net = ipaddress.IPv4Network(v)
    except ValueError:
        net = None
    if net is None or str(net.network_address) != v.split("/")[0] or net.prefixlen < 24 or "/0" in v:
        return "要是一個 IPv4 位址，或 /24 到 /32 的網段（寫網路位址）"
    return None


def gpu_switch_ip(st, again=False):
    if direct_switch_off(st, again):    # 只在 GPU 角色包：不使用 Switch 時，第一次設定跳過，之後停在這裡
        return
    mismatch = gpu_server_mismatch()
    if mismatch:
        raise Fail(mismatch)
    say("要找出 GPU 伺服器看到的 Switch 來源 IP。VPN 可能會轉換位址，所以實際看一次。")
    c = choose("怎麼找？", [
        ("1", f"現在偵測：這裡等 3 分鐘，請同時在 Switch 上執行 gpu-side.py，選「送出測試連線」"),
        ("2", "已經知道，直接輸入")])
    if c == "q":
        if again:
            return
        raise Stop("還沒找 SWITCH_IP")
    ip = None
    if c == "1":
        say(f"等從 Switch 連到 {SERVER} 的 {PORT_FIRST} 埠的封包…")
        flt = f"tcp[tcpflags] & tcp-syn != 0 and dst host {SERVER} and dst port {PORT_FIRST}"
        try:
            r = run(["tcpdump", "-ni", "any", "-c", "1", "-l", flt], check=False, capture=True, timeout=180)
            m = re.search(r"\bIP (\d+\.\d+\.\d+\.\d+)\.\d+ > ", r.stdout or "")
        except Fail:
            m = None
        if not m:
            raise Fail(f"3 分鐘內沒有收到封包：請確認 Switch 經 VPN 連得到 {SERVER}，中間的防火牆也開了 "
                       f"{PORT_FIRST}–{PORT_LAST}/tcp")
        say(f"收到從 {m.group(1)} 送來的連線。")
        if yes(f"SWITCH_IP 就用 {m.group(1)}？"):
            ip = m.group(1)
    if ip is None:
        ip = ask("SWITCH_IP", st.get("switch_ip"), check=check_switch_ip)
    old_ip = st.get("switch_ip")
    st["switch_ip"] = ip
    save_state(st)
    say("如果這是 VPN 的共用位址（其他 VPN 使用者連進來也是這個位址），請看 README-IT.md「來源 IP 檢查的限制」。")
    if again and "guard" in st["done"]:
        gpu_firewall(st)
        ufw_allow(st, old_from=old_ip)


def gpu_firewall(st):
    st = direct_firewall(st)            # 只在 GPU 角色包：Switch 的入口已經停用時 SWITCH_IP 是 none
    # 設定檔寫入後，每分鐘的 tp-vm-guard 也會套用它，所以這裡直接套用，不再另外詢問
    write_file("/etc/default/tp-vm-firewall", f"SWITCH_IP={st['switch_ip']}\nPORTS={PORT_FIRST}-{PORT_LAST}\n")
    run(["sh", P("/srv/tp-vm/vm-firewall.sh"), "apply"])
    run(["sh", P("/srv/tp-vm/vm-firewall.sh"), "status"])


def ufw_allow(st, old_from=None, old_to=None):
    """ufw 有啟用時，放行 Switch 連到轉送埠。換了位址時（old_from：舊的 SWITCH_IP，old_to：這台舊的位址），
    也刪掉舊位址的那一條。"""
    r = run(["ufw", "status"], check=False, capture=True, show=False) if shutil.which("ufw") else None
    if r and re.search(r"^Status: active", r.stdout or "", re.M):
        say("這台有啟用 ufw，放行 Switch 連到轉送埠：")
        run(["ufw", "allow", "proto", "tcp", "from", st["switch_ip"], "to", SERVER, "port",
             f"{PORT_FIRST}:{PORT_LAST}"])
        if (old_from or old_to) and (old_from or st["switch_ip"], old_to or SERVER) != (st["switch_ip"], SERVER):
            run(["ufw", "delete", "allow", "proto", "tcp", "from", old_from or st["switch_ip"], "to", old_to or SERVER,
                 "port", f"{PORT_FIRST}:{PORT_LAST}"], check=False)


def ports_in_use():
    """PORT_FIRST–PORT_LAST 裡有別的程式在等連線的位址（tp-vm-proxy 自己的不算）：[說明]。"""
    r = run(["ss", "-Hltnp"], check=False, capture=True, show=False)
    u = run(["systemctl", "list-units", "--type=socket", "--state=listening", "--no-legend", "tp-vm-proxy@*"],
            check=False, capture=True, show=False)
    ours = {f"{SERVER}:{p}" for p in re.findall(r"tp-vm-proxy@(\d+)\.socket", u.stdout or "")}
    busy = []
    for line in (r.stdout or "").splitlines():
        f = line.split()
        if len(f) < 4:
            continue
        port = f[3].rsplit(":", 1)[-1]
        if port.isdigit() and PORT_FIRST <= int(port) <= PORT_LAST and f[3] not in ours:
            busy.append(f[3] + (f"（{' '.join(f[5:])}）" if len(f) > 5 else ""))
    return busy


def set_shell_vars(path, values):
    """在 KEY=VALUE 格式的設定檔裡設定幾個值（有就改，沒有就加在最後）。"""
    lines = (read_text(P(path)) or "").splitlines()
    for k, v in values.items():
        idx = [i for i, line in enumerate(lines) if re.match(rf"\s*{k}=", line)]
        if idx:
            lines[idx[-1]] = f"{k}={v}"
        else:
            lines.append(f"{k}={v}")
    write_file(path, "\n".join(lines) + "\n", backup=True)


def gpu_guard(st):
    if direct_guard(st):                # 只在 GPU 角色包：不使用 Switch 時不裝轉送埠
        return
    busy = ports_in_use()
    if busy:
        raise Fail(f"{PORT_FIRST}–{PORT_LAST} 埠要留給同事的容器（轉送埠；防火牆也會讓這些埠只接受 Switch 連進來），"
                   "但已經有別的程式在用：\n    " + "\n    ".join(busy) + "\n  請先停掉這些程式或改用別的埠，再執行一次")
    others = [x for x in domains() if x != VM_NAME]
    say("接下來會：")
    say("  - 把 vm-firewall.sh、tp-vm-check.py 放到 /srv/tp-vm（只有 root 能修改）")
    say(f"  - 寫入 /etc/default/tp-vm-firewall（SWITCH_IP={st['switch_ip']}），套用 GPU 伺服器的防火牆")
    say("  - 安裝 libvirt hook：VM 每次啟動前先套用防火牆、檢查設定")
    say("  - 啟用 tp-vm-guard.timer：每分鐘檢查一次，有問題就關掉 VM")
    say(f"  - 啟用轉送埠 tp-vm-proxy@{PORT_FIRST}–{PORT_LAST}.socket（之後新增同事就不用再動這台）")
    say("  - 關機時先正常關閉 VM（/etc/default/libvirt-guests 的 ON_SHUTDOWN=shutdown；直通 GPU 的 VM 不能暫停保存）")
    if others:
        warn(f"libvirt-guests 的設定是整台共用的：這台其他的 VM（{'、'.join(others)}）關機時也會改成正常關閉，"
             "不再是暫停保存")
    if not yes("執行？"):
        raise Stop("選擇先不執行")
    mkdir("/srv/tp-vm")
    for f in ("vm-firewall.sh", "tp-vm-check.py"):
        install_file(os.path.join(KIT, "host", f), f"/srv/tp-vm/{f}")
    gpu_firewall(st)
    mkdir("/etc/libvirt/hooks")
    mkdir("/etc/libvirt/hooks/qemu.d")
    if install_file(os.path.join(KIT, "host", "tp-gpu-vm"), "/etc/libvirt/hooks/qemu.d/tp-gpu-vm", 0o755):
        run(["systemctl", "restart", "libvirtd"])       # 第一次放 hook 後要重新啟動，libvirt 才會用它
    for u in ("tp-vm-guard.service", "tp-vm-guard.timer", "tp-vm-proxy@.service", "tp-vm-proxy@.socket"):
        install_file(os.path.join(KIT, "host", "systemd", u), f"/etc/systemd/system/{u}",
                     replace=[("@TP_VPN_ADDR@", SERVER)])
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", "--now", "tp-vm-guard.timer"])
    run(["systemctl", "enable", "--now", *[f"tp-vm-proxy@{p}.socket" for p in range(PORT_FIRST, PORT_LAST + 1)]],
        show=False)
    say(f"  $ systemctl enable --now tp-vm-proxy@{{{PORT_FIRST}..{PORT_LAST}}}.socket")
    ufw_allow(st)
    set_shell_vars("/etc/default/libvirt-guests", {"ON_SHUTDOWN": "shutdown", "SHUTDOWN_TIMEOUT": "120"})


# ---------- 保留給 VM 的 GPU、CPU、記憶體 ----------

def cpu_list(text):
    """「0-3,8」→ {0, 1, 2, 3, 8}。格式不對時丟出 ValueError。"""
    out = set()
    for part in (text or "").strip().split(","):
        part = part.strip()
        if part:
            a, _, b = part.partition("-")
            out.update(range(int(a), int(b or a) + 1))
    return out


def cpu_str(cpus):
    """{0, 1, 2, 3, 8} → 「0-3,8」。"""
    cpus, parts, i = sorted(cpus), [], 0
    while i < len(cpus):
        j = i
        while j + 1 < len(cpus) and cpus[j + 1] == cpus[j] + 1:
            j += 1
        parts.append(str(cpus[i]) if i == j else f"{cpus[i]}-{cpus[j]}")
        i = j + 1
    return ",".join(parts)


def cpu_cores():
    """這台的實體核心：[(種類, [CPU 編號])]。種類是 P（效能核心）、E（節能核心），不分大小核的 CPU 是空字串。
    同一顆核心的超執行緒（例如 CPU 0 和 1）要一起分給 VM 或一起留給 GPU 伺服器，不然兩邊會互相搶。"""
    base = "/sys/devices/system/cpu"
    try:
        online = cpu_list(read_text(P(f"{base}/online")))
    except ValueError:
        online = set()
    online = online or set(range(cpu_count()))
    kind = {}
    for k, path in (("P", "/sys/devices/cpu_core/cpus"), ("E", "/sys/devices/cpu_atom/cpus")):
        try:
            kind.update((c, k) for c in cpu_list(read_text(P(path))))
        except ValueError:
            pass
    cores, seen = [], set()
    for c in sorted(online):
        if c in seen:
            continue
        sib = set()
        for name in ("core_cpus_list", "thread_siblings_list"):
            t = read_text(P(f"{base}/cpu{c}/topology/{name}"))
            if t:
                try:
                    sib = cpu_list(t) & online
                except ValueError:
                    pass
                break
        sib |= {c}
        seen |= sib
        cores.append((kind.get(c, ""), sorted(sib)))
    return cores


def split_cpus(n, cores):
    """n 個 CPU 給 VM：一次分一整顆核心，先分效能核心；同一種的從編號大的開始分（GPU 伺服器盡量留住 CPU 0）。
    剛好湊到 n 個、而且 GPU 伺服器還留 HOST_MIN_CPUS 個以上時，回傳 (VM 的, GPU 伺服器的)；否則回傳 None。"""
    vm, left = set(), n
    for _, cpus in sorted(cores, key=lambda c: (c[0] == "E", -c[1][0])):
        if len(cpus) <= left:
            vm |= set(cpus)
            left -= len(cpus)
    host = {c for _, cpus in cores for c in cpus} - vm
    return (vm, host) if n > 0 and not left and len(host) >= HOST_MIN_CPUS else None


def describe_cpus(cpus, cores):
    parts = []
    for k, what in (("P", "效能核心"), ("E", "節能核心"), ("", "核心")):
        mine = [c for kk, c in cores if kk == k and set(c) <= cpus]
        if mine:
            threads = sum(map(len, mine))
            parts.append(f"{len(mine)} 個{what}" + (f"（{threads} 個執行緒）" if threads != len(mine) else ""))
    return f"CPU {cpu_str(cpus)}，共 {len(cpus)} 個：" + "、".join(parts)


def vm_xml(inactive=True, name=VM_NAME):
    r = run([*VIRSH, "dumpxml", *(["--inactive"] if inactive else []), name], check=False, capture=True, show=False)
    return r.stdout if r.returncode == 0 else None


def dom_running(name=VM_NAME):
    r = run([*VIRSH, "domstate", name], check=False, capture=True, show=False)
    return r.returncode == 0 and (r.stdout or "").strip() not in ("shut off", "crashed")


def xml_sizes(text):
    """VM 設定裡的 vCPU 數和記憶體（GB，virsh dumpxml 一律用 KiB）。讀不到的是 None。"""
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return None, None
    v, m = (root.findtext("vcpu") or "").strip(), root.find("memory")
    mem = (m.text or "").strip() if m is not None and m.get("unit", "KiB") == "KiB" else ""
    return (int(v) if v.isdigit() else None), (int(mem) // 2 ** 20 if mem.isdigit() else None)


def reserved_live(text, n, vm_cpus, mem):
    """執行中的 VM 是否已經用上保留的設定（vCPU 只跑在 vm_cpus、記憶體用大分頁）。"""
    root = ET.fromstring(text)
    v = root.find("vcpu")
    try:
        pinned = v is not None and cpu_list(v.get("cpuset", "")) == vm_cpus
    except ValueError:
        pinned = False
    return (pinned and (v.text or "").strip() == str(n) and v.get("placement", "static") == "static"
            and root.find("cputune/vcpupin") is None and root.find("cputune/emulatorpin") is None
            and root.find("cputune/iothreadpin") is None and root.find("memoryBacking/hugepages") is not None
            and xml_sizes(text)[1] == mem)


def reserve_xml(text, n, vm_cpus, mem):
    """VM 的設定改成：n 個 vCPU 只跑在 vm_cpus（模擬器、I/O 執行緒也跟著），mem GB 記憶體用 2 MB 大分頁。"""
    ET.register_namespace("libosinfo", "http://libosinfo.org/xmlns/libvirt/domain/1.0")
    root = ET.fromstring(text)
    for tag in ("memory", "currentMemory"):
        e = root.find(tag)
        if e is None:
            e = ET.SubElement(root, tag)
        e.attrib.clear()
        e.set("unit", "KiB")
        e.text = str(mem * 2 ** 20)
    v = root.find("vcpu")
    if v is None:
        v = ET.SubElement(root, "vcpu")
    v.attrib.clear()
    v.set("placement", "static")
    v.set("cpuset", cpu_str(vm_cpus))
    v.text = str(n)
    for e in root.findall("vcpus"):                 # 個別 vCPU 的開關：數目改了就對不上
        root.remove(e)
    ct = root.find("cputune")
    if ct is not None:
        for tag in ("vcpupin", "emulatorpin", "iothreadpin"):
            for e in ct.findall(tag):
                ct.remove(e)
        if not len(ct) and not ct.attrib:
            root.remove(ct)
    cpu = root.find("cpu")
    if cpu is not None:
        if cpu.find("numa") is not None:
            raise Fail(f"{VM_NAME} 的 <cpu> 裡有 <numa>（自訂的 NUMA 節點），沒辦法自動改："
                       f"請先用 sudo virsh edit {VM_NAME} 拿掉，再執行一次")
        topo = cpu.find("topology")
        if topo is not None:
            product = 1
            for k in ("sockets", "dies", "clusters", "cores", "threads"):
                product *= int(topo.get(k, "1"))
            if product != n:
                clusters = "clusters" in topo.attrib
                topo.attrib.clear()
                for k, val in (("sockets", 1), ("dies", 1), ("clusters", 1), ("cores", n), ("threads", 1)):
                    if k != "clusters" or clusters:
                        topo.set(k, str(val))
    mb = root.find("memoryBacking")
    if mb is None:
        mb = ET.SubElement(root, "memoryBacking")
    for e in mb.findall("hugepages"):
        mb.remove(e)
    ET.SubElement(mb, "hugepages")
    return ET.tostring(root, encoding="unicode")


def huge_pages_now():
    return int((read_text(P(f"{HUGE_DIR}/nr_hugepages")) or "0").strip() or 0)


def alloc_pool(pages):
    """現在就配置 pages 個 2 MB 大分頁；不夠時整理一次記憶體再試。回傳是否配足。"""
    for again in (False, True):
        if again:
            run(["sysctl", "-w", "vm.compact_memory=1"], check=False)
        run(["sysctl", "-w", f"vm.nr_hugepages={pages}"])
        got = huge_pages_now()
        if got >= pages:
            ok(f"大分頁配置好了：{got} 個（{got // 512} GB）")
            return True
    warn(f"大分頁只配到 {got} 個（要 {pages} 個）：記憶體不夠或太零碎")
    return False


def confine_host(host_cpus):
    """GPU 伺服器上的程式（system.slice、user.slice、init.scope）只能用 host_cpus；重新開機後也有效。"""
    host = cpu_str(host_cpus)
    bad = []
    for s in SLICES:
        run(["systemctl", "set-property", s, f"AllowedCPUs={host}"])
        try:
            eff = cpu_list(read_text(P(f"/sys/fs/cgroup/{s}/cpuset.cpus.effective")))
        except ValueError:
            eff = set()
        if not eff or not eff <= host_cpus:
            bad.append(f"{s}（目前 {cpu_str(eff) or '沒有限制'}）")
    if bad:
        raise Fail(f"沒有限制成功：{'、'.join(bad)}。請看 systemctl show -p AllowedCPUs {SLICES[0]}，"
                   "和 /sys/fs/cgroup/cgroup.subtree_control 裡有沒有 cpuset")
    ok(f"GPU 伺服器上的程式只能用 CPU {host}")


def pin_other_live(name, host):
    """執行中的其他 VM：馬上把它的 vCPU、模擬器、I/O 執行緒改到 host（設定檔另外用 virt-xml 改）。"""
    root = ET.fromstring(vm_xml(inactive=False, name=name) or "<domain/>")
    n = int((root.findtext("vcpu") or "1").strip() or 1)
    for i in range(n):
        run([*VIRSH, "vcpupin", name, str(i), host, "--live"], check=False, show=False)
    run([*VIRSH, "emulatorpin", name, host, "--live"], check=False, show=False)
    for io in root.findall("iothreadids/iothread"):
        run([*VIRSH, "iothreadpin", name, io.get("id", "1"), host, "--live"], check=False, show=False)
    say(f"  $ virsh vcpupin {name} 0..{n - 1} {host} --live；virsh emulatorpin {name} {host} --live")


def other_vm_problems():
    """其他 VM 裡會用到保留資源的：{名稱: 檢查程式的說明}。"""
    bad = {}
    for d in domains():
        if d == VM_NAME:
            continue
        r = run(["python3", "-I", P("/srv/tp-vm/tp-vm-check.py"), "other", "-"], input=vm_xml(name=d) or "",
                check=False, capture=True, show=False)
        if r.returncode:
            bad[d] = [x.replace("tp-vm-check: ", "", 1) for x in (r.stderr or "").splitlines()
                      if x.startswith("tp-vm-check: ✗")]
    return bad


def fix_other_vms(st, host_cpus):
    bad = other_vm_problems()
    if not bad:
        return
    host = cpu_str(host_cpus)
    warn("這台其他的 VM 會用到保留給 tp-gpu-vm 的資源，下次啟動時 libvirt hook 會擋下它們：")
    for d, msgs in bad.items():
        say(f"  {d}：")
        for m in msgs:
            say(f"    {m}")
    say(f"可以把它們的 CPU 限制在 {host}：sudo virt-xml <名稱> --edit --vcpus cpuset={host}（改設定檔），"
        "執行中的也用 virsh vcpupin、emulatorpin 馬上改。大分頁、直通的裝置要用 sudo virsh edit <名稱> 自己拿掉。")
    if yes(f"把 {'、'.join(bad)} 的 CPU 限制在 {host}？"):
        orig = st.setdefault("other_vms", {})       # 原來的 cpuset（沒有是空字串）：移除時改回去
        for d in bad:
            if d not in orig:
                v = ET.fromstring(vm_xml(name=d) or "<domain/>").find("vcpu")
                orig[d] = v.get("cpuset", "") if v is not None else ""
        save_state(st)
        for d in bad:
            run(["virt-xml", d, "--edit", "--vcpus", f"cpuset={host}"], check=False)
            if dom_running(d):
                pin_other_live(d, host)
        left = other_vm_problems()
        for d, msgs in left.items():
            warn(f"{d} 還有要自己處理的：" + "；".join(m.lstrip("✗ ") for m in msgs))
        if not left:
            ok("其他 VM 都不會用到保留的資源了")


def restart_vm(pages):
    """關掉 VM（正常關機，最多等 3 分鐘），配置大分頁，再開機。"""
    run([*VIRSH, "shutdown", VM_NAME])
    say(f"等 {VM_NAME} 關機（最多 3 分鐘）…")
    deadline = time.time() + (3 if TEST else 180)
    while dom_running():
        if time.time() > deadline:
            raise Fail(f"{VM_NAME} 3 分鐘內沒有關機。可以再等一下；或強制關機（像拔電源，容器裡沒存的資料會不見）："
                       f"sudo virsh destroy {VM_NAME}，再選一次「VM 的 CPU 和記憶體」")
        time.sleep(0.2 if TEST else 5)
    if not alloc_pool(pages):
        warn("VM 啟動時 libvirt hook 會再試一次；還是不夠時 VM 不會啟動，要重新開機 GPU 伺服器"
             "（開機時就會保留好，VM 也會自動啟動）")
    run([*VIRSH, "start", VM_NAME])
    ok(f"{VM_NAME} 已經用保留的 CPU 和記憶體重新啟動")


def gpu_reserve(st, again=False):
    meminfo = read_text(P("/proc/meminfo")) or ""
    if not re.search(r"^Hugepagesize:\s+2048 kB$", meminfo, re.M):
        raise Fail("這台的大分頁大小（/proc/meminfo 的 Hugepagesize）不是 2048 kB，這個設定包沒辦法替 VM 保留記憶體")
    if not {"cpuset", "hugetlb"} <= set((read_text(P("/sys/fs/cgroup/cgroup.controllers")) or "").split()):
        raise Fail("這台沒有 cgroup v2 的 cpuset、hugetlb 控制器（/sys/fs/cgroup/cgroup.controllers），"
                   "沒辦法限制 GPU 伺服器上其他的程式（Ubuntu 22.04 預設都有）")
    cores = cpu_cores()
    cpus = sum(len(c) for _, c in cores)
    total = meminfo_gib()
    exists = vm_exists()
    xml = vm_xml() if exists else None
    cur_n, cur_mem = xml_sizes(xml) if xml else (None, None)
    addrs = st["gpu"]["addrs"]
    say(f"保留給 {VM_NAME} 的 GPU、CPU、記憶體，GPU 伺服器上其他的程式和其他 VM 都不能用：")
    say(f"  GPU：{'、'.join(addrs)}（已經由 vfio-pci 接管）")
    say("  CPU：一次分一整顆核心給 VM（同一顆核心的 2 個執行緒不拆開），GPU 伺服器自己用剩下的")
    say("  記憶體：開機時就保留成 2 MB 的大分頁（hugepages），只有 VM 用得到；VM 關著時也一樣保留")
    mem = int(ask(f"VM 的記憶體（GB；這台共有 {total} GB，建議至少留 16 GB 給 GPU 伺服器自己）",
                  max(4, min(cur_mem or st.get("mem_gb") or min(64, total - 16), total - 2)),
                  check=lambda v: None if v.isdigit() and 4 <= int(v) <= max(4, total - 2)
                  else f"要是 4 到 {max(4, total - 2)} 之間的整數"))
    if total - mem < 16:
        warn(f"只留 {total - mem} GB 給 GPU 伺服器自己用：記憶體不夠時，系統會強制結束 GPU 伺服器上的程式"
             "（VM 的記憶體是保留的，不會被拿走）")
    top = cpus - HOST_MIN_CPUS
    valid = [k for k in range(1, top + 1) if split_cpus(k, cores)]
    if not valid:
        raise Fail(f"這台只有 {cpus} 個 CPU，分給 VM 之後 GPU 伺服器自己留不到 {HOST_MIN_CPUS} 個")

    def near(k):
        return sorted(sorted(valid, key=lambda x: (abs(x - k), x))[:2])

    def check_n(v):
        if not v.isdigit() or not 1 <= int(v) <= top:
            return f"要是 1 到 {top} 之間的整數（GPU 伺服器自己至少要留 {HOST_MIN_CPUS} 個）"
        if int(v) not in valid:
            return (f"{v} 個沒辦法剛好分成整顆核心（同一顆核心的 2 個執行緒要一起分給 VM 或一起留給 GPU 伺服器），"
                    f"可以選 {' 或 '.join(map(str, near(int(v))))}")
        return None
    n = cur_n or st.get("vcpus") or max(1, min(16, cpus - 2))
    n = int(ask(f"VM 的 CPU 數（這台共有 {cpus} 個）", n if n in valid else near(n)[-1], check=check_n))
    vm_cpus, host_cpus = split_cpus(n, cores)
    pages = mem * 512
    running = exists and dom_running()
    live = vm_xml(inactive=False) if running else None
    live_huge = bool(live) and "<hugepages" in live
    say()
    say(f"VM（{VM_NAME}）：")
    say(f"  GPU    {'、'.join(addrs)}")
    say(f"  CPU    {describe_cpus(vm_cpus, cores)}")
    say(f"  記憶體 {mem} GB（{pages} 個 2 MB 大分頁）")
    say("GPU 伺服器自己（和這台其他的 VM）：")
    say(f"  CPU    {describe_cpus(host_cpus, cores)}")
    say(f"  記憶體 約 {total - mem} GB")
    say("接下來會：")
    say(f"  - 寫入 {RESERVE_CONF}（libvirt hook 和每分鐘的 tp-vm-guard 照它檢查）、"
        f"{HUGEPAGES_CONF}（開機時保留大分頁）；更新 /srv/tp-vm 的檢查程式")
    if exists:
        say(f"  - 改 {VM_NAME} 的設定（virsh define）：{n} 個 vCPU 只跑在 CPU {cpu_str(vm_cpus)}、記憶體用大分頁"
            + ("。VM 正在執行，要重新啟動後才生效" if running else ""))
    say(f"  - GPU 伺服器上的程式只能用 CPU {cpu_str(host_cpus)}："
        f"systemctl set-property {'、'.join(SLICES)} AllowedCPUs={cpu_str(host_cpus)}（重新開機後也有效）")
    say("  - GPU 伺服器上的程式不能用大分頁（cgroup 的 hugetlb 上限設成 0），其他 VM 也不能用")
    if not running or live_huge:
        say(f"  - 現在就配置 {pages} 個大分頁")
    else:
        say("  - VM 正在用一般的記憶體：等它重新啟動時才配置大分頁（不然要多佔一份記憶體）")
    if not yes("執行？"):
        if again:
            return
        raise Stop("選擇先不執行")
    st.update(mem_gb=mem, vcpus=n, vm_cpus=cpu_str(vm_cpus), host_cpus=cpu_str(host_cpus))
    save_state(st)
    mkdir("/srv/tp-vm")
    for f in ("vm-firewall.sh", "tp-vm-check.py"):
        install_file(os.path.join(KIT, "host", f), f"/srv/tp-vm/{f}")
    install_file(os.path.join(KIT, "host", "tp-gpu-vm"), "/etc/libvirt/hooks/qemu.d/tp-gpu-vm", 0o755)
    if exists:
        with tempfile.NamedTemporaryFile("w", suffix=".xml", encoding="utf-8") as f:
            f.write(reserve_xml(xml, n, vm_cpus, mem))
            f.flush()
            run([*VIRSH, "define", f.name])
    write_file(RESERVE_CONF, RESERVE_NOTE
               + f"GPU={','.join(addrs)}\nVM_CPUS={cpu_str(vm_cpus)}\nHOST_CPUS={cpu_str(host_cpus)}\nHUGEPAGES={pages}\n")
    write_file(HUGEPAGES_CONF, hugepages_note(mem) + f"vm.nr_hugepages = {pages}\n")
    if exists:
        run(["python3", "-I", P("/srv/tp-vm/tp-vm-check.py"), "check", "-"], input=vm_xml())
    confine_host(host_cpus)
    run(["python3", "-I", P("/srv/tp-vm/tp-vm-check.py"), "guard"])    # 也會把大分頁的上限（hugetlb）設成 0
    fix_other_vms(st, host_cpus)
    if (not running or live_huge) and not alloc_pool(pages):
        if running:
            warn("VM 下次啟動時 libvirt hook 會再試；不夠時要重新開機 GPU 伺服器")
        else:
            say(f"重新開機後，開機時就會保留好 {pages} 個大分頁（{HUGEPAGES_CONF}），其他的設定都已經做好了。")
            reboot_now(AGAIN)
    if running and not reserved_live(vm_xml(inactive=False), n, vm_cpus, mem):
        warn(f"{VM_NAME} 正在用舊的設定執行：要關機再開機才會用上保留的 CPU 和記憶體。在那之前，"
             "tp-vm-guard 每分鐘會在記錄裡提醒（journalctl -u tp-vm-guard）")
        say("重新啟動 VM 時，同事在容器裡跑的程式都會中斷。可以先進 VM 執行 gpu-side.py，"
            "選「列出同事和容器」看誰有程式在跑，通知他們。")
        if yes(f"現在就重新啟動 {VM_NAME}？", False):
            restart_vm(pages)


def vm_exists():
    return run([*VIRSH, "domstate", VM_NAME], check=False, capture=True, show=False).returncode == 0


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download(url, dst):
    tmp = P(dst) + ".part"
    if shutil.which("wget"):
        run(["wget", "-q", "-O", tmp, url])
    else:
        run(["curl", "-fsSL", "-o", tmp, url])
    os.replace(tmp, P(dst))


def gpu_image(st):
    if vm_exists() or os.path.exists(P(DISK)):
        ok(f"已經有 VM 的磁碟 {DISK}")
        return
    size = int(ask("VM 的磁碟大小（GB；磁碟檔會隨使用量長大，最多到這個大小）", st.get("disk_gb", 500),
                   check=lambda v: None if v.isdigit() and 50 <= int(v) <= 100000 else "要是 50 以上的整數"))
    st["disk_gb"] = size
    save_state(st)
    free = shutil.disk_usage(P(IMAGES)).free // 2 ** 30
    if free < size:
        warn(f"{IMAGES} 所在的分割區目前只剩 {free} GB，VM 用到 {free} GB 以上時會寫不進去")
        if not yes("仍然用這個大小？", False):
            raise Stop("先處理磁碟空間")
    say(f"從 {IMAGE_URL} 下載 {IMAGE_FILE}、SHA256SUMS、SHA256SUMS.gpg 到 {IMAGES}，驗證 Ubuntu 的簽章和雜湊值。")
    if not yes("下載？"):
        raise Stop("選擇先不下載")
    for name in ("SHA256SUMS", "SHA256SUMS.gpg", IMAGE_FILE):
        download(IMAGE_URL + name, f"{IMAGES}/{name}")
    run(["gpgv", "--keyring", P("/usr/share/keyrings/ubuntu-cloudimage-keyring.gpg"),
         P(f"{IMAGES}/SHA256SUMS.gpg"), P(f"{IMAGES}/SHA256SUMS")])
    sums = read_text(P(f"{IMAGES}/SHA256SUMS")) or ""
    m = re.search(rf"^([0-9a-f]{{64}}) \*?{re.escape(IMAGE_FILE)}$", sums, re.M)
    if not m:
        raise Fail(f"SHA256SUMS 裡沒有 {IMAGE_FILE}")
    if sha256_file(P(f"{IMAGES}/{IMAGE_FILE}")) != m.group(1):
        raise Fail(f"{IMAGE_FILE} 的雜湊值不對：下載可能不完整或被改過，請刪掉它再執行一次")
    ok("Ubuntu 的簽章和映像的雜湊值都正確")
    run(["qemu-img", "convert", "-O", "qcow2", P(f"{IMAGES}/{IMAGE_FILE}"), P(DISK) + ".tp-new"])
    run(["qemu-img", "resize", P(DISK) + ".tp-new", f"{size}G"])
    os.replace(P(DISK) + ".tp-new", P(DISK))


def meminfo_gib():
    m = re.search(r"^MemTotal:\s+(\d+) kB", read_text(P("/proc/meminfo")) or "", re.M)
    return int(m.group(1)) // 2 ** 20 if m else 0


def cpu_count():
    return len(re.findall(r"^processor\s*:", read_text(P("/proc/cpuinfo")) or "", re.M)) or os.cpu_count() or 1


def check_admin_key(v):
    try:
        ssh_key(v, ADMIN_KEY_TYPES)
    except ValueError as e:
        return str(e)
    return None


def create_vm(st):
    if not st.get("vm_cpus"):
        raise Fail("還沒有決定保留給 VM 的 CPU 和記憶體：請先做「保留給 VM 的 GPU、CPU、記憶體」這一步")
    st["admin_key"] = ssh_key(ask("你登入 VM 用的 SSH 公開金鑰（管理用，整行貼上，例如 ssh-ed25519 AAAA... admin@pc）",
                                  st.get("admin_key"), check=check_admin_key), ADMIN_KEY_TYPES)
    save_state(st)
    mem, vcpus = st["mem_gb"], st["vcpus"]
    ci = os.path.join(KIT, "host", "cloud-init")
    placeholder = '"ssh-ed25519 AAAA_REPLACE_WITH_IT_ADMIN_PUBLIC_KEY it-admin"'
    user_data = read_text(os.path.join(ci, "user-data.yaml")) or ""
    if placeholder not in user_data:
        raise Fail(f"{ci}/user-data.yaml 裡找不到要換成你的公開金鑰的那一行：請用設定包原本的檔案")
    cmd = ["virt-install", "--name", VM_NAME, "--memory", mem * 1024, "--vcpus", f"{vcpus},cpuset={st['vm_cpus']}",
           "--memorybacking", "hugepages=on", "--cpu", "host-passthrough", "--machine", "q35", "--boot", "uefi", "--os-variant", "ubuntu20.04", "--import",
           "--disk", f"path={P(DISK)},format=qcow2,bus=virtio,discard=unmap", "--disk", f"path={P(SEED)},device=cdrom",
           "--network", "network=tp-vm,model=virtio"]
    for a in st["gpu"]["addrs"]:
        cmd += ["--hostdev", "pci_" + re.sub(r"[:.]", "_", a)]
    cmd += ["--memballoon", "none", "--graphics", "none", "--console", "pty,target_type=serial", "--noautoconsole"]
    say("接下來做 cloud-init 的 seed ISO（只建立管理用的帳號 tpadmin，只能用上面的金鑰登入），再建立並啟動 VM：")
    say("  " + " ".join(shlex.quote(str(c)) for c in cmd))
    if not yes("執行？"):
        raise Stop("選擇先不建立 VM")
    with tempfile.TemporaryDirectory() as tmp:
        with open(os.path.join(tmp, "user-data.yaml"), "w", encoding="utf-8") as f:
            f.write(user_data.replace(placeholder, json.dumps(st["admin_key"] + " it-admin")))
        run(["cloud-localds", f"--network-config={os.path.join(ci, 'network-config.yaml')}", P(SEED),
             os.path.join(tmp, "user-data.yaml"), os.path.join(ci, "meta-data.yaml")])
    run(cmd)


def check_install_vm(st, inactive):
    # If virt-install or validation was interrupted, a definition can exist without a running VM.
    # Verify the intended disk, NIC and PCI functions before offering to start an existing VM.
    xml = vm_xml(inactive=inactive)
    if not xml:
        raise Fail("無法讀取 VM 定義。請先檢查 libvirt 和 VM 狀態。")
    try:
        root = ET.fromstring(xml)
        disks = [el.get("file") for el in root.findall("./devices/disk[@device='disk']/source")]
        networks = [el.get("network") for el in root.findall("./devices/interface/source")]
        addrs = ["%04x:%02x:%02x.%x" % tuple(int(a.get(k, "0"), 0)
                 for k in ("domain", "bus", "slot", "function"))
                 for a in root.findall("./devices/hostdev[@type='pci']/source/address")]
    except (ET.ParseError, ValueError):
        raise Fail("無法核對 VM 設定。請先核對 libvirt 的 XML。") from None
    if (not st.get("admin_key") or root.findtext("name") != VM_NAME or len(disks) != 1 or not disks[0]
            or os.path.realpath(disks[0]) != os.path.realpath(P(DISK)) or networks != ["tp-vm"]
            or not addrs or sorted(addrs) != sorted(st.get("gpu", {}).get("addrs", []))):
        raise Fail("同名 VM 的磁碟、網路、GPU 或安裝紀錄與預期不符。請由管理員核對，未變更自動啟動。")
    run(["python3", "-I", P("/srv/tp-vm/tp-vm-check.py"), "check", "-"], input=xml)


def install_vm_state():
    return run([*VIRSH, "domstate", VM_NAME], capture=True, show=False).stdout.strip()


def ensure_install_vm(st):
    check_install_vm(st, inactive=True)
    state = install_vm_state()
    if state == "shut off":
        if not yes(f"{VM_NAME} 已建立但尚未運行。確認這是本次安裝的 VM 並啟動它？", False):
            raise Stop("本次未啟動 VM。確認後重新執行 GPU 宿主機安裝命令。")
        run([*VIRSH, "start", VM_NAME])
        state = install_vm_state()
    if state != "running":
        raise Fail(f"{VM_NAME} 狀態為 {state or '未知'}，請先檢查 VM，尚未交接。")
    check_install_vm(st, inactive=False)
    run(["python3", "-I", P("/srv/tp-vm/tp-vm-check.py"), "guard"])
    run([*VIRSH, "autostart", VM_NAME])


def gpu_vm(st):
    if not vm_exists():
        create_vm(st)
    ensure_install_vm(st)


def vm_ssh_cmd():
    # OpenSSH 8.7–9.1（含 Ubuntu 22.04 的 8.9p1）會漏掉 PermitRemoteOpen 的第一個項目，9.2 才修正。
    # 第一個網站寫兩次：舊版漏掉一個仍放行四個網站，新版重複項目無害。
    sites = APT_SITES.split()
    allowed = " ".join(sites[:1] + sites)
    return (f"ssh -t -R 1080 -o ExitOnForwardFailure=yes -o PermitRemoteOpen='{allowed}' tpadmin@{VM_IP}")


def gpu_handoff(st):
    # A shutdown may also happen between the saved VM step and the SSH handoff.
    if install_vm_state() != "running":
        ensure_install_vm(st)
    else:
        check_install_vm(st, inactive=False)
    say(f"等 {VM_NAME} 開機（第一次開機 cloud-init 大約要一兩分鐘，最多等 5 分鐘）…")
    deadline = time.time() + (5 if TEST else 300)
    keys = []
    while not keys and time.time() < deadline:
        keys = keyscan(VM_IP, 22, "ssh-ed25519")
        if not keys:
            time.sleep(1 if TEST else 10)
    if not keys:
        raise Fail(f"5 分鐘內連不到 VM 的 SSH：請看 sudo virsh console {VM_NAME}，"
                   f"或 /var/log/libvirt/qemu/{VM_NAME}.log")
    st["vm_hostkey"] = keys[0]
    save_state(st)
    ok(f"VM 開機了。它的 SSH 主機金鑰指紋是 {fingerprint(keys[0])}，第一次登入時請核對")
    gpu_vm_hint(st)


def gpu_vm_hint(st, again=False):
    if again:
        mismatch = gpu_server_mismatch()
        if mismatch:
            raise Fail(mismatch)    # 印出的指令會把這份設定包連同錯的 SERVER 複製進 VM
    say("接下來在 VM 裡執行 gpu-side.py。請用你自己的帳號（不要加 sudo），在這台 GPU 伺服器上執行：")
    say("  若 VM 已有 tp-gpu-kit，先由管理員保留原版後移至獨立位置，不要混用兩份。")
    say(f"  ssh tpadmin@{VM_IP} 'test ! -e tp-gpu-kit' && scp -r {shlex.quote(KIT)} tpadmin@{VM_IP}:tp-gpu-kit")
    say("  請先把建置機產生的 tp-gpu-base.tar.gz 傳到這台 GPU 宿主機上目前帳號的家目錄，再執行：")
    say(f'  scp "$HOME/tp-gpu-base.tar.gz" tpadmin@{VM_IP}:')
    say(f"  {vm_ssh_cmd()} sudo python3 -I tp-gpu-kit/gpu-side.py vm")
    say("說明：")
    say("  - -R 1080 是 VM 的維護連線：VM 只能經由這條連線連到安裝套件的四個網站，連線一關就又連不出去了。")
    say(f"  - 你的私鑰不在這台時，可以在自己的電腦執行同樣的指令，加上 -J <你在這台的帳號>@{SERVER}。")
    say("    這時 VM 是經由你的電腦連到那四個網站。")
    direct_vm_hint(st)                  # 只在 GPU 角色包：設定了直連時的寫法
    if st.get("vm_hostkey"):
        say(f"  - VM 的主機金鑰指紋：{fingerprint(st['vm_hostkey'])}")


def gpu_status():
    run(["sh", P("/srv/tp-vm/vm-firewall.sh"), "status"], check=False)
    run(["python3", "-I", P("/srv/tp-vm/tp-vm-check.py"), "guard"], check=False)
    conf = read_text(P(RESERVE_CONF))
    if conf:
        v = dict(re.findall(r"^(\w+)=(.*)$", conf, re.M))
        pages = int(v.get("HUGEPAGES") or 0)
        say(f"保留給 {VM_NAME}：GPU {v.get('GPU', '')}；CPU {v.get('VM_CPUS', '')}（GPU 伺服器自己用 {v.get('HOST_CPUS', '')}）；"
            f"記憶體 {pages // 512} GB（2 MB 大分頁：要 {pages} 個，目前配置了 {huge_pages_now()} 個）")
    else:
        warn(f"還沒有保留給 {VM_NAME} 的 CPU 和記憶體：選「VM 的 CPU 和記憶體」設定")
    run([*VIRSH, "list", "--all"], check=False)
    if direct_status():                 # 只在 GPU 角色包：直連的狀態；Switch 的入口已經停用時不用看轉送埠
        return
    r = run(["systemctl", "list-units", "--type=socket", "--state=listening", "--no-legend", "tp-vm-proxy@*"],
            check=False, capture=True, show=False)
    n = len([x for x in (r.stdout or "").splitlines() if x.strip()])
    want = PORT_LAST - PORT_FIRST + 1
    (ok if n == want else warn)(f"轉送埠：{n} 個在等連線（應該是 {want} 個）")
    busy = ports_in_use()
    if busy:
        warn(f"{PORT_FIRST}–{PORT_LAST} 埠有別的程式在等連線（防火牆只讓 Switch 連進這些埠）：" + "、".join(busy))


GPU_UNITS = ("tp-vm-guard.service", "tp-vm-guard.timer", "tp-vm-proxy@.service", "tp-vm-proxy@.socket")


def gpu_kit_files():
    """這台從設定包裝的檔案：[(設定包裡的檔案, 裝在哪裡, 權限, 內容要換的字串)]。"""
    files = [(f"host/{f}", f"/srv/tp-vm/{f}", 0o644, ()) for f in ("vm-firewall.sh", "tp-vm-check.py")]
    files.append(("host/tp-gpu-vm", "/etc/libvirt/hooks/qemu.d/tp-gpu-vm", 0o755, ()))
    files += [(f"host/systemd/{u}", f"/etc/systemd/system/{u}", 0o644, [("@TP_VPN_ADDR@", SERVER)]) for u in GPU_UNITS]
    files += direct_kit_files()         # 只在 GPU 角色包：直連的服務
    return files


def kit_text(rel, replace=()):
    text = read_text(os.path.join(KIT, rel)) or ""
    for a, b in replace:
        text = text.replace(a, b)
    return text


def renote(text, note):
    """這個腳本寫的設定檔換上這一版的說明（開頭的 # 行），設定本身不動。"""
    return note + "".join(line for line in text.splitlines(True) if not line.lstrip().startswith("#"))


def gpu_kit_plan(st):
    """(和這份設定包不同的檔案 [(設定包裡的檔案, 裝在哪裡, 權限, 換的字串)], 說明要換的設定檔 [(檔案, 新的內容)])。"""
    stale = [x for x in gpu_kit_files() if os.path.exists(P(x[1])) and read_text(P(x[1])) != kit_text(x[0], x[3])]
    huge = read_text(P(HUGEPAGES_CONF)) or ""
    m = re.search(r"^vm\.nr_hugepages\s*=\s*(\d+)", huge, re.M)
    mem = st.get("mem_gb") or (int(m.group(1)) // 512 if m else 0)
    notes = []
    for path, note in ((GRUB_DROPIN, GRUB_NOTE), (MODPROBE_CONF, MODPROBE_NOTE), (RESERVE_CONF, RESERVE_NOTE),
                       (HUGEPAGES_CONF, hugepages_note(mem))):
        cur = read_text(P(path))
        if cur is not None and renote(cur, note) != cur:
            notes.append((path, renote(cur, note)))
    return stale, notes


def proxy_listen():
    """轉送埠現在在哪個位址等連線（裝好的 tp-vm-proxy@.socket 的 ListenStream）；還沒裝時是 None。"""
    m = re.search(r"^ListenStream=(\S+):%i$", read_text(P("/etc/systemd/system/tp-vm-proxy@.socket")) or "", re.M)
    return m.group(1) if m else None


def gpu_server_mismatch():
    """轉送埠等連線的位址和本機設定的 VPN 位址 不同時（例如尚未套用更新），回傳說明。"""
    listen = proxy_listen()
    if not listen or listen == SERVER:
        return None
    return (f"轉送埠在 {listen} 等連線，本機設定的 VPN 位址卻是 {SERVER}。換了新版的設定包以後，"
            f"請用 --set-server 改回這台用的 {listen}；這台真的換了位址，才在用 --set-server 確認後選 4")


def gpu_kit(st):
    """換了新版的設定包：這台從設定包裝的檔案換成這一版的；這個腳本寫的設定檔換上這一版的說明文字。"""
    mismatch = gpu_server_mismatch()
    if mismatch:
        raise Fail(mismatch)
    direct_kit_check(st)                # 只在 GPU 角色包：直連的設定檔不完整時先補回來
    stale, notes = gpu_kit_plan(st)
    if not stale and not notes:
        ok("這台裝的檔案和這份設定包相同，不用做什麼")
        return
    code = [x for x in stale if no_notes(read_text(P(x[1]))) != no_notes(kit_text(x[0], x[3]))]
    proxy = [x[1] for x in code if "tp-vm-proxy@" in x[1]]
    say("接下來會：")
    for _, dst, _, _ in stale:
        say(f"  - {dst} 換成這一版" + ("" if any(dst == x[1] for x in code) else "（只差在說明文字）"))
    for path, _ in notes:
        say(f"  - {path}：說明文字換成這一版的（設定本身不動，不用 update-grub，也不用重新開機）")
    if any(x[1] == "/srv/tp-vm/vm-firewall.sh" for x in code):
        say("  - 防火牆的規則改了：重新套用")
    if proxy:
        say(f"  - 轉送埠的設定改了：重新啟動 tp-vm-proxy@{PORT_FIRST}–{PORT_LAST}.socket（正在用的連線會斷一次）")
    if any("tp-direct@" in x[1] for x in code):     # 只在 GPU 角色包：直連的服務改了
        say("  - 直連的服務改了：先試，再重新連線（同事和管理員的直連會斷一次）；連不上就自動換回原來的")
    if not yes("執行？"):
        return
    stale = direct_kit_apart(stale, code)           # 只在 GPU 角色包：直連的服務改了的話最後才換
    changed = [dst for rel, dst, mode, replace in stale if install_file(os.path.join(KIT, rel), dst, mode, replace)]
    for path, text in notes:
        write_file(path, text)
    if any(d.startswith("/etc/systemd/system/") for d in changed):
        run(["systemctl", "daemon-reload"])
    direct_kit_program(changed)         # 只在 GPU 角色包：還有變更在等的話，由換好的新程式接著做
    if any(x[1] == "/srv/tp-vm/vm-firewall.sh" for x in code):
        gpu_firewall(st)
    if any(x[1].endswith("tp-vm-guard.timer") for x in code):
        run(["systemctl", "restart", "tp-vm-guard.timer"])
    if proxy:
        run(["systemctl", "restart", *[f"tp-vm-proxy@{p}.socket" for p in range(PORT_FIRST, PORT_LAST + 1)]], show=False)
        say(f"  $ systemctl restart tp-vm-proxy@{{{PORT_FIRST}..{PORT_LAST}}}.socket")
    if any("tp-direct@" in x[1] for x in code):     # 只在 GPU 角色包：和換直連的設定一樣，連不上會換回來
        direct_kit_unit(st)
    ok("這台換成這一版的設定包了")
    gpu_status()


def gpu_server(st):
    """這台的位址改了：轉送埠改在 SERVER 等連線，ufw 的放行規則也改到 SERVER。防火牆和 VM 都不用動。"""
    direct_switch_off(st)       # 只在 GPU 角色包：Switch 的入口已經停用時停在這裡
    gpu_check(st)       # SERVER 要是這台的位址
    unit = "/etc/systemd/system/tp-vm-proxy@.socket"
    old = proxy_listen()
    if old == SERVER:
        ok(f"轉送埠已經在 {SERVER} 等連線，不用改。這台換了位址的話，先用 --set-server 改成新的位址，再選一次。")
        return
    say(f"接下來把轉送埠 tp-vm-proxy@{PORT_FIRST}–{PORT_LAST}.socket 從 {old} 改到 {SERVER} 等連線"
        "（正在用的連線會斷一次）；ufw 有啟用的話，放行的規則也從舊的位址改到新的位址。")
    if not yes("執行？"):
        return
    install_file(os.path.join(KIT, "host", "systemd", "tp-vm-proxy@.socket"), unit, replace=[("@TP_VPN_ADDR@", SERVER)])
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "restart", *[f"tp-vm-proxy@{p}.socket" for p in range(PORT_FIRST, PORT_LAST + 1)]], show=False)
    say(f"  $ systemctl restart tp-vm-proxy@{{{PORT_FIRST}..{PORT_LAST}}}.socket")
    ufw_allow(st, old_to=old)
    gpu_status()


# ==== 直連的代碼和帳號：gpu-side.py、claude-side.py 共用這一段（兩個檔案的這一段要完全相同；只在 GPU、跳板角色包）====
# 直連（R2.3.0 起）：GPU 伺服器主動用 SSH 連到跳板機，同事和管理員的連線沿著它進來，不經 Switch 和 VPN。
# 兩台各給對方一個代碼，GPU 伺服器先產生：
#   直連金鑰碼  GPU 伺服器 → 跳板機：兩把公開金鑰（同事用、管理用）、出口 IP、GPU 伺服器自己的 SSH 主機金鑰、容器埠的範圍
#   直連碼      跳板機 → GPU 伺服器：跳板機的 IP、SSH 埠、主機金鑰、直連帳號、直連在跳板機本機等連線的埠
# 不放進上面三個檔案共用的那一段：Claude、Switch、build 角色包用不到，它們的內容也就不變。
DIRECT_USER = os.environ.get("TP_DIRECT_USER", "tp-direct") if TEST else "tp-direct"
DIRECT_SHELL = "/usr/sbin/nologin"
CODE_NAMES.update(DKEY="直連金鑰碼", DIRECT="直連碼")
CODE_FROM.update(DKEY="GPU 伺服器的管理員用 gpu-side.py 產生", DIRECT="跳板機的管理員用 claude-side.py 產生")
CODE_FIELDS.update(
    DKEY={"from": valid_from, "users": _ED25519, "admin": _ED25519, "hostkey": _key_field(HOSTKEY_TYPES),
          "first": valid_port, "last": valid_port},
    DIRECT={"jump": valid_ipv4, "port": valid_port, "hostkey": _key_field(HOSTKEY_TYPES), "user": valid_name,
            "listen": valid_port, "admin": valid_port})
_code_summary = code_summary


def code_summary(kind, d):
    if kind == "DKEY":
        return [f"GPU 伺服器的出口 IP（跳板機看到的來源）：{d['from']}",
                f"直連的公開金鑰指紋：同事用 {fingerprint(d['users'])}，管理用 {fingerprint(d['admin'])}",
                f"GPU 伺服器的主機金鑰指紋：{fingerprint(d['hostkey'])}",
                f"容器埠：{d['first']}–{d['last']}"]
    if kind == "DIRECT":
        return [f"跳板機：{d['jump']}，SSH 埠 {d['port']}，主機金鑰指紋 {fingerprint(d['hostkey'])}",
                f"直連帳號：{d['user']}",
                f"在跳板機本機等連線的埠：同事用從 {d['listen']} 起，管理用 {d['admin']}"]
    # 上面那一段三個檔案共用、不改它：走直連時通道金鑰用不到，只在這裡換說明
    return [x.replace("（跳板機上的通道服務用它登入 Switch）", "（經 Switch 時用它登入 Switch，走直連時用不到）")
            for x in _code_summary(kind, d)]


def direct_account():
    """直連用的帳號 tp-direct（兩台各有一個）：系統帳號，不能登入、沒有家目錄、沒有可用的密碼。回傳 (uid, gid)。"""
    try:
        pw = pwd.getpwnam(DIRECT_USER)
    except KeyError:
        run(["useradd", "--system", "--user-group", "--home-dir", "/nonexistent", "--no-create-home",
             "--shell", DIRECT_SHELL, "--comment", "tp GPU direct connection (ssh forwarding only)", DIRECT_USER])
        run(["usermod", "-p", "*", DIRECT_USER])
        pw = pwd.getpwnam(DIRECT_USER)
        ok(f"建立帳號 {DIRECT_USER}（shell 是 {DIRECT_SHELL}，沒有可用的密碼）")
    else:
        if not TEST and pw.pw_shell != DIRECT_SHELL:
            raise Fail(f"已經有帳號 {DIRECT_USER}，它的 shell 是 {pw.pw_shell}，不是這個腳本建立的。請先確認這個帳號的用途")
    return pw.pw_uid, pw.pw_gid


def journal_tail(unit, n=8):
    """unit 在 journal 裡最後幾行（去掉空行）。"""
    r = run(["journalctl", "-u", unit, "-n", str(n), "--no-pager", "-o", "cat"], check=False, capture=True, show=False)
    return [x for x in (r.stdout or "").splitlines() if x.strip()]
# ==== 直連的代碼和帳號（結束）====


# ---- GPU 伺服器：直連（選單 7）----
#
# 這台用兩條 SSH 連線主動連到跳板機的帳號 tp-direct，在跳板機的 127.0.0.1 開埠等連線（ssh 的 RemoteForward）：
#   tp-direct@users   同事用：每個容器埠一個 → VM 的同一個容器
#   tp-direct@admin   管理用：一個埠 → 這台自己的 sshd，管理員從跳板機登入這台用
# ssh 在每個埠都開好以後才轉到背景，所以服務「active」就是真的連上了；斷線或連不上時每 10 秒重試。
# 跳板機的管理員把同事都換成直連以後，Switch 的入口（tp-vm-proxy@、防火牆的 SWITCH_IP）可以停用：
# st["switch_off"]。之後這台不需要 VPN 位址，可以和公司內網隔離。
# 全新的 GPU 伺服器和 VM 第一次設定時就選直連的話，也是 st["switch_off"]，只是沒有 st["vpn_server"]、st["switch_ip"]。
#
# 第一次設定（還沒有設定檔）由這裡直接寫入、啟動。之後的變更（貼上另一個直連碼、換金鑰、換新版的服務）這裡只準備，
# 放進 /etc/tp-direct/request，由服務 tp-direct-change 先試、再換，連不上就自動換回原來的（host/tp-direct-change.py）。
# 管理員多半是沿著直連登入這台的：換到一半他的連線就斷了，這個腳本也跟著結束，所以那些步驟不能靠它做完。
# 換得回來的前提是原來的設定完整、對得上：設定過以後缺了檔案，或檔案指到別的私鑰、主機金鑰、跳板機的話，不當成第一次設定，
# 先補回來才換（direct_check、direct_mend）。
DIRECT_DIR = "/etc/tp-direct"
DIRECT_UNIT = "tp-direct@.service"
DIRECT_CHANGE = "tp-direct-change.service"
DIRECT_CHANGE_FILES = (("host/tp-direct-change.py", "/srv/tp-vm/tp-direct-change.py"),
                       (f"host/systemd/{DIRECT_CHANGE}", f"/etc/systemd/system/{DIRECT_CHANGE}"))
DIRECT_LINKS = (("users", "同事用"), ("admin", "管理用"))
DIRECT_SHUT = "擁有者或權限不對：帳號 tp-direct 要讀得到，私鑰還不能讓別人讀到。內容沒有壞"
# 兩條連線的設定檔：{direct_texts 裡的名稱: 檔案}，照這個順序寫。都能照直連碼重做；私鑰（/etc/tp-direct/*.key）不行
DIRECT_FILES = {"known_hosts": f"{DIRECT_DIR}/known_hosts", "users": f"{DIRECT_DIR}/users.conf",
                "admin": f"{DIRECT_DIR}/admin.conf", "unit": f"/etc/systemd/system/{DIRECT_UNIT}"}
# ssh 在記錄裡的訊息 → 原因（由新到舊找第一個對得上的）。前兩組是跳板機明確拒絕：再試也一樣（direct_request 用到這個順序）
DIRECT_HINTS = [
    (("Permission denied (", "Too many authentication failures"),
     "跳板機不接受這台的金鑰：跳板機的管理員還沒貼上這台的直連金鑰碼，或登記的出口 IP 和實際的不同。"
     "請對方在跳板機選「直連」，會列出它看到的 IP"),
    (("Host key verification failed", "REMOTE HOST IDENTIFICATION", "HOST KEY"),
     "跳板機的主機金鑰和直連碼裡的不同，拒絕連線：請和跳板機的管理員核對。對方換過主機金鑰的話，請他再印一次直連碼，"
     "在這裡貼上。不要自己改 known_hosts"),
    (("remote port forwarding failed",),
     "跳板機上的埠還被佔用：多半是上一次斷掉的連線還沒清掉，跳板機約 30 秒後會放掉。一直這樣的話，"
     "請跳板機的管理員看 sudo ss -ltnp 是什麼程式"),
    (("timed out", "No route to host", "Network is unreachable"),
     "連不到跳板機：跳板機的雲端防火牆沒有開放這台的出口 IP、這台不能連到外面的 SSH 埠，或跳板機的位址改了"),
    (("Connection refused",), "跳板機拒絕連線：SSH 埠不對，或跳板機的 SSH 沒開"),
    (("Connection closed", "Connection reset"),
     "跳板機中斷了連線：可能擋下了這台的出口 IP（例如 fail2ban），或跳板機的 SSH 有問題"),
    (("Permission denied", "Bad configuration option", "bad configuration options"),
     "這台的 ssh 用不了直連的設定檔：擁有者、權限或內容不對。在 GPU 伺服器選 7「直連」會列出是哪些檔案"),
]


def no_switch(st):
    """從頭就不使用 Switch 時回傳 True。全新的 GPU 伺服器或 VM（一步都還沒做）先問走哪條路線；設定過的不問，照原來的。
    這時 SERVER 只用在兩個地方：印登入 GPU 伺服器的指令，和填開通碼的格式（走直連的同事，跳板機不看它）。"""
    global SERVER
    if ROLE not in ("gpu", "vm") or SET_SERVER and not st.get("switch_off"):
        return False
    if not st.get("done") and not st.get("vpn_server"):
        c = choose("跳板機和這台 GPU 伺服器之間走哪條路線？（GPU 伺服器和 VM 要選一樣的）", [
            ("1", "直連：GPU 伺服器主動用 SSH 連到跳板機，不需要 Switch 和 VPN"),
            ("2", "經 Switch：Switch 經 VPN 連到 GPU 伺服器")])
        if c == "q":
            raise Stop("還沒選路線")
        if c == "1":
            st["switch_off"] = 1
        else:
            st.pop("switch_off", None)
        save_state(st)
    if st.get("vpn_server") or not st.get("switch_off"):
        return False
    if SET_SERVER:
        raise Fail("這台從頭就不使用 Switch，沒有 VPN 位址要設定")
    SERVER = VM_IP if ROLE == "vm" else next((a for a in local_ipv4s() if a != HOST_VM_IP), VM_IP)
    return True


def direct_next(st):
    how, _, _ = direct_check(st)
    if how != "first":
        direct_news(st)
        direct_waiting()
        if how == "broken":
            warn("直連的設定檔或私鑰有問題，連線斷了以後會連不回來。請現在就選 7 處理")
    elif st.get("switch_off"):
        say("這台不使用 Switch，要設定直連，同事和管理員才連得進來：選 7，先產生直連金鑰碼交給跳板機的管理員。")


def direct_guard(st):
    """gpu_guard 在不使用 Switch 時的做法：不裝轉送埠 tp-vm-proxy@、不加 ufw 的規則，防火牆不接受任何連到
    PORT_FIRST–PORT_LAST 的連線；其他的都相同。有使用 Switch 時什麼都不做，回傳 False。"""
    if not st.get("switch_off"):
        return False
    say("接下來會：")
    say("  - 把 vm-firewall.sh、tp-vm-check.py 放到 /srv/tp-vm（只有 root 能修改）")
    say(f"  - 寫入 /etc/default/tp-vm-firewall（SWITCH_IP=none：這台的 {PORT_FIRST}–{PORT_LAST} 埠不接受任何連線），"
        "套用 GPU 伺服器的防火牆")
    say("  - 安裝 libvirt hook：VM 每次啟動前先套用防火牆、檢查設定")
    say("  - 啟用 tp-vm-guard.timer：每分鐘檢查一次，有問題就關掉 VM")
    say("  - 關機時先正常關閉 VM（/etc/default/libvirt-guests 的 ON_SHUTDOWN=shutdown；直通 GPU 的 VM 不能暫停保存）")
    others = [x for x in domains() if x != VM_NAME]
    if others:
        warn(f"libvirt-guests 的設定是整台共用的：這台其他的 VM（{'、'.join(others)}）關機時也會改成正常關閉，"
             "不再是暫停保存")
    if not yes("執行？"):
        raise Stop("選擇先不執行")
    mkdir("/srv/tp-vm")
    for f in ("vm-firewall.sh", "tp-vm-check.py"):
        install_file(os.path.join(KIT, "host", f), f"/srv/tp-vm/{f}")
    gpu_firewall(st)
    mkdir("/etc/libvirt/hooks")
    mkdir("/etc/libvirt/hooks/qemu.d")
    if install_file(os.path.join(KIT, "host", "tp-gpu-vm"), "/etc/libvirt/hooks/qemu.d/tp-gpu-vm", 0o755):
        run(["systemctl", "restart", "libvirtd"])       # 第一次放 hook 後要重新啟動，libvirt 才會用它
    for u in ("tp-vm-guard.service", "tp-vm-guard.timer"):
        install_file(os.path.join(KIT, "host", "systemd", u), f"/etc/systemd/system/{u}")
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", "--now", "tp-vm-guard.timer"])
    set_shell_vars("/etc/default/libvirt-guests", {"ON_SHUTDOWN": "shutdown", "SHUTDOWN_TIMEOUT": "120"})
    return True


def direct_unit(kind):
    return f"tp-direct@{kind}.service"


def direct_pub(kind, new=None):
    """這條連線的公開金鑰（從私鑰算出來）；還沒產生時是 None。有新的金鑰在等跳板機接受時是新的那一把；
    new 是空字串時一定是正在用的那一把。讀不出來，或是另一條連線的金鑰時丟出 Fail。"""
    path = P(f"{DIRECT_DIR}/{kind}.key") + ((".new" if direct_staged() else "") if new is None else new)
    if not os.path.exists(path):
        return None
    # 從標準輸入給：權限不對的檔案 ssh-keygen 不讀，那是另一回事（direct_shut）。-P：不會停下來問密碼
    r = run(["ssh-keygen", "-y", "-P", "", "-f", "/dev/stdin"], check=False, capture=True, show=False, input=read_text(path))
    try:
        pub = ssh_key((r.stdout or "").strip())
    except ValueError:
        raise Fail(f"讀不出 {DIRECT_DIR}/{kind}.key 的公開金鑰：{(r.stderr or '').strip()}") from None
    # 註解寫著是哪一條的（direct_new_key）。放錯的話登入得了，試登入看不出來；但是跳板機不准它開這一條的埠，斷線就連不回來
    if any(r.stdout.split()[2:] == [f"tp-direct:{k}"] for k, _ in DIRECT_LINKS if k != kind):
        raise Fail(f"{DIRECT_DIR}/{kind}.key 裡是另一條連線的金鑰")
    return pub


def direct_has_key(kind, new=None):
    """這把私鑰在，讀得出來，也是這一條的。new 同 direct_pub。"""
    try:
        return bool(direct_pub(kind, new))
    except Fail:
        return False


def direct_new_key(kind, new=""):
    """產生這條連線的金鑰。私鑰只在這台，只有帳號 tp-direct 和 root 能讀。new 是 .new 時放在旁邊，不動正在用的。"""
    uid, gid = direct_account()
    mkdir(DIRECT_DIR, 0o750, 0, gid)
    path = P(f"{DIRECT_DIR}/{kind}.key{new}")
    tmp = path + ".tp-new"
    for f in (tmp, tmp + ".pub"):
        if os.path.exists(f):
            os.remove(f)
    run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"tp-direct:{kind}", "-f", tmp], capture=True, show=False)
    os.remove(tmp + ".pub")
    os.chmod(tmp, 0o600)
    if not TEST:
        os.chown(tmp, uid, gid)
    for x in (tmp, os.path.dirname(path)):      # 寫進磁碟才改名、才印出代碼：這時停電的話，不會留下空的私鑰
        if x != tmp:
            os.replace(tmp, path)
        fd = os.open(x, os.O_RDONLY)
        os.fsync(fd)
        os.close(fd)
    say(f"  產生 {DIRECT_DIR}/{kind}.key{new}（私鑰只在這台）")
    log(f"產生直連的金鑰 {DIRECT_DIR}/{kind}.key{new}")


def direct_forwards(kind, j):
    """這條連線要在跳板機的 127.0.0.1 開的埠：[(埠, 轉到哪裡)]。j 是直連碼的內容。"""
    if kind == "admin":
        return [(j["admin"], f"127.0.0.1:{local_ssh_port()}")]
    return [(j["listen"] + p - PORT_FIRST, f"{VM_IP}:{p}") for p in range(PORT_FIRST, PORT_LAST + 1)]


def direct_conf_text(kind, j):
    d = P(DIRECT_DIR)       # 測試時在 TP_SETUP_TEST 底下
    return "\n".join([
        "# 由 gpu-side.py 產生，不要手動修改（貼上新的直連碼時會覆寫）。",
        f"# 服務 {direct_unit(kind)} 用這個設定連到跳板機；主機金鑰來自直連碼，不符合就不連線，也不會自動接受新的。",
        "# 用 -F 指定這個檔案時，ssh 不讀 /etc/ssh/ssh_config 和 ~/.ssh/config。",
        "Host tp-jump",
        f"  HostName {j['jump']}",
        f"  Port {j['port']}",
        f"  User {j['user']}",
        "  HostKeyAlias tp-jump",
        f"  UserKnownHostsFile {d}/known_hosts",
        "  GlobalKnownHostsFile /dev/null",
        "  StrictHostKeyChecking yes",
        "  UpdateHostKeys no",
        "  CheckHostIP no",
        f"  IdentityFile {d}/{kind}.key",
        "  IdentitiesOnly yes",
        "  IdentityAgent none",
        "  AddKeysToAgent no",
        "  PubkeyAuthentication yes",
        "  PasswordAuthentication no",
        "  KbdInteractiveAuthentication no",
        "  HostbasedAuthentication no",
        "  PreferredAuthentications publickey",
        "  BatchMode yes",
        "  ForwardAgent no",
        "  ForwardX11 no",
        "  PermitLocalCommand no",
        "  RequestTTY no",
        "  ControlMaster no",
        "  ControlPath none",
        "  GatewayPorts no",
        "  ExitOnForwardFailure yes",
        "  ServerAliveInterval 15",
        "  ServerAliveCountMax 3",
        "  ConnectTimeout 15",
        "  LogLevel INFO",
        *(f"  RemoteForward 127.0.0.1:{port} {to}" for port, to in direct_forwards(kind, j)),
        "",
    ])


def direct_jump(st):
    """這台現在用的直連碼的內容：這台記下的，或背景剛換好、還沒有記下的（見 direct_news）。還沒貼上時是 None。"""
    last, d = direct_json("last.json") or {}, st.get("direct") or {}
    return last.get("result") == "new" and last["id"] != d.get("seen") and last["jump"] or d.get("jump")


def direct_links():
    """兩條連線現在的樣子：{kind: (服務的狀態, 連著哪一台的「位址:埠」, 這是哪一次執行)}。
    ssh 只在啟動時讀設定檔：設定檔換了、服務是 active，都不表示連著的就是設定檔裡的那一台，要看它的 TCP 連線。
    看不出來時是空的。"""
    rows = (run(["ss", "-Htnp", "state", "established"], check=False, capture=True, show=False).stdout or "").splitlines()
    rows.sort(key=lambda x: int((re.findall(r"fd=(\d+)", x) or ["0"])[0]))      # ssh 最先開的是到跳板機的那一條
    out = {}
    for kind, _ in DIRECT_LINKS:
        unit = direct_unit(kind)
        r = run(["systemctl", "show", "-p", "ActiveState,MainPID,InvocationID", unit], check=False, capture=True, show=False)
        v = dict(x.split("=", 1) for x in (r.stdout or "").splitlines() if "=" in x)
        there = [x.split()[3] for x in rows if f"pid={v.get('MainPID')}," in x]
        if there:       # 同一個 ssh 也連著 VM 和這台自己的 sshd（轉送的目的地），那些不算
            try:
                own = [f"127.0.0.1:{local_ssh_port()}"]
            except Fail:                # sshd 的設定寫錯了：照樣看得到直連的狀態
                own = [x for x in there if x.startswith("127.0.0.1:")]
            there = [x for x in there if x not in own and not x.startswith(f"{VM_IP}:")]
        out[kind] = (v.get("ActiveState") or ("active" if service_active(unit) else ""), there[0] if there else "",
                     v.get("InvocationID", ""))
    return out


def direct_apart(links, now):
    """連著的不是設定檔裡那一台的：{kind: 連著的「位址:埠」}。設定檔換過、還沒有重新啟動的時候會這樣。now 是 direct_texts()。"""
    out = {}
    for kind, (state, there, _) in links.items():
        core = direct_core(kind, now[kind])
        if state == "active" and there and core and there != f"{core[0]}:{core[1]}":
            out[kind] = there
    return out


def direct_online():
    """現在連著的連線：[kind]。"""
    return [kind for kind, (state, _, _) in direct_links().items() if state == "active"]


def direct_state(st):
    """印出兩條連線有沒有連上，沒連上時說明原因。兩條都用現在的設定連上、檔案也都齊全時回傳 True。"""
    up, changing = True, direct_waiting()
    rec, links, now, (how, bad, lost) = direct_pending() or {}, direct_links(), direct_texts(), direct_check(st)
    apart = direct_apart(links, now)
    for kind, name in DIRECT_LINKS:
        unit, state, core, other = direct_unit(kind), links[kind][0], direct_core(kind, now[kind]), apart.get(kind)
        where = f"{core[0]}:{core[1]}" if core else ""
        if state == "active" and not other and kind not in rec.get("todo", ()):
            ok(f"{name}的連線：連上跳板機了")
            continue
        up = False
        if state == "active":           # 設定檔換了，但是它還沒有重新啟動過
            warn(f"{name}的連線：還沒有換成現在的設定（{where}），連著的是" + (f" {other}" if other else "換以前的那一組"))
            if kind in rec.get("todo", ()):
                say(f"  {DIRECT_CHANGE} 會一直要求 systemd 重新啟動它，不用操作")
            elif rec and any(read_text(P(dst)) != kit_text(rel) for rel, dst in DIRECT_CHANGE_FILES):
                say("  這台換設定的程式不是這一版的，不會再試。先選 6「套用新版的設定包」")
            elif kind in bad:
                say("  是這個設定檔的內容不對，見下面。不要直接重新啟動服務，會連不回來")
            else:
                say(f"  要換的話，再貼一次 {where} 的直連碼：會先試過才換。不要直接重新啟動服務，連不上的話沒有人會換回來")
            continue
        if changing:                    # 原因在 direct_waiting 說過了
            say(f"  {name}的連線：還沒有連上")
            continue
        if state in ("inactive", "failed"):
            warn(f"{name}的連線：服務沒有在執行，不會自己重試"
                 + ("" if how == "broken" else f"。要連的話：sudo systemctl start {unit}"))
        else:
            warn(f"{name}的連線：沒有連上，每 10 秒會自己重試")
        lines = [x for x in journal_tail(unit, 40)      # 只看 ssh 自己的訊息（可能以「tp-direct@跳板機:」開頭），不看 systemd 的
                 if not re.match(r"(Starting|Started|Stopping|Stopped|Failed to start|tp-direct@\w+\.service)", x)]
        hint = next((h for x in reversed(lines) for pats, h in DIRECT_HINTS if any(p in x for p in pats)), None)
        if how == "broken" and (kind in lost or {kind, f"{kind}.key", "known_hosts", "unit", ""} & set(bad)):
            hint = "它要用的檔案不能用了，見下面"
        if hint:
            say(f"  → {hint}")
        for x in lines[-3:]:
            say("    " + x)
        say(f"  看更多：sudo journalctl -u {unit} -n 50")
    if how == "broken":
        direct_damage(bad, lost)
        return False
    return up


# ---- 直連的設定檔和私鑰齊不齊全、對不對得上 ----

def direct_core(kind, text):
    """設定檔裡決定連到哪裡的部分：(位址, 埠, 帳號, 在跳板機開的第一個埠)。不完整時是 None。寫的對不對見 direct_wrong。"""
    one = [re.findall(rf"^\s*{x}\s+(\S+)\s*$", text, re.M)
           for x in ("HostName", "Port", "User", "HostKeyAlias", "UserKnownHostsFile", "IdentityFile")]
    ports = re.findall(r"^\s*RemoteForward\s+127\.0\.0\.1:(\d+)\s+\S+\s*$", text, re.M)
    if any(len(x) != 1 for x in one) or len(ports) != (1 if kind == "admin" else PORT_LAST - PORT_FIRST + 1):
        return None
    return *(x[0] for x in one[:3]), ports[0]


def direct_want(kind, j):
    """照直連碼 j 寫的設定檔，direct_core 是什麼。"""
    return j["jump"], str(j["port"]), j["user"], str(j["admin" if kind == "admin" else "listen"])


def direct_hostkeys(text):
    """known_hosts 裡跳板機的主機金鑰，應該只有一把（ssh 每一行都接受）。有別的內容，或不完整時是空的。"""
    lines = [x for x in text.splitlines() if x.strip() and not x.startswith("#")]
    try:
        return list(dict.fromkeys(ssh_key(x[8:] if x.startswith("tp-jump ") else "", HOSTKEY_TYPES) for x in lines))
    except ValueError:
        return []


def direct_allowed(text):
    """服務可以連到哪些位址（IPAddressAllow）；沒有這一行、不是完整的服務，或用的不是這兩個設定檔時是空的。"""
    m = re.search(r"^IPAddressAllow=(.*)$", text, re.M)
    whole = re.search(r"^ExecStart=/usr/bin/ssh -F /etc/tp-direct/%i\.conf .*tp-jump\n(.*\n)*\[Install\]$", text, re.M)
    return m.group(1).split() if m and whole else []


def direct_dest(text):
    """設定檔裡每個埠轉到哪裡：[「位址:埠」]。"""
    return [re.sub(r"[][]", "", x) for x in re.findall(r"^\s*RemoteForward\s+\S+\s+(\S+)\s*$", text, re.M)]


def direct_right(kind, want, text, new=False):
    """這條連線的設定檔（現在的內容是 text）應該寫什麼：{選項: [值]}。連到 want 那一台（見 direct_core），用這一條自己的私鑰，照
    known_hosts 嚴格核對主機金鑰，每個埠轉到該去的地方。new：等跳板機接受的那一組金鑰。tp-direct-change 也照這一份核對原來的設定。"""
    d, to = P(DIRECT_DIR), [f"{VM_IP}:{p}" for p in range(PORT_FIRST, PORT_LAST + 1)]
    if kind == "admin":         # 這台的 sshd 可能不只一個埠，寫哪一個都對；它的設定寫錯了、看不出來時不比
        to = direct_dest(text)
        try:
            mine = [f"127.0.0.1:{p}" for p in sshd_settings().get("port", ["22"])]
        except Fail:
            mine = to
        to = to if set(to) & set(mine) else mine[:1]
    return {"HostName": [want[0]], "Port": [want[1]], "User": [want[2]], "HostKeyAlias": ["tp-jump"],
            "UserKnownHostsFile": [f"{d}/wait/known_hosts" if new else f"{d}/known_hosts"], "GlobalKnownHostsFile": ["/dev/null"],
            "StrictHostKeyChecking": ["yes"], "IdentityFile": [f"{d}/{kind}.key" + (".new" if new else "")],
            "ExitOnForwardFailure": ["yes"], "RemoteForward": [f"127.0.0.1:{int(want[3]) + i} {x}" for i, x in enumerate(to)]}


def direct_wrong(kind, want, text, waiting):
    """這條連線的設定檔（內容是 text）有沒有指到別的地方；沒有的話是空的，有的話說明是哪一項、應該是什麼（direct_right）。照 ssh
    自己讀到的比（-G：只讀設定，不連線）：連著的那一個早就讀過了，不會發現。waiting：有新的金鑰在等，現在試的可能是那一組，也對。"""
    path, got, out = P(DIRECT_FILES[kind]), {}, []
    r = run(["ssh", "-G", "-F", path, "tp-jump"], check=False, capture=True, show=False)
    if r.returncode:
        error = (r.stderr.strip() or f"結束碼 {r.returncode}").splitlines()[0].replace(path, "").strip(": ")
        return f"ssh 讀不懂（{error}）"
    for x in r.stdout.replace("stricthostkeychecking true", "stricthostkeychecking yes").splitlines():  # yes 它印成 true
        name, _, value = x.partition(" ")
        got.setdefault(name, []).append(re.sub(r"[][]", "", value) if name == "remoteforward" else value)
    new = waiting and got.get("userknownhostsfile") == [f"{P(DIRECT_DIR)}/wait/known_hosts"]
    for name, right in direct_right(kind, want, text, new).items():
        now, n = got.get(name.lower(), []), len(right)
        if now != right:                # 只說第一個不同的地方
            a, b = next((a, b) for a, b in zip(now + [""] * n, right + [""] * (len(now) + 1)) if a != b)
            out.append(f"{name} 是 {a or '空的'}，應該是 {b}" if b else f"多了 {name} {a}")
    return "內容不對，" + "；".join(out) if out else ""


def direct_owner(path):
    """檔案的 (uid, gid, 權限)。"""
    s = os.stat(P(path))
    return s.st_uid, s.st_gid, s.st_mode & 0o777


def direct_ids():
    """帳號 tp-direct 的 (uid, gid)；沒有這個帳號時是 None。"""
    try:
        pw = pwd.getpwnam(DIRECT_USER)
    except KeyError:
        return None
    return pw.pw_uid, pw.pw_gid


def direct_shut(name=""):
    """服務用帳號 tp-direct 執行 ssh：它讀不到 /etc/tp-direct 的這個檔案時（例如用 root 放回來的備份）回傳 True；
    name 是空的：進不了這個資料夾。別人也讀得到的私鑰，ssh 不接受，也算。"""
    ids = direct_ids()
    if not ids:
        return True
    uid, gid, mode = direct_owner(f"{DIRECT_DIR}/{name}")
    may = mode >> (6 if uid == ids[0] else 3 if gid == ids[1] else 0)
    return not may & (4 if name else 1) or name.endswith(".key") and bool(mode & 0o077)


def direct_check(st):
    """直連設定到哪裡了：(狀態, 不能用的檔案 {名稱: 怎麼了}, 補不回來的私鑰 [kind])。名稱見 direct_paths。狀態是：
      first   第一次設定：沒有設定過，檔案也不齊全（什麼都沒有、只產生了金鑰、停在寫檔案的時候）
      ready   檔案都齊全、對得上，服務重新啟動的話用得了
      broken  設定過，但是有檔案不見了、不完整、ssh 讀不懂、指到別的地方（私鑰、known_hosts、跳板機、埠），主機金鑰不是記下的
              那一把，或帳號 tp-direct 讀不到（DIRECT_SHUT：內容沒有壞）

    broken 不能當成第一次設定：兩條連線可能還連著（ssh 只在啟動時讀這些檔案），直接覆寫、重新啟動的話，連不上也換不回來。
    記下了連到哪一台、有換過設定的記錄、設成開機時啟動，或正在連著，有一樣就是設定過。
    正在換成另一個直連碼時，設定檔由 tp-direct-change 管（它有兩組的備份），這裡只看私鑰。"""
    rec, now, j, bad = direct_pending(), direct_texts(), direct_jump(st), {}
    if not (rec and rec["new"] == "next"):
        cores = {kind: direct_core(kind, now[kind]) for kind, _ in DIRECT_LINKS}
        keys, allowed, whole = direct_hostkeys(now["known_hosts"]), direct_allowed(now["unit"]), [x for x in cores.values() if x]
        # 記下的直連碼是這一台的（有一個設定檔寫的，或連著的就是它），每個檔案都要和它一樣；不是的話，只看檔案彼此對不對得上
        if j and (j["jump"], str(j["port"])) not in [x[:2] for x in whole] and \
                {there for _, there, _ in direct_links().values() if there} != {f"{j['jump']}:{j['port']}"}:
            j = None
        half = "不完整，或和其他設定檔對不上"
        if not keys:
            bad["known_hosts"] = half
        elif j and keys != [j["hostkey"]]:
            bad["known_hosts"] = (f"主機金鑰和這台記下的直連碼不同，檔案裡的指紋是 {'、'.join(map(fingerprint, keys))}，"
                                  f"直連碼的是 {fingerprint(j['hostkey'])}")
        elif len(keys) > 1:
            bad["known_hosts"] = f"有 {len(keys)} 把主機金鑰，只能有一把"
        for kind, core in cores.items():
            why = direct_wrong(kind, direct_want(kind, j) if j else core, now[kind], bool(rec)) if core else half
            if not why and any(x[:3] != core[:3] for x in whole) and not j:
                why = f"和另一條連線的不同，這裡連到 {core[0]}:{core[1]}（帳號 {core[2]}）"
            if why:
                bad[kind] = why
        places = {j["jump"]} if j else {x[0] for x in whole}
        if not allowed or len(places) == 1 and not places <= set(allowed):
            bad["unit"] = half
        bad = {name: why if os.path.exists(P(DIRECT_FILES[name])) else "不見了" for name, why in bad.items()}
        for name in ("known_hosts", *cores):
            if name not in bad and direct_shut(os.path.basename(DIRECT_FILES[name])):
                bad[name] = DIRECT_SHUT
    lost = [kind for kind, _ in DIRECT_LINKS if not direct_has_key(kind, "")]
    if os.path.isdir(P(DIRECT_DIR)):
        keys = [f"{kind}.key" for kind, _ in DIRECT_LINKS if kind not in lost]
        bad.update({x: DIRECT_SHUT for x in ("", *keys) if direct_shut(x)})
    used = bool(rec or direct_jump(st) or direct_json("last.json") or unit_wants(["tp-direct@"])
                or any(service_active(direct_unit(k)) for k, _ in DIRECT_LINKS))
    return "ready" if not bad and not lost else "broken" if used else "first", bad, lost


def direct_names(kinds):
    return "、".join(name for kind, name in DIRECT_LINKS if kind in kinds)


def direct_paths(names):
    """direct_check 列出的名稱是哪些檔案：DIRECT_FILES 裡的，/etc/tp-direct 底下的私鑰，或空的（那個資料夾）。"""
    return "、".join(DIRECT_FILES.get(x, f"{DIRECT_DIR}/{x}") for x in names)


def direct_damage(bad, lost):
    """說明直連缺了哪些檔案、會怎樣、怎麼辦。"""
    warn("這台設定過直連，但是有檔案不能用了：")
    for name, why in bad.items():
        say(f"    {direct_paths([name])}：{why}")
    for kind in lost:
        say(f"    {DIRECT_DIR}/{kind}.key：{direct_names([kind])}的私鑰，不見了或讀不出來，或者裡面是另一條連線的金鑰")
    say("  已經連著的連線不受影響，這裡也不會動它們；但是斷線或重新開機以後，會連不回來。")
    if any(why != DIRECT_SHUT for why in bad.values()):
        say("  設定檔可以補回來：照這台記下的直連碼；沒有記下，或跳板機後來改過的話，選「貼上直連碼」貼現在這台跳板機的"
            "（請對方再印一次）。")
    if DIRECT_SHUT in bad.values():
        say("  擁有者和權限可以改回來，檔案的內容不動。")
    if lost:
        say("  私鑰補不回來：選「產生直連金鑰碼」會準備一組新的，請現在這台跳板機的管理員貼上，兩邊就會換成新的。")


def direct_fits(j, links, gone, pasted):
    """直連碼 j 是不是這台現在用的那一個：設定檔（gone 裡的是不能用的，對不上也沒關係）和連著的位址都要對得上。
    沒有東西可以比時回傳 None。是這台記下的（不是 pasted），設定檔也是它的話，連著別台沒關係：補的是設定檔（見 direct_apart）。"""
    now = direct_texts()
    same = {kind: direct_core(kind, now[kind]) == direct_want(kind, j) for kind, _ in DIRECT_LINKS}
    there = [] if any(same.values()) and not pasted else [x == f"{j['jump']}:{j['port']}" for _, x, _ in links.values() if x]
    same.update(known_hosts=direct_hostkeys(now["known_hosts"]) == [j["hostkey"]], unit=j["jump"] in direct_allowed(now["unit"]))
    same = [x for name, x in same.items() if x or name not in gone] + there
    return all(same) if same else None


def direct_other_key(j, text):
    """要照這台記下的直連碼 j 補 known_hosts（現在的內容是 text）以前，先看跳板機現在用的是不是記下的那一把：它換過主機金鑰、這台記下的
    卻是以前的話，照著補反而會連不回去。不是的話說明以後回傳 True，不接受任何別的金鑰。連不到它時，檔案不見了或只剩前面一段才照 j 補；
    寫的是別的，就不知道是哪一邊舊了。"""
    where, got = f"{j['jump']}:{j['port']}", keyscan(j["jump"], j["port"], j["hostkey"].split()[0])
    if j["hostkey"] in got or not got and f"tp-jump {j['hostkey']}".startswith(text.strip()):
        return False
    warn((f"跳板機 {where} 現在用的主機金鑰（指紋 {'、'.join(map(fingerprint, got))}）不是這台記下的那一把" if got else
          f"現在連不到跳板機 {where}，沒辦法確定哪一把主機金鑰才對") + "，先不補。請和那台的管理員核對指紋："
         "對方換過主機金鑰的話，請他再印一次直連碼，選「貼上直連碼」貼上；沒有換過就先停下來查")
    return True


def direct_mend(st, bad, pasted=None):
    """把不能用的檔案（bad）補回來：設定檔照直連碼，這台記下的，或剛貼上的（pasted），要是現在用的那一個；只是 tp-direct
    讀不到的，改擁有者和權限。只動那幾個檔案，連著的連線不重新啟動。補好了回傳 True；直連碼對不上，或選擇先不補時回傳 False。"""
    j, rec, texts, links = pasted or direct_jump(st), direct_pending(), direct_texts(), direct_links()
    shut = [x for x in bad if bad[x] == DIRECT_SHUT]
    gone = [x for x in bad if x not in shut]
    if rec and rec["phase"] != "wait" or gone and not j or pasted and not gone:
        return False
    moved = False
    if gone:
        fits = direct_fits(j, links, gone, pasted)
        if fits is False or fits is None and pasted or "known_hosts" in gone and not pasted and direct_other_key(j, texts["known_hosts"]):
            return False
        say(f"可以照{'剛貼上的' if pasted else '這台記下的'}直連碼（{j['jump']}:{j['port']}）補回來。只寫入 "
            + direct_paths(gone) + "，連著的連線不會斷。")
        new = direct_texts(j)
        old, to = direct_dest(texts["admin"]), direct_dest(new["admin"])
        moved = "admin" in gone and links["admin"][0] == "active" and len(old) == 1 and old != to
        texts.update((x, new[x]) for x in gone)
    if shut:
        say(f"可以改回 {direct_paths(shut)} 的擁有者和權限。內容不動，連著的連線不會斷。")
    if not yes("現在補回來？"):
        return False
    direct_put(texts, [x for x in DIRECT_FILES if x in bad], backup=True)
    if "unit" in bad:       # 沒有單元檔的時候斷線的話，systemd 不會再啟動它。start 不影響連著的
        units = [direct_unit(k) for k, _ in DIRECT_LINKS]
        run(["systemctl", "enable", *units])
        run(["systemctl", "start", "--no-block", *units])
    ok("補回來了")
    if moved:               # 記下這一次執行：再貼一次同樣的直連碼時，照樣要重新連線（見 direct_replace）
        st["direct"] = dict(st.get("direct") or {}, moved=links["admin"][2])
        save_state(st)
        say(f"  管理用的連線原來寫的是轉到 {old[0]}，現在是這台的 SSH（{to[0]}）。這台的 SSH 換過埠的話，再貼一次現在這台跳板機的直連碼："
            "管理用的連線要重新連過，才會轉到新的埠。沒有換過就不用。")
    return True


def direct_password_warning():
    """管理用的連線從這台自己的 127.0.0.1 登入 sshd：接受密碼的話要提醒。"""
    sshd = "/usr/sbin/sshd" if os.path.exists("/usr/sbin/sshd") else "sshd"
    r = run([sshd, "-T", "-f", relay_paths()[0], "-C", "user=tp-check-nobody,host=localhost,addr=127.0.0.1"],
            check=False, capture=True, show=False)
    if re.search(r"^(passwordauthentication|kbdinteractiveauthentication) yes$", r.stdout or "", re.M):
        warn("這台的 SSH 接受密碼登入。有了直連，登得進跳板機的人也連得到這台的 SSH：請改成只用金鑰"
             "（sshd_config 的 PasswordAuthentication no、KbdInteractiveAuthentication no）")


def direct_local_ssh():
    """管理用的連線最後通到這台自己的 sshd：先確認它在 127.0.0.1 等連線。回傳它的主機金鑰。"""
    port, hostkey = local_ssh_port(), local_hostkey()
    if hostkey not in keyscan("127.0.0.1", port, hostkey.split()[0]):
        raise Fail(f"這台的 sshd 沒有在 127.0.0.1:{port} 等連線（管理用的連線要轉到那裡）："
                   "請確認 sshd 在執行，而且 sshd_config 的 ListenAddress 沒有排除 127.0.0.1")
    return hostkey


def direct_begin(st):
    """產生直連金鑰碼，交給跳板機的管理員。"""
    direct_busy("產生直連金鑰碼")
    how, bad, lost = direct_check(st)
    if how == "broken":
        direct_damage(bad, lost)
        if bad and direct_mend(st, bad):
            how, bad, lost = direct_check(st)
    hostkey = direct_local_ssh()
    d = dict(st.get("direct") or {})
    say("跳板機只接受從登記的 IP 連來的直連。要填的是這台連到網際網路時的出口 IP（跳板機看到的來源）：")
    say("不知道的話問網路管理員；也可以在這台執行 curl -4 https://ifconfig.me 查（會連到外部網站，請依公司規定）。")
    say("之後要把這台和公司內網隔離的話，先問清楚隔離以後的出口 IP；和現在不同時兩個都填，用逗號分開。")
    while True:
        v = ask("這台的出口 IP（多個用逗號分開，也可以寫網段）", d.get("from"), check=check_from)
        if not is_private(v) or yes(f"{v} 是私有位址，跳板機在雲端時看到的是公開 IP。仍用這個位址？", False):
            break
    d["from"] = v
    kinds = [k for k, _ in DIRECT_LINKS]
    if direct_staged():
        for k in kinds:
            if not direct_has_key(k):   # 新的那一把不見了：再產生一把，不動正在用的
                direct_new_key(k, ".new")
        say("上次產生的新金鑰還在等跳板機接受：下面的直連金鑰碼裡是它。在那之前，現在的連線照用原來的金鑰。")
    elif lost or yes("兩條連線的金鑰都已經有了。換成新的？懷疑私鑰外流時才需要", False):
        if how == "first" or lost and (direct_pending() or bad and not direct_online()):
            # 還沒有設定過；或兩組設定正在輪流試、設定補不回來只能從頭設定（見 direct_connect）：沒有別的金鑰可以用，直接補
            for k in lost or kinds:                     # 都有的話是要換新的；不然只補缺的
                path = P(f"{DIRECT_DIR}/{k}.key")
                if k in lost and os.path.exists(path):  # 讀不出來，或不是這一條的那一把留著
                    os.replace(path, path + ".tp-bak")
                direct_new_key(k)
        elif bad:
            raise Fail("直連的檔案還沒有補回來，不能換金鑰。這台沒有記下直連碼、補不回來的話，先選「貼上直連碼」，"
                       "貼現在這台跳板機的直連碼")
        else:                           # 設定過：不動正在用的金鑰，新的放在旁邊
            direct_rotate(st)
            if lost:
                warn(f"{direct_names(lost)}的私鑰已經不能用了：那條連線斷線以後，要等對方貼上才連得回來。請對方儘快貼上")
    st["direct"] = d
    save_state(st)
    code_show("DKEY", {"from": v, "users": direct_pub("users"), "admin": direct_pub("admin"), "hostkey": hostkey,
                       "first": PORT_FIRST, "last": PORT_LAST}, "跳板機的管理員")
    say("請跳板機的管理員在跳板機上執行 claude-side.py 貼上：第一次設定的跳板機，路線選「直連」就會問；"
        "已經設定好的，選「直連」的「設定或更新直連」。")
    if direct_jump(st):
        say(f"這台已經設定連到 {direct_jump(st)['jump']}：那台貼上以後會自己連上，不用再做什麼。"
            "要換成另一台跳板機，或對方說位址改了時，再貼他新的直連碼。")
    else:
        say("對方會回傳一個直連碼：拿到後在這裡選「貼上直連碼」。")


def direct_put(texts, names, backup=False):
    """寫入直連的設定檔 texts 裡的這幾個（names），私鑰只改擁有者和權限。backup：原來有內容的留一份 .tp-bak。"""
    uid, gid = direct_account()
    mkdir(DIRECT_DIR, 0o750, 0, gid)
    for path in [x for x in (P(f"{DIRECT_DIR}/{kind}.key") for kind, _ in DIRECT_LINKS) if os.path.exists(x)]:
        os.chmod(path, 0o600)
        if not TEST:
            os.chown(path, uid, gid)
    for name in names:
        path = DIRECT_FILES[name]
        _put(path, texts[name].encode(), *((0o644, 0, 0) if name == "unit" else (0o640, 0, gid)),
             backup=backup and bool((read_text(P(path)) or "").strip()))
    if "unit" in names:
        run(["systemctl", "daemon-reload"])


def direct_write(j, backup=False):
    """第一次設定：寫入兩條連線的設定、跳板機的主機金鑰和服務的 unit 檔，設成開機時啟動。已經設定過的不走這裡。"""
    direct_put(direct_texts(j), DIRECT_FILES, backup)
    run(["systemctl", "enable", *[direct_unit(k) for k, _ in DIRECT_LINKS]])


def direct_restart():
    """第一次設定：連到跳板機。連上，或第一次沒連上時返回；原因由 direct_state 說明。"""
    for kind, _ in DIRECT_LINKS:
        run(["systemctl", "restart", direct_unit(kind)], check=False, capture=True)


def direct_texts(j=None):
    """直連的設定檔（兩條連線的設定、跳板機的主機金鑰、服務）：直連碼 j 的，沒有給 j 時是這台正在用的。"""
    if j:
        return {**{k: direct_conf_text(k, j) for k, _ in DIRECT_LINKS}, "known_hosts": f"tp-jump {j['hostkey']}\n",
                "unit": kit_text(f"host/systemd/{DIRECT_UNIT}", [("@TP_JUMP_ADDR@", j["jump"])])}
    return {name: read_text(P(path)) or "" for name, path in DIRECT_FILES.items()}


def direct_where(texts):
    """設定裡的跳板機：(位址, 「位址:埠」)。"""
    core = direct_core("users", texts["users"])
    return (core[0], f"{core[0]}:{core[1]}") if core else ("", "")


def direct_json(name):
    """tp-direct-change 的記錄；沒有時是 None。"""
    try:
        return json.loads(read_text(P(f"{DIRECT_DIR}/{name}")) or "null")
    except ValueError:
        return None


def direct_pending():
    """還沒有結果的變更：正在換，或還在等（phase 是 wait：還沒有一組是兩條都連上的，正在輪流試，或新的金鑰在等跳板機接受）。"""
    return direct_json("request/change.json") or direct_json("change.json")


def direct_staged():
    """有一組新的金鑰在等跳板機接受；正在用的還是原來的。"""
    rec = direct_pending()
    return bool(rec and (rec["keys"] or os.path.isdir(P(f"{DIRECT_DIR}/wait"))))


def direct_busy(what):
    """正在換設定時停在這裡（在等的不算）。跳板機接受了新的金鑰、兩條都用它連上了，還在確認的時候也算：
    這時開始別的變更的話，會先換回原來的金鑰，那一把跳板機已經不收了。"""
    rec = direct_pending()
    if rec and (rec["phase"] != "wait"
                or rec["new"] == "wait" and rec["side"] == "new" and len(direct_online()) == len(DIRECT_LINKS)):
        raise Fail(f"正在換直連的{'設定' if rec['new'] == 'next' else '金鑰'}，幾分鐘內會有結果。等它做完再{what}")


def direct_waiting():
    """有還沒有結果的變更時說明。兩條連線因為正在換設定才沒連上時回傳 True。"""
    rec = direct_pending()
    if not rec:
        return False
    if not service_active(DIRECT_CHANGE):       # 上次啟動它的時候停在一半
        run(["systemctl", "start", DIRECT_CHANGE], check=False, capture=True)
    if rec["new"] == "wait" and rec["phase"] == "try":
        say(f"正在準備換直連的金鑰（服務 {DIRECT_CHANGE}），現在的連線照用原來的。好了以後選「產生直連金鑰碼」，才會印出新的。")
        return False
    if rec["new"] == "wait":
        say("直連有一組新的金鑰在等：跳板機的管理員貼上新的直連金鑰碼以後，這台會自己換成新的，在那之前照用原來的。")
        return False
    if rec["phase"] != "wait":
        say(f"正在把直連從 {rec['from']} 換成 {rec['to']}（服務 tp-direct-change），幾分鐘內會有結果。")
        return True
    on = [k for k in direct_online() if k not in rec.get("todo", ())]
    if len(on) == 1:                    # 見 tp-direct-change.py 的 do_wait
        warn(f"直連換設定還沒有結果：只連上了{direct_names(on)}的這一條。不會為了試另一組設定而中斷它，"
             "所以現在一直用這一組，另一條每 10 秒重試：")
    else:
        warn("直連新的和原來的設定，都還沒有兩條都連上。這台正在輪流試，哪一組先連上就留下哪一組，不用操作：")
    for side, name in (("new", f"新的 {rec['to']}"), ("old", f"原來的 {rec['from']}")):
        now = side == rec["side"]
        say(f"  {name}" + ("（現在用的是這一組）" if now and len(on) == 1 else "（現在試的是這一組）" if now else ""))
        for x in rec.get("why", {}).get(side, ["  → " + ("剛開始試" if now else "還沒有試到")]):
            say("  " + x)
    if len(on) == 1:
        say("  把現在這一組列出的原因處理好，另一條就會自己連上。" + (
            f"處理不了的話：先確認 {rec['from']} 已經恢復，再貼一次它的直連碼，就會換回去。" if rec["side"] == "new" else ""))
    return True


def direct_request(new, jump=None, rotate=False, trust=None):
    """把直連換成 new（direct_texts 的內容）：準備好，交給 tp-direct-change 換，印出它的進度。回傳結果（見 direct_follow）。
    rotate：只換金鑰，它確定換得了、開始等跳板機接受時就返回（wait）。jump 是直連碼的內容；trust 是這台記下的（direct_jump），原來的
    設定要和它一樣，那個程式開始換以前會再核對一次（check）。正在用的設定、金鑰和連線，這裡都不動。"""
    changed = [install_file(os.path.join(KIT, rel), dst) for rel, dst in DIRECT_CHANGE_FILES]
    if any(changed):
        run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", DIRECT_CHANGE], capture=True)
    rec, keys, links, now = direct_pending(), rotate or direct_staged(), direct_links(), direct_texts()
    there, to = direct_where(new)
    here = rec["from"] if rec else direct_where(now)[1]
    trust = trust if trust and here == f"{trust['jump']}:{trust['port']}" else None     # 沒有記下，或原來的是另一台的：照檔案寫的
    cores = {k: direct_want(k, trust) if trust else direct_core(k, now[k]) for k, _ in DIRECT_LINKS}
    check = {k: direct_right(k, core, now[k]) for k, core in cores.items() if core}
    check.update(known_hosts=[trust["hostkey"]] if trust else direct_hostkeys(now["known_hosts"]), unit=here.rsplit(":", 1)[0])
    base, folder = P(DIRECT_DIR), P(f"{DIRECT_DIR}/{'wait' if rotate else 'next'}")
    unit = new["unit"]
    files = {"known_hosts": new["known_hosts"], "unit.fin": unit,
             # 換的時候兩條連線一前一後，新舊兩個位址都要能連
             "unit": unit.replace(f"IPAddressAllow={there} ", "IPAddressAllow="
                                  + "".join(a + " " for a in dict.fromkeys((here.rsplit(":", 1)[0], there)))),
             "unit.try": unit.replace("ssh -F /etc/tp-direct/%i.conf", "ssh -F /etc/tp-direct/next/%i.try")
                             .replace("\nRestart=always\n", "\nRestart=no\n")}
    for kind, _ in DIRECT_LINKS:
        conf = new[kind].replace(f"{base}/known_hosts", f"{folder}/known_hosts")
        if keys:
            conf = conf.replace(f"{base}/{kind}.key", f"{base}/{kind}.key.new")
        files.update({f"{kind}.fin": new[kind], f"{kind}.conf": conf, f"{kind}.try": "".join(
            x for x in conf.splitlines(True) if not x.startswith("  RemoteForward "))})
    ident = os.urandom(6).hex()
    files["change.json"] = json.dumps({
        "id": ident, "phase": "try", "side": "old", "new": "wait" if rotate else "next", "keys": keys,
        "from": here, "to": to, "jump": jump, "apart": {k: links[k][2] for k in direct_apart(links, now)},
        "check": check,
        "hints": DIRECT_HINTS, "refused": [p for pats, _ in DIRECT_HINTS[:2] for p in pats],
    }, ensure_ascii=False, indent=1)
    _, gid = direct_account()
    request = P(f"{DIRECT_DIR}/request")
    for d in (request, request + ".tp-new"):
        shutil.rmtree(d, ignore_errors=True)
    os.mkdir(request + ".tp-new")
    for name, text in files.items():
        with open(f"{request}.tp-new/{name}", "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
            os.fchmod(f.fileno(), 0o644 if name.startswith("unit") else 0o640)
            if not TEST:
                os.fchown(f.fileno(), 0, 0 if name.startswith("unit") else gid)
    os.chmod(request + ".tp-new", 0o750)
    if not TEST:
        os.chown(request + ".tp-new", 0, gid)
    os.rename(request + ".tp-new", request)     # 到這裡才算交出去：之前停掉的話，什麼都不會發生
    log(f"直連：{here} → {to}，交給 {DIRECT_CHANGE}")
    r = run(["systemctl", "restart", DIRECT_CHANGE], check=False, capture=True)
    if r.returncode:
        direct_withdraw(f"啟動不了（{(r.stderr or '').strip()}）")
    return direct_follow(ident)


def direct_withdraw(why):
    """tp-direct-change 沒有接手：收回準備好的設定，不讓它之後突然開始換。"""
    run(["systemctl", "stop", DIRECT_CHANGE], check=False, capture=True)
    shutil.rmtree(P(f"{DIRECT_DIR}/request"), ignore_errors=True)
    if not direct_staged():                     # 要換的就是金鑰：新的沒有人用過
        for kind, _ in DIRECT_LINKS:
            rm_path(f"{DIRECT_DIR}/{kind}.key.new")
    run(["systemctl", "start", DIRECT_CHANGE], check=False, capture=True)       # 有新的金鑰在等時接著等；沒有的話不會啟動
    raise Fail(f"服務 {DIRECT_CHANGE} {why}，直連的設定和連線都沒有動過。原因看 sudo journalctl -u {DIRECT_CHANGE} -n 20")


def direct_follow(ident):
    """印出 tp-direct-change 的進度，直到有結果：new（換好了）、same（沒有動過）、back（恢復原來的設定了）、
    wait（還沒有一組是兩條都連上的，正在輪流試）。"""
    shown, begin, gone = 0, time.monotonic(), 0
    while time.monotonic() < begin + 900:
        gone = 0 if os.path.isdir(P(f"{DIRECT_DIR}/request")) else gone + 1
        rec = next((r for r in (direct_json("last.json"), direct_json("change.json")) if r and r["id"] == ident), {})
        if rec:
            gone = 0
        elif gone > 2:      # 沒有在等，也沒有在做，又沒有結果
            raise Fail("換直連設定的服務已經停了，但是沒有留下結果，多半是這台的磁碟滿了。先騰出空間，"
                       f"看 sudo journalctl -u {DIRECT_CHANGE} -n 30 最後做到哪裡，再選一次「直連」看兩條連線現在連到哪一台")
        if not rec and time.monotonic() > begin + 60 and os.path.isdir(P(f"{DIRECT_DIR}/request")):
            direct_withdraw("一分鐘還沒有開始")
        for x in rec.get("log", [])[shown:]:
            say("  " + x)
        shown = max(shown, len(rec.get("log", [])))
        if "result" in rec or rec.get("phase") == "wait":
            return rec.get("result", "wait")
        time.sleep(0.5)
    raise Fail(f"等了 15 分鐘還沒有結果。它還在背景做，看 sudo journalctl -u {DIRECT_CHANGE}，或再選一次「直連」")


def direct_news(st, shown=False):
    """記下上一次變更的結果：換好了的話，現在連的是哪一台。還沒看過的印出來（沿著直連登入的人，換的時候會斷線）。"""
    last, d = direct_json("last.json"), dict(st.get("direct") or {})
    if not last or last["id"] == d.get("seen"):
        return
    if last["result"] == "new" and last["jump"]:
        d["jump"] = last["jump"]
    d["seen"] = last["id"]
    st["direct"] = d
    save_state(st)
    log(f"直連：{last['from']} → {last['to']}，結果 {last['result']}")
    if not shown:
        say(f"上次換直連設定的結果（{last['end']}）：")
        for x in last["log"]:
            say("  " + x)


def direct_rotate(st):
    """換金鑰：新的放在旁邊。跳板機的管理員貼上新的直連金鑰碼以後，原來的金鑰就連不上了，這時 tp-direct-change 才換成新的。
    全靠它換，所以它說換得了以後，才會印出新的直連金鑰碼：對方貼上了、它卻換不了的話，兩條連線都會連不回來。"""
    if direct_pending():
        raise Fail("直連正在輪流試新的和原來的設定，等連上了再換金鑰")
    for kind, _ in DIRECT_LINKS:
        direct_new_key(kind, ".new")
    if direct_request(direct_texts(), rotate=True, trust=direct_jump(st)) != "wait":
        direct_news(st, shown=True)
        raise Fail("沒有換金鑰，照用原來的。處理好上面的原因以後再選一次")
    say("新的金鑰先放在旁邊，現在的連線照用原來的金鑰。跳板機的管理員貼上下面的直連金鑰碼以後，原來的金鑰會被拒絕，"
        "這台約半分鐘內自己換成新的；對方一直沒有貼的話，就一直用原來的。")


def direct_replace(st, j):
    """已經設定過直連，換成直連碼 j。"""
    new, now, links = direct_texts(j), direct_texts(), direct_links()
    apart = {} if direct_pending() else direct_apart(links, now)
    moved = links["admin"][2] and links["admin"][2] == (st.get("direct") or {}).get("moved")
    # 檔案相同，但是連著的是別台的（檔案被改過），或管理用的連線還轉到這台 SSH 以前的埠（direct_mend 只補檔案），也要照平常的
    # 方式換：先試，再重新啟動
    if not direct_pending() and not apart and not moved and all(no_notes(new[k]) == no_notes(now[k]) for k in new):
        say("和這台現在的設定相同，不用換。")
        if direct_jump(st) != j:        # 第一次設定停在寫好檔案以後，或這台沒有記下來：剩下的做完，連著的不受影響
            direct_write(j)
            st["direct"] = dict(st.get("direct") or {}, jump=j)
            save_state(st)
        for kind, _ in DIRECT_LINKS:
            if not service_active(direct_unit(kind)):
                run(["systemctl", "restart", direct_unit(kind)], check=False, capture=True)     # 沒連上的，現在就再試一次
        direct_state(st)
        return
    direct_local_ssh()
    rec, old, to = direct_pending(), direct_jump(st), direct_where(new)[1]
    here = rec["from"] if rec else direct_where(now)[1]
    other = bool(old and old["hostkey"] != j["hostkey"] and old["jump"] != j["jump"])
    say(f"這台已經設定過直連（{here}）。接下來由服務 {DIRECT_CHANGE} 在背景換成"
        + (f" {to}" if to != here else "新的設定，跳板機的位址不變") + ("，用新的金鑰" if direct_staged() else "") + "：")
    if rec and rec["new"] == "next":
        say(f"  0. 上一次換成 {rec['to']} 還沒有結果：先都換回原來的設定（{here}），再從下面開始。"
            + ("現在用新的設定連著的會先中斷。" if rec["side"] == "new" else ""))
    say("  1. 原來的連線先不動，用新的設定另外登入一次（同事用、管理用各一次）。登入不了就到此為止，什麼都不變。")
    say("  2. 登入得了才換：先換同事用的，連上以後再換管理用的。兩條都把埠開好、維持 20 秒，才算換好。")
    say(f"  3. 有一條沒連上，就自動換回原來的設定，重新連到 {here}。")
    say("通常一兩分鐘，最多約 6 分鐘。你的連線斷了、這個腳本停了，或這台重新開機，它都會自己做完。"
        "不動 VM、容器、防火牆、WireGuard 和路由。")
    direct_password_warning()
    if other and direct_staged():
        warn(f"新的金鑰還在等 {here} 接受。換的這幾分鐘，請那台的管理員先不要貼新的直連金鑰碼：這時換不成的話，"
             "它已經不收原來的金鑰，就連不回去了")
    if other:
        warn(f"這台現在連的是另一台跳板機 {old['jump']}。一次只連一台：換過去以後，經原來那台走直連的同事和管理員都會連不上。"
             "先確認你在新的那台有帳號：換好以後要從那裡登入這台（沒有換成的話，還是從原來那台）。")
        question = f"改連到 {j['jump']}？"
    else:
        say("換的時候同事的連線會斷一次。沿著管理用的連線登入這台的話，你的也會斷：等一兩分鐘再登入，選「直連」看結果。")
        question = "執行？"
    if apart and to != here:
        warn(f"{direct_names(apart)}的連線現在連著的是 {'、'.join(dict.fromkeys(apart.values()))}，不是設定檔裡的 {here}。"
             f"換不成的話可能會改連 {here}，不會回到現在連著的這一台：先確認 {here} 也連得上")
    if not yes(question, not other and (not apart or to == here)):
        return
    result = direct_request(new, j, trust=old)
    direct_news(st, shown=True)
    if result == "new":
        say("請跳板機的管理員在那台選「檢查」，確認同事都通。" + ("新的跳板機：接著在那台開通同事。" if other else ""))
    elif result == "wait":
        warn("現在沒有一組設定是兩條都連上的。處理好上面的原因以後會自己連上，不用再貼一次；目前的狀態再選一次「直連」看。")
    else:
        say("處理好上面的原因以後，再貼一次直連碼。")


def direct_need_keys(how, lost):
    """沒有私鑰就不能換設定；連著、但是私鑰不能用了的那一條，一斷線就連不回來，也不能換。"""
    if lost and not direct_staged():
        raise Fail(f"{direct_names(lost)}的私鑰不見了或讀不出來，或者是另一條連線的，補不回來：先選「產生直連金鑰碼」，準備一組新的交給跳板機的管理員"
                   if how == "broken" else "直連的金鑰還沒有產生，或讀不出來：先選「產生直連金鑰碼」交給跳板機的管理員，"
                   "對方才能產生直連碼")
    stuck = [k for k in direct_online() if k in lost] if lost else []
    if stuck:
        raise Fail(f"沒有換。{direct_names(stuck)}的連線還連著，但是原來的私鑰不能用了，斷線就連不回來，換不成的時候也換不回來。"
                   "先請現在這台跳板機的管理員貼上新的直連金鑰碼（選「產生直連金鑰碼」會再印一次）；這台換成新的金鑰以後，"
                   "再貼這個直連碼")


def direct_connect(st):
    """貼上直連碼，連到跳板機。"""
    direct_busy("貼新的直連碼")
    how, bad, lost = direct_check(st)
    if how == "broken" and bad:
        direct_damage(bad, lost)
        if direct_mend(st, bad):
            how, bad, lost = direct_check(st)
    if how != "broken" or not bad:      # 設定檔要靠貼上的直連碼才補得回來時，補好了再看金鑰
        direct_need_keys(how, lost)
    j = code_read("DIRECT", "貼上直連碼（跳板機的管理員產生的；還沒拿到就直接按 Enter）：")
    if not j:
        return
    last = j["listen"] + PORT_LAST - PORT_FIRST
    if last > 65535 or j["listen"] <= j["admin"] <= last:
        raise Fail("直連碼裡的埠不能用：請跳板機的管理員用發佈的設定包重新產生")
    if j["hostkey"] == local_hostkey() or j["jump"] in (*local_ipv4s(), VM_IP, HOST_VM_IP):
        raise Fail("直連碼裡的跳板機是這台自己，或 VM 網路的位址：請跳板機的管理員確認填的是 GPU 伺服器連到跳板機用的 IP")
    verify_hostkey(j["jump"], j["port"], j["hostkey"], "跳板機",
                   "可能跳板機的雲端防火牆還沒開放這台的出口 IP，或這台不能連到外面的 SSH 埠。")
    again = False
    if how == "broken" and bad and direct_mend(st, bad, j):     # j 就是現在這台的；這台記下的可能是以前的，改用 j 來比
        how, bad, lost = direct_check(dict(st, direct=dict(st.get("direct") or {}, jump=j)))
    if how == "broken" and bad:
        if direct_pending() or direct_online():
            raise Fail("沒有換。原來的設定檔不完整，或指到別的地方，換了以後連不上的話會換不回來；連著的連線都沒有動過。"
                       + ("先貼上現在這台跳板機的直連碼，把設定檔補回來，再貼新的" if set(bad.values()) != {DIRECT_SHUT} else
                          "再選一次，問「現在補回來？」時選 y，再貼新的"))
        direct_need_keys(how, lost)
        warn("兩條連線現在都沒有連著，原來的設定檔也沒有補回來。原來那台只是暫時連不上的話先不要放棄："
             "請那台的管理員再印一次直連碼，貼上就補得回來")
        if not yes("放棄原來的設定，用剛貼上的直連碼從頭設定？原來的檔案會留一份 .tp-bak", False):
            return
        again = True
    direct_need_keys(how, lost)
    if how != "first" and not again:
        return direct_replace(st, j)
    say("接下來在這台設定：")
    say(f"  1. 服務 {direct_unit('users')}：以帳號 {DIRECT_USER}（不能登入）主動連到跳板機，在跳板機的 127.0.0.1 開 "
        f"{j['listen']}–{last}，轉到 VM 的 {PORT_FIRST}–{PORT_LAST}（同事的容器）。")
    say(f"  2. 服務 {direct_unit('admin')}：另一條連線，在跳板機的 127.0.0.1 開 {j['admin']}，轉到這台自己的 SSH，給管理員登入。")
    say("  3. 兩條都開機時自動連上，斷線會自己重連；嚴格核對跳板機的主機金鑰，不符合就不連線。")
    say("不動 VM、容器和防火牆；經 Switch 的同事不受影響。")
    direct_password_warning()
    if not yes("執行？"):
        return
    direct_write(j, backup=again)
    st["direct"] = dict(st.get("direct") or {}, jump=j)
    save_state(st)
    say("連到跳板機…")
    direct_restart()
    if direct_state(st):
        say("告訴跳板機的管理員連上了。全新的跳板機：接著開通同事；原本經 Switch 的：在「直連」選「換某位同事的路線」，先換一位測試的同事。")
    else:
        say("這是第一次設定直連，沒有原來的設定要恢復。處理好上面的原因以後會自己連上，不用再貼一次。")


def direct_firewall(st):
    """寫防火牆設定時用的紀錄：停用 Switch 的入口時 SWITCH_IP 是 none（轉送埠不接受任何連線）。"""
    return dict(st, switch_ip="none") if st.get("switch_off") else st


def direct_switch_off(st, again=True):
    """不使用 Switch 時停在這裡；第一次設定時（again 是 False）回傳 True，跳過這一步。"""
    if not st.get("switch_off"):
        return False
    if again:
        raise Fail("這台不使用 Switch，不用設定這一項。以前用過、要再用的話，先到「直連」選「恢復 Switch 的入口」")
    ok("這台不使用 Switch，不用找")
    return True


def switch_sessions():
    """現在經 Switch 進來、還連著的連線數。"""
    r = run(["ss", "-Htn", "state", "established"], check=False, capture=True, show=False)
    local = [f[2].rsplit(":", 1) for f in (x.split() for x in (r.stdout or "").splitlines()) if len(f) > 3]
    return sum(1 for a in local if a[0] == SERVER and a[-1].isdigit() and PORT_FIRST <= int(a[-1]) <= PORT_LAST)


def direct_drop_switch(st):
    """停用 Switch 的入口：轉送埠、防火牆和 ufw 裡允許 Switch 的規則。之後這台可以和公司內網隔離。"""
    if st.get("switch_off"):
        say("這台已經不使用 Switch。")
        return
    if not direct_jump(st) or not direct_state(st) or (direct_pending() or {}).get("new") == "next":
        raise Fail("直連要兩條都連上、檔案都齊全、沒有還在換的設定，才能停用 Switch 的入口")
    if read_text(P("/srv/tp-vm/vm-firewall.sh")) != kit_text("host/vm-firewall.sh"):
        raise Fail("這台裝的防火牆程式還不是這一版的：先選「套用新版的設定包」")
    n = switch_sessions()
    if n:
        warn(f"現在還有 {n} 條經 Switch 進來的連線：停用後會中斷。請先和跳板機的管理員確認同事都換成直連了")
    say(f"接下來會停掉轉送埠 tp-vm-proxy@{PORT_FIRST}–{PORT_LAST} 並刪除它的單元檔；防火牆改成這些埠不接受任何連線；"
        "ufw 有允許 Switch 的規則時也刪掉。VM、容器和直連都不動。")
    if not yes("沒有同事經 Switch 進來了（跳板機已經停用 Switch，或從頭就沒有）。現在停用這台的入口？", False):
        return
    stop_vm_proxies()
    for f in ["/etc/systemd/system/tp-vm-proxy@.service", "/etc/systemd/system/tp-vm-proxy@.socket",
              *unit_wants(["tp-vm-proxy@"])]:
        rm_path(f)
    run(["systemctl", "daemon-reload"])
    off = dict(st, switch_off=1)
    gpu_firewall(off)
    for fr, to in ufw_rules():
        run(["ufw", "delete", "allow", "proto", "tcp", "from", fr, "to", to, "port", f"{PORT_FIRST}:{PORT_LAST}"],
            check=False)
    st.update(off)
    save_state(st)
    ok("Switch 的入口停用了：同事和管理員都經直連進來，這台不再需要 VPN 位址")
    say("和公司內網隔離以前，請照手冊「和公司內網隔離」逐項確認：新的管理員登入得了這台和 VM、原來的帳號和金鑰已經移除、"
        "隔離以後的出口 IP 已經在跳板機登記。")


def direct_restore_switch(st):
    """恢復 Switch 的入口（VPN 位址還在的時候）。"""
    if not st.get("switch_off"):
        say("Switch 的入口沒有停用。")
        return
    if not st.get("vpn_server") or not st.get("switch_ip"):
        raise Fail("這台從頭就不使用 Switch，沒有可以恢復的入口")
    if SERVER not in local_ipv4s():
        raise Fail(f"這台已經沒有 {SERVER} 這個 VPN 位址，不能恢復 Switch 的入口")
    if not yes(f"恢復轉送埠 tp-vm-proxy@{PORT_FIRST}–{PORT_LAST}，防火牆只接受 {st['switch_ip']}？"):
        return
    on = {k: v for k, v in st.items() if k != "switch_off"}
    gpu_firewall(on)
    for u in ("tp-vm-proxy@.service", "tp-vm-proxy@.socket"):
        install_file(os.path.join(KIT, "host", "systemd", u), f"/etc/systemd/system/{u}",
                     replace=[("@TP_VPN_ADDR@", SERVER)])
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", "--now", *[f"tp-vm-proxy@{p}.socket" for p in range(PORT_FIRST, PORT_LAST + 1)]],
        show=False)
    say(f"  $ systemctl enable --now tp-vm-proxy@{{{PORT_FIRST}..{PORT_LAST}}}.socket")
    ufw_allow(on)
    st.pop("switch_off")
    save_state(st)
    ok("Switch 的入口恢復了。跳板機那邊要重新貼上 Switch 碼（選「再加上 Switch」），才會有同事經 Switch 進來")


def direct_remove():
    if os.path.exists(P(DIRECT_CHANGE_FILES[1][1])):        # 先停掉換設定的程式，不然它又會把連線啟動起來
        run(["systemctl", "disable", "--now", DIRECT_CHANGE], check=False)
        run(["systemctl", "stop", "tp-direct-try@*.service"], check=False)
    run(["systemctl", "disable", "--now", *[direct_unit(k) for k, _ in DIRECT_LINKS]], check=False)
    for f in [f"/etc/systemd/system/{DIRECT_UNIT}", f"/etc/systemd/system/{DIRECT_UNIT}.tp-bak",
              "/etc/systemd/system/tp-direct-try@.service",
              *[dst for _, dst in DIRECT_CHANGE_FILES], *unit_wants(["tp-direct"]), DIRECT_DIR]:
        rm_path(f)
    run(["systemctl", "daemon-reload"])
    if user_exists(DIRECT_USER) and (TEST or pwd.getpwnam(DIRECT_USER).pw_shell == DIRECT_SHELL):
        drop_user(DIRECT_USER)


def direct_drop(st):
    if st.get("switch_off"):
        raise Fail("這台不使用 Switch，直連是唯一的路線。以前用過 Switch 的話，先選「恢復 Switch 的入口」")
    say("會停掉兩條連線，刪除它們的金鑰、設定和帳號 tp-direct。走直連的同事會連不上；你是沿著直連登入這台的話，"
        "移除後會斷線，而且要用別的路線才登得進來。")
    if not yes("跳板機的管理員已經把同事都換回 Switch 了。移除直連？", False):
        return
    direct_remove()
    st.pop("direct", None)
    save_state(st)
    ok("已移除直連")


def direct_remove_items():
    """remove gpu 的直連部分。"""
    if not (os.path.isdir(P(DIRECT_DIR)) or os.path.exists(P(f"/etc/systemd/system/{DIRECT_UNIT}"))
            or os.path.exists(P(DIRECT_CHANGE_FILES[1][1])) or unit_wants(["tp-direct"])):
        return []
    return [("直連 tp-direct@users、tp-direct@admin：連線、金鑰、設定和帳號 tp-direct（沿著它登入這台的話會斷線，"
             "要用別的路線登入再執行一次，才會做完後面的項目）", direct_remove, None)]


def direct_kit_files():
    """換新版設定包時一起比對的：換設定的程式；直連的服務，跳板機的位址照這台現在的設定。
    還有變更沒有結果時不比對服務：它可能是換到一半的樣子。檔案不齊全時也不：重新連線以後會連不回來。"""
    here = "" if direct_pending() or direct_check(load_state())[0] != "ready" else direct_where(direct_texts())[0]
    return ([(rel, dst, 0o644, ()) for rel, dst in DIRECT_CHANGE_FILES]
            + ([(f"host/systemd/{DIRECT_UNIT}", f"/etc/systemd/system/{DIRECT_UNIT}", 0o644, [("@TP_JUMP_ADDR@", here)])]
               if here else []))


def direct_kit_check(st):
    """選單 6 開始以前：直連的設定檔不完整時先補回來。服務的單元檔不見了又補不回來、還有連線連著的話停在這裡：換其他檔案時
    systemd 會重新讀取單元檔，連著的斷線以後就不會再自己重新連線了。"""
    how, bad, lost = direct_check(st)
    if how != "broken":
        return
    direct_damage(bad, lost)
    if bad and direct_mend(st, bad):
        bad = {}
    if "unit" in bad and direct_online():
        raise Fail("直連的服務檔案不能用了，補回來以前先不換其他檔案，免得連著的直連斷線以後不再重新連線。先選 7 補回來，再選這一項")
    if bad or lost:
        say("其他檔案照樣可以換；直連的服務這次不換，處理好上面的項目再選一次這一項。")


def direct_kit_program(changed):
    """選單 6 換好檔案以後：換設定的程式換成這一版的了。有還沒有結果的變更時，讓新的程式接著做（正在執行的還是舊版的）。
    做到哪一步都可以：和停掉再啟動一樣，換到一半的會先換回原來的設定。"""
    if direct_pending() and any(dst in changed for _, dst in DIRECT_CHANGE_FILES):
        run(["systemctl", "restart", DIRECT_CHANGE], check=False)


def direct_kit_apart(stale, code):
    """選單 6：直連的服務改了的話不和其他檔案一起換，最後由 direct_kit_unit 換。"""
    return [x for x in stale if "tp-direct@" not in x[1] or x not in code]


def direct_kit_unit(st):
    """選單 6：直連的服務換成這一版的。和換設定一樣交給 tp-direct-change：新的連不上就換回原來的服務。"""
    direct_local_ssh()
    now = direct_texts()
    unit = kit_text(f"host/systemd/{DIRECT_UNIT}", [("@TP_JUMP_ADDR@", direct_where(now)[0])])
    result = direct_request(dict(now, unit=unit), trust=direct_jump(st))
    direct_news(st, shown=True)
    if result != "new":
        raise Fail("其他檔案都換成這一版了，只有直連的服務還是原來的。處理好上面的原因再選一次這一項")


def direct_status():
    """「檢查」的直連部分。Switch 的入口已經停用時回傳 True：不用再看轉送埠。"""
    st = load_state()
    if direct_check(st)[0] != "first":
        direct_state(st)
        direct_password_warning()
    if st.get("switch_off"):
        say("這台不使用 Switch：沒有轉送埠，防火牆也不接受連到這些埠的連線")
    return bool(st.get("switch_off"))


def direct_vm_hint(st):
    if direct_jump(st):
        say("  - 這台已經設定直連：從自己的電腦執行時，-J 後面寫 tp-gpu-host（跳板機的管理員在「直連」選"
            "「管理員從自己的電腦登入…」會印出要放進 ~/.ssh/config 的設定）。")


def gpu_direct(st):
    """GPU 伺服器的選單 7。"""
    direct_news(st)
    how, bad, _ = direct_check(st)
    if how != "first":
        direct_state(st)
        if bad:
            direct_mend(st, bad)
    elif st.get("direct"):
        say("已經產生直連金鑰碼，等跳板機的管理員回傳直連碼。")
    menu_loop("直連（這台主動連到跳板機，不經 Switch）", [
        ("1", "產生直連金鑰碼，交給跳板機的管理員（第一次設定、出口 IP 改了、換金鑰）", lambda: direct_begin(st)),
        ("2", "貼上直連碼，連到跳板機", lambda: direct_connect(st)),
        ("3", "停用 Switch 的入口（沒有同事經 Switch 以後）", lambda: direct_drop_switch(st)),
        ("4", "恢復 Switch 的入口", lambda: direct_restore_switch(st)),
        ("5", "移除直連", lambda: direct_drop(st)),
    ])


# ---- VM：登入 VM 的管理員（tpadmin）的公開金鑰（VM 選單 14）----

def admin_key_lines(text):
    """authorized_keys 裡的金鑰：[(第幾行, 「類型 金鑰」, 註解)]。看不懂的行不列，也不會被改到。"""
    out = []
    for i, line in enumerate(text.splitlines()):
        f = line.split()
        at = next((n for n, x in enumerate(f) if x in ADMIN_KEY_TYPES), None)
        if at is None or line.lstrip().startswith("#"):
            continue
        try:
            out.append((i, ssh_key(" ".join(f[at:at + 2]), ADMIN_KEY_TYPES), " ".join(f[at + 2:])))
        except ValueError:
            continue
    return out


def admin_key_logins():
    """記錄裡用公開金鑰登入過 tpadmin 的指紋。"""
    r = run(["journalctl", "-u", "ssh.service", "-u", "sshd.service", "-n", "5000", "--no-pager", "-o", "cat"],
            check=False, capture=True, show=False)
    return set(re.findall(rf"Accepted publickey for {EXPORT_OWNER} from \S+ port \d+ ssh2: \S+ (SHA256:\S+)",
                          r.stdout or ""))


def vm_admin_keys():
    path = f"{put_home()}/.ssh/authorized_keys"
    try:
        pw = pwd.getpwnam(EXPORT_OWNER)
        owner = (pw.pw_uid, pw.pw_gid)
    except KeyError:
        if not TEST:
            raise Fail(f"這台沒有帳號 {EXPORT_OWNER}") from None
        owner = (0, 0)
    text = read_text(P(path)) or ""
    keys = admin_key_lines(text)
    used = admin_key_logins()
    say(f"可以登入這台 VM（帳號 {EXPORT_OWNER}）的公開金鑰，在 {path}：")
    for n, (_, key, note) in enumerate(keys, 1):
        fp = fingerprint(key)
        say(f"  {n}. {fp}  {note or '（沒有註解）'}" + ("  ← 登入過" if fp in used else ""))
    c = choose("要做什麼？（直接按 Enter 取消）", [("1", "加入一把公開金鑰"), ("2", "移除一把公開金鑰")])
    if c == "1":
        line = ask("新的公開金鑰（整行貼上，例如 ssh-ed25519 AAAA... name@pc）", check=check_admin_key)
        key = ssh_key(line, ADMIN_KEY_TYPES)
        if key in [k for _, k, _ in keys]:
            say("這把已經在清單裡，沒有變更。")
            return
        note = re.sub(r"[^A-Za-z0-9@._+-]", "", "-".join(line.split()[2:]))[:64]
        if not yes(f"加入 {fingerprint(key)}{'（' + note + '）' if note else ''}？請先和本人核對指紋", False):
            return
        lines = text.splitlines() + [f"{key} {note}".rstrip()]
        _put(path, ("\n".join(lines) + "\n").encode(), 0o600, *owner)
        ok("加入了，馬上可以登入")
        say("請對方現在登入一次。確認登入得了以後，再回來移除原來的金鑰；這個視窗先不要關。")
    elif c == "2":
        if len(keys) < 2:
            raise Fail(f"只剩一把，不能移除：{EXPORT_OWNER} 沒有密碼，移除後誰都登不進這台 VM（主控台也不行）。先加入新的")
        n = int(ask("移除第幾把", check=lambda v: None if v.isdigit() and 1 <= int(v) <= len(keys)
                    else f"要是 1–{len(keys)} 的數字"))
        at, key, note = keys[n - 1]
        rest = [fingerprint(k) for _, k, _ in keys if k != key]
        if not rest:
            raise Fail("清單裡只有這一把（重複寫了幾行），不能移除。先加入新的")
        if not used & set(rest):
            warn("記錄裡沒有看到剩下的金鑰登入過這台。先請新的管理員登入一次，確認可以用，再移除這一把")
        if not yes(f"移除 {fingerprint(key)}{'（' + note + '）' if note else ''}？", False):
            return
        drop = {i for i, k, _ in keys if k == key}
        lines = [x for i, x in enumerate(text.splitlines()) if i not in drop]
        _put(path, ("\n".join(lines) + "\n").encode(), 0o600, *owner)
        ok("移除了：這把金鑰不能再登入。已經登入的連線不會中斷")


# ======================================================================
# VM（tp-gpu-vm）
# ======================================================================
BUILD = "/srv/tp-gpu/build"
REGISTRY = "/srv/tp-gpu/users.json"
UID_BASE = 61000
SOCKS_PORT = int(os.environ.get("TP_TEST_SOCKS", "1080")) if TEST else 1080
APT_PROXY = "/etc/apt/apt.conf.d/99tp-proxy"
CONTAINER_FILES = ["Dockerfile.base", "Dockerfile", "compose.yaml", "sshd_config", "entrypoint.sh", "requirements.txt",
                   "requirements-extra.txt", "firewall.sh", "check-containers.py", "systemd/tp-gpu.service",
                   "systemd/tp-gpu-firewall.service", "systemd/tp-gpu-firewall.timer"]
UNITS = ["tp-gpu.service", "tp-gpu-firewall.service", "tp-gpu-firewall.timer"]
REBUILD_FILES = {"Dockerfile", "entrypoint.sh", "sshd_config"}     # 改了要重建每位同事的映像
# 加裝的 Python 套件：EXTRA 底下的 site/（套件）和 installed.json（紀錄），以唯讀掛在每個容器的 /opt/tp-extra。
# 新的一份先解開在 EXTRA_NEW（和 EXTRA 在同一個檔案系統），檢查完再改名換上，容器看到的一直是完整的一份。
EXTRA = "/srv/tp-gpu/extra"
EXTRA_NEW = "/srv/tp-gpu/extra-new"
EXTRA_FILE = "tp-gpu-extra.tar.gz"
EXTRA_REQ = "requirements-extra.txt"
VM_AGAIN = "sudo python3 -I tp-gpu-kit/gpu-side.py vm"
CONTAINER_USER = os.environ.get("TP_TEST_USER", "dev") if TEST else "dev"    # 容器裡的帳號（Dockerfile 建立的）


def vm_role():
    begin("vm", "VM（tp-gpu-vm）")
    st = load_state()
    configure_server(st)
    offer_remove_other_kits()
    if os.path.exists(P(APT_PROXY)):
        os.remove(P(APT_PROXY))
        warn(f"移除上次留下的 {APT_PROXY}")
    run_steps(st, [
        ("check", "確認這台是 VM", vm_check),
        ("driver", "安裝 NVIDIA 驅動（經維護連線）", vm_driver),
        ("docker", "安裝 Docker、NVIDIA Container Toolkit（經維護連線）", vm_docker),
        ("versions", "重新開機，確認驅動和各軟體的版本", vm_versions),
        ("image", "載入共用映像 tp-gpu-base（建置用的電腦產生的檔案）", vm_image),
        ("build", "安裝設定包、防火牆和 systemd 服務", vm_build),
    ])
    if vm_kit_pending():
        say("這台裝的檔案和這份設定包不同：要換成這一版的話選 12。")
    say("新增同事：選 1，貼上跳板機的管理員給你的申請碼。")
    menu_loop("VM", [
        ("1", "新增同事（貼上申請碼）", vm_add),
        ("2", "移除同事", vm_remove),
        ("3", "列出同事和容器", vm_list),
        ("4", "再印一次某位同事的開通碼", vm_grant_again),
        ("5", "檢查（防火牆、容器設定）", vm_status),
        ("6", "換新的共用映像（建置用的電腦完整重建以後）", vm_update_image),
        ("7", "更新 VM 的套件（經維護連線）", vm_upgrade),
        ("8", "設定核准給容器的資料目錄（/data，唯讀）", vm_data),
        ("9", "改每個容器的資源上限（記憶體、CPU）", vm_limits),
        ("10", "加裝 Python 套件（小檔案：不換映像、不重新啟動容器）", vm_extra),
        ("11", "重新啟動容器（先列出誰有程式在跑）", vm_restart),
        ("12", "套用新版的設定包（換了這個資料夾的檔案以後）", vm_kit),
        ("13", "指定資料夾（GPU 管理員不用 sudo 讀寫同事的檔案）、放入資料", vm_export),
        ("14", "登入這台 VM 的管理員公開金鑰（加入、移除：換管理員時用）", vm_admin_keys),
    ])


def vm_check(st):
    if VM_IP not in local_ipv4s():
        raise Fail(f"這台沒有 {VM_IP}：這一步要在 VM（{VM_NAME}）裡執行")
    osr = os_release()
    if osr.get("VERSION_ID") != "24.04":
        warn(f"這份設定是照 Ubuntu 24.04 寫的，這台是 {osr.get('PRETTY_NAME', '不明')}")
    missing = [f for f in CONTAINER_FILES if not os.path.exists(os.path.join(KIT, "container", f))]
    if missing:
        raise Fail(f"設定包不完整，少了 container/{'、container/'.join(missing)}")
    run(["cloud-init", "status", "--wait"], check=False)
    ok(f"{osr.get('PRETTY_NAME', 'Linux')}，{VM_IP}")


def tunnel_open():
    try:
        with socket.create_connection(("127.0.0.1", SOCKS_PORT), timeout=3):
            return True
    except ConnectionRefusedError:
        return False
    except OSError as e:
        raise Fail("無法確認維護連線是否關閉，請先核對 VM 網路。") from e


def need_tunnel():
    if tunnel_open():
        return
    say("這一步要連到套件庫，需要維護連線。請離開這個連線，在 GPU 伺服器上用這個指令重新登入，腳本會從這裡繼續：")
    say(f"  {vm_ssh_cmd()} {VM_AGAIN}")
    raise Stop("要先開維護連線")


class AptProxy:
    """維護連線開著時，讓 apt 經 127.0.0.1:1080 的 SOCKS（GPU 伺服器那端只放行四個網站）。結束時一定移除。"""

    def __enter__(self):
        need_tunnel()
        write_file(APT_PROXY, f'Acquire::http::Proxy "socks5h://127.0.0.1:{SOCKS_PORT}";\n'
                              f'Acquire::https::Proxy "socks5h://127.0.0.1:{SOCKS_PORT}";\n')
        return self

    def __exit__(self, *exc):
        if os.path.exists(P(APT_PROXY)):
            os.remove(P(APT_PROXY))
            say(f"  移除 {APT_PROXY}")
            log(f"移除 {APT_PROXY}")


def fetch(url):
    return run(["curl", "-fsSL", "--proxy", f"socks5h://127.0.0.1:{SOCKS_PORT}", url], capture=True).stdout


def driver_version():
    r = run(["dpkg-query", "-W", "-f=${Package} ${db:Status-Abbrev}\n"], check=False, capture=True, show=False)
    vers = [int(m) for m in re.findall(
        r"^(?:nvidia-driver|nvidia-headless-no-dkms|nvidia-headless|linux-modules-nvidia)-(\d+)-server\S* ii",
        r.stdout or "", re.M)]
    return max(vers) if vers else None


def vm_driver(st):
    if shutil.which("nvidia-smi") and run(["nvidia-smi", "-L"], check=False, capture=True, show=False).returncode == 0:
        ok("NVIDIA 驅動已經可以用")
        return
    if driver_version() is None:
        with AptProxy():
            apt_get("update")
            apt_get("install", "-y", "ubuntu-drivers-common", "nftables")
            run(["ubuntu-drivers", "list", "--gpgpu"])
            if not yes("安裝 Ubuntu 套件庫的伺服器版驅動（ubuntu-drivers install --gpgpu）？"):
                raise Stop("選擇先不安裝驅動")
            wait_apt()
            run(["ubuntu-drivers", "install", "--gpgpu"], env=dict(os.environ, DEBIAN_FRONTEND="noninteractive"))
    ver = driver_version()
    if ver is None:
        raise Fail("找不到裝好的 NVIDIA 伺服器版驅動套件（nvidia-*-<版本>-server）")
    if not pkg_installed(f"nvidia-utils-{ver}-server"):
        with AptProxy():
            apt_get("install", "-y", f"nvidia-utils-{ver}-server")
    st["driver"] = ver
    st["reboot_after"] = boot_id()
    ok(f"NVIDIA 驅動 {ver}（server 版）")


def vm_docker(st):
    # Cloud images and preinstalled drivers do not all include these packages.
    missing = [p for p in ("ca-certificates", "curl", "gpg", "nftables") if not pkg_installed(p)]
    if missing:
        with AptProxy():
            apt_install(missing)
    installed = all(shutil.which(x) for x in ("docker", "nvidia-ctk")) and pkg_installed("docker-compose-plugin")
    if installed:
        if run(["docker", "buildx", "version"], check=False, capture=True, show=False).returncode:
            with AptProxy():
                apt_install(["docker-buildx-plugin"])
        ok("Docker 和 NVIDIA Container Toolkit 已經安裝")
    else:
        with AptProxy():
            codename = os_release().get("VERSION_CODENAME", "noble")
            mkdir("/etc/apt/keyrings")
            write_file("/etc/apt/keyrings/docker.asc", fetch("https://download.docker.com/linux/ubuntu/gpg"))
            write_file("/etc/apt/sources.list.d/docker.list",
                       "deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc] "
                       f"https://download.docker.com/linux/ubuntu {codename} stable\n")
            keyring = "/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg"
            run(["gpg", "--batch", "--yes", "--dearmor", "-o", P(keyring)],
                input=fetch("https://nvidia.github.io/libnvidia-container/gpgkey"))
            lst = fetch("https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list")
            lst = lst.replace("deb https://", f"deb [signed-by={keyring}] https://")
            if not any(line.startswith("deb [signed-by=") for line in lst.splitlines()):
                raise Fail("NVIDIA Container Toolkit 的套件庫清單格式和預期不同，請照 README-IT.md 手動設定")
            write_file("/etc/apt/sources.list.d/nvidia-container-toolkit.list", lst)
            apt_get("update")
            apt_get("install", "-y", "docker-ce", "docker-ce-cli", "containerd.io", "docker-buildx-plugin", "docker-compose-plugin",
                    "nvidia-container-toolkit")
    # A prior run may have ended between the apt transaction and configuring the runtime.
    daemon = read_text(P("/etc/docker/daemon.json")) or ""
    try:
        runtimes = json.loads(daemon or "{}").get("runtimes") or {}
        configured = bool(runtimes.get("nvidia"))
    except (ValueError, AttributeError):
        raise Fail("Docker daemon.json 格式不正確，未改動原檔。") from None
    if not configured:
        run(["nvidia-ctk", "runtime", "configure", "--runtime=docker"])
    if not installed or not configured:
        st["reboot_after"] = boot_id()
    if run(["docker", "buildx", "version"], check=False, capture=True, show=False).returncode:
        raise Fail("無法使用 Docker Buildx，請確認 docker-buildx-plugin 安裝成功後重試。")
    if re.search(r'"iptables"\s*:\s*false', daemon):
        raise Fail("/etc/docker/daemon.json 設了 \"iptables\": false：請拿掉。轉進來的連線要靠 Docker 的位址轉換送進容器")


def vtuple(s):
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", s or "")
    return tuple(int(x or 0) for x in m.groups()) if m else None


def vm_versions(st):
    if st.get("reboot_after") and st["reboot_after"] == boot_id():
        say("驅動和 Docker 裝好了，要重新開機才會載入驅動。")
        say(f"開機後從 GPU 伺服器登入 VM 再執行一次（之後的步驟不需要維護連線）：ssh -t tpadmin@{VM_IP} {VM_AGAIN}")
        reboot_now(VM_AGAIN)

    def out(cmd):
        r = run(cmd, check=False, capture=True, show=False)
        return (r.stdout or "").strip() if r.returncode == 0 else ""

    smi = out(["nvidia-smi"])
    if not smi:
        raise Fail("nvidia-smi 失敗：請看 sudo dmesg | grep -i nvidia。VM 開了安全開機時，沒有簽章的驅動模組會被擋下"
                   "（mokutil --sb-state 查看）")
    gpu = out(["nvidia-smi", "--query-gpu=name,driver_version", "--format=csv,noheader"])
    checks = [
        ("GPU 和驅動", gpu, True),
        ("驅動支援的 CUDA（不低於 12.6）", (re.search(r"CUDA Version:\s*([\d.]+)", smi) or [None, ""])[1],
         (vtuple((re.search(r"CUDA Version:\s*([\d.]+)", smi) or [None, ""])[1]) or (0,)) >= (12, 6)),
    ]
    dv = out(["docker", "version", "--format", "{{.Server.Version}}"])
    checks.append(("Docker（26.0.2 以上）", dv, (vtuple(dv) or (0,)) >= (26, 0, 2)))
    cv = out(["docker", "compose", "version", "--short"])
    checks.append(("docker compose", cv, bool(cv)))
    rv = out(["runc", "--version"]).splitlines()[:1]
    rt = vtuple(rv[0] if rv else "") or (0,)
    checks.append(("runc（1.2.8、1.3.3、1.4.0 以上）", rv[0] if rv else "",
                   (1, 2, 8) <= rt < (1, 3) or (1, 3, 3) <= rt < (1, 4) or rt >= (1, 4)))
    nv = out(["nvidia-ctk", "--version"]).splitlines()[:1]
    checks.append(("NVIDIA Container Toolkit（1.17.8 以上）", nv[0] if nv else "",
                   (vtuple(nv[0] if nv else "") or (0,)) >= (1, 17, 8)))
    bad = []
    for what, val, good in checks:
        (ok if good else warn)(f"{what}：{val or '讀不到'}")
        if not good:
            bad.append(what)
    if bad and not yes("有版本不符合 README-IT.md「版本要求」，仍要繼續？", False):
        raise Stop("先更新：" + "、".join(bad))


def check_sha256(v):
    return None if re.fullmatch(r"[0-9a-fA-F]{64}", v) else "要是 64 個十六進位字元（建置用的電腦印出的 SHA-256）"


def ask_moved_file(name, what):
    """問建置用的電腦產生、搬進 VM 的檔案在哪裡，核對 SHA-256，回傳路徑。"""
    home = pwd.getpwnam(os.environ["SUDO_USER"]).pw_dir if os.environ.get("SUDO_USER") else os.path.expanduser("~")
    guess = os.path.join(home, name)
    path = ask(f"{what}的位置", guess if os.path.exists(guess) else None,
               check=lambda v: None if os.path.isfile(v) else "找不到這個檔案")
    want = ask("建置用的電腦印出的 SHA-256", check=check_sha256).lower()
    say("計算 SHA-256…")
    if sha256_file(path) != want:
        raise Fail(f"{path} 的 SHA-256 和建置用的電腦印出的不同：檔案可能不完整或被改過，請重新搬一次")
    ok("SHA-256 相同")
    return path


def check_base_gpu():
    # Same local-only base image on every retry, with no data mounts and no external network.
    cmd = ["docker", "run", "--rm", "--pull=never", "--gpus", "all", "--network", "none",
           "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
           "--user", "65534:65534", "--tmpfs", "/tmp:rw,nosuid,nodev,mode=1777,size=256m",
           "-e", "HOME=/tmp"]
    run(cmd + ["--entrypoint", "nvidia-smi", "tp-gpu-base:latest", "-L"])
    probe = ("import torch; "
             "x = torch.ones(4, device='cuda'); "
             "v = (x * 2).sum().item(); "
             "print('PyTorch CUDA OK' if v == 8 else 'PyTorch CUDA ERROR'); "
             "raise SystemExit(0 if v == 8 else 1)")
    run(cmd + ["--entrypoint", "/opt/venv/bin/python3", "tp-gpu-base:latest", "-IB", "-c", probe])
    ok("容器中的 GPU 和 PyTorch CUDA 計算均通過")


def load_base_image(test_run):
    path = ask_moved_file("tp-gpu-base.tar.gz", "共用映像檔")
    run(["docker", "load", "-i", path])
    if test_run:
        check_base_gpu()
    say("映像已經載入 Docker。請保留原始映像，直到驗收完成。")


def vm_image(st):
    if tunnel_open():
        raise Stop("請關閉所有維護連線，使用一般管理連線重新進入 VM，從映像檢查繼續")
    if run(["docker", "image", "inspect", "tp-gpu-base:latest"], check=False, capture=True, show=False).returncode == 0:
        say("已經有 tp-gpu-base:latest，重新驗證 GPU 和 PyTorch。")
        check_base_gpu()
        return
    say("在建置用的電腦執行 python3 -I gpu-side.py build，會產生 tp-gpu-base.tar.gz 並印出它的 SHA-256；"
        "把檔案搬進這台 VM（例如從 GPU 伺服器 scp 到 tpadmin 的家目錄）。")
    load_base_image(test_run=True)


def reg_load():
    text = read_text(P(REGISTRY))
    reg = json.loads(text) if text else {}
    reg.setdefault("users", [])
    reg.setdefault("mem_gb", 64)
    reg.setdefault("cpus", 0)            # 每個容器最多用幾個 CPU；0 表示不限制
    reg.setdefault("data", "")
    return reg


def reg_save(reg):
    write_file(REGISTRY, json.dumps(reg, ensure_ascii=False, indent=1, sort_keys=True) + "\n", 0o600)


def service_block(u, data_dir):
    n = u["n"]
    lines = [
        f"  tp-gpu-user{n}:            # {u['name']}",
        "    <<: *tp-gpu",
        "    build:",
        "      context: .",
        "      network: none             # 建置時不能上網",
        "      args:",
        f'        USER_UID: "{u["uid"]}"',
        f"    image: tp-gpu-user{n}:latest",
        f"    container_name: tp-gpu-user{n}",
        f"    hostname: tp-gpu-user{n}",
        "    ports:",
        f'      - "{VM_IP}:{u["port"]}:2222"',
        "    volumes:",
        f"      - /srv/tp-gpu/user{n}/workspace:/workspace",
        f"      - /srv/tp-gpu/user{n}/state:/var/lib/tp-gpu",
        f"      - /srv/tp-gpu/user{n}/keys:/etc/tp-gpu/keys:ro",
        f"      - {EXTRA}:/opt/tp-extra:ro",
    ]
    if data_dir:
        lines.append(f"      - {data_dir}:/data:ro")
    return "\n".join(lines) + "\n"


def compose_text(reg):
    """設定包的 compose.yaml，把 services 換成登記的同事，記憶體上限換成設定的值。"""
    tpl = read_text(os.path.join(KIT, "container", "compose.yaml")) or ""
    head, sep, rest = tpl.partition("\nservices:\n")
    _, sep2, tail = rest.partition("\nnetworks:\n")
    if not sep or not sep2:
        raise Fail("container/compose.yaml 的格式和預期不同（找不到 services: 或 networks:）")
    head = re.sub(r"^(  (?:mem_limit|memswap_limit): )\S+", rf"\g<1>{reg['mem_gb']}g", head, flags=re.M)
    if reg.get("cpus"):
        line = f"  cpus: {reg['cpus']}".ljust(32) + "# 每個容器最多用幾個 CPU（gpu-side.py 設定）\n"
        head = re.sub(r"^(?=  mem_limit: )", lambda m: line, head, count=1, flags=re.M)
    users = sorted((u for u in reg["users"] if u.get("active")), key=lambda u: u["n"])
    if users:
        body = ("services:\n  # 這一段由 gpu-side.py 依 /srv/tp-gpu/users.json 產生："
                "請用 gpu-side.py 新增或移除同事，不要手動修改。\n"
                + "\n".join(service_block(u, reg.get("data")) for u in users))
    else:
        body = "services: {}                    # 還沒有同事：由 gpu-side.py 新增\n"
    return head + "\n" + body + "\nnetworks:\n" + tail


def ask_mem(default):
    total = meminfo_gib()
    return int(ask(f"每個容器的記憶體上限（GB；這台 VM 有 {total} GB，容器的 /tmp、/home 也算在裡面）", default,
                   check=lambda v: None if v.isdigit() and 1 <= int(v) <= max(1, total) else
                   f"要是 1 到 {max(1, total)} 之間的整數"))


def vm_build(st):
    reg = reg_load()
    say("接下來會：")
    say(f"  - 把 container/ 的檔案放到 {BUILD}（只有 root 能修改），建立加裝套件用的 {EXTRA}")
    say(f"  - 寫入 /etc/default/tp-gpu-firewall（JUMP_IP={HOST_VM_IP}），套用 VM 的防火牆")
    say("  - 安裝 tp-gpu.service、tp-gpu-firewall.timer（每分鐘檢查防火牆和容器）")
    if not yes("執行？"):
        raise Stop("選擇先不執行")
    export_data_reset(reg)              # 只在 GPU 角色包：/data 登記在指定資料夾的位置時先改成不掛
    install_container_files()
    reg["mem_gb"] = ask_mem(reg["mem_gb"] if reg["users"] else max(8, min(64, meminfo_gib() - 4)))
    reg_save(reg)
    write_file(f"{BUILD}/compose.yaml", compose_text(reg))
    write_file("/etc/default/tp-gpu-firewall", f"JUMP_IP={HOST_VM_IP}\n")
    run(["sh", P(f"{BUILD}/firewall.sh"), "apply"])
    run(["sh", P(f"{BUILD}/firewall.sh"), "status"])
    install_units()
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", "--now", "tp-gpu-firewall.timer"])
    if any(u.get("active") for u in reg["users"]):
        run(["systemctl", "enable", "tp-gpu.service"])
        run(["systemctl", "restart", "tp-gpu.service"])


def install_container_files():
    """把設定包 container/ 的檔案放到 BUILD（compose.yaml 另外產生），回傳有改的檔案。"""
    mkdir("/srv/tp-gpu")
    mkdir(BUILD)
    mkdir(BUILD + "/systemd")
    mkdir(EXTRA)
    changed = []
    for rel in CONTAINER_FILES:
        src = os.path.join(KIT, "container", rel)
        if rel != "compose.yaml" and install_file(src, f"{BUILD}/{rel}", 0o755 if os.access(src, os.X_OK) else 0o644):
            changed.append(rel)
    return changed


def install_units():
    """安裝 systemd 的服務檔，回傳有改的。"""
    changed = []
    for u in UNITS:
        if install_file(os.path.join(KIT, "container", "systemd", u), f"/etc/systemd/system/{u}"):
            changed.append(u)
    return changed


def uid_used(uid):
    try:
        pwd.getpwuid(uid)
        return True
    except KeyError:
        return False


def compose(*args):
    if args[:1] == ("up",):
        # Direct single-container starts do not run the systemd ExecStartPre.
        run(["python3", "-I", P(f"{BUILD}/check-containers.py"), "--before-start"], cwd=P(BUILD))
    return run(["docker", "compose", *args], cwd=P(BUILD))


def start_container(n):
    if tunnel_open():
        raise Fail("請先退出維護連線，從一般管理連線重試。")
    svc = f"tp-gpu-user{n}"
    compose("build", svc)
    if service_active("tp-gpu.service"):
        compose("up", "-d", svc)
        run(["python3", "-I", P(f"{BUILD}/check-containers.py"), "--stop"], cwd=P(BUILD))
    else:
        run(["systemctl", "enable", "tp-gpu.service"])
        run(["systemctl", "start", "tp-gpu.service"])     # 先套用防火牆，再啟動容器，再檢查


def key_line(u):
    if not u.get("active"):
        return ""
    if not valid_name(u["name"]) or not _ED25519(u["key"]):
        raise Fail("帳號或公鑰格式不符。")
    return f"{u['key']} tp:{u['name']}\n"


def write_keys(u):
    """The whole keys directory is mounted read-only; replace the file atomically."""
    return write_file(f"/srv/tp-gpu/user{u['n']}/keys/authorized_keys", key_line(u), 0o644)


def verify_container_access(u):
    """Check that the container can serve interactive SSH and that forwarding stays disabled."""
    if not u.get("active") or read_text(P(f"/srv/tp-gpu/user{u['n']}/keys/authorized_keys")) != key_line(u):
        raise Fail("容器的授權金鑰與登記資料不符，暫不發開通碼。")
    if vm_kit_pending() or tunnel_open():
        raise Fail("版本未套用或維護通道還開著，不發開通碼。")
    run(["python3", "-I", P(f"{BUILD}/check-containers.py")], cwd=P(BUILD))
    svc = f"tp-gpu-user{u['n']}"
    r = run(["docker", "exec", svc, "/usr/sbin/sshd", "-T", "-f", "/etc/tp-gpu/sshd_config"],
            capture=True, show=False)
    lines = set((r.stdout or "").splitlines())
    expected = {"forcecommand none", "permittty yes", "disableforwarding yes",
                "authorizedkeysfile /etc/tp-gpu/keys/authorized_keys"}
    if not expected <= lines:
        raise Fail("容器的互動登入或轉送設定與本版不符，請先核實容器已更新。")


def read_hostkey(u, wait=0):
    """容器的 SSH 主機金鑰：容器第一次啟動時產生在 state 目錄（重建容器也不會變）。"""
    pub = P(f"/srv/tp-gpu/user{u['n']}/state/ssh_host_ed25519_key.pub")
    for _ in range(wait):
        if os.path.exists(pub):
            break
        time.sleep(1)
    try:
        return ssh_key(read_text(pub) or "")
    except ValueError:
        raise Fail(f"{u['name']} 的容器沒有產生 SSH 主機金鑰（{pub}）：請看 cd {BUILD} && "
                   f"sudo docker compose logs tp-gpu-user{u['n']}") from None


def show_grant(u, reg):
    verify_container_access(u)
    if not u.get("tunnel"):
        raise Fail(f"{u['name']} 還沒有通道金鑰（舊版登記的）：請跳板機的管理員在跳板機上選「登記同事」，"
                   "把產生的申請碼給你，選 1 貼上")
    hk = read_hostkey(u)
    if u.pop("provisioning", False) or u.get("hostkey") != hk:
        if u.get("hostkey") and u["hostkey"] != hk:
            warn(f"{u['name']} 的容器主機金鑰和上次不同（state 目錄被清過？）：跳板機的管理員要貼上這個新的開通碼，"
                 "產生新的連線碼給對方，才連得上")
        u["hostkey"] = hk
        reg_save(reg)
    code_show("GRANT", {"name": u["name"], "key": u["key"], "tunnel": u["tunnel"], "server": SERVER,
                        "port": u["port"], "hostkey": hk, "user": CONTAINER_USER}, "跳板機的管理員；經 Switch 的同事，先給 Switch 的管理員登記")
    say("接下來看這位同事走哪條路線（跳板機的管理員給申請碼時會說）：")
    say("  - 直連：直接交給跳板機的管理員，在跳板機上選「開通同事」貼上，會產生連線碼給"
        f" {u['name']}。你不用直接和 {u['name']} 交換代碼。")
    say("  - 經 Switch：先交給 Switch 的管理員，在 Switch 上執行 gpu-side.py，選「登記同事」貼上（登記跳板機的通道金鑰）；"
        "登記好後再轉給跳板機的管理員。")


def vm_add():
    if tunnel_open():
        raise Fail("請先退出維護連線，再開通帳號。")
    if not os.path.isdir(P(BUILD)):
        raise Fail("還沒完成這台的設定步驟")
    data = code_read("APPLY", "貼上申請碼（直接按 Enter 回到選單）：")
    if not data:
        return
    reg = reg_load()
    name, key, tunnel = data["name"], data["key"], data["tunnel"]
    if tunnel == key:
        raise Fail("申請碼裡的通道金鑰和同事的金鑰相同：請跳板機的管理員用這一版的 claude-side.py 重新產生申請碼")
    for u in reg["users"]:
        if key in (u["key"], u.get("tunnel")) and u["name"] != name:
            raise Fail(f"這把公開金鑰已經登記在 {u['name']} 名下：同一把金鑰不能登記兩個名稱，請確認沒有貼錯")
        if tunnel in (u["key"], u.get("tunnel")) and u["name"] != name:
            raise Fail(f"這把通道金鑰已經登記在 {u['name']} 名下：每位同事的通道金鑰都不同，請確認沒有貼錯")
    u = next((x for x in reg["users"] if x["name"] == name), None)
    if vm_kit_pending():
        # The registry and generated Compose file are separate atomic writes. Allow only the
        # previous exact template for this pending identity, never edits or another release.
        dst = f"{BUILD}/compose.yaml"
        prior = dict(reg, users=[x for x in reg["users"] if x is not u])
        if (not u or not u.get("active") or not u.get("provisioning")
                or (u.get("key"), u.get("tunnel")) != (key, tunnel)
                or os.path.islink(P(dst)) or vm_kit_pending(prior)):
            raise Fail("請先完成選單 12 的設定更新並核對環境。")
        say("上次開通在寫入容器設定前中斷，已核對原申請碼及先前設定，繼續寫入。")
        write_file(dst, compose_text(reg))
    if u and u.get("active"):
        if u.get("provisioning") or not u.get("hostkey"):
            if (u["key"], u.get("tunnel")) != (key, tunnel):
                raise Fail("有尚未完成的開通。請先核對身分，再貼回原申請碼，不會替換金鑰。")
            say("繼續原帳號的開通，沿用原來的連線埠和工作目錄。")
            write_keys(u)
            svc = f"tp-gpu-user{u['n']}"
            live = run(["docker", "ps", "--filter", "name=^/" + svc + "$", "--format", "{{.Names}}"],
                       capture=True, show=False)
            if svc not in (live.stdout or "").splitlines():
                start_container(u["n"])
            read_hostkey(u, wait=60)
            show_grant(u, reg)
            return
        if u["key"] == key:
            if write_keys(u):
                warn(f"{name} 容器的 authorized_keys 和登記的不同，已經重新寫入")
            if u.get("tunnel") != tunnel:
                why = "跳板機換了通道金鑰" if u.get("tunnel") else "記下跳板機的通道金鑰（上一版登記的同事沒有）"
                u["tunnel"] = tunnel
                reg_save(reg)
                ok(f"{name} 已經有容器了（{u['port']} 埠），不用重建；{why}。下面是新的開通碼：")
            else:
                ok(f"{name} 已經有容器了（{u['port']} 埠）。再印一次開通碼：")
            show_grant(u, reg)
            return
        warn(f"{name} 已經登記了另一把金鑰（指紋 {fingerprint(u['key'])}）。")
        if not yes(f"換成這把新的（指紋 {fingerprint(key)}）？同一個人換金鑰時才選 y；不同的人請用另一個名稱", False):
            say("沒有變更。")
            return
        u.update(key=key, tunnel=tunnel)
        reg_save(reg)
        write_keys(u)
        ok("已經換成新的金鑰，新的連線立即生效（舊的金鑰不能再登入容器）。開通碼也跟著變了：")
        show_grant(u, reg)
        return
    if u:
        say(f"以前有 {name} 的容器，檔案還在 /srv/tp-gpu/user{u['n']}。")
        if not yes(f"恢復這個容器（{u['port']} 埠），沿用原本的檔案？"):
            return
        u.update(key=key, tunnel=tunnel, active=True)
    else:
        n = next((i for i in range(1, PORT_LAST - PORT_FIRST + 2)
                  if i not in {x["n"] for x in reg["users"]} and not uid_used(UID_BASE + i)
                  and not os.path.exists(P(f"/srv/tp-gpu/user{i}"))), None)
        if n is None:
            raise Fail(f"{PORT_FIRST}–{PORT_LAST} 的埠都用完了")
        u = {"n": n, "name": name, "key": key, "tunnel": tunnel, "port": PORT_FIRST + n - 1, "uid": UID_BASE + n,
             "active": True}
        say(f"{name}：容器 tp-gpu-user{n}，{u['port']} 埠，UID {u['uid']}，檔案在 /srv/tp-gpu/user{n}")
        if not yes("建立？"):
            return
        reg["users"].append(u)
    base, uid = f"/srv/tp-gpu/user{u['n']}", u["uid"]
    mkdir(base)
    mkdir(f"{base}/workspace", 0o750, uid, uid)
    mkdir(f"{base}/state", 0o700, uid, uid)
    mkdir(f"{base}/keys")
    write_keys(u)
    u["provisioning"] = True
    reg_save(reg)
    write_file(f"{BUILD}/compose.yaml", compose_text(reg))
    start_container(u["n"])
    read_hostkey(u, wait=60)
    ok(f"{name} 的容器 tp-gpu-user{u['n']} 已經啟動")
    show_grant(u, reg)


def pick_user(reg, prompt):
    users = [u for u in reg["users"] if u.get("active")]
    if not users:
        say("（還沒有同事）")
        return None
    names = [u["name"] for u in users]
    say("同事：" + "、".join(names))
    name = ask(prompt + "（直接按 Enter 取消）", "", empty_ok=True, check=lambda v: None if v in names else "沒有這個名稱")
    return next((u for u in users if u["name"] == name), None)


def vm_remove():
    reg = reg_load()
    u = pick_user(reg, "要移除誰")
    if not u or not yes(f"停止並移除 {u['name']} 的容器？檔案會留在 /srv/tp-gpu/user{u['n']}"):
        return
    export_close(reg, u)                # 只在 GPU 角色包：先關閉指定資料夾（還掛著就停在這裡，容器和檔案都不動）
    u["active"] = False
    write_keys(u)
    svc = f"tp-gpu-user{u['n']}"
    compose("stop", svc)
    compose("rm", "-f", svc)
    reg_save(reg)
    write_file(f"{BUILD}/compose.yaml", compose_text(reg))
    if not any(x.get("active") for x in reg["users"]):
        run(["systemctl", "disable", "tp-gpu.service"])
    if yes(f"也刪除 {u['name']} 的檔案（/srv/tp-gpu/user{u['n']}，包括 workspace）？", False):
        shutil.rmtree(P(f"/srv/tp-gpu/user{u['n']}"))
        reg["users"].remove(u)
        reg_save(reg)
        run(["docker", "image", "rm", f"{svc}:latest"], check=False)
        ok("已刪除")
    say(f"也請 Switch 的管理員移除 {u['name']}（Switch 上的 gpu-side.py 選「移除同事」：刪掉他的通道金鑰）；"
        "跳板機的管理員還沒移除的話，也請對方在跳板機上移除（停掉他的通道）。")
    say("（只走直連的同事沒有在 Switch 登記過，不用請 Switch 的管理員移除）")


def vm_list():
    reg = reg_load()
    if not reg["users"]:
        say("（還沒有同事）")
        return
    r = run(["docker", "ps", "-a", "--filter", "name=tp-gpu-user", "--format", "{{.Names}}\t{{.Status}}"],
            check=False, capture=True, show=False)
    status = dict(line.split("\t", 1) for line in (r.stdout or "").splitlines() if "\t" in line)
    states = container_states([f"tp-gpu-user{u['n']}" for u in active_users(reg)])
    for u in sorted(reg["users"], key=lambda x: x["n"]):
        svc = f"tp-gpu-user{u['n']}"
        state = status.get(svc, "沒有容器") if u.get("active") else "已移除（檔案保留）"
        say(f"  {u['name']:<16} {svc:<14} {u['port']} 埠  UID {u['uid']}  {state}")
        st = states.get(svc) if u.get("active") else None
        if st and st["running"]:
            progs = programs(svc)
            if progs:
                say(f"      有程式在跑：{programs_text(progs)}")
            if stale(reg, st):
                say("      新的設定還沒生效：要重新啟動（選「重新啟動容器」）")
    rec = extra_record()
    say("加裝的 Python 套件：" + (f"{extra_summary(rec)}（{rec.get('installed', '?')} 裝的）" if rec else "沒有"))
    if extra_stale(rec):
        warn("加裝的套件是照舊的共用映像打包的：建議清掉，或在建置用的電腦照新映像重新打包，再裝一次")


def vm_grant_again():
    reg = reg_load()
    u = pick_user(reg, "誰的開通碼")
    if u:
        show_grant(u, reg)


def vm_status():
    run(["sh", P(f"{BUILD}/firewall.sh"), "status"], check=False)
    run(["python3", "-I", P(f"{BUILD}/check-containers.py")], check=False, cwd=P(BUILD))
    for unit in ("tp-gpu.service", "tp-gpu-firewall.timer"):
        (ok if service_active(unit) else warn)(f"{unit}：{'執行中' if service_active(unit) else '沒有在執行'}")


def vm_update_image():
    say("換新的共用映像：載入建置用的電腦產生的映像，重建每位同事的映像，再重新啟動容器"
        "（會先列出哪些容器有程式在跑，讓你選）。workspace 會保留。")
    if not yes("繼續？", False):
        return
    load_base_image(test_run=False)     # check-containers 會停掉 compose 以外用 tp-gpu 映像的容器，所以不另外試跑
    reg = reg_load()
    rec = extra_record()
    clear = False
    if extra_stale(rec):
        say(f"加裝的套件（{extra_summary(rec)}）是照舊的共用映像打包的，和新映像可能不合。")
        say("已經加進 requirements.txt 的，新映像裡就有；其他還要用的，請在建置用的電腦選 2，照新映像重新打包，再裝一次。")
        clear = yes("清掉這些加裝的套件？（建議）")
    if active_users(reg):
        compose("build")
        mark_restart(reg)
        restart_containers("新的映像", before_all=extra_clear if clear else None)
    if clear and extra_record():
        old = old_base_containers(reg)
        if old:
            warn(f"{'、'.join(old)} 的容器還在用舊的映像，加裝的套件先留著。之後在選單選「重新啟動容器」，"
                 "每個容器都換成新的映像以後，會再問一次要不要清掉。")
        else:
            extra_clear()
    run(["docker", "image", "prune", "-f"])     # 換下來的舊映像沒有名稱了，不刪會一直佔著磁碟（還有容器在用的不會刪）
    ok("已換成新的共用映像")


# ---- 重新啟動容器：先列出哪些容器有程式在跑 ----
def active_users(reg):
    return sorted((u for u in reg["users"] if u.get("active")), key=lambda u: u["n"])


def programs(svc):
    """容器裡在跑的程式（不算 init 和 sshd）：[(已執行多久, 指令)]。容器沒有在執行時回傳 None。"""
    r = run(["docker", "top", svc, "-eo", "pid,etime,args"], check=False, capture=True, show=False)
    if r.returncode != 0:
        return None
    progs = []
    for line in (r.stdout or "").splitlines()[1:]:
        parts = line.split(None, 2)
        if len(parts) == 3 and not re.match(r"(\S*/)?(docker-init|tini|sshd)\b", parts[2]):
            progs.append((parts[1], parts[2]))
    return progs


def programs_text(progs):
    """例如「python train.py（已執行 03:12:45），另外還有 2 個程式」：優先列不是 shell 的那一個。"""
    wrappers = ("bash", "sh", "dash", "nohup", "setsid", "sleep", "timeout", "tee", "cat", "tail")
    etime, args = next((p for p in progs if os.path.basename(p[1].split()[0]) not in wrappers), progs[0])
    if len(args) > 70:
        args = args[:69] + "…"
    more = f"，另外還有 {len(progs) - 1} 個程式" if len(progs) > 1 else ""
    return f"{args}（已執行 {etime}）{more}"


def container_states(svcs):
    """{容器名稱: {running, started（這次啟動的時間，秒）, image, mounts（容器裡的掛載點）}}；沒有這個容器的不列。"""
    if not svcs:
        return {}
    r = run(["docker", "container", "inspect", *svcs], check=False, capture=True, show=False)
    try:
        data = json.loads(r.stdout or "[]")
    except ValueError:
        return {}
    out = {}
    for c in data if isinstance(data, list) else []:
        if not isinstance(c, dict):
            continue
        state = c.get("State") or {}
        try:
            started = calendar.timegm(time.strptime(state["StartedAt"][:19], "%Y-%m-%dT%H:%M:%S"))
        except (KeyError, TypeError, ValueError):
            started = 0
        out[str(c.get("Name") or "").lstrip("/")] = {
            "running": bool(state.get("Running")), "started": started,
            "image": c.get("Image") or "", "mounts": {m.get("Destination") for m in c.get("Mounts") or []}}
    return out


def mark_restart(reg):
    """記下現在的時間：在這之前啟動、還在執行的容器，要重新啟動才會用新的設定（「列出同事和容器」會標出來）。
    重新啟動時 docker compose 會依新的設定重建容器，所以之後啟動的都已經是新的設定。"""
    reg["restart_after"] = int(time.time())
    reg_save(reg)


def stale(reg, st):
    return bool(st and st["running"] and st["started"] < reg.get("restart_after", 0))


def image_layers(image):
    r = run(["docker", "image", "inspect", "-f", "{{json .RootFS.Layers}}", image], check=False, capture=True,
            show=False)
    try:
        v = json.loads(r.stdout) if r.returncode == 0 else None
    except ValueError:
        v = None
    return v if isinstance(v, list) and all(isinstance(x, str) for x in v) else None


def base_layers():
    """共用映像每一層的內容雜湊：docker save / load 之後不變，用來確認兩台的 tp-gpu-base 是同一個。"""
    return image_layers("tp-gpu-base:latest")


def extra_stale(rec):
    """加裝的套件是照另一個（舊的）共用映像打包的？"""
    return bool(rec) and rec.get("base_layers") != base_layers()


def offer_extra_clear(reg):
    """換了共用映像、每個容器都用新的映像以後：照舊映像打包的加裝套件，問要不要清掉。"""
    if not extra_stale(extra_record()) or old_base_containers(reg):
        return
    say("加裝的套件是照舊的共用映像打包的，現在每個容器都用新的映像，可能不合。")
    if yes("清掉這些加裝的套件？（還要用的，請在建置用的電腦照新映像重新打包，再裝一次）"):
        extra_clear()


def old_base_containers(reg):
    """還在用舊的共用映像執行的容器（回傳同事的名稱）。"""
    layers = base_layers() or []
    users = active_users(reg)
    states = container_states([f"tp-gpu-user{u['n']}" for u in users])
    old = []
    for u in users:
        st = states.get(f"tp-gpu-user{u['n']}")
        if st and st["running"]:
            img = image_layers(st["image"])
            if img is None or img[:len(layers)] != layers:
                old.append(u["name"])
    return old


def busy_idle(users):
    """把同事的容器分成有程式在跑的 [(同事, 程式)] 和沒有的 [(同事, 程式或 None)]。"""
    busy, idle = [], []
    for u in users:
        progs = programs(f"tp-gpu-user{u['n']}")
        (busy if progs else idle).append((u, progs))
    return busy, idle


def say_busy(busy, idle):
    say("有程式在跑的容器：")
    for u, progs in busy:
        say(f"  {u['name']}（tp-gpu-user{u['n']}）：{programs_text(progs)}")
    if idle:
        say("沒有程式在跑：" + "、".join(u["name"] for u, _ in idle))


def restart_containers(what, before_all=None):
    """重新啟動容器，讓 what 生效：先列出哪些容器有程式在跑（重新啟動會中斷），讓管理員選全部、只重新啟動沒有
    程式在跑的，或先不要。before_all：全部重新啟動之前要先做的事。回傳有沒有重新啟動任何容器。"""
    users = active_users(reg_load())
    if not users or not service_active("tp-gpu.service"):
        if before_all:              # 容器都停著：下次啟動時就用新的設定
            before_all()
        return False
    if tunnel_open():
        raise Fail("維護連線未關閉，不能重新啟動容器。")
    if what:
        say(f"要重新啟動容器，{what}才會生效。")
    say("重新啟動會中斷容器裡在跑的程式（workspace 的檔案會留著）。")
    busy, idle = busy_idle(users)
    if not busy:
        say("現在每個容器都沒有程式在跑（重新啟動只會讓 tp 的連線斷一下，同事下次執行 tp 時會重新連上）。")
        c = "1" if yes("重新啟動所有容器？") else "3"
    else:
        say_busy(busy, idle)
        opts = [("1", "全部重新啟動（上面列出的程式會中斷，請先通知同事）")]
        if idle:
            opts.append(("2", "只重新啟動沒有程式在跑的容器"))
        opts.append(("3", "先不要"))
        c = choose("要怎麼做？（直接按 Enter 表示先不要）", opts)
    if c == "1":
        if before_all:
            before_all()
        run(["systemctl", "restart", "tp-gpu.service"])
        ok("所有容器都重新啟動了")
        return True
    if c == "2":
        compose("up", "-d", "--force-recreate", *[f"tp-gpu-user{u['n']}" for u, _ in idle])
        run(["python3", "-I", P(f"{BUILD}/check-containers.py"), "--stop"], cwd=P(BUILD))
        ok("重新啟動了：" + "、".join(u["name"] for u, _ in idle))
        say("、".join(u["name"] for u, _ in busy) + " 的容器還沒有：程式跑完後，在選單選「重新啟動容器」。")
        return True
    say("先不重新啟動：之後在選單選「重新啟動容器」（或 VM 重新開機）時才會生效。")
    return False


def vm_restart():
    reg = reg_load()
    users = active_users(reg)
    if not users:
        say("（還沒有同事）")
        return
    if not service_active("tp-gpu.service"):
        say("tp-gpu.service 沒有在執行：容器都停著。")
        if yes("啟動所有容器？"):
            offer_extra_clear(reg)
            run(["systemctl", "start", "tp-gpu.service"])
        return
    states = container_states([f"tp-gpu-user{u['n']}" for u in users])
    todo = [u["name"] for u in users if stale(reg, states.get(f"tp-gpu-user{u['n']}"))]
    if todo:
        say("新的設定還沒生效的容器：" + "、".join(todo))
    if restart_containers("新的設定" if todo else ""):
        run(["docker", "image", "prune", "-f"])
        offer_extra_clear(reg)


def vm_kit_pending(expected_reg=None):
    """VM 裝的容器設定、systemd 服務檔、compose.yaml 和這份設定包的不同嗎？"""
    files = [(os.path.join(KIT, "container", rel), f"{BUILD}/{rel}") for rel in CONTAINER_FILES if rel != "compose.yaml"]
    files += [(os.path.join(KIT, "container", "systemd", u), f"/etc/systemd/system/{u}") for u in UNITS]
    if any(read_text(P(dst)) != read_text(src) for src, dst in files):
        return True
    return read_text(P(f"{BUILD}/compose.yaml")) != compose_text(reg_load() if expected_reg is None else expected_reg)


def vm_kit():
    reg = reg_load()
    export_data_conflict(reg)           # 只在 GPU 角色包：/data 還用著指定資料夾的位置時先停下來（什麼都還沒裝）
    say(f"把這個資料夾（{KIT}）container/ 裡的檔案裝到 {BUILD} 和 /etc/systemd/system，重新產生 compose.yaml。")
    say("容器的設定有改時，重建每位同事的映像，再重新啟動容器（會先列出哪些容器有程式在跑，讓你選）。")
    if not yes("執行？"):
        return
    before = {f: read_text(P(f"{BUILD}/{f}")) for f in REBUILD_FILES | {"compose.yaml"}}
    changed = install_container_files()
    units = install_units()
    if units:
        run(["systemctl", "daemon-reload"])
    if write_file(f"{BUILD}/compose.yaml", compose_text(reg)):
        changed.append("compose.yaml")
    if not changed and not units:
        ok("和已經裝的相同，不用做什麼")
        return
    ok("更新了：" + "、".join(changed + [f"/etc/systemd/system/{u}" for u in units]))
    if {"firewall.sh", "check-containers.py"} & set(changed):
        say("防火牆和設定檢查的新版本，每分鐘的自動檢查（tp-gpu-firewall.timer）會用上。用新的檢查看一次現在的容器：")
        run(["python3", "-I", P(f"{BUILD}/check-containers.py")], check=False, cwd=P(BUILD))
    # 只差在說明文字（# 開頭的行、行尾的 # 說明）的，映像和容器的設定都一樣：不用重建、不用重新啟動
    real = {f for f in changed if f not in before or no_notes(before[f]) != no_notes(read_text(P(f"{BUILD}/{f}")))}
    notes = sorted((REBUILD_FILES | {"compose.yaml"}) & set(changed) - real)
    if notes:
        say(f"{'、'.join(notes)} 只改了說明文字：不用為它們重建映像或重新啟動容器。")
    rebuild = REBUILD_FILES & real
    if active_users(reg) and (rebuild or "compose.yaml" in real):
        if rebuild:
            compose("build")
        mark_restart(reg)
        if restart_containers("新的設定") and rebuild:
            run(["docker", "image", "prune", "-f"])


# ---- 加裝的 Python 套件 ----
def norm_name(name):
    """套件名稱的正規化（PEP 503）：Scikit_Learn → scikit-learn。"""
    return re.sub(r"[-_.]+", "-", name).lower()


def dist_infos(site):
    """site 目錄裡裝了哪些套件：{正規化的名稱: 版本}（讀 *.dist-info/METADATA 的標頭）。"""
    found = {}
    for d in sorted(os.listdir(site)) if os.path.isdir(site) else []:
        if not d.endswith(".dist-info"):
            continue
        head = {}
        for line in (read_text(os.path.join(site, d, "METADATA")) or "").splitlines():
            if not line:
                break
            k, sep, v = line.partition(": ")
            if sep:
                head.setdefault(k, v.strip())
        if head.get("Name") and head.get("Version"):
            found[norm_name(head["Name"])] = head["Version"]
    return found


def extra_record():
    """目前加裝的套件的紀錄（EXTRA/installed.json，容器裡是 /opt/tp-extra/installed.json）；沒有時回傳 None。"""
    try:
        rec = json.loads(read_text(P(EXTRA + "/installed.json")) or "null")
    except ValueError:
        return None
    return rec if isinstance(rec, dict) and isinstance(rec.get("packages"), dict) else None


def extra_summary(rec):
    req = rec.get("requested") or sorted(rec["packages"])
    return f"{'、'.join(map(str, req))}，連同相依的套件共 {len(rec['packages'])} 個"


def pkgs_text(pkgs):
    return "、".join(f"{k} {v}" for k, v in sorted(pkgs.items()))


def extract_extra(path, dest):
    """解開建置用的電腦打包的加裝套件到 dest，回傳 manifest。只接受 manifest.json 和 site/ 底下的一般檔案、目錄，
    解開後擁有者一律是 root，只有 root 能修改。"""
    try:
        with tarfile.open(path, "r:gz") as tar:
            members = tar.getmembers()
            for m in members:
                parts = m.name.split("/")
                good = (m.name == "manifest.json" and m.isfile()) or (parts[0] == "site" and (m.isfile() or m.isdir()))
                if not good or any(x in ("", ".", "..") for x in parts) or m.mode & ~0o777:
                    raise Fail(f"{path} 裡有不該有的東西（{m.name}）：不是 gpu-side.py build 打包的加裝套件")
            tar.extractall(dest, members=members, **({"filter": "data"} if hasattr(tarfile, "data_filter") else {}))
    except (tarfile.TarError, OSError, EOFError) as e:
        raise Fail(f"{path} 解不開：{e}") from None
    site = os.path.join(dest, "site")
    if not os.path.isdir(site):
        raise Fail(f"{path} 裡沒有 site/：不是 gpu-side.py build 打包的加裝套件")
    for root, _, files in os.walk(site):
        for p, is_dir in [(root, True)] + [(os.path.join(root, f), False) for f in files]:
            if not TEST:
                os.lchown(p, 0, 0)
            os.chmod(p, 0o755 if is_dir or os.lstat(p).st_mode & 0o111 else 0o644)
    try:
        man = json.loads(read_text(os.path.join(dest, "manifest.json")) or "null")
    except ValueError:
        man = None
    if not (isinstance(man, dict) and man.get("format") == 1 and isinstance(man.get("requested"), list)
            and isinstance(man.get("base_layers"), list) and isinstance(man.get("packages"), dict)
            and all(isinstance(k, str) and isinstance(v, str) for k, v in man["packages"].items())):
        raise Fail(f"{path} 的 manifest.json 不對：不是這一版 gpu-side.py build 打包的")
    return man


def vm_extra():
    rec = extra_record()
    say(f"目前加裝的套件（{rec.get('installed', '?')} 裝的）：{extra_summary(rec)}" if rec else "目前沒有加裝的套件。")
    opts = [("1", f"裝新的一份（建置用的電腦產生的 {EXTRA_FILE}，取代目前的）")]
    if rec or os.path.lexists(P(EXTRA + "/site")):
        opts.append(("2", "全部清掉"))
    c = choose("加裝的 Python 套件：要做什麼？（直接按 Enter 取消）", opts)
    if c == "1":
        extra_install()
    elif c == "2" and yes("清掉所有加裝的套件？容器裡在跑的程式，之後才載入這些套件的部分會出錯", False):
        extra_clear()


def extra_install():
    reg = reg_load()
    users = active_users(reg)
    if users and f"{EXTRA}:/opt/tp-extra:ro" not in (read_text(P(f"{BUILD}/compose.yaml")) or ""):
        warn("容器的設定還沒有掛加裝套件的目錄（/opt/tp-extra）：請先在選單選「套用新版的設定包」，"
             "容器重新啟動後才看得到。")
    path = ask_moved_file(EXTRA_FILE, "加裝套件的檔案")
    layers = base_layers()
    if layers is None:
        raise Fail("這台 VM 還沒有 tp-gpu-base:latest：先載入共用映像")
    new = P(EXTRA_NEW)
    shutil.rmtree(new, ignore_errors=True)
    mkdir(EXTRA_NEW, 0o700)
    try:
        man = extract_extra(path, new)
        if man["base_layers"] != layers:
            raise Fail("這一份是照另一個共用映像打包的，和這台 VM 的 tp-gpu-base 不同。請在建置用的電腦重新打包："
                       "那台的 tp-gpu-base 要是搬進這台 VM 的同一個（換過共用映像的話，兩邊都換好再打包）")
        if dist_infos(os.path.join(new, "site")) != man["packages"]:
            raise Fail("檔案裡裝好的套件和它的清單對不上：請在建置用的電腦重新打包")
        old = (extra_record() or {}).get("packages") or {}
        pkgs = man["packages"]
        added = {k: v for k, v in pkgs.items() if k not in old}
        removed = {k: v for k, v in old.items() if k not in pkgs}
        changed = {k: (old[k], v) for k, v in pkgs.items() if k in old and old[k] != v}
        say(f"這一份（{man.get('made', '?')} 打包）：{extra_summary(man)}")
        if added:
            say("  加上：" + pkgs_text(added))
        if changed:
            say("  換版本：" + "、".join(f"{k} {a} → {b}" for k, (a, b) in sorted(changed.items())))
        if removed:
            say("  拿掉：" + pkgs_text(removed))
        if not (added or changed or removed):
            say("  和目前裝的相同。")
        if changed or removed:
            warn("容器裡在跑的程式，如果已經用到要換版本或拿掉的套件，之後才載入的部分可能出錯。")
        if changed:
            say(f"  不想換版本時，在建置用的電腦的 container/{EXTRA_REQ} 寫明版本（例如 lightgbm==4.5.0），重新打包。")
        old_ctr = old_base_containers(reg)
        if old_ctr:
            warn(f"{'、'.join(old_ctr)} 的容器還在用舊的共用映像（還沒重新啟動）：這一份是照新映像打包的，"
                 "它們也看得到，但可能不合。請在選單選「重新啟動容器」。")
        states = container_states([f"tp-gpu-user{u['n']}" for u in users])
        later = [u["name"] for u in users if (st := states.get(f"tp-gpu-user{u['n']}")) and st["running"]
                 and "/opt/tp-extra" not in st["mounts"]]
        if later:
            warn(f"{'、'.join(later)} 的容器是在掛上 /opt/tp-extra 之前啟動的：要重新啟動才看得到加裝的套件。")
        if not yes("換上這一份？", not (changed or removed)):
            say("沒有換。")
            return
        mkdir(EXTRA)
        site = P(EXTRA + "/site")
        if os.path.lexists(site):
            os.rename(site, os.path.join(new, "old-site"))     # 兩次改名之間只有一瞬間：容器不會看到裝到一半的
        os.rename(os.path.join(new, "site"), site)
        write_file(EXTRA + "/installed.json", json.dumps(dict(man, installed=time.strftime("%Y-%m-%d %H:%M")),
                                                         ensure_ascii=False, indent=1, sort_keys=True) + "\n")
    finally:
        shutil.rmtree(new, ignore_errors=True)
    log(f"加裝套件：{pkgs_text(man['packages'])}")
    ok("換好了：容器裡馬上能用，不用重新啟動或重新連線（已經在跑的程式，要重新執行才會用到新加的套件）")
    say(f"{path} 可以刪掉了（rm {shlex.quote(path)}）。")


def extra_clear():
    site = P(EXTRA + "/site")
    if os.path.lexists(site):
        new = P(EXTRA_NEW)
        shutil.rmtree(new, ignore_errors=True)
        mkdir(EXTRA_NEW, 0o700)
        os.rename(site, os.path.join(new, "old-site"))     # 先整個移走：容器一次就看不到整份，不會看到刪到一半的
        shutil.rmtree(new)
    if os.path.exists(P(EXTRA + "/installed.json")):
        os.remove(P(EXTRA + "/installed.json"))
    log("清掉加裝的套件")
    ok("已清掉加裝的套件")


def vm_upgrade():
    if not service_active("tp-gpu.service"):
        need_tunnel()
    say("更新期間 VM 連得到四個安裝套件的網站，所以先停止所有容器（正在跑的任務會中斷）。")
    users = active_users(reg_load())
    if users and service_active("tp-gpu.service"):
        busy, idle = busy_idle(users)
        if busy:
            say_busy(busy, idle)
            say("要等程式跑完的話，這次先回答 n，之後再來更新（「列出同事和容器」也看得到誰有程式在跑）。")
        else:
            say("現在每個容器都沒有程式在跑。")
    if not yes("繼續？", False):
        return
    run(["systemctl", "stop", "tp-gpu.service"])
    if not tunnel_open():
        say("容器服務已停止。請依下列指示開啟維護連線，登入後再次選 7。")
        need_tunnel()
    with AptProxy():
        apt_get("update")
        apt_get("full-upgrade", "-y")
    if os.path.exists(P("/run/reboot-required")):
        say("有核心或驅動的更新，要重新開機。容器先停著，重新開機後會自動啟動。")
        reboot_now(VM_AGAIN)
    loaded = (read_text(P("/sys/module/nvidia/version")) or "").strip()
    if loaded:
        installed = (run(["modinfo", "-F", "version", "nvidia"], check=False, capture=True, show=False).stdout
                     or "").strip()
        if installed and installed != loaded:
            say(f"NVIDIA 驅動更新了（載入的是 {loaded}，裝好的是 {installed}）：不重新開機，容器會用不了 GPU。容器先停著，重新開機後會自動啟動。")
            reboot_now(VM_AGAIN)
    if any(u.get("active") for u in reg_load()["users"]):
        if tunnel_open():
            say("維護通道尚未關閉，容器維持停止。退出此連線後，用一般連線重新登入 VM，選 11 啟動。")
            return
        run(["systemctl", "start", "tp-gpu.service"])
    ok("更新完成")


# ==== VM 的指定資料夾、放入資料（只放進 GPU 角色包；Switch、build 角色包沒有這一段）====
# 指定資料夾：同事的工作資料夾（容器的 /workspace）以 ID 對應掛載（idmapped mount）再掛一次到 EXPORT/userN，
# GPU 管理員（tpadmin）不用 sudo 就能讀寫：磁碟上屬於同事 UID 的檔案從這裡看屬於 tpadmin，tpadmin 新建的檔案
# 存成同事的 UID。掛載、卸載和「這台支不支援」的檢查由 BUILD/tp-gpu-export.py 做，開機時由
# tp-gpu-export@N.service 掛上；users.json 的 "export" 是開啟的登記。容器的設定和掛載都不變。
# 放入資料：把這台 VM 上的資料夾複製到同事專案的 data/<名稱>。先放進容器看不到的暫存區 userN/incoming，
# 核對每個檔案的 SHA-256，再一次改名放進去，並寫下檔案清單 data/.tp-manifest/<名稱>.sha256（算法和 /data 的相同）。
# 來源和同事的資料夾都以 root 開啟，不跟隨符號連結：同事在容器裡建立的連結，不會讓這裡寫到別的地方。
import stat

EXPORT = "/srv/tp-gpu/export"           # 只有 tpadmin 能進入（700）；底下每位同事一個掛載點 userN
EXPORT_OWNER = "tpadmin"
INCOMING = "incoming"                   # /srv/tp-gpu/userN/incoming：放入資料的暫存區（root 700，容器看不到）
CONTAINER_FILES += ["tp-gpu-export.py", "systemd/tp-gpu-export@.service"]
UNITS += ["tp-gpu-export@.service"]
PUT_NAME = r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}"      # 放進 data/ 的資料夾名稱
PUT_RESERVE = 5 * 1024 ** 3                         # 放入以後，磁碟至少還要留下的空間
PUT_DEPTH = 64                                      # 來源最多幾層資料夾
NO_FOLLOW = os.O_NOFOLLOW | os.O_CLOEXEC
PUT_RECORDS = "put"     # 放入記錄：/srv/tp-gpu/userN/keys/put/<專案>/<名稱>.sha256、.source（容器裡唯讀的 /etc/tp-gpu/keys/put/）


def vm_export():
    say(f"指定資料夾：同事的工作資料夾（容器的 /workspace）在這台 VM 上再掛一次，{EXPORT_OWNER} 不用 sudo 就能讀寫"
        f"（{EXPORT}/user<編號>）。兩邊是同一份檔案，改了馬上看得到。預設關閉，逐位同事開啟。")
    c = choose("指定資料夾：要做什麼？（直接按 Enter 取消）", [
        ("1", "開啟某位同事的指定資料夾"),
        ("2", "關閉某位同事的指定資料夾（只卸載，檔案都不動）"),
        ("3", "查看狀態"),
        ("4", "放入資料（把這台 VM 上的資料夾放進同事專案的 data/）"),
    ])
    if c == "1":
        export_open()
    elif c == "2":
        export_close()
    elif c == "3":
        export_status()
    elif c == "4":
        put_data()


def export_point(n):
    return f"{EXPORT}/user{n}"


def export_unit(n):
    return f"tp-gpu-export@{n}.service"


def export_mounts():
    """掛在 EXPORT 或它底下的掛載點（/proc/self/mountinfo 的第 5 欄；空白等字元寫成 \\040 這類八進位）。"""
    out = []
    for line in (read_text(P("/proc/self/mountinfo")) or "").splitlines():
        p = line.split()
        point = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), p[4]) if len(p) > 4 else ""
        if point == EXPORT or point.startswith(EXPORT + "/"):
            out.append(point)
    return out


def export_enabled():
    """啟用了（開機時會掛上）tp-gpu-export@N.service 的 N。"""
    found = set()
    for f in unit_wants(["tp-gpu-export@"]):
        m = re.fullmatch(r"tp-gpu-export@([1-9][0-9]*)\.service", os.path.basename(f))
        if m:
            found.add(int(m.group(1)))
    return found


def export_on(u, mounted=None, enabled=None):
    """u 的指定資料夾有沒有開啟的痕跡：登記開啟、掛著，或開機時會掛上。"""
    mounted = export_mounts() if mounted is None else mounted
    enabled = export_enabled() if enabled is None else enabled
    return bool(u.get("export")) or export_point(u["n"]) in mounted or u["n"] in enabled


def export_holds(path):
    """主機目錄 path 是不是 EXPORT 或在它底下（和 check-containers.py 一樣，看解開符號連結以後的路徑）。"""
    if not path.startswith("/"):
        return False
    root = os.path.realpath(P("/srv/tp-gpu"))
    return os.path.relpath(os.path.realpath(P(path)), root).split(os.sep)[0] == os.path.basename(EXPORT)


def export_bound(reg):
    """執行中的容器裡，還掛著 EXPORT 或它底下目錄的容器名稱（/data 的設定改了、容器還沒重新啟動時會有）。"""
    names = [f"tp-gpu-user{u['n']}" for u in active_users(reg)]
    if not names:
        return []
    r = run(["docker", "container", "inspect", *names], check=False, capture=True, show=False)
    try:
        data = json.loads(r.stdout or "[]")
    except ValueError:
        return []
    out = []
    for c in data if isinstance(data, list) else []:
        if isinstance(c, dict) and (c.get("State") or {}).get("Running") and any(
                isinstance(m, dict) and export_holds(str(m.get("Source") or "")) for m in c.get("Mounts") or []):
            out.append(str(c.get("Name") or "").lstrip("/"))
    return sorted(out)


def export_data_conflict(reg):
    """選 12 換上這一版的檔案以前先看 /data。R2.2.4 以前可以把核准的資料目錄設在 EXPORT 底下；這一版的設定檢查
    （check-containers.py）不讓容器掛載那裡，裝上以後每分鐘的自動檢查會停掉所有容器。登記的資料目錄在 EXPORT
    底下，或執行中的容器還掛著那裡的目錄時 Fail：這時一個檔案都還沒有更新。"""
    data = (reg.get("data") or "").rstrip("/")
    why = f"這一版起 {EXPORT} 留給指定資料夾，容器不能掛載那裡（新的設定檢查會停掉所有容器），所以還沒有更新任何檔案。"
    if export_holds(data):
        raise Fail(f"核准的資料目錄 {data} 在 {EXPORT} 底下：{why}先把資料搬到 /srv/tp-gpu 底下別的名稱"
                   "（例如 /srv/tp-gpu/datasets），選 8 改成新的路徑並重新啟動所有容器，再選 12")
    old = export_bound(reg)
    if old:
        raise Fail(f"{'、'.join(old)} 還掛著 {EXPORT} 底下的資料目錄（/data 的設定改了，容器還沒重新啟動）：{why}"
                   "先選 11 重新啟動這些容器，再選 12")


def export_data_reset(reg):
    """第一次安裝的步驟重做時（已經有登記）：核准的資料目錄在 EXPORT 底下就先改成不掛 /data，並說明怎麼設回去。
    這一步本來就會重新啟動所有容器；留著的話，新的設定檢查會把容器全部停掉，這一步過不去，選單也進不了。"""
    data = (reg.get("data") or "").rstrip("/")
    if not export_holds(data):
        return
    warn(f"核准的資料目錄 {data} 在 {EXPORT} 底下：這一版起 {EXPORT} 留給指定資料夾，容器不能掛載那裡。"
         "先改成不掛 /data；把資料搬到 /srv/tp-gpu 底下別的名稱（例如 /srv/tp-gpu/datasets）以後，在選單選 8 設定新的路徑")
    reg["data"] = ""
    reg_save(reg)
    log(f"核准的資料目錄 {data} 在 {EXPORT} 底下：改成不掛 /data")


def export_open():
    if vm_kit_pending():
        raise Fail("這台裝的檔案和這份設定包不同：先選 12 套用新版的設定包，再開啟指定資料夾")
    reg = reg_load()
    u = pick_user(reg, "開啟誰的指定資料夾")
    if not u:
        return
    n, point, unit = u["n"], export_point(u["n"]), export_unit(u["n"])
    if u.get("export") and point in export_mounts() and n in export_enabled():
        ok(f"{u['name']} 的指定資料夾已經開啟：{point}")
        return
    say(f"開啟後，{EXPORT_OWNER} 不用 sudo 就能讀寫 {point}：{u['name']} 的整個 /workspace，包括程式和每個專案的"
        " outputs/、data/。")
    say("請照規則使用：outputs/、runs/、checkpoints/、wandb/ 可以讀寫；data/ 只用「放入資料」加入新的資料夾；"
        "程式和 .tp/ 只看不改（同事從 Claude 伺服器同步時會蓋過去）。在這裡刪掉的，容器裡也跟著不見，沒有資源回收筒。")
    say("你放進去的檔案，容器裡的程式和 Claude 都讀得到，內容可能被傳至外部服務：只放核准給這位同事用的內容。")
    say(f"裡面的檔案是容器裡的程式產生的，在這裡卻顯示成 {EXPORT_OWNER} 的：只查看和複製。不要在裡面執行 git、make、"
        "python 等會讀取資料夾裡的設定或程式的工具，也不要用 IDE 開啟；要用就先複製到別處、看過內容。")
    say(f"不要用 sudo 改原來的路徑（/srv/tp-gpu/user{n}/workspace）：root 建立的檔案，同事在容器裡改不了。")
    if not yes(f"開啟 {u['name']} 的指定資料夾？", False):
        return
    log(f"開啟 user{n} 的指定資料夾：開始")       # 先記下來：之後不管停在哪一步，紀錄檔裡都查得到
    try:
        u["export"] = True
        reg_save(reg)
        r = run(["systemctl", "enable", unit], check=False)
        if r.returncode == 0:
            r = run(["systemctl", "restart", unit], check=False)
        opened = r.returncode == 0 and point in export_mounts()
        if not opened:
            run(["journalctl", "-u", unit, "-n", "20", "--no-pager", "-o", "cat"], check=False)
    except BaseException:
        # 中途被中斷（Ctrl-C）或指令執行不了：不留下「登記開啟、開機時會掛上」卻沒有確認過的狀態。
        # 先改回關閉再印訊息（export_undo 第一步就改登記；終端機已經不在時，印訊息會失敗）。
        log(f"開啟 user{n} 的指定資料夾沒有完成：改回關閉")
        export_undo(reg, u)
        say()
        warn(f"開啟沒有完成：已經把 {u['name']} 的指定資料夾改回關閉")
        raise
    if opened:
        ok(f"已開啟：{point}（{u['name']} 的 /workspace；重新開機後會自動掛上）")
        log(f"開啟 user{n} 的指定資料夾")
        return
    export_undo(reg, u)
    raise Fail(f"沒有掛上（上面是 {unit} 的紀錄），已經改回關閉。這台 VM 支不支援可以用"
               f" sudo python3 -I {BUILD}/tp-gpu-export.py check 檢查")


def export_undo(reg, u):
    """把 u 的指定資料夾改回關閉：先改登記（登記是關閉時 tp-gpu-export.py 不掛，開機時也一樣），再停用服務；
    還掛著就直接卸載。檔案都不動。"""
    n = u["n"]
    u["export"] = False
    reg_save(reg)
    run(["systemctl", "disable", "--now", export_unit(n)], check=False)
    if export_point(n) in export_mounts():
        run(["python3", "-I", P(f"{BUILD}/tp-gpu-export.py"), "umount", str(n)], check=False)


def export_close(reg=None, u=None):
    """關閉 u 的指定資料夾：改登記、停用服務、卸載，檔案都不動；沒有開啟時什麼都不做。還掛著就 Fail。
    沒給 u 時問要關閉誰（從選單來）。"""
    if u is None:
        reg = reg_load()
        mounted, enabled = export_mounts(), export_enabled()
        users = [x for x in sorted(reg["users"], key=lambda x: x["n"]) if export_on(x, mounted, enabled)]
        if not users:
            say("（沒有開啟的指定資料夾）")
            return
        names = [x["name"] for x in users]
        say("開啟了指定資料夾的同事：" + "、".join(names))
        name = ask("關閉誰的（直接按 Enter 取消）", "", empty_ok=True,
                   check=lambda v: None if v in names else "沒有這個名稱")
        u = next((x for x in users if x["name"] == name), None)
        if not u:
            return
    elif not export_on(u):
        return
    n, point = u["n"], export_point(u["n"])
    export_undo(reg, u)
    if point in export_mounts():
        raise Fail(f"{point} 還掛著：有程式在用這個資料夾時會這樣（例如終端機停在裡面、正在複製）。"
                   "離開以後再關閉一次")
    ok(f"已關閉 {u['name']} 的指定資料夾（{point} 已卸載，檔案都在原來的地方）")
    log(f"關閉 user{n} 的指定資料夾")


def export_status():
    reg = reg_load()
    mounted, enabled = export_mounts(), export_enabled()
    say(f"指定資料夾（{EXPORT}，只有 {EXPORT_OWNER} 能進入）：")
    if not reg["users"]:
        say("  （還沒有同事）")
    for u in sorted(reg["users"], key=lambda x: x["n"]):
        n, point = u["n"], export_point(u["n"])
        flag, on, en, active = bool(u.get("export")), point in mounted, n in enabled, bool(u.get("active"))
        if not (flag or on or en):
            if active:
                say(f"  {u['name']:<16} 關閉")
        elif flag and on and en and active:
            say(f"  {u['name']:<16} 開啟：{point}")
        else:
            why = [w for w, bad in (("同事已經移除", not active), ("登記的是關閉", not flag), ("沒有掛著", not on),
                                    ("開機時不會掛上", not en)) if bad]
            warn(f"{u['name']}：指定資料夾的狀態不一致（{'、'.join(why)}）："
                 + ("選 1 再開啟一次，或選 2 關閉" if active else "選 2 關閉"))
    known = {export_point(u["n"]) for u in reg["users"]}
    for p in mounted:
        if p not in known:
            warn(f"{p} 掛著，但不是登記的同事的指定資料夾：不是這個選單掛的，請確認")


def export_remove_items():
    """移除這台的 tp 設定時的第一項：停用每位同事的指定資料夾、卸載，再刪掉空的掛載點和放入資料的暫存區。
    還掛著就停下來（Fail），後面的項目都不做。"""
    base = "/srv/tp-gpu"
    users = sorted(n for n in (os.listdir(P(base)) if os.path.isdir(P(base)) else []) if re.fullmatch(r"user\d+", n))
    staging = [f"{base}/{u}/{INCOMING}" for u in users if os.path.lexists(P(f"{base}/{u}/{INCOMING}"))]
    points, links = export_mounts(), unit_wants(["tp-gpu-export@"])
    if not (points or links or staging or os.path.lexists(P(EXPORT))):
        return []

    def remove():
        for unit in sorted({os.path.basename(f) for f in links}):
            run(["systemctl", "disable", "--now", unit], check=False)
        for p in sorted(export_mounts(), key=len, reverse=True):
            run(["umount", p], check=False)
        left = export_mounts()
        if left:
            raise Fail(f"{'、'.join(left)} 還掛著：有程式在用時會這樣（例如終端機停在裡面）。離開以後再移除一次；"
                       "還沒刪任何檔案")
        for f in unit_wants(["tp-gpu-export@"]):
            rm_path(f)
        for d in staging:
            rm_path(d)
        if os.path.isdir(P(EXPORT)) and not os.path.islink(P(EXPORT)):
            for name in sorted(os.listdir(P(EXPORT))):
                if re.fullmatch(r"user\d+", name):
                    rmdir_empty(f"{EXPORT}/{name}")
        if os.path.lexists(P(EXPORT)) and not rmdir_empty(EXPORT):
            warn(f"{EXPORT} 裡還有別的檔案（不是 tp 放的），留著")
    label = (f"指定資料夾：{'、'.join(points) + ' 先卸載，' if points else ''}停用 tp-gpu-export@ 服務，"
             f"刪掉空的掛載點 {EXPORT}" + ("和放入資料的暫存區 user*/incoming" if staging else "")
             + "（同事的檔案不動）")
    return [(label, remove, None)]


# ---- 放入資料 ----
def put_bad_name(name):
    """不能放進檔案清單的檔名（sha256sum 會改寫含反斜線、換行的檔名，清單就對不上）：回傳原因，可以用時回傳空字串。"""
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return "不是 UTF-8 的檔名"
    if "\\" in name or any(ord(c) < 32 or 127 <= ord(c) < 160 for c in name):
        return "含反斜線、換行或其他控制字元"
    return ""


def put_norm(v):
    """完整路徑去掉 .、.. 和多餘的 /（normpath 會留下開頭的 //，這裡也併成一個）；不是完整路徑時回傳空字串。"""
    return "/" + os.path.normpath(v).lstrip("/") if v.startswith("/") else ""


def put_home():
    """EXPORT_OWNER 的家目錄（這台沒有這個帳號時是 /home/<名稱>）。"""
    try:
        return put_norm(pwd.getpwnam(EXPORT_OWNER).pw_dir) or f"/home/{EXPORT_OWNER}"
    except KeyError:
        return f"/home/{EXPORT_OWNER}"


def put_source(v, home=None, where="這台 VM ", who=EXPORT_OWNER):
    """「放入資料」的來源：這台 VM 上已經存在的資料夾（它和上層都不是符號連結），不能是 /、系統的目錄、
    EXPORT_OWNER 的家目錄本身（少打一層時，.ssh、指令紀錄都會進到容器）、名稱以 . 開頭的資料夾或在它裡面
    （.ssh、.config 這類）、同事的檔案或 tp 的設定。回傳錯誤訊息，可以用時回傳 None。
    GPU 伺服器上的 put 也用這個檢查來源：home 是執行的人的家目錄，where、who 是訊息裡的「這台」和「誰的家目錄」。"""
    p = put_norm(v)
    home = home or put_home()
    if not p or put_bad_name(p):
        return f"要是{where}上資料夾的完整路徑，例如 {home}/ecg-v2"
    if p == "/" or re.match(r"/(proc|sys|dev|run)(/|$)", p):
        return "不能是 / 或系統的虛擬目錄（/proc、/sys、/dev、/run）"
    if re.match(r"/(etc|root|boot|usr|s?bin|lib(32|64|x32)?)(/|$)", p) or re.match(r"/var(/(?!tmp/).*)?$", p):
        return "不能是系統的目錄（/etc、/root、/usr、/var 等；/var 裡只有 /var/tmp 底下的資料夾可以）"
    if p == home or home.startswith(p + "/"):
        return (f"不能是{cjk_gap(who)}{' ' if who.isascii() else ''}的家目錄或它的上層：請給裡面放資料的那個資料夾，"
                f"例如 {home}/ecg-v2")
    real = os.path.realpath(P(p))
    if not os.path.isdir(P(p)) or real != os.path.join(os.path.realpath(P("/")), p.lstrip("/")):
        return "要是已經存在的資料夾，它和上層都不能是符號連結"
    root = "/srv/tp-gpu"
    if root.startswith(p + "/") or p == root:
        return f"不能是 {root} 或它的上層"
    first = p[len(root) + 1:].split("/")[0] if p.startswith(root + "/") else None
    if first is not None and (first.startswith(".") or re.fullmatch(r"user\d+|export|build|extra(-new)?|users\.json.*",
                                                                     first)):
        return f"不能是 {root}/{first} 裡的資料夾（同事的檔案或 tp 的設定）"
    if any(part.startswith(".") for part in p.split("/")):
        return "不能是名稱以 . 開頭的資料夾，也不能在這種資料夾裡（.ssh、.config、.cache 這類放的是設定和金鑰）：請把資料放在一般的資料夾"
    return None


def put_projects(ws):
    """工作資料夾 ws 裡 tp 同步過的專案：有 .tp/origin 的資料夾（不算符號連結和 .tp-cache）。"""
    try:
        names = sorted(os.listdir(P(ws)))
    except OSError:
        return []
    out = []
    for name in names:
        d = P(f"{ws}/{name}")
        dot = os.path.join(d, ".tp")
        if (name != ".tp-cache" and not put_bad_name(name) and not os.path.islink(d) and os.path.isdir(d)
                and not os.path.islink(dot) and os.path.isdir(dot)
                and not os.path.islink(os.path.join(dot, "origin")) and os.path.isfile(os.path.join(dot, "origin"))):
            out.append(name)
    return out


def put_size(b):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if b < 1024:
            return f"{b} {unit}" if unit == "B" else f"{b:.1f} {unit}"
        b /= 1024
    return f"{b:.1f} TiB"


def put_dir(fd, name, st=None):
    """開啟資料夾 fd/name，不跟隨符號連結；給了 st（之前的 lstat）時要是同一個。"""
    try:
        sub = os.open(name, os.O_RDONLY | os.O_DIRECTORY | NO_FOLLOW, dir_fd=fd)
    except OSError as e:
        raise Fail(f"開不了 {name}（不是資料夾，或是符號連結：{e.strerror}）") from None
    now = os.fstat(sub)
    if st is not None and (now.st_dev, now.st_ino) != (st.st_dev, st.st_ino):
        os.close(sub)
        raise Fail(f"{name} 在放入時被換掉了：請等來源不再變動後再放入")
    return sub


def put_own(fd, ids, mode):
    """擁有者改成同事（ids），權限改成 mode。"""
    if not TEST:
        os.fchown(fd, *ids)
    os.fchmod(fd, mode)


def put_entries(fd, rel):
    """資料夾 fd 裡的每一項：[(名稱, 相對路徑, lstat)]，照名稱排序。有符號連結、特殊檔案或不能用的檔名就 Fail。"""
    with os.scandir(fd) as it:
        names = sorted(e.name for e in it)
    out = []
    for name in names:
        r = f"{rel}/{name}" if rel else name
        bad = put_bad_name(name)
        if bad:
            raise Fail(f"來源裡的 {r!r} {bad}：請改名後再放入")
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if stat.S_ISLNK(st.st_mode):
            raise Fail(f"來源裡有符號連結 {r}（不會跟隨）：請換成實際的檔案或資料夾再放入")
        if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
            raise Fail(f"來源裡有特殊檔案 {r}：只能放一般檔案和資料夾")
        out.append((name, r, st))
    return out


def put_walk(fd, rel, visit, depth=0):
    """從資料夾 fd 往下走（不跟隨符號連結）：每一項呼叫 visit(資料夾的 fd, 名稱, 相對路徑, lstat)。"""
    if depth > PUT_DEPTH:
        raise Fail(f"資料夾超過 {PUT_DEPTH} 層：{rel}")
    for name, r, st in put_entries(fd, rel):
        visit(fd, name, r, st)
        if stat.S_ISDIR(st.st_mode):
            sub = put_dir(fd, name, st)
            try:
                put_walk(sub, r, visit, depth + 1)
            finally:
                os.close(sub)


def put_copy(sfd, dfd, rel, ids, out, step, depth=0):
    """把來源資料夾 sfd 裡的每一項複製到暫存區的 dfd：out[相對路徑] = (SHA-256, 大小)。資料夾屬於同事、權限 755。"""
    if depth > PUT_DEPTH:
        raise Fail(f"資料夾超過 {PUT_DEPTH} 層：{rel}")
    for name, r, st in put_entries(sfd, rel):
        if not stat.S_ISDIR(st.st_mode):
            out[r] = put_copy_file(sfd, dfd, name, r, st, ids, step)
            continue
        os.mkdir(name, 0o700, dir_fd=dfd)
        s, d = put_dir(sfd, name, st), None
        try:
            d = put_dir(dfd, name)
            put_copy(s, d, r, ids, out, step, depth + 1)
            put_own(d, ids, 0o755)
        finally:
            os.close(s)
            if d is not None:
                os.close(d)


def put_hash(fd, step):
    h = hashlib.sha256()
    while True:
        chunk = os.read(fd, 1 << 20)
        if not chunk:
            return h.hexdigest()
        h.update(chunk)
        step(len(chunk))


def put_copy_file(sfd, dfd, name, r, st, ids, step):
    """複製一個檔案到暫存區，一邊算 SHA-256：回傳 (SHA-256, 大小)。保留修改時間；權限 644，可執行的 755。"""
    src = os.open(name, os.O_RDONLY | os.O_NONBLOCK | NO_FOLLOW, dir_fd=sfd)
    try:
        a = os.fstat(src)
        if not stat.S_ISREG(a.st_mode) or (a.st_dev, a.st_ino) != (st.st_dev, st.st_ino):
            raise Fail(f"來源的 {r} 在放入時被換掉了：請等來源不再變動後再放入")
        dst = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NO_FOLLOW, 0o600, dir_fd=dfd)
        try:
            h = hashlib.sha256()
            while True:
                chunk = os.read(src, 1 << 20)
                if not chunk:
                    break
                h.update(chunk)
                view = memoryview(chunk)
                while view:
                    view = view[os.write(dst, view):]
                step(len(chunk))
            b = os.fstat(src)
            if (b.st_size, b.st_mtime_ns) != (a.st_size, a.st_mtime_ns) or os.fstat(dst).st_size != a.st_size:
                raise Fail(f"來源的 {r} 在放入時有變動：請等來源不再變動後再放入")
            os.utime(dst, ns=(a.st_atime_ns, a.st_mtime_ns))
            put_own(dst, ids, 0o755 if a.st_mode & 0o111 else 0o644)
            os.fsync(dst)
        finally:
            os.close(dst)
    finally:
        os.close(src)
    return h.hexdigest(), a.st_size


def put_manifest(sums):
    """檔案清單：和 cd <資料夾> && find . -type f -print0 | LC_ALL=C sort -z | xargs -0 -r sha256sum 的輸出相同
    （/data 的檔案清單、tp data --verify 用的也是這個）。"""
    lines = sorted((os.fsencode("./" + r), h) for r, h in sums.items())
    return b"".join(h.encode() + b"  " + p + b"\n" for p, h in lines)


def put_count(fd, src, readable=False):
    """清點資料夾 fd（src 是它的路徑）：印出檔案數、大小和最上層有什麼，回傳 ({相對路徑: 大小}, 資料夾數)。
    沒有檔案、有符號連結或特殊檔案時 Fail。readable：每一項都要讀得到（GPU 伺服器上的 put 用自己的帳號讀）。"""
    say(f"清點 {src} …")
    files, dirs = {}, [0]

    def count(d, nm, r, st):
        if readable and not os.access(nm, os.R_OK | (os.X_OK if stat.S_ISDIR(st.st_mode) else 0), dir_fd=d):
            raise Fail(f"你的帳號讀不到來源裡的 {r}：請先確認整個資料夾都讀得到")
        if stat.S_ISREG(st.st_mode):
            files[r] = st.st_size
        else:
            dirs[0] += 1
    put_walk(fd, "", count)
    total = sum(files.values())
    top = put_entries(fd, "")
    shown = "、".join(nm + ("/" if stat.S_ISDIR(st.st_mode) else "") for nm, _, st in top[:8])
    say(f"  {len(files)} 個檔案，共 {put_size(total)}（{total} bytes）；最上層有：{shown or '（空的）'}"
        + (f" 等 {len(top)} 項" if len(top) > 8 else ""))
    if not files:
        raise Fail(f"{src} 裡沒有檔案")
    return files, dirs[0]


def put_progress(total, what):
    """每 10 秒印一次進度的函式（參數是這次又處理了多少 bytes）。"""
    done, last = [0], [time.monotonic()]

    def step(n):
        done[0] += n
        now = time.monotonic()
        if now - last[0] >= 10:
            last[0] = now
            say(f"  {what} {put_size(done[0])} / {put_size(total)}（{done[0] * 100 // max(total, 1)}%）")
    return step


def put_write(fd, name, data, ids):
    """在資料夾 fd 新建檔案 name（已經有就失敗），寫入 data，擁有者改成同事、權限 644。"""
    f = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NO_FOLLOW, 0o600, dir_fd=fd)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(f, view):]
        put_own(f, ids, 0o644)
        os.fsync(f)
    finally:
        os.close(f)


def put_absent(fd, name):
    try:
        os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return True
    return False


def put_same(fd, name, sub):
    """資料夾 fd 裡的 name，還是 sub 開著的那個資料夾嗎（不跟隨符號連結）。"""
    try:
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except OSError:
        return False
    now = os.fstat(sub)
    return (st.st_dev, st.st_ino) == (now.st_dev, now.st_ino)


def put_subdir(fd, name, ids):
    """開啟 fd/name（同事的資料夾，不跟隨符號連結）；沒有就建立，屬於同事、權限 755。"""
    try:
        os.mkdir(name, 0o755, dir_fd=fd)
    except FileExistsError:
        return put_dir(fd, name)
    sub = put_dir(fd, name)
    put_own(sub, ids, 0o755)
    return sub


def put_name(reg):
    """「放入資料」的名稱檢查（給 ask 的 check）。核准的資料目錄（/data）裡已經有同名的資料時也不行：
    同事的 tp data 先查 /data，查到的會是那一份，不是放進專案的這一份。"""
    shared = (reg.get("data") or "").rstrip("/")

    def check(v):
        if not re.fullmatch(PUT_NAME, v):
            return "只能用英數字和 . _ + -，以英數字開頭，最多 64 個字元"
        if shared and os.path.lexists(P(f"{shared}/{v}")):
            return f"核准的資料目錄（/data）裡已經有 {v}：同事的 tp data 會先查到那一份，請換一個名稱（例如加上版本）"
        return None
    return check


def put_name_problem(reg, u, proj, name):
    """放進 u 的專案 proj 的 data/name 用不用得了：用不了時回傳原因（字元不對、/data 有同名的、已經有了），
    用得了時 None。VM 選單的「放入資料」和 GPU 伺服器上的 put（put-vm check）都用這個。"""
    err = put_name(reg)(name) if isinstance(name, str) else "名稱不對"
    if not err and os.path.lexists(P(f"/srv/tp-gpu/user{u['n']}/workspace/{proj}/data/{name}")):
        err = (f"{u['name']} 的 /workspace/{proj}/data/{name} 已經有了：放入不會覆蓋或合併，"
               f"請換一個名稱（例如加上版本 {name}-v2）")
    return err


# ---- 放入資料的選單（R2.2.7）：資料夾、同事、專案用 ↑↓ 選，Enter 選定 ----
# 輸入和輸出都是終端機時，在原地畫選單（ANSI 跳脫序列），關掉回顯和整行輸入、逐鍵讀（Ctrl-C 照常中斷），
# 離開選單時一定還原終端機。沒有終端機時（例如管線、測試）輸入編號或名稱；GPU 伺服器上的 put 這時要在指令裡寫資料夾。
# 測試時 TP_SETUP_TEST_MENU 讓選單從 sys.stdin 讀按鍵（例如 "\x1b[B\r" 是 ↓ 再 Enter），不碰終端機的設定。
import select

PUT_BACK = object()                     # put_pick 的回傳值：在選單按了 ←（回上一步）


def put_menu_ok():
    """用不用得了 ↑↓ 選單：輸入和輸出都是終端機（測試時看 TP_SETUP_TEST_MENU）。"""
    if TEST:
        return bool(os.environ.get("TP_SETUP_TEST_MENU"))
    try:
        return sys.stdin.isatty() and sys.stdout.isatty() and os.environ.get("TERM", "dumb") != "dumb"
    except (AttributeError, ValueError):
        return False


def put_cells(s):
    """s 在終端機佔幾格：中文等全形字兩格，組合用的字元不佔格。寬度不一定的字（例如 ↑ ←，中文環境的終端機
    常畫成兩格）也算兩格：寧可截短一點，不讓一行折成兩行（選單就不能在原地重畫了）。"""
    return sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in "WFA" else 1 for c in s)


def put_fit(s, cols):
    """截到 cols 格以內（太長時以 ... 結尾）：每一項只佔一行，選單才能在原地重畫。"""
    if put_cells(s) <= cols:
        return s
    out, w = "", 3
    for c in s:
        w += put_cells(c)
        if w > cols:
            break
        out += c
    return out + "..."


class PutKeys:
    """逐鍵讀終端機：進入時關掉回顯和整行輸入、藏起游標，離開時還原（測試時從 sys.stdin 讀，不碰終端機的設定）。"""

    def __enter__(self):
        self.old = None
        if not TEST:
            fd = sys.stdin.fileno()
            self.old = termios.tcgetattr(fd)
            new = termios.tcgetattr(fd)
            new[3] &= ~(termios.ICANON | termios.ECHO)
            new[6][termios.VMIN], new[6][termios.VTIME] = 1, 0
            termios.tcsetattr(fd, termios.TCSANOW, new)
        sys.stdout.write("\x1b[?25l")
        sys.stdout.flush()
        return self

    def __exit__(self, *exc):
        sys.stdout.write("\x1b[?25h")
        sys.stdout.flush()
        if self.old is not None:
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, self.old)

    def char(self, wait=None):
        """讀一個字元；wait 秒內沒有新的輸入，或輸入結束時，回傳空字串。"""
        if TEST:
            return sys.stdin.read(1)
        fd = sys.stdin.fileno()
        if wait is not None and not select.select([fd], [], [], wait)[0]:
            return ""
        return os.read(fd, 1).decode("latin-1")

    def key(self):
        """讀一個按鍵：up、down、left（← 和 Backspace）、right、pgup、pgdn、home、end、enter、
        quit（q、Esc、Ctrl-D、輸入結束）、一個數字，或 None（其他按鍵，不理會）。"""
        c = self.char()
        if c == "\x1b":
            c = self.char(0.1)
            if c not in ("[", "O"):
                return None if c else "quit"        # 只按了 Esc 是取消；Alt 加別的鍵不理會
            seq = ""
            while len(seq) < 8:
                c = self.char(0.1)
                if not c:
                    return None
                seq += c
                if "@" <= c <= "~":
                    break
            if seq[-1] in "ABCDHF":
                return {"A": "up", "B": "down", "C": "right", "D": "left", "H": "home", "F": "end"}[seq[-1]]
            if seq[-1] == "~":
                return {"1": "home", "4": "end", "5": "pgup", "6": "pgdn", "7": "home", "8": "end"}.get(
                    seq[:-1].split(";")[0])
            return None
        if c in ("", "\x04", "q", "Q"):
            return "quit"
        if c in ("\r", "\n"):
            return "enter"
        if c in ("\x7f", "\x08"):
            return "left"
        return c if c in "0123456789" else None


def put_menu(title, rows, pos=0, path=None, note="", empty="（這裡沒有資料夾）"):
    """在原地畫一個選單、處理移動的按鍵，回傳 (動作, 位置)：動作是 enter、right、left、quit。↑↓、PgUp、PgDn、
    Home、End 移動；數字跳到那一項（連著按，例如 1、2 是第 12 項）。放不下時只畫游標附近的幾項。離開時擦掉選單。"""
    drawn, digits, top = 0, "", 0
    with PutKeys() as keys:
        try:
            while True:
                cols, lines = shutil.get_terminal_size((80, 24))
                cols = max(cols, 20) - 1
                n = len(rows)
                room = max(3, lines - 3 - (1 if path else 0) - (1 if note else 0))
                show = n if n <= room else room - 2         # 放不下時，留兩行給「上面、下面還有幾項」
                pos = min(max(pos, 0), max(n - 1, 0))
                if pos < top:
                    top = pos
                elif pos >= top + show:
                    top = pos - show + 1
                top = max(0, min(top, n - show))
                out = [(title, False)] + ([(path, False)] if path else [])
                if n > show:
                    out.append((f"  ...（上面還有 {top} 項）" if top else "", False))
                if not rows:
                    out.append(("  " + empty, False))
                width = len(str(n))
                out += [(f"{'>' if i == pos else ' '} {i + 1:>{width}}. {rows[i]}", i == pos) for i in range(top, top + show)]
                if n > show:
                    rest = n - top - show
                    out.append((f"  ...（下面還有 {rest} 項）" if rest else "", False))
                if note:
                    out.append((note, False))
                text = "".join((f"\x1b[7m{put_fit(x, cols)}\x1b[0m" if on else put_fit(x, cols)) + "\n" for x, on in out)
                sys.stdout.write((f"\x1b[{drawn}A" if drawn else "") + "\r\x1b[J" + text)
                sys.stdout.flush()
                drawn = len(out)
                k = keys.key()
                if k in ("enter", "right", "left", "quit"):
                    return k, pos
                if k and k.isdigit():
                    digits = digits + k if digits and int(digits + k) <= n else k
                    if 1 <= int(digits) <= n:
                        pos = int(digits) - 1
                    else:
                        digits = ""
                    continue
                digits = ""
                step = {"up": -1, "down": 1, "pgup": -max(show, 1), "pgdn": max(show, 1), "home": -n, "end": n}.get(k)
                if step:
                    pos = min(max(pos + step, 0), max(n - 1, 0))
        finally:
            if drawn:
                sys.stdout.write(f"\x1b[{drawn}A\r\x1b[J")
                sys.stdout.flush()


def put_browse(start, check, at=None):
    """用選單選要放入的資料夾：從 start 開始（at：上一次選的，回到這一步時游標停在它上面）。只列資料夾：
    檔案、名稱以 . 開頭的和符號連結都不能放入，不列出。check(路徑)：不能用時回傳原因（印在選單下方，可以再選）。
    回傳選定的路徑；取消時 None。"""
    cur, pick = (os.path.dirname(at), os.path.basename(at)) if at else (start, None)
    title = "選要放入的資料夾（↑↓ 移動、→ 進入、← 上一層、Enter 選定、q 取消）"
    note = ""
    while True:
        empty = "（這裡沒有資料夾）"
        try:
            with os.scandir(P(cur)) as it:
                names = sorted(e.name for e in it if not e.name.startswith(".") and e.is_dir(follow_symlinks=False))
        except OSError as e:
            names, empty = [], f"（讀不到這個資料夾：{e.strerror or e}）"
        pos = names.index(pick) if pick in names else 0
        act, pos = put_menu(title, [put_clean_text(x, 200) + "/" for x in names], pos,
                            path="位置：" + put_clean_text(cur, 400), note=note, empty=empty)
        note, pick = "", names[pos] if names else None
        if act == "quit":
            return None
        if act == "left":
            if cur != "/":
                cur, pick = os.path.dirname(cur), os.path.basename(cur)
            continue
        if not names:
            continue
        path = os.path.join(cur, names[pos])
        if act == "right":
            cur, pick = path, None
            continue
        err = check(path)
        if not err:
            return path
        note = "✗ " + err


def put_pick(what, names, labels=None, whose="", back=False, check=None):
    """選一個（同事、專案）。只有一個時直接用；有終端機時用 ↑↓ 選，沒有時輸入編號或名稱。check(名稱)：不能選時
    回傳原因。選定後印出「what：名稱」。回傳名稱、None（取消）或 PUT_BACK（按了 ←；back 時才會）。"""
    labels = labels or names
    if len(names) == 1:
        err = check(names[0]) if check else None
        if err:
            raise Fail(err)
        say(f"{what}：{names[0]}（只有這一個）")
        return names[0]
    if put_menu_ok():
        title = f"選{cjk_gap(whose) if whose else ''}{what}（↑↓ 移動、Enter 選定{'、← 回上一步' if back else ''}、q 取消；也可以按編號）"
        pos, note = 0, ""
        while True:
            act, pos = put_menu(title, [put_clean_text(x, 200) for x in labels], pos, note=note)
            if act == "quit":
                return None
            if act == "left":
                if back:
                    return PUT_BACK
                continue
            err = check(names[pos]) if check else None
            if not err:
                say(f"{what}：{names[pos]}")
                return names[pos]
            note = "✗ " + err
    say(f"選{cjk_gap(whose) if whose else ''}{what}：")
    for i, x in enumerate(labels, 1):
        say(f"  {i}. {x}")
    while True:
        v = ask("選哪一個（輸入編號或名稱；直接按 Enter 取消）", "", empty_ok=True,
                check=lambda v: None if v in names or (v.isdigit() and 1 <= int(v) <= len(names)) else f"沒有這個{what}")
        if not v:
            return None
        name = v if v in names else names[int(v) - 1]
        err = check(name) if check else None
        if not err:
            say(f"{what}：{name}")
            return name
        say("  " + err)


def put_targets(src, start, check, inspect, colleagues, ask_path=None):
    """問要放入的資料夾、同事和專案（VM 選單的「放入資料」和 GPU 伺服器上的 put 共用）。
    src 已經給了時不問資料夾；沒給時，有終端機用選單從 start 找，沒有時用 ask_path() 問完整路徑。
    check(路徑)：資料夾不能用時回傳原因。inspect(路徑)：選定以後看資料夾（例如清點），有問題時 Fail：
    用選單選的回到選單再選。colleagues()：{同事: [專案…]}，第一次要用時才呼叫（GPU 伺服器在這時登入 VM）。
    回傳 (資料夾, 同事, 專案)；取消時 Stop。"""
    browse, asked = src is None and put_menu_ok(), src is None
    step, projs, who = "folder", None, None
    while True:
        if step == "folder":
            if asked:
                src = put_browse(start, check, at=src) if browse else ask_path()
                if not src:
                    raise Stop("")
                if browse:
                    say(f"資料夾：{src}")
            try:
                inspect(src)
            except Fail as e:
                if not browse:
                    raise
                say(f"✗ {e}")
                continue
            if projs is None:
                projs = colleagues()
            names = list(projs)
            step = "who"
        elif step == "who":
            r = put_pick("同事", names, [f"{x}（{len(projs[x])} 個專案）" if projs[x] else f"{x}（還沒有 tp 同步過的專案）"
                                        for x in names], back=browse,
                         check=lambda x: None if projs[x] else (f"{x} 的 /workspace 裡還沒有 tp 同步過的專案"
                                                                "（有 .tp/origin 的資料夾）：請同事先在 Claude 伺服器的"
                                                                "專案裡執行一次 tp sync"))
            if r is None:
                raise Stop("")
            if r is PUT_BACK:
                step = "folder"
                continue
            who, step = r, "proj"
        else:
            r = put_pick("專案", projs[who], whose=f"{who}{' ' if who[-1:].isascii() else ''}的", back=browse or len(names) > 1)
            if r is None:
                raise Stop("")
            if r is PUT_BACK:
                step = "who" if len(names) > 1 else "folder"
                continue
            return src, who, r


def put_ask_name(base, problem):
    """放進 data/ 的名稱：資料夾的名稱 base 用得了就用它，不問。用不了（字元不對、已經有了、和 /data 的同名）時說明
    原因，再問一個（直接按 Enter 取消）。problem(名稱)：用不了時回傳原因。回傳名稱；取消時 Stop。"""
    name = base
    if re.fullmatch(PUT_NAME, base):
        err = problem(base)
    else:
        err = (f"資料夾的名稱 {put_clean_text(base, 80)} 不能直接當作 data/ 裡的名稱：只能用英數字和 . _ + -，"
               "以英數字開頭，最多 64 個字元")
    while err:
        say("  " + err)
        name = ask("放進 data/ 的名稱（英數字和 . _ + -；直接按 Enter 取消）", "", empty_ok=True,
                   check=lambda v: None if re.fullmatch(PUT_NAME, v) else "只能用英數字和 . _ + -，以英數字開頭，最多 64 個字元")
        if not name:
            raise Stop("")
        err = problem(name)
    return name


def put_data():
    """VM 選單 13 的「放入資料」：選這台 VM 上的資料夾、同事和專案（和 GPU 伺服器上的 put 同樣的選單），
    名稱用資料夾的名稱，確認後放入。"""
    reg = reg_load()
    users = active_users(reg)
    if not users:
        say("（還沒有同事）")
        return
    projs = {u["name"]: put_projects(f"/srv/tp-gpu/user{u['n']}/workspace") for u in users}
    say("要放入的資料夾要先在這台 VM 上：資料在 GPU 伺服器上時，改在 GPU 伺服器用 python3 -I gpu-side.py put，"
        "不用先複製過來。放入的是複製的一份，來源不會動。")

    def ask_path():
        v = ask("要放入的資料夾（這台 VM 上的完整路徑；直接按 Enter 取消）", "", empty_ok=True, check=put_source)
        return put_norm(v) if v else None
    try:
        src, who, proj = put_targets(None, put_home(), put_source, lambda p: None, lambda: projs, ask_path)
        u = next(x for x in users if x["name"] == who)
        name = put_ask_name(os.path.basename(src), lambda v: put_name_problem(reg, u, proj, v))
    except Stop:
        say("沒有放入。")
        return
    done = put_run(u, proj, src, name)
    if not done:
        return
    put_done(u["name"], proj, name, *done)


def put_done(who, proj, name, count, total, digest):
    """放入以後的說明（VM 選單和 GPU 伺服器上的 put 都印這一段）。"""
    where = f"/workspace/{proj}/data/{name}"
    ok(f"已放入 {who} 的 {where}：{count} 個檔案，共 {put_size(total)}（{total} bytes）")
    say(f"摘要值：{digest}")
    say(f"告訴同事資料的名稱 {name} 就好：同事的 Claude 用 tp data 看得到 GPU 管理員放進這個專案的資料，"
        f"用 tp data --verify {name} 自己核對（和這台寫在容器唯讀位置的放入記錄比對，不用轉告摘要值；Claude 角色 R2.2.6 起）。")
    say(f"同事的 tp 還是舊版（R2.2.5）時才要轉告：容器裡的路徑 {where} 和上面的摘要值"
        f"（同事用 tp data --verify {name} <摘要值> 核對）。")


def put_consent(src, count, total, who, proj, name, progs):
    """放入以前的總覽（VM 選單和 GPU 伺服器上的 put 都印這一段）：放什麼、放給誰、放到哪裡，容器裡在跑的程式
    （progs，見 programs）、誰讀得到。接著問「確認放入？」，預設是不放：回傳 True 時才放入。"""
    where = f"/workspace/{proj}/data/{name}"
    say()
    say("要放入：")
    say(f"  資料夾：{src}（{count} 個檔案，共 {put_size(total)}）")
    say(f"  同事：{who}")
    say(f"  專案：{proj}")
    say(f"  放進：{where}")
    if progs:
        say(f"{who} 的容器裡有程式在跑：{programs_text(progs)}。")
        say(f"新的資料放進 {where}，不會改到正在讀的檔案；程式要用新的資料，通常要重新執行（請和同事確認）。")
    say(f"放進去以後，{who} 的容器裡的程式和 Claude 都讀得到，內容可能被傳至外部服務：請確認上面列的是"
        "核准給這位同事用的資料。")
    return yes(f"確認放進{cjk_gap(who)}{' ' if who[-1:].isascii() else ''}的專案 {proj}？", False)


def put_record(n, proj, name, manifest, record):
    """放入記錄：檔案清單和來源記錄另外寫一份到 /srv/tp-gpu/userN/keys/put/<專案>/。keys 屬於 root，容器裡唯讀掛在
    /etc/tp-gpu/keys（登入容器的公鑰也在這裡；check-containers.py 每分鐘確認是唯讀），容器的設定不用改。
    容器裡的程式改不了這份記錄：同事的 tp data --verify 用它核對，不用轉告摘要值。同一個名稱再放一次時換成新的。"""
    fds = [put_dir(None, P(f"/srv/tp-gpu/user{n}/keys"))]
    try:
        for part in (PUT_RECORDS, proj):
            try:
                os.mkdir(part, 0o755, dir_fd=fds[-1])
            except FileExistsError:
                pass
            fds.append(put_dir(fds[-1], part))
            os.fchmod(fds[-1], 0o755)
        d = fds[-1]
        for ext, data in (("source", record), ("sha256", manifest)):
            tmp = f".{name}.{ext}.tp-new"
            if not put_absent(d, tmp):
                os.unlink(tmp, dir_fd=d)
            f = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NO_FOLLOW, 0o644, dir_fd=d)
            try:
                view = memoryview(data)
                while view:
                    view = view[os.write(f, view):]
                os.fchmod(f, 0o644)
                os.fsync(f)
            finally:
                os.close(f)
            os.rename(tmp, f"{name}.{ext}", src_dir_fd=d, dst_dir_fd=d)
        os.fsync(d)
    finally:
        for fd in reversed(fds):
            os.close(fd)


def put_record_drop(n, proj, name):
    """刪掉 put_record 剛寫的記錄（資料最後沒有放進去時）。刪不掉就算了：放入失敗的訊息已經會印出來。"""
    for ext in ("sha256", "source"):
        try:
            os.unlink(P(f"/srv/tp-gpu/user{n}/keys/{PUT_RECORDS}/{proj}/{name}.{ext}"))
        except OSError:
            pass


def put_run(u, proj, src, name, expect=None, origin=None):
    """把這台 VM 上的資料夾 src 複製到 u 的專案 proj 的 data/name：先清點、確認，複製到暫存區並核對，
    再一次改名放進去。回傳 (檔案數, bytes, 摘要值)；沒有放入時回傳 None。
    改名放進去以前，把檔案清單和來源記錄另外寫一份到 keys/put/（put_record：容器裡唯讀，tp data --verify 用它核對）。
    GPU 伺服器上的 put 呼叫時（put_vm 的 apply）：已經在 GPU 伺服器問過，這裡不再問；expect 是 GPU 伺服器上清點的
    [檔案數, bytes]，傳到 VM 的不同就不放入；origin 是 (怎麼放入的, 來源, 紀錄檔裡的來源)。"""
    n, ids = u["n"], (u["uid"], u["uid"])
    ws, inc = f"/srv/tp-gpu/user{n}/workspace", f"/srv/tp-gpu/user{n}/{INCOMING}"
    where = f"/workspace/{proj}/data/{name}"
    opened, leftover = [], []           # leftover：這次在暫存區建立、還沒放進去的（失敗時刪掉）

    def keep(fd):
        opened.append(fd)
        return fd
    try:
        ws_fd = keep(put_dir(None, P(ws)))
        proj_fd = keep(put_dir(ws_fd, proj))
        data_fd = None if put_absent(proj_fd, "data") else keep(put_dir(proj_fd, "data"))
        if data_fd is not None and not put_absent(data_fd, name):
            raise Fail(f"{u['name']} 的 {where} 已經有了：放入不會覆蓋或合併，請換一個名稱（例如加上版本 {name}-v2）")
        src_fd = keep(put_dir(None, P(src)))
        files = put_count(src_fd, src)[0]
        total = sum(files.values())
        if expect is not None and [len(files), total] != list(expect):
            raise Fail(f"傳到 VM 的資料（{len(files)} 個檔案，{total} bytes）和 GPU 伺服器上清點的（{expect[0]} 個檔案，"
                       f"{expect[1]} bytes）不同：沒有放入。請等來源不再變動後再放一次")
        if os.path.islink(P(inc)) or (os.path.lexists(P(inc)) and not os.path.isdir(P(inc))):
            raise Fail(f"{inc} 不是資料夾：請先確認是什麼再移走")
        mkdir(inc, 0o700)
        inc_fd = keep(put_dir(None, P(inc)))
        old = sorted(os.listdir(P(inc)))
        if old:
            say("  上次沒有完成的暫存：")
        for x in old:
            rm_path(f"{inc}/{x}")
        if os.fstat(inc_fd).st_dev != os.fstat(proj_fd).st_dev:
            raise Fail(f"{inc} 和 {u['name']} 的專案不在同一個檔案系統，不能一次改名放進去")
        fs = os.statvfs(P(inc))
        free = fs.f_bavail * fs.f_frsize
        if free < total + PUT_RESERVE:
            raise Fail(f"磁碟只剩 {put_size(free)} 可用：放入 {put_size(total)} 以後至少要留 {put_size(PUT_RESERVE)}。"
                       "請先清出空間（或加大 VM 的磁碟，見 README-IT.md「VM 的磁碟和記憶體」）")
        if fs.f_files and fs.f_favail < len(files) + 10000:
            raise Fail(f"磁碟能再建立的檔案數（inode）只剩 {fs.f_favail} 個：放入 {len(files)} 個檔案以後至少要留 10000 個")
        if expect is None:                  # GPU 伺服器上的 put 已經問過了
            if not put_consent(src, len(files), total, u["name"], proj, name, programs(f"tp-gpu-user{n}")):
                say("沒有放入。")
                return None
        say(f"複製到暫存區 {inc}（容器看不到），一邊計算 SHA-256…")
        os.mkdir(name, 0o700, dir_fd=inc_fd)
        leftover.append(name)
        stage = keep(put_dir(inc_fd, name))
        copied = {}
        put_copy(src_fd, stage, "", ids, copied, put_progress(total, "已複製"))
        if {r: s for r, (_, s) in copied.items()} != files:
            raise Fail(f"{src} 在清點以後有變動（檔案多了、少了或大小不同）：請等來源不再變動後再放入")
        say("核對暫存區裡每個檔案的 SHA-256…")
        again, step = {}, put_progress(total, "已核對")

        def check(fd, nm, r, st):
            if stat.S_ISREG(st.st_mode):
                f = os.open(nm, os.O_RDONLY | NO_FOLLOW, dir_fd=fd)
                try:
                    again[r] = put_hash(f, step)
                finally:
                    os.close(f)
        put_walk(stage, "", check)
        sums = {r: h for r, (h, _) in copied.items()}
        if again != sums:
            bad = sorted(r for r in sums if again.get(r) != sums[r]) or sorted(again)
            raise Fail(f"暫存區裡的檔案和來源不同（例如 {bad[0]}）：沒有放入，請檢查這台 VM 的磁碟")
        put_own(stage, ids, 0o755)
        manifest = put_manifest(sums)
        digest = hashlib.sha256(manifest).hexdigest()
        # 這份記錄容器讀得到，tp data --verify 也會印在 Claude 伺服器上：來源只寫資料夾名稱，
        # 完整路徑（可能帶出 VM 上的目錄名稱）只記在這台的紀錄檔（見最後的 log）。
        by, came = origin[:2] if origin else ("GPU 管理員用 VM 選單「放入資料」放入", f"VM 上的資料夾 {os.path.basename(src)}")
        record = (f"資料：{name}\n放入時間：{time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}"
                  f"（{by}）\n來源：{came}\n檔案數：{len(sums)}，共 {total} bytes\n").encode()
        for ext, data in (("sha256", manifest), ("source", record)):
            leftover.append(f".{name}.{ext}")
            put_write(inc_fd, f".{name}.{ext}", data, ids)
        # 複製和核對可能要很久，這段時間同事的程式可能把專案或它的 data 改名、換掉。開著的還是原來那個資料夾：
        # 照樣放進去的話，資料會在改名後的地方，畫面上回報的路徑卻是舊的，同事的 tp data 也找不到。
        moved = Fail(f"{u['name']} 的 /workspace/{proj} 或它的 data 在複製的這段時間被改名或換掉了：沒有放入，"
                     "請和同事確認後再放一次")
        if not put_same(ws_fd, proj, proj_fd):
            raise moved
        if data_fd is None:
            data_fd = keep(put_subdir(proj_fd, "data", ids))
        elif not put_same(proj_fd, "data", data_fd):
            raise moved
        man_fd = keep(put_subdir(data_fd, ".tp-manifest", ids))
        for ext in ("sha256", "source"):
            if not put_absent(man_fd, f"{name}.{ext}") and not stat.S_ISREG(
                    os.stat(f"{name}.{ext}", dir_fd=man_fd, follow_symlinks=False).st_mode):
                raise Fail(f"{u['name']} 的 /workspace/{proj}/data/.tp-manifest/{name}.{ext} 不是一般檔案："
                           "沒有放入，請同事先移走它")
        if not put_absent(data_fd, name):
            raise Fail(f"{u['name']} 的 {where} 剛剛被建立了：沒有放入，請換一個名稱再放一次")
        put_record(n, proj, name, manifest, record)
        try:
            os.rename(name, name, src_dir_fd=inc_fd, dst_dir_fd=data_fd)
        except OSError:
            put_record_drop(n, proj, name)      # 沒有放進去：不留下記錄（tp data 不會說成「放入過」）
            raise
        leftover.remove(name)
        try:
            for ext in ("sha256", "source"):
                os.rename(f".{name}.{ext}", f"{name}.{ext}", src_dir_fd=inc_fd, dst_dir_fd=man_fd)
                leftover.remove(f".{name}.{ext}")
            os.fsync(man_fd)
            os.fsync(data_fd)
        except OSError as e:
            raise Fail(f"資料已經放進 {where}（{len(sums)} 個檔案，摘要值 {digest}），但檔案清單沒有放進"
                       f" data/.tp-manifest/（{e.strerror}）：同事核對不了，請刪掉 {where} 再放一次") from None
    except OSError as e:
        raise Fail(f"放入失敗，沒有放入：{e}") from None
    finally:
        for fd in reversed(opened):
            os.close(fd)
        if leftover:
            say("  清掉這次留在暫存區的：")
        for x in leftover:
            rm_path(f"{inc}/{x}")
    log(f"放入資料：{origin[2] if origin else src} → user{n} 的 {where}（{len(sums)} 個檔案，{total} bytes，"
        f"摘要值 {digest}）")
    return len(sums), total, digest


# ---- GPU 伺服器上一步放入：python3 -I gpu-side.py put [資料夾]（GPU 管理員自己的帳號，不用 sudo）----
# R2.2.7 起不寫資料夾時用選單選（put_targets），名稱用資料夾的名稱，最後確認一次。
# GPU 伺服器上清點資料夾，經 SSH（只登入一次）問 VM 有哪些同事和專案、檢查名稱和空間，問過以後才把資料夾傳到 VM 上
# tpadmin 家目錄裡的暫存 ~/tp-gpu-put/<編號>/<資料夾名稱>，請 VM 照「放入資料」放進去（put_run，同一套檢查），
# 最後刪掉暫存（失敗時也刪；沒刪掉的，下次執行時會問要不要刪）。VM 那一邊是 VM 上同一版設定包的
# put-vm <動作> <參數>：參數是 JSON 的十六進位（避開引號和編碼的問題），結果是最後一行 PUT_MARK 開頭的 JSON。
PUT_TEMP = "tp-gpu-put"                 # VM 上 tpadmin 家目錄裡的暫存（傳過來的資料夾；放入以後刪掉）
PUT_KIT = "tp-gpu-kit/gpu-side.py"      # VM 上的設定包（在 tpadmin 的家目錄，見 gpu_vm_hint）
PUT_MARK = "TP-PUT "
PUT_PROTO = 1                           # GPU 伺服器和 VM 的設定包要同一版：不同時 VM 的回覆沒有這個值
PUT_ID = r"[0-9]{8}-[0-9]{6}-[0-9a-f]{8}"
PUT_OPS = ("info", "check", "apply", "recv", "clean")      # 前三個要 sudo；recv、clean 用 tpadmin 自己


def put_main(args):
    """put [資料夾]（GPU 伺服器）和 put-vm <動作> <參數>（VM，由前者經 SSH 呼叫）。"""
    prepare_env()
    if DEPLOY_ROLE != "gpu" or not verify_release():
        print("請使用完整且與角色相符的發佈包。禁止直接執行審查原始碼。", file=sys.stderr)
        return 2
    if TEST and os.environ.get("TP_SETUP_TEST_PUT_RESERVE"):     # 測試用：VM 那一邊在另一個程序
        global PUT_RESERVE
        PUT_RESERVE = int(os.environ["TP_SETUP_TEST_PUT_RESERVE"])
    if args[0] == "put-vm":
        params = None
        if len(args) == 3 and args[1] in PUT_OPS:
            try:
                params = json.loads(bytes.fromhex(args[2]).decode())
            except ValueError:
                pass
        if not isinstance(params, dict):
            print("put-vm 由 GPU 伺服器上的 python3 -I gpu-side.py put 呼叫，不用自己執行。", file=sys.stderr)
            return 2
        return put_vm(args[1], params)
    if len(args) > 2 or (len(args) == 1 and not put_menu_ok()):
        print("用法：python3 -I gpu-side.py put [資料夾]（在 GPU 伺服器上，用你自己的帳號，不要加 sudo；"
              "不寫資料夾時用選單選，要在終端機裡執行）", file=sys.stderr)
        return 2
    if os.geteuid() == 0 and not TEST:
        print("請用你自己的帳號執行，不要加 sudo：登入 VM 用的是你自己的 SSH 金鑰（和 ssh tpadmin@"
              f"{VM_IP} 一樣）。", file=sys.stderr)
        return 2
    try:
        put_host(args[1] if len(args) == 2 else None)
        return 0
    except Fail as e:
        say()
        say(f"✗ {e}")
        return 1
    except Stop as e:
        say()
        say(f"沒有放入{'：' + str(e) if str(e) else ''}。")
        return 3
    except KeyboardInterrupt:
        say()
        say("已中斷：沒有放入。")
        return 130


def put_cmd(cmd):
    """put 自己接 stdin、stdout 執行的指令（ssh、tar）：測試時和 run 一樣只用假的。"""
    if TEST and not os.path.exists(os.path.join(TEST, "bin", os.path.basename(cmd[0]))):
        raise Fail(f"測試模式：沒有假的 {cmd[0]}，不執行")
    return cmd


def put_clean_text(v, limit=200):
    """VM 回覆裡要印在畫面上的文字：去掉控制字元（例如會改寫終端機畫面的跳脫序列），太長的截斷。"""
    v = "".join(c for c in str(v) if not (ord(c) < 32 or 127 <= ord(c) < 160))
    return v if len(v) <= limit else v[:limit - 1] + "…"


def put_when(pid):
    """暫存編號裡的時間（UTC），例如 2026-12-22 08:00 UTC。"""
    return f"{pid[:4]}-{pid[4:6]}-{pid[6:8]} {pid[9:11]}:{pid[11:13]} UTC"


def put_host(folder):
    """GPU 伺服器上的 put：見這一節開頭的說明。folder 是 None 時用選單選（從自己的家目錄開始）。"""
    if not TEST and VM_IP in local_ipv4s():
        raise Fail("這台是 VM：在 VM 上請用選單 13 →「放入資料」")
    home = put_norm(pwd.getpwuid(os.getuid()).pw_dir) or "/"

    def check(p):
        return put_source(p, home=home, where="這台 GPU 伺服器", who="你")
    src = None
    if folder is not None:
        src = put_norm(os.path.abspath(folder))
        err = check(src)
        if err:
            raise Fail(f"{folder}：{err}")
    counted = {}

    def inspect(p):
        """清點選定的資料夾（換了資料夾時重新清點）。"""
        try:
            fd = put_dir(None, P(p))
            try:
                counted["files"], counted["dirs"] = put_count(fd, p, readable=True)
            finally:
                os.close(fd)
        except OSError as e:
            raise Fail(f"讀不到 {p} 裡的檔案（{e.strerror}）：請先確認你的帳號讀得到整個資料夾") from None
    vm = f"{EXPORT_OWNER}@{VM_IP}"
    tmp = tempfile.mkdtemp(prefix="tp-gpu-put-")        # SSH 的控制連線（只有你讀得到，結束時刪掉）
    ctl = os.path.join(tmp, "ssh")
    # 不轉送任何連線（包括 ssh 設定檔裡寫的）、不轉送 ssh-agent 和 X11：VM 上的程式用不到你的金鑰和畫面
    opts = ["-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no", "-o", "ForwardX11=no",
            "-o", "PermitLocalCommand=no", "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=6"]
    one = ["-S", ctl, "-o", "ControlMaster=no", "-o", "RemoteCommand=none", "-o", "LogLevel=ERROR", *opts]
    pid, logged = None, False

    def call(op, params, sudo=True, show=False):
        """在 VM 上執行 put-vm op：回傳它的結果（dict）。show：一邊印出 VM 上的輸出（apply）。"""
        remote = (("sudo -n " if sudo else "") + f"python3 -I {PUT_KIT} put-vm {op} "
                  + json.dumps(params, ensure_ascii=True).encode().hex())
        tty = show and sys.stdin.isatty()   # 有終端機時：在這裡按 Ctrl-C，VM 上的放入也會停下來（清掉暫存區）
        cmd = put_cmd(["ssh", *one, "-tt" if tty else "-T", vm, remote])
        lines = []
        with subprocess.Popen(cmd, stdin=None if tty else subprocess.DEVNULL, stdout=subprocess.PIPE) as proc:
            for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                lines.append(line)
                if show and not line.startswith(PUT_MARK):
                    say(put_clean_text(line, 400))
        return put_reply(op, proc.returncode, lines)

    def colleagues():
        """登入 VM（第一次要用同事的名單時；整個過程只登入這一次），回傳 {同事: [專案…]}。"""
        nonlocal logged
        say(f"登入 VM（{vm}；整個過程只登入這一次，金鑰有密碼時只問一次）…")
        logged = True
        r = subprocess.run(put_cmd(["ssh", "-M", "-S", ctl, "-o", "ControlPersist=1800", *opts, "-f", "-N", vm]))
        if r.returncode != 0:
            raise Fail(f"登入不了 VM（ssh 結束碼 {r.returncode}）：先確認在這台用你自己的帳號執行 ssh {vm} 登入得了"
                       "（金鑰、VM 的主機金鑰指紋），再執行一次")
        info = call("info", {})
        left = [x for x in info.get("leftover") or [] if re.fullmatch(PUT_ID, str(x))]
        if left:
            say(f"VM 上有之前沒有完成的放入留下的暫存（~/{PUT_TEMP}/）：" + "、".join(f"{x}（{put_when(x)} 開始）" for x in left))
            if yes("刪掉？（別的 GPU 管理員正在放入時選 n）", True):
                call("clean", {"ids": left}, sudo=False)
        out = {}
        for x in info.get("users") or []:
            if isinstance(x, dict) and isinstance(x.get("name"), str):
                out[put_clean_text(x["name"], 1000)] = [put_clean_text(p, 1000) for p in x.get("projects") or []]
        if not out:
            raise Fail("VM 上還沒有同事")
        return out

    try:
        src, who, proj = put_targets(src, home, check, inspect, colleagues)
        files, dirs = counted["files"], counted["dirs"]
        total = sum(files.values())
        # tar 的大小（估計）：每一項 512 bytes 的標頭，檔案補齊到 512 的倍數，最後補到 10240 的倍數
        stream = sum(512 + -(-b // 512) * 512 for b in files.values()) + 512 * (dirs + 1) + 10240
        base = os.path.basename(src)
        chk = {}

        def problem(v):
            chk.clear()
            chk.update(call("check", {"user": who, "proj": proj, "name": v, "files": len(files), "bytes": total}))
            return put_clean_text(chk["name_error"], 400) if chk.get("name_error") else None
        name = put_ask_name(base, problem)
        where = f"/workspace/{proj}/data/{name}"
        progs = [(put_clean_text(a, 40), put_clean_text(b, 400)) for a, b in chk.get("programs") or []
                 if isinstance(a, str) and isinstance(b, str)]
        if not put_consent(src, len(files), total, who, proj, name, progs):
            raise Stop("")
        pid = time.strftime("%Y%m%d-%H%M%S-", time.gmtime()) + os.urandom(4).hex()
        put_send(src, ["ssh", *one, "-T", vm,
                       f"python3 -I {PUT_KIT} put-vm recv " + json.dumps({"id": pid, "base": base}).encode().hex()],
                 stream, total)
        say(f"在 VM 上放進 {who} 的 {where}（和 VM 選單「放入資料」同一套檢查）…")
        done = call("apply", {"user": who, "proj": proj, "name": name, "id": pid, "base": base, "origin": src,
                              "files": len(files), "bytes": total}, show=True)
        count, got, digest = done.get("count"), done.get("bytes"), str(done.get("digest") or "")
        if [count, got] != [len(files), total] or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise Fail(f"VM 回覆的結果不對（{count} 個檔案，{got} bytes）：請在 VM 上看 /var/log/tp-gpu-setup.log")
    finally:
        try:
            if pid:
                say(f"刪掉 VM 上的暫存 ~/{PUT_TEMP}/{pid} …")
                try:
                    call("clean", {"ids": [pid]}, sudo=False)
                except Fail as e:
                    warn(f"沒有刪掉 VM 上的暫存 ~/{PUT_TEMP}/{pid}（{e}）：下次執行 put 時會問要不要刪")
        finally:
            try:
                if logged:
                    subprocess.run(put_cmd(["ssh", "-S", ctl, "-O", "exit", vm]), stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
    say()
    put_done(who, proj, name, count, got, digest)


def put_reply(op, rc, lines):
    """put-vm 的結果：最後一行 PUT_MARK 開頭的 JSON。VM 回覆錯誤時 Fail。"""
    found = [x[len(PUT_MARK):] for x in lines if x.startswith(PUT_MARK)]
    try:
        res = json.loads(found[-1]) if found else None
    except ValueError:
        res = None
    if rc == 255 and not isinstance(res, dict):
        raise Fail("和 VM 的連線斷了（ssh 結束碼 255）：沒有放入。確認連得上 VM 以後再執行一次")
    if not isinstance(res, dict) or res.get("proto") != PUT_PROTO:
        tail = put_clean_text(" / ".join(x for x in lines[-3:] if x.strip()), 300)
        raise Fail(f"VM 沒有回覆 put 的結果（{op}，結束碼 {rc}{'：' + tail if tail else ''}）。VM 上的設定包"
                   f"（tpadmin 家目錄裡的 {os.path.dirname(PUT_KIT)}）要和這台是同一版：先照手冊換上這一版再放入")
    if res.get("error"):
        raise Fail("VM：" + put_clean_text(res["error"], 600))
    return res


def put_send(src, cmd, stream, total):
    """把資料夾 src 用 tar 打包，經 SSH 傳到 VM（put-vm recv 在 VM 上解開到暫存）：每 10 秒印一次進度。"""
    say(f"把 {src} 傳到 VM 上的暫存 ~/{PUT_TEMP}/（{put_size(total)}）…")
    step = put_progress(stream, "已傳送（約）")
    tar = subprocess.Popen(put_cmd(["tar", "--create", "--file=-", "--format=gnu", "--mode=u+rwX",
                                    f"--directory={P(src)}", "."]), stdout=subprocess.PIPE)
    lines, broke = [], False
    with tar, subprocess.Popen(put_cmd(cmd), stdin=subprocess.PIPE, stdout=subprocess.PIPE) as ssh:
        try:
            while True:
                chunk = tar.stdout.read(1 << 20)
                if not chunk:
                    break
                ssh.stdin.write(chunk)
                step(len(chunk))
            ssh.stdin.close()
        except BrokenPipeError:             # VM 那一邊先結束了（原因在它的回覆裡）
            broke = True
            tar.kill()
            try:
                ssh.stdin.close()
            except BrokenPipeError:
                pass
        lines = [x.decode("utf-8", "replace").rstrip("\r\n") for x in ssh.stdout]
    if tar.returncode != 0 and not broke:
        raise Fail(f"打包 {src} 沒有完成（tar 結束碼 {tar.returncode}，原因見上面）：可能是檔案在傳送時有變動或讀不到，"
                   "沒有放入。請等來源不再變動後再放一次")
    put_reply("recv", ssh.returncode, lines)


def put_vm(op, params):
    """VM 上給 GPU 伺服器的 put 呼叫的部分：結果印成最後一行 PUT_MARK 開頭的 JSON。"""
    global ROLE, STATE_NAME
    ROLE = STATE_NAME = "vm"
    try:
        root = op in ("info", "check", "apply")
        if not TEST and (os.geteuid() == 0) != root:
            raise Fail("要用 sudo 執行" if root else f"要用 {EXPORT_OWNER} 執行（不要加 sudo）")
        res = {"info": put_vm_info, "check": put_vm_check, "apply": put_vm_apply,
               "recv": put_vm_recv, "clean": put_vm_clean}[op](params)
    except (Fail, Stop) as e:
        res = {"error": str(e) or "沒有完成"}
    except KeyboardInterrupt:
        res = {"error": "已中斷"}
    except (OSError, KeyError, TypeError, ValueError) as e:
        res = {"error": f"沒有完成：{e}"}
    if "error" in res:
        log(f"put {op} 沒有完成：{res['error']}")
    res["proto"] = PUT_PROTO
    try:
        say(PUT_MARK + json.dumps(res, ensure_ascii=True))
    except OSError:
        pass
    return 1 if "error" in res else 0


def put_vm_user(reg, params):
    """put-vm 的同事和專案（GPU 伺服器問過的）：要是登記中的同事、tp 同步過的專案。"""
    u = next((x for x in active_users(reg) if x["name"] == params.get("user")), None)
    if not u:
        raise Fail(f"VM 上沒有同事 {params.get('user')}")
    proj = params.get("proj")
    if proj not in put_projects(f"/srv/tp-gpu/user{u['n']}/workspace"):
        raise Fail(f"{u['name']} 的 /workspace 裡沒有 tp 同步過的專案 {proj}")
    return u, proj


def put_vm_temp(params):
    """GPU 伺服器傳過來的暫存：(~/PUT_TEMP 的完整路徑, 編號, 資料夾名稱)。"""
    pid, base = params.get("id"), params.get("base")
    if (not isinstance(pid, str) or not re.fullmatch(PUT_ID, pid) or not isinstance(base, str) or not base
            or "/" in base or base in (".", "..") or base.startswith(".") or put_bad_name(base)):
        raise Fail("暫存的編號或資料夾名稱不對")
    return f"{put_home()}/{PUT_TEMP}", pid, base


def put_vm_info(params):
    reg = reg_load()
    users = [{"name": u["name"], "projects": put_projects(f"/srv/tp-gpu/user{u['n']}/workspace")}
             for u in active_users(reg)]
    top = P(f"{put_home()}/{PUT_TEMP}")
    left = sorted(x for x in os.listdir(top) if re.fullmatch(PUT_ID, x)) if os.path.isdir(top) and not os.path.islink(top) else []
    return {"users": users, "leftover": left}


def put_vm_check(params):
    reg = reg_load()
    u, proj = put_vm_user(reg, params)
    name, files, total = params.get("name"), int(params["files"]), int(params["bytes"])
    err = put_name_problem(reg, u, proj, name)
    if err:
        return {"name_error": err}
    # 放入的時候 VM 上暫時有兩份：tpadmin 家目錄裡傳過來的，和同事的暫存區裡複製的那份（之後改名放進去）
    need = {}
    for path in (put_home(), f"/srv/tp-gpu/user{u['n']}"):
        dev = os.stat(P(path)).st_dev
        need.setdefault(dev, [path, 0, 0])
        need[dev][1] += total
        need[dev][2] += files
    for path, b, f in need.values():
        fs = os.statvfs(P(path))
        free = fs.f_bavail * fs.f_frsize
        if free < b + PUT_RESERVE:
            raise Fail(f"VM 上 {path} 所在的磁碟只剩 {put_size(free)} 可用：放入時要暫時放 {put_size(b)}，"
                       f"之後至少要留 {put_size(PUT_RESERVE)}。請先清出空間（或加大 VM 的磁碟，見 README-IT.md「VM 的磁碟和記憶體」）")
        if fs.f_files and fs.f_favail < f + 10000:
            raise Fail(f"VM 上 {path} 所在的磁碟能再建立的檔案數（inode）只剩 {fs.f_favail} 個：放入時要暫時建立 {f} 個，"
                       "之後至少要留 10000 個")
    return {"programs": [list(x) for x in programs(f"tp-gpu-user{u['n']}") or []]}


def put_vm_apply(params):
    global _LOCK
    lock = P(LOCK_FILE)
    os.makedirs(os.path.dirname(lock), exist_ok=True)
    _LOCK = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    if not _take_lock():
        raise Fail("VM 上有另一個設定腳本正在執行（例如 VM 的選單還開著）：沒有放入。先結束它再執行一次")
    reg = reg_load()
    u, proj = put_vm_user(reg, params)
    name = params.get("name")
    err = put_name(reg)(name) if isinstance(name, str) else "名稱不對"
    if err:
        raise Fail(err)
    top, pid, base = put_vm_temp(params)
    src = f"{top}/{pid}/{base}"
    err = put_source(src)
    if err:
        raise Fail(f"傳過來的暫存 {src}：{err}")
    origin = str(params.get("origin") or "")
    origin = origin if origin.startswith("/") and not put_bad_name(origin) else repr(origin)
    done = put_run(u, proj, src, name, expect=[int(params["files"]), int(params["bytes"])],
                   origin=("GPU 管理員在 GPU 伺服器用 put 放入", f"GPU 伺服器上的資料夾 {base}",
                           f"GPU 伺服器上的 {origin}（暫存在 {src}）"))
    count, total, digest = done
    return {"count": count, "bytes": total, "digest": digest}


def put_vm_recv(params):
    """用 tpadmin 自己執行：建立 ~/PUT_TEMP/<編號>/<資料夾名稱>，把 stdin 收到的 tar 解開到裡面。"""
    top, pid, base = put_vm_temp(params)
    if os.path.islink(P(top)) or (os.path.lexists(P(top)) and not os.path.isdir(P(top))):
        raise Fail(f"{top} 不是資料夾：請先確認是什麼再移走")
    os.makedirs(P(top), 0o700, exist_ok=True)
    os.chmod(P(top), 0o700)
    os.mkdir(P(f"{top}/{pid}"), 0o700)
    dest = f"{top}/{pid}/{base}"
    os.mkdir(P(dest), 0o700)
    r = subprocess.run(put_cmd(["tar", "--extract", "--file=-", f"--directory={P(dest)}", "--no-same-owner",
                                "--no-same-permissions"]), stdout=subprocess.DEVNULL)
    if r.returncode != 0:
        raise Fail(f"在 VM 上解開傳過來的資料沒有完成（tar 結束碼 {r.returncode}，原因見上面）：沒有放入")
    return {"path": dest}


def put_vm_clean(params):
    """用 tpadmin 自己執行：刪掉 ~/PUT_TEMP 裡指定編號的暫存；空了就把 ~/PUT_TEMP 也刪掉。"""
    top = P(f"{put_home()}/{PUT_TEMP}")
    removed = []
    if os.path.isdir(top) and not os.path.islink(top):
        for pid in params.get("ids") or []:
            d = os.path.join(top, str(pid))
            if re.fullmatch(PUT_ID, str(pid)) and os.path.isdir(d) and not os.path.islink(d):
                shutil.rmtree(d)
                removed.append(pid)
        try:
            os.rmdir(top)
        except OSError:
            pass
    return {"removed": removed}


def check_data_dir(x):
    """/data 的來源：/srv/tp-gpu 底下的子目錄，不能是設定包、某位同事的目錄或它們的上層。"""
    if x == "-":
        return None
    m = re.fullmatch(r"/srv/tp-gpu/([A-Za-z0-9._-]+)(/[A-Za-z0-9._-]+)*/?", x)
    if m and m.group(1) == "export":    # 只在 GPU 角色包：指定資料夾
        return "不能是 export：那裡是每位同事的工作資料夾（指定資料夾）"
    real = os.path.realpath(P(x))
    root = os.path.realpath(P("/srv/tp-gpu"))
    if (not m or m.group(1) in (".", "..") or re.fullmatch(r"build|user\d+|users\.json", m.group(1))
            or ".." in x.split("/") or not os.path.isdir(P(x))
            or os.path.commonpath([real, root]) != root or real == root
            or os.path.relpath(real, root).split(os.sep)[0] != m.group(1)
            or re.fullmatch(r"extra(-new)?", m.group(1))):
        return ("要是 /srv/tp-gpu/ 底下已經存在的子目錄（例如 /srv/tp-gpu/datasets），"
                "不能是 build、extra 或某位同事的目錄")
    return None


def vm_data():
    reg = reg_load()
    say("核准給容器用的資料會以唯讀掛在每個容器的 /data。放在這裡的資料會被 Claude 讀到、送到 Anthropic 處理，請先核准。")
    v = ask("資料目錄（要在 /srv/tp-gpu/ 底下；輸入 - 表示不掛）", reg.get("data") or "-", check=check_data_dir)
    reg["data"] = "" if v == "-" else v.rstrip("/")
    reg_save(reg)
    if write_file(f"{BUILD}/compose.yaml", compose_text(reg)):
        mark_restart(reg)
        restart_containers("新的 /data 設定")


def vm_limits():
    reg = reg_load()
    reg["mem_gb"] = ask_mem(reg["mem_gb"])
    n = cpu_count()
    reg["cpus"] = int(ask(f"每個容器最多用幾個 CPU（這台 VM 有 {n} 個；0 表示不限制）", reg["cpus"],
                          check=lambda v: None if v.isdigit() and int(v) <= n else f"要是 0 到 {n} 之間的整數"))
    reg_save(reg)
    if write_file(f"{BUILD}/compose.yaml", compose_text(reg)):
        mark_restart(reg)
        restart_containers("新的資源上限")


# ======================================================================
# 建置用的電腦
# ======================================================================
CUDA_CHOICES = [
    ("1", "CUDA 12.6（預設；VM 的驅動支援 12.6 以上）", None, None),
    ("2", "CUDA 12.8（VM 的驅動支援 12.8 以上）", "nvidia/cuda:12.8.1-runtime-ubuntu24.04",
     "https://download.pytorch.org/whl/cu128"),
]


# ==== 建置用的電腦：補齊 Docker、建置前檢查（只放進 build 角色包；Switch、GPU 角色包沒有這一段）====
BUILD_UBUNTU = {"22.04": "jammy", "24.04": "noble"}      # 自動安裝 Docker 只支援這兩版
BUILD_DOCKER_PKGS = ["docker-ce", "docker-ce-cli", "containerd.io", "docker-buildx-plugin"]
BUILD_MIN_FREE = 12 * 1024 ** 3     # 匯出 tp-gpu-base.tar.gz 至少要的空間（分發工具檢查的也是這個數）
BUILD_SITES = ("https://registry-1.docker.io/v2/", "https://pypi.org/simple/", "https://files.pythonhosted.org/",
               "https://download.pytorch.org/whl/")


def build_engine():
    """docker version 的結果；沒有 docker 指令時是 None。"""
    try:
        return run(["docker", "version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"],
                   check=False, capture=True, show=False)
    except Fail:
        return None


def build_why(r):
    for text in (r.stderr, r.stdout):
        lines = (text or "").strip().splitlines()
        if lines:
            return lines[-1][:200]
    return f"結束碼 {r.returncode}"


def build_docker_group():
    """/etc/group 裡 docker 群組的 (GID, 成員)；沒有這個群組時是 None。"""
    for line in (read_text(P("/etc/group")) or "").splitlines():
        f = line.split(":")
        if len(f) == 4 and f[0] == "docker" and f[2].isdigit():
            return int(f[2]), [m for m in f[3].split(",") if m]
    return None


def build_in_docker_group(user):
    grp = build_docker_group()
    if grp is None:
        return False
    try:
        primary = pwd.getpwnam(user).pw_gid
    except KeyError:
        primary = None
    return user in grp[1] or primary == grp[0]


def build_ready():
    """確認這個帳號能用 Docker。缺的時候：一般帳號說明怎麼補；用 sudo 執行時，說明、問過以後補齊。
    回傳 False：這次補齊了條件，先不建置（照提示重新登入，不用 sudo 再執行）。"""
    root = os.geteuid() == 0
    try:
        user = os.environ.get("SUDO_USER", "") if root else pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        user = str(os.getuid())
    user = "" if user == "root" else user
    engine = build_engine()
    usable = engine is not None and engine.returncode == 0
    if usable and not (root and user and not build_in_docker_group(user)):
        return True                     # 和以前一樣往下做（用 sudo 執行而什麼都不缺時，也照以前用 root 建置）
    machine = os.uname().machine
    if machine not in ("x86_64", "amd64"):
        raise Fail(f"這台的 CPU 是 {machine}：GPU VM 是 x86_64（amd64），請改用 x86_64 的 Linux 電腦建置")
    osr = os_release()
    codename = BUILD_UBUNTU.get(osr.get("VERSION_ID", "")) if osr.get("ID") == "ubuntu" else None
    manual = (f"腳本只會在 Ubuntu 22.04、24.04 自動安裝 Docker，這台是 {osr.get('PRETTY_NAME') or '不明的系統'}："
              "請照 Docker 官方文件安裝 Docker Engine 和 Buildx")
    if not root:
        grp = build_docker_group()
        if engine is not None and grp and build_in_docker_group(user) and grp[0] not in os.getgroups():
            raise Fail(f"{user} 已經加進 docker 群組，但這次登入還沒生效：請登出再登入，再執行一次")
        if engine is None and codename is None:
            raise Fail(f"這台還沒有 Docker。{manual}，把 {user} 加進 docker 群組，重新登入後再執行")
        why = "這台還沒有 Docker" if engine is None else f"{user} 還不能使用 Docker（{build_why(engine)}）"
        raise Fail(f"{why}。請改用 sudo 執行一次：sudo python3 -I gpu-side.py build"
                   "（會先說明要做什麼，問過才做；做完照提示，之後不用 sudo）")
    todo = []
    if engine is None:
        if codename is None:
            raise Fail(f"這台還沒有 Docker。{manual}" + (f"，把 {user} 加進 docker 群組" if user else ""))
        todo.append(("install", f"從 Docker 官方的套件庫（download.docker.com）安裝 {'、'.join(BUILD_DOCKER_PKGS)}"))
    if not usable:
        todo.append(("start", "啟動 Docker 服務，並設成開機時自動啟動（systemctl enable --now docker）"))
    if user and not build_in_docker_group(user):
        todo.append(("group", f"把 {user} 加進 docker 群組，之後 {user} 不用 sudo 就能建置。"
                              f"能用 Docker 等於有這台的 root 權限：這台只用來建置、沒有內部資料，所以可以接受"))
    say("這台要先補齊這些，才能建置：")
    for i, (_, text) in enumerate(todo, 1):
        say(f"  {i}. {text}")
    if not yes("執行？"):
        raise Stop("選擇先不補齊")
    done = [k for k, _ in todo]
    log("補齊建置的條件：" + "、".join(done))
    if "install" in done:
        missing = [p for p in ("ca-certificates", "curl") if not pkg_installed(p)]
        if missing:
            apt_install(missing)
        mkdir("/etc/apt/keyrings")
        key = run(["curl", "-fsSL", "https://download.docker.com/linux/ubuntu/gpg"], capture=True).stdout
        write_file("/etc/apt/keyrings/docker.asc", key)
        write_file("/etc/apt/sources.list.d/docker.list", "deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc] "
                   f"https://download.docker.com/linux/ubuntu {codename} stable\n")
        apt_install(BUILD_DOCKER_PKGS)
    if "start" in done:
        run(["systemctl", "enable", "--now", "docker"])
    if "group" in done:
        run(["usermod", "-aG", "docker", user])
    engine = build_engine()
    if engine is None or engine.returncode:
        raise Fail("Docker 還是不能用" + (f"（{build_why(engine)}）" if engine else "") + "：請看 systemctl status docker")
    if user and not build_in_docker_group(user):
        raise Fail(f"{user} 沒有加進 docker 群組：請看 /etc/group 的 docker 那一行")
    ok("Docker 可以用了" + (f"，{user} 也在 docker 群組裡" if user else ""))
    if not user:
        say("接下來再執行一次：")
    elif "group" in done:
        say(f"接下來：{user} 先登出再登入（加進 docker 群組要重新登入才生效），再用 {user} 執行（不用 sudo）：")
    else:
        say(f"接下來用 {user} 執行（不用 sudo）：")
    say("  python3 -I gpu-side.py build")
    return False


def build_site_ok(url):
    """連得到 url 嗎？有回應就算（包括 401、404 這類錯誤碼）。照環境變數 https_proxy 經 proxy。"""
    import urllib.error
    import urllib.request
    try:
        urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=10).close()
    except urllib.error.HTTPError:
        return True
    except Exception:
        return False
    return True


def build_base_ready():
    """完整建置前：放得下匯出的映像檔、連得到要下載的網站。"""
    here = os.getcwd()
    free = shutil.disk_usage(here).free
    if free < BUILD_MIN_FREE:
        raise Fail(f"{here} 所在的磁碟只剩 {free / 1024 ** 3:.1f} GiB 可用：匯出 tp-gpu-base.tar.gz 至少要 12 GiB，"
                   "Docker 存映像還要另外的空間。清出空間後再執行")
    hosts = [url.split("/")[2] for url in BUILD_SITES]
    say("確認連得到建置要下載的網站…")
    bad = [h for h, url in zip(hosts, BUILD_SITES) if not build_site_ok(url)]
    if not bad:
        ok("連得到 " + "、".join(hosts))
        return
    warn(f"連不到 {'、'.join(bad)}：建置要從這些網站下載，現在建置多半會失敗。")
    say("這台要經過 proxy 才能上網，而 proxy 只設在 Docker 裡、這裡測不到時，才繼續。")
    if not yes("仍要繼續建置？", False):
        raise Stop("先確認網路再建置")


def build_role():
    global ROLE
    ROLE = "build"
    say("==== 建置用的電腦（建置共用映像 tp-gpu-base，或打包加裝的 Python 套件）====")
    say("建置時要從 Docker Hub、PyPI、download.pytorch.org 下載並執行套件的安裝步驟，")
    say("所以請在可以上網、沒有內部資料的電腦上做。GPU 伺服器和 VM 都不用連到這些網站。")
    if not build_ready():               # 只在 build 角色包：缺 Docker 時說明，用 sudo 執行時補齊
        return
    engine = run(["docker", "version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"],
                 check=False, capture=True, show=False)
    if engine.returncode:
        raise Fail("無法連線到 Docker，請確認建置帳號有權使用 Docker。")
    if (engine.stdout or "").strip() not in ("linux/amd64", "linux/x86_64"):
        raise Fail("此 GPU VM 為 amd64。請在 Linux amd64 Docker 引擎上製作對應的共用映像。")
    c = choose("要做什麼？", [
        ("1", "建置完整的共用映像 tp-gpu-base（第一次、換 CUDA 或 PyTorch、加系統套件、定期更新）"),
        ("2", f"只打包 container/{EXTRA_REQ} 列的 Python 套件（小檔案：VM 不用換映像，容器不用重新啟動）")])
    if c == "q":
        raise Stop("沒有選要做什麼")
    if c == "2":
        build_extra()
    else:
        build_base()


def build_base():
    build_base_ready()                  # 只在 build 角色包：磁碟空間、網路
    try:
        extra = read_extra_req(os.path.join(KIT, "container", EXTRA_REQ))
    except Fail:
        extra = []
    if extra:
        say(f"container/{EXTRA_REQ} 列了加裝的套件：{'、'.join(extra)}。")
        say("VM 換上新的共用映像時，照舊映像打包的加裝套件要清掉。要一直用的，建議先移到 requirements.txt 再建置；")
        say("或建置完再選 2，照新映像重新打包一份。")
        if not yes("繼續建置？"):
            raise Stop("先不建置")
    c = choose("VM 裡的驅動支援到哪個 CUDA 版本？（在 VM 執行 nvidia-smi，看右上角的 CUDA Version；"
               "還不知道就選 1）", [(k, t) for k, t, _, _ in CUDA_CHOICES])
    if c == "q":
        raise Stop("沒有選 CUDA 版本")
    _, _, base, index = next(x for x in CUDA_CHOICES if x[0] == c)
    args = []
    if base:
        args = ["--build-arg", f"BASE_IMAGE={base}", "--build-arg", f"TORCH_INDEX_URL={index}"]
    if yes("全部重新下載，不用上次建置留下的快取？（定期更新系統套件、PyTorch 時選 y；"
           "只改了 requirements.txt 選 n：沿用上次下載的 PyTorch 和系統套件，快很多）", False):
        args += ["--pull", "--no-cache"]
    out = os.path.abspath("tp-gpu-base.tar.gz")
    run(["docker", "build", "-f", "Dockerfile.base", "-t", "tp-gpu-base:latest", *args, "."],
        cwd=os.path.join(KIT, "container"))
    say(f"  $ docker save tp-gpu-base:latest | gzip > {out}")
    try:
        # Keep all temporary data private and away from the final filename until success.
        with tempfile.TemporaryDirectory(dir=os.path.dirname(out), prefix=".tp-export-") as work:
            partial = os.path.join(work, "image.gz")
            proc = subprocess.Popen(["docker", "save", "tp-gpu-base:latest"], stdout=subprocess.PIPE)
            try:
                with proc.stdout as pipe, gzip.open(partial, "wb", compresslevel=6) as stream:
                    shutil.copyfileobj(pipe, stream, length=1024 * 1024)
                if proc.wait() != 0:
                    raise Fail("docker save 失敗，未替換先前映像。請檢查 Docker 後重試。")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
            os.replace(partial, out)
    except OSError as e:
        raise Fail("共用映像匯出失敗，請核實剩餘空間與權限後重試：" + str(e)) from e
    digest = sha256_file(out)
    log(f"建置 {out}，SHA-256 {digest}")
    ok(f"共用映像存成 {out}")
    say(f"SHA-256：{digest}")
    say("把這個檔案搬到 GPU 伺服器，再 scp 進 VM（tpadmin 的家目錄）。VM 裡的 gpu-side.py 會要你貼上這個 SHA-256。")


# requirements-extra.txt 的一行：套件名稱，可以加 [extras] 和版本條件。不接受網址、路徑和 pip 的選項。
REQ_RE = re.compile(r"(?P<name>[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)(?:\[[A-Za-z0-9._-]+(?:,[A-Za-z0-9._-]+)*\])?"
                    r"(?:(?:===|==|!=|~=|<=|>=|<|>)[A-Za-z0-9.*+!_-]+(?:,(?:===|==|!=|~=|<=|>=|<|>)[A-Za-z0-9.*+!_-]+)*)?")
PYPI = "https://pypi.org/simple"
# 要和 PyTorch 同一個來源（TORCH_INDEX_URL）、同一版 CUDA 的套件：只能在完整重建時加（Dockerfile.base 的 TORCH_PACKAGES）
TORCH_FAMILY = {"torch", "torchvision", "torchaudio", "triton"}
PKG_LIST = ("import importlib.metadata as m, json, platform, re\n"
            "print(json.dumps({'python': platform.python_version(), 'packages': {re.sub(r'[-_.]+', '-', "
            "d.metadata['Name']).lower(): d.version for d in m.distributions() if d.metadata['Name']}}))")


def read_extra_req(path):
    """requirements-extra.txt：一行一個套件，# 之後是註解。"""
    reqs = []
    for i, line in enumerate((read_text(path) or "").splitlines(), 1):
        line = re.sub(r"\s+", "", line.split("#", 1)[0])
        if not line:
            continue
        if not REQ_RE.fullmatch(line):
            raise Fail(f"{path} 第 {i} 行看不懂：{line}（只能寫套件名稱和版本，例如 lightgbm 或 lightgbm==4.5.0）")
        reqs.append(line)
    return reqs


def base_python(*args, network=False, mounts=(), user="65534:65534", capture=True, show=True):
    """在拋棄式的 tp-gpu-base 容器裡執行 /opt/venv/bin/python3：系統檔案唯讀、沒有特權。"""
    cmd = ["docker", "run", "--rm", "--read-only", "--tmpfs", "/tmp", "--cap-drop", "ALL",
           "--security-opt", "no-new-privileges", "--user", user, "-e", "HOME=/tmp", "-e", "PIP_CONFIG_FILE=/dev/null"]
    if not network:
        cmd += ["--network", "none"]
    for host, ctr, ro in mounts:
        cmd += ["-v", f"{host}:{ctr}" + (":ro" if ro else "")]
    return run(cmd + ["--entrypoint", "/opt/venv/bin/python3", "tp-gpu-base:latest", "-I", *args], capture=capture,
               show=show)


def json_out(r, what):
    try:
        v = json.loads(r.stdout or "")
    except ValueError:
        v = None
    if not isinstance(v, dict):
        raise Fail(f"看不懂{what}：{(r.stdout or '').strip()[:200]}")
    return v


def build_extra():
    path = os.path.join(KIT, "container", EXTRA_REQ)
    reqs = read_extra_req(path)
    if not reqs:
        raise Stop(f"{path} 還沒有列任何套件：一行一個，例如 lightgbm 或 lightgbm==4.5.0")
    names = {norm_name(REQ_RE.match(r).group("name")): r for r in reqs}
    torch = sorted(set(names) & TORCH_FAMILY)
    if torch:
        raise Fail(f"{'、'.join(torch)} 要和 PyTorch 同一個來源、同一版 CUDA：請加在 Dockerfile.base 的 TORCH_PACKAGES，"
                   "完整重建共用映像")
    layers = base_layers()
    if layers is None:
        raise Fail("這台沒有 tp-gpu-base:latest：要在建置共用映像的那台電腦打包，而且 VM 裡的共用映像要是那台最後建置的這一個")
    say("要加裝的套件：" + "、".join(reqs))
    say("讀取共用映像裡現有的套件…")
    base = json_out(base_python("-c", PKG_LIST, show=False), "共用映像裡的套件清單")
    have = [f"{r}（已經有 {base['packages'][n]}）" for n, r in names.items() if n in base["packages"]]
    if have:
        raise Fail(f"共用映像裡已經有：{'、'.join(have)}。請從 {path} 拿掉"
                   "（要換版本的話，改 requirements.txt，完整重建共用映像）")
    say("找出要下載的套件（以映像裡現有的版本為準）…")
    report = json_out(base_python("-m", "pip", "install", "--dry-run", "--quiet", "--report", "-",
                                  "--only-binary=:all:", "--no-cache-dir", "--disable-pip-version-check",
                                  "--index-url", PYPI, *reqs, network=True), "pip 的結果")
    pkgs = {}
    for item in report.get("install") or []:
        meta, info = item.get("metadata") or {}, item.get("download_info") or {}
        name, version, url = norm_name(meta.get("name") or ""), meta.get("version") or "", info.get("url") or ""
        arch = info.get("archive_info") or {}
        sha = (arch.get("hashes") or {}).get("sha256") or (arch.get("hash") or "").partition("sha256=")[2]
        if not (name and version and url.endswith(".whl") and re.fullmatch(r"[0-9a-f]{64}", sha or "")):
            raise Fail(f"看不懂 pip 的結果：{name or '?'} {version or '?'} {url or '?'}")
        pkgs[name] = (version, sha)
    clash = [f"{n} {base['packages'][n]} → {v}" for n, (v, _) in sorted(pkgs.items()) if n in base["packages"]]
    if clash:
        raise Fail("要換掉共用映像裡的套件，加裝做不到：" + "、".join(clash) + "。請改 requirements.txt，完整重建共用映像"
                   "（或在 requirements-extra.txt 指定和映像相容的版本）")
    torch = sorted(set(pkgs) & TORCH_FAMILY)
    if torch:
        raise Fail(f"會一起裝上 {'、'.join(torch)}：這些要和 PyTorch 同一個來源，請完整重建共用映像")
    if not pkgs:
        raise Fail("沒有要下載的套件")
    say("要打包的套件（連同相依的）：" + "、".join(f"{n} {v}" for n, (v, _) in sorted(pkgs.items())))
    work = tempfile.mkdtemp(prefix="tp-gpu-extra-")
    try:
        lock, site = os.path.join(work, "lock.txt"), os.path.join(work, "site")
        with open(lock, "w", encoding="utf-8") as f:
            f.writelines(f"{n}=={v} --hash=sha256:{sha}\n" for n, (v, sha) in sorted(pkgs.items()))
        os.mkdir(site)
        # 只下載上面列出的檔案（每個都核對 PyPI 給的 SHA-256），裝進 site/：只解開 wheel，不執行套件的程式
        base_python("-m", "pip", "install", "--no-deps", "--only-binary=:all:", "--require-hashes", "--no-cache-dir",
                    "--disable-pip-version-check", "--index-url", PYPI, "--target", "/tp/site", "-r", "/tp/lock.txt",
                    network=True, user=f"{os.getuid()}:{os.getgid()}", capture=False,
                    mounts=[(lock, "/tp/lock.txt", True), (site, "/tp/site", False)])
        want = {n: v for n, (v, _) in pkgs.items()}
        if dist_infos(site) != want:
            raise Fail("裝好的套件和預期的不同：" + pkgs_text(dist_infos(site)))
        man = {"format": 1, "made": time.strftime("%Y-%m-%d %H:%M"), "requested": reqs, "packages": want,
               "base_layers": layers, "python": base["python"]}
        out = os.path.abspath(EXTRA_FILE)
        with tempfile.TemporaryDirectory(dir=os.path.dirname(out), prefix=".tp-export-") as stage:
            partial = os.path.join(stage, "extra.gz")
            write_extra_tar(partial, man, site)
            os.replace(partial, out)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    digest = sha256_file(out)
    log(f"打包加裝套件 {out}，SHA-256 {digest}：{pkgs_text(want)}")
    ok(f"加裝套件存成 {out}（{os.path.getsize(out) / 1e6:.0f} MB）")
    say(f"SHA-256：{digest}")
    say("和共用映像一樣搬進 VM（先到 GPU 伺服器，再 scp 進 VM 的 tpadmin 家目錄），在 VM 的選單選「加裝 Python 套件」，"
        "貼上這個 SHA-256。裝好馬上能用：VM 不用換映像，容器也不用重新啟動。")


def write_extra_tar(dst, man, site):
    """manifest.json 加上 site/：檔案的擁有者一律記成 root，權限只有 755、644 兩種。"""
    def norm(ti):
        if not (ti.isfile() or ti.isdir()):
            raise Fail(f"pip 裝出了不是一般檔案的 {ti.name}：不支援")
        ti.uid = ti.gid = 0
        ti.uname = ti.gname = "root"
        ti.mode = 0o755 if ti.isdir() or ti.mode & 0o111 else 0o644
        return ti
    data = (json.dumps(man, ensure_ascii=False, indent=1, sort_keys=True) + "\n").encode()
    try:
        with tarfile.open(dst, "w:gz") as tar:
            ti = tarfile.TarInfo("manifest.json")
            ti.size, ti.mode, ti.mtime, ti.uname, ti.gname = len(data), 0o644, int(time.time()), "root", "root"
            tar.addfile(ti, io.BytesIO(data))
            tar.add(site, arcname="site", filter=norm)
    except BaseException:
        if os.path.exists(dst):
            os.remove(dst)
        raise


# ======================================================================
# 移除這台的 tp 設定（sudo python3 -I gpu-side.py remove）
# ======================================================================

def shell_value(path, key):
    """KEY=VALUE 格式的設定檔裡 key 的值（最後一個為準）；沒有是 None。"""
    m = re.findall(rf"^\s*{key}=(.*)$", read_text(P(path)) or "", re.M)
    return m[-1].strip().strip("'\"") if m else None


def restore_vars(path, keys):
    """set_shell_vars 改過的設定檔：keys 改回 .tp-bak 裡的值（備份裡沒有的，刪掉那一行），其他內容不動。"""
    old = (read_text(P(path + ".tp-bak")) or "").splitlines()
    cur = (read_text(P(path)) or "").splitlines()
    for k in keys:
        was = [line for line in old if re.match(rf"\s*{k}=", line)]
        idx = [i for i, line in enumerate(cur) if re.match(rf"\s*{k}=", line)]
        if idx and was:
            cur[idx[-1]] = was[-1]
        elif idx:
            del cur[idx[-1]]
    write_file(path, "".join(line + "\n" for line in cur))
    rm_path(path + ".tp-bak")


def nft_table(table):
    if not shutil.which("nft"):
        return False
    return run(["nft", "list", "table", *table.split()], check=False, capture=True, show=False).returncode == 0


# ---- GPU 伺服器 ----

def other_hugepages():
    """這個腳本之外的 sysctl 設定檔裡的 vm.nr_hugepages（照 sysctl --system 的順序，最後一個為準）；沒有是 0。"""
    files = {}
    for d in ("/usr/lib/sysctl.d", "/lib/sysctl.d", "/usr/local/lib/sysctl.d", "/run/sysctl.d", "/etc/sysctl.d"):
        try:
            names = os.listdir(P(d))
        except OSError:
            continue
        for n in names:
            if n.endswith(".conf") and n != os.path.basename(HUGEPAGES_CONF):
                files[n] = f"{d}/{n}"       # 同名的檔案以後面的資料夾為準（/etc 最優先）
    value = 0
    for path in [files[n] for n in sorted(files)] + ["/etc/sysctl.conf"]:
        for line in (read_text(P(path)) or "").splitlines():
            m = re.match(r"\s*-?\s*vm[./]nr_hugepages\s*=\s*(\d+)\s*$", line)
            if m:
                value = int(m.group(1))
    return value


def restore_other_vms(st):
    """設定時限制過 CPU 的其他 VM：改回原來的 cpuset（原來沒有就拿掉），執行中的也馬上改。"""
    online = (read_text(P("/sys/devices/system/cpu/online")) or "").strip()
    have = set(domains())
    ET.register_namespace("libosinfo", "http://libosinfo.org/xmlns/libvirt/domain/1.0")
    for d, orig in sorted((st.get("other_vms") or {}).items()):
        text = vm_xml(name=d) if d in have else None
        if not text:
            continue
        root = ET.fromstring(text)
        v = root.find("vcpu")
        if v is None:
            continue
        if orig:
            v.set("cpuset", orig)
        else:
            v.attrib.pop("cpuset", None)
        with tempfile.NamedTemporaryFile("w", suffix=".xml", encoding="utf-8") as f:
            f.write(ET.tostring(root, encoding="unicode"))
            f.flush()
            run([*VIRSH, "define", f.name], check=False)
        if dom_running(d) and (orig or online):
            pin_other_live(d, orig or online)
        ok(f"{d} 的 CPU 改回{('只用 ' + orig) if orig else '不限制'}")


def unreserve(st):
    """拿掉保留給 VM 的資源：GPU 伺服器自己的程式又可以用所有的 CPU 和大分頁；放掉保留的大分頁。"""
    rm_path(RESERVE_CONF)
    if rm_path(HUGEPAGES_CONF):
        run(["sysctl", "-w", f"vm.nr_hugepages={other_hugepages()}"], check=False)
    for s in SLICES:
        f = f"/etc/systemd/system.control/{s}.d/50-AllowedCPUs.conf"
        if os.path.exists(P(f)):
            run(["systemctl", "set-property", s, "AllowedCPUs="], check=False)
            rm_path(f)
            rmdir_empty(os.path.dirname(f))
    rmdir_empty("/etc/systemd/system.control")
    run(["systemctl", "daemon-reload"])
    for s in SLICES:
        for name in ("hugetlb.2MB.max", "hugetlb.2MB.rsvd.max"):
            p = P(f"/sys/fs/cgroup/{s}/{name}")
            if (read_text(p) or "max").strip() != "max":
                try:
                    with open(p, "w") as f:
                        f.write("max")
                    log(f"{s} 的 {name} 改回 max")
                except OSError as e:
                    warn(f"{s} 的 {name} 改不回 max（{e.strerror}）：重新開機後就會恢復")
    restore_other_vms(st)
    st.pop("other_vms", None)
    save_state(st)


def gpu_remove_vm():
    if dom_running():
        run([*VIRSH, "shutdown", VM_NAME], check=False)
        say(f"等 {VM_NAME} 關機（最多 3 分鐘）…")
        deadline = time.time() + (3 if TEST else 180)
        while dom_running() and time.time() < deadline:
            time.sleep(0.2 if TEST else 3)
        if dom_running():
            say(f"{VM_NAME} 3 分鐘內沒有關機（可能 VM 裡有程式擋住，或 VM 已經沒有回應）。")
            if not yes("強制關掉它？（像拔掉電源：VM 裡還沒寫進磁碟的資料會不見）", False):
                raise Fail(f"{VM_NAME} 還在執行：可以先進 VM 正常關機（sudo poweroff），再執行一次")
            run([*VIRSH, "destroy", VM_NAME])
    if run([*VIRSH, "undefine", "--nvram", VM_NAME], check=False).returncode != 0:
        run([*VIRSH, "undefine", VM_NAME])


def stop_vm_proxies():
    run(["systemctl", "disable", "--now", *[f"tp-vm-proxy@{p}.socket" for p in range(PORT_FIRST, PORT_LAST + 1)]],
        check=False, show=False)
    say(f"  $ systemctl disable --now tp-vm-proxy@{{{PORT_FIRST}..{PORT_LAST}}}.socket")
    run(["systemctl", "stop", "tp-vm-proxy@*.service"], check=False)


def remove_hook(hook):
    rm_path(hook)
    rmdir_empty(os.path.dirname(hook))
    rmdir_empty("/etc/libvirt/hooks")
    run(["systemctl", "restart", "libvirtd"], check=False)    # 讓 libvirt 不再用這個 hook；執行中的 VM 不受影響


def ufw_rules():
    """ufw 裡設定時加的規則（允許 Switch 連到轉送埠）：[(來源, 目的)]。換過位址留下的舊規則也算；
    ufw 沒有啟用時 ufw status 不列規則，所以也看 ufw show added。"""
    if not shutil.which("ufw"):
        return []
    ports, ip = f"{PORT_FIRST}:{PORT_LAST}", r"\d+\.\d+\.\d+\.\d+(?:/\d+)?"
    r = run(["ufw", "show", "added"], check=False, capture=True, show=False)
    found = re.findall(rf"^ufw allow from ({ip}) to ({ip}) port {ports} proto tcp\s*$", r.stdout or "", re.M)
    r = run(["ufw", "status"], check=False, capture=True, show=False)
    found += [(fr, to) for to, fr in re.findall(rf"^({ip}) {ports}/tcp\s+ALLOW(?: IN)?\s+({ip})\s*$", r.stdout or "", re.M)]
    return sorted(set(found))


def remove_vm_firewall():
    script = "/srv/tp-vm/vm-firewall.sh"
    run(["sh", P(script) if os.path.exists(P(script)) else os.path.join(KIT, "host", "vm-firewall.sh"), "remove"])
    rm_path("/etc/default/tp-vm-firewall")
    rm_path("/run/tp-vm-firewall.lock")


def remove_vfio():
    rm_path(GRUB_DROPIN)
    rm_path(MODPROBE_CONF)
    bak = read_text(P(INITRAMFS_MODULES + ".tp-bak"))
    if bak is not None:
        had = {line.strip() for line in bak.splitlines()}
        cur = (read_text(P(INITRAMFS_MODULES)) or "").splitlines()
        keep = [x for x in cur if not (x.strip() in ("vfio", "vfio_iommu_type1", "vfio_pci") and x.strip() not in had)]
        write_file(INITRAMFS_MODULES, "".join(x + "\n" for x in keep))
        rm_path(INITRAMFS_MODULES + ".tp-bak")
    run(["update-grub"])
    run(["update-initramfs", "-u", "-k", "all"])


def gpu_remove():
    begin("gpu", "GPU 伺服器：移除這台的 tp 設定", removing=True)
    st = load_state()
    items, after = [], []
    if os.path.exists(P("/etc/systemd/system/tp-vm-guard.timer")) or unit_wants(["tp-vm-guard."]):
        def guard_off():
            run(["systemctl", "disable", "--now", "tp-vm-guard.timer"], check=False)
            run(["systemctl", "stop", "tp-vm-guard.service"], check=False)
        items.append(("每分鐘的檢查 tp-vm-guard（先停掉，免得移除到一半它又套用回去）", guard_off, None))
    if vm_exists():
        items.append((f"VM {VM_NAME}（{'執行中，先正常關機' if dom_running() else '已經關機'}）：刪除它的設定和 UEFI 變數",
                      gpu_remove_vm, None))
    disks = [f for f in (DISK, DISK + ".tp-new") if os.path.exists(P(f))]
    if disks:
        gb = sum(os.stat(P(f)).st_blocks for f in disks) * 512 / 2 ** 30

        def rm_disks():
            for f in disks:
                rm_path(f)
            after.remove(kept)
        kept = f"留下的 VM 磁碟：{DISK}。要重新設定時，GPU 伺服器的步驟會直接用這個磁碟（VM 裡的設定和同事的檔案都還在）"
        after.append(kept)
        items.append((f"VM 的磁碟 {DISK}：目前佔 {gb:.1f} GB，VM 裡的一切（包括同事的檔案和容器）都在裡面", rm_disks,
                      f"也刪除 VM 的磁碟 {DISK}？刪了就救不回來（同事的檔案都在裡面）"))
    dl = [f for f in (SEED, f"{IMAGES}/{IMAGE_FILE}") if os.path.exists(P(f))]
    if IMAGE_FILE in (read_text(P(f"{IMAGES}/SHA256SUMS")) or ""):
        dl += [f"{IMAGES}/{n}" for n in ("SHA256SUMS", "SHA256SUMS.gpg") if os.path.exists(P(f"{IMAGES}/{n}"))]
    if dl:
        items.append(("下載的 Ubuntu 雲端映像、驗證用的檔案、VM 第一次開機用的設定光碟：" + "、".join(dl),
                      lambda: [rm_path(f) for f in dl], None))
    if os.path.exists(P("/etc/systemd/system/tp-vm-proxy@.socket")) or unit_wants(["tp-vm-proxy@"]):
        items.append((f"轉送埠 tp-vm-proxy@{PORT_FIRST}–{PORT_LAST}（同事連進 VM 的入口；正在用的連線會中斷）",
                      stop_vm_proxies, None))
    hook = "/etc/libvirt/hooks/qemu.d/tp-gpu-vm"
    if os.path.exists(P(hook)):
        items.append(("libvirt hook（VM 啟動前的檢查；擋下用到保留資源的其他 VM 的也是它）；之後重新啟動 libvirtd",
                      lambda: remove_hook(hook), None))
    rules = ufw_rules()
    if rules:
        items.append(("ufw 的規則：" + "、".join(f"允許 {fr} 連到 {to} 的 {PORT_FIRST}:{PORT_LAST} 埠" for fr, to in rules),
                      lambda: [run(["ufw", "delete", "allow", "proto", "tcp", "from", fr, "to", to, "port",
                                    f"{PORT_FIRST}:{PORT_LAST}"], check=False) for fr, to in rules], None))
    if os.path.exists(P("/etc/default/tp-vm-firewall")) or nft_table("inet tp_vm"):
        items.append(("GPU 伺服器的防火牆（nftables 的 inet tp_vm 表）和 /etc/default/tp-vm-firewall",
                      remove_vm_firewall, None))
    if net_info("tp-vm") is not None:
        def drop_net():
            run([*VIRSH, "net-destroy", "tp-vm"], check=False)
            run([*VIRSH, "net-undefine", "tp-vm"])
        items.append(("VM 專用的隔離網路 tp-vm（tpvm0）", drop_net, None))
    d = net_info("default")
    if d is not None and d.get("Autostart") != "yes" and (
            st.get("default_net_off") or "net-autostart --disable default →" in (read_text(P(LOG_FILE)) or "")):
        def default_on():
            run([*VIRSH, "net-autostart", "default"], check=False)
            run([*VIRSH, "net-start", "default"], check=False)
        items.append(("libvirt 預設的 NAT 網路 default：設定時停用了，改回開機自動啟動，也馬上啟動", default_on, None))
    drops = [f"/etc/systemd/system.control/{s}.d/50-AllowedCPUs.conf" for s in SLICES]
    limited = [s for s in SLICES for f in ("hugetlb.2MB.max", "hugetlb.2MB.rsvd.max")
               if (read_text(P(f"/sys/fs/cgroup/{s}/{f}")) or "").strip() == "0"]
    if any(os.path.exists(P(f)) for f in (RESERVE_CONF, HUGEPAGES_CONF, *drops)) or limited or st.get("other_vms"):
        items.append(("保留給 VM 的 CPU 和記憶體：GPU 伺服器自己的程式改回可以用所有的 CPU 和大分頁，放掉保留的大分頁"
                      + ("；其他 VM 的 CPU 改回原來的設定" if st.get("other_vms") else ""), lambda: unreserve(st), None))
    lg = "/etc/default/libvirt-guests"
    if os.path.exists(P(lg + ".tp-bak")):
        items.append((f"{lg} 的 ON_SHUTDOWN、SHUTDOWN_TIMEOUT 改回設定前的值",
                      lambda: restore_vars(lg, ("ON_SHUTDOWN", "SHUTDOWN_TIMEOUT")), None))
    if any(os.path.exists(P(f)) for f in (GRUB_DROPIN, MODPROBE_CONF, INITRAMFS_MODULES + ".tp-bak")):
        def no_vfio():
            remove_vfio()
            after.append("要重新開機（sudo reboot），顯示卡才會回到 GPU 伺服器原本的驅動；在那之前它還是由 vfio-pci 接管")
        items.append(("GPU 直通的開機設定（IOMMU、vfio-pci.ids、vfio-pci 先載入），再執行 update-grub、update-initramfs",
                      no_vfio, None))
    units = [f"/etc/systemd/system/{u}" for u in ("tp-vm-guard.service", "tp-vm-guard.timer", "tp-vm-proxy@.service",
                                                   "tp-vm-proxy@.socket")]
    if any(os.path.exists(P(f)) for f in units) or os.path.isdir(P("/srv/tp-vm")):
        def rm_units():
            for f in units + unit_wants(["tp-vm-guard.", "tp-vm-proxy@"]) + ["/srv/tp-vm"]:
                rm_path(f)
            run(["systemctl", "daemon-reload"])
        items.append(("systemd 的單元檔（tp-vm-guard、tp-vm-proxy@）和 /srv/tp-vm（防火牆和檢查程式）", rm_units, None))
    items += direct_remove_items()      # 只在 GPU 角色包：直連的服務、金鑰和帳號
    old, notes = dbg_found()
    items += old + removed_state("gpu")
    pkgs = st.get("pkgs") or [p for p in HOST_PKGS if pkg_installed(p)]
    if pkgs:
        notes.append(f"{'設定時裝的' if st.get('pkgs') else '設定時可能裝了的'}套件不會移除（libvirt 上也許還有別的 VM）："
                     f"{' '.join(pkgs)}。不需要的話：sudo apt-get remove {' '.join(pkgs)}")
    notes.append("BIOS 的設定（VT-d、Above 4G Decoding 等）沒有改，要改回請自己進 BIOS")
    if remove_all("GPU 伺服器", items, notes):
        for a in after:
            say(a)


# ---- VM（tp-gpu-vm）----

def tp_containers():
    if not shutil.which("docker"):
        return []
    r = run(["docker", "ps", "-a", "--filter", "name=^tp-gpu-user", "--format", "{{.Names}}"],
            check=False, capture=True, show=False)
    return sorted(x for x in (r.stdout or "").split() if re.fullmatch(r"tp-gpu-user\d+", x))


def remove_vm_units():
    run(["systemctl", "disable", "--now", "tp-gpu-firewall.timer"], check=False)
    run(["systemctl", "disable", "--now", "tp-gpu.service"], check=False)     # 停止時也會停掉容器
    run(["systemctl", "stop", "tp-gpu-firewall.service"], check=False)
    for f in [f"/etc/systemd/system/{u}" for u in UNITS] + unit_wants(["tp-gpu.service", "tp-gpu-firewall."]):
        rm_path(f)
    run(["systemctl", "daemon-reload"])


def remove_containers():
    if os.path.exists(P(f"{BUILD}/compose.yaml")):
        run(["docker", "compose", "down", "--remove-orphans"], cwd=P(BUILD), check=False)
    left = tp_containers()
    if left:
        run(["docker", "rm", "-f", *left])


def remove_gpu_firewall():
    script = f"{BUILD}/firewall.sh"
    run(["sh", P(script) if os.path.exists(P(script)) else os.path.join(KIT, "container", "firewall.sh"), "remove"])
    rm_path("/etc/default/tp-gpu-firewall")
    rm_path("/run/tp-gpu-firewall.lock")


def vm_remove_all():
    begin("vm", "VM（tp-gpu-vm）：移除這台的 tp 設定", removing=True)
    items = []
    items += export_remove_items()      # 只在 GPU 角色包：先卸載指定資料夾（還掛著就停下來，什麼都不刪）
    if any(os.path.exists(P(f"/etc/systemd/system/{u}")) for u in UNITS) or unit_wants(["tp-gpu.service",
                                                                                         "tp-gpu-firewall."]):
        items.append(("服務 tp-gpu.service、tp-gpu-firewall.timer（開機時啟動容器、定時檢查防火牆）和它們的單元檔",
                      remove_vm_units, None))
    names = tp_containers()
    if names or os.path.exists(P(f"{BUILD}/compose.yaml")):
        busy = [n for n in names if programs(n)]
        items.append((f"同事的容器（{len(names)} 個）和容器的網路"
                       + (f"：{'、'.join(busy)} 裡有程式在跑，會被停掉" if busy else ""), remove_containers, None))
    if os.path.exists(P("/etc/default/tp-gpu-firewall")) or nft_table("inet tp_gpu"):
        items.append(("VM 的防火牆（nftables 的 inet tp_gpu 表）和 /etc/default/tp-gpu-firewall", remove_gpu_firewall, None))
    imgs = []
    if shutil.which("docker"):
        r = run(["docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}"], check=False, capture=True, show=False)
        imgs = sorted(x for x in (r.stdout or "").split() if re.fullmatch(r"tp-gpu-(base|user\d+):\S+", x))
    if imgs:
        def rm_images():
            run(["docker", "image", "rm", *imgs], check=False)
            run(["docker", "image", "prune", "-f"], check=False)     # 換映像時留下、沒有名稱的舊映像
        items.append(("映像：" + "、".join(imgs), rm_images, None))
    base = "/srv/tp-gpu"
    entries = sorted(os.listdir(P(base))) if os.path.isdir(P(base)) else []
    entries = [n for n in entries if n != "export"]     # 只在 GPU 角色包：指定資料夾由第一項處理
    users = [n for n in entries if re.fullmatch(r"user\d+", n)]
    kit = {"build": "build（設定包）", "users.json": "users.json（同事名單）", "users.json.tp-new": "users.json.tp-new",
           "extra": "extra（加裝的 Python 套件）", "extra-new": "extra-new"}
    mine = [n for n in entries if n in kit]
    keys = [f"{base}/{u}/keys" for u in users if os.path.lexists(P(f"{base}/{u}/keys"))]
    if mine or keys:
        def rm_kit():
            for f in [f"{base}/{n}" for n in mine] + keys:
                rm_path(f)
            rmdir_empty(base)
        items.append((f"{base} 裡 tp 的設定：" + "、".join([kit[n] for n in mine]
                                                         + (["每位同事的 keys（登入容器的公鑰）"] if keys else [])),
                      rm_kit, None))
    if users:
        def rm_users():
            for u in users:
                rm_path(f"{base}/{u}")
            rmdir_empty(base)
        items.append((f"同事的檔案：{base}/user*（{len(users)} 位：workspace、容器裡的設定）", rm_users,
                      f"也刪除同事的檔案（{base}/user*，{len(users)} 位）？刪了就救不回來"))
    if os.path.exists(P(APT_PROXY)):
        items.append((f"{APT_PROXY}（維護連線用的 apt 設定，上次沒有清掉）", lambda: rm_path(APT_PROXY), None))
    items += removed_state("vm")
    notes = ["NVIDIA 驅動、Docker、NVIDIA Container Toolkit 和它們的套件來源不會移除。整台 VM 都不要了：在 GPU 伺服器上"
             "執行 sudo python3 -I gpu-side.py remove（VM 會整台刪掉，磁碟可以選擇留下）"]
    others = [n for n in entries if n not in users and n not in kit]
    if others:
        notes.append(f"{base} 裡不是 tp 建立的：{'、'.join(others)}（例如核准給容器的資料）不會動；"
                     f"不需要的話自己刪")
    if remove_all("VM", items, notes) and any(os.path.isdir(P(f"{base}/{u}")) for u in users):
        say(f"同事的檔案留在 {base}/user*；擁有者是數字 UID（{UID_BASE} 起），之後重新新增同事時不會自動接回去。")


# ---- Switch ----

def switch_remove():
    begin("switch", "Switch：移除這台的 tp 設定", removing=True)
    items = []
    _, conf, keys = relay_paths()
    if os.path.exists(conf) or os.path.isdir(os.path.dirname(keys)) or user_exists(relay_user()):
        n = len(relay_keys())
        items.append((f"轉送帳號 {relay_user()}：sshd 設定 {conf}、金鑰清單（{n} 把）、帳號本身；正在用的連線會中斷",
                      lambda: relay("uninstall"), None))
    old, notes = dbg_found()
    items += old + removed_state("switch")
    notes.append("雲端主控臺的防火牆（安全群組）為 tp 開放的 SSH 規則，要在雲端主控臺自己刪")
    remove_all("Switch", items, notes)


# ======================================================================

def detect_role(remove=False):
    for r in ("switch", "gpu", "vm"):
        if has_state(r):
            return r
    ips = local_ipv4s()
    guess = "vm" if VM_IP in ips else "gpu" if SERVER in ips else None
    if guess and yes(f"這台看起來是{cjk_gap(ROLES_NAME[guess])}，對嗎？"):
        return guess
    opts = [("1", ROLES_NAME["switch"]), ("2", ROLES_NAME["gpu"]), ("3", ROLES_NAME["vm"])]
    c = choose("這台是哪一台？", opts if remove else opts + [("4", ROLES_NAME["build"] + "（不用 sudo）")])
    return {"1": "switch", "2": "gpu", "3": "vm", "4": "build"}.get(c)


def main(argv):
    roles = {"switch": switch_role, "gpu": gpu_role, "vm": vm_role, "build": build_role}
    removers = {"switch": switch_remove, "gpu": gpu_remove, "vm": vm_remove_all}
    global SET_SERVER
    args = argv[1:]
    SET_SERVER = args[-1:] == ["--set-server"]
    if SET_SERVER:
        args = args[:-1]
        if len(args) != 1 or args[0] not in ("gpu", "vm", "switch"):
            print("用法：gpu-side.py gpu|vm|switch --set-server", file=sys.stderr)
            return 2
    if args[:1] in (["put"], ["put-vm"]):     # 只在 GPU 角色包：放入資料（GPU 伺服器上的一步指令、它在 VM 上呼叫的部分）
        return put_main(args)
    remove = args[:1] == ["remove"]
    if remove:
        args = args[1:]
    if len(args) > 1 or (args and args[0] not in (removers if remove else roles)):
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    prepare_env()
    role = args[0] if args else None
    if (remove or role != "build") and not TEST and os.geteuid() != 0:
        if remove:
            print("請用 sudo 執行：sudo python3 -I gpu-side.py remove" + (f" {role}" if role else ""), file=sys.stderr)
        elif role is None:
            print("沒有用 sudo：建置用的電腦請執行 python3 -I gpu-side.py build；其他機器請用 sudo 執行。",
                  file=sys.stderr)
        else:
            print(f"請用 sudo 執行：sudo python3 -I gpu-side.py {role}", file=sys.stderr)
        return 2
    if role is None:
        try:
            role = DEPLOY_ROLE if DEPLOY_ROLE == "switch" else detect_role(remove)
        except Stop:
            return 3
        if role is None:
            return 0
    allowed = {"gpu": ("gpu", "vm"), "switch": ("switch",), "build": ("build",)}
    if role not in allowed.get(DEPLOY_ROLE, ()) or not verify_release():
        print("請使用完整且與角色相符的發佈包。禁止直接執行審查原始碼。", file=sys.stderr)
        return 2
    return wrap(removers[role] if remove else roles[role])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
