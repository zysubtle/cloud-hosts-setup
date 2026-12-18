#!/usr/bin/env python3
"""tp-gpu project modes. Used by tp and the user-scope Claude Code hooks.

Only the CLI, run by the user in a terminal, changes a mode. Hooks consume
JSON on stdin, emit context or a denial, and never run the proposed shell
command or reveal project names.

There are two modes: gpu, the default since R2.2.4, and local. A project
saved as auto by R2.2.3 or earlier reads as gpu.
"""
import errno
import fcntl
import glob
import json
import os
from pathlib import Path
import re
import shlex
import stat
import sys
import tempfile

HOME = Path.home().resolve()
DIRECTORY = HOME / ".config" / "tp"
DB = DIRECTORY / "modes.json"
TOOLS = (HOME / ".local" / "bin" / "tp", HOME / ".local" / "bin" / "tp-mode.py", HOME / ".local" / "bin" / "tp-env.py")
LIMIT = 4 * 1024 * 1024
LABELS = {"local": "僅在 Claude 伺服器執行", "gpu": "專案程式在 GPU 容器執行"}
DEFAULT = "gpu"
# R2.2.3 以前還有 auto（按需選擇）。R2.2.4 起取消，存成 auto 的專案當作 gpu。
LEGACY = {"auto": "gpu"}
RULES = {
    "local": "只在 Claude 伺服器處理本專案。禁止連線、同步、上傳或在 GPU 容器執行。需要 GPU 時請告知使用者。",
    "gpu": "讀寫和整理檔案（cd、mkdir、mv、cp、rm 等）、Git 留在 Claude 伺服器。所有專案程式（含編譯、測試、資料處理，"
           "只需要 CPU、幾秒鐘就跑完的也一樣）一律經 tp 在 GPU 容器執行。首次先 tp info，徵得使用者同意才 tp sync；"
           "使用者不同意同步，或要求在這台執行時，停下來告訴使用者：只在這台處理的專案，要由使用者本人在終端執行 tp mode local。"
           "連線失敗就停止並報告，禁止改在本機執行。",
}
REMOTE = frozenset("up down info data import-script sync run bg log wait ps kill pull push prune sh env".split())
TP_HELP = (["mode", "show"], ["help"], ["--help"], ["-h"])
# Read-only commands read and print. They never write a file or start another program: read_only()
# turns down the options that would. The mode store guard trusts them, so keep it that way.
READ = frozenset("pwd ls cat head tail wc rg grep stat file du df which "
                 "sha256sum sha1sum sha512sum md5sum b2sum cksum cmp diff realpath readlink basename dirname "
                 "date id whoami uname hostname nproc free uptime ps pgrep cut tr nl tac jq find sort uniq sed".split())
# pgrep: pkill and pidwait are the same program, but only their own names make it send signals or wait (it goes by
# the name it was started under), so pgrep with pkill's options (--signal) still only prints.
# Options that make a read-only command write a file or start a program: (short option letters, long
# options, short options whose value is the rest of the word). GNU tools also take any unambiguous
# beginning of a long option (--out for --output) and bundle short ones (-ro FILE), so those count too.
RISKY = {
    "sort": ("oT", ("--output", "--compress-program", "--temporary-directory"), "kSotT"),
    "diff": ("l", ("--paginate",), "CUFIxXSWDL"),                  # -l runs pr
    "file": ("C", ("--compile",), "efFmP"),
    "rg": ("", ("--pre", "--pre-glob", "--hostname-bin"), ""),      # ripgrep takes no abbreviations
}
FIND_ACTIONS = ("-exec", "-ok", "-delete", "-fprint", "-fls")      # -execdir, -okdir, -fprint0, -fprintf too
SED_LINES = re.compile(r"(?:\d+|\$)(?:,(?:\d+|\$))?p(?:;(?:\d+|\$)(?:,(?:\d+|\$))?p)*")   # 10,20p  $p  1p;5,$p
# Only 2>&1 and 2>/dev/null (also 2> /dev/null) pass in gpu mode: they keep or drop error messages
# and write no file. A whole word only: 2>/dev/null.txt, 2>&10 and a2>&1 are not these.
REDIRECT = re.compile(r"2>(?:&1|[ \t]*/dev/null)(?=[ \t|]|\Z)")
GIT = frozenset("status log show diff ls-files rev-parse branch add commit restore switch checkout "
                "stash pull fetch push merge rebase tag remote blame mv rm init clone".split())
