"""
Tapo L900 Race LED Controller
Makes your Tapo L900 LED strip react like a real race car:
- Flag colors (green/yellow/red/blue/white/black)
- Safety car / VSC flashing
- Pit limiter flashing

Supports:
  - F1 (Codemasters/EA) UDP telemetry (F1 23/24/25 and similar)
  - Assetto Corsa Competizione (ACC) shared memory
  - Manual mode (select flags/colors from GUI)

Setup:
  1. pip install tapo
  2. Copy config.example.json to config.json and fill in your details
  3. Run: python race_led.py --mode f1
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import struct
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

# -----------------------------
# Config
# -----------------------------

# Support PyInstaller frozen exe
if getattr(sys, "frozen", False):
    _BASE_DIR = Path(sys.executable).resolve().parent
else:
    _BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = _BASE_DIR / "config.json"


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        print(f"[ERROR] Config file not found: {CONFIG_PATH}")
        print("        Copy config.example.json to config.json and fill in your Tapo email/password and device IP.")
        sys.exit(1)
    # utf-8-sig tolerates a BOM (common when files are created via Windows PowerShell)
    with open(CONFIG_PATH, "r", encoding="utf-8-sig") as f:
        return json.load(f)


def save_device_config(email: str, password: str, ip: str, brightness: int) -> None:
    """Persist direct-Tapo connection settings entered in the GUI."""
    data: dict = {}
    if CONFIG_PATH.exists():
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8-sig") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    data.update(loaded)
        except Exception:
            data = {}
    data["backend"] = "tapo"
    data["tapo_email"] = email
    data["tapo_password"] = password
    data["tapo_device_ip"] = ip
    data["brightness"] = max(1, min(100, int(brightness)))
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    print(f"[CONFIG] Saved Tapo connection settings to {CONFIG_PATH}")


# -----------------------------
# Race state model
# -----------------------------

class Flag:
    NONE = "none"
    GREEN = "green"
    YELLOW = "yellow"
    RED = "red"
    BLUE = "blue"
    WHITE = "white"
    BLACK = "black"
    PENALTY = "penalty"
    SC = "safety_car"
    VSC = "vsc"
    CHECKERED = "checkered"


@dataclass
class RaceState:
    flag: str = Flag.NONE
    pit_limiter: bool = False
    in_pit_lane: bool = False
    game_active: bool = False


# -----------------------------
# LED controller (Tapo L900)
# -----------------------------

class TapoLED:
    def __init__(
        self,
        email: str = "",
        password: str = "",
        ip: str = "",
        dry_run: bool = False,
        backend: str = "tapo",
        rest_url: str = "http://localhost:8000",
        rest_api_key: str = "",
        rest_device: str = "",
        brightness: int = 100,
    ):
        self.email = email
        self.password = password
        self.ip = ip
        self.dry_run = dry_run
        self.backend = backend  # "tapo-rest" or "tapo"
        self.rest_url = rest_url.rstrip("/")
        self.rest_api_key = rest_api_key
        self.rest_device = rest_device
        self.master_brightness = max(1, min(100, int(brightness)))
        self.device = None
        self.enabled = True  # False for placeholder LEDs used before the strip is connected
        self._last_color: Optional[tuple[int, int, int]] = None  # (hue, sat, brightness)
        self._last_on: Optional[bool] = None

    def set_master_brightness(self, value: int):
        self.master_brightness = max(1, min(100, int(value)))
        # force next update to apply
        self._last_color = None

    def _rest_headers(self) -> dict:
        return {"Authorization": f"Bearer {self.rest_api_key}"}

    def _rest_get(self, path: str, params: dict):
        url = f"{self.rest_url}{path}?{urlencode(params)}"
        req = Request(url, headers=self._rest_headers(), method="GET")
        try:
            with urlopen(req, timeout=5) as resp:
                body = resp.read().decode("utf-8", errors="ignore")
                if body:
                    try:
                        return json.loads(body)
                    except Exception:
                        return {"raw": body}
                return {}
        except HTTPError as e:
            detail = e.read().decode("utf-8", errors="ignore") if hasattr(e, "read") else str(e)
            print(f"[LED] REST HTTP {e.code} for {path}: {detail[:200]}")
        except URLError as e:
            print(f"[LED] REST connection error: {e}")
        except Exception as e:
            print(f"[LED] REST error: {e}")
        return None

    async def _rest_get_async(self, path: str, params: dict):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, lambda: self._rest_get(path, params))

    async def connect(self):
        self.enabled = True
        if self.dry_run:
            print("[LED] Dry-run mode: not connecting to device.")
            return

        if self.backend == "tapo-rest":
            if not self.rest_api_key or not self.rest_device:
                print("[ERROR] tapo-rest backend selected but tapo_rest_api_key / tapo_rest_device are missing in config.json.")
                sys.exit(1)
            print(f"[LED] Using tapo-rest at {self.rest_url} (device: {self.rest_device})")
            # Test connection by turning on
            res = await self._rest_get_async("/actions/l900/on", {"device": self.rest_device})
            if res is None:
                print("[LED] Warning: could not reach tapo-rest right now. Will keep trying.")
            else:
                print("[LED] tapo-rest connection OK")
            self._last_on = True
            return

        # Direct tapo library backend
        try:
            from tapo import ApiClient
        except ImportError:
            print("[ERROR] The 'tapo' package is not installed.")
            print("        Install it with:  pip install tapo")
            sys.exit(1)

        print(f"[LED] Connecting to Tapo L900 at {self.ip} ...")
        client = ApiClient(self.email, self.password)
        self.device = await client.l900(self.ip)
        info = await self.device.get_device_info()
        nickname = getattr(info, "nickname", "Tapo L900")
        model = getattr(info, "model", "L900")
        print(f"[LED] Connected to {model} ({nickname})")
        await self.device.on()
        self._last_on = True

    async def ensure_on(self):
        if not self.enabled or self.dry_run:
            return
        if self._last_on is True:
            return
        try:
            if self.backend == "tapo-rest":
                await self._rest_get_async("/actions/l900/on", {"device": self.rest_device})
            elif self.device is not None:
                await self.device.on()
            self._last_on = True
        except Exception:
            pass

    async def set_hsb(self, hue: int, saturation: int, brightness: int):
        """Set color. hue 0-360, saturation 1-100, brightness 1-100."""
        if not self.enabled:
            return
        # clamp
        hue = max(0, min(360, int(hue)))
        saturation = max(1, min(100, int(saturation)))
        brightness = max(1, min(100, int(brightness)))
        # apply master brightness
        scaled = max(1, min(100, int(round(brightness * self.master_brightness / 100))))

        key = (hue, saturation, scaled)
        if key == self._last_color:
            return
        self._last_color = key

        if self.dry_run:
            print(f"[LED] -> HSB({hue:3d}, {saturation:3d}, {scaled:3d})  (master={self.master_brightness}%)")
            return

        try:
            await self.ensure_on()
            if self.backend == "tapo-rest":
                # tapo-rest: set hue/saturation then brightness
                r1 = await self._rest_get_async("/actions/l900/set-hue-saturation", {
                    "device": self.rest_device,
                    "hue": hue,
                    "saturation": saturation,
                })
                r2 = await self._rest_get_async("/actions/l900/set-brightness", {
                    "device": self.rest_device,
                    "level": scaled,
                })
                if r1 is None or r2 is None:
                    # allow retry next tick
                    self._last_color = None
                return

            if self.device is None:
                return
            # Direct tapo library
            try:
                await self.device.set().hue_saturation(hue, saturation).brightness(scaled).send(self.device)
            except Exception:
                await self.device.set_hue_saturation(hue, saturation)
                await self.device.set_brightness(scaled)
        except Exception as e:
            print(f"[LED] Warning: failed to set color: {e}")
            self._last_color = None

    async def off(self):
        if not self.enabled:
            return
        if self.dry_run:
            print("[LED] -> OFF")
            self._last_on = False
            return
        try:
            if self.backend == "tapo-rest":
                await self._rest_get_async("/actions/l900/off", {"device": self.rest_device})
            elif self.device is not None:
                await self.device.off()
            self._last_on = False
        except Exception as e:
            print(f"[LED] Warning: failed to turn off: {e}")

# -----------------------------
# Race LED renderer
# -----------------------------

# HSB presets (hue, saturation, brightness)
COLOR_OFF = (0, 1, 1)
COLOR_GREEN = (120, 100, 100)
COLOR_YELLOW = (45, 100, 100)
COLOR_AMBER = (30, 100, 100)
COLOR_RED = (0, 100, 100)
COLOR_BLUE = (240, 100, 100)
COLOR_CYAN = (180, 100, 100)
COLOR_WHITE = (0, 1, 100)
COLOR_PURPLE = (280, 100, 100)
COLOR_DIM_GREEN = (120, 100, 25)


def _blink(phase: float, hz: float) -> bool:
    """Return True for the 'on' part of a blink cycle."""
    # phase in seconds
    period = 1.0 / hz
    return ((phase % period) / period) < 0.5


class RaceLEDRenderer:
    def __init__(self, led: TapoLED, hz: float = 10.0):
        self.led = led
        self.hz = hz
        self.state = RaceState()
        self._running = False
        self._last_state_key = None
        self.manual_override: tuple[int, int, int] | None = None  # (h, s, b) or None for auto race mode

    def update_state(self, state: RaceState):
        self.state = state

    def _target_color(self, t: float) -> tuple[int, int, int]:
        if self.manual_override is not None:
            return self.manual_override
        s = self.state

        # Pit limiter has highest priority (like a real steering wheel)
        if s.pit_limiter:
            # Fast cyan/blue flash - unmistakable pit limiter
            if _blink(t, 4.0):
                return COLOR_CYAN
            else:
                return (240, 100, 15)  # dim blue

        # Red flag
        if s.flag == Flag.RED:
            if _blink(t, 2.0):
                return COLOR_RED
            else:
                return (0, 100, 10)

        # Safety car / VSC
        if s.flag == Flag.SC:
            # Yellow flash
            if _blink(t, 2.0):
                return COLOR_YELLOW
            else:
                return (30, 100, 10)

        if s.flag == Flag.VSC:
            # Slower amber/yellow pulse
            if _blink(t, 1.5):
                return COLOR_AMBER
            else:
                return COLOR_YELLOW

        # Yellow flag
        if s.flag == Flag.YELLOW:
            return COLOR_YELLOW

        # Blue flag
        if s.flag == Flag.BLUE:
            if _blink(t, 2.5):
                return COLOR_BLUE
            else:
                return (240, 100, 15)

        # White flag
        if s.flag == Flag.WHITE:
            return COLOR_WHITE

        # Black / penalty
        if s.flag in (Flag.BLACK, Flag.PENALTY):
            if _blink(t, 2.0):
                return COLOR_RED
            else:
                return (0, 1, 1)

        # Checkered
        if s.flag == Flag.CHECKERED:
            # alternating white/dim
            if _blink(t, 3.0):
                return COLOR_WHITE
            else:
                return (240, 100, 40)

        # Green / no flag
        if s.flag == Flag.GREEN:
            return COLOR_GREEN

        # Default: dim green when active, very dim when idle
        if s.game_active:
            return COLOR_DIM_GREEN
        return (120, 60, 10)

    async def run(self, stop_event: asyncio.Event):
        self._running = True
        interval = 1.0 / self.hz
        start = time.monotonic()
        while not stop_event.is_set():
            t = time.monotonic() - start
            hue, sat, bri = self._target_color(t)
            await self.led.set_hsb(hue, sat, bri)
            await asyncio.sleep(interval)
        self._running = False

# -----------------------------
# F1 UDP telemetry source
# -----------------------------

# F1 23/24/25 CarStatusData field offsets (within the struct)
# struct size 55 bytes (F1 23/24)
F1_23_CAR_STATUS_SIZE = 55
F1_23_CAR_STATUS_PIT_LIMITER_OFFSET = 4   # uint8
F1_23_CAR_STATUS_FIA_FLAGS_OFFSET = 28     # int8

# F1 22 CarStatusData size is 47 bytes, different layout
F1_22_CAR_STATUS_SIZE = 47
F1_22_CAR_STATUS_PIT_LIMITER_OFFSET = 4
F1_22_CAR_STATUS_FIA_FLAGS_OFFSET = 28  # different position in 22; best-effort


def _parse_f1_header(data: bytes) -> Optional[dict]:
    if len(data) < 24:
        return None
    packet_format = struct.unpack_from('<H', data, 0)[0]

    if packet_format >= 2023:
        # F1 23/24/25 header (29 bytes)
        if len(data) < 29:
            return None
        fmt = '<HBBBBBQfIIBB'
        fields = struct.unpack_from(fmt, data, 0)
        return {
            'packet_format': fields[0],
            'game_year': fields[1],
            'game_major': fields[2],
            'game_minor': fields[3],
            'packet_version': fields[4],
            'packet_id': fields[5],
            'session_uid': fields[6],
            'session_time': fields[7],
            'frame_id': fields[8],
            'overall_frame_id': fields[9],
            'player_car_index': fields[10],
            'secondary_player_car_index': fields[11],
            'header_size': 29,
        }
    else:
        # F1 22 and older style header (24 bytes)
        fmt = '<HBBBBQfIBB'
        fields = struct.unpack_from(fmt, data, 0)
        return {
            'packet_format': fields[0],
            'game_year': 2022 if packet_format == 2022 else 0,
            'game_major': fields[1],
            'game_minor': fields[2],
            'packet_version': fields[3],
            'packet_id': fields[4],
            'session_uid': fields[5],
            'session_time': fields[6],
            'frame_id': fields[7],
            'player_car_index': fields[8],
            'secondary_player_car_index': fields[9],
            'header_size': 24,
        }


def _f1_fia_flag_to_flag(value: int) -> str:
    # -1 = invalid/unknown, 0 = none, 1 = green, 2 = blue, 3 = yellow, 4 = red
    mapping = {
        0: Flag.NONE,
        1: Flag.GREEN,
        2: Flag.BLUE,
        3: Flag.YELLOW,
        4: Flag.RED,
    }
    return mapping.get(value, Flag.NONE)


def _f1_safety_car_to_flag(value: int) -> Optional[str]:
    # 0 = no safety car, 1 = full SC, 2 = VSC, 3 = formation lap (treat as none/green)
    if value == 1:
        return Flag.SC
    if value == 2:
        return Flag.VSC
    return None


class F1TelemetrySource:
    def __init__(self, host: str = "0.0.0.0", port: int = 20777):
        self.host = host
        self.port = port
        self.state = RaceState()
        self._last_packet_time = 0.0

    def _parse_car_status(self, data: bytes, header: dict):
        player = header['player_car_index']
        fmt = header['packet_format']
        hsize = header['header_size']

        if fmt >= 2023:
            car_size = F1_23_CAR_STATUS_SIZE
            pit_off = F1_23_CAR_STATUS_PIT_LIMITER_OFFSET
            flag_off = F1_23_CAR_STATUS_FIA_FLAGS_OFFSET
        else:
            # F1 22 best-effort
            car_size = F1_22_CAR_STATUS_SIZE
            pit_off = F1_22_CAR_STATUS_PIT_LIMITER_OFFSET
            # In F1 22, fia flags are at offset 28 as well in many builds but struct is smaller.
            # We'll guard bounds.
            flag_off = 28

        offset = hsize + player * car_size
        if offset + car_size > len(data):
            # sometimes fewer cars; ignore
            return

        pit = struct.unpack_from('<B', data, offset + pit_off)[0]
        # vehicleFiaFlags is int8
        fia = struct.unpack_from('<b', data, offset + flag_off)[0]

        self.state.pit_limiter = (pit == 1)
        # Only update flag from FIA if we don't have a stronger SC/VSC state
        fia_flag = _f1_fia_flag_to_flag(fia)
        # Don't let FIA "none" override a safety car state we got from session packet;
        # but if we get a concrete flag, respect it.
        if fia_flag != Flag.NONE:
            # If current is SC/VSC, keep SC/VSC unless FIA gives red/blue/yellow explicitly
            if self.state.flag in (Flag.SC, Flag.VSC) and fia_flag == Flag.GREEN:
                pass  # keep SC/VSC until session packet clears it
            else:
                self.state.flag = fia_flag
        elif self.state.flag not in (Flag.SC, Flag.VSC):
            self.state.flag = Flag.NONE

        self.state.game_active = True
        self._last_packet_time = time.monotonic()

    def _parse_session(self, data: bytes, header: dict):
        # Safety car status offset differs slightly by year, but for F1 23/24 it's at 153
        # F1 22: different layout. We'll try a few known offsets.
        fmt = header['packet_format']
        if fmt >= 2023:
            sc_offset = 153
        elif fmt == 2022:
            sc_offset = 152  # best effort
        else:
            sc_offset = 153

        if len(data) > sc_offset:
            sc = struct.unpack_from('<B', data, sc_offset)[0]
            sc_flag = _f1_safety_car_to_flag(sc)
            if sc_flag:
                self.state.flag = sc_flag
            elif self.state.flag in (Flag.SC, Flag.VSC):
                # SC/VSC ended; fall back to green/no-flag (car status will refine)
                self.state.flag = Flag.GREEN
            self.state.game_active = True
            self._last_packet_time = time.monotonic()

    def _parse_event(self, data: bytes, header: dict):
        # Event string code is 4 chars at header_size
        hsize = header['header_size']
        if len(data) < hsize + 4:
            return
        code = data[hsize:hsize + 4].decode('ascii', errors='ignore')
        self._last_packet_time = time.monotonic()
        self.state.game_active = True
        # Some useful event codes: SSTA (session started), SEND (session ended),
        # SCAR (safety car), RCWN (race winner), RTMT (retirement)
        if code == 'SEND':
            self.state.flag = Flag.CHECKERED
            self.state.pit_limiter = False
        elif code == 'SSTA':
            if self.state.flag == Flag.NONE:
                self.state.flag = Flag.GREEN

    def feed_packet(self, data: bytes):
        header = _parse_f1_header(data)
        if not header:
            return
        pid = header['packet_id']
        if pid == 7:
            self._parse_car_status(data, header)
        elif pid == 1:
            self._parse_session(data, header)
        elif pid == 3:
            self._parse_event(data, header)
        else:
            # Any packet means game is active
            self._last_packet_time = time.monotonic()
            self.state.game_active = True

    async def run(self, stop_event: asyncio.Event):
        loop = asyncio.get_running_loop()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((self.host, self.port))
        except OSError as e:
            print(f"[F1] ERROR: Could not bind UDP {self.host}:{self.port} - {e}")
            print(f"[F1] Make sure no other app is using this port and that F1 UDP is set to port {self.port}.")
            return
        sock.setblocking(False)
        print(f"[F1] Listening for F1 UDP telemetry on {self.host}:{self.port}")
        print("[F1] In-game: Settings > Telemetry Settings > UDP Telemetry = On, UDP Port = {0}, UDP Format = 2023/2024".format(self.port))

        last_seen_log = 0.0
        while not stop_event.is_set():
            try:
                data = await asyncio.wait_for(loop.sock_recv(sock, 4096), timeout=0.5)
                self.feed_packet(data)
            except asyncio.TimeoutError:
                # if no packets for a while, mark inactive
                if self._last_packet_time and (time.monotonic() - self._last_packet_time) > 5.0:
                    if self.state.game_active:
                        print("[F1] No telemetry for 5s - waiting for game...")
                    self.state.game_active = False
                    self.state.pit_limiter = False
                    self.state.flag = Flag.NONE
            except Exception as e:
                print(f"[F1] UDP receive error: {e}")
                await asyncio.sleep(0.2)

            # periodic status log
            now = time.monotonic()
            if now - last_seen_log > 5.0:
                last_seen_log = now
                if self.state.game_active:
                    print(f"[F1] state: flag={self.state.flag} pit_limiter={self.state.pit_limiter}")
        sock.close()

# -----------------------------
# ACC shared memory source (Windows)
# -----------------------------

def _acc_flag_to_flag(value: int) -> str:
    # ACC flag enum: 0=NO_FLAG,1=BLUE,2=YELLOW,3=BLACK,4=WHITE,5=CHECKERED,6=PENALTY,7=GREEN,8=ORANGE
    mapping = {
        0: Flag.NONE,
        1: Flag.BLUE,
        2: Flag.YELLOW,
        3: Flag.BLACK,
        4: Flag.WHITE,
        5: Flag.CHECKERED,
        6: Flag.PENALTY,
        7: Flag.GREEN,
        8: Flag.YELLOW,  # orange -> treat as yellow/caution
    }
    return mapping.get(value, Flag.NONE)


# ACC shared-memory layouts (packed to 4 bytes, matching the game's headers).
# IMPORTANT: the flag lives at byte 1224 in SPageFileGraphic (the old code read
# 1152, which is inside the carID array -> garbage/no flags).  The mapping sizes
# below (800 / 1588 bytes) are the exact sizes ACC creates.


def _acc_mapping_exists(name: str) -> bool:
    """Return True if a Windows named file mapping exists (without creating one)."""
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        k32.OpenFileMappingW.restype = ctypes.c_void_p
        k32.OpenFileMappingW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = k32.OpenFileMappingW(0x0004, 0, name)  # FILE_MAP_READ
        if handle:
            k32.CloseHandle(handle)
            return True
    except Exception:
        pass
    return False


def _build_acc_physics_struct():
    import ctypes
    from ctypes import c_int32, c_float

    class SPageFilePhysics(ctypes.LittleEndianStructure):
        _pack_ = 4
        _fields_ = [
            ("packetId", c_int32),
            ("gas", c_float),
            ("brake", c_float),
            ("fuel", c_float),
            ("gear", c_int32),
            ("rpms", c_int32),
            ("steerAngle", c_float),
            ("speedKmh", c_float),
            ("velocity", c_float * 3),
            ("accG", c_float * 3),
            ("wheelSlip", c_float * 4),
            ("wheelLoad", c_float * 4),
            ("wheelsPressure", c_float * 4),
            ("wheelAngularSpeed", c_float * 4),
            ("tyreWear", c_float * 4),
            ("tyreDirtyLevel", c_float * 4),
            ("tyreCoreTemperature", c_float * 4),
            ("camberRAD", c_float * 4),
            ("suspensionTravel", c_float * 4),
            ("drs", c_int32),
            ("tc", c_float),
            ("heading", c_float),
            ("pitch", c_float),
            ("roll", c_float),
            ("cgHeight", c_float),
            ("carDamage", c_float * 5),
            ("numberOfTyresOut", c_int32),
            ("pitLimiterOn", c_int32),
            ("abs", c_float),
            ("kersCharge", c_float),
            ("kersInput", c_float),
            ("autoShifterOn", c_int32),
            ("rideHeight", c_float * 2),
            ("turboBoost", c_float),
            ("ballast", c_float),
            ("airDensity", c_float),
        ]

    return SPageFilePhysics


def _build_acc_graphic_struct():
    import ctypes
    from ctypes import c_int32, c_float, c_wchar

    class SPageFileGraphic(ctypes.LittleEndianStructure):
        _pack_ = 4
        _fields_ = [
            ("packetId", c_int32),
            ("status", c_int32),
            ("session", c_int32),
            ("currentTime", c_wchar * 15),
            ("lastTime", c_wchar * 15),
            ("bestTime", c_wchar * 15),
            ("split", c_wchar * 15),
            ("completedLaps", c_int32),
            ("position", c_int32),
            ("iCurrentTime", c_int32),
            ("iLastTime", c_int32),
            ("iBestTime", c_int32),
            ("sessionTimeLeft", c_float),
            ("distanceTraveled", c_float),
            ("isInPit", c_int32),
            ("currentSectorIndex", c_int32),
            ("lastSectorTime", c_int32),
            ("numberOfLaps", c_int32),
            ("tyreCompound", c_wchar * 33),
            ("replayTimeMultiplier", c_float),
            ("normalizedCarPosition", c_float),
            ("activeCars", c_int32),
            ("carCoordinates", c_float * 3 * 60),
            ("carID", c_int32 * 60),
            ("playerCarID", c_int32),
            ("penaltyTime", c_float),
            ("flag", c_int32),                 # byte offset 1224
            ("penalty", c_int32),
            ("idealLineOn", c_int32),
            ("isInPitLane", c_int32),          # byte offset 1236
            ("surfaceGrip", c_float),
            ("mandatoryPitDone", c_int32),
            ("windSpeed", c_float),
            ("windDirection", c_float),
            ("isSetupMenuVisible", c_int32),
            ("mainDisplayIndex", c_int32),
            ("secondaryDisplayIndex", c_int32),
            ("TC", c_int32),
            ("TCCut", c_int32),
            ("EngineMap", c_int32),
            ("ABS", c_int32),
            ("fuelXLap", c_int32),
            ("rainLights", c_int32),
            ("flashingLights", c_int32),
            ("lightsStage", c_int32),
            ("exhaustTemperature", c_float),
            ("wiperLV", c_int32),
            ("DriverStintTotalTimeLeft", c_int32),
            ("DriverStintTimeLeft", c_int32),
            ("rainTyres", c_int32),
            ("sessionIndex", c_int32),
            ("usedFuel", c_float),
            ("deltaLapTime", c_wchar * 15),
            ("iDeltaLapTime", c_int32),
            ("estimatedLapTime", c_wchar * 15),
            ("iEstimatedLapTime", c_int32),
            ("isDeltaPositive", c_int32),
            ("iSplit", c_int32),
            ("isValidLap", c_int32),
            ("fuelEstimatedLaps", c_float),
            ("trackStatus", c_wchar * 33),
            ("missingMandatoryPits", c_int32),
            ("Clock", c_float),
            ("directionLightsLeft", c_int32),
            ("directionLightsRight", c_int32),
            ("GlobalYellow", c_int32),
            ("GlobalYellow1", c_int32),
            ("GlobalYellow2", c_int32),
            ("GlobalYellow3", c_int32),
            ("GlobalWhite", c_int32),
            ("GlobalGreen", c_int32),
            ("GlobalChequered", c_int32),
            ("GlobalRed", c_int32),
            ("mfdTyreSet", c_int32),
            ("mfdFuelToAdd", c_float),
            ("mfdTyrePressureLF", c_float),
            ("mfdTyrePressureRF", c_float),
            ("mfdTyrePressureLR", c_float),
            ("mfdTyrePressureRR", c_float),
            ("trackGripStatus", c_int32),
            ("rainIntensity", c_int32),
            ("rainIntensityIn10min", c_int32),
            ("rainIntensityIn30min", c_int32),
            ("currentTyreSet", c_int32),
            ("strategyTyreSet", c_int32),
            ("gapAhead", c_int32),
            ("gapBehind", c_int32),
        ]

    return SPageFileGraphic


_ACC_PHYSICS_STRUCT = None
_ACC_GRAPHIC_STRUCT = None


def _acc_physics_struct():
    global _ACC_PHYSICS_STRUCT
    if _ACC_PHYSICS_STRUCT is None:
        _ACC_PHYSICS_STRUCT = _build_acc_physics_struct()
    return _ACC_PHYSICS_STRUCT


def _acc_graphic_struct():
    global _ACC_GRAPHIC_STRUCT
    if _ACC_GRAPHIC_STRUCT is None:
        _ACC_GRAPHIC_STRUCT = _build_acc_graphic_struct()
    return _ACC_GRAPHIC_STRUCT


def _acc_track_status_to_flag(text: str) -> Optional[str]:
    mapping = {
        "GREEN": Flag.GREEN,
        "YELLOW": Flag.YELLOW,
        "YELLOW1": Flag.YELLOW,
        "YELLOW2": Flag.YELLOW,
        "YELLOW3": Flag.YELLOW,
        "SC": Flag.SC,
        "SAFETY CAR": Flag.SC,
        "SAFETY_CAR": Flag.SC,
        "VSC": Flag.VSC,
        "VIRTUAL SAFETY CAR": Flag.VSC,
        "FCY": Flag.YELLOW,
        "RED": Flag.RED,
        "WHITE": Flag.WHITE,
        "CHEQUERED": Flag.CHECKERED,
        "CHECKERED": Flag.CHECKERED,
        "BLACK": Flag.BLACK,
        "ORANGE": Flag.YELLOW,
        "NONE": Flag.NONE,
    }
    return mapping.get(text.strip().upper())


def _acc_resolve_flag(gfx: dict) -> str:
    """Combine ACC's per-car flag, track status string and global flags."""
    status_flag = _acc_track_status_to_flag(gfx.get("track_status", "")) or Flag.NONE

    # Global (session-wide) flags always win.
    if gfx.get("global_red"):
        return Flag.RED
    if gfx.get("global_chequered"):
        return Flag.CHECKERED
    if (gfx.get("global_yellow") or gfx.get("global_yellow1")
            or gfx.get("global_yellow2") or gfx.get("global_yellow3")):
        return Flag.YELLOW
    if gfx.get("global_white"):
        return Flag.WHITE

    # Safety car / VSC from the track status string.
    if status_flag in (Flag.SC, Flag.VSC):
        return status_flag

    # Per-car flag (blue, yellow, black, white, checkered, penalty, green...).
    car_flag = _acc_flag_to_flag(gfx.get("flag", 0))
    if car_flag != Flag.NONE:
        return car_flag

    if status_flag != Flag.NONE:
        return status_flag
    if gfx.get("global_green"):
        return Flag.GREEN
    return Flag.NONE


