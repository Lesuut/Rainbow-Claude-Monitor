#!/usr/bin/env python3
"""Rainbow Relay - hands work between Claude Code windows of different accounts.

A local HTTP server (127.0.0.1) plus an engine loop. It sees every open Claude
Code window of every account listed in Rainbow Claude's config, can type a
prompt into any of them (iTerm2 / Terminal, found by the session's tty) and can
read a window's last answer (from the session transcript on disk).

Two modes, never on at the same time:

  relay      "Estafeta". One window is the main one. When its account crosses
             the limit threshold (90 % by default), the window is asked to
             write its whole working context into transfer/handoff-*.md and
             stop. The file is moved to backups/ and fed to the next account in
             the chain that still has room. When every account is spent, the
             engine waits and re-checks the limits every checkSec seconds.

  orchestrator  "Оркестратор". One window is the brain. It hands tasks to the other
             windows with the `rr` command; results come back as files in
             results/. No limit handoff in this mode.

Limits come from the Rainbow Claude server (/api/stats); sessions are read
straight from <configDir>/sessions/<pid>.json.

Python 3 stdlib only.
"""

import collections
import glob
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOME = os.path.expanduser("~")
APP_DIR = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("RAINBOW_RELAY_HOME") or os.path.join(HOME, ".rainbow-relay")
PROTOCOL = os.path.join(DATA, "protocol")
TRANSFER = os.path.join(DATA, "transfer")
BACKUPS = os.path.join(DATA, "backups")
TASKS = os.path.join(DATA, "tasks")
RESULTS = os.path.join(DATA, "results")
STATE_PATH = os.path.join(DATA, "state.json")
LOG_PATH = os.path.join(DATA, "log.jsonl")
PAGE_PATH = os.path.join(APP_DIR, "relay.html")
RAINBOW_CONFIG = os.path.join(HOME, "Library/Application Support/RainbowClaude/config.json")

PORT = 8790 + max(0, os.getuid() - 501)
END_MARK = "<!-- RR:END -->"
DONE_MARK = "<!-- RR:DONE -->"
HAS_ITERM = any(os.path.isdir(p) for p in ("/Applications/iTerm.app", os.path.join(HOME, "Applications/iTerm.app")))

for d in (PROTOCOL, TRANSFER, BACKUPS, TASKS, RESULTS):
    os.makedirs(d, exist_ok=True)

# A window started from here must not inherit another account's login.
for k in list(os.environ):
    if k.startswith("CLAUDE") or k in ("AI_AGENT", "NO_COLOR", "FORCE_COLOR"):
        del os.environ[k]


def now():
    return time.time()


def stamp(t=None):
    return time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime(t or now()))


# ---------- log ----------

LOG = collections.deque(maxlen=200)


def log(msg, kind="info"):
    e = {"t": now(), "kind": kind, "msg": msg}
    LOG.append(e)
    print(time.strftime("%H:%M:%S"), msg, flush=True)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    except OSError:
        pass


def load_log():
    try:
        with open(LOG_PATH, encoding="utf-8") as f:
            lines = f.readlines()[-200:]
        for ln in lines:
            try:
                LOG.append(json.loads(ln))
            except ValueError:
                pass
    except OSError:
        pass


# ---------- state ----------

LOCK = threading.RLock()

DEFAULT_STATE = {
    "mode": "off",            # off | relay | orchestrator
    "threshold": 90,          # percent of the 5-hour or 7-day window
    "checkSec": 300,          # how often to re-check limits while everyone is spent
    "autoLaunch": True,       # open a window for the next account when it has none
    "handoffTimeoutSec": 900, # then the engine writes the handoff itself
    "chain": [],              # [{"id": "1", "on": true}, ...] in handoff order
    "main": None,             # {"acc", "pid", "cwd"} - relay mode
    "phase": "idle",
    "phaseAt": 0,
    "expect": None,           # handoff file the main window was asked to write
    "ready": None,            # handoff file waiting for a new owner
    "launch": None,           # {"acc", "cwd", "known", "until"} while a window opens
    "lastCheck": 0,
    "current": None,          # backup of the handoff now being worked on
    "appAccount": None,       # which account the Claude desktop app is logged into
    "brain": None,            # {"acc", "pid"} - orchestrator mode
    "excluded": [],           # window keys left out of the worker pool
    "tasks": {},
    "seq": 0,
}

STATE = {}


def load_state():
    s = json.loads(json.dumps(DEFAULT_STATE))
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            s.update(json.load(f))
    except (OSError, ValueError):
        pass
    STATE.clear()
    STATE.update(s)


def save_state():
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(STATE, f, indent=2, ensure_ascii=False)
    os.replace(tmp, STATE_PATH)


def set_phase(p):
    if STATE["phase"] != p:
        STATE["phase"], STATE["phaseAt"] = p, now()


# ---------- accounts and limits ----------

def rainbow_config():
    try:
        with open(RAINBOW_CONFIG, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"port": 8777 + max(0, os.getuid() - 501),
                "accounts": [{"id": "1", "label": "Claude 1", "configDir": "~/.claude"}]}


def accounts():
    cfg = rainbow_config()
    res = []
    for a in cfg.get("accounts", []):
        d = os.path.normpath(os.path.join(HOME, os.path.expandvars(os.path.expanduser(a["configDir"]))))
        res.append({"id": str(a["id"]), "label": a.get("label") or "Claude " + str(a["id"]),
                    "dir": d, "isDefault": d == os.path.join(HOME, ".claude"),
                    "accent": a.get("accent") or "default"})
    return res


def rainbow_url(path):
    return "http://127.0.0.1:%d%s" % (int(rainbow_config().get("port") or 8777), path)


USAGE = {}       # acc id -> {"five", "seven", "fiveReset", "sevenReset", "source", "color"}
USAGE_AT = [0.0]


