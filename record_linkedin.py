#!/usr/bin/env python3
"""Event-driven LinkedIn name pronunciation recorder for the Android Emulator.

Yes, this is wildly over-engineered for a 10-second LinkedIn audio clip.
Could a normal person just hold their phone next to a speaker and press record?
Absolutely. Would that teach you how to wire up PipeWire virtual loopbacks,
unbuffered select() loops, anonymous socketpair IPC into mpv, QEMU audio stream
cork detection, and Android UIAutomator hierarchy surgery? Not a chance.

How this glorious Rube Goldberg machine works (with zero arbitrary sleeps):
  1. PipeWire `pactl subscribe` events wait for virtual loopback nodes and QEMU routing.
  2. `mpv` is pre-warmed paused over a socketpair IPC channel (`file-loaded` event).
  3. Pressing hold-to-record waits for QEMU's PipeWire capture stream to uncork
     (`Corked: no`) — or Android `MediaCodecSource (audio) started` via logcat fallback —
     then unpauses `mpv` in ~3-5 ms.
  4. Releasing touch triggers as soon as `mpv` finishes draining into PipeWire
     (or immediately if LinkedIn hits its 10 s cap and corks capture early).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, TypeVar
from urllib.parse import parse_qs, urlparse

import uiautomator2 as u2

VIRTUAL_SINK = "virtual_mic_in"
VIRTUAL_SOURCE = "virtual_mic_out"

RECORD_BUTTON_ID = "com.linkedin.android:id/voice_recorder_voice_button"
RECORD_BUTTON_DESC_CONTAINS = "Record a message"
RETAKE_BUTTON_ID = "com.linkedin.android:id/voice_recorder_retake_button"
PREVIEW_BUTTON_ID = "com.linkedin.android:id/voice_recorder_preview_button"
PREVIEW_TIMER_ID = "com.linkedin.android:id/voice_recorder_preview_timer"

LINKEDIN_MAX_SECONDS = 10.0
DEFAULT_URL_DOWNLOAD_SECONDS = 10.5

T = TypeVar("T")


def is_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def parse_timestamp(value: str) -> float:
    """Parse seconds ('43', '43.5'), 'MM:SS' / 'HH:MM:SS', or YouTube '1m23s'."""
    s = value.strip().lower()
    if re.fullmatch(r"\d+(?:\.\d+)?s?", s):
        return float(s.rstrip("s"))
    if ":" in s:
        parts = s.split(":")
        if len(parts) in (2, 3) and all(re.fullmatch(r"\d+(?:\.\d+)?", p) for p in parts):
            total = 0.0
            for p in parts:
                total = total * 60.0 + float(p)
            return total
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s?)?", s)
    if m and any(m.groups()):
        h = float(m.group(1) or 0)
        mins = float(m.group(2) or 0)
        secs = float(m.group(3) or 0)
        return h * 3600.0 + mins * 60.0 + secs
    raise ValueError(f"Invalid timestamp format: {value!r} (expected e.g. 43, 1:23, or 1m23s)")


def extract_url_start_seconds(url: str) -> float | None:
    """Extract a YouTube-style start timestamp (?t=43, &t=1m23s, &start=43) if present."""
    query = parse_qs(urlparse(url).query)
    for key in ("t", "start"):
        if key in query and query[key]:
            try:
                return parse_timestamp(query[key][0])
            except ValueError:
                continue
    return None


def download_url_audio(
    url: str,
    dest_dir: Path,
    start_seconds: float,
    duration_seconds: float | None,
) -> tuple[Path, bool]:
    """Download an audio slice from YouTube (or any yt-dlp URL) into dest_dir.

    Returns (audio_file_path, was_trimmed_during_download).
    """
    fetch_duration = (
        duration_seconds if duration_seconds is not None else DEFAULT_URL_DOWNLOAD_SECONDS
    )
    end_seconds = start_seconds + fetch_duration
    use_sections = shutil.which("ffmpeg") is not None

    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--no-playlist",
        "-f",
        "bestaudio/best",
        "-o",
        str(dest_dir / "clip.%(ext)s"),
        "--print",
        "after_move:filepath",
        "--no-progress",
    ]
    for runtime in ("deno", "node", "bun", "quickjs"):
        if shutil.which(runtime):
            cmd.extend(["--js-runtimes", runtime])
            break

    if use_sections:
        cmd.extend(
            [
                "--download-sections",
                f"*{start_seconds:g}-{end_seconds:g}",
                "--force-keyframes-at-cuts",
            ]
        )

    cmd.append(url)
    print(
        f"Downloading audio clip from URL ({start_seconds:g}s -> {end_seconds:g}s) via yt-dlp..."
        if use_sections
        else "Downloading audio from URL via yt-dlp..."
    )
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip()
        raise RuntimeError(f"yt-dlp failed (rc={proc.returncode}): {err}")

    output_lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if not output_lines:
        raise RuntimeError("yt-dlp succeeded but did not report an output file path.")

    clip_path = Path(output_lines[-1])
    if not clip_path.is_file():
        raise RuntimeError(f"Downloaded clip not found at {clip_path}")

    print(f"Downloaded {clip_path.name} ({clip_path.stat().st_size / 1024:.1f} KiB).")
    return clip_path, use_sections


@dataclass(frozen=True)
class SourceOutputInfo:
    index: str
    source_id: str
    corked: bool


def ensure_android_tools_in_path() -> None:
    """Ensure ~/Android/Sdk/platform-tools and emulator are discoverable."""
    sdk_dir = Path.home() / "Android" / "Sdk"
    extra = [sdk_dir / "platform-tools", sdk_dir / "emulator"]
    current = os.environ.get("PATH", "").split(os.pathsep)
    additions = [str(p) for p in extra if p.is_dir() and str(p) not in current]
    if additions:
        os.environ["PATH"] = os.pathsep.join(additions + current)


def check_dependencies() -> None:
    missing = [cmd for cmd in ("adb", "pactl", "pw-loopback", "mpv") if not shutil.which(cmd)]
    if missing:
        raise RuntimeError(f"Missing required command(s): {', '.join(missing)}")


def list_connected_devices() -> list[str]:
    out = subprocess.check_output(["adb", "devices"], text=True)
    devices = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            devices.append(parts[0])
    return devices


def ensure_emulator_ready(avd: str | None, auto_launch: bool) -> None:
    """Ensure an Android device/emulator is online; optionally launch an AVD."""
    if list_connected_devices():
        return

    if not auto_launch:
        raise RuntimeError(
            "No connected Android device/emulator found (adb devices is empty). "
            "Start the emulator or omit --no-launch."
        )

    emulator_bin = shutil.which("emulator")
    if not emulator_bin:
        raise RuntimeError("No device connected and Android 'emulator' binary not found.")

    avds = [
        line.strip()
        for line in subprocess.check_output([emulator_bin, "-list-avds"], text=True).splitlines()
        if line.strip()
    ]
    target_avd = avd or (avds[0] if len(avds) == 1 else None)
    if not target_avd:
        raise RuntimeError(
            f"Cannot auto-select AVD (found: {avds or 'none'}). Pass --avd <name>."
        )

    print(f"Launching Android Emulator AVD '{target_avd}'...")
    subprocess.Popen(
        [emulator_bin, "-avd", target_avd],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    subprocess.run(["adb", "wait-for-device"], check=True)
    subprocess.run(
        [
            "adb",
            "shell",
            'while [ "$(getprop sys.boot_completed)" != "1" ]; do sleep 0.2; done',
        ],
        check=True,
    )
    print("Emulator booted and ready.")


# ---------------------------------------------------------------------------
# PipeWire / PulseAudio event-driven helpers
# ---------------------------------------------------------------------------


def get_default_source() -> str:
    return subprocess.check_output(["pactl", "get-default-source"], text=True).strip()


def set_default_source(source: str) -> None:
    subprocess.run(["pactl", "set-default-source", source], check=True)


def get_node_info(kind: str, node_name: str) -> tuple[str, str] | None:
    """Return (index, state) for a PipeWire sink/source by exact name."""
    out = subprocess.check_output(["pactl", "list", kind, "short"], text=True)
    for line in out.splitlines():
        cols = line.split("\t")
        if len(cols) >= 5 and cols[1] == node_name:
            return cols[0], cols[4]
    return None


def get_qemu_source_output() -> SourceOutputInfo | None:
    """Inspect the running Android Emulator's PipeWire capture stream."""
    out = subprocess.check_output(["pactl", "list", "source-outputs"], text=True)
    for block in out.split("Source Output #")[1:]:
        if "qemu-system-" not in block:
            continue
        lines = block.splitlines()
        so_id = lines[0].strip()
        source_id = ""
        corked = False
        for line in lines[1:]:
            stripped = line.strip()
            if stripped.startswith("Source:"):
                source_id = stripped.split(":", 1)[1].strip()
            elif stripped.startswith("Corked:"):
                corked = stripped.split(":", 1)[1].strip().lower() == "yes"
        return SourceOutputInfo(index=so_id, source_id=source_id, corked=corked)
    return None