class ACCTelemetrySource:
    """
    Reads ACC shared memory on Windows.

    Mapping sizes are exact: physics = 800 bytes, graphics = 1588 bytes.
    See _build_acc_graphic_struct() for the real field offsets.
    """

    PHYSICS_MAP_NAME = "Local\\acpmf_physics"
    GRAPHICS_MAP_NAME = "Local\\acpmf_graphics"
    PHYSICS_MAP_SIZE = 800
    GRAPHICS_MAP_SIZE = 1588

    def __init__(self):
        self.state = RaceState()
        self._physics_mm = None
        self._graphics_mm = None
        self._last_ok = 0.0
        self._last_flag_log: Optional[tuple] = None
        self._next_open_attempt = 0.0

    def _open_maps(self):
        import mmap
        now = time.monotonic()
        if self._physics_mm is not None and self._graphics_mm is not None:
            return
        if now < self._next_open_attempt:
            return
        self._next_open_attempt = now + 0.5
        if self._physics_mm is None and _acc_mapping_exists(self.PHYSICS_MAP_NAME):
            try:
                self._physics_mm = mmap.mmap(-1, self.PHYSICS_MAP_SIZE, tagname=self.PHYSICS_MAP_NAME)
            except Exception:
                self._physics_mm = None
        if self._graphics_mm is None and _acc_mapping_exists(self.GRAPHICS_MAP_NAME):
            try:
                self._graphics_mm = mmap.mmap(-1, self.GRAPHICS_MAP_SIZE, tagname=self.GRAPHICS_MAP_NAME)
            except Exception:
                self._graphics_mm = None

    def _close_maps(self):
        for attr in ("_physics_mm", "_graphics_mm"):
            mm = getattr(self, attr)
            if mm is not None:
                try:
                    mm.close()
                except Exception:
                    pass
                setattr(self, attr, None)

    def _read_physics(self) -> Optional[dict]:
        try:
            import ctypes
            self._open_maps()
            if self._physics_mm is None:
                return None
            struct_cls = _acc_physics_struct()
            size = ctypes.sizeof(struct_cls)
            self._physics_mm.seek(0)
            raw = self._physics_mm.read(size)
            if len(raw) < size:
                return None
            buf = struct_cls.from_buffer_copy(raw)
            return {
                "packetId": int(buf.packetId),
                "pitLimiterOn": int(buf.pitLimiterOn),
                "speedKmh": float(buf.speedKmh),
                "gear": int(buf.gear),
            }
        except Exception:
            return None

    def _read_graphics(self) -> Optional[dict]:
        try:
            import ctypes
            self._open_maps()
            if self._graphics_mm is None:
                return None
            struct_cls = _acc_graphic_struct()
            size = ctypes.sizeof(struct_cls)
            self._graphics_mm.seek(0)
            raw = self._graphics_mm.read(size)
            if len(raw) < size:
                return None
            buf = struct_cls.from_buffer_copy(raw)

            flag_val = int(buf.flag)
            if flag_val < 0 or flag_val > 8:
                flag_val = 0

            return {
                "packetId": int(buf.packetId),
                "status": int(buf.status),
                "session": int(buf.session),
                "isInPit": int(buf.isInPit),
                "isInPitLane": int(buf.isInPitLane),
                "flag": flag_val,
                "track_status": str(buf.trackStatus).split("\x00", 1)[0],
                "global_yellow": int(buf.GlobalYellow),
                "global_yellow1": int(buf.GlobalYellow1),
                "global_yellow2": int(buf.GlobalYellow2),
                "global_yellow3": int(buf.GlobalYellow3),
                "global_white": int(buf.GlobalWhite),
                "global_green": int(buf.GlobalGreen),
                "global_chequered": int(buf.GlobalChequered),
                "global_red": int(buf.GlobalRed),
            }
        except Exception:
            return None

    def poll_once(self):
        phys = self._read_physics()
        gfx = self._read_graphics()

        if phys is None and gfx is None:
            # No shared memory available
            if self._last_ok and (time.monotonic() - self._last_ok) > 2.0:
                self.state.game_active = False
                self.state.pit_limiter = False
                self.state.flag = Flag.NONE
                self.state.in_pit_lane = False
            return

        self._last_ok = time.monotonic()

        if gfx is not None:
            status = gfx.get("status", 0)
            # ACC_STATUS: 0=OFF, 1=REPLAY, 2=LIVE, 3=PAUSE
            self.state.game_active = status in (2, 3)
            if not self.state.game_active:
                self.state.pit_limiter = False
                self.state.flag = Flag.NONE
                self.state.in_pit_lane = False
                return

            self.state.in_pit_lane = gfx.get("isInPitLane", 0) == 1
            self.state.flag = _acc_resolve_flag(gfx)

            key = (gfx.get("flag"), gfx.get("track_status"), gfx.get("global_red"),
                   gfx.get("global_yellow"), gfx.get("global_green"),
                   gfx.get("global_chequered"), gfx.get("global_white"))
            if key != self._last_flag_log:
                self._last_flag_log = key
                print(f"[ACC] raw flag={gfx.get('flag')} trackStatus={gfx.get('track_status')!r} "
                      f"global(y={gfx.get('global_yellow')} w={gfx.get('global_white')} "
                      f"g={gfx.get('global_green')} c={gfx.get('global_chequered')} r={gfx.get('global_red')}) "
                      f"-> {self.state.flag}")
        elif phys is not None:
            self.state.game_active = True

        if phys is not None:
            self.state.pit_limiter = phys.get("pitLimiterOn", 0) == 1

    async def run(self, stop_event: asyncio.Event):
        print("[ACC] Reading ACC shared memory (Local\\acpmf_physics / acpmf_graphics)")
        print("[ACC] Make sure Assetto Corsa Competizione is running.")
        last_log = 0.0
        while not stop_event.is_set():
            try:
                self.poll_once()
            except Exception as e:
                print(f"[ACC] poll error: {e}")
            now = time.monotonic()
            if now - last_log > 5.0:
                last_log = now
                if self.state.game_active:
                    print(f"[ACC] state: flag={self.state.flag} pit_limiter={self.state.pit_limiter} in_pit={self.state.in_pit_lane}")
                else:
                    print("[ACC] waiting for ACC session...")
            await asyncio.sleep(0.05)  # 20Hz poll
        self._close_maps()

