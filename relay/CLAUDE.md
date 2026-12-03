# Rainbow Flow — project context

Read this first when asked to change Rainbow Flow. The user's own description (README.md, in Russian) covers usage;
this file covers purpose, design and the decisions behind it.

## Why it exists

The user has two personal Claude accounts (more can be added) and runs Claude Code in iTerm2 windows,
one or more per account. Rainbow Claude (`../Rainbow-Claude-Monitor/mac`) already shows each account's limits.
Rainbow Flow acts on them. It lets work continue when one account runs out, and lets several windows work as a team.

- **Relay** ("Эстафета"): one window is the main one. When its account crosses the threshold (default 90 % of the
  5-hour or 7-day window), the window is told to write its full working context to a Markdown file and stop.
  The file goes to the next account in the user's chain. If every account is spent, the engine waits for a reset,
  re-checking every `checkSec` (default 5 min), and the first account that resets gets the work.
- **Orchestrator** ("Оркестратор"): one window is the brain. It splits work and hands tasks to the other windows (workers)
  with the `rr` CLI, then collects their results. There is no limit handoff in this mode: if limits run out, work stops.

The two modes are exclusive (`state.mode` is `off` | `relay` | `orchestrator`).

## Hard requirements from the user

- Separate glass window on the desktop, independent of the Rainbow Claude widget. It moves freely and remembers its spot.
- It sits **behind everything, even under the desktop folder icons** (level = `desktopWindow + 1`).
  "Keep on top" is an opt-in menu toggle. The user rejected the window floating over apps and over icons.
- **Minimal height**: one header row with the mode switch, one 22 px line per window, one status line.
  Settings hide behind ⚙︎. The user asked for at least half the original height.
- **No task field in the window**: picking ◎ makes that window the orchestrator at once (`[RR ORCHESTRATOR]`), and the user
  gives tasks right in that Claude window. The mode was renamed from Conductor to Orchestrator at the user's request.
- **UI language: English** (window, menu bar menu, log messages).
  Prompts typed into Claude windows and `protocol/*.md` stay in Russian. The `rr` CLI output is Russian too.
- Starts at login, only for user `artem` (per-user LaunchAgents; not part of `setup-all-users.sh`).
- Handoff files land in `transfer/`. After a handoff they are moved to `backups/` as `<date>_<title-slug>.md`,
  so nothing is lost and the current one is known (`state.current`).
- The Claude desktop app must be a window too (key `app`). It is driven through Accessibility (see below).

## Architecture

```
relay.py      Python stdlib server + engine thread, 127.0.0.1:8790 (+UID-501); serves relay.html and the JSON API
relay.html    the window face (WKWebView); polls /api/state every 1.5 s; posts its height to the host
window/       claudeapp.swift — Accessibility agent for the Claude desktop app;
              main.swift — borderless NSPanel + transparent WKWebView, menu bar item (⇄); derived from the Rainbow Claude widget
rr            CLI for the brain (and the user), talks to the server over HTTP
protocol/     HANDOFF.md (handoff template), ORCHESTRATOR.md (brain rules + rr), WORKER.md (worker rules) — read by Claude
sign.sh       signs the app with the local "Rainbow Flow Local" certificate (created once), keeping Accessibility
docs/guide.html  illustrated guide for the user (Russian): screenshots of every state, numbered callouts
install.sh    copies to ~/.rainbow-flow/app, builds ~/Applications/Rainbow Flow.app, LaunchAgents
              com.rainbowflow.server / .window, links ~/.local/bin/rr, adds allow rules to every account's settings.json
```

The runtime is in `~/.rainbow-flow/` (`app/`, `protocol/`, `transfer/`, `backups/`, `tasks/`, `results/`, `state.json`,
`log.jsonl`, `port`). It is outside ~/Desktop on purpose: launchd agents cannot read Desktop without a privacy prompt,
and the path has no spaces, so permission rules stay simple.

