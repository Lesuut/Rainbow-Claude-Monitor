#!/bin/zsh
# Removes Rainbow Flow. Keeps ~/.rainbow-flow (contexts, backups, results)
# unless --all is given. The permission rules in the accounts' settings.json stay.
set -uo pipefail
for label in com.rainbowflow.server com.rainbowflow.window; do
  launchctl bootout "gui/$UID/$label" 2>/dev/null
  rm -f "$HOME/Library/LaunchAgents/$label.plist"
done
rm -rf "$HOME/Applications/Rainbow Flow.app"
[[ -L "$HOME/.local/bin/rr" ]] && rm -f "$HOME/.local/bin/rr"
rm -f "${0:A:h}/data-$USER"
if [[ ${1:-} == --all ]]; then
  rm -rf "$HOME/.rainbow-flow"
  print "removed, including ~/.rainbow-flow"
else
  print "removed; contexts kept in ~/.rainbow-flow (use --all to delete them)"
fi
