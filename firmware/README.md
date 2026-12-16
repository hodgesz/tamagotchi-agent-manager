# Busy Beaver firmware

This PlatformIO project targets the M5Stack CoreS3-SE with the M5GO Bottom3 battery base.

When a Fed segment lights, the beaver pats its belly and confetti flies on the lock screen. In Talk or Chime, an awake beaver also plays a soft two-note “Yum”.

## Build and flash

The default environment is `cores3`. Plain `pio run` builds only this environment, with a setup-only USB console.
For screenshots and demos, `pio run -e dev` builds the same firmware with `BEAVER_DEV_CONSOLE` defined.
Use `-e dev` on the upload command too if you want that build. Flash `cores3` again for everyday use.

Connect the CoreS3-SE to the Mac with a USB-C data cable. Run these commands from the repository root.

```sh
cd firmware
pio run
pio run -t upload --upload-port /dev/cu.usbmodemXXXX
pio device monitor --port /dev/cu.usbmodemXXXX --baud 115200 --eol LF
```

Replace the port with the device's USB serial port. If upload can't connect, hold the bottom reset button until the internal green LED lights, then release it and retry. After upload, press reset once if needed and reopen the monitor on the port shown after reboot. [M5Stack CoreS3-SE download instructions](https://docs.m5stack.com/en/core/CoreS3-SE)

## USB setup

A new beaver has no Wi-Fi and no secret, and its screen says **Set up Wi-Fi**. When the saved networks do not join after a full round, it says **Can't join Wi-Fi** and keeps trying. With Wi-Fi but no secret, it says **Set the secret**. All three are fixed over the USB cable.

1. Start the backend so the beaver can reach it over the network. From the repository root:

   ```sh
   HOST=0.0.0.0 ./run.sh
   ```

   It listens on port 8788 (`WATCH_PORT` changes it) and answers beavers that look for it on UDP 8789. `run.sh` runs `python3` from the PATH (activate `backend/.venv` first) or the one `BEAVER_PYTHON` names. Without `HOST=0.0.0.0` it listens on this Mac only and the beaver cannot reach it.
2. The secret: the backend reads `BEAVER_SECRET` from `backend/.env`, and its first start writes that file with a new secret when there is none. Open `backend/.env` and copy the value after `BEAVER_SECRET=`. Do not paste it anywhere else.
3. Open the console: 115200 baud, LF line endings. Replace the port with the device's USB serial port.

   ```sh
   pio device monitor --port /dev/cu.usbmodemXXXX --baud 115200 --eol LF
   ```

4. Enter one command per line, with your own values. The beaver joins 2.4 GHz networks only.

   ```text
   wifi add "NETWORK NAME" "WIFI PASSWORD"
   secret YOUR_BEAVER_SECRET
   show
   ```

The beaver then finds the Mac on its own: it asks the local network on UDP 8789 and keeps the backend that proves it knows the same secret. It saves that address, and finds the Mac again when its address changes. To set the address by hand, use `backend MAC_LAN_IP:8788` with the Mac's LAN IPv4 address. The Mac and the beaver must be on the same network, and the network must let its devices reach each other.

To hide the Wi-Fi password as you type, close the monitor and run `/usr/bin/python3 scripts/beaver_wifi_add.py` from the repository root. If several USB serial ports are present, the helper lists them and asks you to run it again with `--port /dev/cu.usbmodemXXXX`. It sends `show` and waits for the line `busy-beaver firmware` before asking for the password. This catches a wrong port or older firmware. A device can imitate the reply, so use a trusted cable and device.

### Setup commands in both builds

- `wifi add <ssid> <password>` adds a network or updates its password in place, up to 12 networks. The beaver starts with the network that worked last, then tries the others in list order. Quote arguments containing spaces, and use `""` for an open network. Inside double quotes, escape a quote or backslash with a backslash. The SSID takes up to 32 characters, the password 8 to 64.
- `wifi forget <ssid>` or `wifi remove <ssid>` removes one network. `wifi list` prints the saved SSIDs, never the passwords. `wifi scan` prints the 2.4 GHz networks the radio can see, with signal and security. `wifi clear` clears the list.
- `backend <host:port>` accepts a LAN IPv4 address or DNS hostname with a port.
- `secret <value>` takes the backend's `BEAVER_SECRET` of 1 to 256 visible ASCII characters without spaces.
- `remote <host>` sets the remote host. `remote off` disables it.
- `show` identifies the firmware and reports the saved backend address, remote host, whether a secret is set, and the number of saved networks.
- `reboot` restarts the device. `help` lists the commands available in the current build.

Settings take effect as soon as they are saved to NVS.

### Commands only in `dev`

Use this build only with a trusted USB host. These commands can act on live prompts, expose private screen contents or replace the status you see. The default build leaves them out entirely.

- `tap X Y` presses and releases at that point. It can answer prompts but cannot hold Order.
- `demo on` accepts scripted `demo_tap` messages from the connected service and marks each tap on screen. `demo off` or a restart disables them.
- `still on` pauses sliding text for screenshots. `still off` restores it. `shot` sends the screen over USB for `scripts/screen_shot.py`.
- `mood`, `chomp`, `fed`, `fedburst`, `dam`, `lunch`, `bag` and `suggest` preview the beaver's appearance, animations, food and suggested replies.

## DevinDash

Swipe left past Usage to see DevinDash. Tap the page to pick from saved orders. **Refresh** appears at the top right
when the list is missing or at least 24 hours old. It also appears after you place a real order. Tap **Refresh**
to ask Devin for a new list. With nothing saved, any tap loads the list. Swiping alone never asks Devin.

In live mode, the service checks once when the first beaver connects after startup. If DoorDash is signed in, it
loads missing or stale orders in the background once DevinDash is free. Your screen stays where it is.

## Dry-run smoke test

1. Wait for `[bb] Wi-Fi connected` and `[bb] WebSocket connected`. Tap the beaver to repeat the most recent speech. To talk, keep touching it until **Listening...** appears, speak, then release. Recording stops at 15 seconds. The Mac transcribes the upload, and the device shows the transcript.
2. Pick a past order and check **Test, no charge**, the items, pickup or delivery location and total. Once you hear the total, tap **Order** and then try a one-second hold. Neither should start a countdown. Hold for 1.5 seconds until the progress bar becomes an orange countdown. Lift and touch anywhere during the next 3 seconds to undo. Repeat and let the countdown finish to see **Test only**. Try **Cancel** on a separate cart. A cart that is not a checked reorder has no Order button.
3. Stop and restart the backend to check the **Can't reach your Mac** screen and reconnect (before Wi-Fi joins, it reads **Joining Wi-Fi**). A cart needs a speak message on the current connection before the hold can arm. Test battery dimming with USB unplugged. After 60 seconds idle, touch the screen or trigger a server state change to wake it.

WAV downloads run in the background. An automatic playback retry is available once per cart. The main loop waits up to about 20 seconds for a recording upload and its transcript response. During active playback a long talk press switches the shared audio interface to the microphone and interrupts that speech.
