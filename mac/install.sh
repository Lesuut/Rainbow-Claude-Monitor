#!/bin/zsh
# Installs Rainbow Claude on macOS:
#   1. copies the server and pages to ~/Library/Application Support/RainbowClaude
#      (launchd agents cannot read ~/Desktop or ~/Documents without a privacy
#      prompt, so nothing runs from the repository itself)
#   2. widget mode: builds the glass widget into ~/Applications/Rainbow Claude.app
#      browser mode: builds ~/Applications/Rainbow Claude Panel.app, which opens
#      the full panel in the default browser, like the Windows version
#   3. registers LaunchAgents so the server (and the widget) start at login
#   4. adds claude-<id> aliases to ~/.zshrc, one per account
#
# Usage: ./install.sh [--widget | --browser | --both]
# Without a flag it keeps the mode of the last install (the widget the first time).
#
# Safe to run again after pulling changes: it replaces the code and keeps your
# config.json.
set -euo pipefail

HERE=${0:A:h}
REPO=${HERE:h}
DATA="$HOME/Library/Application Support/RainbowClaude"
APP="$HOME/Applications/Rainbow Claude.app"
PANEL_APP="$HOME/Applications/Rainbow Claude Panel.app"
AGENTS="$HOME/Library/LaunchAgents"
LOGS="$HOME/Library/Logs/RainbowClaude"
SERVER_LABEL="com.rainbowclaude.server"
WIDGET_LABEL="com.rainbowclaude.widget"

step() { print -P "%F{cyan}==>%f $1"; }

MODE=""
for arg in "$@"; do
  case $arg in
    --widget)  MODE=widget ;;
    --browser) MODE=browser ;;
    --both)    MODE=both ;;
    -h|--help) print "usage: ./install.sh [--widget | --browser | --both]"; exit 0 ;;
    *) print -u2 "unknown option: $arg (try --help)"; exit 2 ;;
  esac
done
[[ -z $MODE && -f "$DATA/mode" ]] && MODE=$(<"$DATA/mode")
[[ $MODE == (widget|browser|both) ]] || MODE=widget
WANT_WIDGET=0; WANT_PANEL=0
[[ $MODE != browser ]] && WANT_WIDGET=1
[[ $MODE != widget ]] && WANT_PANEL=1
print "    mode: $MODE"

step "Copying the server to $DATA"
mkdir -p "$DATA" "$LOGS" "$AGENTS" "$HOME/Applications"
print -r -- "$MODE" > "$DATA/mode"
cp "$HERE/server.py" "$HERE/widget.html" "$HERE/config.example.json" "$HERE/done-sound.sh" "$DATA/"
chmod +x "$DATA/done-sound.sh"
[[ -f "$DATA/done.wav" ]] || /usr/bin/python3 "$HERE/make-sound.py" "$DATA/done.wav"
cp "$REPO/index.html" "$DATA/panel.html"
if [[ ! -f "$DATA/config.json" ]]; then
  /usr/bin/python3 - "$DATA" <<'EOF'
import json, sys, os
d = sys.argv[1]
def strip(n):
    if isinstance(n, dict): return {k: strip(v) for k, v in n.items() if not k.startswith("//")}
    if isinstance(n, list): return [strip(v) for v in n]
    return n
cfg = strip(json.load(open(os.path.join(d, "config.example.json"), encoding="utf-8")))
# Every Mac user runs their own server; with fast user switching several run
# at once, so each user gets their own port (the first user keeps 8777).
cfg["port"] = 8777 + max(0, os.getuid() - 501)
json.dump(cfg, open(os.path.join(d, "config.json"), "w", encoding="utf-8"), indent=2, ensure_ascii=False)
EOF
  print "    wrote config.json from config.example.json"
else
  print "    kept your config.json"
  # Older installs gave every user 8777, so the second user's server could not
  # listen. Pin the per-user port (8777 + uid - 501) in the kept config too.
  /usr/bin/python3 - "$DATA/config.json" <<'EOF'
import json, os, sys
p = sys.argv[1]
cfg = json.load(open(p, encoding="utf-8"))
want = 8777 + max(0, os.getuid() - 501)
if cfg.get("port") != want:
    cfg["port"] = want
    json.dump(cfg, open(p, "w", encoding="utf-8"), indent=2, ensure_ascii=False)
    print("    port fixed to %d" % want)
EOF
fi
PORT=$(/usr/bin/python3 -c 'import json,sys; print(int(json.load(open(sys.argv[1])).get("port") or 8777))' "$DATA/config.json")
print "    port: $PORT"

if (( WANT_WIDGET )); then
  step "Building the widget app"
  mkdir -p "$APP/Contents/MacOS"
/usr/bin/swiftc -O -swift-version 5 -target "$(uname -m)-apple-macosx14.0" \
  "$HERE/widget/main.swift" -o "$APP/Contents/MacOS/RainbowClaude"
cat > "$APP/Contents/Info.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleIdentifier</key><string>com.rainbowclaude.widget</string>
  <key>CFBundleName</key><string>Rainbow Claude</string>
  <key>CFBundleDisplayName</key><string>Rainbow Claude</string>
  <key>CFBundleExecutable</key><string>RainbowClaude</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSMinimumSystemVersion</key><string>14.0</string>
  <key>LSUIElement</key><true/>
  <key>NSAppTransportSecurity</key>
  <dict><key>NSAllowsLocalNetworking</key><true/></dict>
</dict>
</plist>
EOF
/usr/bin/codesign --force --sign - "$APP" >/dev/null 2>&1 || true
else
  step "Removing the widget app (browser mode)"
  launchctl bootout "gui/$UID/$WIDGET_LABEL" 2>/dev/null || true
  rm -f "$AGENTS/$WIDGET_LABEL.plist"
  rm -rf "$APP"