# -----------------------------
# Assetto Corsa (original) shared memory source (Windows)
# -----------------------------

_AC_GRAPHIC_STRUCT = None


def _build_ac_graphic_struct():
    import ctypes
    from ctypes import c_int32, c_float, c_wchar

    class SPageFileGraphicAC(ctypes.LittleEndianStructure):
        _pack_ = 4
        _fields_ = [
            ("packetId", c_int32),
            ("status", c_int32),
            ("session", c_int32),
            ("currentTime", c_wchar * 15),
            ("lastTime", c_wchar * 15),
            ("bestTime", c_wchar * 15),
            ("split", c_wchar * 15),
            ("completedLaps", c_int32),
            ("position", c_int32),
            ("iCurrentTime", c_int32),
            ("iLastTime", c_int32),
            ("iBestTime", c_int32),
            ("sessionTimeLeft", c_float),
            ("distanceTraveled", c_float),
            ("isInPit", c_int32),
            ("currentSectorIndex", c_int32),
            ("lastSectorTime", c_int32),
            ("numberOfLaps", c_int32),
            ("tyreCompound", c_wchar * 33),
            ("replayTimeMultiplier", c_float),
            ("normalizedCarPosition", c_float),
            ("carCoordinates", c_float * 3),
            ("penaltyTime", c_float),
            ("flag", c_int32),
            ("idealLineOn", c_int32),
            ("isInPitLane", c_int32),
            ("surfaceGrip", c_float),
        ]

    return SPageFileGraphicAC


def _ac_graphic_struct():
    global _AC_GRAPHIC_STRUCT
    if _AC_GRAPHIC_STRUCT is None:
        _AC_GRAPHIC_STRUCT = _build_ac_graphic_struct()
    return _AC_GRAPHIC_STRUCT


def _ac_flag_to_flag(value: int) -> str:
    # Assetto Corsa flag enum: 0 none, 1 blue, 2 yellow, 3 black, 4 white, 5 checkered, 6 penalty
    mapping = {
        0: Flag.NONE,
        1: Flag.BLUE,
        2: Flag.YELLOW,
        3: Flag.BLACK,
        4: Flag.WHITE,
        5: Flag.CHECKERED,
        6: Flag.PENALTY,
    }
    return mapping.get(value, Flag.NONE)


class ACTelemetrySource:
    """Reads Assetto Corsa (original) shared memory on Windows."""

    PHYSICS_MAP_NAME = "Local\\acpmf_physics"
    GRAPHICS_MAP_NAME = "Local\\acpmf_graphics"

    def __init__(self):
        self.state = RaceState()
        self._physics_mm = None
        self._graphics_mm = None
        self._last_ok = 0.0
        self._last_flag_log = None
        self._next_open_attempt = 0.0

    def _sizes(self):
        import ctypes
        return ctypes.sizeof(_acc_physics_struct()), ctypes.sizeof(_ac_graphic_struct())

    def _open_maps(self):
        import mmap
        now = time.monotonic()
        if self._physics_mm is not None and self._graphics_mm is not None:
            return
        if now < self._next_open_attempt:
            return
        self._next_open_attempt = now + 0.5
        phys_size, gfx_size = self._sizes()
        if self._physics_mm is None and _acc_mapping_exists(self.PHYSICS_MAP_NAME):
            try:
                self._physics_mm = mmap.mmap(-1, phys_size, tagname=self.PHYSICS_MAP_NAME)
            except Exception:
                self._physics_mm = None
        if self._graphics_mm is None and _acc_mapping_exists(self.GRAPHICS_MAP_NAME):
            try:
                self._graphics_mm = mmap.mmap(-1, gfx_size, tagname=self.GRAPHICS_MAP_NAME)
            except Exception:
                self._graphics_mm = None

    def _close_maps(self):
        for attr in ("_physics_mm", "_graphics_mm"):
            mm = getattr(self, attr)
            if mm is not None:
                try:
                    mm.close()
                except Exception:
                    pass
                setattr(self, attr, None)

    def _read_physics(self):
        try:
            import ctypes
            self._open_maps()
            if self._physics_mm is None:
                return None
            struct_cls = _acc_physics_struct()
            size = ctypes.sizeof(struct_cls)
            self._physics_mm.seek(0)
            raw = self._physics_mm.read(size)
            if len(raw) < size:
                return None
            buf = struct_cls.from_buffer_copy(raw)
            return {
                "packetId": int(buf.packetId),
                "pitLimiterOn": int(buf.pitLimiterOn),
                "speedKmh": float(buf.speedKmh),
            }
        except Exception:
            return None

    def _read_graphics(self):
        try:
            import ctypes
            self._open_maps()
            if self._graphics_mm is None:
                return None
            struct_cls = _ac_graphic_struct()
            size = ctypes.sizeof(struct_cls)
            self._graphics_mm.seek(0)
            raw = self._graphics_mm.read(size)
            if len(raw) < size:
                return None
            buf = struct_cls.from_buffer_copy(raw)
            flag_val = int(buf.flag)
            if flag_val < 0 or flag_val > 6:
                flag_val = 0
            return {
                "packetId": int(buf.packetId),
                "status": int(buf.status),
                "isInPit": int(buf.isInPit),
                "isInPitLane": int(buf.isInPitLane),
                "flag": flag_val,
            }
        except Exception:
            return None

    def poll_once(self):
        phys = self._read_physics()
        gfx = self._read_graphics()
        if phys is None and gfx is None:
            if self._last_ok and (time.monotonic() - self._last_ok) > 2.0:
                self.state.game_active = False
                self.state.pit_limiter = False
                self.state.flag = Flag.NONE
                self.state.in_pit_lane = False
            return

        self._last_ok = time.monotonic()
        if gfx is not None:
            status = gfx.get("status", 0)
            # AC_STATUS: 0=OFF, 1=REPLAY, 2=LIVE, 3=PAUSE
            self.state.game_active = status in (2, 3)
            if not self.state.game_active:
                self.state.pit_limiter = False
                self.state.flag = Flag.NONE
                self.state.in_pit_lane = False
                return
            self.state.in_pit_lane = gfx.get("isInPitLane", 0) == 1
            self.state.flag = _ac_flag_to_flag(gfx.get("flag", 0))
            key = (gfx.get("flag"), gfx.get("isInPitLane"))
            if key != self._last_flag_log:
                self._last_flag_log = key
                print(f"[AC] flag={gfx.get('flag')} isInPitLane={gfx.get('isInPitLane')} -> {self.state.flag}")
        elif phys is not None:
            self.state.game_active = True

        if phys is not None:
            self.state.pit_limiter = phys.get("pitLimiterOn", 0) == 1

    async def run(self, stop_event: asyncio.Event):
        print("[AC] Reading Assetto Corsa shared memory (Local\\acpmf_physics / acpmf_graphics)")
        print("[AC] Make sure Assetto Corsa is running.")
        last_log = 0.0
        while not stop_event.is_set():
            try:
                self.poll_once()
            except Exception as e:
                print(f"[AC] poll error: {e}")
            now = time.monotonic()
            if now - last_log > 5.0:
                last_log = now
                if self.state.game_active:
                    print(f"[AC] state: flag={self.state.flag} pit_limiter={self.state.pit_limiter} in_pit={self.state.in_pit_lane}")
                else:
                    print("[AC] waiting for Assetto Corsa session...")
            await asyncio.sleep(0.05)  # 20Hz poll
        self._close_maps()


# -----------------------------
# iRacing shared memory source (Windows)
# -----------------------------

# iRacing SessionFlags bits (irsdk_Flags)
IRACING_FLAG_CHECKERED = 0x00000001
IRACING_FLAG_WHITE = 0x00000002
IRACING_FLAG_GREEN = 0x00000004
IRACING_FLAG_YELLOW = 0x00000008
IRACING_FLAG_RED = 0x00000010
IRACING_FLAG_BLUE = 0x00000020
IRACING_FLAG_YELLOW_WAVING = 0x00000100
IRACING_FLAG_CAUTION = 0x00004000
IRACING_FLAG_CAUTION_WAVING = 0x00008000
IRACING_FLAG_BLACK = 0x00010000
IRACING_FLAG_DISQUALIFY = 0x00020000
IRACING_ENGINE_WARNING_PIT_LIMITER = 0x0010


def _iracing_flags_to_flag(flags: int, session_state: int) -> str:
    if flags & IRACING_FLAG_RED:
        return Flag.RED
    if flags & (IRACING_FLAG_BLACK | IRACING_FLAG_DISQUALIFY):
        return Flag.BLACK
    if flags & IRACING_FLAG_CHECKERED:
        return Flag.CHECKERED
    if flags & (IRACING_FLAG_CAUTION | IRACING_FLAG_CAUTION_WAVING):
        return Flag.SC
    if flags & (IRACING_FLAG_YELLOW | IRACING_FLAG_YELLOW_WAVING):
        return Flag.YELLOW
    if flags & IRACING_FLAG_BLUE:
        return Flag.BLUE
    if flags & IRACING_FLAG_WHITE:
        return Flag.WHITE
    if flags & IRACING_FLAG_GREEN:
        return Flag.GREEN
    if session_state == 5:  # irsdk_checkered session state
        return Flag.CHECKERED
    return Flag.NONE