class PipeLineReader:
    """Non-buffering-trap line reader over a raw pipe fd safe for select.select()."""

    def __init__(self, stream) -> None:
        self.fd = stream.fileno()
        self._buf = bytearray()
        self.eof = False

    def has_buffered_line(self) -> bool:
        return b"\n" in self._buf

    def pop_buffered_line(self) -> str | None:
        idx = self._buf.find(b"\n")
        if idx == -1:
            return None
        line = bytes(self._buf[: idx + 1])
        del self._buf[: idx + 1]
        return line.decode("utf-8", errors="replace")

    def drain(self) -> None:
        """Discard any already-queued bytes from the pipe without blocking."""
        while True:
            ready, _, _ = select.select([self.fd], [], [], 0)
            if not ready:
                break
            chunk = os.read(self.fd, 4096)
            if not chunk:
                self.eof = True
                break
        self._buf.clear()

    def read_available_lines(self) -> list[str]:
        """Read one chunk from a ready fd and return all complete buffered lines."""
        chunk = os.read(self.fd, 4096)
        if not chunk:
            self.eof = True
        else:
            self._buf.extend(chunk)
        lines: list[str] = []
        while (line := self.pop_buffered_line()) is not None:
            lines.append(line)
        return lines

    def readline(self, timeout: float | None = None) -> str | None:
        """Return the next complete line, or None on timeout/EOF."""
        line = self.pop_buffered_line()
        if line is not None:
            return line
        if self.eof:
            return None

        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            ready, _, _ = select.select([self.fd], [], [], remaining)
            if not ready:
                return None
            chunk = os.read(self.fd, 4096)
            if not chunk:
                self.eof = True
                if self._buf:
                    tail = bytes(self._buf).decode("utf-8", errors="replace")
                    self._buf.clear()
                    return tail
                return None
            self._buf.extend(chunk)
            line = self.pop_buffered_line()
            if line is not None:
                return line
            if deadline is not None and time.monotonic() >= deadline:
                return None


