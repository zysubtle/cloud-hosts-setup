#!/usr/bin/env python3
"""tp-gpu project modes. Used by tp and the user-scope Claude Code hooks.

Only the CLI, run by the user in a terminal, changes a mode. Hooks consume
JSON on stdin, emit context or a denial, and never run the proposed shell
command or reveal project names.
"""
import errno
import fcntl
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
TOOLS = (HOME / ".local" / "bin" / "tp", HOME / ".local" / "bin" / "tp-mode.py")
LIMIT = 4 * 1024 * 1024
LABELS = {"local": "僅在 Claude 伺服器執行", "gpu": "僅在 GPU 容器執行", "auto": "按需自動選擇"}
RULES = {
    "local": "只在 Claude 伺服器處理本專案。禁止連線、同步、上傳或在 GPU 容器執行。需要 GPU 時請告知使用者。",
    "gpu": "讀寫檔案、Git 留在 Claude 伺服器。所有專案程式（含編譯、測試、資料處理）一律經 tp 在 GPU 容器執行。"
           "首次先 tp info，徵得使用者同意才 tp sync。連線失敗就停止並報告，禁止改在本機執行。",
    "auto": "依使用者及專案要求選擇。一般編輯、小測試留在本機，GPU 或長時間運算用 tp。首次同步仍須徵得使用者同意。",
}
REMOTE = frozenset("up down info data sync run bg log wait ps kill pull push prune sh".split())
READ = frozenset("pwd ls cat head tail wc rg grep stat file du df which".split())
GIT = frozenset("status log show diff ls-files rev-parse branch add commit restore switch checkout "
                "stash pull fetch push merge rebase tag remote blame mv rm".split())
# GPU mode only accepts the installed tp, not a project script that happens to be called tp.
TP_NAMES = frozenset(("tp", "~/.local/bin/tp", str(TOOLS[0]),
                      os.path.join(os.path.expanduser("~"), ".local", "bin", "tp")))
FILE_TOOLS = {"Edit": "file_path", "Write": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}
MANUAL = "請由使用者在專案終端執行 tp mode，Claude 不得自行變更設定。"
# Text anywhere in a command, including compound commands and sh -c strings.
MODE_CHANGE = re.compile(r"(?<![\w.-])tp(?:-mode\.py)?[\"']?\s+[\"']?mode[\"']?\s+[\"']?(?:local|gpu|auto)(?![\w.-])")
STORE = re.compile(r"\.config/tp(?![\w.-])|\.local/bin/tp-mode\.py")
GUARDED = "這是 tp 的專案模式設定或 tp 程式本身，Claude 不得修改、刪除或直接執行（可用 cat、ls 讀取）。" + MANUAL
TERMINAL = ("tp: 變更模式要由使用者本人在終端執行 tp mode。目前的標準輸入不是終端"
            "（例如由 Claude Code 執行），未修改。")
REPAIR = "請修正內容，或把檔案改名保存後用 tp mode 重新設定。"
FOR_USER = "修正前 tp 不會連線，Claude 也只能執行唯讀指令和 Git（不會改用 auto）。"
FOR_CLAUDE = "修正前一律從嚴：只能執行唯讀指令和 Git（不會改用 auto）。請告知使用者在終端處理，Claude 不得自行修改。"
QUOTING = "交給容器的指令含 $ 或反引號時，整段用單引號包起來（例如 tp run 'echo $HOME'）。引號外不要串接或轉向。"
EXPANSION = ("GPU 模式下，引號外和雙引號裡的 $、反引號會先在本機展開執行。交給容器的指令請整段放在單引號裡，"
             "例如 tp run 'echo $HOME'。")
NEWLINE = "GPU 模式下一次只能執行一個指令，引號外不能換行。"
OPERATOR = ("GPU 模式下 Bash 只能是單一指令，引號外不能有 ; & | < > ( ) 這些串接或轉向。"
            "要在容器裡串接，整段放進 tp run 的引號裡；輸出不用另外轉向。")
UNCLEAR = "無法辨識 Bash 指令（引號或跳脫字元不完整）。"
LOCAL_ONLY = ("GPU 模式下本機只能執行 tp、唯讀指令（ls、cat、grep 等）和 Git。專案程式（含編譯、測試）"
              "請用 tp run 或 tp bg 在容器執行，讀寫檔案請用編輯工具。")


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
            not os.path.isabs(key) or not isinstance(value, str) or value not in LABELS
            for key, value in modes.items()):
        raise Unsafe("modes.json 的內容不符：每一項要是專案的絕對路徑對應 local、gpu 或 auto。" + REPAIR)
    return modes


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
        print("模式來源：尚未設定，使用預設值")
    elif source != key:
        print(f"模式來源：沿用上層 {source} 的設定（本專案尚未另行設定；在這裡切換只影響本專案）")
    if root != key:
        print(f"同步範圍：{root}（tp 只同步目前目錄）")