class IRacingTelemetrySource:
    """Reads live iRacing telemetry from Local\\IRSDKMemMapFileName."""

    MAP_NAME = "Local\\IRSDKMemMapFileName"
    HEADER_SIZE = 112
    VAR_STRIDE_NEW = 144
    VAR_NAME_OFFSET_NEW = 16
    VAR_STRIDE_OLD = 140
    VAR_NAME_OFFSET_OLD = 12
    TARGET_VARS = ("SessionFlags", "EngineWarnings", "SessionState", "IsOnTrack", "IsOnTrackCar")

    def __init__(self):
        self.state = RaceState()
        self._handle = None
        self._view = None
        self._vars = {}
        self._var_stride = self.VAR_STRIDE_NEW
        self._var_name_offset = self.VAR_NAME_OFFSET_NEW
        self._layout_key = None
        self._last_ok = 0.0
        self._next_var_refresh = 0.0
        self._last_log_state = None

    def _open(self) -> bool:
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            k32.OpenFileMappingW.restype = ctypes.c_void_p
            k32.OpenFileMappingW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
            k32.MapViewOfFile.restype = ctypes.c_void_p
            k32.MapViewOfFile.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_size_t]
            k32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            handle = k32.OpenFileMappingW(0x0004, 0, self.MAP_NAME)  # FILE_MAP_READ
            if not handle:
                return False
            view = k32.MapViewOfFile(handle, 0x0004, 0, 0, 0)
            if not view:
                k32.CloseHandle(handle)
                return False
            self._handle = handle
            self._view = int(view)
            return True
        except Exception:
            self._handle = None
            self._view = None
            return False

    def _close(self):
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            k32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            if self._view:
                k32.UnmapViewOfFile(self._view)
            if self._handle:
                k32.CloseHandle(self._handle)
        except Exception:
            pass
        self._view = None
        self._handle = None
        self._vars = {}
        self._layout_key = None

    def _read(self, offset: int, size: int) -> bytes:
        if not self._view or offset < 0 or size <= 0:
            return b""
        try:
            import ctypes
            return ctypes.string_at(self._view + int(offset), int(size))
        except Exception:
            return b""

    def _reset_state(self):
        self.state.game_active = False
        self.state.pit_limiter = False
        self.state.flag = Flag.NONE
        self.state.in_pit_lane = False

    def _scan_vars(self, num_vars: int, var_header_offset: int, stride: int, name_off: int) -> dict:
        raw = self._read(var_header_offset, num_vars * stride)
        if len(raw) < num_vars * stride:
            return {}
        found = {}
        for i in range(num_vars):
            base = i * stride
            vtype, voffset, _count = struct.unpack_from("<3i", raw, base)
            name = raw[base + name_off:base + name_off + 32].split(b"\x00", 1)[0].decode("ascii", "ignore")
            if name in self.TARGET_VARS:
                found[name] = (vtype, voffset)
        return found

    def _refresh_vars(self, num_vars: int, var_header_offset: int):
        found = self._scan_vars(num_vars, var_header_offset, self.VAR_STRIDE_NEW, self.VAR_NAME_OFFSET_NEW)
        if found:
            self._vars = found
            self._var_stride = self.VAR_STRIDE_NEW
            self._var_name_offset = self.VAR_NAME_OFFSET_NEW
            return
        found = self._scan_vars(num_vars, var_header_offset, self.VAR_STRIDE_OLD, self.VAR_NAME_OFFSET_OLD)
        if found:
            self._vars = found
            self._var_stride = self.VAR_STRIDE_OLD
            self._var_name_offset = self.VAR_NAME_OFFSET_OLD
            return
        self._vars = {}

    def _read_var(self, row: bytes, var: tuple):
        vtype, voffset = var
        size = {0: 1, 1: 1, 2: 4, 3: 4, 4: 4, 5: 8}.get(vtype, 4)
        if voffset < 0 or voffset + size > len(row):
            return None
        raw = row[voffset:voffset + size]
        if vtype == 4:
            return struct.unpack("<f", raw)[0]
        if vtype == 5:
            return struct.unpack("<d", raw)[0]
        if vtype == 2:
            return struct.unpack("<i", raw)[0]
        if vtype == 3:
            return struct.unpack("<I", raw)[0]
        if vtype == 1:
            return raw[0] != 0
        return raw[0]

    def _best_buffer(self, hdr_raw: bytes, num_buf: int):
        """Return (slot_index, tick, byte_offset) for the live telemetry row."""
        num_buf = max(1, min(4, num_buf))
        # Current SDK header: curBuf at offset 44; varBuf[i] is 16 bytes at 48 + i*16
        # (tickCount, bufOffset, tickCountBegin, pad).
        cur_buf = hdr_raw[44] if len(hdr_raw) > 44 else 0
        if 0 <= cur_buf < num_buf and 48 + cur_buf * 16 + 12 <= len(hdr_raw):
            tick, boff, _begin = struct.unpack_from("<3i", hdr_raw, 48 + cur_buf * 16)
            if 0 < boff < 64 * 1024 * 1024 and tick >= 0:
                return (cur_buf, tick, boff)
        best = None
        if 48 + num_buf * 16 <= len(hdr_raw):
            for i in range(num_buf):
                tick, boff, _begin = struct.unpack_from("<3i", hdr_raw, 48 + i * 16)
                if 0 < boff < 64 * 1024 * 1024 and tick >= 0:
                    if best is None or tick > best[1]:
                        best = (i, tick, boff)
        if best is not None:
            return best
        # Older SDK: irsdk_varBuf is 12 bytes.
        if 48 + num_buf * 12 <= len(hdr_raw):
            for i in range(num_buf):
                tick, boff = struct.unpack_from("<2i", hdr_raw, 48 + i * 12)
                if 0 < boff < 64 * 1024 * 1024 and tick >= 0:
                    if best is None or tick > best[1]:
                        best = (i, tick, boff)
        return best

    def poll_once(self):
        now = time.monotonic()
        if self._view is None and not self._open():
            if self._last_ok and now - self._last_ok > 2.0:
                self._reset_state()
            return

        hdr_raw = self._read(0, self.HEADER_SIZE)
        if len(hdr_raw) < 40:
            self._close()
            return
        fields = struct.unpack_from("<10i", hdr_raw, 0)
        _ver, status, _tick_rate, _sess_upd, _sess_len, _sess_off, num_vars, var_off, num_buf, buf_len = fields
        connected = bool(status & 1) and 0 < num_vars <= 4096 and var_off > 0 and buf_len > 0
        if not connected:
            if self._last_ok and now - self._last_ok > 2.0:
                self._reset_state()
            return

        key = (num_vars, var_off, buf_len)
        if key != self._layout_key or (not self._vars and now >= self._next_var_refresh):
            self._refresh_vars(num_vars, var_off)
            self._layout_key = key
            self._next_var_refresh = now + 2.0
        if not self._vars:
            return

        num_buf = max(1, min(4, num_buf))
        selected = self._best_buffer(hdr_raw, num_buf)
        if selected is None:
            return
        slot, tick, buf_off = selected
        row = self._read(buf_off, buf_len)
        if len(row) < buf_len:
            return
        # Torn-read check: if a new write started while copying, tickCountBegin
        # no longer matches the completed tickCount we selected.
        check = self._read(48 + slot * 16, 12)
        if len(check) == 12 and 48 + slot * 16 + 12 <= len(hdr_raw):
            saved_tick, _boff, begin_tick = struct.unpack("<3i", check)
            if saved_tick != tick or begin_tick != tick:
                return

        values = {name: self._read_var(row, var) for name, var in self._vars.items()}
        if all(v is None for v in values.values()):
            return

        flags = int(values.get("SessionFlags") or 0) & 0xFFFFFFFF
        warnings = int(values.get("EngineWarnings") or 0) & 0xFFFFFFFF
        session_state = values.get("SessionState")
        if session_state is None:
            session_state = 4
        session_state = int(session_state or 0)
        is_on_track = values.get("IsOnTrack")
        if is_on_track is None:
            is_on_track = values.get("IsOnTrackCar")

        self._last_ok = now
        on_track = True if is_on_track is None else bool(is_on_track)
        self.state.game_active = (session_state != 0) and on_track
        if not self.state.game_active:
            self.state.flag = Flag.NONE
            self.state.pit_limiter = False
            return

        self.state.flag = _iracing_flags_to_flag(flags, session_state)
        self.state.pit_limiter = bool(warnings & IRACING_ENGINE_WARNING_PIT_LIMITER)
        self.state.in_pit_lane = False

        log_key = (flags, session_state, self.state.pit_limiter)
        if log_key != self._last_log_state:
            self._last_log_state = log_key
            print(f"[IRACING] flags=0x{flags:08x} state={session_state} -> flag={self.state.flag} pit_limiter={self.state.pit_limiter}")

    async def run(self, stop_event: asyncio.Event):
        print("[IRACING] Reading iRacing shared memory (Local\\IRSDKMemMapFileName)")
        print("[IRACING] Make sure iRacing is running and you are in a session.")
        last_log = 0.0
        while not stop_event.is_set():
            try:
                self.poll_once()
            except Exception as e:
                print(f"[IRACING] poll error: {e}")
            now = time.monotonic()
            if now - last_log > 5.0:
                last_log = now
                if self.state.game_active:
                    print(f"[IRACING] state: flag={self.state.flag} pit_limiter={self.state.pit_limiter}")
                else:
                    print("[IRACING] waiting for iRacing session...")
            await asyncio.sleep(0.05)  # 20Hz poll
        self._close()


# -----------------------------
# Automobilista 2 / Project CARS 2 UDP source
# -----------------------------

# Project CARS 2 / AMS2 UDP protocol (packet type 0 telemetry, 3 timings, 4 game state).
AMS2_TELEMETRY_CAR_FLAGS_OFFSET = 17
AMS2_CAR_FLAG_SPEED_LIMITER = 1 << 3
AMS2_TIMINGS_LOCAL_INDEX_OFFSET = 1057
AMS2_TIMINGS_PARTICIPANTS_OFFSET = 33
AMS2_TIMINGS_PARTICIPANT_SIZE = 32
AMS2_GAME_STATE_OFFSET = 14


def _ams2_flag_colour_to_flag(colour: int) -> str:
    # Flag colours (sHighestFlagColour): 0 none, 1 green, 2 blue, 3/4 white, 5 red,
    # 6/7 yellow, 8 black & white, 9 black/orange, 10 black, 11 chequered
    mapping = {
        0: Flag.NONE,
        1: Flag.GREEN,
        2: Flag.BLUE,
        3: Flag.WHITE,
        4: Flag.WHITE,
        5: Flag.RED,
        6: Flag.YELLOW,
        7: Flag.YELLOW,
        8: Flag.BLACK,
        9: Flag.YELLOW,
        10: Flag.BLACK,
        11: Flag.CHECKERED,
    }
    return mapping.get(colour, Flag.NONE)


class AMS2TelemetrySource:
    """Reads Automobilista 2 / Project CARS 2 UDP telemetry (default port 5606)."""

    def __init__(self, host: str = "0.0.0.0", port: int = 5606):
        self.host = host
        self.port = port
        self.state = RaceState()
        self._last_packet_time = 0.0
        self._last_log_state = None

    def feed_packet(self, data: bytes):
        if len(data) < 12:
            return
        packet_type = data[10]
        now = time.monotonic()

        if packet_type == 0:  # telemetry
            if len(data) < 18:
                return
            car_flags = data[AMS2_TELEMETRY_CAR_FLAGS_OFFSET]
            self.state.pit_limiter = bool(car_flags & AMS2_CAR_FLAG_SPEED_LIMITER)
            self.state.game_active = True
            self._last_packet_time = now
            self._log_if_changed()
            return

        if packet_type == 3:  # timings: per-participant flags
            if len(data) < AMS2_TIMINGS_LOCAL_INDEX_OFFSET + 2:
                return
            local_idx = struct.unpack_from("<H", data, AMS2_TIMINGS_LOCAL_INDEX_OFFSET)[0]
            off = AMS2_TIMINGS_PARTICIPANTS_OFFSET + local_idx * AMS2_TIMINGS_PARTICIPANT_SIZE
            if off + AMS2_TIMINGS_PARTICIPANT_SIZE > len(data):
                return
            highest = data[off + 16]
            pit_schedule = data[off + 17]
            race_state = data[off + 20] & 0x7F
            colour = highest >> 2
            flag = _ams2_flag_colour_to_flag(colour)
            if flag == Flag.NONE:
                if race_state == 3:  # finished
                    flag = Flag.CHECKERED
                elif race_state == 4:  # disqualified
                    flag = Flag.BLACK
            self.state.flag = flag
            pit_mode = pit_schedule & 0x07
            self.state.in_pit_lane = pit_mode in (1, 2, 3)
            self.state.game_active = True
            self._last_packet_time = now
            self._log_if_changed()
            return

        if packet_type == 4:  # game state
            if len(data) <= AMS2_GAME_STATE_OFFSET:
                return
            gs = data[AMS2_GAME_STATE_OFFSET]
            # GAME_INGAME_PLAYING = 2, GAME_INGAME_PAUSED = 3
            if gs in (0, 1, 6, 7):
                self.state.game_active = False
                self.state.flag = Flag.NONE
                self.state.pit_limiter = False
                self.state.in_pit_lane = False
            elif gs in (2, 3):
                self.state.game_active = True
            self._last_packet_time = now
            self._log_if_changed()

    def _log_if_changed(self):
        key = (self.state.flag, self.state.pit_limiter, self.state.game_active, self.state.in_pit_lane)
        if key != self._last_log_state:
            self._last_log_state = key
            if self.state.game_active:
                print(f"[AMS2] state: flag={self.state.flag} pit_limiter={self.state.pit_limiter} in_pit={self.state.in_pit_lane}")

    async def run(self, stop_event: asyncio.Event):
        loop = asyncio.get_running_loop()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((self.host, self.port))
        except OSError as e:
            print(f"[AMS2] ERROR: Could not bind UDP {self.host}:{self.port} - {e}")
            print(f"[AMS2] Make sure no other app is using port {self.port}.")
            return
        sock.setblocking(False)
        print(f"[AMS2] Listening for AMS2 / Project CARS 2 UDP telemetry on {self.host}:{self.port}")
        print(f"[AMS2] In AMS2: Options > System > UDP Protocol Version = Project CARS 2, UDP Frequency = 1, UDP Port = {self.port}")
        while not stop_event.is_set():
            try:
                data = await asyncio.wait_for(loop.sock_recv(sock, 4096), timeout=0.5)
                self.feed_packet(data)
            except asyncio.TimeoutError:
                if self._last_packet_time and (time.monotonic() - self._last_packet_time) > 5.0:
                    if self.state.game_active:
                        print("[AMS2] No telemetry for 5s - waiting for game...")
                    self.state.game_active = False
                    self.state.pit_limiter = False
                    self.state.flag = Flag.NONE
                    self.state.in_pit_lane = False
            except Exception as e:
                print(f"[AMS2] UDP receive error: {e}")
                await asyncio.sleep(0.2)
        sock.close()

# -----------------------------
# Manual / keyboard control
# -----------------------------

MANUAL_HELP = """
Manual controls (press key, then Enter not needed):
  G = Green flag          Y = Yellow flag
  R = Red flag            B = Blue flag
  W = White flag          K = Black flag
  S = Safety Car          V = VSC
  C = Checkered           N = No flag (clear)
  P = Toggle PIT LIMITER  Q = Quit
  [ / ] = Brightness down / up (also web slider)
"""


async def keyboard_loop(renderer: RaceLEDRenderer, stop_event: asyncio.Event, state: RaceState, enable_manual: bool = True, led: TapoLED | None = None):
    """Windows-friendly keyboard reader. Runs in a thread to avoid blocking."""
    if not enable_manual:
        return
    if os.name != "nt":
        # simple stdin fallback
        return

    print(MANUAL_HELP)

    def read_keys():
        import msvcrt
        while not stop_event.is_set():
            try:
                if msvcrt.kbhit():
                    ch = msvcrt.getwch()
                    if not ch:
                        continue
                    yield ch.lower()
                else:
                    time.sleep(0.05)
            except Exception:
                time.sleep(0.1)

    loop = asyncio.get_running_loop()
    import queue
    q: queue.Queue[str] = queue.Queue()

    def producer():
        import msvcrt
        while not stop_event.is_set():
            try:
                if msvcrt.kbhit():
                    ch = msvcrt.getwch()
                    if ch:
                        q.put(ch.lower())
                else:
                    time.sleep(0.05)
            except Exception:
                time.sleep(0.1)

    import threading
    t = threading.Thread(target=producer, daemon=True)
    t.start()

    while not stop_event.is_set():
        try:
            ch = await loop.run_in_executor(None, lambda: q.get(timeout=0.2))
        except Exception:
            continue

        if ch == 'q':
            print("[KEY] Quit requested.")
            stop_event.set()
            return
        elif ch == 'g':
            state.flag = Flag.GREEN; state.game_active = True; print("[KEY] Flag -> GREEN")
        elif ch == 'y':
            state.flag = Flag.YELLOW; state.game_active = True; print("[KEY] Flag -> YELLOW")
        elif ch == 'r':
            state.flag = Flag.RED; state.game_active = True; print("[KEY] Flag -> RED")
        elif ch == 'b':
            state.flag = Flag.BLUE; state.game_active = True; print("[KEY] Flag -> BLUE")
        elif ch == 'w':
            state.flag = Flag.WHITE; state.game_active = True; print("[KEY] Flag -> WHITE")
        elif ch == 'k':
            state.flag = Flag.BLACK; state.game_active = True; print("[KEY] Flag -> BLACK")
        elif ch == 's':
            state.flag = Flag.SC; state.game_active = True; print("[KEY] Flag -> SAFETY CAR")
        elif ch == 'v':
            state.flag = Flag.VSC; state.game_active = True; print("[KEY] Flag -> VSC")
        elif ch == 'c':
            state.flag = Flag.CHECKERED; state.game_active = True; print("[KEY] Flag -> CHECKERED")
        elif ch == 'n':
            state.flag = Flag.NONE; state.game_active = True; print("[KEY] Flag -> NONE")
        elif ch == 'p':
            state.pit_limiter = not state.pit_limiter; state.game_active = True
            print(f"[KEY] Pit limiter -> {'ON' if state.pit_limiter else 'OFF'}")
        elif ch in ('[', '-', '_') and led is not None:
            led.set_master_brightness(led.master_brightness - 5)
            print(f"[KEY] Brightness -> {led.master_brightness}%")
            continue
        elif ch in (']', '=', '+') and led is not None:
            led.set_master_brightness(led.master_brightness + 5)
            print(f"[KEY] Brightness -> {led.master_brightness}%")
            continue
        else:
            continue

        renderer.update_state(state)