def wait_pactl_event(
    pa_reader: PipeLineReader,
    check: Callable[[], T | None],
    event_filter: Callable[[str], bool] | None = None,
    timeout: float = 10.0,
    description: str = "PipeWire event",
) -> T:
    """Block on `pactl subscribe` events until `check()` returns a truthy value."""
    result = check()
    if result is not None:
        return result

    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"Timed out waiting for {description}.")
        line = pa_reader.readline(timeout=remaining)
        if line is None:
            if pa_reader.eof:
                raise RuntimeError(f"pactl subscribe closed while waiting for {description}.")
            raise TimeoutError(f"Timed out waiting for {description}.")
        if event_filter is None or event_filter(line):
            result = check()
            if result is not None:
                return result


# ---------------------------------------------------------------------------
# UI navigation (event-driven via uiautomator2 .wait(), never clicks Save/Apply)
# ---------------------------------------------------------------------------


_BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")


def _parse_bounds(bounds: str) -> tuple[int, int, int, int] | None:
    m = _BOUNDS_RE.fullmatch(bounds)
    if not m:
        return None
    x1, y1, x2, y2 = (int(v) for v in m.groups())
    return x1, y1, x2, y2


def _status_bar_bottom(root: ET.Element) -> int:
    for elem in root.iter("node"):
        if elem.attrib.get("resource-id") == "com.android.systemui:id/status_bar_container":
            parsed = _parse_bounds(elem.attrib.get("bounds", ""))
            if parsed is not None:
                return parsed[3]
    return 0


def _find_node(
    root: ET.Element,
    *,
    resource_id: str | None = None,
    text: str | None = None,
    text_contains: str | None = None,
    desc: str | None = None,
    desc_contains: str | None = None,
    avoid_status_bar: bool = False,
) -> tuple[int, int] | None:
    sb_bottom = _status_bar_bottom(root) if avoid_status_bar else 0
    for elem in root.iter("node"):
        if resource_id is not None and elem.attrib.get("resource-id") != resource_id:
            continue
        if text is not None and elem.attrib.get("text") != text:
            continue
        if text_contains is not None and text_contains not in elem.attrib.get("text", ""):
            continue
        if desc is not None and elem.attrib.get("content-desc") != desc:
            continue
        if desc_contains is not None and desc_contains not in elem.attrib.get("content-desc", ""):
            continue
        parsed = _parse_bounds(elem.attrib.get("bounds", ""))
        if parsed is not None:
            x1, y1, x2, y2 = parsed
            cx = (x1 + x2) // 2
            if avoid_status_bar and y1 <= sb_bottom < y2:
                # LinkedIn's edge-to-edge layout draws Retake partly under Android's
                # status bar; tapping the vertical center just pokes the clock instead.
                cy = (max(y1, sb_bottom + 1) + y2) // 2
            else:
                cy = (y1 + y2) // 2
            return cx, cy
    return None