# Git commands that only look, so they may feed a pipe: git log | head.
PIPE_GIT = frozenset("status log show diff ls-files rev-parse blame".split())
# Moving around and arranging files start no other program, so gpu mode allows them too.
# They still may not touch the mode store or the installed tp programs (see touches_tp).
FILE_OPS = frozenset("cd mkdir rmdir touch rm mv cp ln chmod".split())
# GPU mode only accepts the installed tp, not a project script that happens to be called tp.
TP_NAMES = frozenset(("tp", "~/.local/bin/tp", str(TOOLS[0]),
                      os.path.join(os.path.expanduser("~"), ".local", "bin", "tp")))
FILE_TOOLS = {"Edit": "file_path", "Write": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}
MANUAL = "請由使用者在專案終端執行 tp mode，Claude 不得自行變更設定。"
# Text anywhere in a command, including compound commands and sh -c strings. auto was a mode until R2.2.3.
MODE_CHANGE = re.compile(r"(?<![\w.-])tp(?:-mode\.py)?[\"']?\s+[\"']?mode[\"']?\s+[\"']?(?:local|gpu|auto)(?![\w.-])")
STORE = re.compile(r"\.config/tp(?![\w.-])|\.local/bin/tp-(?:mode|env)\.py")
GUARDED = "這是 tp 的專案模式設定或 tp 程式本身，Claude 不得修改、刪除或直接執行（可用 cat、ls 讀取）。" + MANUAL
GUARDED_FILES = ("這個指令碰到 tp 的專案模式設定（~/.config/tp）、tp 程式（~/.local/bin/tp、tp-mode.py、tp-env.py），"
                 "或包含它們的資料夾（例如家目錄、~/.config、~/.local/bin），Claude 不得用它修改、搬移或刪除"
                 "（可用 cat、ls 讀取）。請只處理專案裡的路徑；確實需要時請使用者在終端自己執行。")
TERMINAL = ("tp: 變更模式要由使用者本人在終端執行 tp mode。目前不是使用者的終端"
            "（標準輸入不是終端，或是由 Claude Code 執行），未修改。")
# 變更模式（tp mode）只接受使用者自己的終端，tp 的其他指令都不需要終端。下面是常見的「假終端」：
# 讓指令以為接在終端上（script、tmux、expect、python 的 pty 等），或經 ssh -t 另開終端。只是防誤用，不是沙箱。
TTY_DRIVERS = frozenset("script unbuffer expect empty socat tmux screen byobu dtach abduco zellij faketty".split())
# 這些之後的字仍可能是要執行的程式，例如 sudo -u me script …、timeout 60 expect …、env A=1 tmux …
PREFIXES = frozenset("sudo doas env nohup exec command builtin time nice ionice setsid stdbuf timeout taskset chrt "
                     "xargs then do else if elif while until ! {".split())
OPERATORS = ";&|()<>\n"
ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.S)
PTY_CODE = re.compile(r"(?i)\bpty\s*\.\s*(?:spawn|fork|openpty)|\b(?:openpty|forkpty|pexpect|ptyprocess|node-pty)\b|io::pty")
TP_WORD = re.compile(r"(?<![\w.-])tp(?![\w.-])")
SSH_TTY = re.compile(r"-[A-Za-np-z]*t[A-Za-z]*")              # ssh -t、-tt、-At（-o… 另外看 RequestTTY）
SSH_REQUEST_TTY = re.compile(r"(?i)requesttty\W*(?:yes|force|auto)")
FAKE_TTY = ("變更模式（tp mode）只能由使用者本人在自己的終端執行，tp 的其他指令直接執行即可，不需要終端。"
            "Claude 不得用 script、tmux、screen、expect、pty、ssh -t 等方式模擬終端或代為輸入。"
            "（只是要讀取或搜尋時，請改用 Grep 工具或單一的唯讀指令。）")
REPAIR = "請修正內容，或把檔案改名保存後用 tp mode 重新設定。"
FOR_USER = "修正前 tp 不會連線，Claude 也只能執行唯讀指令、整理檔案和 Git（不會改用預設的 gpu）。"
FOR_CLAUDE = ("修正前一律從嚴：只能執行唯讀指令、整理檔案和 Git，不能用 tp（不會改用預設的 gpu）。"
              "請告知使用者在終端處理，Claude 不得自行修改。")
