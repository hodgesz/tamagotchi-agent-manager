# busy-beaver

Tamagotchi for coding agents.

Busy Beaver is a small screen on your desk that keeps an eye on your coding agents. It shows which Claude Code, Codex
and Devin sessions are working, which one needs you and which one just finished, and says so out loud. You answer a
yes/no question with a tap, or hold the screen and speak a reply. A swipe shows how much of your plans you have used,
and DevinDash can order a past DoorDash meal again.

<p align="center">
  <img src="docs/images/lock-screen.png" width="300" alt="The lock screen: the beaver chews a log while two agents work, with the Fed meter at the top">
  <img src="docs/images/needs-you.png" width="300" alt="An agent needs you: the beaver waves">
  <img src="docs/images/control-center.png" width="300" alt="The control center: Home, sound, volume, usage and DevinDash">
</p>

This guide walks through flashing the device, running the service on your Mac, connecting your agents, putting the
device on your Wi-Fi and ordering with DevinDash.

## What you need

- An M5Stack CoreS3 (the firmware targets the CoreS3-SE) on its M5GO battery base (Bottom3), and a USB-C data cable.
- A Mac on the same network as the device. The device joins 2.4 GHz Wi-Fi only.
- Python 3.13, Node.js 18 or newer (it reads your Claude usage) and [PlatformIO](https://platformio.org) (`pio`).
- Claude Code, Codex, or both. Optional: a Devin account (an API key and your organization ID), and an OpenAI API key
  for speech to text.

## 1. Flash the firmware

Connect the device with the USB-C data cable, then from the repository root:

```sh
cd firmware
pio run
pio run -t upload --upload-port /dev/cu.usbmodemXXXX
```

Replace the port with the device's USB serial port (`ls /dev/cu.usbmodem*`). If the upload cannot connect, see
[firmware/README.md](firmware/README.md) for the reset button trick.

## 2. Run the service on your Mac

```sh
python3 -m venv backend/.venv
source backend/.venv/bin/activate
pip install -r backend/requirements.txt
./run.sh
```

The first start writes `backend/.env` with a new random `BEAVER_SECRET` (only when there is no `backend/.env` yet).
Stop it with Ctrl-C, then add the other settings from the example and fill in the ones you use:

```sh
grep -v '^BEAVER_SECRET=' backend/.env.example >> backend/.env
```

If you already have a `backend/.env`, add only the names it lacks instead. The file is ignored by git. Every setting is
optional except the secret: an empty key switches its feature off. Then start the service so the device can reach it:

```sh
HOST=0.0.0.0 ./run.sh
```

It listens on port 8788 (`WATCH_PORT` changes it) and answers devices that look for it on UDP 8789. Without
`HOST=0.0.0.0` it listens on this Mac only and the device cannot reach it. `./run.sh open` opens the Watcher page in
your browser, and `./run.sh --demo` adds two scripted Devin sessions to try it without any key.

## 3. Connect your agents

**Claude Code.** From the Busy Beaver repo, install the user-level hooks for local CLI, VS Code, and desktop
sessions in any project. If you previously installed them in this repo's local settings, remove that copy after
installing the user-level hooks.

```sh
python3 scripts/install_claude_hooks.py
python3 scripts/install_claude_hooks.py --remove --settings .claude/settings.local.json
```

The installer backs up `~/.claude/settings.json` and adds `SessionStart`, `UserPromptSubmit`, `PostToolUse`,
`PermissionRequest`, `Notification`, `Stop`, and `SessionEnd` hooks. It preserves unrelated hooks and supports
`--dry-run`. The service also discovers recently active local chats from `~/.claude/projects`, including chats
opened before the hooks were installed. The hook sender skips headless Claude runs. Transcript discovery excludes
those runs and lab-owned tasks. Use a new or resumed Claude Code session if your existing client does not reload
hooks and you want permission or question cards. Two options are available.
`--approvals` lets the device answer permission requests (also set `BEAVER_APPROVALS=true` in `backend/.env`), and
`--answers` makes a turn that ends on a question wait up to 75 s for your spoken answer.

**Replies from the beaver.** When you Send a reply, the service pastes it into that chat's own box in Cursor and
presses Return, through a small helper it builds on start (`scripts/ax_send`, needs Xcode's command line tools).
macOS asks once for Accessibility access for the app that runs the service (System Settings, Privacy & Security,
Accessibility). Without it, the beaver copies your words for you to paste.

**Codex.** The service reads recent local CLI and app rollouts from `~/.codex/sessions`. To also receive
turn-completion notifications, run the installer with Python 3.11 or newer. It preserves the existing notify command.
When Codex Computer Use is configured, its client runs the Beaver notifier through `--previous-notify`.

```sh
python3 scripts/install_codex_notify.py
```

To answer a Codex question from the device (Yes / No / Other), add its Stop hook too:
`python3 scripts/install_codex_hooks.py`. Both take `--dry-run` and `--remove`.

**Devin.** Put `DEVIN_API_KEY` and `DEVIN_ORG_ID` in `backend/.env` and restart. The beaver follows active sessions
in the configured organization across all tags. It checks the first page every few seconds and scans up to 20 pages
once a minute. It excludes the configured DevinDash bot and its cart sessions.
Set `ALLOW_DEVIN_ANSWERS=true` to reply to Devin. Starting a paid Devin session requires [voice tasks](#make-it-yours)
and `ALLOW_DISPATCH=true`. Review the task card and hold Start on the device or click Start on this Mac's Watcher
page. Each task is capped at 2 ACUs, with up to 3 Devin tasks per day.

## 4. Put the device on your Wi-Fi

A new device says **Set up Wi-Fi**. With the cable still in, open its console:

```sh
pio device monitor --port /dev/cu.usbmodemXXXX --baud 115200 --eol LF
```

Then type one command per line, with your own values. The secret is the value after `BEAVER_SECRET=` in
`backend/.env`.

```text
wifi add "NETWORK NAME" "WIFI PASSWORD"
secret YOUR_BEAVER_SECRET
show
```

`show` reports the saved backend address, whether a secret is set and how many networks are saved. The device then
finds your Mac on its own and keeps only a service that proves it knows the same secret. To type the Wi-Fi password
hidden instead, close the monitor and run `/usr/bin/python3 scripts/beaver_wifi_add.py`. If it lists several ports,
choose the beaver with `--port /dev/cu.usbmodemXXXX`. The helper checks the device's `show` reply first. The default
USB console handles setup only. See [firmware/README.md](firmware/README.md) for the commands and the optional
`dev` build for taps, screenshots and demos.

## 5. DevinDash (optional)

DevinDash orders food through your own DevinDash Bot in Devin, with DoorDash connected to it. Set `DEVIN_API_KEY`,
`DEVIN_ORG_ID`, `DEVIN_BOT_SESSION_ID` (your Bot's session) and `OPENAI_API_KEY` in `backend/.env`. The `DEVINDASH`
setting picks the mode:

- `replay` (the default): a synthetic conversation stands in for the Bot, with no Devin and no DoorDash.
  `DEVINDASH_FIXTURE=e2e/data/devindash_replay_reorder.json` plays a reorder demo.
- `live`: your real Bot.

In live mode, the service checks your saved orders when the first beaver connects after startup. The list goes
stale after 24 hours or as soon as you place a real order. If the list is missing or stale, the service asks
Devin for a new one in the background. It waits for any DevinDash conversation to end and skips the request if
DoorDash is signed out. This uses one Devin message. If it fails, tap **Refresh** to try again.

Ordering is a dry run in both modes. Real orders need `DEVINDASH=live` and `DEVINDASH_REAL_ORDERS=true` together. On the
device, the cart gets an **Order** button only when it matches the past order you picked. Hold **Order** for
1.5 seconds as the bar fills. Lifting early cancels the hold. Once the 3-second countdown starts, touch anywhere
to undo. The price cap (`MAX_ORDER_TOTAL`, 40 by default) still applies.

## 6. What the device does

- **Fed on the lock screen.** Agent tokens fill eight segments, each worth about an eighth of your daily goal.
  One goes dark after 10 minutes without new tokens, then one more every 15 minutes. New tokens refill the bar
  from its current level, which carries over midnight and restarts. The beaver celebrates when a segment lights
  up again after an hour dark. A refill after a short break is quiet, and several segments at once get one.
  The goal starts at 8 million tokens. After three active days, it uses the median of completed active days in the
  last 14 days, with a minimum of 1 million. Set `BEAVER_FED_GOAL` in `backend/.env` to choose your own goal.
- **The board:** a headline (how many are working or need you, **All done**, **All quiet**) and one row per agent
  session with how long it has been in its state. A Claude Code chat that finished or waits on you counts down its
  prompt cache in the last ten minutes, with a beep.
- **A card when an agent needs you:** its question with Yes and No, or Reply for an open question. Later puts it aside.
- **Talk:** hold the screen until **Listening...**, speak, let go. Your words come back as a draft you Send, Redo or
  Delete; nothing reaches an agent unread.
- **Swipe left: Usage.** Claude, Codex and Devin usage and when each limit resets; the beaver says when a well-used
  limit comes back.
- **Swipe left again: DevinDash.** Swiping never asks Devin. Tap to pick from your saved orders, even when the list
  is old. **Refresh** appears when the list is stale or missing. Tap it to get a new list. With no list saved, any
  tap loads one.
- **Swipe down: Control Center.** Focus, Mute and shortcuts to the other pages.

## 7. Away from home (optional)

The device can reach your Mac from any network while the Mac is awake, on a phone hotspot or at the office. It uses
Tailscale Funnel, which gives your Mac a public HTTPS name and passes only the beaver's socket to the service.

1. Install Tailscale on the Mac and sign in.
2. Run `./run.sh away on`. The first time, Tailscale prints a link to turn Funnel on for your account: open it, click
   Enable, and run the command again.
3. Restart the service, then bring the beaver home once: it learns the Mac's public name on your own Wi-Fi (or set it
   over USB with `remote NAME`), and uses it whenever the network it is on cannot see your Mac.

While away mode is on, the Mac stays awake as long as the service runs on power. A laptop on battery sleeps as usual.
The microphone is off away from home. `./run.sh away status` shows what is published, and `./run.sh away off`
removes it.

## 8. Security

Busy Beaver acts on your Mac. It answers agent questions, pastes your replies into agent chats and, when you turn
them on, approves permission requests, starts agent tasks and orders food. These rules keep each of those in your
hands.

**What can reach the service.** Beyond this Mac, only the device socket (`/ws`) answers, and only a device that proves
it knows `BEAVER_SECRET` gets past its handshake. The Watcher page, the browser stand-in, the agent hooks and the
speech files answer on this Mac only. The hooks send an agent's event only after the service proves it knows the
secret too. Programs running as you on this Mac are trusted: like you, they can read `backend/.env`.

**On your Wi-Fi.** After the handshake every message carries a signature, so another machine on the network cannot
change or add messages. It can still read them, and the cards show agent questions and commands in clear text. Use a
network you trust: home, not a café or a conference. Approvals and voice tasks stay off for a beaver beyond this Mac
unless you set `BEAVER_APPROVALS_LAN=true` or `BEAVER_TASKS_LAN=true`.

**Away mode.** `./run.sh away on` publishes only `/ws` at your Mac's public Tailscale name, over HTTPS. Anyone can
reach that address. Only your device can connect, and the same `_LAN` settings decide approvals and tasks.
`./run.sh away off` removes the address, and says so if Tailscale refuses.

**If you lose the device.** It keeps your Wi-Fi passwords and `BEAVER_SECRET` in its storage, unencrypted. Put a new
`BEAVER_SECRET` in `backend/.env` and restart the service, run `./run.sh away off`, and change the passwords of the
Wi-Fi networks it knew. Set the new secret on a replacement over USB.

**USB.** The console sets the device up without a password, and a computer on the cable can also read the device's
storage or flash other firmware, so connect it only to computers you trust. The default firmware has no command that
touches or reads the screen. Those live in the `dev` build (`pio run -e dev`).

**Money.**
- DevinDash is a dry run unless `DEVINDASH=live` and `DEVINDASH_REAL_ORDERS=true` are both set. A real order needs the
  1.5 s hold on Order and leaves 3 s to undo. The hold and the undo live on the device: they guard against an
  accidental touch, not against someone who has your secret. With real orders on, the browser stand-in cannot
  confirm one. `MAX_ORDER_TOTAL` caps the total the Bot reports before checkout.
- The dry run stops the beaver from confirming an order. Your DevinDash Bot has DoorDash connected, though, so tell it
  in its own instructions to never check out without your explicit confirmation.
- A paid Devin session starts only from a task card you confirm, on the beaver (with 3 s to undo) or on this Mac's
  Watcher, capped at 2 ACUs a task and 3 tasks a day.
  `ALLOW_DEVIN_ANSWERS=true` lets the beaver reply to Devin, and a reply can resume a session's paid work.

**What leaves your Mac.** With `OPENAI_API_KEY` set, OpenAI receives your recorded speech, to transcribe it, and your
words with the question a chat is waiting on, to tell an answer from a food request. For suggested replies and
finished-turn triage it receives a session's title and up to the last 600 characters of the agent's message. Keys
and tokens it can recognize are removed from agent text first, and Devin sessions you cannot answer from the beaver
are never sent. `BEAVER_SUGGEST=false` turns suggestions and triage off. Live DevinDash also has OpenAI summarize the
Bot's replies. To show your Claude plan usage, the service reads Claude
Code's login from the Keychain and calls Anthropic's usage endpoint. It never changes or renews that login.

**Files and logs.** `backend/.env` and `run/` are readable only by you. The service's own output includes what it
heard you say and what it announced, so keep that output on your Mac.

## 9. Troubleshooting

The device says what is wrong on its screen:

- **Set up Wi-Fi:** no network saved. Do step 4.
- **Can't join Wi-Fi:** the saved networks do not join (wrong password, out of range, 5 GHz only). Use `wifi list` and
  `wifi add` again over USB; it keeps trying meanwhile.
- **Set the secret:** Wi-Fi works but no secret is saved. Use `secret` over USB.
- **Joining Wi-Fi:** it is trying your saved networks.
- **Can't reach your Mac:** Wi-Fi works but no service answered. Check that the Mac is awake and running
  `HOST=0.0.0.0 ./run.sh`, that both are on the same network, and that the network lets its devices reach each other
  (guest networks often do not). You can also set the address by hand: `backend MAC_LAN_IP:8788`.

If the service prints `Voice in: off`, set `OPENAI_API_KEY`. If the macOS firewall asks, allow incoming connections for
Python. DevinDash writes its log to `run/devindash.log`.

To check your setup, `./run.sh test` runs the backend tests, and `./run.sh e2e-v1` and `./run.sh e2e-food` drive a
stand-in device against the real service on this Mac. The browser checks (`./run.sh e2e`, `e2e-board`, `e2e-tasks`)
also need `python3 -m playwright install chromium` once.

## Make it yours

- **A new agent** plugs in as a source in `backend/watch_sources.py`: anything that calls
  `watcher.update(source, session_id, name=..., state=...)` with one of the states in `backend/watch.py` (`working`,
  `waiting`, `finished`, `error`) gets a row, cards and a voice. `ClaudeHooks`, `CodexNotify` and `DevinPoller` are the
  three examples, and `create_watch_app` in `backend/watch_serve.py` wires them up.
- **The device protocol** is `protocol/device.json`. The firmware is in `firmware/src`, and `/device` on the service is
  a browser stand-in for the device.
- **Voice tasks** (off by default) send a spoken task to Claude Code, Codex or Devin in one of your repos: copy
  `targets.example.json` to `targets.json`, list your repos and set `BEAVER_TASKS=true`. The flag adds a New task
  button to the main screen; without it the screen stays as it is.

## License

MIT, see [LICENSE](LICENSE). The Inter font in `firmware/assets` keeps its own license (`Inter-LICENSE.txt`).
