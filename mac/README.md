# Rainbow Claude for macOS

The macOS port of the panel: a Liquid Glass desktop widget with the limits and
live state of every Claude account, CPU and memory, and one **Open** button
per account that starts Claude in its own Terminal window under its own login.
The full browser panel from Windows works here too, instead of the widget or
next to it.

![The widget on the desktop](../docs/screenshot-mac.jpg)

No Xcode, no Homebrew: the system `python3` runs the server, and the Command
Line Tools' `swiftc` builds the widget.

## Install

```sh
cd Rainbow-Claude-Monitor/mac
./install.sh            # desktop widget (the default)
./install.sh --browser  # browser panel only, like on Windows
./install.sh --both     # widget and browser panel
```

The mode is saved in `mode` next to `config.json`, so a later `./install.sh`
without a flag keeps it. Switching to `--browser` removes the widget app and
its login item.

It:

1. copies `server.py`, `widget.html` and the full panel to
   `~/Library/Application Support/RainbowClaude/`, and writes `config.json`
   there from `config.example.json` on the first run;
2. widget mode: builds `~/Applications/Rainbow Claude.app`, the widget;
   browser mode: builds `~/Applications/Rainbow Claude Panel.app`, which opens
   the panel in your default browser (Spotlight: "Rainbow Claude Panel");
3. registers the LaunchAgent `com.rainbowclaude.server`, plus
   `com.rainbowclaude.widget` in widget mode, so they start at login (System
   Settings → General → Login Items lists them under "Allow in the Background");
4. writes the finish chime `done.wav` and adds a Stop hook
   (`done-sound.sh`) to every account's `settings.json`, so a chime plays each
   time Claude finishes a turn;
5. adds one `claude-<id>` alias per account to `~/.zshrc`, and
   `rainbow-claude`, which opens the browser panel.

Run it again after a `git pull`: it replaces the code and keeps `config.json`.
`./uninstall.sh` removes everything except `config.json`; `--all` removes that too.

## Accounts

Each account is a separate `CLAUDE_CONFIG_DIR`:

| id | Label | Config dir | Terminal command |
|---|---|---|---|
| `1` | Claude 1 | `~/.claude` (the default) | `claude-1` |
| `2` | Claude 2 | `~/.claude2` | `claude-2` |

The first time an account is opened, Claude asks you to log in. Log in with that
account's email, and from then on that window, its limits and its sessions
belong to that account only.

`~/.claude` is launched **without** `CLAUDE_CONFIG_DIR`. Claude Code names its
Keychain item after the config dir: `Claude Code-credentials` for the default,
and `Claude Code-credentials-<first 8 hex of sha256(dir)>` for any other dir.
Setting the variable even to `~/.claude` would point Claude at a different item
and log it out.

To add or rename accounts, edit
`~/Library/Application Support/RainbowClaude/config.json` and restart the
server:

```sh
launchctl kickstart -k gui/$UID/com.rainbowclaude.server
```

Run `./install.sh` again to regenerate the aliases.

## Using the widget

- **Drag** it by the title row. It remembers where you left it.
- It sits at desktop level under your windows, like the system widgets. The menu
  bar icon (a gauge) has **Keep on top**, **Clear glass**, **Reload**, **Open the full panel**,
  **Back to the top-right corner** and **Quit**. The menu items are in Russian.
  Right-clicking the title row opens the same menu.
- **Open** starts `claude` in a new window titled `Claude · <label>`: iTerm2 when it is installed, Terminal otherwise (`launch.terminal` in the config).
  If Claude asks whether to trust the folder, answer it yourself. Once the
  session is up, the widget types `/color <accent>` into that window.
- **The dot** by the name picks the account's colour. The card keeps it, windows
  opened later are painted with it, and `/color` goes to every window of that
  account that is open now, in iTerm2 or Terminal.
- The card glows while Claude is working and blinks when a turn ends.
  `cache · 3h ago` means the live request failed and the numbers are the last
  good ones (kept in `usage-saved.json`, so they survive a reboot). Hover the
  note to see why. After a night off the token has expired; the bars show the
  saved numbers until Claude refreshes the token on its first request, and the
  server checks again every 20 s.
- The chime plays at a fixed 10% volume; there is no slider. To use your own
  sound, put `custom.wav` (or `.mp3`, `.aiff`, `.m4a`) into
  `~/Library/Application Support/RainbowClaude/`.
- By default the pane matches the system desktop widgets: the wallpaper shows through a faint white fill, with a thin lit rim along the edge and no shadow. Text is white in light and dark mode. Turning off **Clear glass** in the menu puts the system's regular, frostier Liquid Glass behind it instead.

## Using the browser panel

The full-screen panel from Windows is at <http://127.0.0.1:8777/panel> in any
mode. Open it with **Rainbow Claude Panel** (browser mode), the `rainbow-claude`
command, or **Open the full panel** in the widget's menu. Everything works as on
Windows: limits, sessions, colours, and **Launch**, which opens the account in
iTerm2 or Terminal. The server keeps running in the background after the tab is
closed.

## Permissions macOS asks for

- **Automation → iTerm2 / Terminal**: the first time **Open** or a colour is
  clicked, macOS asks whether `python3` may control iTerm2 (or Terminal). Allow it. Without it, windows still
  open (through a temporary `.command` file), but they are not titled or painted.
- **Keychain**: if macOS asks whether `security` may read
  `Claude Code-credentials…`, choose **Always Allow**. The token is read at
  request time and is never stored or logged.

## Where things come from

| What | Source |
|---|---|
| limits | `GET api.anthropic.com/api/oauth/usage` with the account's OAuth token from the Keychain, every 2 min; fallback: last good numbers in `usage-saved.json`, then `cachedUsageUtilization` in the account's `.claude.json` |
| working / waiting | `<configDir>/sessions/<pid>.json`, counted only while the pid is alive |
| CPU | Mach `host_statistics(HOST_CPU_LOAD_INFO)`, sampled once a second |
| memory | `host_statistics64(HOST_VM_INFO64)`: app memory + wired + compressed, the same "Memory Used" figure as Activity Monitor |

Diagnostics, with no tokens in them: <http://127.0.0.1:8777/api/debug>.

Every Mac user runs their own server on port 8777 + (UID - 501); `install.sh` pins it in
`config.json`. `GET /api/windows` lists that user's open Claude Code windows
(`{"uid", "windows": [{"pid", "status": "busy"|"waiting"|"idle", "waitingFor", "name", "cwd", "account"}]}`), so a widget in
another user's session can show which windows work, which are idle and which are blocked on the
user (`waiting`: a permission prompt or a question).
Logs are in `~/Library/Logs/RainbowClaude/`.

## Files

| File | Role |
|---|---|
| `server.py` | HTTP server on `127.0.0.1:8777`: pages, JSON, Keychain token, Terminal launch |
| `widget.html` | the widget's face: ink on glass, fits its window to its own height |
| `widget/main.swift` | the widget app: borderless `NSGlassEffectView` panel, transparent `WKWebView`, menu bar item |
| `config.example.json` | sample config with a comment on every key |
| `done-sound.sh` | Stop hook: plays the chime at 10% volume |
| `make-sound.py` | generates `done.wav`, the two-note chime |
| `install.sh` / `uninstall.sh` | build, copy, register login items, hooks, aliases |
