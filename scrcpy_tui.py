#!/usr/bin/env python3
"""
scrcpy_tui.py - Clean, zero-dependency TUI launcher for scrcpy / scrcpy_op.

Queries the connected Android device via ADB and scrcpy (--list-displays,
--list-encoders, dumpsys display, wm size) to populate supported resolutions,
refresh rates / FPS, hardware/software encoders, audio options, and scrcpy_op
performance toggles, then launches scrcpy directly.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import curses
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional


CONFIG_PATH = Path.home() / ".config" / "scrcpy_op" / "tui.json"


@dataclass
class AdbDevice:
    serial: str
    state: str
    model: str = ""
    transport: str = "usb"

    def label(self) -> str:
        name = self.model or self.serial
        return f"{name} ({self.serial}, {self.transport})"


@dataclass
class DisplayEntry:
    display_id: int
    width: int
    height: int

    def label(self) -> str:
        return f"Display {self.display_id} ({self.width}x{self.height})"


@dataclass
class EncoderEntry:
    codec: str
    name: str
    kind: str  # "hw" or "sw"
    vendor: bool = False
    is_alias: bool = False

    def label(self) -> str:
        tag = "HW" if self.kind == "hw" else "SW"
        extra = " vendor" if self.vendor else ""
        return f"{self.name} [{tag}{extra}]"


@dataclass
class DeviceCapabilities:
    device: Optional[AdbDevice] = None
    device_banner: str = ""
    displays: list[DisplayEntry] = field(default_factory=list)
    physical_width: int = 0
    physical_height: int = 0
    density: int = 0
    active_fps: float = 0.0
    supported_fps: list[int] = field(default_factory=list)
    video_encoders: list[EncoderEntry] = field(default_factory=list)
    audio_encoders: list[EncoderEntry] = field(default_factory=list)
    probe_error: str = ""


def repo_root() -> Path:
    return Path(__file__).resolve().parent


def find_scrcpy_binary(override: Optional[str] = None) -> str:
    if override:
        return override
    root = repo_root()
    candidates = [
        root / "build-opt" / "app" / "scrcpy",
        root / "build" / "app" / "scrcpy",
        root / "build-baseline" / "app" / "scrcpy",
    ]
    for path in candidates:
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    found = shutil.which("scrcpy")
    return found or "scrcpy"


def find_server_path(override: Optional[str] = None) -> Optional[str]:
    if override:
        return override
    env_srv = os.environ.get("SCRCPY_SERVER_PATH")
    if env_srv and Path(env_srv).is_file():
        return env_srv
    root = repo_root()
    candidates = [
        root.parent / "scrcpy-server-opt",
        root / "build-opt" / "server" / "scrcpy-server",
        root / "server" / "build" / "outputs" / "apk" / "release" / "server-release-unsigned.apk",
        root / "build" / "server" / "scrcpy-server",
        root / "scrcpy-server",
    ]
    for path in candidates:
        if path.is_file():
            return str(path)
    return None


def find_icon_dir() -> Optional[str]:
    env_dir = os.environ.get("SCRCPY_ICON_DIR")
    if env_dir and Path(env_dir).is_dir():
        return env_dir
    candidate = repo_root() / "app" / "data"
    if candidate.is_dir():
        return str(candidate)
    return None


def build_base_env(server_path: Optional[str]) -> dict[str, str]:
    env = os.environ.copy()
    if server_path:
        env["SCRCPY_SERVER_PATH"] = server_path
    icon_dir = find_icon_dir()
    if icon_dir:
        env["SCRCPY_ICON_DIR"] = icon_dir
    return env


def run_cmd(cmd: list[str], env: Optional[dict[str, str]] = None, timeout: float = 8.0) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout
    except (OSError, subprocess.TimeoutExpired) as exc:
        return -1, str(exc)


def list_adb_devices() -> list[AdbDevice]:
    rc, out = run_cmd(["adb", "devices", "-l"], timeout=4.0)
    if rc != 0:
        return []
    devices: list[AdbDevice] = []
    for line in out.splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        if state != "device":
            continue
        model = ""
        for tok in parts[2:]:
            if tok.startswith("model:"):
                model = tok.split(":", 1)[1].replace("_", " ")
                break
        transport = "tcpip" if ":" in serial else "usb"
        devices.append(AdbDevice(serial=serial, state=state, model=model, transport=transport))
    return devices


def probe_device(
    device: Optional[AdbDevice],
    scrcpy_bin: str,
    server_path: Optional[str],
) -> DeviceCapabilities:
    caps = DeviceCapabilities(device=device)
    if device is None:
        caps.probe_error = "No ADB device connected"
        return caps

    env = build_base_env(server_path)

    def _query_scrcpy_lists() -> tuple[int, str]:
        return run_cmd(
            [scrcpy_bin, "-s", device.serial, "--list-displays", "--list-encoders"],
            env=env,
            timeout=8.0,
        )

    def _query_adb_display() -> tuple[int, str]:
        shell_cmd = (
            "wm size; wm density; "
            "dumpsys display | grep -E "
            "'supportedRefreshRates|supportedModes|DisplayModeRecord|renderFrameRate|mActiveSfDisplayMode|mOverrideDisplayInfo' "
            "| head -n 40"
        )
        return run_cmd(["adb", "-s", device.serial, "shell", shell_cmd], timeout=6.0)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f_scrcpy = pool.submit(_query_scrcpy_lists)
        f_adb = pool.submit(_query_adb_display)
        rc_sc, out_sc = f_scrcpy.result()
        rc_adb, out_adb = f_adb.result()

    # Parse scrcpy --list-displays --list-encoders
    if rc_sc == 0:
        for line in out_sc.splitlines():
            m_dev = re.search(r"\[server\]\s+INFO:\s+Device:\s+(.+)", line)
            if m_dev:
                caps.device_banner = m_dev.group(1).strip()
                continue

            m_disp = re.search(r"--display-id=(\d+)\s+\((\d+)x(\d+)\)", line)
            if m_disp:
                caps.displays.append(
                    DisplayEntry(
                        display_id=int(m_disp.group(1)),
                        width=int(m_disp.group(2)),
                        height=int(m_disp.group(3)),
                    )
                )
                continue

            m_venc = re.search(
                r"--video-codec=(\S+)\s+--video-encoder=(\S+)\s+\((hw|sw)\)(.*)",
                line,
            )
            if m_venc:
                tail = m_venc.group(4)
                caps.video_encoders.append(
                    EncoderEntry(
                        codec=m_venc.group(1),
                        name=m_venc.group(2),
                        kind=m_venc.group(3),
                        vendor="[vendor]" in tail,
                        is_alias="(alias for" in tail,
                    )
                )
                continue

            m_aenc = re.search(
                r"--audio-codec=(\S+)\s+--audio-encoder=(\S+)\s+\((hw|sw)\)(.*)",
                line,
            )
            if m_aenc:
                tail = m_aenc.group(4)
                caps.audio_encoders.append(
                    EncoderEntry(
                        codec=m_aenc.group(1),
                        name=m_aenc.group(2),
                        kind=m_aenc.group(3),
                        vendor="[vendor]" in tail,
                        is_alias="(alias for" in tail,
                    )
                )
                continue
    else:
        caps.probe_error = f"scrcpy list failed: {out_sc.strip()[:80]}"

    # Parse adb wm size / wm density / dumpsys display
    if rc_adb == 0:
        m_size = re.search(r"(?:Override|Physical) size:\s*(\d+)x(\d+)", out_adb)
        if m_size:
            caps.physical_width = int(m_size.group(1))
            caps.physical_height = int(m_size.group(2))

        m_dens = re.search(r"Override density:\s*(\d+)", out_adb) or re.search(
            r"Physical density:\s*(\d+)", out_adb
        )
        if m_dens:
            caps.density = int(m_dens.group(1))

        m_act = re.search(r"renderFrameRate\s+([0-9]+(?:\.[0-9]+)?)", out_adb) or re.search(
            r"mActiveSfDisplayMode=DisplayMode\{[^}]*peakRefreshRate=([0-9]+(?:\.[0-9]+)?)",
            out_adb,
        )
        if m_act:
            try:
                caps.active_fps = float(m_act.group(1))
            except ValueError:
                pass

        fps_set: set[int] = set()
        for m_rr in re.finditer(r"supportedRefreshRates\s*\[([^\]]+)\]", out_adb):
            for num in re.findall(r"[0-9]+(?:\.[0-9]+)?", m_rr.group(1)):
                val = int(round(float(num)))
                if 10 <= val <= 360:
                    fps_set.add(val)
        for m_mode in re.finditer(r"\bfps=([0-9]+(?:\.[0-9]+)?)", out_adb):
            val = int(round(float(m_mode.group(1))))
            if 10 <= val <= 360:
                fps_set.add(val)
        caps.supported_fps = sorted(fps_set)

    if not caps.displays and caps.physical_width and caps.physical_height:
        caps.displays.append(DisplayEntry(0, caps.physical_width, caps.physical_height))
    if caps.displays and not caps.physical_width:
        caps.physical_width = caps.displays[0].width
        caps.physical_height = caps.displays[0].height

    return caps


def compute_scaled_dims(w: int, h: int, max_size: int) -> tuple[int, int]:
    if max_size <= 0 or max(w, h) <= max_size:
        return w, h
    if w >= h:
        nh = int(round(h * max_size / w)) & ~7
        return max_size, max(8, nh)
    nw = int(round(w * max_size / h)) & ~7
    return max(8, nw), max_size


@dataclass
class LaunchConfig:
    serial: str = ""
    display_id: int = 0
    max_size: int = 0  # 0 = native
    new_display: str = ""  # "" = off
    max_fps: int = 0  # 0 = unlimited
    video_codec: str = "h264"
    video_encoder: str = ""  # "" = auto
    video_bit_rate: str = "8M"
    video_buffer: int = 0  # ms
    hwdec: str = "auto"
    orientation: str = "0"

    audio_enabled: bool = True
    audio_source: str = "output"
    audio_codec: str = "opus"
    audio_encoder: str = ""  # "" = auto
    audio_bit_rate: str = "128K"
    audio_buffer: int = 50
    audio_dup: bool = False

    fullscreen: bool = False
    always_on_top: bool = False
    stay_awake: bool = True
    turn_screen_off: bool = False
    power_off_on_close: bool = False
    print_fps: bool = False
    no_control: bool = False
    no_mipmaps: bool = False
    keyboard_mode: str = "sdk"
    mouse_mode: str = "sdk"
    record_file: str = ""
    extra_args: str = ""

    # scrcpy_op performance env toggles
    vsync: bool = False
    audio_keep_open: bool = False
    eventfd_wakeup: bool = True

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "LaunchConfig":
        cfg = cls()
        for k, v in data.items():
            if hasattr(cfg, k):
                setattr(cfg, k, v)
        return cfg


def load_saved_config() -> LaunchConfig:
    try:
        if CONFIG_PATH.is_file():
            return LaunchConfig.from_dict(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        pass
    return LaunchConfig()


def save_config(cfg: LaunchConfig) -> bool:
    try:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(json.dumps(cfg.to_dict(), indent=2) + "\n", encoding="utf-8")
        return True
    except OSError:
        return False


def build_command(
    cfg: LaunchConfig,
    scrcpy_bin: str,
    server_path: Optional[str],
) -> tuple[dict[str, str], list[str]]:
    env_overrides: dict[str, str] = {}
    if server_path:
        env_overrides["SCRCPY_SERVER_PATH"] = server_path
    icon_dir = find_icon_dir()
    if icon_dir:
        env_overrides["SCRCPY_ICON_DIR"] = icon_dir
    if cfg.vsync:
        env_overrides["SCRCPY_VSYNC"] = "1"
    if cfg.audio_keep_open:
        env_overrides["SCRCPY_AUDIO_KEEP_OPEN"] = "1"
    if not cfg.eventfd_wakeup:
        env_overrides["SCRCPY_NO_EVENTFD"] = "1"

    args: list[str] = [scrcpy_bin]
    if cfg.serial:
        args += ["-s", cfg.serial]

    if cfg.new_display:
        if cfg.new_display == "default":
            args.append("--new-display")
        else:
            args.append(f"--new-display={cfg.new_display}")
    elif cfg.display_id != 0:
        args.append(f"--display-id={cfg.display_id}")

    if cfg.max_size > 0:
        args.append(f"--max-size={cfg.max_size}")
    if cfg.max_fps > 0:
        args.append(f"--max-fps={cfg.max_fps}")
    if cfg.video_codec and cfg.video_codec != "h264":
        args.append(f"--video-codec={cfg.video_codec}")
    if cfg.video_encoder:
        args.append(f"--video-encoder={cfg.video_encoder}")
    if cfg.video_bit_rate and cfg.video_bit_rate != "8M":
        args.append(f"--video-bit-rate={cfg.video_bit_rate}")
    if cfg.video_buffer > 0:
        args.append(f"--video-buffer={cfg.video_buffer}")
    if cfg.hwdec and cfg.hwdec != "auto":
        args.append(f"--hwdec={cfg.hwdec}")
    if cfg.orientation and cfg.orientation != "0":
        args.append(f"--display-orientation={cfg.orientation}")

    if not cfg.audio_enabled:
        args.append("--no-audio")
    else:
        if cfg.audio_source and cfg.audio_source != "output":
            args.append(f"--audio-source={cfg.audio_source}")
        if cfg.audio_dup and cfg.audio_source == "playback":
            args.append("--audio-dup")
        if cfg.audio_codec and cfg.audio_codec != "opus":
            args.append(f"--audio-codec={cfg.audio_codec}")
        if cfg.audio_encoder and cfg.audio_codec != "raw":
            args.append(f"--audio-encoder={cfg.audio_encoder}")
        if cfg.audio_bit_rate and cfg.audio_bit_rate != "128K" and cfg.audio_codec != "raw":
            args.append(f"--audio-bit-rate={cfg.audio_bit_rate}")
        if cfg.audio_buffer != 50:
            args.append(f"--audio-buffer={cfg.audio_buffer}")

    if cfg.fullscreen:
        args.append("--fullscreen")
    if cfg.always_on_top:
        args.append("--always-on-top")
    if cfg.stay_awake:
        args.append("--stay-awake")
    if cfg.turn_screen_off:
        args.append("--turn-screen-off")
    if cfg.power_off_on_close:
        args.append("--power-off-on-close")
    if cfg.print_fps:
        args.append("--print-fps")
    if cfg.no_control:
        args.append("--no-control")
    if cfg.no_mipmaps:
        args.append("--no-mipmaps")
    if not cfg.no_control:
        if cfg.keyboard_mode != "sdk":
            args.append(f"--keyboard={cfg.keyboard_mode}")
        if cfg.mouse_mode != "sdk":
            args.append(f"--mouse={cfg.mouse_mode}")
    if cfg.record_file.strip():
        args.append(f"--record={cfg.record_file.strip()}")
    if cfg.extra_args.strip():
        try:
            args.extend(shlex.split(cfg.extra_args.strip()))
        except ValueError:
            args.extend(cfg.extra_args.strip().split())

    return env_overrides, args


def format_command_preview(env_overrides: dict[str, str], args: list[str]) -> str:
    env_parts = []
    for k, v in env_overrides.items():
        if k in ("SCRCPY_VSYNC", "SCRCPY_AUDIO_KEEP_OPEN", "SCRCPY_NO_EVENTFD"):
            env_parts.append(f"{k}={v}")
    cmd_parts = [Path(args[0]).name] + [shlex.quote(a) for a in args[1:]]
    return " ".join(env_parts + cmd_parts)


@dataclass
class MenuItem:
    kind: str  # "section" | "choice" | "bool" | "text" | "action"
    label: str
    key: str = ""
    hint: str = ""
    choices_fn: Optional[Callable[[], list[tuple[Any, str]]]] = None
    enabled_fn: Optional[Callable[[], bool]] = None


class ScrcpyTui:
    def __init__(
        self,
        stdscr: curses.window,
        scrcpy_bin: str,
        server_path: Optional[str],
        initial_serial: Optional[str],
    ) -> None:
        self.stdscr = stdscr
        self.scrcpy_bin = scrcpy_bin
        self.server_path = server_path
        self.cfg = load_saved_config()
        if initial_serial:
            self.cfg.serial = initial_serial
        self.devices: list[AdbDevice] = []
        self.caps = DeviceCapabilities()
        self.status_msg = "Enter:Pick/Launch  Space/←→:Toggle  1-4:Presets  0:Reset  G:Launch  Q:Quit"
        self.cursor = 0
        self.scroll = 0
        self.launch_requested = False

        self._init_colors()
        self._refresh_devices(show_loading=True)
        self.items = self._build_items()
        self._snap_cursor(1)

    def _init_colors(self) -> None:
        curses.curs_set(0)
        curses.use_default_colors()
        if curses.has_colors():
            curses.init_pair(1, curses.COLOR_BLACK, curses.COLOR_CYAN)    # Header / selected
            curses.init_pair(2, curses.COLOR_CYAN, -1)                    # Section header
            curses.init_pair(3, curses.COLOR_GREEN, -1)                   # Active / ON / Launch
            curses.init_pair(4, curses.COLOR_YELLOW, -1)                  # Preset / hint / warn
            curses.init_pair(5, curses.COLOR_WHITE, curses.COLOR_BLUE)    # Selected row
            curses.init_pair(6, curses.COLOR_BLACK, curses.COLOR_GREEN)   # Launch button selected
            curses.init_pair(7, curses.COLOR_RED, -1)                     # Error / OFF
            curses.init_pair(8, curses.COLOR_MAGENTA, -1)                 # Command preview

    def _draw_loading(self, text: str) -> None:
        self.stdscr.erase()
        h, w = self.stdscr.getmaxyx()
        y = max(0, h // 2)
        x = max(0, (w - len(text)) // 2)
        try:
            self.stdscr.addstr(y, x, text[: max(1, w - 1)], curses.color_pair(2) | curses.A_BOLD)
        except curses.error:
            pass
        self.stdscr.refresh()

    def _refresh_devices(self, show_loading: bool = False) -> None:
        if show_loading:
            self._draw_loading("Probing ADB devices, displays, refresh rates & encoders...")
        self.devices = list_adb_devices()
        selected: Optional[AdbDevice] = None
        if self.devices:
            for d in self.devices:
                if d.serial == self.cfg.serial:
                    selected = d
                    break
            if selected is None:
                selected = self.devices[0]
                self.cfg.serial = selected.serial
        else:
            self.cfg.serial = ""

        self.caps = probe_device(selected, self.scrcpy_bin, self.server_path)
        self._reconcile_config_with_caps()

    def _reconcile_config_with_caps(self) -> None:
        valid_ids = [d.display_id for d in self.caps.displays]
        if valid_ids and self.cfg.display_id not in valid_ids:
            self.cfg.display_id = valid_ids[0]

        vcodecs = self._supported_video_codecs()
        if vcodecs and self.cfg.video_codec not in vcodecs:
            self.cfg.video_codec = vcodecs[0]
            self.cfg.video_encoder = ""

        vencs = [e.name for e in self._video_encoders_for_codec(self.cfg.video_codec)]
        if self.cfg.video_encoder and self.cfg.video_encoder not in vencs:
            self.cfg.video_encoder = ""

        acodecs = self._supported_audio_codecs()
        if acodecs and self.cfg.audio_codec not in acodecs:
            self.cfg.audio_codec = acodecs[0]
            self.cfg.audio_encoder = ""

        aencs = [e.name for e in self._audio_encoders_for_codec(self.cfg.audio_codec)]
        if self.cfg.audio_encoder and self.cfg.audio_encoder not in aencs:
            self.cfg.audio_encoder = ""

    def _active_display(self) -> tuple[int, int]:
        for d in self.caps.displays:
            if d.display_id == self.cfg.display_id:
                return d.width, d.height
        if self.caps.physical_width and self.caps.physical_height:
            return self.caps.physical_width, self.caps.physical_height
        return 1920, 1080

    def _supported_video_codecs(self) -> list[str]:
        seen: list[str] = []
        for enc in self.caps.video_encoders:
            if enc.codec not in seen:
                seen.append(enc.codec)
        return seen or ["h264", "h265", "av1"]

    def _video_encoders_for_codec(self, codec: str) -> list[EncoderEntry]:
        primary = [e for e in self.caps.video_encoders if e.codec == codec and not e.is_alias]
        # Prefer HW encoders first
        primary.sort(key=lambda e: (0 if e.kind == "hw" else 1, 0 if e.vendor else 1, e.name))
        return primary

    def _supported_audio_codecs(self) -> list[str]:
        seen: list[str] = []
        for enc in self.caps.audio_encoders:
            if enc.codec not in seen:
                seen.append(enc.codec)
        if not seen:
            seen = ["opus", "aac", "flac"]
        if "raw" not in seen:
            seen.append("raw")
        return seen

    def _audio_encoders_for_codec(self, codec: str) -> list[EncoderEntry]:
        return [e for e in self.caps.audio_encoders if e.codec == codec and not e.is_alias]

    # --- Dynamic choice providers ---
    def _device_choices(self) -> list[tuple[Any, str]]:
        if not self.devices:
            return [("", "(No ADB device detected — press R to rescan)")]
        return [(d.serial, d.label()) for d in self.devices]

    def _display_choices(self) -> list[tuple[Any, str]]:
        if not self.caps.displays:
            return [(0, "Display 0 (default)")]
        return [(d.display_id, d.label()) for d in self.caps.displays]

    def _resolution_choices(self) -> list[tuple[Any, str]]:
        w, h = self._active_display()
        long_edge = max(w, h)
        choices: list[tuple[Any, str]] = [(0, f"Native ({w}x{h})")]
        presets = [2560, 2160, 1920, 1600, 1440, 1280, 1024, 960, 800, 720]
        for target in presets:
            if target < long_edge:
                sw, sh = compute_scaled_dims(w, h, target)
                pct = int(round(100.0 * target / long_edge))
                choices.append((target, f"{target}px ({sw}x{sh}, {pct}%)"))
        return choices

    def _new_display_choices(self) -> list[tuple[Any, str]]:
        return [
            ("", "Off (mirror physical display)"),
            ("default", "Auto (match main display)"),
            ("1920x1080/240", "1920x1080 @ 240 dpi (16:9 desktop)"),
            ("1920x1080/320", "1920x1080 @ 320 dpi (16:9 large UI)"),
            ("2560x1440/320", "2560x1440 @ 320 dpi (1440p)"),
            ("1280x720/200", "1280x720 @ 200 dpi (low-end)"),
        ]

    def _fps_choices(self) -> list[tuple[Any, str]]:
        hw_set = set(self.caps.supported_fps)
        active = int(round(self.caps.active_fps)) if self.caps.active_fps else 0
        all_fps = sorted(hw_set | {24, 30, 60})
        if hw_set:
            max_hw = max(hw_set)
            all_fps = [f for f in all_fps if f <= max_hw]
        choices: list[tuple[Any, str]] = [(0, f"Unlimited (device active: {active} Hz)" if active else "Unlimited (native)")]
        for fps in all_fps:
            tags = []
            if fps in hw_set:
                tags.append("HW panel")
            if fps == active:
                tags.append("active")
            suffix = f" [{', '.join(tags)}]" if tags else ""
            choices.append((fps, f"{fps} fps{suffix}"))
        return choices

    def _video_codec_choices(self) -> list[tuple[Any, str]]:
        out = []
        for codec in self._supported_video_codecs():
            encs = self._video_encoders_for_codec(codec)
            has_hw = any(e.kind == "hw" for e in encs)
            tag = "HW" if has_hw else "SW only"
            out.append((codec, f"{codec.upper()} ({tag})"))
        return out

    def _video_encoder_choices(self) -> list[tuple[Any, str]]:
        encs = self._video_encoders_for_codec(self.cfg.video_codec)
        auto_hint = f" ({encs[0].name})" if encs else ""
        choices: list[tuple[Any, str]] = [("", f"Auto{auto_hint}")]
        for e in encs:
            choices.append((e.name, e.label()))
        return choices

    def _bitrate_choices(self) -> list[tuple[Any, str]]:
        return [
            ("2M", "2 Mbps (low bandwidth / battery)"),
            ("4M", "4 Mbps (lightweight)"),
            ("6M", "6 Mbps"),
            ("8M", "8 Mbps (default)"),
            ("12M", "12 Mbps (crisp text)"),
            ("16M", "16 Mbps (high quality)"),
            ("24M", "24 Mbps (very high)"),
            ("32M", "32 Mbps (max)"),
        ]

    def _vbuf_choices(self) -> list[tuple[Any, str]]:
        return [
            (0, "0 ms (lowest latency)"),
            (16, "16 ms (1-frame Wi-Fi jitter smoothing)"),
            (20, "20 ms (smooth Wi-Fi, 0 skips)"),
            (40, "40 ms (heavy Wi-Fi jitter)"),
            (60, "60 ms"),
            (100, "100 ms"),
        ]

    def _hwdec_choices(self) -> list[tuple[Any, str]]:
        return [
            ("auto", "Auto (VA-API / D3D11 / VideoToolbox)"),
            ("vaapi", "VA-API (force Linux HW decode)"),
            ("disabled", "Disabled (CPU software decode)"),
        ]

    def _orientation_choices(self) -> list[tuple[Any, str]]:
        return [
            ("0", "0° (normal)"),
            ("90", "90° CCW"),
            ("180", "180°"),
            ("270", "270° CCW"),
            ("flip0", "Flip horizontal"),
        ]

    def _audio_source_choices(self) -> list[tuple[Any, str]]:
        return [
            ("output", "output (device audio, mute phone)"),
            ("playback", "playback (Android 13+ capture)"),
            ("mic", "mic (microphone)"),
            ("mic-voice-communication", "mic-voice-communication"),
        ]

    def _audio_codec_choices(self) -> list[tuple[Any, str]]:
        return [(c, c.upper()) for c in self._supported_audio_codecs()]

    def _audio_encoder_choices(self) -> list[tuple[Any, str]]:
        if self.cfg.audio_codec == "raw":
            return [("", "N/A (raw PCM)")]
        encs = self._audio_encoders_for_codec(self.cfg.audio_codec)
        auto_hint = f" ({encs[0].name})" if encs else ""
        choices: list[tuple[Any, str]] = [("", f"Auto{auto_hint}")]
        for e in encs:
            choices.append((e.name, e.label()))
        return choices

    def _audio_bitrate_choices(self) -> list[tuple[Any, str]]:
        return [
            ("64K", "64 kbps"),
            ("96K", "96 kbps"),
            ("128K", "128 kbps (default)"),
            ("192K", "192 kbps"),
            ("256K", "256 kbps"),
        ]

    def _audio_buf_choices(self) -> list[tuple[Any, str]]:
        return [
            (25, "25 ms (ultra low latency)"),
            (35, "35 ms"),
            (50, "50 ms (default)"),
            (80, "80 ms (lossy Wi-Fi)"),
            (120, "120 ms"),
        ]

    def _input_mode_choices(self) -> list[tuple[Any, str]]:
        return [
            ("sdk", "SDK (default, works everywhere)"),
            ("uhid", "UHID (physical HID emulation)"),
            ("disabled", "Disabled"),
        ]

    def _build_items(self) -> list[MenuItem]:
        audio_on = lambda: self.cfg.audio_enabled
        audio_enc_on = lambda: self.cfg.audio_enabled and self.cfg.audio_codec != "raw"
        control_on = lambda: not self.cfg.no_control
        return [
            MenuItem("action", "▶  LAUNCH SCRCPY WITH CURRENT SETTINGS", "launch", "Enter / G / F10"),
            MenuItem("section", "Device & Display"),
            MenuItem("choice", "ADB Device", "serial", "Connected target device", self._device_choices),
            MenuItem("choice", "Display ID", "display_id", "Target physical display", self._display_choices,
                     enabled_fn=lambda: not bool(self.cfg.new_display)),
            MenuItem("choice", "Resolution (--max-size)", "max_size", "Scaled from native aspect ratio", self._resolution_choices),
            MenuItem("choice", "Max FPS (--max-fps)", "max_fps", "Detected panel refresh rates", self._fps_choices),
            MenuItem("choice", "Virtual Display (--new-display)", "new_display", "Create isolated virtual display", self._new_display_choices),
            MenuItem("choice", "Display Orientation", "orientation", "Client-side rotation", self._orientation_choices),
            MenuItem("section", "Video & Encoding"),
            MenuItem("choice", "Video Codec", "video_codec", "Supported by device", self._video_codec_choices),
            MenuItem("choice", "Video Encoder", "video_encoder", "HW/SW encoder for codec", self._video_encoder_choices),
            MenuItem("choice", "Video Bitrate", "video_bit_rate", "Target encoder bitrate", self._bitrate_choices),
            MenuItem("choice", "Video Buffer (Jitter)", "video_buffer", "Smooths Wi-Fi burst skips", self._vbuf_choices),
            MenuItem("choice", "PC Hardware Decode", "hwdec", "VA-API / auto / software", self._hwdec_choices),
            MenuItem("section", "Audio"),
            MenuItem("bool", "Audio Enabled", "audio_enabled", "Forward device audio to PC"),
            MenuItem("choice", "Audio Source", "audio_source", "Capture source", self._audio_source_choices, audio_on),
            MenuItem("bool", "Keep Playing on Device (--audio-dup)", "audio_dup", "Requires playback source",
                     enabled_fn=lambda: self.cfg.audio_enabled and self.cfg.audio_source == "playback"),
            MenuItem("choice", "Audio Codec", "audio_codec", "Supported audio codecs", self._audio_codec_choices, audio_on),
            MenuItem("choice", "Audio Encoder", "audio_encoder", "MediaCodec audio encoder", self._audio_encoder_choices, audio_enc_on),
            MenuItem("choice", "Audio Bitrate", "audio_bit_rate", "Audio stream bitrate", self._audio_bitrate_choices, audio_enc_on),
            MenuItem("choice", "Audio Buffer", "audio_buffer", "Playback buffering target", self._audio_buf_choices, audio_on),
            MenuItem("section", "Window, Control & Recording"),
            MenuItem("bool", "Stay Awake", "stay_awake", "Keep device awake while plugged in"),
            MenuItem("bool", "Turn Screen Off", "turn_screen_off", "Save battery/OLED on device"),
            MenuItem("bool", "Power Off on Close", "power_off_on_close", "Lock/sleep device when quitting"),
            MenuItem("bool", "Fullscreen", "fullscreen", "Start in fullscreen"),
            MenuItem("bool", "Always on Top", "always_on_top", "Keep window above others"),
            MenuItem("bool", "Print FPS", "print_fps", "Log rendered/skipped FPS to terminal"),
            MenuItem("bool", "Disable Mipmaps", "no_mipmaps", "Lower GPU cost on low-end PCs"),
            MenuItem("bool", "View Only (--no-control)", "no_control", "Disable input injection"),
            MenuItem("choice", "Keyboard Mode", "keyboard_mode", "SDK or UHID", self._input_mode_choices, control_on),
            MenuItem("choice", "Mouse Mode", "mouse_mode", "SDK or UHID", self._input_mode_choices, control_on),
            MenuItem("text", "Record to File (--record)", "record_file", "Leave blank to disable (e.g. out.mkv)"),
            MenuItem("text", "Extra CLI Args", "extra_args", "Any additional scrcpy flags"),
            MenuItem("section", "scrcpy_op Performance Tweaks"),
            MenuItem("bool", "X11 eventfd Fast Wakeup", "eventfd_wakeup", "Lowers CPU & wakeup latency ~6x"),
            MenuItem("bool", "Idle Audio Auto-Close", "audio_keep_open", "Inverted: OFF=auto-close on silence"),
            MenuItem("bool", "Blocking VSync", "vsync", "OFF reduces RenderPresent stall"),
        ]

    def _is_selectable(self, idx: int) -> bool:
        if not (0 <= idx < len(self.items)):
            return False
        item = self.items[idx]
        if item.kind == "section":
            return False
        if item.enabled_fn and not item.enabled_fn():
            return False
        return True

    def _snap_cursor(self, direction: int) -> None:
        n = len(self.items)
        idx = self.cursor
        for _ in range(n):
            if self._is_selectable(idx):
                self.cursor = idx
                return
            idx = (idx + direction) % n

    def _move_cursor(self, delta: int) -> None:
        n = len(self.items)
        idx = (self.cursor + delta) % n
        for _ in range(n):
            if self._is_selectable(idx):
                self.cursor = idx
                return
            idx = (idx + (1 if delta >= 0 else -1)) % n

    def _apply_preset(self, preset_num: int) -> None:
        w, h = self._active_display()
        long_edge = max(w, h)
        hw_fps = self.caps.supported_fps
        vcodecs = self._supported_video_codecs()

        if preset_num == 1:  # Low-Latency
            self.cfg.max_size = 0
            self.cfg.max_fps = 60 if (not hw_fps or 60 in hw_fps) else hw_fps[0]
            self.cfg.video_codec = "h264"
            self.cfg.video_encoder = ""
            self.cfg.video_bit_rate = "8M"
            self.cfg.video_buffer = 0
            self.cfg.hwdec = "auto"
            self.cfg.no_mipmaps = False
            self.cfg.vsync = False
            self.cfg.eventfd_wakeup = True
            self.cfg.audio_keep_open = False
            self.status_msg = "Preset [1] Ultra Low-Latency applied"
        elif preset_num == 2:  # Smooth Wi-Fi
            self.cfg.max_size = 1920 if long_edge > 1920 else 0
            self.cfg.max_fps = 60 if (not hw_fps or 60 in hw_fps) else hw_fps[0]
            self.cfg.video_codec = "h264"
            self.cfg.video_encoder = ""
            self.cfg.video_bit_rate = "8M"
            self.cfg.video_buffer = 20
            self.cfg.hwdec = "auto"
            self.cfg.no_mipmaps = False
            self.cfg.vsync = False
            self.cfg.eventfd_wakeup = True
            self.cfg.audio_keep_open = False
            self.status_msg = "Preset [2] Smooth Wi-Fi (0 burst skips) applied"
        elif preset_num == 3:  # Low-End / Battery Saver
            self.cfg.max_size = 1280 if long_edge > 1280 else 0
            self.cfg.max_fps = 30
            self.cfg.video_codec = "h264"
            self.cfg.video_encoder = ""
            self.cfg.video_bit_rate = "4M"
            self.cfg.video_buffer = 20
            self.cfg.hwdec = "auto"
            self.cfg.turn_screen_off = True
            self.cfg.no_mipmaps = True
            self.cfg.vsync = False
            self.cfg.eventfd_wakeup = True
            self.cfg.audio_keep_open = False
            self.status_msg = "Preset [3] Low-End / Battery Saver applied"
        elif preset_num == 4:  # Max Quality / High FPS
            self.cfg.max_size = 0
            self.cfg.max_fps = max(hw_fps) if hw_fps else 0
            self.cfg.video_codec = "h265" if "h265" in vcodecs else "h264"
            self.cfg.video_encoder = ""
            self.cfg.video_bit_rate = "16M"
            self.cfg.video_buffer = 20
            self.cfg.hwdec = "auto"
            self.cfg.no_mipmaps = False
            self.cfg.vsync = False
            self.cfg.eventfd_wakeup = True
            self.status_msg = "Preset [4] Max Quality / High FPS applied"

        self._reconcile_config_with_caps()

    def _format_value(self, item: MenuItem) -> str:
        if item.kind == "bool":
            val = bool(getattr(self.cfg, item.key))
            if item.key == "audio_keep_open":
                # Present positively as Idle Audio Auto-Close
                return "ON (auto-close 1.5s)" if not val else "OFF (keep open)"
            return "ON" if val else "OFF"
        if item.kind == "text":
            val = str(getattr(self.cfg, item.key))
            return val if val else "(none)"
        if item.kind == "choice" and item.choices_fn:
            cur = getattr(self.cfg, item.key)
            for v, label in item.choices_fn():
                if v == cur:
                    return label
            return str(cur)
        return ""

    def _cycle_item(self, item: MenuItem, step: int) -> None:
        if item.kind == "bool":
            cur = bool(getattr(self.cfg, item.key))
            setattr(self.cfg, item.key, not cur)
            return
        if item.kind == "choice" and item.choices_fn:
            choices = item.choices_fn()
            if not choices:
                return
            cur = getattr(self.cfg, item.key)
            vals = [v for v, _ in choices]
            idx = vals.index(cur) if cur in vals else 0
            new_val = vals[(idx + step) % len(vals)]
            old_serial = self.cfg.serial
            old_codec = self.cfg.video_codec
            old_acodec = self.cfg.audio_codec
            setattr(self.cfg, item.key, new_val)
            if item.key == "serial" and new_val != old_serial:
                self._refresh_devices(show_loading=True)
                self.status_msg = f"Switched device to {new_val}"
            elif item.key == "video_codec" and new_val != old_codec:
                self.cfg.video_encoder = ""
            elif item.key == "audio_codec" and new_val != old_acodec:
                self.cfg.audio_encoder = ""

    def _open_choice_modal(self, item: MenuItem) -> None:
        assert item.choices_fn is not None
        choices = item.choices_fn()
        if not choices:
            return
        cur = getattr(self.cfg, item.key)
        vals = [v for v, _ in choices]
        sel = vals.index(cur) if cur in vals else 0

        h, w = self.stdscr.getmaxyx()
        box_w = min(w - 4, max(44, max(len(lbl) for _, lbl in choices) + 8))
        box_h = min(h - 4, len(choices) + 4)
        top = max(0, (h - box_h) // 2)
        left = max(0, (w - box_w) // 2)

        win = curses.newwin(box_h, box_w, top, left)
        win.keypad(True)
        visible = max(1, box_h - 4)
        offset = 0

        while True:
            if sel < offset:
                offset = sel
            elif sel >= offset + visible:
                offset = sel - visible + 1

            win.erase()
            win.box()
            title = f" Select {item.label} "
            try:
                win.addstr(0, max(1, (box_w - len(title)) // 2), title[: box_w - 2], curses.color_pair(2) | curses.A_BOLD)
            except curses.error:
                pass

            for row in range(visible):
                idx = offset + row
                if idx >= len(choices):
                    break
                val, lbl = choices[idx]
                marker = "● " if val == cur else "  "
                line = f" {marker}{lbl}"
                line = line[: box_w - 3].ljust(box_w - 3)
                attr = curses.color_pair(5) | curses.A_BOLD if idx == sel else curses.A_NORMAL
                try:
                    win.addstr(2 + row, 1, line, attr)
                except curses.error:
                    pass

            footer = " Enter:Select  Esc:Cancel "
            try:
                win.addstr(box_h - 1, max(1, (box_w - len(footer)) // 2), footer[: box_w - 2], curses.color_pair(4))
            except curses.error:
                pass
            win.refresh()

            ch = win.getch()
            if ch in (curses.KEY_UP, ord("k")):
                sel = (sel - 1) % len(choices)
            elif ch in (curses.KEY_DOWN, ord("j")):
                sel = (sel + 1) % len(choices)
            elif ch in (curses.KEY_PPAGE,):
                sel = max(0, sel - visible)
            elif ch in (curses.KEY_NPAGE,):
                sel = min(len(choices) - 1, sel + visible)
            elif ch in (10, 13, curses.KEY_ENTER):
                old_serial = self.cfg.serial
                old_codec = self.cfg.video_codec
                old_acodec = self.cfg.audio_codec
                new_val = choices[sel][0]
                setattr(self.cfg, item.key, new_val)
                if item.key == "serial" and new_val != old_serial:
                    self._refresh_devices(show_loading=True)
                elif item.key == "video_codec" and new_val != old_codec:
                    self.cfg.video_encoder = ""
                elif item.key == "audio_codec" and new_val != old_acodec:
                    self.cfg.audio_encoder = ""
                break
            elif ch in (27, ord("q")):
                break

    def _open_text_modal(self, item: MenuItem) -> None:
        h, w = self.stdscr.getmaxyx()
        box_w = min(w - 4, 68)
        box_h = 6
        top = max(0, (h - box_h) // 2)
        left = max(0, (w - box_w) // 2)

        win = curses.newwin(box_h, box_w, top, left)
        win.keypad(True)
        buf = list(str(getattr(self.cfg, item.key)))
        curses.curs_set(1)

        try:
            while True:
                win.erase()
                win.box()
                title = f" Edit {item.label} "
                try:
                    win.addstr(0, max(1, (box_w - len(title)) // 2), title[: box_w - 2], curses.color_pair(2) | curses.A_BOLD)
                    win.addstr(1, 2, item.hint[: box_w - 4], curses.color_pair(4))
                    field_w = max(1, box_w - 4)
                    text = "".join(buf)
                    shown = text[-field_w:] if len(text) > field_w else text
                    win.addstr(3, 2, shown.ljust(field_w), curses.color_pair(5))
                    win.addstr(box_h - 1, 2, " Enter:Save  Ctrl+U:Clear  Esc:Cancel "[: box_w - 4], curses.color_pair(4))
                    win.move(3, 2 + min(len(shown), field_w - 1))
                except curses.error:
                    pass
                win.refresh()

                ch = win.getch()
                if ch in (10, 13, curses.KEY_ENTER):
                    setattr(self.cfg, item.key, "".join(buf))
                    break
                elif ch == 27:
                    break
                elif ch == 21:  # Ctrl+U
                    buf.clear()
                elif ch in (curses.KEY_BACKSPACE, 127, 8):
                    if buf:
                        buf.pop()
                elif 32 <= ch <= 126:
                    buf.append(chr(ch))
        finally:
            curses.curs_set(0)

    def _draw(self) -> None:
        self.stdscr.erase()
        h, w = self.stdscr.getmaxyx()
        if h < 12 or w < 50:
            msg = "Terminal too small (need >= 50x12)"
            try:
                self.stdscr.addstr(0, 0, msg[: max(1, w - 1)])
            except curses.error:
                pass
            self.stdscr.refresh()
            return

        # Row 0: Top banner
        dev_w, dev_h = self._active_display()
        fps_str = "/".join(str(f) for f in self.caps.supported_fps) + "Hz" if self.caps.supported_fps else "auto Hz"
        dev_name = (
            self.caps.device.model or self.caps.device.serial
            if self.caps.device
            else "NO DEVICE"
        )
        left_hdr = " scrcpy_op TUI Launcher "
        right_hdr = f" {dev_name} · {dev_w}x{dev_h} · {fps_str} "
        pad = max(1, w - len(left_hdr) - len(right_hdr))
        banner = (left_hdr + " " * pad + right_hdr)[: w - 1].ljust(w - 1)
        try:
            self.stdscr.addstr(0, 0, banner, curses.color_pair(1) | curses.A_BOLD)
        except curses.error:
            pass

        # Row 1: Presets bar
        presets_line = " Presets: [1] Low-Latency  [2] Smooth Wi-Fi  [3] Low-End/Battery  [4] Max Quality  |  [R] Rescan  [S] Save "
        try:
            self.stdscr.addstr(1, 0, presets_line[: w - 1], curses.color_pair(4))
        except curses.error:
            pass

        # Row 2: Divider
        try:
            self.stdscr.addstr(2, 0, "─" * (w - 1), curses.color_pair(2))
        except curses.error:
            pass

        # Footer takes 4 rows: divider, command preview (2 lines max), status/help bar
        list_top = 3
        list_bottom = h - 4
        list_h = max(1, list_bottom - list_top)

        if self.cursor < self.scroll:
            self.scroll = self.cursor
        elif self.cursor >= self.scroll + list_h:
            self.scroll = self.cursor - list_h + 1
        # Keep section header visible above first item in section when scrolling up
        if self.scroll > 0 and self.cursor == self.scroll and self.items[self.scroll - 1].kind == "section":
            self.scroll -= 1

        label_w = min(38, max(24, w // 2 - 4))
        val_x = label_w + 3

        for row in range(list_h):
            idx = self.scroll + row
            if idx >= len(self.items):
                break
            item = self.items[idx]
            y = list_top + row
            is_sel = idx == self.cursor
            enabled = not (item.enabled_fn and not item.enabled_fn())

            if item.kind == "section":
                title = f" ▸ {item.label} "
                line = (title + "─" * max(0, w - 2 - len(title)))[: w - 1]
                try:
                    self.stdscr.addstr(y, 0, line, curses.color_pair(2) | curses.A_BOLD)
                except curses.error:
                    pass
                continue

            if item.kind == "action":
                btn = f"  {item.label}   ({item.hint})  "
                attr = (curses.color_pair(6) | curses.A_BOLD) if is_sel else (curses.color_pair(3) | curses.A_BOLD)
                try:
                    self.stdscr.addstr(y, 1, btn[: w - 2].ljust(min(len(btn), w - 2)), attr)
                except curses.error:
                    pass
                continue

            val_str = self._format_value(item)
            prefix = "▸ " if is_sel else "  "
            lbl = f"{prefix}{item.label}"[:label_w].ljust(label_w)
            rem_w = max(1, w - val_x - 1)
            val_col = f": {val_str}"[:rem_w].ljust(rem_w)

            if is_sel:
                row_attr = curses.color_pair(5) | curses.A_BOLD
                try:
                    self.stdscr.addstr(y, 0, f" {lbl}{val_col}"[: w - 1], row_attr)
                except curses.error:
                    pass
            else:
                lbl_attr = curses.A_DIM if not enabled else curses.A_NORMAL
                val_attr = curses.A_DIM if not enabled else curses.A_NORMAL
                if enabled and item.kind == "bool":
                    is_on = val_str.startswith("ON")
                    val_attr = curses.color_pair(3) | curses.A_BOLD if is_on else curses.color_pair(7)
                elif enabled and item.kind == "choice":
                    val_attr = curses.color_pair(3)
                try:
                    self.stdscr.addstr(y, 1, lbl, lbl_attr)
                    self.stdscr.addstr(y, val_x - 2, val_col, val_attr)
                except curses.error:
                    pass

        # Footer divider
        try:
            self.stdscr.addstr(h - 4, 0, "─" * (w - 1), curses.color_pair(2))
        except curses.error:
            pass

        # Command preview (2 lines)
        env_ov, cmd_args = build_command(self.cfg, self.scrcpy_bin, self.server_path)
        preview = "Cmd: " + format_command_preview(env_ov, cmd_args)
        line1 = preview[: w - 2]
        line2 = preview[w - 2 : 2 * (w - 2)] if len(preview) > w - 2 else ""
        try:
            self.stdscr.addstr(h - 3, 1, line1, curses.color_pair(8) | curses.A_BOLD)
            if line2:
                self.stdscr.addstr(h - 2, 1, line2, curses.color_pair(8))
            else:
                hint = self.items[self.cursor].hint if 0 <= self.cursor < len(self.items) else ""
                if self.caps.probe_error:
                    self.stdscr.addstr(h - 2, 1, f"⚠ {self.caps.probe_error}"[: w - 2], curses.color_pair(7))
                elif hint:
                    self.stdscr.addstr(h - 2, 1, f"Tip: {hint}"[: w - 2], curses.A_DIM)
        except curses.error:
            pass

        # Bottom status / keys bar
        keys_bar = f" {self.status_msg} | [↑↓]Move [←→/Space]Toggle [Enter]Pick [G]Launch [Q]Quit "
        try:
            self.stdscr.addstr(h - 1, 0, keys_bar[: w - 1].ljust(w - 1), curses.color_pair(1))
        except curses.error:
            pass

        self.stdscr.refresh()

    def run(self) -> bool:
        while True:
            self._draw()
            ch = self.stdscr.getch()
            if ch in (ord("q"), ord("Q"), 27):
                return False
            elif ch in (curses.KEY_UP, ord("k")):
                self._move_cursor(-1)
            elif ch in (curses.KEY_DOWN, ord("j")):
                self._move_cursor(1)
            elif ch == curses.KEY_PPAGE:
                for _ in range(8):
                    self._move_cursor(-1)
            elif ch == curses.KEY_NPAGE:
                for _ in range(8):
                    self._move_cursor(1)
            elif ch in (curses.KEY_LEFT, ord("h")):
                item = self.items[self.cursor]
                if item.kind in ("choice", "bool"):
                    self._cycle_item(item, -1)
            elif ch in (curses.KEY_RIGHT, ord("l"), ord(" ")):
                item = self.items[self.cursor]
                if item.kind in ("choice", "bool"):
                    self._cycle_item(item, 1)
                elif item.kind == "action":
                    return True
            elif ch in (10, 13, curses.KEY_ENTER):
                item = self.items[self.cursor]
                if item.kind == "action":
                    return True
                elif item.kind == "choice":
                    self._open_choice_modal(item)
                elif item.kind == "bool":
                    self._cycle_item(item, 1)
                elif item.kind == "text":
                    self._open_text_modal(item)
            elif ch in (ord("g"), ord("G"), curses.KEY_F10, 18):  # g, F10, Ctrl+R
                return True
            elif ch in (ord("r"), ord("R"), curses.KEY_F5):
                self._refresh_devices(show_loading=True)
                self.status_msg = f"Rescanned: {len(self.devices)} device(s) found"
                self._snap_cursor(1)
            elif ch in (ord("s"), ord("S")):
                ok = save_config(self.cfg)
                self.status_msg = f"Saved settings to {CONFIG_PATH}" if ok else "Failed to save settings"
            elif ch in (ord("1"), ord("2"), ord("3"), ord("4")):
                self._apply_preset(ch - ord("0"))
                self._snap_cursor(1)
            elif ch == ord("0"):
                serial = self.cfg.serial
                self.cfg = LaunchConfig(serial=serial)
                self._reconcile_config_with_caps()
                self.status_msg = "Reset all options to defaults"
                self._snap_cursor(1)
            elif ch == curses.KEY_RESIZE:
                pass


def print_probe_report(scrcpy_bin: str, server_path: Optional[str], serial: Optional[str]) -> int:
    devices = list_adb_devices()
    print(f"scrcpy binary : {scrcpy_bin}")
    print(f"server binary : {server_path or '(default)'}")
    print(f"ADB devices   : {len(devices)}")
    for d in devices:
        print(f"  - {d.label()}")
    if not devices:
        return 1
    target = next((d for d in devices if d.serial == serial), devices[0])
    caps = probe_device(target, scrcpy_bin, server_path)
    print(f"\nProbed device : {caps.device_banner or target.label()}")
    print(f"Displays      : {', '.join(d.label() for d in caps.displays) or '(none)'}")
    print(f"Physical size : {caps.physical_width}x{caps.physical_height} (density={caps.density})")
    print(f"Refresh rates : {caps.supported_fps} Hz (active={caps.active_fps:.1f} Hz)")
    vencs = [e for e in caps.video_encoders if not e.is_alias]
    print(f"Video encoders ({len(vencs)}):")
    for e in vencs:
        print(f"  - {e.codec:5s} : {e.label()}")
    aencs = [e for e in caps.audio_encoders if not e.is_alias]
    print(f"Audio encoders ({len(aencs)}):")
    for e in aencs:
        print(f"  - {e.codec:5s} : {e.label()}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Interactive TUI launcher for scrcpy / scrcpy_op")
    parser.add_argument("--scrcpy", help="Path to scrcpy binary")
    parser.add_argument("--server", help="Path to scrcpy-server binary")
    parser.add_argument("-s", "--serial", help="Pre-select ADB device serial")
    parser.add_argument("--dry-run", action="store_true", help="Print launch command instead of executing")
    parser.add_argument("--probe", action="store_true", help="Print detected device capabilities and exit")
    args = parser.parse_args()

    scrcpy_bin = find_scrcpy_binary(args.scrcpy)
    server_path = find_server_path(args.server)

    if args.probe:
        return print_probe_report(scrcpy_bin, server_path, args.serial)

    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("Error: scrcpy_tui.py requires an interactive terminal (use --probe for non-interactive inspection).", file=sys.stderr)
        return 1

    chosen_cfg: Optional[LaunchConfig] = None

    def _curses_main(stdscr: curses.window) -> None:
        nonlocal chosen_cfg
        tui = ScrcpyTui(stdscr, scrcpy_bin, server_path, args.serial)
        if tui.run():
            save_config(tui.cfg)
            chosen_cfg = tui.cfg

    curses.wrapper(_curses_main)

    if chosen_cfg is None:
        return 0

    env_overrides, cmd = build_command(chosen_cfg, scrcpy_bin, server_path)
    full_env = os.environ.copy()
    full_env.update(env_overrides)

    printable_env = " ".join(f"{k}={shlex.quote(v)}" for k, v in env_overrides.items())
    printable_cmd = " ".join(shlex.quote(c) for c in cmd)
    print(f"\nLaunching:\n  {printable_env} {printable_cmd}\n")

    if args.dry_run:
        return 0

    try:
        proc = subprocess.run(cmd, env=full_env, check=False)
        return proc.returncode
    except KeyboardInterrupt:
        return 130
    except OSError as exc:
        print(f"Failed to execute {scrcpy_bin}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