def iso_ts(s):
    if not s:
        return None
    try:
        from datetime import datetime
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def refresh_usage(force=False):
    if force:
        try:
            urllib.request.urlopen(urllib.request.Request(rainbow_url("/api/refresh"), method="POST", data=b""), timeout=5)
        except Exception:
            pass
    try:
        with urllib.request.urlopen(rainbow_url("/api/stats"), timeout=5) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception:
        return
    for a in data.get("accounts", []):
        u = {"source": a.get("source"), "color": a.get("colorName") or "default"}
        for key, node in (("five", a.get("fiveHour")), ("seven", a.get("sevenDay"))):
            pct, reset = None, None
            if node:
                pct, reset = node.get("percent"), iso_ts(node.get("resetsAt"))
                # The window already rolled over: its numbers are stale.
                if reset and reset < now():
                    pct = 0
            u[key], u[key + "Reset"] = pct, reset
        USAGE[str(a.get("id"))] = u
    USAGE_AT[0] = now()


def used(acc_id):
    """The fuller of the two windows, or None when unknown."""
    u = USAGE.get(acc_id) or {}
    vals = [v for v in (u.get("five"), u.get("seven")) if isinstance(v, (int, float))]
    return max(vals) if vals else None


def spent(acc_id):
    p = used(acc_id)
    return p is not None and p >= STATE["threshold"]


def reset_eta(acc_id):
    u = USAGE.get(acc_id) or {}
    times = [u.get(k + "Reset") for k in ("five", "seven")
             if isinstance(u.get(k), (int, float)) and u[k] >= STATE["threshold"] and u.get(k + "Reset")]
    return max(times) if times else None


# ---------- windows ----------

def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


_tty_cache = {}


def tty_of(pid):
    if pid in _tty_cache:
        return _tty_cache[pid]
    try:
        r = subprocess.run(["/bin/ps", "-o", "tty=", "-p", str(pid)], capture_output=True, text=True, timeout=3)
        t = r.stdout.strip()
    except Exception:
        t = ""
    t = None if not t or t.startswith("?") else (t if t.startswith("/dev/") else "/dev/" + t)
    if t:
        _tty_cache[pid] = t
    return t


_transcripts = {}


def transcript_of(acc_dir, session_id):
    if not session_id:
        return None
    hit = _transcripts.get(session_id)
    if hit and os.path.exists(hit):
        return hit
    found = glob.glob(os.path.join(acc_dir, "projects", "*", session_id + ".jsonl"))
    if found:
        _transcripts[session_id] = found[0]
        return found[0]
    return None


def windows():
    """Every live interactive Claude Code session of every account."""
    res = []
    cutoff = (now() - 12 * 3600) * 1000
    for acc in accounts():
        for path in glob.glob(os.path.join(acc["dir"], "sessions", "*.json")):
            try:
                with open(path, encoding="utf-8") as f:
                    s = json.load(f)
            except (OSError, ValueError):
                continue
            pid = s.get("pid")
            if not isinstance(pid, int) or not pid_alive(pid):
                continue
            if s.get("kind", "interactive") != "interactive":
                continue
            if isinstance(s.get("updatedAt"), (int, float)) and s["updatedAt"] < cutoff:
                continue
            tty = tty_of(pid)
            if not tty:
                continue
            res.append({
                "key": "%s:%d" % (acc["id"], pid), "acc": acc["id"], "label": acc["label"],
                "pid": pid, "tty": tty, "cwd": s.get("cwd") or HOME, "name": s.get("name") or "",
                "sessionId": s.get("sessionId"),
                "status": s.get("status") or "idle", "waitingFor": s.get("waitingFor"),
                "since": (s.get("statusUpdatedAt") or s.get("updatedAt") or 0) / 1000.0,
                "transcript": transcript_of(acc["dir"], s.get("sessionId")),
            })
    res.sort(key=lambda w: (w["acc"], w["pid"]))
    # Short names for the rr command: "2" when the account has one window, "2.1", "2.2" otherwise.
    per = collections.Counter(w["acc"] for w in res)
    seen = collections.Counter()
    for w in res:
        seen[w["acc"]] += 1
        w["short"] = w["acc"] if per[w["acc"]] == 1 else "%s.%d" % (w["acc"], seen[w["acc"]])
    aw = app_window()
    if aw:
        res.append(aw)
    return res


# ---------- the Claude desktop app ----------
# The Rainbow Relay window app reads and types into the Claude app through
# Accessibility (window/claudeapp.swift) and reports here every 2 s.

APP_LOCK = threading.Lock()
APP = {"report": {}, "at": 0.0, "since": 0.0, "busy": False, "queue": [], "inflight": None, "acks": {},
       "seen": {}, "seenAt": 0.0, "lastPeek": 0.0}
PEEK_SEC = 20   # how often to switch to the app's desktop while an answer is awaited


def app_awaited():
    """Rainbow Relay is waiting for the app to answer something."""
    if any(t["status"] == "sent" and t.get("worker") == "app" for t in STATE["tasks"].values()):
        return True
    main = STATE.get("main") or {}
    return STATE["mode"] == "relay" and STATE["phase"] == "asked" and main.get("pid") == 0


def app_report(rep):
    with APP_LOCK:
        ack = rep.pop("ack", None)
        if ack and ack.get("id"):
            APP["acks"][ack["id"]] = ack
            if APP["inflight"] == ack["id"]:
                APP["inflight"] = None
        # Only a visible window can be read. While the app sits on another
        # desktop, the last snapshot read from it stands.
        if rep.get("visible"):
            busy = bool(rep.get("busy"))
            if busy != APP["busy"] or not APP["since"]:
                APP["busy"], APP["since"] = busy, now()
            APP["seen"] = {k: rep.get(k) for k in ("busy", "count", "lastFrom", "answer", "title")}
            APP["seenAt"] = now()
        APP["report"], APP["at"] = rep, now()
        if APP["queue"] and not APP["inflight"]:
            cmd = APP["queue"].pop(0)
            APP["inflight"] = cmd["id"]
            return {"command": cmd}
        if (rep.get("running") and not rep.get("visible") and now() - APP["lastPeek"] >= PEEK_SEC
                and app_awaited()):
            APP["lastPeek"] = now()
            return {"peek": True}
    return {}


