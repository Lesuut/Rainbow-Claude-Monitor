#!/usr/bin/env python3
"""Rainbow Claude Monitor - macOS server.

The macOS counterpart of server.ps1: a local HTTP server on 127.0.0.1 that
serves the glass widget (widget.html), the original full panel (/panel) and a
JSON feed with CPU/RAM load and the limits of every Claude account.

Python 3 stdlib only - the system /usr/bin/python3 is enough.

What differs from Windows:
  * The OAuth token lives in the login Keychain, not in .credentials.json.
    Claude Code names the item "Claude Code-credentials" for the default
    ~/.claude, and "Claude Code-credentials-<sha256(CLAUDE_CONFIG_DIR)[:8]>"
    for any other config dir. It is read with /usr/bin/security at request time
    and never stored or logged. A .credentials.json in the config dir is still
    honoured when there is one.
  * CPU and memory come from the Mach host statistics (ctypes, no subprocess).
  * Launch opens a new Terminal window through AppleScript, with the account's
    own CLAUDE_CONFIG_DIR, and types /color into that exact tab once its
    session registers - the tab is found by its tty.
"""

import ctypes
import ctypes.util
import hashlib
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
CONFIG_PATH = os.path.join(ROOT, "config.json")
EXAMPLE_PATH = os.path.join(ROOT, "config.example.json")
COLORS_PATH = os.path.join(ROOT, "colors.json")
# Last good limits per account (percent + reset time only, never the token),
# shown after a reboot until the first live request succeeds.
SAVED_USAGE_PATH = os.path.join(ROOT, "usage-saved.json")
WIDGET_PATH = os.path.join(ROOT, "widget.html")
# The original full-screen panel: next to this file after install, one folder
# up when run straight from the repository.
PANEL_PATHS = [os.path.join(ROOT, "panel.html"), os.path.join(ROOT, "..", "index.html")]

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
COLOR_NAMES = ["red", "orange", "yellow", "green", "cyan", "blue", "purple", "pink", "default"]
DEFAULT_DIR = os.path.join(HOME, ".claude")

# A server started from inside a Claude Code session inherits its markers.
# Windows opened through Terminal get a fresh login shell anyway, but the
# subprocesses started from here (osascript, security) should not carry them.
for _k in list(os.environ):
    if _k.startswith("CLAUDE") or _k in ("AI_AGENT", "NO_COLOR", "FORCE_COLOR"):
        os.environ.pop(_k, None)


def log(msg):
    sys.stderr.write(time.strftime("%H:%M:%S ") + msg + "\n")
    sys.stderr.flush()


def now_ms():
    return int(time.time() * 1000)


# ---------- configuration ----------

def load_config():
    if not os.path.exists(CONFIG_PATH):
        with open(EXAMPLE_PATH, encoding="utf-8") as f:
            sample = json.load(f)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(strip_comments(sample), f, indent=2, ensure_ascii=False)
        log("config.json was missing - wrote one from config.example.json")
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def strip_comments(node):
    """config.example.json annotates keys with "//..." siblings; drop them."""
    if isinstance(node, dict):
        return {k: strip_comments(v) for k, v in node.items() if not k.startswith("//")}
    if isinstance(node, list):
        return [strip_comments(v) for v in node]
    return node


def resolve_path(p):
    """Absolute stays, ~ expands, anything else hangs off the home folder."""
    if not p:
        return None
    p = os.path.expandvars(os.path.expanduser(p))
    if not os.path.isabs(p):
        p = os.path.join(HOME, p)
    return os.path.normpath(p)


def parse_args():
    port, no_browser = 0, False
    args = sys.argv[1:]
    for i, a in enumerate(args):
        if a == "--port" and i + 1 < len(args):
            port = int(args[i + 1])
        elif a == "--no-browser":
            no_browser = True
    return port, no_browser


CFG = strip_comments(load_config())
ARG_PORT, ARG_NO_BROWSER = parse_args()

TITLE = CFG.get("title") or "Rainbow Claude"
PORT = ARG_PORT or int(CFG.get("port") or 8777)
OPEN_BROWSER = bool(CFG.get("openBrowser", False)) and not ARG_NO_BROWSER
LOCATION = CFG.get("location")