# -----------------------------
# Tiny web UI (brightness slider)
# -----------------------------

def _brightness_html() -> str:
    return """<!doctype html>
<html>
<head>
  <meta charset='utf-8' />
  <meta name='viewport' content='width=device-width, initial-scale=1' />
  <title>Tapo Race LED</title>
  <style>
    body { font-family: system-ui, Arial, sans-serif; background:#111; color:#eee; margin:0; padding:24px; }
    .card { max-width:560px; margin:30px auto; background:#1b1b1b; border-radius:16px; padding:24px; box-shadow:0 10px 30px rgba(0,0,0,.35); }
    h1 { margin:0 0 8px; font-size:22px; } h2 { margin:18px 0 8px; font-size:16px; color:#ddd; }
    p { color:#bbb; margin-top:0; }
    .row { display:flex; align-items:center; gap:16px; }
    input[type=range] { width:100%; }
    .val { min-width:54px; font-size:20px; font-weight:700; text-align:right; }
    .status { margin-top:16px; font-size:13px; color:#9ad; min-height:20px; }
    .pill { display:inline-block; padding:4px 10px; border-radius:999px; background:#222; margin-right:8px; font-size:12px; }
    .btn { background:#2a2a2a; color:#eee; border:1px solid #444; padding:8px 12px; border-radius:10px; cursor:pointer; margin:4px 6px 4px 0; }
    .btn:hover { background:#3a3a3a; }
    .btn.primary { background:#1f6feb; border-color:#1f6feb; }
    .swatch { width:28px; height:28px; border-radius:8px; border:1px solid #555; display:inline-block; cursor:pointer; margin:4px; vertical-align:middle; }
    .color-row { display:flex; align-items:center; gap:10px; flex-wrap:wrap; margin-top:8px; }
    input[type=color] { width:56px; height:40px; border:none; background:none; padding:0; cursor:pointer; }
  </style>
</head>
<body>
  <div class='card'>
    <h1>Tapo L900 Race LED</h1>
    <p>Control brightness and pick any color. Use "Auto (Race mode)" to return to flags/pit limiter.</p>

    <h2>Brightness</h2>
    <div class='row'>
      <input id='b' type='range' min='1' max='100' value='100' />
      <div class='val' id='v'>100%</div>
    </div>

    <h2>Manual Color</h2>
    <div class='color-row'>
      <input id='cp' type='color' value='#00ff55' />
      <button class='btn primary' id='apply'>Apply Color</button>
      <button class='btn' id='auto'>Auto (Race mode)</button>
    </div>
    <div class='color-row' style='margin-top:10px;'>
      <span class='swatch' data-h='0' data-s='100' data-b='100' style='background:#ff0000' title='Red'></span>
      <span class='swatch' data-h='30' data-s='100' data-b='100' style='background:#ff7a00' title='Orange'></span>
      <span class='swatch' data-h='50' data-s='100' data-b='100' style='background:#ffd000' title='Yellow'></span>
      <span class='swatch' data-h='120' data-s='100' data-b='100' style='background:#00ff44' title='Green'></span>
      <span class='swatch' data-h='180' data-s='100' data-b='100' style='background:#00ffff' title='Cyan'></span>
      <span class='swatch' data-h='240' data-s='100' data-b='100' style='background:#0066ff' title='Blue'></span>
      <span class='swatch' data-h='280' data-s='100' data-b='100' style='background:#a000ff' title='Purple'></span>
      <span class='swatch' data-h='0' data-s='1' data-b='100' style='background:#ffffff' title='White'></span>
      <span class='swatch' data-h='0' data-s='100' data-b='30' style='background:#550000' title='Dim Red'></span>
    </div>

    <div class='status' id='s'>Ready</div>
  </div>
<script>
const b = document.getElementById('b');
const v = document.getElementById('v');
const s = document.getElementById('s');
const cp = document.getElementById('cp');
let timer = null;

function hexToHsv(hex) {
  hex = hex.replace('#','');
  const r = parseInt(hex.substring(0,2),16)/255;
  const g = parseInt(hex.substring(2,4),16)/255;
  const bl = parseInt(hex.substring(4,6),16)/255;
  const max = Math.max(r,g,bl), min = Math.min(r,g,bl);
  const d = max - min;
  let h = 0;
  if (d !== 0) {
    if (max === r) h = ((g - bl) / d) % 6;
    else if (max === g) h = (bl - r) / d + 2;
    else h = (r - g) / d + 4;
    h = Math.round(h * 60);
    if (h < 0) h += 360;
  }
  const sat = max === 0 ? 0 : d / max;
  const bri = max;
  return { h: h, s: Math.round(sat*100), b: Math.max(1, Math.round(bri*100)) };
}

async function load() {
  try {
    const r = await fetch('/status');
    const j = await r.json();
    b.value = j.brightness;
    v.textContent = j.brightness + '%';
    const mode = j.manual_override ? 'Manual color' : 'Race mode';
    s.textContent = mode + ' | Flag: ' + j.flag + ' | Pit limiter: ' + (j.pit_limiter ? 'ON' : 'OFF');
  } catch(e) { s.textContent = 'Could not read status'; }
}
async function sendBrightness(val) {
  v.textContent = val + '%';
  try { await fetch('/set?brightness=' + encodeURIComponent(val)); } catch(e) {}
}
async function applyColor(h,sat,bri) {
  try {
    await fetch('/color?h=' + h + '&s=' + sat + '&b=' + bri);
    s.textContent = 'Manual color applied';
  } catch(e) { s.textContent = 'Failed to set color'; }
}

b.addEventListener('input', (e) => {
  const val = e.target.value;
  v.textContent = val + '%';
  clearTimeout(timer);
  timer = setTimeout(() => sendBrightness(val), 80);
});
document.getElementById('apply').addEventListener('click', () => {
  const hsv = hexToHsv(cp.value);
  applyColor(hsv.h, Math.max(1,hsv.s), Math.max(1,hsv.b));
});
document.getElementById('auto').addEventListener('click', async () => {
  try { await fetch('/auto'); s.textContent = 'Back to race mode'; } catch(e) {}
});
document.querySelectorAll('.swatch').forEach(el => {
  el.addEventListener('click', () => applyColor(el.dataset.h, el.dataset.s, el.dataset.b));
});

load();
setInterval(load, 2000);
</script>
</body>
</html>"""


async def start_web_ui(led: TapoLED, renderer: RaceLEDRenderer, mode, port: int, stop_event: asyncio.Event):
    if port <= 0:
        return
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import urlparse, parse_qs

    def get_mode() -> str:
        try:
            return mode() if callable(mode) else str(mode)
        except Exception:
            return str(mode)

    html_bytes = _brightness_html().encode('utf-8')

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return  # quiet

        def _send(self, code, body, content_type='text/plain; charset=utf-8'):
            self.send_response(code)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == '/':
                self._send(200, html_bytes, 'text/html; charset=utf-8')
                return
            if parsed.path == '/status':
                st = renderer.state
                payload = json.dumps({
                    'brightness': led.master_brightness,
                    'mode': get_mode(),
                    'flag': st.flag,
                    'pit_limiter': st.pit_limiter,
                    'game_active': st.game_active,
                    'manual_override': renderer.manual_override is not None,
                }).encode('utf-8')
                self._send(200, payload, 'application/json; charset=utf-8')
                return
            if parsed.path == '/set':
                qs = parse_qs(parsed.query)
                if 'brightness' in qs:
                    try:
                        val = int(qs['brightness'][0])
                        led.set_master_brightness(val)
                        payload = json.dumps({'ok': True, 'brightness': led.master_brightness}).encode('utf-8')
                        self._send(200, payload, 'application/json; charset=utf-8')
                        print(f"[WEB] Brightness -> {led.master_brightness}%")
                        return
                    except Exception as e:
                        self._send(400, str(e).encode('utf-8'))
                        return
                self._send(400, b'missing brightness')
                return
            if parsed.path == '/color':
                qs = parse_qs(parsed.query)
                try:
                    h = int(qs.get('h', ['0'])[0])
                    s_ = int(qs.get('s', ['100'])[0])
                    bv = int(qs.get('b', ['100'])[0])
                    renderer.manual_override = (max(0, min(360, h)), max(1, min(100, s_)), max(1, min(100, bv)))
                    led._last_color = None
                    payload = json.dumps({'ok': True, 'color': renderer.manual_override}).encode('utf-8')
                    self._send(200, payload, 'application/json; charset=utf-8')
                    print(f"[WEB] Manual color -> H={renderer.manual_override[0]} S={renderer.manual_override[1]} B={renderer.manual_override[2]}")
                    return
                except Exception as e:
                    self._send(400, str(e).encode('utf-8'))
                    return
            if parsed.path == '/auto':
                renderer.manual_override = None
                led._last_color = None
                payload = json.dumps({'ok': True, 'manual_override': False}).encode('utf-8')
                self._send(200, payload, 'application/json; charset=utf-8')
                print('[WEB] Back to race mode (auto)')
                return
            self._send(404, b'not found')

    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)

    def serve():
        while not stop_event.is_set():
            server.timeout = 0.2
            server.handle_request()

    loop = asyncio.get_running_loop()
    print(f"[WEB] Brightness slider: http://127.0.0.1:{port}")
    await loop.run_in_executor(None, serve)
    try:
        server.server_close()
    except Exception:
        pass

# -----------------------------
# Main
# -----------------------------

def _load_tapo_rest_config(cfg: dict) -> dict:
    "If tapo_rest_config_path is set, read device name and api key from tapo-rest devices.json."
    rest_cfg_path = cfg.get("tapo_rest_config_path") or os.environ.get("TAPO_REST_CONFIG", "")
    if not rest_cfg_path:
        # common default location
        default = Path.home() / "Downloads" / "tapo-rest-x86_64-pc-windows-gnu" / "devices.json"
        if default.exists():
            rest_cfg_path = str(default)
    if not rest_cfg_path:
        return {}
    p = Path(rest_cfg_path)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        devices = data.get("devices", [])
        device_name = devices[0].get("name", "") if devices else ""
        # pick first api key
        api_keys = (data.get("server", {}) or {}).get("api_keys", [])
        api_key = api_keys[0].get("key", "") if api_keys else ""
        return {"tapo_rest_device": device_name, "tapo_rest_api_key": api_key}
    except Exception as e:
        print(f"[CONFIG] Warning: could not read tapo-rest config {p}: {e}")
        return {}


def _friendly_tapo_error(exc) -> str:
    """Turn long tapo library exceptions into short, actionable GUI messages."""
    raw = str(exc)
    upper = raw.upper()
    if "HASH_MISMATCH" in upper:
        return (
            "Login rejected (HASH_MISMATCH): the email or password does not match the "
            "credentials stored on the strip. Both are case-sensitive - check the exact "
            "email spelling/case and password. If they are correct, the strip may have "
            "copied old credentials via TP-Link Simple Setup; factory reset it and re-add "
            "it in the Tapo app using Bluetooth setup."
        )
    if "FORBIDDEN" in upper or "THIRD-PARTY" in upper:
        return (
            "Device refused local login. In the Tapo app open Me > Third-Party Services "
            "and turn Third-Party Compatibility off (or toggle it off and back on), wait "
            "a minute, then try again."
        )
    if "UNAUTHORIZED" in upper:
        return (
            "The device rejected the login. Check your Tapo email/password and that the "
            "strip is set up in the Tapo app, then try again. (Unauthorized)"
        )
    if "TIMEOUT" in upper or "TIMED OUT" in upper:
        return (
            "Timed out reaching the device. Check that the IP address is correct and the "
            "strip is powered on and connected to the same Wi-Fi network."
        )
    if "REFUSED" in upper or "UNREACHABLE" in upper or "NO ROUTE" in upper or "ERROR SENDING REQUEST" in upper:
        return (
            "Could not reach the device at that IP address. Make sure the strip is powered "
            "on and on the same network, and check its IP in the Tapo app."
        )
    if "INVALID" in upper and ("IP" in upper or "HOST" in upper or "ADDRESS" in upper):
        return (
            "That IP address looks invalid. Check the L900's IP in the Tapo app "
            "(Device Settings > Device Info)."
        )
    if "NOT INSTALLED" in upper or "NO MODULE" in upper:
        return "The 'tapo' library is not available in this build."
    if len(raw) > 300:
        raw = raw[:297] + "..."
    return f"Connection failed: {raw}"


VALID_MODES = ("f1", "acc", "ac", "iracing", "ams2", "manual")


def _normalize_mode(mode) -> str:
    mode = str(mode or "").lower()
    if mode == "demo":
        print("[MAIN] Demo mode removed; using manual mode.")
        return "manual"
    if mode not in VALID_MODES:
        return "manual"
    return mode


def _create_telemetry_source(mode: str, args):
    if mode == "f1":
        return F1TelemetrySource(host=args.host, port=args.port)
    if mode == "acc":
        return ACCTelemetrySource()
    if mode == "ac":
        return ACTelemetrySource()
    if mode == "iracing":
        return IRacingTelemetrySource()
    if mode == "ams2":
        return AMS2TelemetrySource(host=args.host, port=int(getattr(args, "ams2_port", 5606) or 5606))
    return None