def app_window():
    with APP_LOCK:
        rep, at, seen = APP["report"], APP["at"], APP["seen"]
        if now() - at > 8 or not rep.get("running"):
            return None
        acc_id = STATE.get("appAccount") or (accounts()[0]["id"] if accounts() else "1")
        acc = acc_by_id(acc_id) or {"id": acc_id, "label": "?"}
        return {"key": "app", "short": "app", "kind": "app", "acc": acc_id, "label": "Claude app",
                "accLabel": acc["label"], "pid": 0, "tty": None, "cwd": seen.get("title") or "Claude app",
                "name": seen.get("title") or "", "sessionId": None,
                "status": "busy" if seen.get("busy") else "idle",
                "waitingFor": None if rep.get("trusted") else "no Accessibility permission",
                "since": APP["since"], "transcript": None, "visible": bool(rep.get("visible")),
                "count": int(seen.get("count") or 0), "lastFrom": seen.get("lastFrom"), "seenAt": APP["seenAt"],
                "answer": seen.get("answer") if seen.get("lastFrom") == "claude" else ""}


def app_type(text, timeout=30):
    cid = "c%d" % int(now() * 1000)
    with APP_LOCK:
        APP["queue"].append({"id": cid, "text": text})
    end = now() + timeout
    while now() < end:
        with APP_LOCK:
            ack = APP["acks"].pop(cid, None)
        if ack:
            if not ack.get("ok"):
                log("could not type into the Claude app: %s" % ack.get("error"), "error")
            return bool(ack.get("ok"))
        time.sleep(0.2)
    with APP_LOCK:
        APP["queue"] = [c for c in APP["queue"] if c["id"] != cid]
    log("the Claude app did not answer (is Rainbow Relay.app running?)", "error")
    return False


def answer_of(w):
    if not w:
        return ""
    if w.get("kind") == "app":
        return w.get("answer") or ""
    return last_answer(w["transcript"])


def is_app(w):
    return bool(w) and w.get("kind") == "app"


def app_answered(w, count_before):
    """The app replied after a prompt: the chat grew past the prompt, the last
    message is Claude's and it is not writing any more. The busy flag alone is
    not enough - it is only seen while the window is in the current Space."""
    return (win_state(w) == "idle" and w.get("lastFrom") == "claude"
            and w.get("count", 0) >= count_before + 2 and bool(w.get("answer")))