_ui = CFG.get("ui") or {}
UI = {
    "title": TITLE,
    "columns": _ui.get("columns", "auto"),
    "theme": _ui.get("theme", "auto"),
    "duskMinutes": float(_ui.get("duskMinutes", 45)),
    "refreshMs": int(_ui.get("refreshMs", 1000)),
    "showMachine": bool(_ui.get("showMachine", True)),
    "showSevenDay": bool(_ui.get("showSevenDay", True)),
    "hotPercent": float(_ui.get("hotPercent", 90)),
    "accents": _ui.get("accents") or {},
}

_usage = CFG.get("usage") or {}
USAGE_SOURCE = _usage.get("source", "auto")
LIVE_OK_SEC = int(_usage.get("liveOkSec", 120))
LIVE_BAD_SEC = int(_usage.get("liveBadSec", 600))
# No token yet, an expired one, or no network (right after boot or wake):
# nothing was asked of the API, so try again soon instead of after liveBadSec.
LIVE_RETRY_SEC = int(_usage.get("liveRetrySec", 20))

_launch = CFG.get("launch") or {}
AUTO_COLOR = bool(_launch.get("autoColor", True))
LAUNCH_WAIT_SEC = int(_launch.get("waitSec", 90))
SETTLE_MS = int(_launch.get("settleMs", 400))
CLAUDE_CMD = _launch.get("command") or "claude"

ACCOUNTS = []
_seen = set()
for a in CFG.get("accounts") or []:
    aid = str(a.get("id") or "")
    if not re.match(r"^[A-Za-z0-9_-]{1,32}$", aid) or aid in _seen or not a.get("configDir"):
        log("skipping account entry %r (bad or duplicate id, or no configDir)" % aid)
        continue
    _seen.add(aid)
    d = resolve_path(a["configDir"])
    is_default = d == DEFAULT_DIR
    accent = a.get("accent") if a.get("accent") in COLOR_NAMES else "default"
    ACCOUNTS.append({
        "id": aid,
        "label": a.get("label") or aid,
        "dir": d,
        "isDefault": is_default,
        # Claude Code keeps ~/.claude's state file one level up, as ~/.claude.json;
        # a CLAUDE_CONFIG_DIR account keeps it inside the dir.
        "stateFile": os.path.join(HOME, ".claude.json") if is_default else os.path.join(d, ".claude.json"),
        "keychain": a.get("keychainService") or (
            "Claude Code-credentials" if is_default
            else "Claude Code-credentials-" + hashlib.sha256(d.encode("utf-8")).hexdigest()[:8]),
        "canLaunch": a.get("launch", True) is not False,
        "args": [str(x) for x in (a.get("launchArgs") or [])],
        "workDir": resolve_path(a.get("workingDir") or "~"),
        "accent": accent,
    })

if not ACCOUNTS:
    log("No usable accounts in config.json - see config.example.json.")
    sys.exit(1)

ACC_BY_ID = {a["id"]: a for a in ACCOUNTS}


# ---------- machine: Mach host statistics ----------