def cli(root, key, source, args, current):
    if key == HOME or key in HOME.parents or key.parent == key:
        reject("tp: 請先進入專案目錄。")
    if len(args) > 1 or (args and args[0] not in (*LABELS, "show")):
        reject("用法：tp mode [show|local|gpu|auto]")
    if args == ["show"]:
        describe(root, key, source, current)
        return
    # Claude Code runs commands without a terminal. Only the user switches modes.
    if not sys.stdin.isatty():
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
            print(f"  {num}. {LABELS[value]}（{value}）")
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
            print("請輸入 1、2、3 或 0。")
    save(key, mode)
    print("已儲存本帳號的專案模式。")
    describe(root, key, key, mode)
    print(RULES[mode])
    print("請從專案目錄重新啟動 Claude Code。切換不會同步檔案或停止既有任務。")


def shell_problem(command):
    """Return why the local shell would expand, chain or redirect. Quoted payloads stay literal."""
    quote = None
    i = 0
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
                return EXPANSION
        elif c == "\\":
            if command[i + 1:i + 2] in ("\n", "\r"):
                return NEWLINE
            i += 1
        elif c in "'\"":
            quote = c
        elif c in "$`":
            return EXPANSION
        elif c in "\r\n":
            return NEWLINE
        elif c in ";&|<>()":
            return OPERATOR
        i += 1
    return UNCLEAR if quote else None


def git_ok(args):
    while args and args[0] in ("-C", "--no-pager"):
        args = args[2:] if args[0] == "-C" else args[1:]
    if not args or args[0] not in GIT:
        return False
    # These options run a local program, e.g. git rebase --exec "make test".
    return not any(a.startswith(("--exec", "--upload-pack", "--receive-pack"))
                   or (args[0] == "rebase" and a.startswith("-") and not a.startswith("--") and "x" in a)
                   for a in args[1:])


def bash_reason(mode, command):
    """A guard against mistakes, not a shell sandbox. Never auto-approve a tool."""
    if not isinstance(command, str) or not command.strip():
        return "無法辨識 Bash 指令。"
    problem = shell_problem(command)
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = []
        problem = problem or UNCLEAR
    tp = bool(tokens) and os.path.basename(tokens[0]) == "tp"
    if tp and tokens[1:2] == ["mode"] and tokens[2:] != ["show"]:
        return MANUAL
    if MODE_CHANGE.search(command):
        return MANUAL + "（只是要搜尋這段文字時，請改用 Grep 工具。）"
    reader = (not problem and bool(tokens) and tokens[0] in READ
              and not any(t.startswith("--pre") for t in tokens[1:]))
    if STORE.search(command) and not reader:
        return GUARDED
    if mode == "local" and tp and tokens[1:] not in (["mode", "show"], ["help"], ["--help"], ["-h"]):
        return RULES["local"]
    if mode != "gpu":
        return None
    if problem:
        return problem
    if tokens and tokens[0] in TP_NAMES and (
            (len(tokens) > 1 and tokens[1] in REMOTE)
            or tokens[1:] in (["mode", "show"], ["help"], ["--help"], ["-h"])):
        return None
    if reader or (tokens and tokens[0] == "git" and git_ok(tokens[1:])):
        return None
    return LOCAL_ONLY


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
        mode = modes[str(source)] if source else "auto"
    except (OSError, ValueError, KeyError, RecursionError) as exc:
        text = bad(str(exc) if isinstance(exc, Unsafe) else "") + FOR_CLAUDE
        if name == "SessionStart":
            respond(name, text)
        # Unknown mode: allow only what both local and gpu allow.
        elif bash_reason("local", command) or bash_reason("gpu", command):
            respond(name, text, deny=True)
        return
    if name == "SessionStart":
        inherited = "（沿用上層資料夾的設定）" if source is not None and source != root else ""
        extra = "" if mode == "local" else (
            " 先用 tp data <名稱> 核對資料集。同版直接用，企業資料優先用 GPU 端備份，公開資料優先請 GPU 端下載。"
            "待傳合計達 1 GB 時停止，詢問是否請 GPU 管理員匯入。未同意就等待，禁止拆分或改道傳送。")
        if mode == "gpu":
            extra = " " + QUOTING + extra
        respond(name, f"tp mode = {mode}{inherited}。{RULES[mode]} {MANUAL}{extra}")
    else:
        reason = bash_reason(mode, command)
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
    mode = modes[str(source)] if source else "auto"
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
