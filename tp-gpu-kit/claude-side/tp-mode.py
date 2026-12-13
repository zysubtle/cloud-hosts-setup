#!/usr/bin/env python3
"""tp-gpu project modes. Used by tp and the two user-scope Claude Code hooks.

Only the CLI changes a mode. Hooks consume JSON on stdin, emit context or a
denial, and never run the proposed shell command or reveal project names.
"""
import fcntl
import json
import os
from pathlib import Path
import shlex
import stat
import sys
import tempfile

HOME = Path.home().resolve()
DIRECTORY = HOME / ".config" / "tp"
DB = DIRECTORY / "modes.json"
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
BAD = "無法安全讀取專案模式。請在終端檢查 ~/.config/tp/modes.json，未切換到 auto。"
MANUAL = "請由使用者在專案終端執行 tp mode，Claude 不得自行變更設定。"


def project(cwd, modes):
    """Return (transfer root, mode key). A preference never widens the upload."""
    path = Path(cwd).resolve(strict=True)
    if not path.is_dir() or any(ord(c) < 32 or ord(c) == 127 for c in str(path)):
        raise ValueError("invalid cwd")
    nearest = None
    for d in (path, *path.parents):
        if d == HOME or d.parent == d:
            break
        if (d / ".tp-project").is_file() or (d / ".git").exists():
            return d, d
        if nearest is None and str(d) in modes:
            nearest = d
    # In a plain directory the existing tp behavior is to sync cwd only.
    # Honor a parent preference here too, especially local in a subdirectory.
    return path, nearest or path


def reject(msg):
    print(msg, file=sys.stderr)
    raise SystemExit(2)


def unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate key")
    return result


def read_modes():
    try:
        folder = DIRECTORY.lstat()
    except FileNotFoundError:
        return {}
    if not stat.S_ISDIR(folder.st_mode) or folder.st_uid != os.getuid() or folder.st_mode & 0o022:
        raise ValueError("unsafe directory")
    try:
        fd = os.open(DB, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, "r", encoding="utf-8") as f:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o022 or info.st_size > 4 * 1024 * 1024):
            raise ValueError("unsafe file")
        modes = json.load(f, object_pairs_hook=unique)
    if not isinstance(modes, dict) or any(
            not os.path.isabs(key) or not isinstance(value, str) or value not in LABELS
            for key, value in modes.items()):
        raise ValueError("invalid modes")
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
                if f.tell() > 4 * 1024 * 1024:
                    raise ValueError("too large")
                os.fsync(f.fileno())
            os.replace(tmp, DB)
            os.fsync(fd)
        finally:
            if tmp:
                Path(tmp).unlink(missing_ok=True)
    finally:
        os.close(fd)


def describe(root, value):
    print(f"專案名稱：{root.name}\n專案路徑：{root}\n目前模式：{value}（{LABELS[value]}）")


def cli(root, args, current):
    if root == HOME or root in HOME.parents or root.parent == root:
        reject("tp: 請先進入專案目錄。")
    if len(args) > 1 or (args and args[0] not in (*LABELS, "show")):
        reject("用法：tp mode [show|local|gpu|auto]")
    if not args or args == ["show"]:
        describe(root, current)
        if args:
            return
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
    else:
        mode = args[0]
    save(root, mode)
    print("已儲存本帳號的專案模式。")
    describe(root, mode)
    print(RULES[mode])
    print("請從專案目錄重新啟動 Claude Code。切換不會同步檔案或停止既有任務。")


def bash_reason(mode, command):
    """A guard against mistakes, not a shell sandbox. Never auto-approve a tool."""
    if not isinstance(command, str) or not command.strip():
        return "無法辨識 Bash 指令。"
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = []
    tp = bool(tokens) and os.path.basename(tokens[0]) == "tp"
    if tp and tokens[1:2] == ["mode"] and tokens[2:] != ["show"]:
        return MANUAL
    if mode == "local" and tp and tokens[1:] not in (["mode", "show"], ["help"], ["--help"], ["-h"]):
        return RULES["local"]
    if mode != "gpu":
        return None
    reason = "GPU 模式禁止直接在本機執行專案或複合指令。請用單一 tp 指令，讀寫檔案請用編輯工具。"
    # Shell syntax inside a quoted remote payload is valid. Disallow local
    # expansion, redirects and compound commands outside that payload.
    if not tokens or any(c in command for c in ("\n", "\r", "$", chr(96))):
        return reason
    lex = shlex.shlex(command, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = ""
    if list(lex) != tokens or any(t and all(c in "();<>|&" for c in t) for t in tokens):
        return reason
    if tp:
        if len(tokens) > 1 and tokens[1] in REMOTE:
            return None
        if tokens[1:] in (["mode", "show"], ["help"], ["--help"], ["-h"]):
            return None
    if tokens[0] in READ and not any(t.startswith("--pre") for t in tokens[1:]):
        return None
    if tokens[0] == "git":
        args = tokens[1:]
        while args and args[0] in ("-C", "--no-pager"):
            args = args[2:] if args[0] == "-C" else args[1:]
        if args and args[0] in GIT:
            return None
    return reason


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
    if name == "PreToolUse" and event.get("tool_name") != "Bash":
        return
    try:
        cwd = event["cwd"]
        if not isinstance(cwd, str) or not os.path.isabs(cwd):
            raise ValueError("cwd")
        modes = read_modes()
        _, key = project(cwd, modes)
        mode = modes.get(str(key), "auto")
    except (OSError, ValueError, KeyError, RecursionError):
        respond(name, BAD, deny=name == "PreToolUse")
        return
    if name == "SessionStart":
        data_rule = "" if mode == "local" else (
            " 先用 tp data <名稱> 核對資料集。同版直接用，企業資料優先用 GPU 端備份，公開資料優先請 GPU 端下載。"
            "待傳合計達 1 GB 時停止，詢問是否請 GPU 管理員匯入。未同意就等待，禁止拆分或改道傳送。")
        respond(name, f"tp mode = {mode}。{RULES[mode]} {MANUAL}{data_rule}")
    else:
        reason = bash_reason(mode, event.get("tool_input", {}).get("command"))
        if reason:
            respond(name, reason, deny=True)


def main(args):
    if args == ["hook"]:
        hook(json.load(sys.stdin))
        return
    modes = read_modes()
    root, key = project(os.getcwd(), modes)
    mode = modes.get(str(key), "auto")
    if args[:1] == ["mode"]:
        cli(key, args[1:], mode)
    elif len(args) == 2 and args[0] == "check" and args[1] in REMOTE:
        if mode == "local":
            reject("tp: local 模式已阻止遠端操作，未連線、未同步。請用 tp mode 查看或變更。")
        print(root)
    else:
        reject("tp: 不認得的子指令，請執行 tp help。")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except KeyboardInterrupt:
        sys.exit(130)
    except (ValueError, KeyError, TypeError, RecursionError, AttributeError, OSError):
        print(f"tp: {BAD}", file=sys.stderr)
        sys.exit(2)