class Machine:
    """CPU from tick deltas sampled once a second, memory the way Activity
    Monitor counts "Memory Used": app memory + wired + compressed."""

    HOST_CPU_LOAD_INFO = 3
    HOST_VM_INFO64 = 4

    class VMStats64(ctypes.Structure):
        _fields_ = [
            ("free_count", ctypes.c_uint32), ("active_count", ctypes.c_uint32),
            ("inactive_count", ctypes.c_uint32), ("wire_count", ctypes.c_uint32),
            ("zero_fill_count", ctypes.c_uint64), ("reactivations", ctypes.c_uint64),
            ("pageins", ctypes.c_uint64), ("pageouts", ctypes.c_uint64),
            ("faults", ctypes.c_uint64), ("cow_faults", ctypes.c_uint64),
            ("lookups", ctypes.c_uint64), ("hits", ctypes.c_uint64),
            ("purges", ctypes.c_uint64),
            ("purgeable_count", ctypes.c_uint32), ("speculative_count", ctypes.c_uint32),
            ("decompressions", ctypes.c_uint64), ("compressions", ctypes.c_uint64),
            ("swapins", ctypes.c_uint64), ("swapouts", ctypes.c_uint64),
            ("compressor_page_count", ctypes.c_uint32), ("throttled_count", ctypes.c_uint32),
            ("external_page_count", ctypes.c_uint32), ("internal_page_count", ctypes.c_uint32),
            ("total_uncompressed_pages_in_compressor", ctypes.c_uint64),
        ]

    def __init__(self):
        self.lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        self.lib.mach_host_self.restype = ctypes.c_uint32
        self.host = self.lib.mach_host_self()      # one port for the whole run
        self.page = os.sysconf("SC_PAGE_SIZE")
        self.total = self._sysctl_u64("hw.memsize")
        self.threads = os.cpu_count() or 0
        self.cpu_name = self._sysctl_str("machdep.cpu.brand_string") or "Apple Silicon"
        self.host_name = socket.gethostname().split(".")[0]
        self.boot = self._boot_time()
        self.cpu_percent = 0.0
        self._last_ticks = None
        self.sample()

    def _sysctl_u64(self, name):
        val = ctypes.c_uint64(0)
        size = ctypes.c_size_t(ctypes.sizeof(val))
        self.lib.sysctlbyname(name.encode(), ctypes.byref(val), ctypes.byref(size), None, 0)
        return val.value

    def _sysctl_str(self, name):
        size = ctypes.c_size_t(0)
        if self.lib.sysctlbyname(name.encode(), None, ctypes.byref(size), None, 0) != 0:
            return None
        buf = ctypes.create_string_buffer(size.value)
        self.lib.sysctlbyname(name.encode(), buf, ctypes.byref(size), None, 0)
        return buf.value.decode(errors="replace").strip()

    def _boot_time(self):
        tv = (ctypes.c_long * 2)()
        size = ctypes.c_size_t(ctypes.sizeof(tv))
        if self.lib.sysctlbyname(b"kern.boottime", tv, ctypes.byref(size), None, 0) == 0:
            return tv[0]
        return time.time()

    def _cpu_ticks(self):
        ticks = (ctypes.c_uint32 * 4)()             # user, system, idle, nice
        count = ctypes.c_uint32(4)
        self.lib.host_statistics(self.host, self.HOST_CPU_LOAD_INFO, ticks, ctypes.byref(count))
        return list(ticks)

    def sample(self):
        t = self._cpu_ticks()
        if self._last_ticks:
            d = [max(0, t[i] - self._last_ticks[i]) for i in range(4)]
            total = sum(d)
            if total:
                self.cpu_percent = round(100.0 * (total - d[2]) / total, 1)
        self._last_ticks = t

    def memory(self):
        vm = self.VMStats64()
        count = ctypes.c_uint32(ctypes.sizeof(vm) // 4)
        self.lib.host_statistics64(self.host, self.HOST_VM_INFO64, ctypes.byref(vm), ctypes.byref(count))
        used_pages = (vm.internal_page_count - vm.purgeable_count
                      + vm.wire_count + vm.compressor_page_count)
        used = used_pages * self.page
        gb = 1024.0 ** 3
        return {
            "percent": round(100.0 * used / self.total, 1) if self.total else 0,
            "usedGB": round(used / gb, 1),
            "totalGB": round(self.total / gb, 1),
        }


MACHINE = Machine()


def machine_loop():
    while True:
        time.sleep(1)
        try:
            MACHINE.sample()
        except Exception as e:  # never let the sampler die
            log("cpu sample failed: %s" % e)


# ---------- OAuth token ----------

def read_token(acc):
    """The account's bearer token, or (None, reason). Never log the value."""
    path = os.path.join(acc["dir"], ".credentials.json")
    raw = None
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                raw = f.read()
        except OSError:
            raw = None
    if raw is None:
        try:
            r = subprocess.run(["/usr/bin/security", "find-generic-password",
                                "-s", acc["keychain"], "-w"],
                               capture_output=True, text=True, timeout=8)
        except Exception as e:
            return None, "keychain read failed: %s" % e.__class__.__name__
        if r.returncode != 0:
            return None, "no Keychain item '%s' - log in from this account's window" % acc["keychain"]
        raw = r.stdout.strip()
    try:
        cred = json.loads(raw)
    except ValueError:
        return None, "credentials are not JSON"
    for node in (cred.get("claudeAiOauth"), cred.get("oauth"), cred):
        if not isinstance(node, dict):
            continue
        tok = node.get("accessToken") or node.get("access_token")
        if isinstance(tok, str) and len(tok) > 20:
            exp = node.get("expiresAt")
            if isinstance(exp, (int, float)) and exp < now_ms():
                return None, "token expired - open this account's Claude once to refresh it"
            return tok, None
    return None, "no access token in credentials"


HEADER_SETS = [
    {"anthropic-beta": "oauth-2025-04-20"},
    {"anthropic-beta": "oauth-2025-04-20", "anthropic-version": "2023-06-01"},
    {},
]
_hdr_style = {}


def poll_live(acc):
    st = {"atMs": now_ms(), "ok": False, "util": None, "status": None,
          "err": None, "keys": None, "hasToken": False}
    token, why = read_token(acc)
    if not token:
        st["err"] = why
        return st
    st["hasToken"] = True
    order = [_hdr_style[acc["id"]]] if acc["id"] in _hdr_style else [0, 1, 2]
    for i in order:
        headers = {"Authorization": "Bearer " + token, "Accept": "application/json",
                   "User-Agent": "claude-cli/2.1.250 (external, cli)"}
        headers.update(HEADER_SETS[i])
        try:
            req = urllib.request.Request(USAGE_URL, headers=headers)
            with urllib.request.urlopen(req, timeout=12) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            st["status"] = 200
            st["keys"] = list(body.keys())
            _hdr_style[acc["id"]] = i
            util = body if "five_hour" in body else body.get("utilization")
            if util:
                st["ok"], st["util"] = True, util
            else:
                st["err"] = "unexpected response shape"
            return st
        except urllib.error.HTTPError as e:
            st["status"], st["err"] = e.code, "HTTP %d" % e.code
        except Exception as e:
            st["err"] = "%s: %s" % (e.__class__.__name__, e)
    return st


_live = {}
_live_lock = threading.Lock()
_refresh = threading.Event()


def load_saved_usage():
    try:
        with open(SAVED_USAGE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


_saved = load_saved_usage()


def save_usage(aid, st):
    util = {k: st["util"][k] for k in ("five_hour", "seven_day") if st["util"].get(k)}
    with _live_lock:
        _saved[aid] = {"atMs": st["atMs"], "util": util}
        snapshot = json.dumps(_saved)
    try:
        tmp = SAVED_USAGE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(snapshot)
        os.replace(tmp, SAVED_USAGE_PATH)
    except OSError as e:
        log("could not save usage: %s" % e)


def retry_ttl(st):
    if st["ok"]:
        return LIVE_OK_SEC
    # An HTTP answer (401, 429...) means the API was reached - back off.
    return LIVE_BAD_SEC if st["status"] else LIVE_RETRY_SEC


def usage_loop():
    """Polls every account on its own TTL, so /api/stats never waits on the network."""
    while True:
        for acc in ACCOUNTS:
            if USAGE_SOURCE == "cache":
                with _live_lock:
                    _live[acc["id"]] = {"atMs": now_ms(), "ok": False, "util": None, "status": None,
                                        "err": "live polling off (usage.source = cache)",
                                        "keys": None, "hasToken": False}
                continue
            with _live_lock:
                hit = _live.get(acc["id"])
            if hit:
                ttl = retry_ttl(hit)
                if now_ms() - hit["atMs"] < ttl * 1000:
                    continue
            fresh = poll_live(acc)
            with _live_lock:
                _live[acc["id"]] = fresh
            if fresh["ok"]:
                save_usage(acc["id"], fresh)
        _refresh.wait(5)
        _refresh.clear()


# ---------- sunset, for the original panel's auto theme ----------

_sun = {"day": None, "ok": False, "sunriseMs": None, "sunsetMs": None, "err": None}


def sun_times():
    today = time.strftime("%Y-%m-%d")
    if not LOCATION:
        return {"day": today, "ok": False, "sunriseMs": None, "sunsetMs": None,
                "err": "no location configured"}
    if _sun["day"] == today and _sun["ok"]:
        return _sun
    if _sun["day"] == today and _sun.get("tried", 0) > now_ms() - 600000:
        return _sun
    _sun.update({"day": today, "ok": False, "err": None, "tried": now_ms()})

    def fetch():
        try:
            url = "https://api.sunrise-sunset.org/json?lat=%s&lng=%s&formatted=0&date=%s" % (
                float(LOCATION["lat"]), float(LOCATION["lng"]), today)
            with urllib.request.urlopen(url, timeout=12) as r:
                body = json.loads(r.read().decode("utf-8"))
            from datetime import datetime
            res = body["results"]
            _sun["sunriseMs"] = int(datetime.fromisoformat(res["sunrise"]).timestamp() * 1000)
            _sun["sunsetMs"] = int(datetime.fromisoformat(res["sunset"]).timestamp() * 1000)
            _sun["ok"] = True
        except Exception as e:
            _sun["err"] = str(e)

    threading.Thread(target=fetch, daemon=True).start()
    return _sun


# ---------- sessions ----------

def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def session_state(acc):
    res = {"running": 0, "busy": False, "status": "off", "pids": [], "windows": []}
    sdir = os.path.join(acc["dir"], "sessions")
    try:
        names = os.listdir(sdir)
    except OSError:
        return res
    cutoff = now_ms() - 12 * 3600 * 1000
    for n in names:
        if not n.endswith(".json"):
            continue
        try:
            with open(os.path.join(sdir, n), encoding="utf-8") as f:
                s = json.load(f)
        except (OSError, ValueError):
            continue
        pid = s.get("pid")
        if not isinstance(pid, int) or not pid_alive(pid):
            continue
        upd = s.get("updatedAt")
        if isinstance(upd, (int, float)) and upd < cutoff:
            continue
        res["running"] += 1
        res["pids"].append(pid)
        if s.get("status") == "busy":
            res["busy"] = True
        res["windows"].append({
            # Claude Code writes busy / shell (running a command) / idle / waiting
            # (blocked on the user: a permission prompt or a question; see waitingFor).
            "pid": pid,
            "status": {"busy": "busy", "shell": "busy", "waiting": "waiting"}.get(s.get("status"), "idle"),
            "waitingFor": s.get("waitingFor") or "" if s.get("status") == "waiting" else "",
            "name": s.get("name") or "", "cwd": s.get("cwd") or "",
            "startedAt": s.get("startedAt") or 0,
        })
    res["windows"].sort(key=lambda w: w["startedAt"])
    res["status"] = "busy" if res["busy"] else ("idle" if res["running"] else "off")
    return res


# ---------- colours ----------
# The colour picked for an account is a standing preference: the card wears it
# whether or not a window is open, every window launched later is painted with
# it, and it is sent as /color to the windows that are open when it is picked.
# colors.json holds the picks; an account never picked falls back to the
# accent in config.json.

_colors_lock = threading.Lock()


def get_colors():
    m = {a["id"]: a["accent"] for a in ACCOUNTS}
    try:
        with open(COLORS_PATH, encoding="utf-8") as f:
            saved = json.load(f)
        for k, v in saved.items():
            if k in m and v in COLOR_NAMES:
                m[k] = v
    except (OSError, ValueError):
        pass
    return m


def write_colors(m):
    with open(COLORS_PATH, "w", encoding="utf-8") as f:
        json.dump({a["id"]: m[a["id"]] for a in ACCOUNTS}, f, indent=2)


def set_color(aid, name):
    with _colors_lock:
        m = get_colors()
        m[aid] = name
        write_colors(m)


# ---------- Terminal / iTerm2 ----------
# Windows are opened in iTerm2 when it is installed (launch.terminal "auto" or
# "iterm"), in Terminal otherwise; /color is typed into whichever of the two
# holds the session's tty.

ITERM_ID = "com.googlecode.iterm2"
HAS_ITERM = any(os.path.isdir(p) for p in ("/Applications/iTerm.app", os.path.join(HOME, "Applications/iTerm.app")))
TERMINAL_PREF = (_launch.get("terminal") or "auto").lower()
USE_ITERM = HAS_ITERM and TERMINAL_PREF in ("auto", "iterm", "iterm2")

def tty_of(pid):
    try:
        r = subprocess.run(["/bin/ps", "-o", "tty=", "-p", str(pid)],
                           capture_output=True, text=True, timeout=3)
    except Exception:
        return None
    t = r.stdout.strip()
    if not t or t.startswith("?"):
        return None
    return t if t.startswith("/dev/") else "/dev/" + t


_TYPE_TERMINAL = r'''
  if application "Terminal" is running then
    tell application "Terminal"
      repeat with w in windows
        repeat with t in tabs of w
          if targets contains (tty of t) then
            do script theText in t
            set n to n + 1
          end if
        end repeat
      end repeat
    end tell
  end if
'''

_TYPE_ITERM = r'''
  if application id "com.googlecode.iterm2" is running then
    tell application id "com.googlecode.iterm2"
      repeat with w in windows
        repeat with t in tabs of w
          repeat with s in sessions of t
            if targets contains (tty of s) then
              tell s to write text theText
              set n to n + 1
            end if
          end repeat
        end repeat
      end repeat
    end tell
  end if
'''

# The iTerm2 block only compiles where iTerm2 is installed, so it is left out
# of the script everywhere else.
TYPE_INTO_TTYS = ("on run argv\n  set theText to item 1 of argv\n  set targets to rest of argv\n"
                  "  set n to 0\n" + _TYPE_TERMINAL + (_TYPE_ITERM if HAS_ITERM else "") +
                  "  return n\nend run\n")


def type_into_ttys(text, ttys):
    """Types text + Return into the Terminal tabs / iTerm2 sessions on these ttys."""
    if not ttys:
        return 0
    try:
        r = subprocess.run(["/usr/bin/osascript", "-e", TYPE_INTO_TTYS, text] + list(ttys),
                           capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            log("typing into %s failed: %s" % (", ".join(ttys), r.stderr.strip()))
            return 0
        return int(r.stdout.strip() or 0)
    except Exception as e:
        log("typing into %s failed: %s" % (", ".join(ttys), e))
        return 0


def send_color(acc, name, only_pid=0):
    ttys = []
    for pid in session_state(acc)["pids"]:
        if only_pid and pid != only_pid:
            continue
        t = tty_of(pid)
        if t:
            ttys.append(t)
    return type_into_ttys("/color " + name, ttys)


OPEN_IN_TERMINAL = r'''
on run argv
  set cmd to item 1 of argv
  set winTitle to item 2 of argv
  set wasRunning to application "Terminal" is running
  tell application "Terminal"
    set t to do script cmd
    set myTty to tty of t
    set custom title of t to winTitle
    set title displays custom title of t to true
    activate
    if wasRunning then return myTty
    return myTty & " cold"
  end tell
end run
'''

# A cold Terminal also opens its own startup window, and right after boot it
# can land a few seconds after ours. Idle one-tab windows other than ours go.
CLOSE_EXTRA_TERMINAL = r'''
on run argv
  set myTty to item 1 of argv
  tell application "Terminal"
    repeat with w in windows
      try
        set wt to selected tab of w
        if tty of wt is not myTty and not (busy of wt) and (count of tabs of w) is 1 then close w
      end try
    end repeat
  end tell
end run
'''


def close_extra_terminal(tty):
    for _ in range(12):
        time.sleep(0.5)
        try:
            subprocess.run(["/usr/bin/osascript", "-e", CLOSE_EXTRA_TERMINAL, tty],
                           capture_output=True, text=True, timeout=10)
        except Exception:
            pass


OPEN_IN_ITERM = r'''
on run argv
  set cmd to item 1 of argv
  set winTitle to item 2 of argv
  tell application id "com.googlecode.iterm2"
    activate
    set w to (create window with default profile)
    tell current session of w
      set name to winTitle
      write text cmd
      return tty
    end tell
  end tell
end run
'''


def shell_command(acc):
    parts = ["cd", shlex.quote(acc["workDir"] if os.path.isdir(acc["workDir"] or "") else HOME), "&&"]
    if acc["isDefault"]:
        # Setting CLAUDE_CONFIG_DIR even to ~/.claude would rename the Keychain
        # item Claude looks for, and log the default account out.
        parts += ["unset", "CLAUDE_CONFIG_DIR;"]
    else:
        parts += ["export", "CLAUDE_CONFIG_DIR=" + shlex.quote(acc["dir"]) + ";"]
    parts += [CLAUDE_CMD] + [shlex.quote(a) for a in acc["args"]]
    return "clear; " + " ".join(parts)


def launch(acc):
    os.makedirs(acc["dir"], exist_ok=True)
    cmd = shell_command(acc)
    title = "Claude · " + acc["label"]
    known = set(session_state(acc)["pids"])
    try:
        r = subprocess.run(["/usr/bin/osascript", "-e", OPEN_IN_ITERM if USE_ITERM else OPEN_IN_TERMINAL, cmd, title],
                           capture_output=True, text=True, timeout=20)
        tty = r.stdout.strip() if r.returncode == 0 else None
        if tty and tty.endswith(" cold"):
            tty = tty[:-5]
            threading.Thread(target=close_extra_terminal, args=(tty,), daemon=True).start()
        err = r.stderr.strip() if r.returncode != 0 else None
    except Exception as e:
        tty, err = None, str(e)

    if not tty:
        # Automation permission refused or Terminal scripting failed: a .command
        # file opens in a new Terminal window with no permission at all. The
        # window just goes unpainted.
        log("osascript launch failed (%s) - falling back to a .command file" % err)
        fd, path = tempfile.mkstemp(prefix="claude-%s-" % acc["id"], suffix=".command")
        with os.fdopen(fd, "w") as f:
            f.write("#!/bin/zsh -l\nprintf '\\e]0;%s\\a'\nrm -f %s\n%s\n"
                    % (title, shlex.quote(path), cmd))
        os.chmod(path, 0o700)
        subprocess.Popen(["/usr/bin/open", "-a", "Terminal", path])
        return {"ok": True, "via": "command-file", "painted": False}

    accent = get_colors()[acc["id"]]
    threading.Thread(target=after_launch, args=(acc, tty, known, accent), daemon=True).start()
    return {"ok": True, "via": "terminal", "tty": tty, "accent": accent}


def after_launch(acc, tty, known, accent):
    if AUTO_COLOR and accent != "default":
        paint_when_ready(acc, tty, known, accent)


def paint_when_ready(acc, tty, known, accent):
    """The session file shows up once Claude is ready for input (after the
    folder-trust question, if the user had to answer it) - only then is /color
    typed, into the tab it opened."""
    deadline = time.time() + LAUNCH_WAIT_SEC
    while time.time() < deadline:
        for pid in session_state(acc)["pids"]:
            if pid in known:
                continue
            known.add(pid)
            if tty_of(pid) == tty:
                time.sleep(SETTLE_MS / 1000.0)
                if type_into_ttys("/color " + accent, [tty]):
                    set_color(acc["id"], accent)
                return
        time.sleep(0.3)


# ---------- stats ----------

_state_cache = {}


def read_state_file(acc):
    path = acc["stateFile"]
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    hit = _state_cache.get(acc["id"])
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    _state_cache[acc["id"]] = (mtime, data)
    return data


def account_usage(acc, colors):
    sess = session_state(acc)

    res = {"id": acc["id"], "label": acc["label"], "colorName": colors[acc["id"]],
           "accent": acc["accent"], "canLaunch": acc["canLaunch"],
           "email": None, "plan": None, "found": False,
           "source": "none", "fetchedAtMs": None, "fiveHour": None, "sevenDay": None,
           "session": sess, "error": None}

    data = read_state_file(acc)
    if data:
        res["found"] = True
        oa = data.get("oauthAccount") or {}
        res["email"] = oa.get("emailAddress")
        res["plan"] = oa.get("organizationType")

    with _live_lock:
        live = _live.get(acc["id"])
    util = None
    if live and live["ok"] and live["util"]:
        res["source"], res["fetchedAtMs"], util = "api", live["atMs"], live["util"]
    else:
        res["error"] = live["err"] if live else None
        with _live_lock:
            saved = _saved.get(acc["id"])
        if USAGE_SOURCE == "auto" and saved and saved.get("util"):
            res["source"], res["fetchedAtMs"], util = "cache", saved.get("atMs"), saved["util"]
        elif USAGE_SOURCE != "api" and data and data.get("cachedUsageUtilization"):
            cu = data["cachedUsageUtilization"]
            res["source"], res["fetchedAtMs"], util = "cache", cu.get("fetchedAtMs"), cu.get("utilization")
    if util:
        for src, dst in (("five_hour", "fiveHour"), ("seven_day", "sevenDay")):
            node = util.get(src)
            if node:
                res[dst] = {"percent": node.get("utilization"), "resetsAt": node.get("resets_at")}
    return res


def stats():
    colors = get_colors()
    return {
        "nowMs": now_ms(),
        "cpu": {"percent": MACHINE.cpu_percent, "name": MACHINE.cpu_name,
                "cores": MACHINE.threads, "threads": MACHINE.threads},
        "ram": MACHINE.memory(),
        "host": {"name": MACHINE.host_name, "uptimeSec": int(time.time() - MACHINE.boot),
                 "processes": None},
        "sun": sun_times(),
        "accounts": [account_usage(a, colors) for a in ACCOUNTS],
    }


def windows_feed():
    """Cheap feed of every open Claude Code window of this Mac user, one entry
    per window. Other users' widgets (User Sessions) poll it over loopback,
    so it carries the uid to prove whose server answered."""
    out = []
    for a in ACCOUNTS:
        for w in session_state(a)["windows"]:
            out.append(dict(w, account=a["id"]))
    out.sort(key=lambda w: w["startedAt"])
    return {"uid": os.getuid(), "nowMs": now_ms(), "windows": out}


def debug():
    rows = []
    for a in ACCOUNTS:
        with _live_lock:
            l = _live.get(a["id"])
        rows.append({
            "id": a["id"], "configDir": a["dir"], "dirExists": os.path.isdir(a["dir"]),
            "keychainService": a["keychain"], "stateFile": a["stateFile"],
            "hasToken": l["hasToken"] if l else None, "ok": l["ok"] if l else None,
            "status": l["status"] if l else None, "error": l["err"] if l else None,
            "keys": l["keys"] if l else None, "headerSet": _hdr_style.get(a["id"]),
            "polledAt": l["atMs"] if l else None,
            "launchCommand": shell_command(a),
        })
    return {"source": USAGE_SOURCE, "accounts": rows}


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    server_version = "RainbowClaude/1.0"

    def log_message(self, fmt, *args):
        pass

    def send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def json(self, obj, code=200):
        self.send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                  "application/json; charset=utf-8")

    def file(self, paths):
        for p in paths:
            if os.path.exists(p):
                with open(p, "rb") as f:
                    return self.send(200, f.read(), "text/html; charset=utf-8")
        self.send(404, b"not found", "text/plain; charset=utf-8")

    def do_GET(self):
        self.route()

    def do_POST(self):
        self.route()

    def route(self):
        u = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        p = u.path
        try:
            if p in ("/", "/widget", "/widget.html"):
                return self.file([WIDGET_PATH])
            if p in ("/panel", "/index.html"):
                return self.file(PANEL_PATHS)
            if p == "/api/config":
                return self.json(UI)
            if p == "/api/stats":
                return self.json(stats())
            if p == "/api/windows":
                return self.json(windows_feed())
            if p == "/api/debug":
                return self.json(debug())
            if p == "/api/refresh":
                with _live_lock:
                    _live.clear()
                _refresh.set()
                return self.json({"ok": True})
            if p == "/api/color":
                acc = ACC_BY_ID.get(q.get("id", ""))
                name = q.get("name", "")
                if not acc:
                    return self.json({"ok": False, "error": "unknown id"}, 400)
                if name not in COLOR_NAMES:
                    return self.json({"ok": False, "error": "unknown color"}, 400)
                only = int(q["pid"]) if q.get("pid", "").isdigit() else 0
                set_color(acc["id"], name)
                sent = send_color(acc, name, only)
                return self.json({"ok": True, "id": acc["id"], "name": name, "windows": sent})
            if p == "/api/launch":
                acc = ACC_BY_ID.get(q.get("id", ""))
                if not acc:
                    return self.json({"ok": False, "error": "unknown id"}, 400)
                if self.command != "POST":
                    return self.json({"ok": False, "error": "POST only"}, 405)
                return self.json(launch(acc))
            self.send(404, b"404", "text/plain; charset=utf-8")
        except Exception as e:
            log("error on %s: %s" % (p, e))
            try:
                self.json({"ok": False, "error": str(e)}, 500)
            except Exception:
                pass


def main():
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError as e:
        # Already running is the common case (login item + a manual start).
        try:
            urllib.request.urlopen("http://127.0.0.1:%d/api/config" % PORT, timeout=3)
            log("%s is already running at http://127.0.0.1:%d" % (TITLE, PORT))
            if OPEN_BROWSER:
                subprocess.Popen(["/usr/bin/open", "http://127.0.0.1:%d/panel" % PORT])
            return
        except Exception:
            log("Could not listen on 127.0.0.1:%d - %s" % (PORT, e))
            sys.exit(1)

    threading.Thread(target=machine_loop, daemon=True).start()
    threading.Thread(target=usage_loop, daemon=True).start()
    log("%s running at http://127.0.0.1:%d  (accounts: %s)"
        % (TITLE, PORT, ", ".join(a["id"] for a in ACCOUNTS)))
    if OPEN_BROWSER:
        subprocess.Popen(["/usr/bin/open", "http://127.0.0.1:%d/panel" % PORT])
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