def ensure_record_screen(d: u2.Device, auto_navigate: bool = True) -> tuple[int, int]:
    """Ensure LinkedIn is on the Hold-to-record screen and return button center."""

    def find_btn_in_tree(root: ET.Element) -> tuple[int, int] | None:
        return _find_node(root, resource_id=RECORD_BUTTON_ID) or _find_node(
            root, desc_contains=RECORD_BUTTON_DESC_CONTAINS
        )

    def wait_for_btn(timeout: float) -> tuple[int, int] | None:
        btn = d(resourceId=RECORD_BUTTON_ID)
        if btn.wait(timeout=timeout):
            cx, cy = btn.center()
            return int(round(cx)), int(round(cy))
        return None

    if not auto_navigate:
        coords = wait_for_btn(timeout=10.0)
        if coords:
            return coords
        raise RuntimeError(
            f"Could not find LinkedIn's record button ({RECORD_BUTTON_ID}). "
            "Open the 'Hold to record' screen or omit --no-navigate."
        )

    # Ensure LinkedIn is in the foreground (handles booting to the Android Home screen).
    if d.app_current().get("package") != "com.linkedin.android":
        print("Opening LinkedIn app...")
        d.app_start("com.linkedin.android")
        d(packageName="com.linkedin.android").wait(timeout=15.0)

    # Walk forward safely through LinkedIn's pronunciation UI states using single
    # hierarchy snapshots (fast & immune to uiautomator2 .exists() quirks).
    # Never clicks Delete, Apply, or Save.
    for _ in range(10):
        root = ET.fromstring(d.dump_hierarchy())

        if (coords := find_btn_in_tree(root)) is not None:
            return coords

        # 1. Replace confirmation dialog (after clicking Retake)
        if (pos := _find_node(root, resource_id="android:id/button1", text="Replace")) is not None:
            print("Confirming 'Replace' on retake dialog...")
            d.click(*pos)
            if (coords := wait_for_btn(timeout=10.0)) is not None:
                return coords
            continue

        # 2. Preview screen -> Retake
        if (pos := _find_node(root, resource_id=RETAKE_BUTTON_ID, avoid_status_bar=True)) is not None:
            print("LinkedIn is on Preview screen; tapping 'Retake'...")
            d.click(*pos)
            replace_btn = d(resourceId="android:id/button1", text="Replace")
            if replace_btn.wait(timeout=5.0):
                print("Confirming 'Replace' on retake dialog...")
                replace_btn.click()
            if (coords := wait_for_btn(timeout=10.0)) is not None:
                return coords
            continue

        # 3. Pronunciation action bottom sheet -> Record new pronunciation
        if (pos := _find_node(root, text="Record new pronunciation")) is not None:
            print("Selecting 'Record new pronunciation'...")
            d.click(*pos)
            if (coords := wait_for_btn(timeout=10.0)) is not None:
                return coords
            continue

        # 4. Edit intro screen -> Edit this pronunciation / Add name pronunciation
        if (pos := _find_node(root, desc="Edit this pronunciation")) is not None:
            print("Opening pronunciation options from Edit intro...")
            d.click(*pos)
            record_new = d(text="Record new pronunciation")
            if record_new.wait(timeout=10.0):
                record_new.click()
            if (coords := wait_for_btn(timeout=10.0)) is not None:
                return coords
            continue

        if (pos := _find_node(root, text_contains="Add name pronunciation")) is not None:
            print("Opening 'Add name pronunciation' from Edit intro...")
            d.click(*pos)
            if (coords := wait_for_btn(timeout=10.0)) is not None:
                return coords
            continue

        # 5. Profile screen -> Edit intro
        if (pos := _find_node(root, desc="Edit intro")) is not None:
            print("Opening 'Edit intro' from LinkedIn profile...")
            d.click(*pos)
            # Wait for LinkedIn's server-driven Edit intro form to finish loading
            if not d(text="Name pronunciation").wait(timeout=15.0):
                break
            continue

        # 6. Profile navigation drawer -> tap user profile card
        # (Checked before me_launcher because me_launcher stays in the hierarchy behind the drawer.)
        if (
            pos := _find_node(
                root, resource_id="com.linkedin.android:id/identity_mirror_component_click_overlay"
            )
        ) is not None:
            print("Opening LinkedIn profile from navigation drawer...")
            d.click(*pos)
            if not d(description="Edit intro").wait(timeout=15.0):
                break
            continue

        # 7. LinkedIn Feed / Home / other main tabs -> open profile navigation drawer
        if (pos := _find_node(root, resource_id="com.linkedin.android:id/me_launcher")) is not None:
            print("Opening LinkedIn profile drawer from feed...")
            d.click(*pos)
            if not d(
                resourceId="com.linkedin.android:id/identity_mirror_component_click_overlay"
            ).wait(timeout=10.0):
                break
            continue

        break

    raise RuntimeError(
        f"Could not navigate to LinkedIn's record screen ({RECORD_BUTTON_ID}). "
        "Open LinkedIn to your feed, profile, Edit intro, or Add name pronunciation screen."
    )


