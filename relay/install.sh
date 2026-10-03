#!/bin/zsh
# Installs Rainbow Relay for the current Mac user:
#   1. copies the server, page, rr command and protocol files to ~/.rainbow-relay
#      (launchd agents cannot read ~/Desktop without a privacy prompt)
#   2. builds the control window into ~/Applications/Rainbow Relay.app
#   3. registers LaunchAgents so the server and the window start at login
#   4. links `rr` into ~/.local/bin
#   5. lets every Claude account (from Rainbow Claude's config) run `rr` and
#      read/write ~/.rainbow-relay without asking each time
#
# Needs Rainbow Claude (widgets/Rainbow-Claude-Monitor/mac) installed: the
# account list and the limits come from it.
#
# Safe to run again: it replaces the code and keeps state, backups and results.
set -euo pipefail

HERE=${0:A:h}
DATA="$HOME/.rainbow-relay"
APP="$HOME/Applications/Rainbow Relay.app"
AGENTS="$HOME/Library/LaunchAgents"
LOGS="$HOME/Library/Logs/RainbowRelay"
SERVER_LABEL="com.rainbowrelay.server"
WINDOW_LABEL="com.rainbowrelay.window"
PORT=$(( 8790 + (UID > 501 ? UID - 501 : 0) ))

step() { print -P "%F{cyan}==>%f $1"; }

step "Copying files to $DATA"
mkdir -p "$DATA"/{app,protocol,transfer,backups,tasks,results} "$LOGS" "$AGENTS" "$HOME/Applications" "$HOME/.local/bin"
cp "$HERE/relay.py" "$HERE/relay.html" "$HERE/rr" "$DATA/app/"
cp "$HERE"/protocol/*.md "$DATA/protocol/"
chmod +x "$DATA/app/rr" "$DATA/app/relay.py"
ln -sf "$DATA/app/rr" "$HOME/.local/bin/rr"
print "    rr -> $HOME/.local/bin/rr"

step "Building the window app"
mkdir -p "$APP/Contents/MacOS"
/usr/bin/swiftc -O -swift-version 5 -target "$(uname -m)-apple-macosx14.0" \
  "$HERE"/window/*.swift -o "$APP/Contents/MacOS/RainbowRelay"
cat > "$APP/Contents/Info.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleIdentifier</key><string>com.rainbowrelay.window</string>
  <key>CFBundleName</key><string>Rainbow Relay</string>
  <key>CFBundleDisplayName</key><string>Rainbow Relay</string>
  <key>CFBundleExecutable</key><string>RainbowRelay</string>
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
"$HERE/sign.sh" "$APP"

step "Registering login items (LaunchAgents)"
cat > "$AGENTS/$SERVER_LABEL.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$SERVER_LABEL</string>
  <key>ProgramArguments</key>
  <array><string>/usr/bin/python3</string><string>$DATA/app/relay.py</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>ProcessType</key><string>Interactive</string>
  <key>StandardOutPath</key><string>$LOGS/server.log</string>
  <key>StandardErrorPath</key><string>$LOGS/server.log</string>
</dict>
</plist>
EOF
cat > "$AGENTS/$WINDOW_LABEL.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$WINDOW_LABEL</string>
  <key>ProgramArguments</key>
  <array><string>$APP/Contents/MacOS/RainbowRelay</string><string>http://127.0.0.1:$PORT/</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>ProcessType</key><string>Interactive</string>
  <key>StandardErrorPath</key><string>$LOGS/window.log</string>
</dict>
</plist>
EOF
for label in $SERVER_LABEL $WINDOW_LABEL; do
  launchctl bootout "gui/$UID/$label" 2>/dev/null || true
done
pkill -f "rainbow-relay/relay.py" 2>/dev/null || true
pkill -f "$DATA/app/relay.py" 2>/dev/null || true
sleep 0.5
if launchctl print "gui/$UID" >/dev/null 2>&1; then
  launchctl bootstrap "gui/$UID" "$AGENTS/$SERVER_LABEL.plist" || print "    server starts at next login"
  launchctl bootstrap "gui/$UID" "$AGENTS/$WINDOW_LABEL.plist" || print "    window starts at next login"
else
  print "    not logged in: starts at next login"
fi

step "Allowing rr and ~/.rainbow-relay in every Claude account"
/usr/bin/python3 - <<'EOF'
import json, os
home = os.path.expanduser("~")
cfg_path = os.path.join(home, "Library/Application Support/RainbowClaude/config.json")
try:
    accounts = json.load(open(cfg_path, encoding="utf-8")).get("accounts", [])
except (OSError, ValueError):
    accounts = [{"configDir": "~/.claude"}]
rules = ["Bash(rr:*)", "Read(~/.rainbow-relay/**)", "Write(~/.rainbow-relay/**)", "Edit(~/.rainbow-relay/**)"]
for a in accounts:
    d = os.path.normpath(os.path.join(home, os.path.expanduser(a["configDir"])))
    path = os.path.join(d, "settings.json")
    settings = {}
    if os.path.exists(path):
        try:
            settings = json.load(open(path, encoding="utf-8"))
        except ValueError:
            print("    skipped %s: not valid JSON" % path)
            continue
    allow = settings.setdefault("permissions", {}).setdefault("allow", [])
    added = [r for r in rules if r not in allow]
    allow.extend(added)
    if added:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2, ensure_ascii=False)
            f.write("\n")
    print("    %s: %s" % (path, "added %d rules" % len(added) if added else "already there"))
EOF

# A link next to the tool, so the contexts are one click away in Finder.
ln -sfn "$DATA" "$HERE/data-$USER" 2>/dev/null || true

step "Done"
print "    window:  ~/Applications/Rainbow Relay.app (starts at login; menu under the ⇄ icon in the menu bar)"
print "    data:    $DATA  (transfer/, backups/, tasks/, results/)"
print "    command: rr --help"
print "    logs:    $LOGS"
