#!/bin/zsh
# Removes what install.sh put in place. Keeps
# ~/Library/Application Support/RainbowClaude/config.json unless --all is given.
set -uo pipefail

DATA="$HOME/Library/Application Support/RainbowClaude"
for label in com.rainbowclaude.server com.rainbowclaude.widget; do
  launchctl bootout "gui/$UID/$label" 2>/dev/null
  rm -f "$HOME/Library/LaunchAgents/$label.plist"
done
rm -rf "$HOME/Applications/Rainbow Claude.app" "$HOME/Applications/Rainbow Claude Panel.app"
if [[ "${1:-}" == "--all" ]]; then
  rm -rf "$DATA" "$HOME/Library/Logs/RainbowClaude"
else
  find "$DATA" -mindepth 1 ! -name config.json -delete 2>/dev/null
fi

/usr/bin/python3 - "$HOME/.zshrc" <<'EOF'
import os, sys
rc = sys.argv[1]
if os.path.exists(rc):
    t = open(rc, encoding="utf-8").read()
    s, e = t.find("# >>> rainbow-claude >>>"), t.find("# <<< rainbow-claude <<<")
    if s != -1 and e != -1:
        e = t.find("\n", e)
        t = t[:s].rstrip("\n") + "\n" + (t[e + 1:] if e != -1 else "")
        open(rc, "w", encoding="utf-8").write(t)
EOF
print "Rainbow Claude removed."
