#!/usr/bin/env python3
"""Zero-dependency HTTP remote server for controlling Arch Linux / Hyprland from iPhone."""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import mimetypes
import os
import secrets
import shutil
import socket
import struct
import subprocess
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import system_ctrl

ROOT_DIR = Path(__file__).resolve().parent
WEB_DIR = ROOT_DIR / "web"
AUTH_FILE = ROOT_DIR / ".remote_auth.json"
DEFAULT_PORT = 8765


def load_or_create_auth(pin_override: str | None = None) -> dict[str, str]:
    """Load persistent token & 6-digit PIN or create them securely."""
    data: dict[str, str] = {}
    if AUTH_FILE.exists():
        try:
            loaded = json.loads(AUTH_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and loaded.get("token") and loaded.get("pin"):
                data = {"token": str(loaded["token"]), "pin": str(loaded["pin"])}
        except (OSError, json.JSONDecodeError):
            data = {}

    if not data:
        data = {
            "token": secrets.token_urlsafe(18),
            "pin": f"{secrets.randbelow(900000) + 100000}",
        }

    if pin_override:
        data["pin"] = pin_override.strip()

    AUTH_FILE.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.chmod(AUTH_FILE, 0o600)
    return data


def get_lan_ips() -> list[str]:
    """Collect physical LAN/Wi-Fi IPv4 addresses on this machine."""
    ips: list[str] = []
    skip_prefixes = ("lo", "docker", "br-", "veth", "virbr", "tun", "tap")
    try:
        out = subprocess.check_output(["ip", "-j", "-4", "addr", "show"], text=True, timeout=1.5)
        for iface in json.loads(out):
            ifname = str(iface.get("ifname", ""))
            if ifname.startswith(skip_prefixes):
                continue
            for addr_info in iface.get("addr_info", []):
                ip = addr_info.get("local")
                if ip and not ip.startswith("127.") and ip not in ips:
                    ips.append(ip)
    except Exception:
        pass

    if not ips:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("192.168.1.1", 80))
                ip = s.getsockname()[0]
                if ip and not ip.startswith("127."):
                    ips.append(ip)
        except OSError:
            pass
    return ips


class RemoteConfig:
    def __init__(self, port: int, auth_enabled: bool, token: str, pin: str) -> None:
        self.port = port
        self.auth_enabled = auth_enabled
        self.token = token
        self.pin = pin
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}

    def is_rate_limited(self, client_ip: str) -> bool:
        now = time.monotonic()
        with self._lock:
            recent = [t for t in self._failures.get(client_ip, []) if now - t < 60.0]
            self._failures[client_ip] = recent
            return len(recent) >= 10

    def record_failure(self, client_ip: str) -> None:
        now = time.monotonic()
        with self._lock:
            recent = [t for t in self._failures.get(client_ip, []) if now - t < 60.0]
            recent.append(now)
            self._failures[client_ip] = recent

    def clear_failures(self, client_ip: str) -> None:
        with self._lock:
            self._failures.pop(client_ip, None)

    def is_valid_secret(self, candidate: str | None) -> bool:
        if not self.auth_enabled:
            return True
        if not candidate:
            return False
        return (
            hmac.compare_digest(candidate, self.token)
            or hmac.compare_digest(candidate, self.pin)
        )


class RemoteHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ThinkPadRemote/1.1"
    WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

    @property
    def cfg(self) -> RemoteConfig:
        return self.server.remote_cfg  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:
        # Compact single-line request log
        print(f"[{self.address_string()}] {format % args}")

    def _send_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, status: int, content_type: str, data: bytes, cache: str = "no-cache") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(data)

    def _read_json_body(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return {}
        if length <= 0 or length > 1_000_000:
            return {}
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
            return parsed if isinstance(parsed, dict) else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}

    def _extract_token(self, query: dict[str, list[str]]) -> str | None:
        header_tok = self.headers.get("X-Remote-Token")
        if header_tok:
            return header_tok.strip()
        auth_hdr = self.headers.get("Authorization", "")
        if auth_hdr.lower().startswith("bearer "):
            return auth_hdr[7:].strip()
        q_tok = query.get("token")
        if q_tok:
            return q_tok[0].strip()
        return None

    def _require_auth(self, query: dict[str, list[str]]) -> bool:
        if self.cfg.is_valid_secret(self._extract_token(query)):
            return True
        self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Требуется авторизация"})
        return False

    def _serve_static(self, rel_path: str) -> None:
        clean = rel_path.lstrip("/") or "index.html"
        target = (WEB_DIR / clean).resolve()
        if not str(target).startswith(str(WEB_DIR.resolve())) or not target.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Файл не найден"})
            return
        ctype, _ = mimetypes.guess_type(str(target))
        if target.suffix == ".webmanifest":
            ctype = "application/manifest+json; charset=utf-8"
        elif ctype and ctype.startswith("text/"):
            ctype = f"{ctype}; charset=utf-8"
        data = target.read_bytes()
        self._send_bytes(HTTPStatus.OK, ctype or "application/octet-stream", data, cache="no-cache")

    def _handle_mouse_ws(self) -> None:
        key = self.headers.get("Sec-WebSocket-Key")
        if not key:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Missing Sec-WebSocket-Key"})
            return
        accept = base64.b64encode(
            hashlib.sha1((key.strip() + self.WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.close_connection = True

        conn = self.connection
        conn.settimeout(60.0)
        try:
            while True:
                hdr = conn.recv(2)
                if len(hdr) < 2:
                    break
                b1, b2 = hdr[0], hdr[1]
                opcode = b1 & 0x0F
                if opcode == 0x8:
                    break
                masked = (b2 & 0x80) != 0
                length = b2 & 0x7F
                if length == 126:
                    ext = conn.recv(2)
                    if len(ext) < 2:
                        break
                    length = struct.unpack("!H", ext)[0]
                elif length == 127:
                    ext = conn.recv(8)
                    if len(ext) < 8:
                        break
                    length = struct.unpack("!Q", ext)[0]
                if length > 65536:
                    break
                mask = conn.recv(4) if masked else b""
                if masked and len(mask) < 4:
                    break
                payload = bytearray()
                while len(payload) < length:
                    chunk = conn.recv(length - len(payload))
                    if not chunk:
                        break
                    payload.extend(chunk)
                if len(payload) < length:
                    break
                if masked:
                    for i in range(length):
                        payload[i] ^= mask[i & 3]
                if opcode == 0x9:
                    conn.sendall(bytes([0x8A, length]) + bytes(payload))
                    continue
                if opcode == 0x1:
                    try:
                        data = json.loads(payload.decode("utf-8"))
                        if isinstance(data, dict):
                            system_ctrl.mouse_action(data)
                    except Exception:
                        pass
        except Exception:
            pass

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        path = parsed.path

        if path == "/ws/mouse" and self.headers.get("Upgrade", "").lower() == "websocket":
            if not self._require_auth(query):
                return
            self._handle_mouse_ws()
            return

        if path == "/api/health":
            self._send_json(HTTPStatus.OK, {
                "ok": True,
                "auth_required": self.cfg.auth_enabled,
                "authorized": self.cfg.is_valid_secret(self._extract_token(query)),
            })
            return

        if path == "/api/state":
            if not self._require_auth(query):
                return
            state = system_ctrl.get_full_state()
            ips = get_lan_ips()
            state["server"] = {
                "port": self.cfg.port,
                "ips": ips,
                "primary_url": f"http://{ips[0]}:{self.cfg.port}" if ips else f"http://localhost:{self.cfg.port}",
                "auth_required": self.cfg.auth_enabled,
            }
            self._send_json(HTTPStatus.OK, state)
            return

        if path == "/api/clipboard":
            if not self._require_auth(query):
                return
            self._send_json(HTTPStatus.OK, system_ctrl.get_clipboard())
            return

        if path == "/api/screenshot":
            if not self._require_auth(query):
                return
            ok, result = system_ctrl.capture_screenshot()
            if not ok:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(result)})
                return
            png_bytes = Path(result).read_bytes()
            self._send_bytes(HTTPStatus.OK, "image/png", png_bytes, cache="no-store")
            return

        if path in ("/", "/index.html", "/app.css", "/app.js", "/manifest.webmanifest", "/icon.svg"):
            self._serve_static("index.html" if path == "/" else path)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Маршрут не найден"})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        path = parsed.path

        if path == "/api/auth":
            client_ip = self.client_address[0]
            if self.cfg.is_rate_limited(client_ip):
                self._send_json(HTTPStatus.TOO_MANY_REQUESTS, {"ok": False, "error": "Слишком много попыток. Подождите минуту."})
                return
            body = self._read_json_body()
            candidate = str(body.get("pin") or body.get("token") or "").strip()
            if self.cfg.is_valid_secret(candidate):
                self.cfg.clear_failures(client_ip)
                self._send_json(HTTPStatus.OK, {"ok": True, "token": self.cfg.token})
            else:
                self.cfg.record_failure(client_ip)
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Неверный PIN-код"})
            return

        if path == "/api/action":
            if not self._require_auth(query):
                return
            body = self._read_json_body()
            action = str(body.get("action", "")).strip()
            payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
            res = system_ctrl.execute_action(action, payload)
            res["state"] = system_ctrl.get_full_state()
            status = HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST
            self._send_json(status, res)
            return

        if path == "/api/clipboard":
            if not self._require_auth(query):
                return
            body = self._read_json_body()
            text = str(body.get("text", ""))
            notify = bool(body.get("notify", True))
            res = system_ctrl.set_clipboard(text, notify=notify)
            status = HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST
            self._send_json(status, res)
            return

        if path == "/api/mouse":
            if not self._require_auth(query):
                return
            body = self._read_json_body()
            res = system_ctrl.mouse_action(body)
            status = HTTPStatus.OK if res.get("ok") else HTTPStatus.INTERNAL_SERVER_ERROR
            self._send_json(status, res)
            return

        if path == "/api/shortcut":
            if not self._require_auth(query):
                return
            body = self._read_json_body()
            action = str(body.get("action") or query.get("action", [""])[0]).strip()
            if action == "clipboard":
                text = str(body.get("text", ""))
                res = system_ctrl.set_clipboard(text, notify=True)
            else:
                payload = {k: v for k, v in body.items() if k != "action"}
                res = system_ctrl.execute_action(action, payload)
            status = HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST
            self._send_json(status, res)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Маршрут не найден"})


def print_banner(cfg: RemoteConfig) -> None:
    ips = get_lan_ips()
    print("\n=== ThinkPad T580 // iPhone Remote Console ===")
    if cfg.auth_enabled:
        print(f"PIN для входа:   {cfg.pin}")
        print(f"API Токен:       {cfg.token}")
    else:
        print("Авторизация:     отключена (--no-auth)")

    if ips:
        for ip in ips:
            url = f"http://{ip}:{cfg.port}/?token={cfg.token}" if cfg.auth_enabled else f"http://{ip}:{cfg.port}/"
            print(f"Адрес в Wi-Fi:   {url}")
        if shutil.which("qrencode") and ips:
            primary = f"http://{ips[0]}:{cfg.port}/?token={cfg.token}" if cfg.auth_enabled else f"http://{ips[0]}:{cfg.port}/"
            print("\nСканируй камерой iPhone:")
            subprocess.run(["qrencode", "-t", "ANSIUTF8", primary], check=False)
    else:
        print(f"Локальный адрес: http://127.0.0.1:{cfg.port}/")

    print("\nЕсли iPhone не открывает страницу — проверь UFW:")
    print(f"  sudo ufw allow from 192.168.0.0/16 to any port {cfg.port} proto tcp")
    print("================================================")
    print(f"Сервер запущен на порту {cfg.port} и ждёт запросов с iPhone (остановка: Ctrl+C)\n", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="HTTP remote control server for iPhone")
    parser.add_argument("--host", default="0.0.0.0", help="Bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=int(os.environ.get("REMOTE_PORT", DEFAULT_PORT)))
    parser.add_argument("--pin", default=None, help="Set custom 4-8 digit PIN")
    parser.add_argument("--no-auth", action="store_true", help="Disable PIN/token authentication")
    args = parser.parse_args()

    auth_data = load_or_create_auth(args.pin)
    cfg = RemoteConfig(
        port=args.port,
        auth_enabled=not args.no_auth,
        token=auth_data["token"],
        pin=auth_data["pin"],
    )

    try:
        httpd = ThreadingHTTPServer((args.host, args.port), RemoteHandler)
    except OSError as exc:
        print(f"Не удалось занять порт {args.port}: {exc}")
        print("Возможно, пульт уже запущен в другом окне или фоновом процессе.")
        raise SystemExit(1)

    httpd.remote_cfg = cfg  # type: ignore[attr-defined]
    print_banner(cfg)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nСервер остановлен.")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