### How it sees and drives windows

- **Accounts**: `~/Library/Application Support/RainbowClaude/config.json` (`accounts[].configDir`).
  `~/.claude` is the default account and must be launched *without* `CLAUDE_CONFIG_DIR`, otherwise it loses its Keychain login.
- **Windows**: `<configDir>/sessions/<pid>.json`, written by Claude Code itself. It holds `pid`, `sessionId`, `cwd`,
  `status` (`busy`/`idle`), `waitingFor` (set while a permission dialog or another dialog is open) and `statusUpdatedAt`.
  A session counts only while its pid is alive. Short ids: `2` = the only window of account 2; `1.1` and `1.2` = two windows of account 1.
- **Typing**: tty of the pid → AppleScript finds the iTerm2 session (or Terminal tab) with that tty.
  It sends `write text … newline no`, waits 0.35 s, then sends a bare Return. Sent together, Claude takes the Return
  as part of a paste and does not submit. Prompts are always one line, because newlines would submit early.
  Never type into a window whose `waitingFor` is set: the text could answer a permission prompt.
  Typing into a busy window is fine: Claude Code delivers it mid-turn as a queued user message (verified).
- **Reading**: the last assistant text since the last human prompt comes from `<configDir>/projects/*/<sessionId>.jsonl`.
- **Limits**: `GET http://127.0.0.1:8777/api/stats` from the Rainbow Claude server, every 10 s
  (that server polls the usage API every 2 min). `POST /api/refresh` forces a re-poll while waiting for a reset.
  A window whose `resets_at` is already past counts as 0 %.

### Relay state machine (`relay_tick`)

`working` → (account ≥ threshold) type `[RR HANDOFF]` → `asked`.
`asked` ends in one of these ways:
- the expected file has the `<!-- RR:END -->` marker → `ready`;
- the window closed, it went idle >90 s without the file, or 15 min passed → `auto_handoff()` builds the file
  from the transcript → `ready`.

`ready` → the first account in chain order after the current one that is under the threshold:
- an idle window of that account → `feed()`: move the file to `backups/`, type `[RR CONTINUE]` with its path;
  the new window becomes main → `working`;
- otherwise → `waiting`, re-checked every `checkSec`.
- Rainbow Flow never opens windows itself (user requirement, 2026-10-03): it only types into windows the user
  opened. An open window counts however long it has been idle (no `updatedAt` cutoff; the pid must still be `claude`).

A complete `*.md` dropped into `transfer/` by hand is adopted too. ⇥ (Hand off now) forces the request; ✕ cancels.

### Orchestrator (`orchestrator_tick`, `rr`)

`rr send <id|any> "text"` → `tasks/t-NNNN.md` and `[RR TASK t-NNNN]` typed into the worker.
The worker writes `results/t-NNNN.md` ending in `<!-- RR:DONE -->`. If the worker goes idle >20 s without it,
the engine writes the result from the worker's last answer. Tasks for busy workers are queued.
When results are ready and the brain is idle, the engine types `[RR RESULT] …` into the brain, unless the brain already
collected them (`rr wait` / `rr result`). `[RR ORCHESTRATOR]` starts the brain and points it at `protocol/ORCHESTRATOR.md`.

### The Claude desktop app (`window/claudeapp.swift`)

The app is Electron with fuses off (no `--inspect`, no Node), so there is no AppleScript and no debug port.
The Rainbow Flow window app (`ClaudeAppAgent`) drives it through Accessibility. A bundle can hold that permission;
python3 under launchd cannot hold it cleanly.

- Every 2 s it POSTs `/api/app/report` with `running`, `visible`, `busy`, `count`, `lastFrom`, `answer`, `title`, `trusted`.
  The reply may carry `{"command": {"id", "text"}}`. The ack comes with the next report. `app_type()` waits for it.