async def async_main(args):
    # Load config unless dry-run with no config
    cfg = {}
    if CONFIG_PATH.exists():
        try:
            cfg.update(load_config())
        except Exception:
            if not args.dry_run:
                raise

    # pull defaults from tapo-rest devices.json if available
    rest_defaults = _load_tapo_rest_config(cfg)

    backend = args.backend or cfg.get("backend") or "tapo"
    rest_url = args.rest_url or cfg.get("tapo_rest_url") or os.environ.get("TAPO_REST_URL", "http://localhost:8000")
    rest_api_key = args.api_key or cfg.get("tapo_rest_api_key") or os.environ.get("TAPO_REST_API_KEY", "") or rest_defaults.get("tapo_rest_api_key", "")
    rest_device = args.device_name or cfg.get("tapo_rest_device") or os.environ.get("TAPO_REST_DEVICE", "") or rest_defaults.get("tapo_rest_device", "")

    email = args.email or cfg.get("tapo_email") or os.environ.get("TAPO_EMAIL", "")
    password = args.password or cfg.get("tapo_password") or os.environ.get("TAPO_PASSWORD", "")
    ip = args.ip or cfg.get("tapo_device_ip") or os.environ.get("TAPO_DEVICE_IP", "")

    brightness = int(args.brightness if args.brightness is not None else cfg.get("brightness", 100))

    if not args.dry_run:
        if backend == "tapo-rest":
            if not rest_api_key or not rest_device:
                print("[ERROR] Missing tapo-rest settings (api key / device name).")
                print("        Set tapo_rest_url, tapo_rest_api_key, tapo_rest_device in config.json")
                print("        or pass --api-key and --device-name. Also make sure tapo-rest is running.")
                sys.exit(1)
        else:
            if not email or not password or not ip:
                print("[ERROR] Missing Tapo credentials/device IP for direct tapo backend.")
                print("        Set them in config.json or via --email/--password/--ip or env vars TAPO_EMAIL/TAPO_PASSWORD/TAPO_DEVICE_IP.")
                sys.exit(1)

    led = TapoLED(
        email=email,
        password=password,
        ip=ip,
        dry_run=args.dry_run,
        backend=backend,
        rest_url=rest_url,
        rest_api_key=rest_api_key,
        rest_device=rest_device,
        brightness=brightness,
    )
    await led.connect()

    renderer = RaceLEDRenderer(led, hz=10.0)
    stop_event = asyncio.Event()

    # graceful Ctrl+C
    def _sigint(*_):
        print("\n[MAIN] Stopping...")
        stop_event.set()
    try:
        import signal
        signal.signal(signal.SIGINT, _sigint)
    except Exception:
        pass

    tasks = []

    mode = _normalize_mode(args.mode)

    # Renderer loop
    tasks.append(asyncio.create_task(renderer.run(stop_event), name="renderer"))

    # Web UI (brightness slider)
    tasks.append(asyncio.create_task(start_web_ui(led, renderer, mode, args.web_port, stop_event), name="webui"))
    if mode == "manual":
        renderer.update_state(RaceState(flag=Flag.GREEN, game_active=True))
        tasks.append(asyncio.create_task(keyboard_loop(renderer, stop_event, renderer.state, enable_manual=True, led=led), name="keyboard"))
    else:
        source = _create_telemetry_source(mode, args)
        if source is not None:
            # bridge: periodically copy source state to renderer
            async def bridge():
                while not stop_event.is_set():
                    renderer.update_state(source.state)
                    await asyncio.sleep(0.05)
            tasks.append(asyncio.create_task(source.run(stop_event), name=mode))
            tasks.append(asyncio.create_task(bridge(), name="bridge"))
            tasks.append(asyncio.create_task(keyboard_loop(renderer, stop_event, source.state, enable_manual=True, led=led), name="keyboard"))

    try:
        await asyncio.gather(*tasks)
    except asyncio.CancelledError:
        pass
    finally:
        stop_event.set()
        for t in tasks:
            if not t.done():
                t.cancel()
        # Return LED to a calm green on exit
        try:
            print("[MAIN] Setting LED to idle green...")
            renderer.state = RaceState(flag=Flag.GREEN, game_active=False, pit_limiter=False)
            await led.set_hsb(120, 60, 15)
        except Exception:
            pass
        print("[MAIN] Done.")


def _hex_to_hsv(hex_color: str) -> tuple[int, int, int]:
    hex_color = hex_color.lstrip('#')
    r = int(hex_color[0:2], 16) / 255.0
    g = int(hex_color[2:4], 16) / 255.0
    b = int(hex_color[4:6], 16) / 255.0
    mx = max(r, g, b)
    mn = min(r, g, b)
    d = mx - mn
    if d == 0:
        h = 0.0
    elif mx == r:
        h = ((g - b) / d) % 6
    elif mx == g:
        h = (b - r) / d + 2
    else:
        h = (r - g) / d + 4
    h = int(round(h * 60)) % 360
    s = 0 if mx == 0 else int(round((d / mx) * 100))
    v = int(round(mx * 100))
    return (h, max(1, s), max(1, v))