QUOTING = ("交給容器的指令含 $ 或反引號時，整段用單引號包起來（例如 tp run 'echo $HOME'）。"
           "引號外只能用 | 連接唯讀指令（最前面可以是 tp log、tp ps），唯讀指令、整理檔案和 Git 可以加 2>&1、2>/dev/null，"
           "其他串接和轉向都不行。")
EXPANSION = ("GPU 模式下，引號外和雙引號裡的 $、反引號會先在本機展開執行。交給容器的指令請整段放在單引號裡，"
             "例如 tp run 'echo $HOME'。")
NEWLINE = "GPU 模式下一次只能執行一個指令，引號外不能換行。"
OPERATOR = ("GPU 模式下 Bash 一次只能執行一個指令：引號外不能用 ;、&&、||、&、<、( ) 串接，"
            "轉向只接受 2>&1 和 2>/dev/null（不能寫到檔案），| 只能連接唯讀指令。"
            "要在容器裡串接或轉向，整段放進 tp run 的單引號裡。")
PIPE = ("GPU 模式下 | 只能連接唯讀指令（cat、grep、head、tail、sort、uniq、wc、jq 等），最前面也可以是 tp log、tp ps，"
        "或 git log、git diff 這類查閱用的 Git；整理檔案、其他 Git 和程式都不能接 |。"
        "要在容器裡處理輸出，整段放進 tp run 的單引號裡。")
PIPE_TP = ("tp 指令不加轉向，也不接 |（只有 tp log、tp ps 可以放在 | 的最前面）：tp 的錯誤和狀態訊息要直接看到，"
           "而 tp run、tp bg、tp sh 接 | 時，後面的指令先結束會連帶停掉容器裡的程式。"
           "要在容器裡轉向或過濾輸出，整段放進單引號，例如 tp run 'python a.py 2>&1 | tail -20'。")
READ_OPTION = ("GPU 模式下，查閱指令不能用會寫入檔案或執行其他程式的選項（例如 sort -o、find -exec、find -delete、diff -l，"
               "或 uniq 後面有兩個檔案：第二個會被覆寫，*.txt、{a,b} 也算）；sed 只接受 sed -n '10,20p' 檔案 這種印出幾行的寫法。"
               "改檔案請用編輯工具，跑程式請用 tp run。")
UNCLEAR = "無法辨識 Bash 指令（引號或跳脫字元不完整）。"
LOCAL_ONLY = ("GPU 模式下本機只能執行 tp、唯讀指令（ls、cat、grep、diff、sha256sum、find 等，可以用 | 連接）、"
              "整理檔案（cd、mkdir、mv、cp、rm 等）和 Git。"
              "專案程式（含編譯、測試，只需要 CPU 的也一樣）請用 tp run 或 tp bg 在容器執行，讀寫檔案內容請用編輯工具。")
NO_AUTO = ("tp: R2.2.4 起取消了 auto 模式，沒有設定的專案就是 gpu（專案程式在 GPU 容器執行）。"
           "要改回 GPU 用 tp mode gpu，只在這台處理用 tp mode local。未修改。")
AT_HOME = " 目前在家目錄，不是專案資料夾，tp 在這裡會拒絕：先用 cd 進入專案資料夾，或請使用者在專案資料夾重新開啟 Claude Code。"


class Unsafe(ValueError):
    """The mode store cannot be trusted. The message says what to fix."""


def project(cwd, modes):
    """Return (transfer root, save key, mode source or None).

    A saved preference never widens the upload. A nested project (its own
    .tp-project or .git) without a setting follows the nearest saved parent.
    """
    try:
        path = Path(cwd).resolve(strict=True)
    except OSError:
        raise Unsafe("讀不到目前目錄") from None
    if not path.is_dir() or any(ord(c) < 32 or ord(c) == 127 for c in str(path)):
        raise Unsafe("目前目錄無法辨識")
    chain = []
    for d in (path, *path.parents):
        if d == HOME or d.parent == d:
            break
        chain.append(d)
    for i, d in enumerate(chain):
        if (d / ".tp-project").is_file() or (d / ".git").exists():
            return d, d, next((s for s in chain[i:] if str(s) in modes), None)
    # In a plain directory the existing tp behavior is to sync cwd only.
    # Honor a parent preference here too, especially local in a subdirectory.
    saved = next((d for d in chain if str(d) in modes), None)
    return path, saved or path, saved


def reject(msg):
    print(msg, file=sys.stderr)
    raise SystemExit(2)


def unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise Unsafe("modes.json 有重複的專案路徑。" + REPAIR)
    return result


def read_modes():
    try:
        folder = DIRECTORY.lstat()
    except FileNotFoundError:
        return {}
    if not stat.S_ISDIR(folder.st_mode):
        raise Unsafe("~/.config/tp 不是一般資料夾（可能是符號連結或檔案）")
    if folder.st_uid != os.getuid():
        raise Unsafe("~/.config/tp 不屬於目前帳號")
    if folder.st_mode & 0o022:
        raise Unsafe("~/.config/tp 的權限讓其他人也能寫入，請執行 chmod 700 ~/.config/tp")
    try:
        fd = os.open(DB, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    except PermissionError:
        raise Unsafe("權限不足，請執行 chmod 700 ~/.config/tp 和 chmod 600 ~/.config/tp/modes.json") from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise Unsafe("modes.json 是符號連結，請改成一般檔案") from None
        raise
    try:
        # Check before wrapping: Python refuses to wrap a directory, which would hide the reason.
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise Unsafe("modes.json 不是一般檔案")
        if info.st_uid != os.getuid():
            raise Unsafe("modes.json 不屬於目前帳號")
        if info.st_nlink != 1:
            raise Unsafe("modes.json 另有硬連結，請改成獨立的檔案")
        if info.st_mode & 0o022:
            raise Unsafe("modes.json 的權限讓其他人也能寫入，請執行 chmod 600 ~/.config/tp/modes.json")
        if info.st_size > LIMIT:
            raise Unsafe("modes.json 超過 4 MB。" + REPAIR)
        f = os.fdopen(fd, "r", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise
    with f:
        try:
            modes = json.load(f, object_pairs_hook=unique)
        except UnicodeDecodeError:
            raise Unsafe("modes.json 不是 UTF-8 文字。" + REPAIR) from None
        except json.JSONDecodeError as exc:
            raise Unsafe(f"modes.json 不是有效的 JSON（第 {exc.lineno} 行）。" + REPAIR) from None
        except RecursionError:
            raise Unsafe("modes.json 的結構太深。" + REPAIR) from None
    if not isinstance(modes, dict) or any(
            not os.path.isabs(key) or not isinstance(value, str) or value not in (*LABELS, *LEGACY)
            for key, value in modes.items()):
        raise Unsafe("modes.json 的內容不符：每一項要是專案的絕對路徑對應 local 或 gpu。" + REPAIR)
    # The next save writes the legacy values back as gpu.
    return {key: LEGACY.get(value, value) for key, value in modes.items()}


def save(root, mode):
    DIRECTORY.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(DIRECTORY, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        modes = read_modes()  # re-read after locking, even after an interactive prompt
        modes[str(root)] = mode
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=DIRECTORY, encoding="utf-8",
                                             prefix=".modes-", delete=False) as f:
                tmp = f.name
                json.dump(modes, f, ensure_ascii=False, sort_keys=True, indent=2)
                f.write("\n")
                f.flush()
                if f.tell() > LIMIT:
                    raise ValueError("too large")
                os.fsync(f.fileno())
            os.replace(tmp, DB)
            os.fsync(fd)
        finally:
            if tmp:
                Path(tmp).unlink(missing_ok=True)
    finally:
        os.close(fd)


def describe(root, key, source, value):
    print(f"專案名稱：{key.name}\n專案路徑：{key}\n目前模式：{value}（{LABELS[value]}）")
    if source is None:
        print(f"模式來源：尚未設定，使用預設的 {DEFAULT}")
    elif source != key:
        print(f"模式來源：沿用上層 {source} 的設定（本專案尚未另行設定；在這裡切換只影響本專案）")
    if root != key:
        print(f"同步範圍：{root}（tp 只同步目前目錄）")


def cli(root, key, source, args, current):
    if key == HOME or key in HOME.parents or key.parent == key:
        reject("tp: 請先進入專案目錄。")
    if args and args[0] in LEGACY:
        reject(NO_AUTO)
    if len(args) > 1 or (args and args[0] not in (*LABELS, "show")):
        reject("用法：tp mode [show|local|gpu]")
    if args == ["show"]:
        describe(root, key, source, current)
        return
    # Claude Code runs commands without a terminal and sets CLAUDECODE. Only the user switches modes.
    if not sys.stdin.isatty() or os.environ.get("CLAUDECODE"):
        if not args:
            describe(root, key, source, current)
        reject(TERMINAL)
    if args:
        mode = args[0]
    else:
        describe(root, key, source, current)
        print("\n請選擇本專案的執行模式")
        choices = {str(n): v for n, v in enumerate(LABELS, 1)}
        for num, value in choices.items():
            print(f"  {num}. {LABELS[value]}（{value}{'，預設' if value == DEFAULT else ''}）")
        print("  0. 離開，不修改")
        while True:
            try:
                raw = input("請輸入選項 [0]：").strip()
            except EOFError:
                raw = ""
            if raw in ("", "0"):
                print("未修改。")
                return
            if raw in choices:
                mode = choices[raw]
                break
            print(f"請輸入 {'、'.join(choices)} 或 0。")
    save(key, mode)
    print("已儲存本帳號的專案模式。")
    describe(root, key, key, mode)
    print(RULES[mode])
    print("請從專案目錄重新啟動 Claude Code。切換不會同步檔案或停止既有任務。")


def pipeline(command):
    """Split a Bash command at unquoted | into the words of each command, or say why the local shell would do more.

    Returns (problem, commands, redirected). Quoted payloads stay literal. Outside quotes a single |
    between two commands passes, and so do 2>&1 and 2>/dev/null as whole words (redirected tells which
    commands have one). $, backticks, newlines, the other operators and redirects, and a | with no
    command on one side are a problem.
    """
    quote, word, i = None, True, 0      # word: at the start of a word, where bash reads 2>&1 as a redirect
    cuts, blanks = [], []
    while i < len(command):
        c = command[i]
        if quote == "'":
            if c == "'":
                quote = None
        elif quote == '"':
            if c == "\\":
                i += 1                      # \$ \` \" \\ and line continuations stay literal
            elif c == '"':
                quote = None
            elif c in "$`":
                return EXPANSION, [], []
        elif c == "\\":
            if command[i + 1:i + 2] in ("\n", "\r"):
                return NEWLINE, [], []
            i += 1
        elif c in "'\"":
            quote = c
        elif c in "$`":
            return EXPANSION, [], []
        elif c in "\r\n":
            return NEWLINE, [], []
        elif word and REDIRECT.match(command, i):
            end = REDIRECT.match(command, i).end()
            blanks.append((i, end))
            i = end                         # a space, a | or the end comes next
            continue
        elif c == "|" and command[i + 1:i + 2] not in ("|", "&"):
            cuts.append(i)
        elif c in ";&|<>()":
            return OPERATOR, [], []
        word = quote is None and c in " \t|"
        i += 1
    if quote:
        return UNCLEAR, [], []
    text = list(command)
    for a, b in blanks:
        text[a:b] = " " * (b - a)
    text = "".join(text)
    bounds = [-1, *cuts, len(command)]
    commands, redirected = [], []
    for a, b in zip(bounds, bounds[1:]):
        try:
            words = shlex.split(text[a + 1:b])
        except ValueError:
            return UNCLEAR, [], []
        if not words:                       # ls |, | ls, ls | | wc, or a redirect alone
            return OPERATOR, [], []
        commands.append(words)
        redirected.append(any(a < x < b for x, _ in blanks))
    return None, commands, redirected


def git_ok(args):
    """The Git command when gpu mode runs it on this server (git -C x log gives log), else None."""
    while args and args[0] in ("-C", "--no-pager"):
        args = args[2:] if args[0] == "-C" else args[1:]
    if not args or args[0] not in GIT:
        return None
    # These options run a local program, e.g. git rebase --exec "make test" or git clone -u <program>,
    # or set one up for later git commands: --template copies hooks, -c/--config can set core.sshCommand.
    for a in args[1:]:
        short = a.startswith("-") and not a.startswith("--")
        if (a.startswith(("--exec", "--upload-pack", "--receive-pack"))
                or (args[0] == "rebase" and short and "x" in a)
                or (args[0] in ("clone", "init") and (a.startswith(("--template", "--config"))
                                                      or (short and ("u" in a or "c" in a))))):
            return None
    return args[0]


def read_only(words):
    """True when words is one read-only command (READ) without an option that writes a file or starts a program."""
    name, args = words[0], words[1:]
    if name not in READ:
        return False
    if name == "sed":       # only sed -n '10,20p' [file...]; GNU sed also takes options after the script
        return (len(args) >= 2 and args[0] == "-n" and SED_LINES.fullmatch(args[1]) is not None
                and not any(a.startswith("-") for a in args[2:]))
    if name == "find":
        return not any(a.startswith(FIND_ACTIONS) for a in args)
    if name == "uniq":      # uniq IN OUT writes OUT. Counted generously: a value after --skip-fields counts too,
        files, value, ended = 0, False, False       # and so does a second file that *.txt or {a,b} may become.
        for a in args:
            if value:
                value = False
            elif ended or a == "-" or not a.startswith("-"):
                files += 2 if any(ch in a for ch in "*?[{") else 1
            elif a == "--":
                ended = True
            elif a in ("-f", "-s", "-w"):
                value = True
        return files <= 1
    letters, names, values = RISKY.get(name, ("", (), ""))
    for a in args:
        if a.startswith("--"):
            given = a.split("=", 1)[0]
            if given != "--" and any(n.startswith(given) for n in names):
                return False
        elif a.startswith("-"):
            for c in a[1:]:
                if c in letters:
                    return False
                if c in values:             # the rest of the word is this option's value
                    break
    return True


def gpu_reason(commands, redirected):
    """None when gpu mode lets these piped commands run on this server, else why not."""
    first, rest = commands[0], commands[1:]
    if any(os.path.basename(c[0]) == "tp" for c in rest) or (first[0] in TP_NAMES and (
            redirected[0] or (rest and first[1:2] not in (["log"], ["ps"])))):
        return PIPE_TP
    if not rest:
        if first[0] in TP_NAMES:
            return None if (len(first) > 1 and first[1] in REMOTE) or first[1:] in TP_HELP else LOCAL_ONLY
        if read_only(first) or first[0] in FILE_OPS or (first[0] == "git" and git_ok(first[1:])):
            return None
        return READ_OPTION if first[0] in READ else LOCAL_ONLY
    if not (first[0] in TP_NAMES or read_only(first) or (first[0] == "git" and git_ok(first[1:]) in PIPE_GIT)):
        if first[0] in READ:
            return READ_OPTION
        return PIPE if first[0] in FILE_OPS or first[0] == "git" else LOCAL_ONLY
    for c in rest:
        if not read_only(c):
            return READ_OPTION if c[0] in READ else PIPE
    return None


LIST = re.compile(r"\{([^{}]*,[^{}]*)\}")             # innermost first: a{b,c{d,e}} -> a{b,cd}, a{b,ce}
SEQUENCE = re.compile(r"\{(-?\d+|[A-Za-z])\.\.(-?\d+|[A-Za-z])(?:\.\.(-?\d+))?\}")


def sequence(m, limit):
    """The words of {1..3}, {01..10..3} or {a..e} as bash makes them, [] past limit words.

    None when bash leaves the text as it is, as in {1..a}.
    """
    a, b = m.group(1), m.group(2)
    step = abs(int(m.group(3) or 1)) or 1
    if a[-1].isdigit() and b[-1].isdigit():
        x, y = int(a), int(b)
        width = max(len(a), len(b)) if any(re.fullmatch(r"-?0\d+", v) for v in (a, b)) else 0
        name = lambda n: f"{n:0{width}d}" if width else str(n)
    elif not a[-1].isdigit() and not b[-1].isdigit():
        x, y, name = ord(a), ord(b), chr
    else:
        return None
    if abs(y - x) // step >= limit:                      # counted first: range() of a huge span cannot len()
        return []
    numbers = range(x, y + 1, step) if x <= y else range(x, y - 1, -step)
    return [name(n) for n in numbers]


def braces(word, limit=4096):
    """The words the shell makes of the {a,b} and {x..y} groups in word (None past limit words)."""
    todo, done = [word], []
    while todo:
        one = todo.pop()
        m = LIST.search(one)
        parts = m.group(1).split(",") if m else None
        if not m:
            for m in SEQUENCE.finditer(one):
                parts = sequence(m, limit)
                if parts is not None:
                    break
        if parts == []:
            return None
        if parts is None:
            done.append(one)
        else:
            todo.extend(one[:m.start()] + part + one[m.end():] for part in parts)
        if len(todo) + len(done) > limit:
            return None
    return done


def touches_tp(args, cwd):
    """True when a file command names the mode store, an installed tp program or a folder holding one.

    Best effort against mistakes: {a,b}, {x..y}, ~ and globs are expanded like the shell does, relative
    paths follow the hook's cwd, and option values (--target-directory=…, -t…) count as paths too.
    """
    protected = [os.path.realpath(DIRECTORY), *(os.path.realpath(t) for t in TOOLS)]
    for arg in args:
        words = [arg]
        if arg.startswith("--") and "=" in arg:
            words.append(arg.split("=", 1)[1])
        elif arg.startswith("-") and len(arg) > 2:
            words.append(arg[2:])
        for word in words:
            expanded = braces(word)
            if expanded is None:
                return True
            for one in expanded:
                if re.match(r"~[+-](?:/|$)", one):
                    if one[1] == "-":            # ~- is the previous directory, unknown here
                        return True
                    one = "." + one[2:]          # ~+ is the current directory
                path = os.path.expanduser(one)
                if not os.path.isabs(path):
                    if not isinstance(cwd, str) or not os.path.isabs(cwd):
                        return True
                    path = os.path.join(cwd, path)
                for found in (glob.glob(path) if glob.has_magic(path) else []) or [path]:
                    real = os.path.realpath(found)
                    if any(real == p or p.startswith(real.rstrip(os.sep) + os.sep) or real.startswith(p + os.sep)
                           for p in protected):
                        return True
    return False


def fakes_terminal(command, depth=0):
    """True when a Bash command seems to run tp under a pseudo-terminal (best effort), for example
    script -qc 'tp sync' /dev/null, tmux new -d 'tp push data', expect, python -c 'pty.spawn(...)' or ssh -tt."""
    if depth == 0:
        if not TP_WORD.search(command):
            return False
        if PTY_CODE.search(command):
            return True
    lexer = shlex.shlex(command, posix=True, punctuation_chars=OPERATORS)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        tokens = command.split()            # unbalanced quotes: look at the plain words
    start, sticky, ssh = True, False, False
    for tok in tokens:
        if tok and not tok.strip(OPERATORS):
            start, sticky, ssh = True, False, False
            continue
        if ssh and (SSH_TTY.fullmatch(tok) or SSH_REQUEST_TTY.search(tok)):
            return True
        # Quoted commands, e.g. bash -c '...', ssh host '...', tmux new '...'
        if (depth < 3 and tok != command and any(c in tok for c in " \t" + OPERATORS)
                and fakes_terminal(tok, depth + 1)):
            return True
        if not start or ASSIGN.fullmatch(tok) or tok.startswith("-"):
            continue
        name = os.path.basename(tok)
        if name in TTY_DRIVERS:
            return True
        ssh = ssh or name == "ssh"
        sticky = sticky or name in PREFIXES
        start = sticky
    return False


def bash_reason(mode, command, cwd=None):
    """A guard against mistakes, not a shell sandbox. Never auto-approve a tool."""
    if not isinstance(command, str) or not command.strip():
        return "無法辨識 Bash 指令。"
    problem, commands, redirected = pipeline(command)
    seen = commands
    if problem:
        try:
            seen = [shlex.split(command)]   # the plain words, so that tp is still recognized
        except ValueError:
            seen = []
    tps = [c for c in seen if c and os.path.basename(c[0]) == "tp"]
    if any(c[1:2] == ["mode"] and c[2:] != ["show"] for c in tps):
        return MANUAL
    if MODE_CHANGE.search(command):
        return MANUAL + "（只是要搜尋這段文字時，請改用 Grep 工具。）"
    # None for tp, read-only, file and Git commands, alone or piped as gpu mode allows: they start no
    # other local program.
    reason = problem or gpu_reason(commands, redirected)
    if reason and fakes_terminal(command):
        return FAKE_TTY
    if STORE.search(command) and not (commands and all(read_only(c) for c in commands)):
        return GUARDED
    if any(c[0] in FILE_OPS and c[0] != "cd" and touches_tp(c[1:], cwd) for c in commands):
        return GUARDED_FILES
    if mode == "local" and any(c[1:] not in TP_HELP for c in tps):
        return RULES["local"]
    if mode != "gpu":
        return None
    return reason


def guarded(path, cwd):
    """True when a file tool would write the mode store or the installed tp programs."""
    if not isinstance(path, str) or not path:
        return False
    path = os.path.expanduser(path)
    if not os.path.isabs(path):
        if not isinstance(cwd, str) or not os.path.isabs(cwd):
            return True
        path = os.path.join(cwd, path)
    real = os.path.realpath(path)
    store = os.path.realpath(DIRECTORY)
    return (real == store or real.startswith(store + os.sep)
            or real in {os.path.realpath(t) for t in TOOLS})


def respond(event, text, deny=False):
    body = {"hookEventName": event}
    if deny:
        body.update(permissionDecision="deny", permissionDecisionReason=text)
    else:
        body["additionalContext"] = text
    print(json.dumps({"hookSpecificOutput": body}, ensure_ascii=False))


def hook(event):
    name = event["hook_event_name"]
    if name not in ("SessionStart", "PreToolUse"):
        raise ValueError("event")
    tool = event.get("tool_name")
    if name == "PreToolUse" and tool in FILE_TOOLS:
        # Independent of the mode store, so it also holds while modes.json is broken.
        if guarded((event.get("tool_input") or {}).get(FILE_TOOLS[tool]), event.get("cwd")):
            respond(name, GUARDED, deny=True)
        return
    if name == "PreToolUse" and tool != "Bash":
        return
    command = (event.get("tool_input") or {}).get("command") if name == "PreToolUse" else None
    try:
        cwd = event["cwd"]
        if not isinstance(cwd, str) or not os.path.isabs(cwd):
            raise Unsafe("無法辨識目前目錄")
        modes = read_modes()
        root, _, source = project(cwd, modes)
        mode = modes[str(source)] if source else DEFAULT
    except (OSError, ValueError, KeyError, RecursionError) as exc:
        text = bad(str(exc) if isinstance(exc, Unsafe) else "") + FOR_CLAUDE
        if name == "SessionStart":
            respond(name, text)
        # Unknown mode: allow only what both local and gpu allow.
        elif bash_reason("local", command, event.get("cwd")) or bash_reason("gpu", command, event.get("cwd")):
            respond(name, text, deny=True)
        return
    if name == "SessionStart":
        if source is None:
            inherited = "（預設）"
        else:
            inherited = "（沿用上層資料夾的設定）" if source != root else ""
        extra = "" if mode == "local" else (
            " 資料集放在 GPU 端，結果按需用 tp pull 拉回（只拉需要的檔案）。"
            "先用 tp data <名稱> 查詢資料集，/data 的資料集第一次使用前用 tp data --verify <名稱> <管理員回覆的摘要值> 核對，"
            "同版直接用；企業資料優先用 GPU 端備份；公開資料集可用 tp import-script "
            "產生下載匯入腳本，交給 GPU 管理員。用 tp push 上傳資料前先問使用者。上傳沒有大小上限，"
            "可能要傳好幾分鐘的 tp push、tp sync 用 Bash 工具的背景執行（run_in_background）。"
            "容器缺 Python 套件或系統套件（編譯器、字型等）時不用找管理員：寫進專案根目錄的 requirements.txt、apt.txt，"
            "再執行 tp env（說超過 500 MB 時先問使用者），tp-env.lock 和這兩個檔一起提交到 Git。")
        if mode == "gpu":
            extra = " " + QUOTING + extra
        if root == HOME or root in HOME.parents or root.parent == root:
            extra += AT_HOME
        respond(name, f"tp mode = {mode}{inherited}。{RULES[mode]} {MANUAL}{extra}")
    else:
        reason = bash_reason(mode, command, cwd)
        if reason:
            respond(name, reason, deny=True)


def bad(detail=""):
    text = "無法安全讀取專案模式（~/.config/tp/modes.json）" + (f"：{detail}" if detail else "")
    return text if text.endswith("。") else text + "。"


def main(args):
    if args == ["hook"]:
        hook(json.load(sys.stdin))
        return
    modes = read_modes()
    root, key, source = project(os.getcwd(), modes)
    mode = modes[str(source)] if source else DEFAULT
    if args[:1] == ["mode"]:
        cli(root, key, source, args[1:], mode)
    elif len(args) == 2 and args[0] == "check" and args[1] in REMOTE:
        if mode == "local":
            where = f"（沿用 {source} 的設定）" if source != root else ""
            reject(f"tp: local 模式{where}已阻止遠端操作，未連線、未同步。請用 tp mode 查看或變更。")
        print(root)
    else:
        reject("tp: 不認得的子指令，請執行 tp help。")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except KeyboardInterrupt:
        sys.exit(130)
    except Unsafe as exc:
        print(f"tp: {bad(str(exc))}{FOR_USER}", file=sys.stderr)
        sys.exit(2)
    except (ValueError, KeyError, TypeError, RecursionError, AttributeError, OSError):
        print(f"tp: {bad()}{FOR_USER}", file=sys.stderr)
        sys.exit(2)
