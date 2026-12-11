#!/usr/bin/env python3
# coding=utf-8
"""RFID / IR remote controlled MPD music player (Phoniebox style).

Reads config.json next to this file. Config keys, shortcut files, folder.json
and lastPos.json keep the format of the original script.

Environment: RADIO_LOGFILE (default /var/tmp/radio.log), RADIO_LOGLEVEL (default INFO).
"""
from __future__ import annotations

import datetime
import json
import logging
import logging.handlers
import os
import shlex
import signal
import subprocess
import threading
import time
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional, Tuple

import evdev
from mpd import MPDClient, MPDError
from mpd import ConnectionError as MPDConnectionError
from mpd.base import ProtocolError
from RFIDReader import RFIDReader

log = logging.getLogger("radio")

FOLDER_TYPES = ("music", "stream", "playlist", "playlist-stream")


def setup_logging() -> None:
    path = os.environ.get("RADIO_LOGFILE", "/var/tmp/radio.log")
    level = getattr(logging, os.environ.get("RADIO_LOGLEVEL", "INFO").upper(), logging.INFO)
    handler = logging.handlers.RotatingFileHandler(path, maxBytes=512 * 1024, backupCount=2)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(threadName)s] %(message)s"))
    logging.getLogger().addHandler(handler)
    logging.getLogger().setLevel(level)


# --------------------------------------------------------------------------- #
# MPD connection
# --------------------------------------------------------------------------- #

class MPDConnection:
    """One persistent, thread-safe MPD connection that reconnects when it dies.

    `with conn.client() as c:` holds `conn.lock` for the whole block, so only one
    thread talks to MPD at a time. The lock is re-entrant; the player also uses it
    to guard its own state.
    """

    def __init__(self, host: str, port: int, password: Optional[str] = None, timeout: float = 10.0):
        self.host, self.port, self.password = host, port, password
        self.lock = threading.RLock()
        self._client = MPDClient()
        self._client.timeout = timeout
        self._connected = False

    def _disconnect(self) -> None:
        for fn in (self._client.close, self._client.disconnect):
            try:
                fn()
            except Exception:  # connection may already be dead
                pass
        self._connected = False

    def _ensure_connected(self) -> None:
        if self._connected:
            try:
                self._client.ping()
                return
            except (MPDError, OSError):
                log.info("MPD connection lost, reconnecting")
                self._disconnect()
        try:
            self._client.connect(self.host, self.port)
            if self.password:
                self._client.password(self.password)
        except Exception:
            self._disconnect()
            raise
        self._connected = True

    @contextmanager
    def client(self) -> Iterator[MPDClient]:
        with self.lock:
            self._ensure_connected()
            try:
                yield self._client
            except (MPDConnectionError, ProtocolError, OSError):
                self._disconnect()
                raise

    def shutdown(self) -> None:
        with self.lock:
            self._disconnect()


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def iter_dirs(root: Path) -> Iterator[Path]:
    """All directories below root, breadth first, symlinks followed, loop safe."""
    queue = deque([root])
    seen = {root.resolve()}
    while queue:
        current = queue.popleft()
        try:
            subdirs = sorted((p for p in current.iterdir() if p.is_dir()), key=lambda p: p.name.lower())
        except OSError as e:
            log.warning("cannot list %s: %s", current, e)
            continue
        for d in subdirs:
            yield d
            real = d.resolve()
            if real not in seen:
                seen.add(real)
                queue.append(d)


def find_folder_by_card(root: Path, card_id: str) -> Optional[str]:
    """First folder whose name contains card_id as a '-' separated token."""
    for d in iter_dirs(root):
        if card_id in d.name.split("-"):
            return d.relative_to(root).as_posix()
    return None


def safe_relpath(value: str) -> Optional[Path]:
    rel = Path(value)
    if rel.is_absolute() or ".." in rel.parts or str(rel) in ("", "."):
        return None
    return rel