# ---------------------------------------------------------------------------
# Pre-warmed mpv player via socketpair IPC
# ---------------------------------------------------------------------------


class PrewarmedMpv:
    """Launches mpv paused over a socketpair IPC fd so unpausing takes ~3-5 ms.

    Because shaving 100 ms off an automated Rickroll pronunciation clip via
    kernel socketpairs and JSON-IPC is clearly the mark of a disciplined engineer.
    """

    def __init__(
        self,
        audio_path: Path,
        volume: int,
        clip_start: float | None = None,
        clip_duration: float | None = None,
    ) -> None:
        self.audio_path = audio_path
        self.volume = volume
        self.clip_start = clip_start
        self.clip_duration = clip_duration
        self.proc: subprocess.Popen[str] | None = None
        self.sock: socket.socket | None = None
        self._sock_file = None

    def start_and_load(self, timeout: float = 10.0) -> None:
        s_parent, s_child = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        cmd = [
            "mpv",
            "--no-video",
            "--no-resume-playback",
            "--pause",
            f"--volume={self.volume}",
            f"--audio-device=pipewire/{VIRTUAL_SINK}",
            f"--input-ipc-client=fd://{s_child.fileno()}",
        ]
        if self.clip_start is not None:
            cmd.append(f"--start={self.clip_start}")
        if self.clip_duration is not None:
            cmd.append(f"--length={self.clip_duration}")
        cmd.extend(["--", str(self.audio_path)])

        self.proc = subprocess.Popen(
            cmd,
            pass_fds=(s_child.fileno(),),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        s_child.close()

        self.sock = s_parent
        self.sock.settimeout(timeout)
        self._sock_file = self.sock.makefile("rwb", buffering=0)

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            raw = self._sock_file.readline()
            if not raw:
                rc = self.proc.wait(timeout=2)
                stderr = self.proc.stderr.read() if self.proc.stderr else ""
                raise RuntimeError(f"mpv exited before loading file (rc={rc}): {stderr.strip()}")
            msg = json.loads(raw.decode())
            if msg.get("event") == "file-loaded":
                return

        raise TimeoutError(f"Timed out waiting for mpv to load {self.audio_path}.")

    def unpause(self) -> None:
        assert self._sock_file is not None
        self._sock_file.write(b'{"command": ["set_property", "pause", false], "request_id": 1}\n')

    def stop(self) -> None:
        if self._sock_file is not None:
            try:
                self._sock_file.write(b'{"command": ["quit"]}\n')
            except OSError:
                pass
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        if self._sock_file is not None:
            try:
                self._sock_file.close()
            except OSError:
                pass
            self._sock_file = None
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None


# ---------------------------------------------------------------------------
# Event-driven capture synchronization
# ---------------------------------------------------------------------------


def wait_for_logcat_recording_start(serial: str | None, timeout: float = 5.0) -> None:
    """Fallback trigger when no QEMU PipeWire stream is present."""
    cmd = ["adb"]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(["logcat", "-T", "1", "-s", "MediaCodecSource:I"])
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, errors="replace")
    try:
        assert proc.stdout is not None
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for MediaCodecSource (audio) started.")
            ready, _, _ = select.select([proc.stdout], [], [], remaining)
            if not ready:
                raise TimeoutError("Timed out waiting for MediaCodecSource (audio) started.")
            line = proc.stdout.readline()
            if "MediaCodecSource (audio) started" in line:
                return
    finally:
        proc.terminate()
        proc.wait(timeout=2)


