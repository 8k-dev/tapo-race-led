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
        if self.dry_run:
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

    mode = args.mode.lower()
    if mode == "demo" or mode not in ("f1", "acc", "manual"):
        if mode == "demo":
            print("[MAIN] Demo mode removed; using manual mode.")
        mode = "manual"

    # Renderer loop
    tasks.append(asyncio.create_task(renderer.run(stop_event), name="renderer"))

    # Web UI (brightness slider)
    tasks.append(asyncio.create_task(start_web_ui(led, renderer, mode, args.web_port, stop_event), name="webui"))
    if mode == "manual":
        renderer.update_state(RaceState(flag=Flag.GREEN, game_active=True))
        tasks.append(asyncio.create_task(keyboard_loop(renderer, stop_event, renderer.state, enable_manual=True, led=led), name="keyboard"))
    elif mode == "f1":
        source = F1TelemetrySource(host=args.host, port=args.port)
        # bridge: periodically copy source state to renderer
        async def bridge():
            while not stop_event.is_set():
                renderer.update_state(source.state)
                await asyncio.sleep(0.05)
        tasks.append(asyncio.create_task(source.run(stop_event), name="f1"))
        tasks.append(asyncio.create_task(bridge(), name="bridge"))
        tasks.append(asyncio.create_task(keyboard_loop(renderer, stop_event, source.state, enable_manual=True, led=led), name="keyboard"))
    elif mode == "acc":
        source = ACCTelemetrySource()
        async def bridge():
            while not stop_event.is_set():
                renderer.update_state(source.state)
                await asyncio.sleep(0.05)
        tasks.append(asyncio.create_task(source.run(stop_event), name="acc"))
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
    holder = {"led": None, "renderer": None, "stop": None}

    def start_controller():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def runner():
            # build config like async_main
            cfg = {}
            if CONFIG_PATH.exists():
                try:
                    cfg.update(load_config())
                except Exception:
                    if not args.dry_run:
                        raise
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
                        return
                else:
                    if not email or not password or not ip:
                        print("[ERROR] Missing Tapo credentials/device IP for direct tapo backend.")
                        return

            led = TapoLED(email=email, password=password, ip=ip, dry_run=args.dry_run,
                          backend=backend, rest_url=rest_url, rest_api_key=rest_api_key,
                          rest_device=rest_device, brightness=brightness)
            await led.connect()
            renderer = RaceLEDRenderer(led, hz=10.0)
            stop_event = asyncio.Event()
            holder["led"] = led
            holder["renderer"] = renderer
            holder["stop"] = stop_event

            initial_mode = args.mode.lower()
            if initial_mode == "demo" or initial_mode not in ("f1", "acc", "manual"):
                initial_mode = "manual"
            holder["mode"] = initial_mode
            holder["desired_mode"] = initial_mode

            base_tasks = []
            base_tasks.append(asyncio.create_task(renderer.run(stop_event), name="renderer"))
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
                elif mode == "f1":
                    source = F1TelemetrySource(host=args.host, port=args.port)

                    async def bridge_f1():
                        while not stop_event.is_set():
                            renderer.update_state(source.state)
                            await asyncio.sleep(0.05)

                    mode_tasks.append(asyncio.create_task(source.run(stop_event), name="f1"))
                    mode_tasks.append(asyncio.create_task(bridge_f1(), name="bridge-f1"))
                elif mode == "acc":
                    source = ACCTelemetrySource()

                    async def bridge_acc():
                        while not stop_event.is_set():
                            renderer.update_state(source.state)
                            await asyncio.sleep(0.05)

                    mode_tasks.append(asyncio.create_task(source.run(stop_event), name="acc"))
                    mode_tasks.append(asyncio.create_task(bridge_acc(), name="bridge-acc"))
                else:
                    print(f"[ERROR] Unknown mode: {mode}")
                    renderer.update_state(RaceState(flag=Flag.NONE, pit_limiter=False, in_pit_lane=False, game_active=False))

            async def mode_supervisor():
                nonlocal current_mode
                while not stop_event.is_set():
                    desired = (holder.get("desired_mode") or "manual").lower()
                    if desired not in ("f1", "acc", "manual"):
                        desired = "manual"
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
    BG = "#0e1117"
    SURFACE = "#161b26"
    SURFACE_2 = "#1e2533"
    BORDER = "#2a3346"
    TEXT = "#e7eaf2"
    MUTED = "#8b95a7"
    ACCENT = "#4c8dff"
    ACCENT_HOVER = "#3a77e0"
    GREEN = "#22c55e"
    AMBER = "#f59e0b"
    FONT = "Segoe UI"

    root = tk.Tk()
    root.title("Tapo Race LED")
    root.geometry("640x740")
    root.minsize(600, 680)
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

    # Dark native title bar on Windows 10/11
    try:
        import ctypes
        root.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
        enabled = ctypes.c_int(1)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (new/old builds)
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(enabled), ctypes.sizeof(enabled)) == 0:
                break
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

    from tkinter import ttk

    # Tame the Combobox dropdown list colors (classic tk option database)
    root.option_add("*TCombobox*Listbox.background", SURFACE_2)
    root.option_add("*TCombobox*Listbox.foreground", TEXT)
    root.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
    root.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")

    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except Exception:
        pass
    style.configure(".", background=BG, foreground=TEXT, font=(FONT, 10))
    style.configure(
        "TCombobox",
        fieldbackground=SURFACE_2,
        background=SURFACE_2,
        foreground=TEXT,
        arrowcolor=TEXT,
        bordercolor=BORDER,
        lightcolor=SURFACE_2,
        darkcolor=SURFACE_2,
        padding=6,
    )
    style.map(
        "TCombobox",
        fieldbackground=[("readonly", SURFACE_2)],
        foreground=[("readonly", TEXT)],
        selectbackground=[("readonly", SURFACE_2)],
        selectforeground=[("readonly", TEXT)],
    )
    style.configure(
        "Horizontal.TScale",
        background=SURFACE,
        troughcolor=BORDER,
        bordercolor=SURFACE,
        lightcolor=ACCENT,
        darkcolor=ACCENT,
    )

    def make_card():
        outer = tk.Frame(root, bg=SURFACE, highlightbackground=BORDER, highlightthickness=1, bd=0)
        outer.pack(fill="x", padx=18, pady=(0, 8))
        inner = tk.Frame(outer, bg=SURFACE)
        inner.pack(fill="x", padx=16, pady=10)
        return inner

    def card_title(parent, text):
        return tk.Label(parent, text=text, font=(FONT, 9, "bold"), bg=SURFACE, fg=MUTED)

    def action_button(parent, text, command, bg=SURFACE_2, fg=TEXT, hover=BORDER, **kw):
        btn = tk.Button(
            parent,
            text=text,
            command=command,
            bg=bg,
            fg=fg,
            activebackground=hover,
            activeforeground=fg,
            relief="flat",
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            font=(FONT, 10, "bold"),
            padx=12,
            pady=8,
            **kw,
        )
        btn.bind("<Enter>", lambda _e: btn.configure(bg=hover))
        btn.bind("<Leave>", lambda _e: btn.configure(bg=bg))
        return btn

    # Header
    header = tk.Frame(root, bg=BG)
    header.pack(fill="x", padx=18, pady=(14, 10))

    brand = tk.Frame(header, bg=BG)
    brand.pack(side="left")
    tk.Label(brand, text="TAPO RACE LED", font=(display_font, 17, "bold"), bg=BG, fg=TEXT).pack(anchor="w")
    tk.Label(brand, text="Tapo L900 · live race flags", font=(FONT, 9), bg=BG, fg=MUTED).pack(anchor="w", pady=(2, 0))

    status_var = tk.StringVar(value="Starting...")
    conn_var = tk.StringVar(value="● Connecting")
    conn_pill = tk.Label(header, textvariable=conn_var, font=(FONT, 9, "bold"), bg=SURFACE, fg=AMBER, padx=12, pady=7)
    conn_pill.pack(side="right", pady=(6, 0))

    # Game / telemetry selector (segmented control)
    game = make_card()
    card_title(game, "GAME").pack(anchor="w")
    tk.Label(game, text="Telemetry source", font=(FONT, 13, "bold"), bg=SURFACE, fg=TEXT).pack(anchor="w", pady=(2, 8))

    initial_mode = str(args.mode).lower()
    if initial_mode not in ("f1", "acc", "manual"):
        initial_mode = "manual"
    holder["desired_mode"] = initial_mode

    mode_hints = {
        "f1": "F1 UDP telemetry  -  port 20777",
        "acc": "ACC shared memory  -  same PC as the game",
        "manual": "No telemetry  -  control everything from this window",
    }
    mode_hint_var = tk.StringVar(value=mode_hints[initial_mode])

    segment_row = tk.Frame(game, bg=SURFACE)
    segment_row.pack(fill="x")

    game_modes = [("f1", "F1"), ("acc", "ACC"), ("manual", "Manual")]
    segment_buttons = {}

    def paint_segments(active):
        for key, btn in segment_buttons.items():
            if key == active:
                btn.configure(bg=ACCENT, fg="#ffffff", activebackground=ACCENT_HOVER, activeforeground="#ffffff")
            else:
                btn.configure(bg=SURFACE_2, fg=TEXT, activebackground=BORDER, activeforeground=TEXT)

    def on_mode_change(desired):
        if desired not in ("f1", "acc", "manual"):
            desired = "manual"
        holder["desired_mode"] = desired
        paint_segments(desired)
        mode_hint_var.set(mode_hints[desired])
        status_var.set(f"Switching to {desired.upper()}...")

    for key, label in game_modes:
        b = tk.Button(
            segment_row,
            text=label,
            command=lambda k=key: on_mode_change(k),
            bg=SURFACE_2,
            fg=TEXT,
            activebackground=BORDER,
            activeforeground=TEXT,
            relief="flat",
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            font=(FONT, 10, "bold"),
            padx=10,
            pady=10,
        )
        b.pack(side="left", expand=True, fill="x", padx=(0 if key == "f1" else 6, 0))
        segment_buttons[key] = b

    paint_segments(initial_mode)

    tk.Label(game, textvariable=mode_hint_var, font=(FONT, 9), bg=SURFACE, fg=MUTED).pack(anchor="w", pady=(8, 0))

    # Brightness
    bright = make_card()
    bright_row = tk.Frame(bright, bg=SURFACE)
    bright_row.pack(fill="x")
    tk.Label(bright_row, text="Brightness", font=(FONT, 11, "bold"), bg=SURFACE, fg=TEXT).pack(side="left")
    brightness_var = tk.DoubleVar(value=float(args.brightness or 100))
    brightness_label = tk.Label(bright_row, text=f"{int(brightness_var.get())}%", font=(FONT, 11, "bold"), bg=SURFACE, fg=ACCENT)
    brightness_label.pack(side="right")

    def on_brightness(val):
        v = int(float(val))
        brightness_label.config(text=f"{v}%")
        led = holder.get("led")
        if led:
            led.set_master_brightness(v)

    brightness_slider = ttk.Scale(bright, from_=1, to=100, orient="horizontal", variable=brightness_var, command=on_brightness)
    brightness_slider.pack(fill="x", pady=(8, 2))

    # Live status
    stat = make_card()
    card_title(stat, "STATUS").pack(anchor="w")
    status_label = tk.Label(stat, textvariable=status_var, font=(FONT, 10), bg=SURFACE, fg=ACCENT, wraplength=560, justify="left")
    status_label.pack(anchor="w", pady=(4, 0))

    # Manual color
    color_card = make_card()
    card_title(color_card, "MANUAL COLOR").pack(anchor="w")
    tk.Label(color_card, text="Pick a color for the strip", font=(FONT, 13, "bold"), bg=SURFACE, fg=TEXT).pack(anchor="w", pady=(2, 8))

    def apply_manual_color(h, s, b):
        r = holder.get("renderer")
        led = holder.get("led")
        if r:
            r.manual_override = (h, s, b)
            if led:
                led._last_color = None
            status_var.set(f"Manual color applied · H {h}° S {s}% B {b}%")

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
    swatch_grid = tk.Frame(color_card, bg=SURFACE)
    swatch_grid.pack(fill="x", pady=(4, 10))
    for idx, (name, h, s, b, hex_color) in enumerate(swatches):
        text_fg = "#0b0e14" if name in ("Green", "Yellow", "Cyan", "Orange", "White") else "#ffffff"
        btn = tk.Button(
            swatch_grid,
            text=name,
            bg=hex_color,
            fg=text_fg,
            activebackground=hex_color,
            activeforeground=text_fg,
            relief="flat",
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            font=(FONT, 9, "bold"),
            padx=8,
            pady=8,
            command=lambda h=h, s=s, b=b: apply_manual_color(h, s, b),
        )
        btn.grid(row=idx // 4, column=idx % 4, padx=(0 if idx % 4 == 0 else 6, 0), pady=3, sticky="we")
    for c in range(4):
        swatch_grid.columnconfigure(c, weight=1)

    color_actions = tk.Frame(color_card, bg=SURFACE)
    color_actions.pack(fill="x")
    action_button(color_actions, "Pick Color...", pick_color).pack(side="left")
    action_button(color_actions, "Auto Race Mode", back_to_auto, bg=ACCENT, fg="#ffffff", hover=ACCENT_HOVER).pack(side="left", padx=(8, 0))

    # Race flags
    flag_card = make_card()
    card_title(flag_card, "RACE FLAGS").pack(anchor="w")
    tk.Label(flag_card, text="Manual override", font=(FONT, 13, "bold"), bg=SURFACE, fg=TEXT).pack(anchor="w", pady=(2, 8))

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

    def toggle_pit():
        r = holder.get("renderer")
        if not r:
            return
        r.manual_override = None
        st = r.state
        st.pit_limiter = not st.pit_limiter
        st.game_active = True
        r.update_state(st)
        status_var.set(f"Pit limiter {'ON' if st.pit_limiter else 'OFF'}")

    flag_grid = tk.Frame(flag_card, bg=SURFACE)
    flag_grid.pack(fill="x")

    flag_buttons = [
        ("Green", Flag.GREEN, "#22c55e"),
        ("Yellow", Flag.YELLOW, "#eab308"),
        ("Red", Flag.RED, "#ef4444"),
        ("Blue", Flag.BLUE, "#3b82f6"),
        ("Safety Car", Flag.SC, "#f59e0b"),
        ("VSC", Flag.VSC, "#f97316"),
        ("Checkered", Flag.CHECKERED, "#94a3b8"),
        ("Clear", Flag.NONE, "#475569"),
    ]
    for idx, (name, flag_name, hex_color) in enumerate(flag_buttons):
        text_fg = "#0b0e14" if name in ("Green", "Yellow", "Checkered") else "#ffffff"
        btn = tk.Button(
            flag_grid,
            text=name,
            bg=hex_color,
            fg=text_fg,
            activebackground=hex_color,
            activeforeground=text_fg,
            relief="flat",
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            font=(FONT, 9, "bold"),
            padx=8,
            pady=8,
            command=lambda f=flag_name: set_flag(f),
        )
        btn.grid(row=idx // 4, column=idx % 4, padx=(0 if idx % 4 == 0 else 6, 0), pady=3, sticky="we")
    for c in range(4):
        flag_grid.columnconfigure(c, weight=1)

    action_button(flag_card, "Toggle Pit Limiter", toggle_pit, bg="#0e7490", fg="#ffffff", hover="#0891b2").pack(fill="x", pady=(8, 0))

    def refresh_status():
        r = holder.get("renderer")
        led = holder.get("led")
        if led is not None:
            conn_var.set("● Connected")
            conn_pill.config(fg=GREEN)
        elif holder.get("stop") is not None:
            conn_var.set("● Connecting")
            conn_pill.config(fg=AMBER)
        else:
            conn_var.set("● Starting")
            conn_pill.config(fg=AMBER)

        if r and led:
            st = r.state
            current_mode = str(holder.get("mode", "manual")).upper()
            mode_txt = "Manual color" if r.manual_override else f"Race mode · {current_mode}"
            status_var.set(
                f"{mode_txt}    |    Flag: {st.flag}    |    Pit limiter: {'ON' if st.pit_limiter else 'OFF'}    |    Brightness: {led.master_brightness}%"
            )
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
    parser.add_argument("--mode", default="manual", choices=["f1", "acc", "manual"],
                        help="Telemetry source: f1, acc, or manual (default: manual)")
    parser.add_argument("--host", default="0.0.0.0", help="F1 UDP listen host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=20777, help="F1 UDP port (default: 20777)")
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