def read_protocol(name):
    try:
        with open(os.path.join(PROTOCOL, name), encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def win_state(w):
    if w["waitingFor"]:
        return "dialog"
    return "busy" if w["status"] == "busy" else "idle"


def find_window(wins, ref):
    if not ref:
        return None
    for w in wins:
        if w["acc"] == ref.get("acc") and w["pid"] == ref.get("pid"):
            return w
    return None


# ---------- typing into windows ----------

TYPE_SCRIPT = r'''
on run argv
  set theText to item 1 of argv
  set target to item 2 of argv
  set n to 0
''' + (r'''
  if application id "com.googlecode.iterm2" is running then
    tell application id "com.googlecode.iterm2"
      repeat with w in windows
        repeat with t in tabs of w
          repeat with s in sessions of t
            if (tty of s) is target then
              -- Text first, Return a moment later: sent together, Claude takes
              -- the Return as part of a paste and does not submit.
              tell s to write text theText newline no
              delay 0.35
              tell s to write text ""
              set n to n + 1
            end if
          end repeat
        end repeat
      end repeat
    end tell
  end if
''' if HAS_ITERM else "") + r'''
  if n is 0 and application "Terminal" is running then
    tell application "Terminal"
      repeat with w in windows
        repeat with t in tabs of w
          if (tty of t) is target then
            do script theText in t
            set n to n + 1
          end if
        end repeat
      end repeat
    end tell
  end if
  return n
end run
'''

_type_lock = threading.Lock()


def type_into(w, text):
    """Types one line + Return into the window. Newlines would submit early."""
    if is_app(w):
        return app_type(text)
    text = " ".join(text.split("\n"))
    with _type_lock:
        try:
            r = subprocess.run(["/usr/bin/osascript", "-e", TYPE_SCRIPT, text, w["tty"]],
                               capture_output=True, text=True, timeout=20)
        except Exception as e:
            log("could not type into %s: %s" % (w["label"], e), "error")
            return False
    if r.returncode != 0 or (r.stdout.strip() or "0") == "0":
        log("could not type into %s (%s): %s" % (w["label"], w["tty"], r.stderr.strip() or "window not found"), "error")
        return False
    return True


OPEN_ITERM = r'''
on run argv
  set cmd to item 1 of argv
  set winTitle to item 2 of argv
  tell application id "com.googlecode.iterm2"
    set w to (create window with default profile)
    tell current session of w
      set name to winTitle
      write text cmd
    end tell
  end tell
end run
'''

OPEN_TERMINAL = r'''
on run argv
  tell application "Terminal"
    set t to do script (item 1 of argv)
    set custom title of t to (item 2 of argv)
  end tell
end run
'''


def open_window(acc, cwd):
    cwd = cwd if os.path.isdir(cwd or "") else HOME
    cmd = "clear; cd %s && " % shlex.quote(cwd)
    cmd += "unset CLAUDE_CONFIG_DIR; claude" if acc["isDefault"] else \
        "export CLAUDE_CONFIG_DIR=%s; claude" % shlex.quote(acc["dir"])
    try:
        r = subprocess.run(["/usr/bin/osascript", "-e", OPEN_ITERM if HAS_ITERM else OPEN_TERMINAL,
                            cmd, "Claude · " + acc["label"]], capture_output=True, text=True, timeout=20)
        if r.returncode != 0:
            log("could not open a window for %s: %s" % (acc["label"], r.stderr.strip()), "error")
            return False
    except Exception as e:
        log("could not open a window for %s: %s" % (acc["label"], e), "error")
        return False
    return True


def paint(w):
    color = (USAGE.get(w["acc"]) or {}).get("color")
    if not color or color == "default":
        return
    try:
        urllib.request.urlopen(urllib.request.Request(
            rainbow_url("/api/color?id=%s&name=%s&pid=%d" % (w["acc"], color, w["pid"])),
            method="POST", data=b""), timeout=10)
    except Exception:
        pass


# ---------- transcripts ----------

def read_entries(path, max_bytes=1_500_000):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            raw = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    out = []
    for ln in raw.splitlines():
        try:
            out.append(json.loads(ln))
        except ValueError:
            pass
    return out


def entry_text(e):
    c = (e.get("message") or {}).get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text").strip()
    return ""


def is_human(e):
    if e.get("type") != "user" or e.get("isMeta") or e.get("isSidechain"):
        return False
    c = (e.get("message") or {}).get("content")
    if isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
        return False
    return bool(entry_text(e))


def last_answer(path):
    """Text the assistant wrote since the last human prompt."""
    if not path:
        return ""
    parts = []
    for e in reversed(read_entries(path)):
        if is_human(e):
            break
        if e.get("type") == "assistant" and not e.get("isSidechain"):
            t = entry_text(e)
            if t:
                parts.append(t)
    return "\n\n".join(reversed(parts))


def recent_dialog(path, turns=4):
    if not path:
        return []
    out = []
    for e in reversed(read_entries(path)):
        if is_human(e):
            out.append(("Пользователь", entry_text(e)))
            if sum(1 for r, _ in out if r == "Пользователь") >= turns:
                break
        elif e.get("type") == "assistant" and not e.get("isSidechain"):
            t = entry_text(e)
            if t:
                out.append(("Claude", t))
    return list(reversed(out))


# ---------- relay mode ----------

def chain_ids():
    known = [a["id"] for a in accounts()]
    ch = [c for c in STATE["chain"] if c["id"] in known]
    for i in known:
        if not any(c["id"] == i for c in ch):
            ch.append({"id": i, "on": True})
    STATE["chain"] = ch
    return [c["id"] for c in ch if c["on"]]


def acc_by_id(i):
    for a in accounts():
        if a["id"] == i:
            return a
    return None


def handoff_name(acc_id):
    return "handoff-%s-claude%s.md" % (stamp(), acc_id)


def ask_handoff(w, reason):
    name = handoff_name(w["acc"])
    path = os.path.join(TRANSFER, name)
    pct = used(w["acc"])
    why = reason if reason else "лимит аккаунта %s%%" % (int(pct) if pct is not None else "?")
    if is_app(w):
        text = ("[RR HANDOFF] Rainbow Relay: %s. Работу продолжит другой Claude, он не видит этот чат. "
                "Напиши в ответе полный контекст работы строго по шаблону ниже, последней строкой %s. "
                "Больше ничего не делай.\n\n%s" % (why, END_MARK, read_protocol("HANDOFF.md")))
    else:
        text = None
    text = text or ("[RR HANDOFF] Rainbow Relay: %s. Работу продолжит другой Claude. "
            "Закончи текущее действие и новых не начинай. Затем прочитай %s и строго по этому шаблону "
            "запиши полный контекст работы в файл %s (последней строкой %s). "
            "Когда файл записан — остановись и больше ничего не делай."
            % (reason if reason else "лимит аккаунта %s%%" % (int(pct) if pct is not None else "?"),
               os.path.join(PROTOCOL, "HANDOFF.md"), path, END_MARK))
    count_before = w.get("count", 0)
    if type_into(w, text):
        STATE["askCount"] = count_before
        STATE["expect"] = path
        STATE["main"]["cwd"] = w["cwd"]
        set_phase("asked")
        log("%s: asked to write its context to %s" % (w["label"], name), "handoff")
        return True
    return False


def complete(path):
    try:
        with open(path, encoding="utf-8") as f:
            return END_MARK in f.read()
    except OSError:
        return False


def title_of(path):
    try:
        with open(path, encoding="utf-8") as f:
            for ln in f:
                if ln.startswith("# "):
                    return ln[2:].strip()
    except OSError:
        pass
    return "без заголовка"


def slug(s, n=50):
    s = re.sub(r"[^\w\- ]+", "", s, flags=re.UNICODE).strip().replace(" ", "-")
    return (s[:n] or "handoff").strip("-")


def auto_handoff(w_ref, why):
    """The main window never wrote its context: build one from the transcript."""
    acc = acc_by_id(STATE["main"]["acc"]) if STATE.get("main") else None
    tpath = None
    if w_ref:
        tpath = w_ref.get("transcript")
    elif acc and STATE["main"].get("sessionId"):
        tpath = transcript_of(acc["dir"], STATE["main"]["sessionId"])
    cwd = (STATE.get("main") or {}).get("cwd") or HOME
    lines = ["# Авто-передача: Claude не успел записать контекст", "",
             "Записано Rainbow Relay, потому что %s." % why, "",
             "- Рабочая папка: `%s`" % cwd,
             "- Аккаунт, который работал: %s" % (acc["label"] if acc else "?"),
             "- Полная история прошлой сессии (JSONL): `%s`" % (tpath or "не найдена"), "",
             "## Что делать",
             "1. Прочитай конец истории сессии выше (последние ~300 строк; в каждой строке JSON, "
             "реплики пользователя — type=user, ответы — type=assistant).",
             "2. Восстанови, какая была задача и на чём остановились.",
             "3. Продолжи работу. Если не уверен — сначала коротко опиши пользователю план.", "",
             "## Последние реплики"]
    for role, text in recent_dialog(tpath):
        t = text if len(text) < 3000 else text[:3000] + " …"
        lines += ["", "**%s:**" % role, "", t]
    lines += ["", END_MARK, ""]
    path = os.path.join(TRANSFER, handoff_name(STATE["main"]["acc"] if STATE.get("main") else "x"))
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    log("context built automatically (%s)" % why, "handoff")
    return path


def next_accounts(from_acc):
    """Accounts with room, in chain order after from_acc; the account that
    just ran out comes last, once it has reset."""
    ids = chain_ids()
    start = ids.index(from_acc) + 1 if from_acc in ids else 0
    return [i for i in ids[start:] + ids[:start] if not spent(i)]


def free_window(wins, acc_id, cwd=None, exclude_pid=None):
    cands = [w for w in wins if w["acc"] == acc_id and w["pid"] != exclude_pid and win_state(w) == "idle"]
    cands.sort(key=lambda w: (w["cwd"] != cwd, -w["since"]))
    return cands[0] if cands else None


def feed(w, ready):
    title = title_of(ready)
    dest = os.path.join(BACKUPS, "%s_%s.md" % (stamp(), slug(title)))
    try:
        os.replace(ready, dest)
    except OSError as e:
        log("could not move %s to backups: %s" % (ready, e), "error")
        return False
    prev = acc_by_id(STATE["main"]["acc"]) if STATE.get("main") else None
    if is_app(w):
        try:
            with open(dest, encoding="utf-8") as f:
                body = f.read().replace(END_MARK, "").strip()
        except OSError:
            body = ""
        text = ("[RR CONTINUE] Rainbow Relay: ты продолжаешь работу другого Claude (%s), у которого кончился лимит. "
                "Ниже полный контекст: задача, что сделано и следующие шаги. Продолжи с места остановки, "
                "как свою задачу; пользователь тот же.\n\n%s" % (prev["label"] if prev else "?", body))
    else:
        text = None
    text = text or ("[RR CONTINUE] Rainbow Relay: ты продолжаешь работу другого Claude (%s), у которого кончился лимит. "
            "Прочитай %s — там задача, рабочая папка, что сделано и следующие шаги. "
            "Продолжи с места остановки, как свою задачу; пользователь тот же. "
            "Если тебя снова попросят записать контекст — делай это так же, по шаблону %s."
            % (prev["label"] if prev else "?", dest, os.path.join(PROTOCOL, "HANDOFF.md")))
    if not type_into(w, text):
        os.replace(dest, ready)
        return False
    STATE["main"] = {"acc": w["acc"], "pid": w["pid"], "cwd": w["cwd"], "sessionId": w["sessionId"]}
    STATE["current"] = dest
    STATE["ready"] = None
    STATE["expect"] = None
    set_phase("working")
    log("work handed to %s (\"%s\")" % (w["label"], title), "handoff")
    return True


def adopt_dropped(wins):
    """A complete handoff that appeared in transfer/ on its own (the user asked
    Claude by hand) is picked up like a requested one."""
    for p in sorted(glob.glob(os.path.join(TRANSFER, "*.md"))):
        if p != STATE.get("expect") and complete(p):
            return p
    return None


def relay_tick(wins):
    main = find_window(wins, STATE.get("main"))
    phase = STATE["phase"]

    if not STATE.get("main"):
        set_phase("idle")
        return

    if phase in ("idle", "lost"):
        set_phase("working" if main else "lost")
        phase = STATE["phase"]

    if phase == "working":
        if not main:
            alt = [w for w in wins if w["acc"] == STATE["main"]["acc"]]
            if alt:
                alt.sort(key=lambda w: -w["since"])
                STATE["main"].update(pid=alt[0]["pid"], cwd=alt[0]["cwd"], sessionId=alt[0]["sessionId"])
                log("main window closed — another %s window is main now" % alt[0]["label"])
            else:
                set_phase("lost")
            return
        STATE["main"]["sessionId"] = main["sessionId"]
        dropped = adopt_dropped(wins)
        if dropped:
            STATE["ready"] = dropped
            set_phase("ready")
            log("a finished context appeared in transfer: %s" % os.path.basename(dropped), "handoff")
            return
        if spent(main["acc"]) and win_state(main) != "dialog":
            ask_handoff(main, None)
        return

    if phase == "asked" and is_app(main) and STATE.get("expect"):
        ans = answer_of(main)
        if app_answered(main, STATE.get("askCount", 0)) and (END_MARK in ans or now() - main["since"] > 15):
            with open(STATE["expect"], "w", encoding="utf-8") as f:
                f.write(ans.replace(END_MARK, "").rstrip() + "\n\n" + END_MARK + "\n")

    if phase == "asked":
        exp = STATE.get("expect")
        if exp and complete(exp):
            STATE["ready"] = exp
            set_phase("ready")
            log("context written: %s" % os.path.basename(exp), "handoff")
            return
        dropped = adopt_dropped(wins)
        if dropped:
            STATE["ready"] = dropped
            set_phase("ready")
            return
        waited = now() - STATE["phaseAt"]
        if not main:
            STATE["ready"] = auto_handoff(None, "the main window closed before writing its context")
            set_phase("ready")
        elif waited > STATE["handoffTimeoutSec"]:
            STATE["ready"] = auto_handoff(main, "no file after %d min" % (waited // 60))
            set_phase("ready")
        elif win_state(main) == "idle" and main["since"] > STATE["phaseAt"] + 5 and now() - main["since"] > 90:
            # Turned idle well after the request and still no file: the limit
            # most likely cut it off mid-write.
            STATE["ready"] = auto_handoff(main, "the window stopped without writing the file (probably out of limit)")
            set_phase("ready")
        return

    if phase in ("ready", "waiting"):
        if phase == "waiting" and now() - STATE["lastCheck"] >= STATE["checkSec"]:
            STATE["lastCheck"] = now()
            refresh_usage(force=True)
        cwd = STATE["main"].get("cwd")
        cands = next_accounts(STATE["main"]["acc"])
        # First an idle window of an account with room, in chain order...
        for acc_id in cands:
            w = free_window(wins, acc_id, cwd, exclude_pid=STATE["main"]["pid"])
            if not w and acc_id == STATE["main"]["acc"] and main and win_state(main) == "idle":
                w = main  # the same account reset: hand the work back to the window that wrote it
            if w:
                feed(w, STATE["ready"])
                return
        # ...then a new window for an account that has none open.
        for acc_id in cands:
            acc = acc_by_id(acc_id)
            if STATE["autoLaunch"] and acc and not any(x["acc"] == acc_id for x in wins):
                if open_window(acc, cwd):
                    STATE["launch"] = {"acc": acc_id, "until": now() + 180}
                    set_phase("launching")
                    log("opening a new %s window in %s" % (acc["label"], cwd))
                return
        if phase != "waiting":
            set_phase("waiting")
            STATE["lastCheck"] = now()
            if cands:
                log("%s has room, but every window is busy — waiting"
                    % ", ".join(acc_by_id(i)["label"] for i in cands if acc_by_id(i)), "warn")
            else:
                log("every account in the chain is out of limit — waiting for a reset (checking every %d min)"
                    % (STATE["checkSec"] // 60), "warn")
        return

    if phase == "launching":
        L = STATE["launch"] or {}
        fresh = [w for w in wins if w["acc"] == L.get("acc") and w["since"] > STATE["phaseAt"] - 5]
        if fresh:
            w = fresh[0]
            if win_state(w) == "idle" and now() - w["since"] > 1.5:
                paint(w)
                time.sleep(1.0)
                feed(w, STATE["ready"])
                STATE["launch"] = None
        elif now() > L.get("until", 0):
            log("the new window never started (waiting on \"trust this folder\"?)", "warn")
            STATE["launch"] = None
            set_phase("ready")


# ---------- orchestrator mode ----------

def workers(wins):
    brain = STATE.get("brain") or {}
    res = []
    for w in wins:
        if w["acc"] == brain.get("acc") and w["pid"] == brain.get("pid"):
            continue
        if w["key"] in STATE["excluded"]:
            continue
        res.append(w)
    return res


def task_of_window(key):
    for t in STATE["tasks"].values():
        if t["worker"] == key and t["status"] == "sent":
            return t
    return None


def worker_info(w):
    st = win_state(w)
    t = task_of_window(w["key"])
    p = used(w["acc"])
    if t:
        st = "busy"
    free = st == "idle" and not (p is not None and p >= 99)
    return {"id": w["short"], "key": w["key"], "account": w["label"], "cwd": w["cwd"],
            "state": "limit" if (st == "idle" and not free) else st, "free": free,
            "usedPercent": p, "task": t["id"] if t else None}


def resolve(wins, target):
    target = str(target).strip()
    pool = workers(wins)
    if target in ("any", "free", "*"):
        free = [w for w in pool if worker_info(w)["free"]]
        return free[0] if free else None
    for w in wins:
        if target in (w["short"], w["key"], str(w["pid"])):
            return w
    for w in pool:
        if target.lower() == w["label"].lower() or target == w["acc"]:
            return w
    return None


def new_task_id():
    STATE["seq"] += 1
    return "t-%04d" % STATE["seq"]


def send_task(t, w):
    result = os.path.join(RESULTS, t["id"] + ".md")
    if is_app(w):
        with open(t["file"], encoding="utf-8") as f:
            body = f.read().split("\n---\n")[0].strip()
        text = ("[RR TASK %s] Задача от оркестратора Rainbow Relay (другое окно Claude). "
                "Выполни её и напиши итог прямо в ответе: что сделано, что не получилось, вопросы. "
                "Файлов для итога не создавай.\n\n%s" % (t["id"], body))
    else:
        text = None
    text = text or ("[RR TASK %s] Задача от оркестратора Rainbow Relay. Прочитай %s и выполни. "
            "Итог запиши в %s (последней строкой %s). Правила исполнителя: %s"
            % (t["id"], t["file"], result, DONE_MARK, os.path.join(PROTOCOL, "WORKER.md")))
    count_before = w.get("count", 0)
    if not type_into(w, text):
        return False
    t["appCount"] = count_before
    t.update(status="sent", worker=w["key"], workerLabel=w["label"], sentAt=now(), result=result, seenBusy=False)
    log("%s → %s: %s" % (t["id"], w["label"], t["title"]), "task")
    return True


def create_task(target, text, title, wins):
    tid = new_task_id()
    path = os.path.join(TASKS, tid + ".md")
    title = (title or text.strip().splitlines()[0] if text.strip() else tid)[:80]
    with open(path, "w", encoding="utf-8") as f:
        f.write("# %s — %s\n\n%s\n\n---\nКогда закончишь — запиши итог в `%s`, последней строкой `%s`.\n"
                % (tid, title, text.strip(), os.path.join(RESULTS, tid + ".md"), DONE_MARK))
    t = {"id": tid, "title": title, "file": path, "target": str(target), "status": "queued",
         "worker": None, "createdAt": now(), "notified": False, "collected": False}
    STATE["tasks"][tid] = t
    w = resolve(wins, target)
    if w and worker_info(w)["free"]:
        send_task(t, w)
    else:
        log("%s queued (waiting for %s)" % (tid, "a free worker" if target in ("any", "free", "*") else target), "task")
    return t


def capture_result(t, w, why):
    text = answer_of(w)
    with open(t["result"], "w", encoding="utf-8") as f:
        f.write("# Итог %s (собран Rainbow Relay: %s)\n\n%s\n\n%s\n"
                % (t["id"], why, text or "_ответа в истории не нашлось_", DONE_MARK))


def orchestrator_tick(wins):
    by_key = {w["key"]: w for w in wins}
    for t in list(STATE["tasks"].values()):
        if t["status"] == "sent":
            w = by_key.get(t["worker"])
            if complete_result(t["result"]):
                t.update(status="done", doneAt=now())
                log("%s done (%s)" % (t["id"], t.get("workerLabel")), "task")
            elif not w:
                t.update(status="failed", doneAt=now())
                log("%s: the worker window closed" % t["id"], "warn")
            else:
                if win_state(w) != "idle":
                    t["seenBusy"] = True
                idle_for = now() - w["since"]
                if is_app(w):
                    if app_answered(w, t.get("appCount", 0)):
                        capture_result(t, w, "ответ из приложения Claude")
                        t.update(status="done", doneAt=now(), auto=True)
                        log("%s done (%s)" % (t["id"], t.get("workerLabel")), "task")
                elif win_state(w) == "idle" and w["since"] > t["sentAt"] + 3 and idle_for > 20:
                    capture_result(t, w, "исполнитель закончил, но не записал файл")
                    t.update(status="done", doneAt=now(), auto=True)
                    log("%s done (%s, result taken from its answer)" % (t["id"], t.get("workerLabel")), "task")
    # The queue, oldest first.
    for t in sorted(STATE["tasks"].values(), key=lambda x: x["createdAt"]):
        if t["status"] != "queued":
            continue
        w = resolve(wins, t["target"])
        if w and worker_info(w)["free"]:
            send_task(t, w)
    # Tell an idle brain about results it has not picked up itself.
    brain = find_window(wins, STATE.get("brain"))
    ready = [t for t in STATE["tasks"].values()
             if t["status"] in ("done", "failed") and not t["notified"] and not t["collected"]]
    if brain and ready and win_state(brain) == "idle" and now() - brain["since"] > 3:
        parts = ["%s (%s%s): %s" % (t["id"], t.get("workerLabel") or "?",
                                    ", окно закрылось" if t["status"] == "failed" else "", t.get("result") or "-")
                 for t in ready]
        text = ("[RR RESULT] Готово: %s. Прочитай итоги (или `rr result <id>`) и продолжай управлять исполнителями; "
                "`rr workers` покажет, кто свободен." % "; ".join(parts))
        if type_into(brain, text):
            for t in ready:
                t["notified"] = True


def complete_result(path):
    try:
        with open(path, encoding="utf-8") as f:
            return DONE_MARK in f.read()
    except (OSError, TypeError):
        return False


def start_orchestrator(brain_key, task, wins):
    brain = next((w for w in wins if w["key"] == brain_key), None)
    if not brain:
        return {"ok": False, "error": "window not found"}
    if is_app(brain):
        return {"ok": False, "error": "the Claude app cannot run rr; pick a terminal window"}
    old = STATE.get("brain") or {}
    if STATE["mode"] == "orchestrator" and old.get("acc") == brain["acc"] and old.get("pid") == brain["pid"]:
        return {"ok": True, "already": True}
    STATE["brain"] = {"acc": brain["acc"], "pid": brain["pid"]}
    STATE["mode"] = "orchestrator"
    pool = workers(wins)
    names = ", ".join("%s (id %s)" % (w["label"], w["short"]) for w in pool) or "пока нет"
    goal = task.strip() or "её даст пользователь прямо в этом окне (если уже работаешь над задачей — это она). Разбивай работу на части и раздавай исполнителям"
    text = ("[RR ORCHESTRATOR] Ты — оркестратор Rainbow Relay. Сначала прочитай %s: там роль и команда rr. "
            "Исполнители сейчас: %s. Задача: %s"
            % (os.path.join(PROTOCOL, "ORCHESTRATOR.md"), names, goal))
    ok = type_into(brain, text)
    log("Orchestrator: brain is %s, %d workers" % (brain["label"], len(pool)), "mode")
    return {"ok": ok}


# ---------- engine ----------

def engine():
    while True:
        try:
            if now() - USAGE_AT[0] > 10:
                refresh_usage()
            wins = windows()
            with LOCK:
                if STATE["mode"] == "relay":
                    relay_tick(wins)
                elif STATE["mode"] == "orchestrator":
                    orchestrator_tick(wins)
                save_state()
        except Exception as e:
            log("engine error: %s" % e, "error")
        time.sleep(3)


# ---------- API ----------

def public_state():
    wins = windows()
    with LOCK:
        chain_ids()
        accs = []
        for a in accounts():
            u = USAGE.get(a["id"]) or {}
            accs.append({"id": a["id"], "label": a["label"], "color": u.get("color") or a["accent"],
                         "five": u.get("five"), "seven": u.get("seven"), "source": u.get("source"),
                         "spent": spent(a["id"]), "resetAt": reset_eta(a["id"])})
        main = STATE.get("main") or {}
        brain = STATE.get("brain") or {}
        ws = []
        for w in wins:
            ws.append({"key": w["key"], "short": w["short"], "acc": w["acc"], "label": w["label"],
                       "pid": w["pid"], "cwd": w["cwd"].replace(HOME, "~"), "name": w["name"],
                       "state": win_state(w), "waitingFor": w["waitingFor"],
                       "main": w["acc"] == main.get("acc") and w["pid"] == main.get("pid"),
                       "brain": w["acc"] == brain.get("acc") and w["pid"] == brain.get("pid"),
                       "worker": w["key"] not in STATE["excluded"],
                       "task": (task_of_window(w["key"]) or {}).get("id"),
                       "kind": w.get("kind", "cli"), "visible": w.get("visible", True), "accLabel": w.get("accLabel")})
        tasks = sorted(STATE["tasks"].values(), key=lambda t: -t["createdAt"])[:12]
        return {
            "mode": STATE["mode"], "phase": STATE["phase"], "phaseAt": STATE["phaseAt"],
            "threshold": STATE["threshold"], "checkSec": STATE["checkSec"], "autoLaunch": STATE["autoLaunch"],
            "chain": STATE["chain"], "main": STATE.get("main"), "brain": STATE.get("brain"),
            "current": STATE.get("current"), "ready": STATE.get("ready"), "lastCheck": STATE["lastCheck"],
            "accounts": accs, "windows": ws, "usageAt": USAGE_AT[0],
            "tasks": [{k: t.get(k) for k in ("id", "title", "status", "workerLabel", "target", "auto")} for t in tasks],
            "log": list(LOG)[-30:], "dirs": {"data": DATA}, "now": now(),
        }


def open_in_finder(what):
    p = {"transfer": TRANSFER, "backups": BACKUPS, "tasks": TASKS, "results": RESULTS, "data": DATA}.get(what, DATA)
    subprocess.Popen(["/usr/bin/open", p])


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def reply(self, obj, code=200, ctype="application/json; charset=utf-8"):
        body = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except ValueError:
            return {}

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def route(self, method):
        from urllib.parse import urlparse, parse_qs
        u = urlparse(self.path)
        p, q = u.path, {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if p == "/" and method == "GET":
                with open(PAGE_PATH, "rb") as f:
                    return self.reply(f.read(), ctype="text/html; charset=utf-8")
            if p == "/api/app/report" and method == "POST":
                return self.reply(app_report(self.body()))
            if p == "/api/state":
                return self.reply(public_state())
            b = self.body() if method == "POST" else {}
            if p == "/api/mode" and method == "POST":
                with LOCK:
                    m = b.get("mode")
                    if m not in ("off", "relay", "orchestrator"):
                        return self.reply({"ok": False, "error": "bad mode"}, 400)
                    STATE["mode"] = m
                    if m == "relay":
                        set_phase("idle")
                    log({"off": "modes off", "relay": "Relay mode on",
                         "orchestrator": "Orchestrator mode on"}[m], "mode")
                    save_state()
                return self.reply({"ok": True})
            if p == "/api/main" and method == "POST":
                wins = windows()
                w = next((x for x in wins if x["key"] == b.get("key")), None)
                if not w:
                    return self.reply({"ok": False, "error": "window not found"}, 404)
                with LOCK:
                    STATE["main"] = {"acc": w["acc"], "pid": w["pid"], "cwd": w["cwd"], "sessionId": w["sessionId"]}
                    STATE["expect"] = STATE["ready"] = None
                    set_phase("working")
                    log("main window: %s (%s)" % (w["label"], w["cwd"].replace(HOME, "~")), "mode")
                    save_state()
                return self.reply({"ok": True})
            if p == "/api/chain" and method == "POST":
                with LOCK:
                    known = {a["id"] for a in accounts()}
                    STATE["chain"] = [{"id": str(c["id"]), "on": bool(c.get("on", True))}
                                      for c in b.get("chain", []) if str(c.get("id")) in known]
                    chain_ids()
                    save_state()
                return self.reply({"ok": True})
            if p == "/api/settings" and method == "POST":
                with LOCK:
                    if "threshold" in b:
                        STATE["threshold"] = max(50, min(99, int(b["threshold"])))
                    if "checkSec" in b:
                        STATE["checkSec"] = max(60, min(3600, int(b["checkSec"])))
                    if "appAccount" in b and acc_by_id(str(b["appAccount"])):
                        STATE["appAccount"] = str(b["appAccount"])
                    if "autoLaunch" in b:
                        STATE["autoLaunch"] = bool(b["autoLaunch"])
                    save_state()
                return self.reply({"ok": True})
            if p == "/api/handoff-now" and method == "POST":
                wins = windows()
                with LOCK:
                    main = find_window(wins, STATE.get("main"))
                    if not main:
                        return self.reply({"ok": False, "error": "no main window"}, 400)
                    ok = ask_handoff(main, "пользователь попросил передать работу сейчас")
                    save_state()
                return self.reply({"ok": ok})
            if p == "/api/cancel" and method == "POST":
                with LOCK:
                    if STATE.get("ready") and os.path.exists(STATE["ready"]):
                        os.replace(STATE["ready"], os.path.join(BACKUPS, "%s_отменено_%s" % (stamp(), os.path.basename(STATE["ready"]))))
                    STATE["expect"] = STATE["ready"] = STATE["launch"] = None
                    set_phase("working" if STATE.get("main") else "idle")
                    log("handoff cancelled", "mode")
                    save_state()
                return self.reply({"ok": True})
            if p == "/api/orchestrator/start" and method == "POST":
                wins = windows()
                with LOCK:
                    r = start_orchestrator(b.get("brain"), b.get("task") or "", wins)
                    save_state()
                return self.reply(r)
            if p == "/api/worker" and method == "POST":
                with LOCK:
                    k = b.get("key")
                    ex = set(STATE["excluded"])
                    ex.discard(k) if b.get("on") else ex.add(k)
                    STATE["excluded"] = sorted(ex)
                    save_state()
                return self.reply({"ok": True})
            if p == "/api/open" and method == "POST":
                open_in_finder(b.get("what"))
                return self.reply({"ok": True})

            # ----- the rr command -----
            if p == "/api/workers":
                wins = windows()
                with LOCK:
                    return self.reply({"mode": STATE["mode"], "workers": [worker_info(w) for w in workers(wins)]})
            if p == "/api/task" and method == "POST":
                text = b.get("text") or ""
                if not text.strip():
                    return self.reply({"ok": False, "error": "empty task"}, 400)
                wins = windows()
                with LOCK:
                    target = str(b.get("target") or "any")
                    if target not in ("any", "free", "*") and not resolve(wins, target):
                        return self.reply({"ok": False, "error": "no worker \"%s\" (see rr workers)" % target}, 404)
                    t = create_task(target, text, b.get("title"), wins)
                    save_state()
                    return self.reply({"ok": True, "id": t["id"], "status": t["status"], "result": os.path.join(RESULTS, t["id"] + ".md")})
            if p == "/api/task":
                with LOCK:
                    t = STATE["tasks"].get(q.get("id", ""))
                    if not t:
                        return self.reply({"ok": False, "error": "no such task"}, 404)
                    out = dict(t)
                    if t["status"] in ("done", "failed") and q.get("collect"):
                        t["collected"] = True
                        save_state()
                if out["status"] == "done":
                    try:
                        with open(out["result"], encoding="utf-8") as f:
                            out["text"] = f.read()
                    except OSError:
                        out["text"] = ""
                return self.reply(out)
            if p == "/api/tasks":
                with LOCK:
                    return self.reply({"tasks": sorted(STATE["tasks"].values(), key=lambda t: t["createdAt"])})
            if p == "/api/say" and method == "POST":
                wins = windows()
                w = resolve(wins, b.get("target") or "")
                if not w:
                    return self.reply({"ok": False, "error": "window not found"}, 404)
                return self.reply({"ok": type_into(w, b.get("text") or "")})
            if p == "/api/read":
                wins = windows()
                w = resolve(wins, q.get("target") or "")
                if not w:
                    return self.reply({"ok": False, "error": "window not found"}, 404)
                return self.reply({"ok": True, "state": win_state(w), "text": answer_of(w)})
            return self.reply({"error": "not found"}, 404)
        except BrokenPipeError:
            pass
        except Exception as e:
            log("API error %s: %s" % (p, e), "error")
            try:
                self.reply({"ok": False, "error": str(e)}, 500)
            except Exception:
                pass


def main():
    load_state()
    load_log()
    try:
        urllib.request.urlopen("http://127.0.0.1:%d/api/state" % PORT, timeout=2)
        print("already running on port %d" % PORT)
        return
    except Exception:
        pass
    with open(os.path.join(DATA, "port"), "w") as f:
        f.write(str(PORT))
    refresh_usage()
    threading.Thread(target=engine, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    log("Rainbow Relay started on port %d" % PORT)
    srv.serve_forever()


if __name__ == "__main__":
    main()
