#!/bin/zsh
# Claude Code Stop hook: plays the finish chime when a turn ends.
# Registered in every account's settings.json by install.sh.
#
# The volume is fixed at 10%. A file named custom.wav / custom.mp3 /
# custom.aiff / custom.m4a next to this script replaces the built-in done.wav.

DIR=${0:A:h}
cat >/dev/null                      # the hook's JSON on stdin is not needed

vol=0.1

clip="$DIR/done.wav"
for c in "$DIR"/custom.{wav,mp3,aiff,m4a}(N); do clip=$c; break; done
[[ -f "$clip" ]] || exit 0

# Detached, so Claude never waits on the sound.
nohup /usr/bin/afplay -v "$vol" "$clip" >/dev/null 2>&1 &!
exit 0
