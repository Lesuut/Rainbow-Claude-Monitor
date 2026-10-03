#!/bin/zsh
# Removes Rainbow Relay. Keeps ~/.rainbow-relay (contexts, backups, results)
# unless --all is given. The permission rules in the accounts' settings.json stay.
set -uo pipefail
for label in com.rainbowrelay.server com.rainbowrelay.window; do
  launchctl bootout "gui/$UID/$label" 2>/dev/null
  rm -f "$HOME/Library/LaunchAgents/$label.plist"
done
rm -rf "$HOME/Applications/Rainbow Relay.app"
[[ -L "$HOME/.local/bin/rr" ]] && rm -f "$HOME/.local/bin/rr"
rm -f "${0:A:h}/data-$USER"
if [[ ${1:-} == --all ]]; then
  rm -rf "$HOME/.rainbow-relay"
  print "removed, including ~/.rainbow-relay"
else
  print "removed; contexts kept in ~/.rainbow-relay (use --all to delete them)"
fi