def wait_for_playback_end_or_capture_stop(
    mpv_proc: subprocess.Popen[str],
    pa_reader: PipeLineReader,
    qemu_so_id: str | None,
) -> str:
    """Wait concurrently for mpv PipeWire drain exit OR LinkedIn corking capture (10 s cap)."""
    r_fd, w_fd = os.pipe()
    mpv_rc: list[int] = []

    def watch_mpv() -> None:
        mpv_rc.append(mpv_proc.wait())
        try:
            os.write(w_fd, b"1")
        except OSError:
            pass

    watcher = threading.Thread(target=watch_mpv, daemon=True)
    watcher.start()

    try:
        while True:
            # First process any already-buffered PipeWire lines without blocking
            while qemu_so_id is not None and pa_reader.has_buffered_line():
                ev = pa_reader.pop_buffered_line() or ""
                if f"source-output #{qemu_so_id}" in ev:
                    so = get_qemu_source_output()
                    if so is None or so.corked:
                        return "recorder_stopped"

            watch_fds = [r_fd]
            if qemu_so_id is not None and not pa_reader.eof:
                watch_fds.append(pa_reader.fd)

            ready, _, _ = select.select(watch_fds, [], [])
            if r_fd in ready:
                rc = mpv_rc[0]
                if rc != 0:
                    stderr = mpv_proc.stderr.read() if mpv_proc.stderr else ""
                    raise RuntimeError(f"mpv failed during playback (rc={rc}): {stderr.strip()}")
                return "eof"

            if pa_reader.fd in ready:
                for ev in pa_reader.read_available_lines():
                    if qemu_so_id and f"source-output #{qemu_so_id}" in ev:
                        so = get_qemu_source_output()
                        if so is None or so.corked:
                            return "recorder_stopped"
    finally:
        os.close(r_fd)
        os.close(w_fd)