def write_json_atomic(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# Player
# --------------------------------------------------------------------------- #

class MusicPlayer:
    def __init__(self, conn: MPDConnection, base_dir: Path, *, volume_step: int = 5,
                 min_volume: Optional[int] = None, max_volume: Optional[int] = None,
                 idle_pause_s: Optional[float] = None, save_pos: bool = True,
                 alsa_device: str = "default", update_before_playing: bool = True,
                 sound_effects: Optional[dict] = None, allow_extcmd: bool = True,
                 sync_timeout_s: float = 3600.0, seek_full_hold_s: float = 10.0,
                 seek_min_s: float = 5.0):
        self.conn = conn
        self.base_dir = base_dir
        self.volume_step = volume_step
        self.min_volume = 0 if min_volume is None else min_volume
        self.max_volume = 100 if max_volume is None else max_volume
        self.idle_pause_s = idle_pause_s
        self.save_pos = save_pos
        self.alsa_device = alsa_device
        self.update_before_playing = update_before_playing
        self.sound_effects = sound_effects or {}
        self.allow_extcmd = allow_extcmd
        self.sync_timeout_s = sync_timeout_s
        self.seek_full_hold_s = max(1.0, seek_full_hold_s)
        self.seek_min_s = seek_min_s

        self.audio_root = base_dir / "shared" / "audiofolders"
        self.shortcuts_dir = base_dir / "shared" / "shortcuts"
        self.recordings_dir = self.audio_root / "Recordings"

        # state below is guarded by conn.lock
        self.current_folder: Optional[Path] = None
        self.current_conf: dict = {}
        self._record_proc: Optional[subprocess.Popen] = None
        self._aplay_proc: Optional[subprocess.Popen] = None

        self._idle_timer: Optional[threading.Timer] = None
        self._idle_timer_lock = threading.Lock()
        self._sync_running = threading.Lock()

        self._commands = {
            "pause": self.pause,
            "togglepause": self.toggle_pause,
            "next": self.next,
            "continue-or-next": self.continue_or_next,
            "previous": self.previous,
            "volumeup": lambda: self._change_volume(+1),
            "volumedown": lambda: self._change_volume(-1),
            "shuffle": self.shuffle,
            "updateDB": self.update_db,
            "record300s": lambda: self.record(300),
            "playLastRecord": self.play_last_recording,
            "seek+10": lambda: self.seek(10),
            "seek-10": lambda: self.seek(-10),
            "playstartupsound": self.play_startup_sound,
            "sync": self.start_sync,
            "ignore": lambda: None,
        }

    # ---- plumbing --------------------------------------------------------- #

    @contextmanager
    def _mpd(self, stop_alsa: bool = True) -> Iterator[MPDClient]:
        """Locked MPD client; by default also stops arecord/aplay (any button silences them)."""
        with self.conn.client() as c:
            if stop_alsa:
                self._stop_alsa()
            yield c

    def _stop_alsa(self) -> None:
        for attr in ("_record_proc", "_aplay_proc"):
            proc = getattr(self, attr)
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait()
            setattr(self, attr, None)

    def _wait_for_update(self, c: MPDClient, timeout_s: float = 60.0) -> None:
        deadline = time.monotonic() + timeout_s
        while "updating_db" in c.status():
            if time.monotonic() > deadline:
                log.warning("MPD database update still running after %ss", timeout_s)
                return
            time.sleep(0.3)

    def _load_folder_conf(self, rel: Path) -> dict:
        """Merge folder.json from the audio root down to `rel` (deeper files win)."""
        conf: dict = {}
        path = self.audio_root
        for part in rel.parts:
            path = path / part
            conf_file = path / "folder.json"
            if conf_file.is_file():
                try:
                    with open(conf_file) as f:
                        conf.update(json.load(f))
                except (OSError, ValueError) as e:
                    log.error("cannot read %s: %s", conf_file, e)
        return conf

    def _save_pos(self, c: MPDClient) -> None:
        if not self.save_pos or self.current_folder is None or not self.current_conf.get("resume"):
            return
        folder = self.audio_root / self.current_folder
        if not folder.is_dir():
            return
        try:
            st = c.status()
            # never overwrite a good position with "nothing" (e.g. when stopped)
            if st.get("state") not in ("play", "pause") or "song" not in st or "elapsed" not in st:
                return
            write_json_atomic(folder / "lastPos.json",
                              {"song": int(st["song"]), "elapsed": float(st["elapsed"])})
        except (OSError, ValueError) as e:
            log.error("failed to save position for %s: %s", folder, e)

    # ---- playback --------------------------------------------------------- #

    def play_folder(self, rel: Path) -> bool:
        log.info("play_folder: %s", rel)
        with self._mpd() as c:
            self._save_pos(c)

            conf = self._load_folder_conf(rel)
            ftype = conf.get("type", "music")
            uri = conf.get("uri")
            if isinstance(uri, str) and uri.startswith("./"):
                uri = (rel / uri[2:]).as_posix()
            if ftype not in FOLDER_TYPES:
                log.error("unknown folder type %r in %s", ftype, rel)
                return False
            if ftype != "music" and not uri:
                log.error("folder %s (type %s) has no uri", rel, ftype)
                return False

            c.clear()
            if ftype == "music":
                if self.update_before_playing:
                    c.update(rel.as_posix())
                    self._wait_for_update(c)
                c.add(rel.as_posix())
            elif ftype == "stream":
                c.add(uri)
            else:
                c.load(uri)

            c.single(0)
            c.repeat(1)
            self.current_folder, self.current_conf = rel, conf
            self._start_playback(c, conf, self.audio_root / rel)
            return True

    def _start_playback(self, c: MPDClient, conf: dict, folder: Path) -> None:
        if not conf.get("resume"):
            c.play(0)
            return
        song, elapsed = 0, None
        pos_file = folder / "lastPos.json"
        try:
            if pos_file.is_file():
                with open(pos_file) as f:
                    data = json.load(f)
                if data.get("song") is not None:
                    song = int(data["song"])
                    if data.get("elapsed") is not None:
                        elapsed = float(data["elapsed"])
        except (OSError, ValueError, TypeError, AttributeError) as e:
            log.error("cannot parse %s: %s", pos_file, e)
            song, elapsed = 0, None

        if not 0 <= song < int(c.status().get("playlistlength", 0)):
            song, elapsed = 0, None
        try:
            c.play(song) if elapsed is None else c.seek(song, elapsed)
        except MPDError as e:
            log.warning("resume failed (%s), starting from the beginning", e)
            c.play(0)

    def jump_to(self, index: int) -> None:
        """Play playlist entry `index` (0-based)."""
        with self._mpd() as c:
            c.play(index)

    def next(self) -> None:
        with self._mpd() as c:
            c.next()

    def previous(self) -> None:
        with self._mpd() as c:
            c.previous()

    def shuffle(self) -> None:
        with self._mpd() as c:
            c.shuffle()

    def pause(self) -> None:
        with self._mpd() as c:
            c.pause(1)
            self._save_pos(c)

    @staticmethod
    def _resume(c: MPDClient) -> None:
        if c.status().get("state") == "stop":
            c.play()
        else:
            c.pause(0)

    def toggle_pause(self) -> None:
        with self._mpd() as c:
            if c.status().get("state") == "play":
                c.pause(1)
                self._save_pos(c)
            else:
                self._resume(c)

    def continue_or_next(self) -> None:
        with self._mpd() as c:
            if c.status().get("state") == "play":
                c.next()
            else:
                self._resume(c)

    def _change_volume(self, direction: int) -> None:
        with self._mpd() as c:
            current = c.status().get("volume")
            if current is None:  # no mixer
                return
            current = int(current)
            new = min(self.max_volume, max(self.min_volume, current + direction * self.volume_step))
            # never move against the requested direction (e.g. when already above max)
            if (new - current) * direction > 0:
                c.setvol(new)

    def seek(self, seconds: float) -> None:
        if seconds:
            with self._mpd(stop_alsa=False) as c:
                try:
                    c.seekcur(f"{seconds:+.1f}")
                except MPDError as e:
                    log.info("seek failed: %s", e)

    def seek_by_hold(self, direction: int, hold_s: float) -> None:
        """Seek a share of the track length that grows quadratically with the hold time.

        Holding for seek_full_hold_s covers the whole track, never less than
        seek_min_s. Without a known length (streams): (3 * hold)^2 seconds.
        """
        with self._mpd(stop_alsa=False) as c:
            try:
                length = float(c.status().get("duration", 0) or 0)
                if length > 0:
                    seconds = max(self.seek_min_s, min(1.0, (hold_s / self.seek_full_hold_s) ** 2) * length)
                else:
                    seconds = (3.0 * hold_s) ** 2
                c.seekcur(f"{direction * round(seconds, 1):+.1f}")
            except (MPDError, ValueError) as e:
                log.info("seek failed: %s", e)

    def play_sound(self, rel_file: Path, repeat: bool = False) -> None:
        """Play one file from the MPD music directory and stop afterwards (or loop it)."""
        with self._mpd() as c:
            self._save_pos(c)
            c.stop()
            c.clear()
            self.current_folder, self.current_conf = None, {}
            c.single(1)
            c.repeat(1 if repeat else 0)
            c.add(rel_file.as_posix())
            c.play(0)

    def play_startup_sound(self) -> None:
        sound = self.sound_effects.get("startup")
        if sound:
            self.play_sound(Path(sound))

    # ---- recording -------------------------------------------------------- #

    def record(self, seconds: int) -> bool:
        with self.conn.lock:
            if self._record_proc is not None and self._record_proc.poll() is None:
                return False
            self.pause()  # also silences aplay
            self.recordings_dir.mkdir(parents=True, exist_ok=True)
            target = self.recordings_dir / (datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S") + ".wav")
            self._record_proc = subprocess.Popen(
                ["/usr/bin/arecord", "-D", self.alsa_device, f"--duration={seconds}", "-f", "cd", "-vv", str(target)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
            return True

    def play_last_recording(self) -> None:
        with self.conn.lock:
            self.pause()
            if not self.recordings_dir.is_dir():
                return
            wavs = [p for p in self.recordings_dir.iterdir() if p.is_file() and p.suffix.lower() == ".wav"]
            if wavs:
                newest = max(wavs, key=lambda p: p.stat().st_mtime)
                self._aplay_proc = subprocess.Popen(
                    ["/usr/bin/aplay", "-D", self.alsa_device, str(newest)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)

    # ---- library / sync --------------------------------------------------- #

    def update_db(self) -> None:
        with self._mpd(stop_alsa=False) as c:
            c.update()

    def start_sync(self) -> None:
        if self._sync_running.acquire(blocking=False):
            threading.Thread(target=self._sync_worker, name="sync", daemon=True).start()
        else:
            log.info("sync already running")

    def _sync_worker(self) -> None:
        try:
            wait_sound = self.sound_effects.get("wait")
            if wait_sound:
                self.play_sound(Path(wait_sound), repeat=True)

            script = self.base_dir / "sync-this-phoniebox.sh"
            if script.is_file():
                try:
                    result = subprocess.run([str(script)], cwd=str(self.base_dir),
                                            timeout=self.sync_timeout_s, check=False)
                    if result.returncode != 0:
                        log.error("%s exited with %s", script, result.returncode)
                except (OSError, subprocess.SubprocessError) as e:
                    log.error("running %s failed: %s", script, e)
            else:
                log.warning("sync script not found: %s", script)

            self.update_db()
            deadline = time.monotonic() + 600
            while time.monotonic() < deadline:
                time.sleep(2)
                with self.conn.client() as c:
                    if "updating_db" not in c.status():
                        break

            done_sound = self.sound_effects.get("done")
            self.play_sound(Path(done_sound)) if done_sound else self.pause()
        except (MPDError, OSError) as e:
            log.error("sync failed: %s", e)
        finally:
            self._sync_running.release()

    # ---- inactivity pause ------------------------------------------------- #

    def touch(self) -> None:
        """Call on every user input: restarts the inactivity pause timer."""
        if not self.idle_pause_s:
            return
        with self._idle_timer_lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
            self._idle_timer = threading.Timer(self.idle_pause_s, self._on_idle)
            self._idle_timer.daemon = True
            self._idle_timer.start()

    def _on_idle(self) -> None:
        try:
            with self.conn.client() as c:
                if c.status().get("state") == "play":
                    self.pause()
        except (MPDError, OSError) as e:
            log.error("idle pause failed: %s", e)

    # ---- cards and shortcuts ---------------------------------------------- #

    def resolve_shortcut(self, card_id: str) -> Optional[Tuple[str, str]]:
        """Return (prefix, value) for a card id or key name; prefix is folder | cmd | extcmd."""
        if not card_id or card_id in (".", "..") or "/" in card_id or "\x00" in card_id:
            return None
        for path in (self.shortcuts_dir / card_id, self.audio_root / "commands" / card_id, self.audio_root / card_id):
            if path.is_dir():  # a (symlinked) folder named like the card id
                try:
                    return "folder", path.resolve().relative_to(self.audio_root.resolve()).as_posix()
                except (OSError, ValueError):
                    log.error("card %s: %s points outside %s", card_id, path, self.audio_root)
                    return None
            if path.is_file():
                try:
                    content = path.read_text().strip()
                except OSError as e:
                    log.error("cannot read shortcut %s: %s", path, e)
                    return None
                prefix, sep, value = content.partition("://")
                if sep:
                    return prefix, value
                return ("folder", content) if content else None
        rel = find_folder_by_card(self.audio_root, card_id) if self.audio_root.is_dir() else None
        return ("folder", rel) if rel else None

    def handle_card(self, card_id: str) -> Optional[str]:
        """Do what a card or key stands for. Returns the action name, or None if nothing happened."""
        self.touch()
        resolved = self.resolve_shortcut(card_id)
        if resolved is None:
            log.info("ignoring card id %s", card_id)
            return None
        prefix, value = resolved
        try:
            with self.conn.lock:
                if prefix == "cmd":
                    return value if self._run_command(value) else None
                if prefix == "extcmd":
                    return value if self._run_external(value) else None
                if prefix == "folder":
                    rel = safe_relpath(value)
                    if rel is None or not (self.audio_root / rel).is_dir():
                        log.info("folder not found for card %s: %s", card_id, value)
                        return None
                    if rel == self.current_folder:
                        self.continue_or_next()
                        return "continue-or-next"
                    return "playfolder" if self.play_folder(rel) else None
                log.info("unknown shortcut prefix %r for card %s", prefix, card_id)
        except (MPDError, OSError) as e:
            log.error("action for card %s failed: %s", card_id, e)
        return None

    def _run_command(self, name: str) -> bool:
        log.info("cmd action: %s", name)
        fn = self._commands.get(name)
        if fn is None:
            log.info("unknown cmd action: %s", name)
            return False
        fn()
        return True

    def _run_external(self, command: str) -> bool:
        if not self.allow_extcmd:
            log.warning("extcmd disabled in config, ignoring: %s", command)
            return False
        try:
            args = shlex.split(command)
        except ValueError as e:
            log.error("bad extcmd %r: %s", command, e)
            return False
        if not args:
            return False

        def run() -> None:
            try:
                subprocess.run(args, timeout=60, check=False)
            except (OSError, subprocess.SubprocessError) as e:
                log.error("extcmd %r failed: %s", command, e)

        threading.Thread(target=run, name="extcmd", daemon=True).start()
        return True

    # ---- shutdown --------------------------------------------------------- #

    def shutdown(self) -> None:
        with self._idle_timer_lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
        try:
            with self._mpd() as c:
                if c.status().get("state") == "play":
                    c.pause(1)
                self._save_pos(c)
        except (MPDError, OSError) as e:
            log.info("shutdown: could not save state: %s", e)
        self.conn.shutdown()


# --------------------------------------------------------------------------- #
# Input threads
# --------------------------------------------------------------------------- #

class LockState:
    """Input lock; special ids can lock, unlock or toggle it."""

    def __init__(self, lock_ids=None, unlock_ids=None, toggle_ids=None, locked: bool = False):
        self.lock_ids = set(lock_ids or [])
        self.unlock_ids = set(unlock_ids or [])
        self.toggle_ids = set(toggle_ids or [])
        self.locked = locked

    def consume(self, ident: str) -> bool:
        """True if `ident` is a lock control id (and so must not trigger an action)."""
        if ident in self.lock_ids:
            self.locked = True
        elif ident in self.unlock_ids:
            self.locked = False
        elif ident in self.toggle_ids:
            self.locked = not self.locked
        else:
            return False
        return True


class RFIDThread(threading.Thread):
    def __init__(self, reader, player: MusicPlayer, lock_state: LockState, same_card_delay: dict,
                 latest_file: Path, stop: threading.Event, prefix: str = ""):
        super().__init__(name="rfid", daemon=True)
        self.reader, self.player, self.lock_state = reader, player, lock_state
        self.same_card_delay = same_card_delay
        self.latest_file, self.stop_event, self.prefix = latest_file, stop, prefix

    def run(self) -> None:
        default_delay = float(self.same_card_delay.get("default", 0))
        prev_action: Optional[str] = None
        prev_id, prev_time = "", 0.0
        last_written = None  # a card lying on the reader is read 5x/s: write once, not 5x/s (SD wear)

        while not self.stop_event.wait(0.2):
            try:
                card_id = self.reader.readCard()
                if card_id is None:
                    last_written = None
                    continue
                if card_id != last_written:
                    last_written = card_id
                    try:
                        self.latest_file.write_text(card_id)
                    except OSError as e:
                        log.error("cannot write %s: %s", self.latest_file, e)

                if self.lock_state.consume(card_id) or self.lock_state.locked:
                    continue
                delay = float(self.same_card_delay.get(prev_action, default_delay))
                if card_id == prev_id and time.time() - prev_time < delay:
                    log.debug("ignoring card due to sameCardDelay")
                    continue
                prev_action = self.player.handle_card(self.prefix + card_id)
                prev_id, prev_time = card_id, time.time()
            except Exception:  # keep the reader alive whatever happens
                log.exception("RFID loop error")
                self.stop_event.wait(2)


def find_input_device(name: str):
    for path in evdev.list_devices():
        try:
            dev = evdev.InputDevice(path)
        except OSError:
            continue
        if dev.name == name:
            return dev
        dev.close()
    return None


class IRThread(threading.Thread):
    LEFT = ("KEY_CHANNELDOWN", "KEY_LEFT")
    RIGHT = ("KEY_CHANNELUP", "KEY_RIGHT")
    DIGITS = {f"KEY_{i}": str(i) for i in range(10)}
    NUMBER_TIMEOUT_S = 5.0
    LONG_PRESS_S = 1.0

    def __init__(self, device_name: str, player: MusicPlayer, lock_state: LockState,
                 stop: threading.Event, prefix: str = "lirc"):
        super().__init__(name="ir", daemon=True)
        self.device_name, self.player, self.lock_state = device_name, player, lock_state
        self.stop_event, self.prefix = stop, prefix
        self._digits = ""
        self._digits_time = 0.0

    def run(self) -> None:
        warned = False
        while not self.stop_event.is_set():
            device = find_input_device(self.device_name)
            if device is None:
                if not warned:
                    log.error("IR device not found: %s (retrying)", self.device_name)
                    warned = True
                self.stop_event.wait(5)
                continue
            warned = False
            log.info("IR device: %s %s %s", device.path, device.name, device.phys)
            try:
                self._read(device)
            except OSError as e:  # unplugged
                log.error("IR device error: %s", e)
            except Exception:
                log.exception("IR loop error")
            finally:
                device.close()
            self.stop_event.wait(2)

    def _read(self, device) -> None:
        last_code, last_down = 0, 0.0
        for event in device.read_loop():
            if self.stop_event.is_set():
                return
            if event.type != evdev.ecodes.EV_KEY or event.code not in evdev.ecodes.KEY:
                continue
            if event.value == 1:  # down
                last_code, last_down = event.code, time.time()
                continue
            if event.value != 0:  # ignore auto-repeat
                continue
            held = time.time() - last_down if last_code == event.code else 0.0
            last_code, last_down = 0, 0.0

            names = evdev.ecodes.KEY[event.code]
            for key in names if isinstance(names, list) else [names]:
                self._on_key(key, held)

    def _on_key(self, key: str, held: float) -> None:
        if time.time() - self._digits_time > self.NUMBER_TIMEOUT_S:
            self._digits = ""
        if self.lock_state.consume(key) or self.lock_state.locked:
            return
        self.player.touch()

        if key in self.DIGITS:
            self._digits += self.DIGITS[key]
            self._digits_time = time.time()
            return

        digits, self._digits = self._digits, ""
        try:
            if key == "KEY_OK" and digits:
                self.player.handle_card(self.prefix + digits)
            elif key in self.LEFT + self.RIGHT and held >= self.LONG_PRESS_S:
                self.player.seek_by_hold(-1 if key in self.LEFT else 1, held)
            elif key in self.LEFT + self.RIGHT and digits:
                if int(digits) >= 1:  # the remote counts tracks from 1
                    self.player.jump_to(int(digits) - 1)
            else:
                self.player.handle_card(key)
        except (MPDError, OSError) as e:
            log.error("IR action %s failed: %s", key, e)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def wait_for_mpd(conn: MPDConnection, stop: threading.Event, timeout_s: float = 60.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while not stop.is_set():
        try:
            with conn.client():
                return True
        except (MPDError, OSError) as e:
            if time.monotonic() > deadline:
                log.error("MPD not reachable: %s", e)
                return False
            log.info("waiting for MPD: %s", e)
            stop.wait(2)
    return False


def main() -> int:
    setup_logging()
    base_dir = Path(__file__).resolve().parent
    with open(base_dir / "config.json") as f:
        config = json.load(f)

    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    conn = MPDConnection(config["host"], config["port"], config.get("pwd"),
                         timeout=float(config.get("mpdTimeout", 10)))
    player = MusicPlayer(
        conn, base_dir,
        volume_step=config.get("volumeSteps", 5),
        min_volume=config.get("minVolume"),
        max_volume=config.get("maxVolume"),
        idle_pause_s=config.get("muteTimeoutS"),
        save_pos=config.get("savePos", True),
        alsa_device=config.get("alsaAudioDevice", "default"),
        update_before_playing=config.get("updateBeforePlaying", True),
        sound_effects=config.get("soundEffects", {}),
        allow_extcmd=config.get("allowExtcmd", True),
        sync_timeout_s=float(config.get("syncTimeoutS", 3600)),
        seek_full_hold_s=float(config.get("seekFullHoldS", 10)),
        seek_min_s=float(config.get("seekMinS", 5)),
    )

    if not wait_for_mpd(conn, stop):
        return 1

    threads = [
        RFIDThread(RFIDReader(rfidReaderName=name), player,
                   LockState(config.get("lockCardIDs"), config.get("unlockCardIDs"),
                             config.get("toggleLockCardIDs"), config.get("rfidLocked", False)),
                   config.get("sameCardDelay") or {}, Path(config["latestRFIDFile"]), stop)
        for name in config.get("rfidReaderNames") or []
    ]
    if config.get("lirc", False):
        threads.append(IRThread(
            config["lircdevice"], player,
            LockState(config.get("lockKeys"), config.get("unlockKeys"),
                      config.get("toggleLockKeys"), config.get("lircLocked", False)),
            stop))

    try:
        with conn.client() as c:
            c.clear()
            if "initialVolume" in config:
                c.setvol(config["initialVolume"])
            c.update()
        startup_folder = config.get("startupfolder")
        if startup_folder:
            rel = safe_relpath(startup_folder)
            if rel is None:
                log.error("invalid startupfolder: %s", startup_folder)
            else:
                player.play_folder(rel)
        else:
            player.play_startup_sound()
    except (MPDError, OSError) as e:
        log.error("startup failed: %s", e)

    for t in threads:
        t.start()
    while not stop.wait(1.0):
        pass

    log.info("shutting down")
    player.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