fi

if (( WANT_PANEL )); then
  step "Building the browser launcher"
  rm -rf "$PANEL_APP"
  /usr/bin/osacompile -o "$PANEL_APP" \
    -e "do shell script \"/usr/bin/open http://127.0.0.1:$PORT/panel\"" >/dev/null
  print "    $PANEL_APP (Spotlight: \"Rainbow Claude Panel\")"
else
  rm -rf "$PANEL_APP"
fi

step "Registering login items (LaunchAgents)"
cat > "$AGENTS/$SERVER_LABEL.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$SERVER_LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>$DATA/server.py</string>
    <string>--no-browser</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>ProcessType</key><string>Background</string>
  <key>StandardOutPath</key><string>$LOGS/server.log</string>
  <key>StandardErrorPath</key><string>$LOGS/server.log</string>
</dict>
</plist>
EOF
if (( WANT_WIDGET )); then
cat > "$AGENTS/$WIDGET_LABEL.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$WIDGET_LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$APP/Contents/MacOS/RainbowClaude</string>
    <string>http://127.0.0.1:$PORT/</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>ProcessType</key><string>Interactive</string>
  <key>StandardErrorPath</key><string>$LOGS/widget.log</string>
</dict>
</plist>
EOF
fi
for label in $SERVER_LABEL $WIDGET_LABEL; do
  launchctl bootout "gui/$UID/$label" 2>/dev/null || true
done
pkill -f "$DATA/server.py" 2>/dev/null || true
sleep 0.5
# A user who is not logged in has no GUI session yet; the agents then start
# at their next login.
if launchctl print "gui/$UID" >/dev/null 2>&1; then
  launchctl bootstrap "gui/$UID" "$AGENTS/$SERVER_LABEL.plist" || print "    server starts at next login"
  if (( WANT_WIDGET )); then
    launchctl bootstrap "gui/$UID" "$AGENTS/$WIDGET_LABEL.plist" || print "    widget starts at next login"
  fi
else
  print "    not logged in: starts at next login"
fi

step "Registering the finish chime (Stop hook) in every account"
/usr/bin/python3 - "$DATA/config.json" "$DATA/done-sound.sh" <<'EOF'
import json, os, sys
cfg_path, hook = sys.argv[1], sys.argv[2]
home = os.path.expanduser("~")
cfg = json.load(open(cfg_path, encoding="utf-8"))
for a in cfg.get("accounts", []):
    d = os.path.normpath(os.path.join(home, os.path.expandvars(os.path.expanduser(a["configDir"]))))
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "settings.json")
    settings = {}
    if os.path.exists(path):
        try:
            settings = json.load(open(path, encoding="utf-8"))
        except ValueError:
            print("    skipped %s: settings.json is not valid JSON" % path)
            continue
    stop = settings.setdefault("hooks", {}).setdefault("Stop", [])
    if any("done-sound.sh" in h.get("command", "") for g in stop for h in g.get("hooks", [])):
        print("    %s: already there" % path)
        continue
    stop.append({"hooks": [{"type": "command", "command": "'%s'" % hook}]})
    with open(path, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2, ensure_ascii=False)
        f.write("\n")
    print("    %s: added" % path)
EOF

step "Adding claude-<account> aliases to ~/.zshrc"
/usr/bin/python3 - "$DATA/config.json" "$HOME/.zshrc" "$PORT" <<'EOF'
import json, os, shlex, sys
cfg_path, rc, port = sys.argv[1], sys.argv[2], sys.argv[3]
home = os.path.expanduser("~")
cfg = json.load(open(cfg_path, encoding="utf-8"))
lines = ["# >>> rainbow-claude >>>",
         "# One command per Claude account, generated by Rainbow-Claude-Monitor/mac/install.sh"]
for a in cfg.get("accounts", []):
    d = os.path.normpath(os.path.join(home, os.path.expandvars(os.path.expanduser(a["configDir"]))))
    if d == os.path.join(home, ".claude"):
        cmd = "env -u CLAUDE_CONFIG_DIR claude"
    else:
        cmd = "CLAUDE_CONFIG_DIR=%s claude" % shlex.quote(d)
    lines.append("alias claude-%s=%s" % (a["id"], shlex.quote(cmd)))
lines.append("alias rainbow-claude='open http://127.0.0.1:%s/panel'" % port)
lines.append("# <<< rainbow-claude <<<")
block = "\n".join(lines) + "\n"
text = open(rc, encoding="utf-8").read() if os.path.exists(rc) else ""
start, end = text.find("# >>> rainbow-claude >>>"), text.find("# <<< rainbow-claude <<<")
if start != -1 and end != -1:
    end = text.index("\n", end) + 1 if "\n" in text[end:] else len(text)
    text = text[:start] + block + text[end:]
else:
    text = text + ("" if text.endswith("\n") or not text else "\n") + "\n" + block
open(rc, "w", encoding="utf-8").write(text)
print("    " + "\n    ".join(l for l in lines if l.startswith("alias")))
EOF

step "Done"
(( WANT_WIDGET )) && print "    widget:  sits on the desktop; drag it by the title, menu under the gauge icon in the menu bar"
print "    panel:   http://127.0.0.1:$PORT/panel  (Rainbow Claude Panel.app or \`rainbow-claude\` in a new shell)"
print "    config:  $DATA/config.json   (then: launchctl kickstart -k gui/$UID/$SERVER_LABEL)"
print "    logs:    $LOGS"
(( WANT_PANEL )) && [[ -z ${SUDO_USER:-} ]] && /usr/bin/open "http://127.0.0.1:$PORT/panel"
exit 0