def wait_for_save_and_close_emulator(d: u2.Device, serial: str) -> None:
    """Wait until LinkedIn returns to the Profile screen (after Apply -> Save), then shut down."""
    if not serial.startswith("emulator-"):
        print(f"Skipping --close-after-save: '{serial}' is not an Android Emulator.")
        return

    print(
        "Waiting for you to preview and tap Apply -> Save in LinkedIn "
        "(press Ctrl+C to leave the emulator open)..."
    )
    try:
        while True:
            try:
                if d(description="Edit intro").wait(timeout=5.0):
                    break
            except Exception:
                if serial not in list_connected_devices():
                    print("Emulator was already closed.")
                    return
            if serial not in list_connected_devices():
                print("Emulator was already closed.")
                return
    except KeyboardInterrupt:
        print("\nStopped waiting; leaving emulator open.")
        return

    print(f"Detected return to Profile screen. Shutting down {serial}...")
    subprocess.run(["adb", "-s", serial, "emu", "kill"], check=False, stdout=subprocess.DEVNULL)
    try:
        subprocess.run(["adb", "-s", serial, "wait-for-disconnect"], check=False, timeout=30)
        print("Emulator shut down cleanly.")
    except subprocess.TimeoutExpired:
        print(f"Warning: {serial} did not disconnect within 30 s after 'emu kill'.", file=sys.stderr)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Autonomously record a LinkedIn name pronunciation from any local audio file "
            "or YouTube URL using event-driven PipeWire and mpv IPC synchronization."
        )
    )
    parser.add_argument(
        "audio_clip",
        help=(
            "Path to a local audio file (.mp3, .wav, .m4a, .ogg, .flac, ...) OR a "
            "YouTube / yt-dlp-supported URL."
        ),
    )
    parser.add_argument(
        "--volume",
        type=int,
        default=100,
        help="Playback volume percentage passed to mpv (default: 100).",
    )
    parser.add_argument(
        "--clip-start",
        default=None,
        help=(
            "Optional start timestamp (e.g. 43, 43.5, 1:23, or 1m23s). "
            "For YouTube URLs with ?t=/&t=, that timestamp is used automatically unless overridden."
        ),
    )
    parser.add_argument(
        "--clip-duration",
        type=float,
        default=None,
        help=(
            "Optional clip duration in seconds (LinkedIn caps recordings at 10 s; "
            "defaults to full file for local clips, or 10 s slice for YouTube URLs)."
        ),
    )
    parser.add_argument(
        "--start-delay",
        type=float,
        default=0.0,
        help="Optional extra delay (seconds) after recording-start event before unpausing mpv (default: 0).",
    )
    parser.add_argument(
        "--end-buffer",
        type=float,
        default=0.0,
        help="Optional extra hold (seconds) after PipeWire finishes draining mpv (default: 0).",
    )
    parser.add_argument(
        "--avd",
        default=None,
        help="AVD name to launch if no emulator is running (auto-selected when only one AVD exists).",
    )
    parser.add_argument(
        "--no-launch",
        action="store_true",
        help="Do not auto-launch the Android Emulator if no device is connected.",
    )
    parser.add_argument(
        "--no-navigate",
        action="store_true",
        help="Require LinkedIn to already be on the 'Hold to record' screen.",
    )
    parser.add_argument(
        "--close-after-save",
        action="store_true",
        help=(
            "After restoring host audio, wait until you tap Apply -> Save in LinkedIn "
            "(returning to your profile screen) and then shut down the emulator cleanly."
        ),
    )
    parser.add_argument(
        "--serial",
        default=None,
        help="Optional ADB device serial.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()

    try:
        clip_start = parse_timestamp(args.clip_start) if args.clip_start is not None else None
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.clip_duration is not None and args.clip_duration <= 0:
        print("Error: --clip-duration must be greater than 0.", file=sys.stderr)
        return 1

    ensure_android_tools_in_path()
    check_dependencies()

    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    mpv_start: float | None = clip_start
    mpv_duration: float | None = args.clip_duration

    try:
        if is_url(args.audio_clip):
            effective_start = (
                clip_start
                if clip_start is not None
                else (extract_url_start_seconds(args.audio_clip) or 0.0)
            )
            temp_dir = tempfile.TemporaryDirectory(prefix="linkedin-recorder-")
            audio_path, trimmed = download_url_audio(
                url=args.audio_clip,
                dest_dir=Path(temp_dir.name),
                start_seconds=effective_start,
                duration_seconds=args.clip_duration,
            )
            if trimmed:
                mpv_start = None
                mpv_duration = args.clip_duration
            else:
                mpv_start = effective_start if effective_start > 0 else None
                mpv_duration = args.clip_duration
        else:
            audio_path = Path(args.audio_clip).expanduser().resolve()
            if not audio_path.is_file():
                print(f"Error: audio file not found: {audio_path}", file=sys.stderr)
                return 1

        if not args.serial:
            ensure_emulator_ready(avd=args.avd, auto_launch=not args.no_launch)

        print("Connecting to Android device via uiautomator2...")
        d = u2.connect(args.serial) if args.serial else u2.connect()

        x, y = ensure_record_screen(d, auto_navigate=not args.no_navigate)
        print(f"Hold-to-record button ready at ({x}, {y}).")

        original_source = get_default_source()
        print(f"Saved original default input source: {original_source}")

        pa_sub: subprocess.Popen[bytes] | None = None
        loopback_proc: subprocess.Popen[bytes] | None = None
        mpv_player: PrewarmedMpv | None = None
        qemu_so_id: str | None = None
        touch_active = False

        try:
            # Subscribe to PipeWire events BEFORE starting pw-loopback so no events are missed.
            pa_sub = subprocess.Popen(
                ["pactl", "subscribe"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
            assert pa_sub.stdout is not None
            pa_reader = PipeLineReader(pa_sub.stdout)

            print(f"Starting pw-loopback ({VIRTUAL_SINK} -> {VIRTUAL_SOURCE})...")
            loopback_proc = subprocess.Popen(
                [
                    "pw-loopback",
                    f"--capture-props=media.class=Audio/Sink node.name={VIRTUAL_SINK} node.description=\"Virtual Mic In\"",
                    f"--playback-props=media.class=Audio/Source node.name={VIRTUAL_SOURCE} node.description=\"Virtual Mic Out\"",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            def check_virtual_nodes() -> tuple[str, str] | None:
                sink = get_node_info("sinks", VIRTUAL_SINK)
                source = get_node_info("sources", VIRTUAL_SOURCE)
                if sink and source:
                    return sink[0], source[0]
                return None

            sink_id, virtual_source_id = wait_pactl_event(
                pa_reader,
                check_virtual_nodes,
                event_filter=lambda line: "sink" in line or "source" in line,
                timeout=5.0,
                description=f"virtual PipeWire nodes ({VIRTUAL_SINK}/{VIRTUAL_SOURCE})",
            )
            print(f"Virtual nodes active (sink #{sink_id}, source #{virtual_source_id}).")

            print(f"Switching default input source to {VIRTUAL_SOURCE}...")
            set_default_source(VIRTUAL_SOURCE)

            # Confirm the emulator's PipeWire capture stream is routed to virtual_mic_out.
            qemu_so = get_qemu_source_output()
            if qemu_so is not None:
                qemu_so_id = qemu_so.index
                if qemu_so.source_id != virtual_source_id:
                    subprocess.run(
                        ["pactl", "move-source-output", qemu_so_id, VIRTUAL_SOURCE],
                        check=True,
                    )
                wait_pactl_event(
                    pa_reader,
                    lambda: (
                        so
                        if (so := get_qemu_source_output()) and so.source_id == virtual_source_id
                        else None
                    ),
                    event_filter=lambda line: f"source-output #{qemu_so_id}" in line,
                    timeout=5.0,
                    description=f"QEMU source-output #{qemu_so_id} routing to {VIRTUAL_SOURCE}",
                )
                print(f"Emulator capture stream (#{qemu_so_id}) bound to {VIRTUAL_SOURCE}.")

            # Pre-warm mpv paused over socketpair IPC before touching record.
            print(f"Pre-loading {audio_path.name} in mpv (paused)...")
            mpv_player = PrewarmedMpv(
                audio_path,
                volume=args.volume,
                clip_start=mpv_start,
                clip_duration=mpv_duration,
            )
            mpv_player.start_and_load()

            # Drain any queued PipeWire events right before pressing hold-to-record.
            pa_reader.drain()

            print(f"Pressing and holding record button at ({x}, {y})...")
            t_down = time.monotonic()
            d.touch.down(x, y)
            touch_active = True

            # Wait for the exact recording-start event!
            # QEMU keeps its host mic stream corked until Android's audio HAL actually
            # opens the guest mic — the moment it uncorks, we drop the beat.
            if qemu_so_id is not None:
                wait_pactl_event(
                    pa_reader,
                    lambda: (
                        so
                        if (so := get_qemu_source_output()) and not so.corked
                        else None
                    ),
                    event_filter=lambda line: f"source-output #{qemu_so_id}" in line,
                    timeout=5.0,
                    description=f"emulator mic uncork (source-output #{qemu_so_id})",
                )
                print(
                    f"Mic capture started (+{(time.monotonic() - t_down) * 1000:.1f} ms); unpausing mpv..."
                )
            else:
                wait_for_logcat_recording_start(serial=args.serial)
                print(
                    f"Android MediaCodecSource started (+{(time.monotonic() - t_down) * 1000:.1f} ms); unpausing mpv..."
                )

            if args.start_delay > 0:
                time.sleep(args.start_delay)

            mpv_player.unpause()

            assert mpv_player.proc is not None
            reason = wait_for_playback_end_or_capture_stop(mpv_player.proc, pa_reader, qemu_so_id)

            if reason == "eof":
                # Confirm virtual_mic_in has drained to IDLE/SUSPENDED before releasing touch.
                wait_pactl_event(
                    pa_reader,
                    lambda: (
                        info
                        if (info := get_node_info("sinks", VIRTUAL_SINK)) and info[1] != "RUNNING"
                        else None
                    ),
                    event_filter=lambda line: f"sink #{sink_id}" in line,
                    timeout=2.0,
                    description=f"sink #{sink_id} drain",
                )
                if args.end_buffer > 0:
                    time.sleep(args.end_buffer)
                print("Audio playback drained; releasing record button...")
            else:
                print("LinkedIn stopped capture (reached 10 s limit); stopping mpv and releasing...")
                mpv_player.stop()

            d.touch.up(x, y)
            touch_active = False

            # Wait for LinkedIn to finish writing and open the Preview screen.
            # We stop right here — committing career-defining audio to your public
            # LinkedIn profile remains strictly a human-in-the-loop decision.
            if d(resourceId=PREVIEW_BUTTON_ID).wait(timeout=5.0):
                timer = d(resourceId=PREVIEW_TIMER_ID)
                duration_label = timer.get_text() if timer.exists() else "ready"
                print(f"Done! LinkedIn is on the Preview screen ({duration_label}).")
            else:
                print("Recording finished (Preview button did not appear within 5 s).")

        finally:
            if touch_active:
                try:
                    d.touch.up(x, y)
                except Exception as exc:
                    print(f"Warning: failed to release touch: {exc}", file=sys.stderr)

            if mpv_player is not None:
                mpv_player.stop()

            if pa_sub is not None and pa_sub.poll() is None:
                pa_sub.terminate()
                try:
                    pa_sub.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pa_sub.kill()
                    pa_sub.wait()

            try:
                print(f"Restoring original default input source: {original_source}")
                set_default_source(original_source)
                if qemu_so_id is not None:
                    subprocess.run(
                        ["pactl", "move-source-output", qemu_so_id, original_source],
                        check=False,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
            except Exception as exc:
                print(f"Warning: failed to restore default input source: {exc}", file=sys.stderr)

            if loopback_proc is not None and loopback_proc.poll() is None:
                print("Stopping pw-loopback...")
                loopback_proc.terminate()
                try:
                    loopback_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    loopback_proc.kill()
                    loopback_proc.wait()

        if args.close_after_save:
            wait_for_save_and_close_emulator(d, serial=d.serial)

        return 0
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