def run_gui(args):
    import threading
    import tkinter as tk
    from tkinter import colorchooser

    # Shared state
    holder = {
        "led": None,
        "renderer": None,
        "stop": None,
        "loop": None,
        "connecting": False,
        "connected": False,
        "conn_message": "Starting...",
        "conn_detail": "",
        "brightness": int(args.brightness or 100),
        "mode": _normalize_mode(args.mode),
        "desired_mode": _normalize_mode(args.mode),
        "config": {},
        "_dialog": None,
    }

    def request_connect(email_v: str, password_v: str, ip_v: str, save_v: bool):
        loop = holder.get("loop")
        fn = holder.get("connect_fn")
        if loop is None or fn is None or not loop.is_running():
            return None
        try:
            return asyncio.run_coroutine_threadsafe(fn(email_v, password_v, ip_v, save_v), loop)
        except Exception as e:
            print(f"[GUI] Could not schedule connect: {e}")
            return None

    def start_controller():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        holder["loop"] = loop

        async def runner():
            # build config like async_main, but never exit: the GUI can connect later
            cfg = {}
            if CONFIG_PATH.exists():
                try:
                    cfg.update(load_config())
                except Exception as e:
                    print(f"[CONFIG] Warning: could not load config: {e}")
            holder["config"] = cfg
            rest_defaults = _load_tapo_rest_config(cfg)
            backend = args.backend or cfg.get("backend") or "tapo"
            rest_url = args.rest_url or cfg.get("tapo_rest_url") or os.environ.get("TAPO_REST_URL", "http://localhost:8000")
            rest_api_key = args.api_key or cfg.get("tapo_rest_api_key") or os.environ.get("TAPO_REST_API_KEY", "") or rest_defaults.get("tapo_rest_api_key", "")
            rest_device = args.device_name or cfg.get("tapo_rest_device") or os.environ.get("TAPO_REST_DEVICE", "") or rest_defaults.get("tapo_rest_device", "")
            email = args.email or cfg.get("tapo_email") or os.environ.get("TAPO_EMAIL", "")
            password = args.password or cfg.get("tapo_password") or os.environ.get("TAPO_PASSWORD", "")
            ip = args.ip or cfg.get("tapo_device_ip") or os.environ.get("TAPO_DEVICE_IP", "")
            brightness = int(args.brightness if args.brightness is not None else cfg.get("brightness", 100))
            holder["brightness"] = brightness

            led = TapoLED(email=email, password=password, ip=ip, dry_run=args.dry_run,
                          backend=backend, rest_url=rest_url, rest_api_key=rest_api_key,
                          rest_device=rest_device, brightness=brightness)
            holder["led"] = led
            led.enabled = bool(args.dry_run)
            renderer = RaceLEDRenderer(led, hz=10.0)
            stop_event = asyncio.Event()
            holder["renderer"] = renderer
            holder["stop"] = stop_event
            holder["conn_message"] = "Connecting..."

            connect_lock = asyncio.Lock()

            async def connect_led(new_led: TapoLED) -> bool:
                was_connected = bool(holder.get("connected"))
                holder["connecting"] = True
                holder["conn_message"] = "Connecting..."
                try:
                    await asyncio.wait_for(new_led.connect(), timeout=30.0)
                except asyncio.TimeoutError:
                    holder["connecting"] = False
                    holder["connected"] = was_connected
                    holder["conn_message"] = _friendly_tapo_error("Timeout")
                    print("[LED] Connection timed out")
                    return False
                except (Exception, SystemExit) as e:
                    holder["connecting"] = False
                    holder["connected"] = was_connected
                    holder["conn_message"] = _friendly_tapo_error(e)
                    print(f"[LED] Connection failed: {e}")
                    return False

                new_led.set_master_brightness(holder.get("brightness", new_led.master_brightness))
                new_led._last_color = None
                renderer.led = new_led
                holder["led"] = new_led
                holder["connected"] = True
                holder["connecting"] = False
                holder["conn_message"] = "Connected"
                if new_led.backend == "tapo-rest":
                    holder["conn_detail"] = new_led.rest_device
                else:
                    holder["conn_detail"] = new_led.ip
                return True

            async def connect_with_credentials(email_v: str, password_v: str, ip_v: str, save_v: bool) -> bool:
                if args.dry_run:
                    holder["conn_message"] = "Dry-run mode: not connecting to device"
                    return False
                async with connect_lock:
                    new_led = TapoLED(
                        email=email_v, password=password_v, ip=ip_v, dry_run=False,
                        backend="tapo", brightness=holder.get("brightness", brightness),
                    )
                    ok = await connect_led(new_led)
                    if ok and save_v:
                        try:
                            save_device_config(email_v, password_v, ip_v, holder.get("brightness", brightness))
                            cfg.update({
                                "backend": "tapo", "tapo_email": email_v,
                                "tapo_password": password_v, "tapo_device_ip": ip_v,
                                "brightness": int(holder.get("brightness", brightness)),
                            })
                            holder["conn_detail"] = f"{ip_v} · saved"
                        except Exception as e:
                            print(f"[CONFIG] Warning: could not save config: {e}")
                            holder["conn_message"] = f"Connected, but saving config failed: {e}"
                    return ok

            holder["connect_fn"] = connect_with_credentials

            async def auto_connect():
                if args.dry_run:
                    async with connect_lock:
                        await connect_led(led)
                    return
                if backend == "tapo-rest":
                    if not rest_api_key or not rest_device:
                        holder["conn_message"] = "Not connected"
                        holder["conn_detail"] = "Click to configure"
                        print("[LED] Not connected: tapo-rest settings missing (use the connection badge in the app).")
                        return
                else:
                    if not email or not password or not ip:
                        holder["conn_message"] = "Not connected"
                        holder["conn_detail"] = "Click to configure"
                        print("[LED] Not connected: missing Tapo email/password/IP (click the connection badge in the app).")
                        return
                async with connect_lock:
                    await connect_led(led)

            initial_mode = _normalize_mode(args.mode)
            holder["mode"] = initial_mode
            holder["desired_mode"] = initial_mode

            base_tasks = []
            base_tasks.append(asyncio.create_task(renderer.run(stop_event), name="renderer"))
            base_tasks.append(asyncio.create_task(auto_connect(), name="auto-connect"))
            if args.web_port and args.web_port > 0:
                base_tasks.append(asyncio.create_task(start_web_ui(led, renderer, lambda: holder.get("mode", initial_mode), args.web_port, stop_event), name="webui"))

            mode_tasks: list[asyncio.Task] = []
            current_mode = None

            async def stop_mode_tasks():
                nonlocal mode_tasks
                if not mode_tasks:
                    return
                for task in mode_tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*mode_tasks, return_exceptions=True)
                mode_tasks = []

            def start_mode_tasks(mode: str):
                nonlocal mode_tasks
                mode_tasks = []
                holder["mode"] = mode
                print(f"[MAIN] Switching mode -> {mode}")

                if mode == "manual":
                    renderer.update_state(RaceState(flag=Flag.NONE, pit_limiter=False, in_pit_lane=False, game_active=True))
                else:
                    source = _create_telemetry_source(mode, args)
                    if source is None:
                        print(f"[ERROR] Unknown mode: {mode}")
                        renderer.update_state(RaceState(flag=Flag.NONE, pit_limiter=False, in_pit_lane=False, game_active=False))
                    else:
                        async def bridge_source(src=source):
                            while not stop_event.is_set():
                                renderer.update_state(src.state)
                                await asyncio.sleep(0.05)

                        mode_tasks.append(asyncio.create_task(source.run(stop_event), name=mode))
                        mode_tasks.append(asyncio.create_task(bridge_source(), name=f"bridge-{mode}"))

            async def mode_supervisor():
                nonlocal current_mode
                while not stop_event.is_set():
                    desired = _normalize_mode(holder.get("desired_mode") or "manual")
                    if desired != current_mode:
                        await stop_mode_tasks()
                        # reset transient state when switching modes
                        renderer.manual_override = None
                        renderer.update_state(RaceState(flag=Flag.NONE, pit_limiter=False, in_pit_lane=False, game_active=False))
                        start_mode_tasks(desired)
                        current_mode = desired
                    await asyncio.sleep(0.2)

            supervisor = asyncio.create_task(mode_supervisor(), name="mode-supervisor")

            try:
                await asyncio.gather(supervisor, *base_tasks)
            except asyncio.CancelledError:
                pass
            finally:
                stop_event.set()
                await stop_mode_tasks()
                for task in base_tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*base_tasks, return_exceptions=True)
                if not supervisor.done():
                    supervisor.cancel()
                try:
                    await supervisor
                except Exception:
                    pass
                try:
                    await led.set_hsb(120, 60, 15)
                except Exception:
                    pass

        try:
            loop.run_until_complete(runner())
        except Exception as e:
            print(f"[MAIN] Controller error: {e}")
        finally:
            try:
                loop.close()
            except Exception:
                pass

    t = threading.Thread(target=start_controller, daemon=True)
    t.start()

    # GUI
    BG = "#0a0e16"
    BG_GLOW = "#0d1524"
    SURFACE = "#111827"
    SURFACE_2 = "#1a2333"
    SURFACE_HOVER = "#232f44"
    BORDER = "#222d40"
    TEXT = "#e8ecf4"
    MUTED = "#7f8ba3"
    ACCENT = "#4c8dff"
    ACCENT_HOVER = "#3a77e0"
    GREEN = "#22c55e"
    AMBER = "#f59e0b"
    FONT = "Segoe UI"

    root = tk.Tk()
    root.title("Tapo Race LED")
    root.geometry("880x700")
    root.resizable(False, False)
    root.configure(bg=BG)

    # Prefer the modern Windows 11 variable fonts when available
    display_font = FONT
    try:
        from tkinter import font as tkfont
        families = set(tkfont.families(root))
        if "Segoe UI Variable Text" in families:
            FONT = "Segoe UI Variable Text"
        if "Segoe UI Variable Display" in families:
            display_font = "Segoe UI Variable Display"
        else:
            display_font = FONT
    except Exception:
        display_font = FONT

    # Dark native title bar + rounded window corners on Windows 11
    try:
        import ctypes
        root.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
        enabled = ctypes.c_int(1)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (new/old builds)
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(enabled), ctypes.sizeof(enabled)) == 0:
                break
        try:
            corner = ctypes.c_int(2)  # DWMWCP_ROUND
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(corner), ctypes.sizeof(corner))
        except Exception:
            pass
    except Exception:
        pass

    def _asset_path(name: str) -> Path:
        base = getattr(sys, "_MEIPASS", None)
        if base:
            candidate = Path(base) / name
            if candidate.exists():
                return candidate
        return _BASE_DIR / name

    try:
        icon_path = _asset_path("app.ico")
        if icon_path.exists():
            root.iconbitmap(default=str(icon_path))
    except Exception:
        pass

    # ------------------------------------------------------------------
    # Modern canvas helpers / widgets
    # ------------------------------------------------------------------
    def round_rect(cv, x1, y1, x2, y2, r, **kwargs):
        r = max(0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
        pts = [
            x1 + r, y1, x2 - r, y1, x2, y1,
            x2, y1 + r, x2, y2 - r, x2, y2,
            x2 - r, y2, x1 + r, y2, x1, y2,
            x1, y2 - r, x1, y1 + r, x1, y1,
        ]
        return cv.create_polygon(pts, smooth=True, splinesteps=36, **kwargs)

    class Pill(tk.Canvas):
        def __init__(self, parent, text, command, width, height, radius=12,
                     fill=SURFACE_2, text_color=TEXT, hover_fill=SURFACE_HOVER,
                     hover_text=None, selected_fill=None, selected_text="#ffffff",
                     selected_hover_fill=None, font=None, anchor="w", padx=16):
            super().__init__(parent, width=width, height=height, bg=SURFACE,
                             highlightthickness=0, bd=0, cursor="hand2")
            self._text = text
            self._command = command
            self._cw = width
            self._ch = height
            self._radius = radius
            self._fill = fill
            self._text_color = text_color
            self._chover_fill = hover_fill
            self._chover_text = hover_text if hover_text is not None else text_color
            self._selected_fill = selected_fill
            self._selected_text = selected_text
            self._selected_hover_fill = selected_hover_fill if selected_hover_fill is not None else (selected_fill or hover_fill)
            self._font = font or (FONT, 10, "bold")
            self._anchor = anchor
            self._padx = padx
            self._selected = False
            self._chover = False
            self._draw()
            self.bind("<Enter>", self._on_enter)
            self.bind("<Leave>", self._on_leave)
            self.bind("<Button-1>", self._on_click)

        def _draw(self):
            self.delete("all")
            if self._selected and self._selected_fill:
                fill = self._selected_hover_fill if self._chover else self._selected_fill
                fg = self._selected_text
            else:
                fill = self._chover_fill if self._chover else self._fill
                fg = self._chover_text if self._chover else self._text_color
            round_rect(self, 1, 1, self._cw - 1, self._ch - 1, self._radius, fill=fill, outline="")
            if self._anchor == "w":
                self.create_text(self._padx, self._ch / 2, text=self._text, fill=fg, font=self._font, anchor="w")
            else:
                self.create_text(self._cw / 2, self._ch / 2, text=self._text, fill=fg, font=self._font, anchor="center")

        def _on_enter(self, _e):
            self._chover = True
            self._draw()

        def _on_leave(self, _e):
            self._chover = False
            self._draw()

        def _on_click(self, _e):
            if self._command:
                self._command()

        def set_selected(self, value):
            value = bool(value)
            if value != self._selected:
                self._selected = value
                self._draw()

    class Swatch(tk.Canvas):
        def __init__(self, parent, name, color, command):
            super().__init__(parent, width=64, height=72, bg=SURFACE,
                             highlightthickness=0, bd=0, cursor="hand2")
            self._name = name
            self._color = color
            self._command = command
            self._chover = False
            self._draw()
            self.bind("<Enter>", self._enter)
            self.bind("<Leave>", self._leave)
            self.bind("<Button-1>", lambda _e: self._command())

        def _draw(self):
            self.delete("all")
            cx, cy, r = 32, 25, 18
            if self._chover:
                self.create_oval(cx - r - 4, cy - r - 4, cx + r + 4, cy + r + 4, outline=ACCENT, width=2)
            self.create_oval(cx - r, cy - r, cx + r, cy + r, fill=self._color, outline=self._color)
            if self._color.lower() in ("#e5e7eb", "#ffffff"):
                self.create_oval(cx - r, cy - r, cx + r, cy + r, outline="#93a3bd")
            self.create_text(cx, 58, text=self._name, fill=MUTED, font=(FONT, 8))

        def _enter(self, _e):
            self._chover = True
            self._draw()

        def _leave(self, _e):
            self._chover = False
            self._draw()

    class ModernSlider(tk.Canvas):
        def __init__(self, parent, width, height, value, command):
            super().__init__(parent, width=width, height=height, bg=SURFACE,
                             highlightthickness=0, bd=0, cursor="hand2")
            self._cw = width
            self._ch = height
            self._min = 1
            self._max = 100
            self._value = max(self._min, min(self._max, float(value)))
            self._command = command
            self._pad = 12
            self._draw()
            self.bind("<Button-1>", self._on_click)
            self.bind("<B1-Motion>", self._on_drag)

        def _set(self, x):
            frac = (x - self._pad) / float(self._cw - 2 * self._pad)
            frac = max(0.0, min(1.0, frac))
            self._value = self._min + frac * (self._max - self._min)
            self._draw()
            if self._command:
                self._command(int(round(self._value)))

        def _draw(self):
            self.delete("all")
            cy = self._ch / 2
            x1 = self._pad
            x2 = self._cw - self._pad
            round_rect(self, x1, cy - 3, x2, cy + 3, 3, fill=BORDER, outline="")
            frac = (self._value - self._min) / (self._max - self._min)
            tx = x1 + (x2 - x1) * frac
            if tx > x1 + 4:
                round_rect(self, x1, cy - 3, tx, cy + 3, 3, fill=ACCENT, outline="")
            r = 9
            self.create_oval(tx - r, cy - r, tx + r, cy + r, fill="#ffffff", outline=ACCENT, width=3)

        def _on_click(self, e):
            self._set(e.x)

        def _on_drag(self, e):
            self._set(e.x)

        def set_value(self, value):
            self._value = max(self._min, min(self._max, float(value)))
            self._draw()

    class Toggle(tk.Canvas):
        def __init__(self, parent, command):
            super().__init__(parent, width=56, height=30, bg=SURFACE,
                             highlightthickness=0, bd=0, cursor="hand2")
            self._on = False
            self._command = command
            self._draw()
            self.bind("<Button-1>", lambda _e: self._command())

        def _draw(self):
            self.delete("all")
            if self._on:
                round_rect(self, 2, 2, 54, 28, 13, fill=ACCENT, outline=ACCENT)
                kx = 40
            else:
                round_rect(self, 2, 2, 54, 28, 13, fill=SURFACE_2, outline=BORDER)
                kx = 16
            self.create_oval(kx - 10, 5, kx + 10, 25, fill="#ffffff", outline="")

        def set_state(self, on):
            on = bool(on)
            if on != self._on:
                self._on = on
                self._draw()

    # ------------------------------------------------------------------
    # Window layout (single canvas background with rounded cards)
    # ------------------------------------------------------------------
    W, H = 880, 700
    canvas = tk.Canvas(root, width=W, height=H, bg=BG, highlightthickness=0, bd=0)
    canvas.pack(fill="both", expand=True)

    # Decorative ambient shapes
    canvas.create_oval(640, -200, 1080, 240, fill=BG_GLOW, outline="")
    canvas.create_oval(-180, 500, 220, 900, fill=BG_GLOW, outline="")

    def card(x, y, w, h, r=18):
        round_rect(canvas, x, y, x + w, y + h, r, fill=SURFACE, outline=BORDER)

    card(24, 100, 248, 282)     # game
    card(24, 396, 248, 252)     # status
    card(288, 100, 568, 98)     # brightness
    card(288, 212, 568, 180)    # manual color
    card(288, 406, 568, 242)    # race flags

    def put(widget, x, y):
        widget.place(x=x, y=y)
        return widget

    def caption(x, y, text):
        return put(tk.Label(canvas, text=text, fg=MUTED, bg=SURFACE, font=(FONT, 8, "bold")), x, y)

    def heading(x, y, text):
        return put(tk.Label(canvas, text=text, fg=TEXT, bg=SURFACE, font=(FONT, 13, "bold")), x, y)

    # Header
    round_rect(canvas, 24, 28, 30, 62, 3, fill=ACCENT, outline="")
    canvas.create_text(42, 30, text="TAPO RACE LED", anchor="w", fill=TEXT, font=(display_font, 22, "bold"))
    canvas.create_text(42, 55, text="Tapo L900  ·  live race flags", anchor="w", fill=MUTED, font=(FONT, 9))
    canvas.create_line(24, 86, 856, 86, fill=BORDER)

    conn_bg = round_rect(canvas, 690, 28, 856, 62, 17, fill=SURFACE, outline=BORDER)
    conn_dot = canvas.create_oval(706, 41, 716, 51, fill=AMBER, outline="")
    conn_text = canvas.create_text(724, 46, text="Connecting", anchor="w", fill=TEXT, font=(FONT, 9, "bold"))
    conn_chevron = canvas.create_text(846, 45, text="›", anchor="e", fill=MUTED, font=(FONT, 12, "bold"))
    for item in (conn_bg, conn_dot, conn_text, conn_chevron):
        canvas.addtag_withtag("connpill", item)
    canvas.tag_bind("connpill", "<Button-1>", lambda _e: open_connect_dialog())
    canvas.tag_bind("connpill", "<Enter>", lambda _e: canvas.configure(cursor="hand2"))
    canvas.tag_bind("connpill", "<Leave>", lambda _e: canvas.configure(cursor=""))

    status_var = tk.StringVar(value="Starting...")
    mode_stat_var = tk.StringVar(value="MANUAL")
    flag_stat_var = tk.StringVar(value="none")
    pit_stat_var = tk.StringVar(value="OFF")
    bright_stat_var = tk.StringVar(value=f"{int(args.brightness or 100)}%")

    # ------------------------------------------------------------------
    # Game card
    # ------------------------------------------------------------------
    caption(44, 116, "GAME")
    heading(44, 134, "Telemetry source")

    initial_mode = _normalize_mode(args.mode)
    holder["desired_mode"] = initial_mode

    mode_labels = {
        "f1": "F1",
        "acc": "ACC",
        "ac": "Assetto Corsa",
        "iracing": "iRacing",
        "ams2": "AMS2 / PC2",
        "manual": "Manual",
    }
    mode_stat_var.set(mode_labels.get(initial_mode, initial_mode.upper()))

    mode_hints = {
        "f1": "F1 UDP telemetry on port 20777",
        "acc": "ACC shared memory on this PC",
        "ac": "Assetto Corsa shared memory on this PC",
        "iracing": "iRacing shared memory on this PC",
        "ams2": "AMS2 / Project CARS 2 UDP on port 5606",
        "manual": "No telemetry - control everything manually",
    }
    mode_hint_var = tk.StringVar(value=mode_hints[initial_mode])

    mode_buttons = {}
    game_modes = [
        ("f1", "F1"),
        ("acc", "ACC"),
        ("ac", "AC"),
        ("iracing", "iRacing"),
        ("ams2", "AMS2 / PC2"),
        ("manual", "Manual"),
    ]

    def on_mode_change(desired):
        if desired not in VALID_MODES:
            desired = "manual"
        holder["desired_mode"] = desired
        for k, b in mode_buttons.items():
            b.set_selected(k == desired)
        mode_hint_var.set(mode_hints[desired])
        status_var.set(f"Switching to {mode_labels.get(desired, desired.upper())}...")

    for idx, (key, text) in enumerate(game_modes):
        b = Pill(
            canvas, text, lambda k=key: on_mode_change(k),
            width=102, height=42, radius=12,
            fill=SURFACE_2, text_color=TEXT, hover_fill=SURFACE_HOVER,
            selected_fill=ACCENT, selected_text="#ffffff", selected_hover_fill=ACCENT_HOVER,
            font=(FONT, 9, "bold"), anchor="center", padx=0,
        )
        b.place(x=42 + (idx % 2) * 112, y=172 + (idx // 2) * 46)
        mode_buttons[key] = b
    for k, b in mode_buttons.items():
        b.set_selected(k == initial_mode)

    put(tk.Label(canvas, textvariable=mode_hint_var, fg=MUTED, bg=SURFACE, font=(FONT, 9),
                 justify="left", wraplength=204), 44, 318)

    # ------------------------------------------------------------------
    # Status card
    # ------------------------------------------------------------------
    caption(44, 412, "STATUS")
    caption(44, 436, "GAME")
    put(tk.Label(canvas, textvariable=mode_stat_var, fg=ACCENT, bg=SURFACE, font=(FONT, 13, "bold")), 44, 450)
    caption(44, 488, "FLAG")
    put(tk.Label(canvas, textvariable=flag_stat_var, fg=TEXT, bg=SURFACE, font=(FONT, 13, "bold")), 44, 502)
    caption(44, 540, "PIT LIMITER")
    pit_stat_label = put(tk.Label(canvas, textvariable=pit_stat_var, fg=MUTED, bg=SURFACE, font=(FONT, 13, "bold")), 44, 554)
    caption(44, 592, "BRIGHTNESS")
    put(tk.Label(canvas, textvariable=bright_stat_var, fg=TEXT, bg=SURFACE, font=(FONT, 13, "bold")), 44, 606)

    # ------------------------------------------------------------------
    # Brightness card
    # ------------------------------------------------------------------
    caption(308, 114, "BRIGHTNESS")
    initial_brightness = int(args.brightness or 100)
    brightness_pct = tk.Label(canvas, text=f"{initial_brightness}%", fg=ACCENT, bg=SURFACE, font=(FONT, 14, "bold"))
    brightness_pct.place(x=836, y=126, anchor="e")

    def on_brightness(v):
        v = max(1, min(100, int(v)))
        brightness_pct.config(text=f"{v}%")
        holder["brightness"] = v
        led = holder.get("led")
        if led:
            led.set_master_brightness(v)

    brightness_slider = ModernSlider(canvas, width=540, height=36, value=initial_brightness, command=on_brightness)
    brightness_slider.place(x=302, y=150)

    # ------------------------------------------------------------------
    # Manual color card
    # ------------------------------------------------------------------
    caption(308, 226, "MANUAL COLOR")

    def apply_manual_color(h, s, b):
        r = holder.get("renderer")
        led = holder.get("led")
        if r:
            r.manual_override = (h, s, b)
            if led:
                led._last_color = None
            status_var.set(f"Manual color applied  ·  H {h}°  S {s}%  B {b}%")

    def pick_color():
        chosen = colorchooser.askcolor(title="Pick LED color")
        if not chosen or not chosen[1]:
            return
        h, s, b = _hex_to_hsv(chosen[1])
        apply_manual_color(h, s, b)

    def back_to_auto():
        r = holder.get("renderer")
        led = holder.get("led")
        if r:
            r.manual_override = None
            if led:
                led._last_color = None
            status_var.set("Back to automatic race mode")

    swatches = [
        ("Red", 0, 100, 100, "#ef4444"),
        ("Orange", 30, 100, 100, "#f97316"),
        ("Yellow", 50, 100, 100, "#eab308"),
        ("Green", 120, 100, 100, "#22c55e"),
        ("Cyan", 180, 100, 100, "#06b6d4"),
        ("Blue", 240, 100, 100, "#3b82f6"),
        ("Purple", 280, 100, 100, "#a855f7"),
        ("White", 0, 1, 100, "#e5e7eb"),
    ]
    for i, (name, h, s, b, hex_color) in enumerate(swatches):
        sw = Swatch(canvas, name, hex_color, lambda h=h, s=s, b=b: apply_manual_color(h, s, b))
        sw.place(x=304 + i * 66, y=246)

    pick_btn = Pill(
        canvas, "Pick Color...", pick_color, width=150, height=40, radius=12,
        fill=SURFACE_2, text_color=TEXT, hover_fill=SURFACE_HOVER,
        font=(FONT, 10, "bold"), anchor="center",
    )
    pick_btn.place(x=306, y=330)
    auto_btn = Pill(
        canvas, "Auto Race Mode", back_to_auto, width=176, height=40, radius=12,
        fill=ACCENT, text_color="#ffffff", hover_fill=ACCENT_HOVER,
        font=(FONT, 10, "bold"), anchor="center",
    )
    auto_btn.place(x=466, y=330)

    # ------------------------------------------------------------------
    # Race flags card
    # ------------------------------------------------------------------
    caption(308, 420, "RACE FLAGS")

    flag_buttons = {}

    def set_flag(flag_name):
        r = holder.get("renderer")
        if not r:
            return
        r.manual_override = None
        st = r.state
        st.flag = flag_name
        st.game_active = True
        r.update_state(st)
        status_var.set(f"Flag set to {flag_name}")

    pit_toggle = None
    pit_state_label = None

    def update_pit_visual(on):
        on = bool(on)
        if pit_toggle is not None:
            pit_toggle.set_state(on)
        if pit_state_label is not None:
            pit_state_label.config(text="ON" if on else "OFF", fg=GREEN if on else MUTED)
        pit_stat_var.set("ON" if on else "OFF")
        pit_stat_label.config(fg=GREEN if on else MUTED)

    def toggle_pit():
        r = holder.get("renderer")
        if not r:
            return
        r.manual_override = None
        st = r.state
        st.pit_limiter = not st.pit_limiter
        st.game_active = True
        r.update_state(st)
        update_pit_visual(st.pit_limiter)
        status_var.set(f"Pit limiter {'ON' if st.pit_limiter else 'OFF'}")

    flag_defs = [
        # name, flag, normal fill/text, hover fill, selected fill/text
        ("Green", Flag.GREEN, "#14261c", "#4ade80", "#1b3326", "#22c55e", "#06130b"),
        ("Yellow", Flag.YELLOW, "#2a2410", "#facc15", "#3a3114", "#eab308", "#1a1400"),
        ("Red", Flag.RED, "#2c1518", "#f87171", "#3d1c20", "#ef4444", "#ffffff"),
        ("Blue", Flag.BLUE, "#14213a", "#60a5fa", "#1b2d4f", "#3b82f6", "#ffffff"),
        ("Safety Car", Flag.SC, "#2b2111", "#fbbf24", "#3b2d17", "#f59e0b", "#1c1200"),
        ("VSC", Flag.VSC, "#2c1e12", "#fb923c", "#3c2919", "#f97316", "#1f1000"),
        ("Checkered", Flag.CHECKERED, "#1f2633", "#cbd5e1", "#2a3342", "#cbd5e1", "#0b0f17"),
        ("Clear", Flag.NONE, "#1a2130", "#94a3b8", "#242e40", "#64748b", "#ffffff"),
    ]
    for i, (name, flag_val, nfill, ntext, hfill, sfill, stext) in enumerate(flag_defs):
        b = Pill(
            canvas, name, (lambda fv=flag_val: set_flag(fv)),
            width=127, height=42, radius=12,
            fill=nfill, text_color=ntext, hover_fill=hfill, hover_text=ntext,
            selected_fill=sfill, selected_text=stext, selected_hover_fill=sfill,
            font=(FONT, 10, "bold"), anchor="center",
        )
        b.place(x=306 + (i % 4) * 135, y=444 + (i // 4) * 50)
        flag_buttons[flag_val] = b

    put(tk.Label(canvas, text="Pit limiter", fg=TEXT, bg=SURFACE, font=(FONT, 11, "bold")), 308, 560)
    pit_toggle = Toggle(canvas, toggle_pit)
    pit_toggle.place(x=414, y=558)
    pit_state_label = put(tk.Label(canvas, text="OFF", fg=MUTED, bg=SURFACE, font=(FONT, 10, "bold")), 484, 562)
    put(tk.Label(canvas, text="Tip: switch to Manual mode to use race flags freely.", fg=MUTED, bg=SURFACE,
                 font=(FONT, 9)), 308, 604)

    # ------------------------------------------------------------------
    # Connection dialog (opened from the header connection badge)
    # ------------------------------------------------------------------
    def _apply_dark_titlebar(win):
        try:
            import ctypes
            win.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
            enabled = ctypes.c_int(1)
            for attr in (20, 19):
                if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(enabled), ctypes.sizeof(enabled)) == 0:
                    break
            try:
                corner = ctypes.c_int(2)
                ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(corner), ctypes.sizeof(corner))
            except Exception:
                pass
        except Exception:
            pass

    def open_connect_dialog():
        existing = holder.get("_dialog")
        if existing is not None:
            try:
                if existing.winfo_exists():
                    existing.deiconify()
                    existing.lift()
                    existing.focus_force()
                    return
            except Exception:
                pass
            holder["_dialog"] = None

        cfg = holder.get("config") or {}
        prefill_email = args.email or cfg.get("tapo_email") or os.environ.get("TAPO_EMAIL", "")
        prefill_password = args.password or cfg.get("tapo_password") or os.environ.get("TAPO_PASSWORD", "")
        prefill_ip = args.ip or cfg.get("tapo_device_ip") or os.environ.get("TAPO_DEVICE_IP", "")

        top = tk.Toplevel(root)
        holder["_dialog"] = top
        top.title("Connect Tapo L900")
        top.configure(bg=BG)
        top.resizable(False, False)
        top.transient(root)
        dw, dh = 460, 500
        try:
            root.update_idletasks()
            px = root.winfo_rootx() + (root.winfo_width() - dw) // 2
            py = root.winfo_rooty() + (root.winfo_height() - dh) // 2
            top.geometry(f"{dw}x{dh}+{max(0, px)}+{max(0, py)}")
        except Exception:
            top.geometry(f"{dw}x{dh}")
        _apply_dark_titlebar(top)

        card_cv = tk.Canvas(top, width=dw, height=dh, bg=BG, highlightthickness=0, bd=0)
        card_cv.pack(fill="both", expand=True)
        round_rect(card_cv, 12, 12, dw - 12, dh - 12, 18, fill=SURFACE, outline=BORDER)
        round_rect(card_cv, 32, 34, 38, 62, 3, fill=ACCENT, outline="")
        card_cv.create_text(48, 34, text="Connect your Tapo strip", anchor="w", fill=TEXT, font=(FONT, 15, "bold"))
        card_cv.create_text(48, 62, text="Enter the TP-Link account and the L900's local IP address.", anchor="w", fill=MUTED, font=(FONT, 9))

        def field_label(y, text):
            lab = tk.Label(card_cv, text=text, fg=MUTED, bg=SURFACE, font=(FONT, 8, "bold"))
            lab.place(x=34, y=y)

        def make_entry(y, value, show=None):
            e = tk.Entry(
                card_cv, bg=SURFACE_2, fg=TEXT, insertbackground=TEXT, relief="flat",
                highlightthickness=1, highlightbackground=BORDER, highlightcolor=ACCENT,
                font=(FONT, 10), show=show or "",
            )
            e.place(x=34, y=y, width=dw - 68, height=32)
            if value:
                e.insert(0, value)
            return e

        field_label(88, "TAPO EMAIL")
        email_e = make_entry(104, prefill_email)
        field_label(146, "TAPO PASSWORD")
        pw_e = make_entry(162, prefill_password, show="•")
        field_label(204, "DEVICE IP ADDRESS")
        ip_e = make_entry(220, prefill_ip)
        ip_hint = tk.Label(card_cv, text="Find it in the Tapo app: Device Settings > Device Info.", fg=MUTED,
                           bg=SURFACE, font=(FONT, 8))
        ip_hint.place(x=34, y=256)

        save_var = tk.BooleanVar(value=True)
        save_cb = tk.Checkbutton(
            card_cv, text="Save to config.json on this PC (plain text)", variable=save_var,
            bg=SURFACE, fg=TEXT, activebackground=SURFACE, activeforeground=TEXT,
            selectcolor=SURFACE_2, highlightthickness=0, bd=0, font=(FONT, 9),
            cursor="hand2",
        )
        save_cb.place(x=30, y=280)

        dlg_status = tk.Label(card_cv, text="", fg=MUTED, bg=SURFACE, font=(FONT, 9),
                              justify="left", wraplength=dw - 68, anchor="nw")
        dlg_status.place(x=34, y=312)

        def close_dialog():
            holder["_dialog"] = None
            try:
                top.destroy()
            except Exception:
                pass

        btn_y = dh - 58
        connect_btn = tk.Button(
            card_cv, text="Connect", bg=ACCENT, fg="#ffffff", activebackground=ACCENT_HOVER,
            activeforeground="#ffffff", relief="flat", bd=0, highlightthickness=0,
            font=(FONT, 10, "bold"), cursor="hand2", padx=18, pady=8,
        )
        connect_btn.place(x=34, y=btn_y, width=120, height=36)
        cancel_btn = tk.Button(
            card_cv, text="Close", command=close_dialog, bg=SURFACE_2, fg=TEXT,
            activebackground=SURFACE_HOVER, activeforeground=TEXT, relief="flat", bd=0,
            highlightthickness=0, font=(FONT, 10, "bold"), cursor="hand2", padx=18, pady=8,
        )
        cancel_btn.place(x=162, y=btn_y, width=90, height=36)

        def submit(_e=None):
            em = email_e.get().strip()
            pw = pw_e.get()
            ip_v = ip_e.get().strip()
            if not em or not pw or not ip_v:
                dlg_status.config(text="Enter your Tapo email, password, and the strip's IP address.", fg="#f87171")
                return
            if args.dry_run:
                dlg_status.config(text="Running in dry-run mode; device connection is disabled.", fg=AMBER)
                return
            fut = request_connect(em, pw, ip_v, bool(save_var.get()))
            if fut is None:
                dlg_status.config(text="Controller is still starting, try again in a moment.", fg=AMBER)
                return
            connect_btn.config(state="disabled", text="Connecting...", bg=SURFACE_2, cursor="")
            dlg_status.config(text=f"Connecting to {ip_v} ...", fg=MUTED)

            def poll_result():
                try:
                    if not top.winfo_exists():
                        return
                except Exception:
                    return
                if fut.done():
                    ok = False
                    err = None
                    try:
                        ok = bool(fut.result())
                    except Exception as e:
                        err = str(e)
                    if ok:
                        detail = holder.get("conn_detail") or ip_v
                        now_msg = holder.get("conn_message") or "Connected"
                        connect_btn.config(state="disabled", text="Connected", bg=GREEN, cursor="")
                        if now_msg.startswith("Connected, but"):
                            dlg_status.config(text=now_msg, fg=AMBER)
                            top.after(2200, close_dialog)
                        else:
                            dlg_status.config(text=f"Connected! {detail}", fg=GREEN)
                            top.after(700, close_dialog)
                    else:
                        msg = err or holder.get("conn_message") or "Connection failed"
                        if msg.startswith("Connected"):
                            msg = "Connected, but saving config failed (check folder permissions)."
                        dlg_status.config(text=msg, fg="#f87171")
                        connect_btn.config(state="normal", text="Connect", bg=ACCENT, cursor="hand2")
                    return
                if not holder.get("connecting"):
                    top.after(120, poll_result)
                else:
                    top.after(150, poll_result)

            top.after(100, poll_result)

        connect_btn.config(command=submit)
        email_e.bind("<Return>", lambda _e: pw_e.focus_set())
        pw_e.bind("<Return>", lambda _e: ip_e.focus_set())
        ip_e.bind("<Return>", submit)
        top.protocol("WM_DELETE_WINDOW", close_dialog)
        top.after(80, lambda: (email_e.focus_set() if not prefill_email else (pw_e.focus_set() if not prefill_password else (ip_e.focus_set() if not prefill_ip else connect_btn.focus_set()))))

    # ------------------------------------------------------------------
    # Footer + refresh loop
    # ------------------------------------------------------------------
    put(tk.Label(canvas, textvariable=status_var, fg=MUTED, bg=BG, font=(FONT, 9)), 28, 666)
    tk.Label(canvas, text="v0.2.5-beta", fg=MUTED, bg=BG, font=(FONT, 9)).place(x=852, y=666, anchor="ne")

    def refresh_status():
        r = holder.get("renderer")
        led = holder.get("led")

        connecting = bool(holder.get("connecting"))
        connected = bool(holder.get("connected"))
        stop = holder.get("stop")
        if connecting:
            canvas.itemconfig(conn_dot, fill=AMBER)
            canvas.itemconfig(conn_text, text="Connecting")
        elif connected:
            canvas.itemconfig(conn_dot, fill=GREEN)
            canvas.itemconfig(conn_text, text="Connected")
        elif stop is not None:
            canvas.itemconfig(conn_dot, fill="#ef4444")
            canvas.itemconfig(conn_text, text="Not connected")
        else:
            canvas.itemconfig(conn_dot, fill=AMBER)
            canvas.itemconfig(conn_text, text="Starting")

        conn_key = ("connecting" if connecting else "connected" if connected else "disconnected" if stop is not None else "starting", holder.get("conn_message"))
        if holder.get("_last_conn_key") != conn_key:
            holder["_last_conn_key"] = conn_key
            if connecting:
                status_var.set("Connecting to Tapo device...")
            elif connected and not args.dry_run:
                detail = holder.get("conn_detail")
                status_var.set(f"Connected to Tapo device{f' at {detail}' if detail else ''}")
            elif connected and args.dry_run:
                status_var.set("Dry-run mode - LED output is simulated")
            elif stop is not None:
                msg = holder.get("conn_message") or "Not connected"
                if msg == "Not connected":
                    status_var.set("Not connected - click the connection badge to connect your Tapo strip")
                else:
                    status_var.set(msg)

        if r and led:
            st = r.state
            current_mode = str(holder.get("mode", "manual")).lower()
            mode_stat_var.set(mode_labels.get(current_mode, current_mode.upper()))
            flag_stat_var.set(st.flag)
            update_pit_visual(st.pit_limiter)
            bright_now = int(led.master_brightness)
            bright_stat_var.set(f"{bright_now}%")
            brightness_pct.config(text=f"{bright_now}%")
            if abs(brightness_slider._value - bright_now) > 0.5:
                brightness_slider.set_value(bright_now)
            active_flag = None if r.manual_override is not None else st.flag
            for fv, btn in flag_buttons.items():
                btn.set_selected(active_flag is not None and fv == active_flag)
            if r.manual_override is not None:
                status_var.set("Manual color active  ·  click Auto Race Mode to return")

        root.after(1000, refresh_status)

    def on_close():
        stop = holder.get("stop")
        if stop:
            try:
                stop.set()
            except Exception:
                pass
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.after(1000, refresh_status)
    root.mainloop()


def main():
    parser = argparse.ArgumentParser(description="Tapo L900 Race LED Controller (flags + pit limiter)")
    parser.add_argument("--mode", default="manual", choices=["f1", "acc", "ac", "iracing", "ams2", "manual"],
                        help="Telemetry source: f1, acc, ac, iracing, ams2, or manual (default: manual)")
    parser.add_argument("--host", default="0.0.0.0", help="UDP listen host for F1/AMS2 (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=20777, help="F1 UDP port (default: 20777)")
    parser.add_argument("--ams2-port", type=int, default=5606, help="AMS2 / Project CARS 2 UDP port (default: 5606)")
    parser.add_argument("--ip", default=None, help="Tapo device IP (overrides config, direct tapo backend)")
    parser.add_argument("--email", default=None, help="Tapo account email (overrides config, direct tapo backend)")
    parser.add_argument("--password", default=None, help="Tapo account password (overrides config, direct tapo backend)")
    parser.add_argument("--backend", default=None, choices=["tapo-rest", "tapo"], help="Backend: tapo (default) or tapo-rest")
    parser.add_argument("--rest-url", default=None, help="tapo-rest base URL (default: http://localhost:8000)")
    parser.add_argument("--api-key", default=None, help="tapo-rest API key")
    parser.add_argument("--device-name", default=None, help="tapo-rest device name (as in devices.json)")
    parser.add_argument("--brightness", type=int, default=None, help="Master brightness 1-100 (default: 100)")
    parser.add_argument("--web-port", type=int, default=8765, help="Local web UI port for brightness slider (default: 8765, 0 to disable)")
    parser.add_argument("--dry-run", action="store_true", help="Do not connect to Tapo, just print LED changes")
    parser.add_argument("--no-gui", action="store_true", help="Run without GUI (console only)")
    args = parser.parse_args()

    print("=== Tapo L900 Race LED Controller ===")
    print(f"Mode: {args.mode}")

    if args.no_gui:
        try:
            asyncio.run(async_main(args))
        except KeyboardInterrupt:
            print("\n[MAIN] Interrupted.")
        return

    try:
        run_gui(args)
    except Exception as e:
        print(f"[MAIN] GUI failed ({e}), falling back to console mode.")
        try:
            asyncio.run(async_main(args))
        except KeyboardInterrupt:
            print("\n[MAIN] Interrupted.")


if __name__ == "__main__":
    main()
