"""System control and telemetry adapters for Arch Linux + Hyprland + PipeWire."""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

BACKLIGHT_DIR = Path("/sys/class/backlight/intel_backlight")
POWER_SUPPLY_DIR = Path("/sys/class/power_supply")
THERMAL_DIR = Path("/sys/class/thermal")
SCREENSHOT_DIR = Path("/tmp/iphone-pc-remote-screens")


def _session_env() -> dict[str, str]:
    """Build environment with auto-detected Wayland, D-Bus, and Hyprland vars."""
    env = os.environ.copy()
    uid = os.getuid()
    runtime_dir = env.get("XDG_RUNTIME_DIR") or f"/run/user/{uid}"
    env["XDG_RUNTIME_DIR"] = runtime_dir

    if not env.get("DBUS_SESSION_BUS_ADDRESS"):
        bus_path = Path(runtime_dir) / "bus"
        if bus_path.exists():
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_path}"

    if not env.get("WAYLAND_DISPLAY"):
        for candidate in ("wayland-1", "wayland-0"):
            if (Path(runtime_dir) / candidate).exists():
                env["WAYLAND_DISPLAY"] = candidate
                break

    if not env.get("HYPRLAND_INSTANCE_SIGNATURE"):
        hypr_dir = Path(runtime_dir) / "hypr"
        if hypr_dir.is_dir():
            instances = sorted(
                (p for p in hypr_dir.iterdir() if p.is_dir()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if instances:
                env["HYPRLAND_INSTANCE_SIGNATURE"] = instances[0].name

    return env


def _run(cmd: list[str], timeout: float = 2.5, input_text: str | None = None) -> tuple[int, str, str]:
    """Run a command without shell interpolation and return (rc, stdout, stderr)."""
    try:
        proc = subprocess.run(
            cmd,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_session_env(),
            check=False,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return 1, "", str(exc)


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _read_int(path: Path) -> int | None:
    raw = _read_text(path)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def get_audio_state() -> dict[str, Any]:
    """Return PipeWire default sink volume, mute, mic mute, and sink list."""
    volume = 0
    muted = False
    mic_muted = False

    rc, out, _ = _run(["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"])
    if rc == 0 and out:
        match = re.search(r"Volume:\s*([0-9.]+)", out)
        if match:
            volume = round(float(match.group(1)) * 100)
        muted = "[MUTED]" in out

    rc_mic, out_mic, _ = _run(["wpctl", "get-volume", "@DEFAULT_AUDIO_SOURCE@"])
    if rc_mic == 0 and out_mic:
        mic_muted = "[MUTED]" in out_mic

    default_sink = ""
    rc_def, out_def, _ = _run(["pactl", "get-default-sink"])
    if rc_def == 0:
        default_sink = out_def

    sinks: list[dict[str, Any]] = []
    rc_sinks, out_sinks, _ = _run(["pactl", "-f", "json", "list", "sinks"])
    if rc_sinks == 0 and out_sinks:
        try:
            raw_sinks = json.loads(out_sinks)
            for s in raw_sinks:
                name = s.get("name", "")
                props = s.get("properties") or {}
                if name == "echo-cancel-sink" or str(props.get("node.group", "")).startswith("echo-cancel"):
                    continue
                desc = s.get("description") or name
                sinks.append({
                    "name": name,
                    "description": desc,
                    "active": name == default_sink,
                })
        except json.JSONDecodeError:
            pass

    return {
        "volume": volume,
        "muted": muted,
        "mic_muted": mic_muted,
        "default_sink": default_sink,
        "sinks": sinks,
    }


def get_brightness_state() -> dict[str, Any]:
    """Read Intel backlight percentage from sysfs."""
    cur = _read_int(BACKLIGHT_DIR / "brightness")
    max_val = _read_int(BACKLIGHT_DIR / "max_brightness")
    if cur is None or not max_val:
        return {"available": False, "percent": 0, "raw": 0, "max": 0}
    percent = round((cur / max_val) * 100)
    return {"available": True, "percent": percent, "raw": cur, "max": max_val}


def _find_mpris_services() -> list[str]:
    rc, out, _ = _run([
        "gdbus", "call", "--session",
        "--dest", "org.freedesktop.DBus",
        "--object-path", "/org/freedesktop/DBus",
        "--method", "org.freedesktop.DBus.ListNames",
    ])
    if rc != 0 or not out:
        return []
    services = re.findall(r"'(org\.mpris\.MediaPlayer2\.[^']+)'", out)
    return services


def _gdbus_get_prop(service: str, iface: str, prop: str) -> str:
    rc, out, _ = _run([
        "gdbus", "call", "--session",
        "--dest", service,
        "--object-path", "/org/mpris/MediaPlayer2",
        "--method", "org.freedesktop.DBus.Properties.Get",
        iface, prop,
    ])
    return out if rc == 0 else ""


def _extract_mpris_field(metadata_raw: str, key: str) -> str:
    # Matches patterns like "'xesam:title': <'Track Name'>" or "'xesam:artist': <['Artist']>"
    array_pat = rf"'{re.escape(key)}':\s*<\[\s*'([^']*)'"
    m_arr = re.search(array_pat, metadata_raw)
    if m_arr:
        return m_arr.group(1)
    str_pat = rf"'{re.escape(key)}':\s*<'([^']*)'"
    m_str = re.search(str_pat, metadata_raw)
    if m_str:
        return m_str.group(1)
    return ""


def get_media_state() -> dict[str, Any]:
    """Query active MPRIS media player via D-Bus."""
    services = _find_mpris_services()
    if not services:
        return {"available": False, "player": "", "status": "Stopped", "title": "", "artist": ""}

    chosen = None
    fallback = None
    for svc in services:
        status_raw = _gdbus_get_prop(svc, "org.mpris.MediaPlayer2.Player", "PlaybackStatus")
        status_match = re.search(r"'(Playing|Paused|Stopped)'", status_raw)
        status = status_match.group(1) if status_match else "Stopped"
        item = (svc, status)
        if status == "Playing":
            chosen = item
            break
        if fallback is None:
            fallback = item

    svc, status = chosen or fallback or (services[0], "Stopped")
    identity_raw = _gdbus_get_prop(svc, "org.mpris.MediaPlayer2", "Identity")
    id_match = re.search(r"<'([^']+)'>", identity_raw)
    player_name = id_match.group(1) if id_match else svc.split(".")[-1]

    meta_raw = _gdbus_get_prop(svc, "org.mpris.MediaPlayer2.Player", "Metadata")
    title = _extract_mpris_field(meta_raw, "xesam:title")
    artist = _extract_mpris_field(meta_raw, "xesam:artist")

    return {
        "available": True,
        "service": svc,
        "player": player_name,
        "status": status,
        "title": title or "Без названия",
        "artist": artist,
    }


def get_hyprland_state() -> dict[str, Any]:
    """Query Hyprland active workspace, occupied workspaces, and active window."""
    rc_ws, out_ws, _ = _run(["hyprctl", "-j", "activeworkspace"])
    rc_all, out_all, _ = _run(["hyprctl", "-j", "workspaces"])
    rc_win, out_win, _ = _run(["hyprctl", "-j", "activewindow"])
    rc_mon, out_mon, _ = _run(["hyprctl", "-j", "monitors"])

    if rc_ws != 0:
        return {
            "available": False,
            "active_workspace": 1,
            "workspaces": [],
            "active_window": {"title": "", "class": "", "floating": False},
            "monitors": [],
        }

    active_id = 1
    try:
        active_id = int(json.loads(out_ws).get("id", 1))
    except (json.JSONDecodeError, TypeError, ValueError):
        pass

    occupied: dict[int, dict[str, Any]] = {}
    try:
        for ws in json.loads(out_all):
            ws_id = int(ws.get("id", 0))
            if ws_id > 0:
                occupied[ws_id] = {
                    "id": ws_id,
                    "windows": int(ws.get("windows", 0)),
                    "monitor": ws.get("monitor", ""),
                }
    except (json.JSONDecodeError, TypeError, ValueError):
        pass

    workspaces = []
    for i in range(1, 10):
        info = occupied.get(i, {})
        default_mon = "HDMI-A-2" if i <= 5 else "eDP-1"
        workspaces.append({
            "id": i,
            "windows": info.get("windows", 0),
            "monitor": info.get("monitor") or default_mon,
            "active": i == active_id,
        })

    active_window = {"title": "Рабочий стол", "class": "", "floating": False}
    if rc_win == 0 and out_win:
        try:
            win = json.loads(out_win)
            if win.get("address"):
                active_window = {
                    "title": win.get("title") or win.get("class") or "Окно",
                    "class": win.get("class") or "",
                    "floating": bool(win.get("floating", False)),
                }
        except (json.JSONDecodeError, TypeError):
            pass

    monitors = []
    if rc_mon == 0 and out_mon:
        try:
            for mon in json.loads(out_mon):
                monitors.append({
                    "name": mon.get("name", ""),
                    "active_workspace": (mon.get("activeWorkspace") or {}).get("id"),
                    "focused": bool(mon.get("focused", False)),
                })
        except (json.JSONDecodeError, TypeError):
            pass

    return {
        "available": True,
        "active_workspace": active_id,
        "workspaces": workspaces,
        "active_window": active_window,
        "monitors": monitors,
    }


def _get_battery_state() -> dict[str, Any]:
    batteries = []
    total_energy_now = 0
    total_energy_full = 0
    fallback_caps = []
    any_charging = False

    if POWER_SUPPLY_DIR.is_dir():
        for bat in sorted(POWER_SUPPLY_DIR.glob("BAT*")):
            cap = _read_int(bat / "capacity")
            status = _read_text(bat / "status") or "Unknown"
            if status == "Charging":
                any_charging = True
            e_now = _read_int(bat / "energy_now") or _read_int(bat / "charge_now")
            e_full = _read_int(bat / "energy_full") or _read_int(bat / "charge_full")
            if e_now is not None and e_full:
                total_energy_now += e_now
                total_energy_full += e_full
            if cap is not None:
                fallback_caps.append(cap)
                batteries.append({"name": bat.name, "percent": cap, "status": status})

    if total_energy_full > 0:
        combined = min(100, round((total_energy_now / total_energy_full) * 100))
    elif fallback_caps:
        combined = round(sum(fallback_caps) / len(fallback_caps))
    else:
        combined = None

    ac_online = _read_int(POWER_SUPPLY_DIR / "AC" / "online") == 1
    return {
        "percent": combined,
        "charging": any_charging or ac_online,
        "ac_online": ac_online,
        "units": batteries,
    }


def _get_cpu_temp_c() -> float | None:
    if not THERMAL_DIR.is_dir():
        return None
    fallback_temp = None
    for zone in sorted(THERMAL_DIR.glob("thermal_zone*")):
        ztype = _read_text(zone / "type") or ""
        temp_raw = _read_int(zone / "temp")
        if temp_raw is None:
            continue
        temp_c = round(temp_raw / 1000.0, 1)
        if ztype == "x86_pkg_temp":
            return temp_c
        if fallback_temp is None and temp_c > 0:
            fallback_temp = temp_c
    return fallback_temp


def _get_memory_state() -> dict[str, Any]:
    meminfo = _read_text(Path("/proc/meminfo")) or ""
    vals: dict[str, int] = {}
    for line in meminfo.splitlines():
        parts = line.split(":")
        if len(parts) == 2:
            num = re.search(r"(\d+)", parts[1])
            if num:
                vals[parts[0]] = int(num.group(1))
    total_kb = vals.get("MemTotal", 0)
    avail_kb = vals.get("MemAvailable", 0)
    used_kb = max(0, total_kb - avail_kb)
    total_gb = round(total_kb / (1024 * 1024), 1)
    used_gb = round(used_kb / (1024 * 1024), 1)
    pct = round((used_kb / total_kb) * 100) if total_kb else 0
    return {"used_gb": used_gb, "total_gb": total_gb, "percent": pct}


def get_system_state() -> dict[str, Any]:
    """Return CPU load/temp, memory, dual-battery info, DND, and host metadata."""
    load1, load5, _ = os.getloadavg()
    cpus = os.cpu_count() or 1
    cpu_pct = min(100, round((load1 / cpus) * 100))

    dnd = False
    rc_dnd, out_dnd, _ = _run(["swaync-client", "-D"], timeout=1.0)
    if rc_dnd == 0:
        dnd = out_dnd.lower() == "true"

    return {
        "hostname": socket.gethostname(),
        "time": time.strftime("%H:%M"),
        "cpu_percent": cpu_pct,
        "load_1m": round(load1, 2),
        "load_5m": round(load5, 2),
        "temp_c": _get_cpu_temp_c(),
        "memory": _get_memory_state(),
        "battery": _get_battery_state(),
        "dnd": dnd,
    }


def get_full_state() -> dict[str, Any]:
    """Collect the complete state snapshot for the remote UI."""
    return {
        "audio": get_audio_state(),
        "brightness": get_brightness_state(),
        "media": get_media_state(),
        "hyprland": get_hyprland_state(),
        "system": get_system_state(),
    }


def get_clipboard() -> dict[str, Any]:
    """Read current Wayland clipboard text."""
    rc, out, err = _run(["wl-paste", "--no-newline"], timeout=1.5)
    if rc != 0:
        return {"ok": False, "text": "", "error": err or "Буфер пуст или недоступен"}
    return {"ok": True, "text": out}


def set_clipboard(text: str, notify: bool = True) -> dict[str, Any]:
    """Write text to the Wayland clipboard and optionally notify desktop."""
    rc, _, err = _run(["wl-copy"], timeout=1.5, input_text=text)
    if rc != 0:
        return {"ok": False, "error": err or "Не удалось записать в wl-copy"}
    if notify:
        preview = text[:80] + ("…" if len(text) > 80 else "")
        _run(["notify-send", "-a", "iPhone Remote", "Буфер обмена обновлён", preview], timeout=1.0)
    return {"ok": True}


def capture_screenshot() -> tuple[bool, Path | str]:
    """Capture active screen or full desktop to a temporary PNG using grim."""
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    target = SCREENSHOT_DIR / "latest.png"
    rc, _, err = _run(["grim", str(target)], timeout=4.0)
    if rc != 0 or not target.exists():
        return False, err or "grim не смог сделать снимок"
    return True, target


def _set_brightness_percent(percent: int) -> tuple[bool, str]:
    clamped = max(1, min(100, percent))
    max_val = _read_int(BACKLIGHT_DIR / "max_brightness")
    if not max_val:
        return False, "Подсветка недоступна"
    raw_val = max(1, round((clamped / 100) * max_val))
    rc, _, err = _run([
        "busctl", "call",
        "org.freedesktop.login1",
        "/org/freedesktop/login1/session/auto",
        "org.freedesktop.login1.Session",
        "SetBrightness",
        "ssu", "backlight", "intel_backlight", str(raw_val),
    ])
    if rc == 0:
        return True, f"Яркость {clamped}%"
    try:
        (BACKLIGHT_DIR / "brightness").write_text(str(raw_val), encoding="utf-8")
        return True, f"Яркость {clamped}%"
    except OSError:
        return False, err or "Нет прав на управление подсветкой"


def _mpris_action(method: str, args: list[str] | None = None) -> tuple[bool, str]:
    media = get_media_state()
    if media.get("available") and media.get("service"):
        cmd = [
            "gdbus", "call", "--session",
            "--dest", media["service"],
            "--object-path", "/org/mpris/MediaPlayer2",
            "--method", f"org.mpris.MediaPlayer2.Player.{method}",
        ]
        if args:
            cmd.extend(args)
        rc, _, err = _run(cmd)
        if rc == 0:
            return True, f"Медиа: {method}"
        return False, err

    fallback_keys = {
        "PlayPause": "XF86AudioPlay",
        "Next": "XF86AudioNext",
        "Previous": "XF86AudioPrev",
        "Stop": "XF86AudioStop",
    }
    key = fallback_keys.get(method)
    if key and shutil.which("wtype"):
        rc, _, err = _run(["wtype", "-k", key])
        return (rc == 0), (err or f"Клавиша {key}")
    return False, "Нет активного медиаплеера"


def _spawn_detached(cmd: list[str]) -> tuple[bool, str]:
    try:
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=_session_env(),
        )
        return True, f"Запущено: {cmd[0]}"
    except OSError as exc:
        return False, str(exc)


_ALLOWED_APPS: dict[str, list[str]] = {
    "kitty": ["kitty"],
    "chromium": ["chromium"],
    "firefox": ["firefox"],
    "dolphin": ["dolphin"],
    "fuzzel": ["fuzzel"],
}

_ALLOWED_KEYS: dict[str, list[str]] = {
    "space": ["wtype", "-k", "space"],
    "enter": ["wtype", "-k", "Return"],
    "escape": ["wtype", "-k", "Escape"],
    "left": ["wtype", "-k", "Left"],
    "right": ["wtype", "-k", "Right"],
    "up": ["wtype", "-k", "Up"],
    "down": ["wtype", "-k", "Down"],
    "tab": ["wtype", "-k", "Tab"],
    "backspace": ["wtype", "-k", "BackSpace"],
    "f": ["wtype", "f"],
    "m": ["wtype", "m"],
}


def _switch_audio_sink(sink_name: str) -> tuple[bool, str]:
    """Set default PipeWire sink and move active app playback streams to it."""
    rc, _, err = _run(["pactl", "set-default-sink", sink_name])
    if rc != 0:
        return False, err or "Не удалось переключить вывод звука"

    rc_sinks, out_sinks, _ = _run(["pactl", "-f", "json", "list", "sinks"])
    if rc_sinks == 0 and out_sinks:
        try:
            for s in json.loads(out_sinks):
                if s.get("name") == sink_name:
                    obj_id = (s.get("properties") or {}).get("object.id")
                    if obj_id:
                        _run(["wpctl", "set-default", str(obj_id)])
                    break
        except json.JSONDecodeError:
            pass

    moved = 0
    rc_in, out_in, _ = _run(["pactl", "-f", "json", "list", "sink-inputs"])
    if rc_in == 0 and out_in:
        try:
            for stream in json.loads(out_in):
                props = stream.get("properties") or {}
                if stream.get("client") is None:
                    continue
                if props.get("node.virtual") == "true" or props.get("node.link-group"):
                    continue
                idx = stream.get("index")
                if idx is not None:
                    rc_mv, _, _ = _run(["pactl", "move-sink-input", str(idx), sink_name])
                    if rc_mv == 0:
                        moved += 1
        except json.JSONDecodeError:
            pass

    msg = f"Вывод переключён (потоков: {moved})" if moved else "Вывод звука переключён"
    return True, msg


def execute_action(action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Execute a validated remote control action and return status."""
    data = payload or {}
    ok = False
    message = "Неизвестная команда"

    if action == "volume_set":
        val = max(0, min(120, int(data.get("value", 50))))
        rc, _, err = _run(["wpctl", "set-volume", "-l", "1.2", "@DEFAULT_AUDIO_SINK@", f"{val}%"])
        ok, message = (rc == 0), (f"Громкость {val}%" if rc == 0 else err)

    elif action == "volume_step":
        delta = int(data.get("delta", 5))
        step = f"{abs(delta)}%{'+' if delta >= 0 else '-'}"
        rc, _, err = _run(["wpctl", "set-volume", "-l", "1.2", "@DEFAULT_AUDIO_SINK@", step])
        ok, message = (rc == 0), ("Громкость изменена" if rc == 0 else err)

    elif action == "mute_toggle":
        rc, _, err = _run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "toggle"])
        ok, message = (rc == 0), ("Звук переключён" if rc == 0 else err)

    elif action == "mic_mute_toggle":
        rc, _, err = _run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SOURCE@", "toggle"])
        ok, message = (rc == 0), ("Микрофон переключён" if rc == 0 else err)

    elif action == "sink_set":
        sink_name = str(data.get("name", "")).strip()
        if not sink_name:
            return {"ok": False, "message": "Не указано устройство вывода"}
        ok, message = _switch_audio_sink(sink_name)

    elif action == "brightness_set":
        ok, message = _set_brightness_percent(int(data.get("value", 50)))

    elif action == "brightness_step":
        cur = get_brightness_state().get("percent", 50)
        ok, message = _set_brightness_percent(cur + int(data.get("delta", 10)))

    elif action == "media_play_pause":
        ok, message = _mpris_action("PlayPause")

    elif action == "media_next":
        ok, message = _mpris_action("Next")

    elif action == "media_prev":
        ok, message = _mpris_action("Previous")

    elif action == "media_stop":
        ok, message = _mpris_action("Stop")

    elif action == "media_seek":
        seconds = max(-300, min(300, int(data.get("seconds", 10))))
        ok, message = _mpris_action("Seek", [str(seconds * 1_000_000)])

    elif action == "workspace_switch":
        ws = str(data.get("id", "1"))
        if ws == "scratchpad":
            rc, out, err = _run(["hyprctl", "eval", "hl.dispatch(hl.dsp.workspace.toggle_special())"])
        elif ws.isdigit() and 1 <= int(ws) <= 9:
            rc, out, err = _run(["hyprctl", "eval", f"hl.dispatch(hl.dsp.focus({{ workspace = {int(ws)} }}))"])
        else:
            return {"ok": False, "message": "Недопустимый воркспейс"}
        ok, message = (rc == 0), (f"Рабочий стол {ws}" if rc == 0 else (err or out or "Ошибка Hyprland"))

    elif action == "window_focus":
        dir_map = {"l": "left", "r": "right", "u": "up", "d": "down"}
        direction = dir_map.get(str(data.get("dir", "")))
        if not direction:
            return {"ok": False, "message": "Недопустимое направление"}
        rc, out, err = _run(["hyprctl", "eval", f"hl.dispatch(hl.dsp.focus({{ direction = '{direction}' }}))"])
        ok, message = (rc == 0), ("Фокус переключён" if rc == 0 else (err or out or "Ошибка Hyprland"))

    elif action == "window_fullscreen":
        rc, out, err = _run(["hyprctl", "eval", "hl.dispatch(hl.dsp.window.fullscreen({ action = 'toggle' }))"])
        ok, message = (rc == 0), ("Полный экран переключён" if rc == 0 else (err or out or "Ошибка Hyprland"))

    elif action == "window_float":
        rc, out, err = _run(["hyprctl", "eval", "hl.dispatch(hl.dsp.window.float({ action = 'toggle' }))"])
        ok, message = (rc == 0), ("Плавающий режим переключён" if rc == 0 else (err or out or "Ошибка Hyprland"))

    elif action == "window_close":
        rc, out, err = _run(["hyprctl", "eval", "hl.dispatch(hl.dsp.window.close())"])
        ok, message = (rc == 0), ("Активное окно закрыто" if rc == 0 else (err or out or "Ошибка Hyprland"))

    elif action == "window_move_ws":
        ws = str(data.get("id", "1"))
        if ws == "scratchpad":
            rc, out, err = _run(["hyprctl", "eval", "hl.dispatch(hl.dsp.window.move({ workspace = 'special' }))"])
        elif ws.isdigit() and 1 <= int(ws) <= 9:
            rc, out, err = _run(["hyprctl", "eval", f"hl.dispatch(hl.dsp.window.move({{ workspace = {int(ws)} }}))"])
        else:
            return {"ok": False, "message": "Недопустимый воркспейс"}
        ok, message = (rc == 0), (f"Окно перенесено на стол {ws}" if rc == 0 else (err or out or "Ошибка Hyprland"))

    elif action == "key_press":
        key = str(data.get("key", "")).lower()
        cmd = _ALLOWED_KEYS.get(key)
        if not cmd:
            return {"ok": False, "message": f"Клавиша '{key}' не поддерживается"}
        rc, _, err = _run(cmd)
        ok, message = (rc == 0), (f"Нажата клавиша {key}" if rc == 0 else err)

    elif action == "type_text":
        text = str(data.get("text", ""))
        if not text:
            return {"ok": False, "message": "Пустой текст"}
        rc, _, err = _run(["wtype", "--", text], timeout=3.0)
        ok, message = (rc == 0), ("Текст введён на ПК" if rc == 0 else err)

    elif action == "open_url":
        raw_url = str(data.get("url", "")).strip()
        parsed = urllib.parse.urlparse(raw_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return {"ok": False, "message": "Разрешены только http:// и https:// ссылки"}
        ok, message = _spawn_detached(["xdg-open", raw_url])

    elif action == "launch_app":
        app = str(data.get("app", "")).lower()
        cmd = _ALLOWED_APPS.get(app)
        if not cmd:
            return {"ok": False, "message": f"Приложение '{app}' не в списке разрешённых"}
        ok, message = _spawn_detached(cmd)

    elif action == "dnd_toggle":
        rc, _, err = _run(["swaync-client", "-d", "-sw"])
        ok, message = (rc == 0), ("Режим «Не беспокоить» переключён" if rc == 0 else err)

    elif action == "notify":
        title = str(data.get("title", "iPhone 13")).strip() or "iPhone 13"
        body = str(data.get("body", "")).strip()
        rc, _, err = _run(["notify-send", "-a", "iPhone Remote", title, body])
        ok, message = (rc == 0), ("Уведомление отправлено" if rc == 0 else err)

    elif action == "power_lock":
        rc, _, err = _run(["loginctl", "lock-session"])
        ok, message = (rc == 0), ("Экран заблокирован" if rc == 0 else err)

    elif action == "power_suspend":
        ok, message = _spawn_detached(["systemctl", "suspend"])

    elif action == "power_reboot":
        ok, message = _spawn_detached(["systemctl", "reboot"])

    elif action == "power_off":
        ok, message = _spawn_detached(["systemctl", "poweroff"])

    return {"ok": ok, "message": message}


class VirtualMouse:
    """Zero-dependency Linux /dev/uinput virtual mouse."""

    UI_SET_EVBIT = 0x40045564
    UI_SET_KEYBIT = 0x40045565
    UI_SET_RELBIT = 0x40045566
    UI_DEV_SETUP = 0x405C5503
    UI_DEV_CREATE = 0x5501
    UI_DEV_DESTROY = 0x5502

    EV_SYN = 0x00
    EV_KEY = 0x01
    EV_REL = 0x02

    REL_X = 0x00
    REL_Y = 0x01
    REL_HWHEEL = 0x06
    REL_WHEEL = 0x08

    BUTTONS = {
        "left": 0x110,
        "right": 0x111,
        "middle": 0x112,
    }

    def __init__(self) -> None:
        self._fd: int | None = None
        self._lock = threading.Lock()

    def _ensure_open(self) -> None:
        if self._fd is not None:
            return
        fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        try:
            fcntl.ioctl(fd, self.UI_SET_EVBIT, self.EV_SYN)
            fcntl.ioctl(fd, self.UI_SET_EVBIT, self.EV_KEY)
            for code in self.BUTTONS.values():
                fcntl.ioctl(fd, self.UI_SET_KEYBIT, code)
            fcntl.ioctl(fd, self.UI_SET_EVBIT, self.EV_REL)
            for rel in (self.REL_X, self.REL_Y, self.REL_WHEEL, self.REL_HWHEEL):
                fcntl.ioctl(fd, self.UI_SET_RELBIT, rel)
            setup = struct.pack("HHHH80sI", 0x03, 0x1234, 0x5679, 1, b"iPhone Remote Touchpad", 0)
            fcntl.ioctl(fd, self.UI_DEV_SETUP, setup)
            fcntl.ioctl(fd, self.UI_DEV_CREATE)
            time.sleep(0.05)
            self._fd = fd
        except Exception:
            os.close(fd)
            raise

    def _emit(self, ev_type: int, code: int, value: int) -> None:
        assert self._fd is not None
        os.write(self._fd, struct.pack("llHHi", 0, 0, ev_type, code, int(value)))

    def _syn(self) -> None:
        self._emit(self.EV_SYN, 0, 0)

    def _reset(self) -> None:
        if self._fd is not None:
            try:
                fcntl.ioctl(self._fd, self.UI_DEV_DESTROY)
            except Exception:
                pass
            try:
                os.close(self._fd)
            except Exception:
                pass
            self._fd = None

    def handle(self, payload: dict[str, Any]) -> bool:
        with self._lock:
            for _ in range(2):
                try:
                    self._ensure_open()
                    dx = int(round(float(payload.get("dx", 0))))
                    dy = int(round(float(payload.get("dy", 0))))
                    wheel = int(round(float(payload.get("wheel", 0))))
                    hwheel = int(round(float(payload.get("hwheel", 0))))

                    moved = False
                    if dx:
                        self._emit(self.EV_REL, self.REL_X, dx)
                        moved = True
                    if dy:
                        self._emit(self.EV_REL, self.REL_Y, dy)
                        moved = True
                    if wheel:
                        self._emit(self.EV_REL, self.REL_WHEEL, wheel)
                        moved = True
                    if hwheel:
                        self._emit(self.EV_REL, self.REL_HWHEEL, hwheel)
                        moved = True
                    if moved:
                        self._syn()

                    if "down" in payload:
                        code = self.BUTTONS.get(str(payload["down"]))
                        if code:
                            self._emit(self.EV_KEY, code, 1)
                            self._syn()

                    if "up" in payload:
                        code = self.BUTTONS.get(str(payload["up"]))
                        if code:
                            self._emit(self.EV_KEY, code, 0)
                            self._syn()

                    if "click" in payload:
                        code = self.BUTTONS.get(str(payload["click"]))
                        if code:
                            self._emit(self.EV_KEY, code, 1)
                            self._syn()
                            time.sleep(0.015)
                            self._emit(self.EV_KEY, code, 0)
                            self._syn()

                    if "dblclick" in payload:
                        code = self.BUTTONS.get(str(payload["dblclick"]), self.BUTTONS["left"])
                        for _ in range(2):
                            self._emit(self.EV_KEY, code, 1)
                            self._syn()
                            time.sleep(0.015)
                            self._emit(self.EV_KEY, code, 0)
                            self._syn()
                            time.sleep(0.05)

                    return True
                except OSError:
                    self._reset()
            return False


_MOUSE = VirtualMouse()


def mouse_action(payload: dict[str, Any]) -> dict[str, Any]:
    """Execute a virtual mouse move, scroll, or click via /dev/uinput."""
    ok = _MOUSE.handle(payload)
    return {"ok": ok} if ok else {"ok": False, "error": "Не удалось открыть /dev/uinput"}