- It sets `AXManualAccessibility` on the app, otherwise Electron builds no tree.
  The composer is the only `AXTextArea`. Send is `AXButton` "Send message" (in a new chat: "Start task").
  Busy = a sidebar `AXButton` labelled "Running <chat title>". Messages = `AXGroup` "Message N of M";
  the heading is "You said: …" or "Claude responded: …".
- Typing: `AXSelectedText` works only when the composer already holds text. The fallback is clipboard + Cmd+A, Cmd+V
  (CGEvent to the app pid; the clipboard is restored), then AXPress on Send. `AXValue` set is ignored by ProseMirror.
- Accessibility sees only windows in the current Space. To type, the agent runs `open -b <bundle>`
  (`activate()` is ignored for background apps since macOS 14), then returns to the previous app the same way.
  The user rejected "All Desktops" for the app (the window then shows on every desktop). Reading works through a peek instead:
  while an answer is awaited (`app_awaited()`: a task sent to `app`, or Relay `asked` with the app as main) and the window
  is not visible, the report reply carries `{"peek": true}` at most every `PEEK_SEC` (20 s). The agent switches to the
  app's desktop, takes a snapshot, switches back, and POSTs it. The server keeps the last *visible* snapshot (`APP["seen"]`)
  because invisible reports carry no data.
- Done detection uses `app_answered()` on the last visible snapshot: not busy, `lastFrom == claude`, and `count >= count_before + 2`.
  The busy flag alone missed answers that finished while the window was in another Space.
- The app gets prompts inline (task body, HANDOFF template, handoff contents), because it cannot read local files.
  The handoff it writes in chat is saved by the engine to `transfer/`. It cannot be the orchestrator (no `rr`).
- `state.appAccount` = the account the app is logged into (picker in the app's row). It drives limits.
- Accessibility is tied to the code signature. `sign.sh` signs with a self-signed "Rainbow Flow Local" identity
  from the login keychain, so the grant survives rebuilds. With an ad-hoc signature it silently stops after every build.

## Message tags typed into windows

`[RR HANDOFF]`, `[RR CONTINUE]`, `[RR ORCHESTRATOR]`, `[RR TASK t-NNNN]`, `[RR RESULT]`.
The file markers are `<!-- RR:END -->` (handoff complete) and `<!-- RR:DONE -->` (task result complete).

## Testing

- Run the server straight from the repo: `python3 relay.py`. It uses `~/.rainbow-flow` for data, port 8790.
- Run the window: `open -a ~/Applications/Rainbow\ Relay.app --args http://127.0.0.1:8790/`.
- Use the user's real windows (they open extra Claude windows on purpose for tests). Typical setup: the developing
  session = brain, other windows = workers.
- `rr say 1.1 "…"` + `rr read 1.1` tests typing/reading. `curl -X POST :8790/api/handoff-now` tests a relay
  handoff without reaching 90 %.
- Claude app checked on 2026-10-03: `rr send app` → typed, answered, result collected (t-0003).
- Checked on 2026-10-03: Orchestrator end to end (2 tasks, results collected); Relay handoff 1.1 → 1.2 via the manual
  trigger. Not yet tested live: the real 90 % trigger, waiting for a reset, auto-opening a window.

## Gotchas

- `install.sh` edits `~/.claude*/settings.json` (allow rules). Claude Code's auto mode blocks Claude from running it,
  so the user runs it (`! ~/Desktop/Tools/widgets/Rainbow-Claude-Monitor/relay/install.sh`).
- python3 under launchd needs macOS Automation permission for iTerm2 (asked once).
- At `desktopWindow + 1`, Finder's desktop layer swallows every click (confirmed by the user). The window therefore rises
  to `desktopIconWindow + 1` while the pointer is over it (global/local mouse-moved monitors, `watchPointer()`)
  and sinks back when the pointer leaves.
- The native drag strip (`DragStrip`) covers only the title, 165 × 34 pt. When it spanned the whole header, it ate the
  clicks on the mode switch.
