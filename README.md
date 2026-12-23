# Tapo L900 Race LED Controller

Turns your **Tapo L900** LED strip into a race-car style flag/pit-limiter indicator.

It reacts in real time to:
- **Flags**: Green, Yellow, Red, Blue, White, Black, Penalty, Checkered
- **Safety Car / VSC** (F1)
- **Pit limiter** (flashing cyan/blue — highest priority, like a real steering wheel)

## Supported modes

- `f1` — F1 23/24/25 (Codemasters/EA) UDP telemetry
- `acc` — Assetto Corsa Competizione shared memory (Windows)
- `ac` — Assetto Corsa (original) shared memory (Windows)
- `iracing` — iRacing shared memory (Windows)
- `ams2` — Automobilista 2 / Project CARS 2 UDP telemetry (port 5606)
- `manual` — control flags/pit limiter from the app window

In the app window, use the **Telemetry source** selector (F1 / ACC / AC / iRacing / AMS2-PC2 / Manual) to switch while it is running. The change takes effect immediately.

## Install on Windows (recommended)

Download **`TapoRaceLED-Setup-0.2.5-beta.exe`** from the [latest release](https://github.com/8k-dev/tapo-race-led/releases) and run it.

- Per-user install (no admin required), with Start Menu shortcut and optional desktop shortcut.
- The installer asks for your Tapo email, password, L900 IP, and brightness, then writes `config.json` next to the app.
- You can also connect later from inside the app: click the **connection badge** in the top-right corner (**Not connected** / **Connected**), enter your Tapo email, password, and the L900's IP, and press **Connect**. Tick "Save to config.json" to remember them for the next launch. The connection status updates live, and you can switch to a different strip at any time without restarting.
- Uninstall from Windows Settings > Apps like any normal application.

### Connection troubleshooting
- **Login rejected (`HASH_MISMATCH`)**: the Tapo email or password does not match what the strip was set up with. Both are case-sensitive — check the exact email spelling/case and password. If they are correct, the strip may have copied old credentials via TP-Link Simple Setup (TSS); factory reset it, remove it from the Tapo app, and add it again using Bluetooth setup.
- **Device refused local login (`FORBIDDEN`)**: in the Tapo app open **Me > Third-Party Services** and turn **Third-Party Compatibility** off (or toggle it off and on), wait a minute, then retry.
- **Timed out / could not reach device**: verify the L900's IP in the Tapo app (**Device Settings > Device Info**), that the strip is powered on, and that it is on the same Wi-Fi network as this PC.

## 1) Setup (from source)

### Install Python dependency
```powershell
cd C:\Users\User\tapo-race-led
pip install -r requirements.txt
```

### Configure your Tapo device
You can skip editing files: just run the app and click the connection badge in the top-right corner to enter your Tapo details. To configure it up front instead:
1. Copy `config.example.json` to `config.json`
2. Fill in:
   - `tapo_email` / `tapo_password`: your TP-Link Tapo account (the one used in the Tapo app)
   - `tapo_device_ip`: local IP of your L900 (find it in your router or the Tapo app)

> Tip: give your L900 a DHCP reservation in your router so its IP doesn't change.

## 2) Run

### Dry-run test (no device needed)
```powershell
python race_led.py --mode manual --dry-run
```

### Run the app
```powershell
python race_led.py
```
Then choose **F1**, **ACC**, **AC**, **iRacing**, **AMS2 / PC2**, or **Manual** in the **Telemetry source** selector. You can switch games at any time without restarting.

### F1 (F1 23 / F1 24 / F1 25)
1. In F1 game settings: **Settings > Telemetry Settings**
   - UDP Telemetry: **On**
   - UDP Port: **20777** (default)
   - UDP Send Rate: **20Hz** or higher
   - UDP Format: **2023** / **2024** (match your game)
   - Your Telemetry: **Public** (or as needed)
2. Run:
```powershell
python race_led.py --mode f1
```

### Assetto Corsa Competizione (ACC)
1. Start ACC and enter a session.
2. Run:
```powershell
python race_led.py --mode acc
```

ACC shared memory is read from Windows shared memory (`acpmf_physics` / `acpmf_graphics`), so this must run on the same PC as ACC.

### Assetto Corsa (original)
1. Start Assetto Corsa and enter a session.
2. Choose **AC** in the app or run:
```powershell
python race_led.py --mode ac
```
Reads Assetto Corsa shared memory (`Local\acpmf_physics` / `Local\acpmf_graphics`) on the same PC, including flags (blue/yellow/black/white/checkered/penalty) and the pit limiter.

### iRacing
1. Start iRacing and get into the car / on track.
2. Choose **iRacing** in the app or run:
```powershell
python race_led.py --mode iracing
```
Reads iRacing's live shared memory (`Local\IRSDKMemMapFileName`) on the same PC: SessionFlags (green, yellow, red, blue, white, black/DQ, checkered, full-course caution) and the pit speed limiter.

### Automobilista 2 / Project CARS 2
1. In the game: **Options > System**
   - UDP Protocol Version: **Project CARS 2**
   - UDP Frequency: **1** (fastest)
   - UDP Port: **5606**
2. Choose **AMS2 / PC2** in the app or run:
```powershell
python race_led.py --mode ams2
```
Listens for UDP telemetry on port 5606 (`--ams2-port` to change it). Reads race flags, the speed limiter (pit limiter), and race/pit state. Works on the same PC or from the game PC over the network (`--host 0.0.0.0`).

## 3) Keyboard controls (work in any mode)

While running, you can override manually:

- `G` Green flag
- `Y` Yellow flag
- `R` Red flag
- `B` Blue flag
- `W` White flag
- `S` Safety Car
- `V` VSC
- `C` Checkered
- `N` Clear / no flag
- `P` Toggle **PIT LIMITER** (flashing cyan/blue)
- `Q` Quit

This is handy for testing, or for games without telemetry support.

## How the LED behaves

- **Pit limiter ON**: fast flashing cyan/blue (overrides everything)
- **Red flag**: pulsing red
- **Safety car**: flashing yellow
- **VSC**: slower amber/yellow pulse
- **Yellow flag**: solid yellow
- **Blue flag**: flashing blue
- **Green flag**: solid green
- **Idle**: dim green

## Notes / troubleshooting

- If the LED doesn't connect: confirm the IP, and that your PC is on the same network as the L900. Make sure you used your Tapo account email/password (not the local device password).
- The `tapo` library uses the local Tapo protocol and requires your TP-Link cloud credentials.
- For F1, if nothing happens, double-check UDP Telemetry is ON and the port matches (`--port 20777`).
- For ACC / AC / iRacing, run the script on the same Windows machine as the game.
- For AMS2 / Project CARS 2, make sure UDP Protocol Version is set to Project CARS 2 and UDP port 5606 is reachable (check Windows Firewall if running across PCs).
- You can also pass credentials via CLI/env:
  - `--ip 192.168.1.50 --email you@example.com --password ...`
  - or env vars `TAPO_DEVICE_IP`, `TAPO_EMAIL`, `TAPO_PASSWORD`

## Files

- `race_led.py` — main script / GUI
- `installer.iss` — Inno Setup script that builds the Windows installer
- `TapoRaceLED.spec` — PyInstaller spec (on-dir build with `_internal` folder)
- `app.ico` — application icon
- `config.example.json` — config template
- `config.json` — your local config (create this, ignored by git)
- `requirements.txt` — Python dependency (`tapo`)
