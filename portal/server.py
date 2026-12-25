#!/usr/bin/env python3
"""
RumahCam — Multi-Camera 24/7 Local CCTV Recorder & LAN/Tailscale Realtime VMS Portal.
Supports 1–64 cameras (V380 Wi-Fi & standard RTSP/ONVIF), LAN auto-discovery,
WebRTC/MSE (<1s) via go2rtc + HLS fallback, crash-safe MP4 recording with
auto +faststart remux, automatic storage retention, and Telegram text alerts.
"""

from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import select
import signal
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape as xml_escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

import v380_talk

# --- Configuration ---
PORT = int(os.environ.get("PORTAL_PORT", "8090"))
HTTPS_PORT = int(os.environ.get("PORTAL_HTTPS_PORT", "8443"))
HTTPS_EXTRA_DNS = os.environ.get("HTTPS_EXTRA_DNS", "").strip()
GO2RTC_API_PORT = int(os.environ.get("GO2RTC_API_PORT", "1984"))
GO2RTC_INTERNAL_URL = os.environ.get("GO2RTC_INTERNAL_URL", "http://go2rtc:1984").rstrip("/")
DECODER_HOST = os.environ.get("DECODER_HOST", "v380-decoder").strip()

LAN_IP = os.environ.get("LAN_IP", "192.168.1.10").strip()
TAILSCALE_IP = os.environ.get("TAILSCALE_IP", "").strip()
DEFAULT_SUBNET = os.environ.get("LAN_SUBNET", "").strip() or (
    ".".join(LAN_IP.split(".")[:3]) + ".0/24" if len(LAN_IP.split(".")) == 4 else "192.168.1.0/24"
)

DEFAULT_CAMERA_NAME = os.environ.get("CAMERA_NAME", "RumahCam — Ruang Utama").strip()
DEFAULT_CAM_IP = os.environ.get("V380_IP", "").strip()
DEFAULT_CAM_PORT = int(os.environ.get("V380_PORT", "8800"))
DEFAULT_DEVICE_ID = os.environ.get("V380_DEVICE_ID", "").strip()
DEFAULT_USERNAME = os.environ.get("V380_USERNAME", "admin").strip()
DEFAULT_PASSWORD = os.environ.get("V380_PASSWORD", "")
ENV_ADMIN_PIN = os.environ.get("PORTAL_ADMIN_PIN", "").strip()

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

RECORDINGS_DIR = Path(os.environ.get("RECORDINGS_DIR", "/recordings")).resolve()
CONFIG_DIR = Path(os.environ.get("CONFIG_DIR", "/config")).resolve()
HLS_DIR = Path(os.environ.get("HLS_DIR", "/tmp/hls")).resolve()
STATIC_DIR = Path(__file__).resolve().parent / "static"

SEGMENT_SECONDS = max(60, int(os.environ.get("CCTV_SEGMENT_SECONDS", "900")))
RETENTION_DAYS = max(1, int(os.environ.get("CCTV_RETENTION_DAYS", "7")))
MAX_GB = max(1.0, float(os.environ.get("CCTV_MAX_GB", "50")))
MAX_CAMERAS = 64

# --- Strict Security Allowlists & Regexes ---
CAM_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
HLS_FILE_RE = re.compile(r"^[a-zA-Z0-9_-]+\.(m3u8|ts)$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CLIP_RE = re.compile(r"^[a-zA-Z0-9_-]+\.mp4$")
CLIP_TIME_RE = re.compile(r"(\d{2})-(\d{2})-(\d{2})\.mp4$")
DEVICE_ID_RE = re.compile(r"^\d{4,16}$")

ALLOWED_PTZ = {"up", "down", "left", "right", "stop"}
ALLOWED_LIGHT = {"on", "off", "auto"}
ALLOWED_IMAGE = {"color", "bw", "auto", "flip"}
ALLOWED_SIREN = {"on", "off"}

# --- Runtime State ---
_stop_event = threading.Event()
_state_lock = threading.Lock()
_config_lock = threading.Lock()
_discovery_lock = threading.Lock()
_BOOT_TS = time.time()

_recorder_state: dict[str, dict[str, Any]] = {}
_probe_cache: dict[str, dict[str, Any]] = {}
_discovered_cameras: list[dict[str, Any]] = []
_last_discovery_ts: float = 0.0
_alerted_discovered_ips: set[str] = set()


def log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] [rumahcam] {msg}", flush=True)


def sanitize_single_line(val: str, max_len: int = 128) -> str:
    return val.replace("\r", "").replace("\n", "").replace("\t", " ").replace("\x00", "")[:max_len]


def _parse_legacy_cfg(config_dir: Path) -> Optional[dict[str, Any]]:
    cfg_file = config_dir / "camera.cfg"
    if not cfg_file.is_file():
        return None
    out: dict[str, Any] = {}
    try:
        for line in cfg_file.read_text(encoding="utf-8").splitlines():
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v
    except OSError:
        return None
    return out


def _sync_v380_workers_file(store: dict[str, Any], config_dir: Path, bump_reload: bool = False) -> None:
    """Write tab-separated V380 worker list for multi-camera decoder container."""
    config_dir.mkdir(parents=True, exist_ok=True)
    workers_file = config_dir / "v380_workers.tsv"
    tmp_file = config_dir / "v380_workers.tsv.tmp"
    lines: list[str] = ["# cam_id\tip\tport\tdevice_id\tusername\tpassword\trtsp_port\thttp_port"]
    for idx, cam in enumerate(store.get("cameras", [])):
        if cam.get("type") != "v380" or not cam.get("enabled", True):
            continue
        if not cam.get("password") or not cam.get("ip") or not cam.get("device_id"):
            continue
        rtsp_port = 8554 + idx
        http_port = 8080 + idx
        fields = [
            sanitize_single_line(str(cam["id"]), 24),
            sanitize_single_line(str(cam["ip"]), 64),
            str(int(cam.get("port", 8800))),
            sanitize_single_line(str(cam["device_id"]), 32),
            sanitize_single_line(str(cam.get("username", "admin")), 64),
            sanitize_single_line(str(cam["password"]), 128),
            str(rtsp_port),
            str(http_port),
        ]
        lines.append("\t".join(fields))

    new_content = "\n".join(lines) + "\n"
    old_content = workers_file.read_text(encoding="utf-8") if workers_file.is_file() else ""
    if new_content != old_content or bump_reload:
        tmp_file.write_text(new_content, encoding="utf-8")
        try:
            os.chmod(tmp_file, 0o600)
        except OSError:
            pass
        tmp_file.replace(workers_file)
        (config_dir / "reload.ts").write_text(f"{time.time():.6f}\n", encoding="utf-8")


def load_store(config_dir: Path = CONFIG_DIR) -> dict[str, Any]:
    """Load cameras.json store, auto-migrating legacy camera.cfg or .env on first run."""
    with _config_lock:
        store_file = config_dir / "cameras.json"
        if store_file.is_file():
            try:
                data = json.loads(store_file.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("cameras"), list):
                    data.setdefault("settings", {})
                    data["settings"].setdefault("admin_pin", ENV_ADMIN_PIN)
                    data["settings"].setdefault("telegram_notify", True)
                    data["settings"].setdefault("lan_subnet", DEFAULT_SUBNET)
                    return data
            except (OSError, json.JSONDecodeError):
                pass

        # Auto-migrate from legacy camera.cfg or .env defaults
        legacy = _parse_legacy_cfg(config_dir) or {}
        cameras: list[dict[str, Any]] = []
        init_ip = legacy.get("ip", DEFAULT_CAM_IP).strip()
        init_dev_id = legacy.get("device_id", DEFAULT_DEVICE_ID).strip()
        if init_ip or init_dev_id:
            try:
                init_port = int(legacy.get("port", DEFAULT_CAM_PORT))
            except ValueError:
                init_port = 8800
            cameras.append({
                "id": "cam1",
                "name": legacy.get("camera_name", DEFAULT_CAMERA_NAME).strip() or DEFAULT_CAMERA_NAME,
                "type": "v380",
                "ip": init_ip,
                "port": init_port,
                "device_id": init_dev_id,
                "mac": "",
                "username": legacy.get("username", DEFAULT_USERNAME).strip() or "admin",
                "password": legacy.get("password", DEFAULT_PASSWORD),
                "rtsp_url": "",
                "enabled": True,
                "record_24x7": True,
            })

        tg_raw = str(legacy.get("telegram_notify", "true")).strip().lower()
        store = {
            "settings": {
                "admin_pin": legacy.get("admin_pin", ENV_ADMIN_PIN).strip(),
                "telegram_notify": tg_raw not in ("0", "false", "no", "off"),
                "lan_subnet": DEFAULT_SUBNET,
            },
            "cameras": cameras,
        }
        _persist_store_unlocked(store, config_dir, bump_reload=True)
        return store


def _persist_store_unlocked(store: dict[str, Any], config_dir: Path, bump_reload: bool = False) -> None:
    config_dir.mkdir(parents=True, exist_ok=True)
    store_file = config_dir / "cameras.json"
    tmp_file = config_dir / "cameras.json.tmp"
    tmp_file.write_text(json.dumps(store, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp_file, 0o600)
    except OSError:
        pass
    tmp_file.replace(store_file)
    _sync_v380_workers_file(store, config_dir, bump_reload=bump_reload)


def get_camera_ports(store: dict[str, Any], cam_id: str) -> Tuple[int, int]:
    """Return internal (rtsp_port, http_port) for a camera's V380 worker."""
    for idx, cam in enumerate(store.get("cameras", [])):
        if cam.get("id") == cam_id:
            return 8554 + idx, 8080 + idx
    return 8554, 8080


def get_camera_rtsp_source(store: dict[str, Any], cam: dict[str, Any]) -> str:
    if cam.get("type") == "rtsp":
        return str(cam.get("rtsp_url", "")).strip()
    rtsp_port, _ = get_camera_ports(store, cam["id"])
    return f"rtsp://{DECODER_HOST}:{rtsp_port}/live"


def build_onvif_wsse_header(username: str, password: str) -> str:
    """Build standard ONVIF WS-Security UsernameToken PasswordDigest XML header."""
    nonce_bytes = secrets.token_bytes(16)
    created = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    digest_raw = hashlib.sha1(nonce_bytes + created.encode("utf-8") + password.encode("utf-8")).digest()
    digest_b64 = base64.b64encode(digest_raw).decode("ascii")
    nonce_b64 = base64.b64encode(nonce_bytes).decode("ascii")
    return (
        "<s:Header>"
        '<Security s:mustUnderstand="1" xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">'
        "<UsernameToken>"
        f"<Username>{xml_escape(username)}</Username>"
        '<Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest">'
        f"{digest_b64}</Password>"
        '<Nonce EncodingType="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary">'
        f"{nonce_b64}</Nonce>"
        '<Created xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">'
        f"{created}</Created>"
        "</UsernameToken>"
        "</Security>"
        "</s:Header>"
    )


def build_onvif_set_user_soap(
    auth_user: str,
    auth_pass: str,
    target_user: str,
    new_password: str,
) -> str:
    header = build_onvif_wsse_header(auth_user, auth_pass)
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
        'xmlns:tds="http://www.onvif.org/ver10/device/wsdl" '
        'xmlns:tt="http://www.onvif.org/ver10/schema">'
        f"{header}"
        "<s:Body>"
        "<tds:SetUser><tds:User>"
        f"<tt:Username>{xml_escape(target_user)}</tt:Username>"
        f"<tt:Password>{xml_escape(new_password)}</tt:Password>"
        "<tt:UserLevel>Administrator</tt:UserLevel>"
        "</tds:User></tds:SetUser>"
        "</s:Body>"
        "</s:Envelope>"
    )


def change_onvif_camera_password(
    cam_id: str,
    onvif_port: int,
    target_user: str,
    new_password: str,
    config_dir: Path = CONFIG_DIR,
) -> Tuple[bool, str]:
    """Send ONVIF tds:SetUser to an RTSP/ONVIF IP camera and update stored credentials on success."""
    if not CAM_ID_RE.fullmatch(cam_id):
        return False, "ID kamera tidak valid."
    if not (1 <= onvif_port <= 65535):
        return False, "Port ONVIF harus angka 1–65535 (umumnya 80, 8000, 8899, atau 2020)."
    target_user = sanitize_single_line(target_user.strip(), 64)
    new_password = sanitize_single_line(new_password, 128)
    if not target_user or len(new_password) < 4:
        return False, "Username wajib diisi dan password baru minimal 4 karakter."

    store = load_store(config_dir)
    cam = next((c for c in store.get("cameras", []) if c["id"] == cam_id), None)
    if not cam:
        return False, "Kamera tidak ditemukan."
    if cam.get("type") != "rtsp":
        return False, "Ganti password ONVIF hanya berlaku untuk kamera IP standar (RTSP/ONVIF), bukan kamera V380."

    ip_str = cam.get("ip", "").strip()
    try:
        ipaddress.IPv4Address(ip_str)
    except ValueError:
        return False, "IP kamera tidak valid untuk koneksi ONVIF."

    auth_user = cam.get("username") or target_user
    auth_pass = cam.get("password") or ""
    soap_body = build_onvif_set_user_soap(auth_user, auth_pass, target_user, new_password).encode("utf-8")
    url = f"http://{ip_str}:{onvif_port}/onvif/device_service"
    req = urllib.request.Request(
        url,
        data=soap_body,
        method="POST",
        headers={
            "Content-Type": 'application/soap+xml; charset=utf-8; action="http://www.onvif.org/ver10/device/wsdl/SetUser"',
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=6.0) as resp:
            resp_text = resp.read().decode("utf-8", errors="replace")
            if resp.status != 200 or "Fault" in resp_text:
                return False, "Kamera menolak perintah ONVIF SetUser (periksa port ONVIF / password lama)."
    except urllib.error.HTTPError as err:
        return False, f"Kamera ONVIF menolak permintaan (HTTP {err.code}). Pastikan ONVIF aktif & port benar."
    except Exception as exc:
        return False, f"Gagal menghubungi layanan ONVIF di {ip_str}:{onvif_port}: {exc}"

    # Update saved RTSP URL with the new password
    parsed = urlparse(cam.get("rtsp_url", ""))
    if parsed.scheme in ("rtsp", "rtsps") and parsed.hostname:
        u_enc = urllib.parse.quote(target_user, safe="")
        p_enc = urllib.parse.quote(new_password, safe="")
        host_part = f"{parsed.hostname}:{parsed.port}" if parsed.port else parsed.hostname
        new_rtsp = f"{parsed.scheme}://{u_enc}:{p_enc}@{host_part}{parsed.path}"
        if parsed.query:
            new_rtsp += f"?{parsed.query}"
        ok, msg, _ = update_camera(cam_id, {"rtsp_url": new_rtsp}, config_dir=config_dir)
        if ok:
            return True, "Password perangkat kamera ONVIF & URL RTSP berhasil diperbarui!"
        return False, msg
    return True, "Password perangkat kamera ONVIF berhasil diperbarui!"


def validate_camera_payload(
    payload: dict[str, Any],
    existing: Optional[dict[str, Any]] = None,
) -> Tuple[bool, str, dict[str, Any]]:
    cam_type = str(payload.get("type", existing["type"] if existing else "v380")).strip().lower()
    if cam_type not in ("v380", "rtsp"):
        return False, "Tipe kamera harus 'v380' atau 'rtsp'.", {}

    name = sanitize_single_line(str(payload.get("name", existing["name"] if existing else "")).strip(), 60)
    if not name:
        name = f"Kamera {payload.get('ip', '')}".strip() or "Kamera Baru"

    enabled = bool(payload.get("enabled", existing.get("enabled", True) if existing else True))
    record_24x7 = bool(payload.get("record_24x7", existing.get("record_24x7", True) if existing else True))
    mac = sanitize_single_line(str(payload.get("mac", existing.get("mac", "") if existing else "")).strip(), 32)

    if cam_type == "v380":
        ip_str = str(payload.get("ip", existing["ip"] if existing else "")).strip()
        try:
            ipaddress.IPv4Address(ip_str)
        except ValueError:
            return False, "Format IP kamera tidak valid (contoh: 192.168.1.50).", {}

        try:
            port_val = int(payload.get("port", existing["port"] if existing else 8800))
            if not (1 <= port_val <= 65535):
                raise ValueError()
        except (TypeError, ValueError):
            return False, "Port kamera harus angka 1–65535.", {}

        device_id = str(payload.get("device_id", existing["device_id"] if existing else "")).strip()
        if not DEVICE_ID_RE.fullmatch(device_id):
            return False, "ID perangkat kamera harus berupa angka (4–16 digit).", {}

        username = sanitize_single_line(str(payload.get("username", existing["username"] if existing else device_id)).strip(), 64)
        if not username:
            username = device_id

        pw_raw = payload.get("password")
        if pw_raw is None or str(pw_raw) == "":
            password = existing["password"] if existing else ""
        else:
            password = sanitize_single_line(str(pw_raw), 128)
        if not password:
            return False, "Password perangkat kamera wajib diisi agar kamera bisa tersambung.", {}

        return True, "", {
            "name": name,
            "type": "v380",
            "ip": ip_str,
            "port": port_val,
            "device_id": device_id,
            "mac": mac,
            "username": username,
            "password": password,
            "rtsp_url": "",
            "enabled": enabled,
            "record_24x7": record_24x7,
        }
    else:
        rtsp_url = sanitize_single_line(str(payload.get("rtsp_url", existing.get("rtsp_url", "") if existing else "")).strip(), 300)
        parsed = urlparse(rtsp_url)
        if parsed.scheme not in ("rtsp", "rtsps") or not parsed.hostname:
            return False, "URL RTSP harus diawali rtsp:// (contoh: rtsp://admin:pass@192.168.1.50:554/stream1).", {}
        ip_str = str(payload.get("ip", "")).strip() or parsed.hostname
        port_val = parsed.port or 554
        return True, "", {
            "name": name,
            "type": "rtsp",
            "ip": ip_str,
            "port": port_val,
            "device_id": "",
            "mac": mac,
            "username": parsed.username or "",
            "password": parsed.password or "",
            "rtsp_url": rtsp_url,
            "enabled": enabled,
            "record_24x7": record_24x7,
        }


def add_camera(payload: dict[str, Any], config_dir: Path = CONFIG_DIR) -> Tuple[bool, str, Optional[dict[str, Any]]]:
    store = load_store(config_dir)
    if len(store["cameras"]) >= MAX_CAMERAS:
        return False, f"Maksimal {MAX_CAMERAS} kamera tercapai.", None

    ok, err, clean = validate_camera_payload(payload, existing=None)
    if not ok:
        return False, err, None

    with _config_lock:
        store = load_store_unlocked_read(config_dir, store)
        used_ids = {c["id"] for c in store["cameras"]}
        n = 1
        while f"cam{n}" in used_ids:
            n += 1
        cam_obj = {"id": f"cam{n}", **clean}
        store["cameras"].append(cam_obj)
        _persist_store_unlocked(store, config_dir, bump_reload=True)
    sync_go2rtc_streams(store)
    return True, f"Kamera '{cam_obj['name']}' berhasil ditambahkan.", sanitize_camera_public(cam_obj)


def update_camera(cam_id: str, payload: dict[str, Any], config_dir: Path = CONFIG_DIR) -> Tuple[bool, str, Optional[dict[str, Any]]]:
    if not CAM_ID_RE.fullmatch(cam_id):
        return False, "ID kamera tidak valid.", None
    store = load_store(config_dir)
    with _config_lock:
        store = load_store_unlocked_read(config_dir, store)
        target_idx = next((i for i, c in enumerate(store["cameras"]) if c["id"] == cam_id), -1)
        if target_idx < 0:
            return False, "Kamera tidak ditemukan.", None
        existing = store["cameras"][target_idx]
        ok, err, clean = validate_camera_payload(payload, existing=existing)
        if not ok:
            return False, err, None
        updated = {"id": cam_id, **clean}
        store["cameras"][target_idx] = updated
        _persist_store_unlocked(store, config_dir, bump_reload=True)
    sync_go2rtc_streams(store)
    return True, f"Pengaturan '{updated['name']}' berhasil disimpan.", sanitize_camera_public(updated)


def delete_camera(cam_id: str, config_dir: Path = CONFIG_DIR) -> Tuple[bool, str]:
    if not CAM_ID_RE.fullmatch(cam_id):
        return False, "ID kamera tidak valid."
    store = load_store(config_dir)
    with _config_lock:
        store = load_store_unlocked_read(config_dir, store)
        before = len(store["cameras"])
        store["cameras"] = [c for c in store["cameras"] if c["id"] != cam_id]
        if len(store["cameras"]) == before:
            return False, "Kamera tidak ditemukan."
        _persist_store_unlocked(store, config_dir, bump_reload=True)
    remove_go2rtc_stream(cam_id)
    sync_go2rtc_streams(store)
    return True, "Kamera dihapus dari daftar (arsip rekaman di disk tetap aman)."


def update_global_settings(payload: dict[str, Any], config_dir: Path = CONFIG_DIR) -> Tuple[bool, str]:
    store = load_store(config_dir)
    with _config_lock:
        store = load_store_unlocked_read(config_dir, store)
        s = store["settings"]
        if "telegram_notify" in payload:
            s["telegram_notify"] = bool(payload["telegram_notify"])
        if "new_admin_pin" in payload and payload["new_admin_pin"] is not None:
            s["admin_pin"] = sanitize_single_line(str(payload["new_admin_pin"]).strip(), 32)
        if "lan_subnet" in payload and str(payload["lan_subnet"]).strip():
            subnet_str = str(payload["lan_subnet"]).strip()
            try:
                net = ipaddress.IPv4Network(subnet_str, strict=False)
                if net.prefixlen < 22:
                    return False, "Subnet LAN maksimal /22 (contoh: 192.168.1.0/24)."
                s["lan_subnet"] = str(net)
            except ValueError:
                return False, "Format subnet LAN tidak valid (contoh: 192.168.1.0/24)."
        _persist_store_unlocked(store, config_dir, bump_reload=False)
    return True, "Pengaturan global RumahCam disimpan."


def load_store_unlocked_read(config_dir: Path, fallback: dict[str, Any]) -> dict[str, Any]:
    sf = config_dir / "cameras.json"
    if sf.is_file():
        try:
            return json.loads(sf.read_text(encoding="utf-8"))
        except Exception:
            pass
    return fallback


def sanitize_camera_public(cam: dict[str, Any]) -> dict[str, Any]:
    """Strip secrets before returning camera metadata to browser."""
    rtsp_masked = ""
    if cam.get("type") == "rtsp" and cam.get("rtsp_url"):
        p = urlparse(cam["rtsp_url"])
        host_port = f"{p.hostname}:{p.port}" if p.port else (p.hostname or "")
        rtsp_masked = f"{p.scheme}://{host_port}{p.path}"
    return {
        "id": cam["id"],
        "name": cam["name"],
        "type": cam.get("type", "v380"),
        "ip": cam.get("ip", ""),
        "port": cam.get("port", 8800),
        "device_id": cam.get("device_id", ""),
        "mac": cam.get("mac", ""),
        "username": cam.get("username", ""),
        "has_password": bool(cam.get("password")),
        "rtsp_preview": rtsp_masked,
        "enabled": bool(cam.get("enabled", True)),
        "record_24x7": bool(cam.get("record_24x7", True)),
        "stream_name": cam["id"],
        "hls_url": f"/hls/{cam['id']}/live.m3u8",
    }


def sync_go2rtc_streams(store: Optional[dict[str, Any]] = None) -> None:
    """Dynamically register all enabled cameras in go2rtc without container restart."""
    st = store or load_store(CONFIG_DIR)
    for cam in st.get("cameras", []):
        if not cam.get("enabled", True):
            continue
        if cam.get("type") == "v380" and not cam.get("password"):
            continue
        cid = cam["id"]
        src_url = get_camera_rtsp_source(st, cam)
        if not src_url:
            continue
        # For RTSP/ONVIF cameras, keep native backchannel support for two-way audio
        srcs = [src_url, f"ffmpeg:{cid}#audio=opus", f"ffmpeg:{cid}#audio=aac"]
        qs = urllib.parse.urlencode([("name", cid)] + [("src", s) for s in srcs])
        req = urllib.request.Request(f"{GO2RTC_INTERNAL_URL}/api/streams?{qs}", method="PUT", data=b"")
        try:
            with urllib.request.urlopen(req, timeout=3.0):
                pass
        except Exception:
            pass


def remove_go2rtc_stream(cam_id: str) -> None:
    qs = urllib.parse.urlencode({"src": cam_id})
    req = urllib.request.Request(f"{GO2RTC_INTERNAL_URL}/api/streams?{qs}", method="DELETE")
    try:
        with urllib.request.urlopen(req, timeout=3.0):
            pass
    except Exception:
        pass


def read_decoder_status(cam_id: str, config_dir: Path = CONFIG_DIR) -> str:
    for p in (config_dir / f"status_{cam_id}.txt", config_dir / "decoder.status"):
        if p.is_file():
            try:
                return p.read_text(encoding="utf-8").strip()
            except OSError:
                pass
    return ""


def safe_resolve_child(base_dir: Path, *parts: str) -> Optional[Path]:
    try:
        base_resolved = base_dir.resolve()
        candidate = base_resolved.joinpath(*parts).resolve()
        if not candidate.is_relative_to(base_resolved) or candidate == base_resolved:
            return None
        return candidate
    except (OSError, ValueError):
        return None


def validate_recording_parts(date_str: str, filename: str) -> bool:
    return bool(DATE_RE.fullmatch(date_str) and CLIP_RE.fullmatch(filename))


def validate_hls_filename(filename: str) -> bool:
    return bool(HLS_FILE_RE.fullmatch(filename))


def parse_range_header(range_header: str, file_size: int) -> Optional[Tuple[int, int]]:
    if not range_header or not range_header.startswith("bytes=") or file_size <= 0:
        return None
    spec = range_header[6:].strip()
    if "," in spec or "-" not in spec:
        return None
    start_s, end_s = spec.split("-", 1)
    try:
        if start_s == "":
            suffix_len = int(end_s)
            if suffix_len <= 0:
                return None
            return (max(0, file_size - suffix_len), file_size - 1)
        start = int(start_s)
        if start < 0 or start >= file_size:
            return None
        end = file_size - 1 if end_s == "" else min(int(end_s), file_size - 1)
        return (start, end) if end >= start else None
    except ValueError:
        return None


def ensure_date_dirs(base_dir: Path, now: Optional[datetime] = None) -> None:
    dt = now or datetime.now()
    for offset in (0, 1):
        (base_dir / (dt + timedelta(days=offset)).strftime("%Y-%m-%d")).mkdir(parents=True, exist_ok=True)


def _iter_camera_recording_dirs(recordings_dir: Path, camera_id: Optional[str] = None) -> list[Tuple[str, Path]]:
    """Return list of (cam_id, date_parent_dir), including legacy root YYYY-MM-DD as cam1."""
    pairs: list[Tuple[str, Path]] = []
    if not recordings_dir.exists():
        return pairs
    # Legacy top-level YYYY-MM-DD folders belong to cam1
    if camera_id in (None, "", "cam1"):
        has_legacy = any(p.is_dir() and DATE_RE.fullmatch(p.name) for p in recordings_dir.iterdir())
        if has_legacy:
            pairs.append(("cam1", recordings_dir))
    for p in sorted(recordings_dir.iterdir(), key=lambda x: x.name):
        if p.is_dir() and CAM_ID_RE.fullmatch(p.name) and not DATE_RE.fullmatch(p.name):
            if camera_id in (None, "", p.name):
                pairs.append((p.name, p))
    return pairs


def list_recordings(
    recordings_dir: Path,
    camera_id: Optional[str] = None,
    now_ts: Optional[float] = None,
) -> dict[str, Any]:
    """Return recordings grouped by date (newest first), optionally filtered by camera_id."""
    current_ts = now_ts if now_ts is not None else time.time()
    with _state_lock:
        active_rec_cams = {cid for cid, st in _recorder_state.items() if st.get("active")}

    by_date: dict[str, list[dict[str, Any]]] = {}
    newest_by_cam: dict[str, Tuple[Tuple[str, str, str], dict[str, Any], float]] = {}
    total_bytes = 0
    total_clips = 0

    for cid, parent_dir in _iter_camera_recording_dirs(recordings_dir, camera_id):
        for d in parent_dir.iterdir():
            if not d.is_dir() or not DATE_RE.fullmatch(d.name):
                continue
            for f in d.iterdir():
                if not f.is_file() or not CLIP_RE.fullmatch(f.name):
                    continue
                try:
                    st = f.stat()
                except OSError:
                    continue
                if st.st_size < 1024:
                    continue
                total_bytes += st.st_size
                total_clips += 1
                m = CLIP_TIME_RE.search(f.name)
                time_label = f"{m.group(1)}:{m.group(2)}:{m.group(3)}" if m else datetime.fromtimestamp(st.st_mtime).strftime("%H:%M:%S")
                is_active = (current_ts - st.st_mtime) < 45.0
                entry = {
                    "camera_id": cid,
                    "name": f.name,
                    "date": d.name,
                    "time_label": time_label,
                    "size_bytes": st.st_size,
                    "size_mb": round(st.st_size / (1024 * 1024), 2),
                    "recording": is_active,
                    "status": "recording" if is_active else "saved",
                    "play_url": f"/api/recordings/play/{cid}/{d.name}/{f.name}",
                    "download_url": f"/api/recordings/download/{cid}/{d.name}/{f.name}",
                }
                by_date.setdefault(d.name, []).append(entry)
                sort_key = (d.name, time_label, f.name)
                prev = newest_by_cam.get(cid)
                if prev is None or sort_key > prev[0]:
                    newest_by_cam[cid] = (sort_key, entry, st.st_mtime)

    # Guarantee the newest clip of an actively recording camera stays marked "recording"
    # even between FFmpeg fragmented-MP4 keyframe flushes (up to 180s window).
    for cid, (_, entry, mtime) in newest_by_cam.items():
        if cid in active_rec_cams and (current_ts - mtime) < 180.0:
            entry["recording"] = True
            entry["status"] = "recording"

    dates_out: list[dict[str, Any]] = []
    for date_str in sorted(by_date.keys(), reverse=True):
        clips = sorted(by_date[date_str], key=lambda c: (c["time_label"], c["name"]), reverse=True)
        dates_out.append({
            "date": date_str,
            "count": len(clips),
            "size_mb": round(sum(c["size_bytes"] for c in clips) / (1024 * 1024), 1),
            "clips": clips,
        })

    return {"dates": dates_out, "total_clips": total_clips, "total_bytes": total_bytes}


def resolve_recording_file(recordings_dir: Path, cam_id: str, date_str: str, filename: str) -> Optional[Path]:
    if not (CAM_ID_RE.fullmatch(cam_id) and validate_recording_parts(date_str, filename)):
        return None
    cand = safe_resolve_child(recordings_dir, cam_id, date_str, filename)
    if cand and cand.is_file():
        return cand
    if cam_id == "cam1":
        legacy = safe_resolve_child(recordings_dir, date_str, filename)
        if legacy and legacy.is_file():
            return legacy
    return None


def run_retention_cleanup(
    recordings_dir: Path,
    retention_days: int = RETENTION_DAYS,
    max_gb: float = MAX_GB,
    now: Optional[datetime] = None,
) -> dict[str, int]:
    """Enforce retention_days and max_gb across all cameras without deleting active files."""
    dt = now or datetime.now()
    cutoff_date = (dt - timedelta(days=retention_days)).strftime("%Y-%m-%d")
    today_str = dt.strftime("%Y-%m-%d")
    now_ts = dt.timestamp()
    removed_dirs = 0
    removed_files = 0

    all_clips: list[Tuple[str, str, Path, int, float]] = []
    total_bytes = 0

    for _, parent_dir in _iter_camera_recording_dirs(recordings_dir, None):
        for d in list(parent_dir.iterdir()):
            if not d.is_dir() or not DATE_RE.fullmatch(d.name):
                continue
            if d.name < cutoff_date:
                for item in list(d.iterdir()):
                    if item.is_file():
                        try:
                            item.unlink()
                            removed_files += 1
                        except OSError:
                            pass
                try:
                    d.rmdir()
                    removed_dirs += 1
                except OSError:
                    pass
                continue
            for f in d.iterdir():
                if not f.is_file() or not CLIP_RE.fullmatch(f.name):
                    continue
                try:
                    st = f.stat()
                except OSError:
                    continue
                total_bytes += st.st_size
                all_clips.append((d.name, f.name, f, st.st_size, st.st_mtime))

    max_bytes = int(max_gb * (1024 ** 3))
    target_bytes = int(max_bytes * 0.92)
    if total_bytes > max_bytes:
        all_clips.sort(key=lambda item: (item[0], item[1]))
        for _, _, path, size, mtime in all_clips:
            if total_bytes <= target_bytes:
                break
            if (now_ts - mtime) < 30.0:
                continue
            try:
                path.unlink()
                total_bytes -= size
                removed_files += 1
            except OSError:
                pass

    for _, parent_dir in _iter_camera_recording_dirs(recordings_dir, None):
        for d in list(parent_dir.iterdir()):
            if d.is_dir() and DATE_RE.fullmatch(d.name) and d.name < today_str:
                try:
                    if not any(d.iterdir()):
                        d.rmdir()
                        removed_dirs += 1
                except OSError:
                    pass

    return {"removed_dirs": removed_dirs, "removed_files": removed_files}


def send_telegram_message(text: str, token: str = TELEGRAM_BOT_TOKEN, chat_id: str = TELEGRAM_CHAT_ID) -> Tuple[bool, str]:
    if not token or not chat_id:
        return False, "Token/Chat ID Telegram belum dikonfigurasi di server."
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            return (True, "Notifikasi Telegram terkirim.") if resp.status == 200 else (False, f"HTTP {resp.status}")
    except Exception as exc:
        return False, f"Gagal kirim Telegram: {exc}"


def remux_faststart(clip_path: Path) -> bool:
    tmp_path = clip_path.with_suffix(".fast.mp4")
    try:
        orig_mtime = clip_path.stat().st_mtime
        res = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(clip_path), "-c", "copy", "-movflags", "+faststart", str(tmp_path)],
            capture_output=True, text=True, timeout=60,
        )
        if res.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 1024:
            tmp_path.replace(clip_path)
            os.utime(clip_path, (orig_mtime, orig_mtime))
            return True
        tmp_path.unlink(missing_ok=True)
        return False
    except Exception as exc:
        log(f"Faststart remux failed for {clip_path.name}: {exc}")
        tmp_path.unlink(missing_ok=True)
        return False


def format_clip_telegram_alert(clip_path: Path, date_str: str, inv: dict[str, Any], camera_name: str) -> str:
    st = clip_path.stat()
    size_mb = st.st_size / (1024 * 1024)
    total_gb = inv["total_bytes"] / (1024 ** 3)
    m = CLIP_TIME_RE.search(clip_path.name)
    start_str = f"{m.group(1)}:{m.group(2)}" if m else "--:--"
    end_str = datetime.fromtimestamp(st.st_mtime).strftime("%H:%M")
    lines = [
        f"🎥 <b>{camera_name} — Rekaman Baru Tersimpan</b>",
        "",
        f"📁 File: <code>{clip_path.name}</code>",
        f"📅 Tanggal: <b>{date_str}</b> ({start_str} – {end_str} WITA)",
        f"💾 Ukuran: <b>{size_mb:.1f} MB</b> (Total Arsip: {total_gb:.2f} / {MAX_GB:.0f} GB)",
        "",
        f"🏠 Wi-Fi Rumah: http://{LAN_IP}:{PORT}",
    ]
    if TAILSCALE_IP:
        lines.append(f"🌐 Remote Tailscale: http://{TAILSCALE_IP}:{PORT}")
    return "\n".join(lines)


CLIP_ALERT_MIN_BYTES = max(16384, int(os.environ.get("CLIP_ALERT_MIN_BYTES", str(1024 * 1024))))
CLIP_ALERT_COOLDOWN_SEC = max(15, int(os.environ.get("CLIP_ALERT_COOLDOWN_SEC", "60")))
MICRO_CLIP_WARN_COOLDOWN_SEC = max(60, int(os.environ.get("MICRO_CLIP_WARN_COOLDOWN_SEC", "600")))


def should_send_clip_alert(
    size_bytes: int,
    now_ts: float,
    last_alert_ts: float,
    min_bytes: int = CLIP_ALERT_MIN_BYTES,
    cooldown_sec: int = CLIP_ALERT_COOLDOWN_SEC,
) -> Tuple[bool, str]:
    """Filter out micro-clips from WiFi drops and enforce per-camera Telegram cooldown."""
    if size_bytes < min_bytes:
        return False, "micro_clip"
    if last_alert_ts > 0.0 and (now_ts - last_alert_ts) < cooldown_sec:
        return False, "cooldown"
    return True, "ok"


def clip_finalizer_loop() -> None:
    state_file = CONFIG_DIR / "processed_clips.json"
    processed: set[str] = set()
    last_cam_alert_ts: dict[str, float] = {}
    last_micro_warn_ts: dict[str, float] = {}
    if state_file.is_file():
        try:
            data = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(data, list):
                processed = set(str(x) for x in data)
        except Exception:
            pass

    def save_processed() -> None:
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            state_file.write_text(json.dumps(sorted(processed)[-3000:]), encoding="utf-8")
        except OSError:
            pass

    while not _stop_event.is_set():
        try:
            now_ts = time.time()
            store = load_store(CONFIG_DIR)
            cam_names = {c["id"]: c["name"] for c in store.get("cameras", [])}
            with _state_lock:
                active_rec_cams = {cid for cid, st in _recorder_state.items() if st.get("active")}
            for cid, parent_dir in _iter_camera_recording_dirs(RECORDINGS_DIR, None):
                cam_files: list[Tuple[str, Path]] = []
                for d in sorted(parent_dir.iterdir(), key=lambda p: p.name):
                    if not d.is_dir() or not DATE_RE.fullmatch(d.name):
                        continue
                    for f in sorted(d.iterdir(), key=lambda x: x.name):
                        if f.is_file() and CLIP_RE.fullmatch(f.name):
                            cam_files.append((d.name, f))
                newest_path = cam_files[-1][1] if cam_files else None
                micro_skipped = 0
                for date_str, f in cam_files:
                    rel_key = f"{cid}/{date_str}/{f.name}"
                    legacy_key = f"{date_str}/{f.name}"
                    if rel_key in processed or legacy_key in processed:
                        continue
                    try:
                        st = f.stat()
                    except OSError:
                        continue
                    # Never prematurely finalize the active newest segment while recorder is live
                    min_idle = 120.0 if (f == newest_path and cid in active_rec_cams) else 45.0
                    if st.st_size < 16384 or (now_ts - st.st_mtime) < min_idle:
                        continue

                    is_new_since_boot = st.st_mtime >= (_BOOT_TS - 5.0)
                    t0 = time.time()
                    ok = remux_faststart(f)
                    log(f"Finalized {rel_key} (+faststart={'ok' if ok else 'skip'}, {time.time() - t0:.2f}s)")
                    processed.add(rel_key)
                    save_processed()

                    if is_new_since_boot and store["settings"].get("telegram_notify", True) and TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
                        allow_alert, skip_reason = should_send_clip_alert(
                            st.st_size,
                            time.time(),
                            last_cam_alert_ts.get(cid, 0.0),
                        )
                        if allow_alert:
                            inv = list_recordings(RECORDINGS_DIR)
                            msg = format_clip_telegram_alert(f, date_str, inv, cam_names.get(cid, cid))
                            sent, info = send_telegram_message(msg)
                            if sent:
                                last_cam_alert_ts[cid] = time.time()
                            log(f"Telegram clip alert ({rel_key}): {info if sent else 'ERR ' + info}")
                        else:
                            if skip_reason == "micro_clip":
                                micro_skipped += 1
                            log(f"Telegram clip alert skipped ({rel_key}, reason={skip_reason}, size={st.st_size}B)")

                # Send at most 1 concise instability warning every 10 minutes if >= 3 micro-clips occurred
                if (
                    micro_skipped >= 3
                    and store["settings"].get("telegram_notify", True)
                    and TELEGRAM_BOT_TOKEN
                    and TELEGRAM_CHAT_ID
                    and (time.time() - last_micro_warn_ts.get(cid, 0.0)) >= MICRO_CLIP_WARN_COOLDOWN_SEC
                ):
                    cname = cam_names.get(cid, cid)
                    warn_msg = (
                        f"⚠️ <b>RumahCam — Koneksi Kamera Sempat Fluktuatif</b>\n"
                        f"Kamera: <b>{cname}</b>\n"
                        f"Terdeteksi <b>{micro_skipped} klip pendek (&lt;1 MB)</b> akibat stream sempat putus-nyambung.\n"
                        f"Notifikasi klip mikro diredam otomatis agar Telegram tidak spam. Rekaman tetap berjalan."
                    )
                    sent, info = send_telegram_message(warn_msg)
                    if sent:
                        last_micro_warn_ts[cid] = time.time()
                    log(f"Telegram instability summary ({cid}, micro={micro_skipped}): {info if sent else 'ERR ' + info}")
        except Exception as exc:
            log(f"Clip finalizer error: {exc}")
        _stop_event.wait(15.0)


def tcp_probe(host: str, port: int, timeout: float = 1.0) -> bool:
    if not host:
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def scan_lan_cameras(subnet_cidr: str, configured_ips: set[str], config_dir: Path = CONFIG_DIR) -> list[dict[str, Any]]:
    """Fast concurrent TCP scan for V380 (:8800) and RTSP (:554) cameras + optional UDP discovery metadata."""
    udp_meta: dict[str, dict[str, str]] = {}
    udp_file = config_dir / "discovered_udp.json"
    if udp_file.is_file():
        try:
            for item in json.loads(udp_file.read_text(encoding="utf-8")):
                if isinstance(item, dict) and item.get("ip"):
                    udp_meta[item["ip"]] = item
        except Exception:
            pass

    try:
        net = ipaddress.IPv4Network(subnet_cidr, strict=False)
    except ValueError:
        return []

    hosts = [str(ip) for ip in net.hosts()][:1024]
    skip_ips = set(configured_ips) | {LAN_IP, "127.0.0.1"}

    def check_ip(ip_s: str) -> Optional[dict[str, Any]]:
        if ip_s in skip_ips:
            return None
        if tcp_probe(ip_s, 8800, timeout=0.35):
            meta = udp_meta.get(ip_s, {})
            return {
                "ip": ip_s,
                "port": 8800,
                "type": "v380",
                "device_id": meta.get("device_id", ""),
                "mac": meta.get("mac", ""),
                "label": f"Kamera Wi-Fi V380 ({ip_s})",
            }
        if tcp_probe(ip_s, 554, timeout=0.35):
            return {
                "ip": ip_s,
                "port": 554,
                "type": "rtsp",
                "device_id": "",
                "mac": "",
                "label": f"Kamera IP RTSP ({ip_s})",
            }
        return None

    found: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=48) as ex:
        for res in ex.map(check_ip, hosts):
            if res:
                found.append(res)
    return found


def run_discovery_now(notify_new: bool = False) -> list[dict[str, Any]]:
    global _discovered_cameras, _last_discovery_ts
    store = load_store(CONFIG_DIR)
    configured_ips = {c.get("ip", "") for c in store.get("cameras", []) if c.get("ip")}
    subnet = store["settings"].get("lan_subnet", DEFAULT_SUBNET)
    found = scan_lan_cameras(subnet, configured_ips, CONFIG_DIR)
    with _discovery_lock:
        _discovered_cameras = found
        _last_discovery_ts = time.time()

    if notify_new and store["settings"].get("telegram_notify", True) and TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
        for cam in found:
            ip = cam["ip"]
            if ip not in _alerted_discovered_ips:
                _alerted_discovered_ips.add(ip)
                msg = (
                    f"📷 <b>RumahCam — Kamera Baru Terdeteksi di Jaringan!</b>\n\n"
                    f"🌐 IP: <code>{ip}:{cam['port']}</code> ({cam['type'].upper()})\n"
                    f"👉 Buka RumahCam untuk langsung menghubungkannya:\n"
                    f"🏠 http://{LAN_IP}:{PORT}"
                )
                send_telegram_message(msg)
    return found


def discovery_loop() -> None:
    # First scan shortly after startup, then every 2 minutes
    _stop_event.wait(6.0)
    while not _stop_event.is_set():
        try:
            run_discovery_now(notify_new=True)
        except Exception as exc:
            log(f"Discovery loop error: {exc}")
        _stop_event.wait(120.0)


def is_hls_live(cam_id: str, hls_dir: Path = HLS_DIR) -> bool:
    playlist = hls_dir / cam_id / "live.m3u8"
    try:
        st = playlist.stat()
        return st.st_size > 20 and (time.time() - st.st_mtime) < 15.0
    except OSError:
        return False


def clear_dir_files(d: Path) -> None:
    d.mkdir(parents=True, exist_ok=True)
    for item in d.iterdir():
        if item.is_file():
            try:
                item.unlink()
            except OSError:
                pass


def build_ffmpeg_command(cam_id: str, rtsp_url: str, record_24x7: bool, mix_port: int = 0) -> list[str]:
    cam_hls = HLS_DIR / cam_id
    cam_rec = RECORDINGS_DIR / cam_id
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "warning",
        "-rtsp_transport", "tcp",
        "-fflags", "+genpts+discardcorrupt",
        "-use_wallclock_as_timestamps", "1",
        "-i", rtsp_url,
    ]
    if mix_port > 0:
        cmd.extend([
            "-thread_queue_size", "256",
            "-use_wallclock_as_timestamps", "1",
            "-f", "s16le",
            "-ar", "8000",
            "-ac", "1",
            "-i", f"tcp://127.0.0.1:{mix_port}",
        ])
        if record_24x7:
            fgraph = (
                "[0:a]aresample=async=1[mic];"
                "[1:a]aresample=async=1[talk];"
                "[mic][talk]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,asplit=2[a_hls][a_rec]"
            )
        else:
            fgraph = (
                "[0:a]aresample=async=1[mic];"
                "[1:a]aresample=async=1[talk];"
                "[mic][talk]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[a_hls]"
            )
        cmd.extend([
            "-filter_complex", fgraph,
            # Output 1: HLS fallback (tmpfs) with mixed two-way audio
            "-map", "0:v:0",
            "-map", "[a_hls]",
            "-c:v", "copy",
            "-c:a", "aac",
            "-ar", "16000",
            "-ac", "1",
            "-b:a", "64k",
            "-f", "hls",
            "-hls_time", "2",
            "-hls_list_size", "4",
            "-hls_flags", "delete_segments+independent_segments+omit_endlist",
            "-hls_segment_filename", str(cam_hls / "seg_%05d.ts"),
            str(cam_hls / "live.m3u8"),
        ])
        if record_24x7:
            cmd.extend([
                # Output 2: 24/7 Crash-safe Fragmented MP4 capturing BOTH incoming & outgoing audio
                "-map", "0:v:0",
                "-map", "[a_rec]",
                "-c:v", "copy",
                "-c:a", "aac",
                "-ar", "16000",
                "-ac", "1",
                "-b:a", "64k",
                "-f", "segment",
                "-segment_time", str(SEGMENT_SECONDS),
                "-segment_format", "mp4",
                "-segment_format_options", "movflags=+frag_keyframe+empty_moov+default_base_moof",
                "-reset_timestamps", "1",
                "-strftime", "1",
                str(cam_rec / "%Y-%m-%d" / f"{cam_id}_%H-%M-%S.mp4"),
            ])
        return cmd

    cmd.extend([
        # Output 1: HLS fallback (tmpfs)
        "-map", "0:v:0",
        "-map", "0:a?",
        "-c:v", "copy",
        "-af", "aresample=async=1:first_pts=0",
        "-c:a", "aac",
        "-ar", "16000",
        "-ac", "1",
        "-b:a", "64k",
        "-f", "hls",
        "-hls_time", "2",
        "-hls_list_size", "4",
        "-hls_flags", "delete_segments+independent_segments+omit_endlist",
        "-hls_segment_filename", str(cam_hls / "seg_%05d.ts"),
        str(cam_hls / "live.m3u8"),
    ])
    if record_24x7:
        cmd.extend([
            # Output 2: 24/7 Crash-safe Fragmented MP4 (auto-remuxed to +faststart upon close)
            "-map", "0:v:0",
            "-map", "0:a?",
            "-c:v", "copy",
            "-af", "aresample=async=1:first_pts=0",
            "-c:a", "aac",
            "-ar", "16000",
            "-ac", "1",
            "-b:a", "64k",
            "-f", "segment",
            "-segment_time", str(SEGMENT_SECONDS),
            "-segment_format", "mp4",
            "-segment_format_options", "movflags=+frag_keyframe+empty_moov+default_base_moof",
            "-reset_timestamps", "1",
            "-strftime", "1",
            str(cam_rec / "%Y-%m-%d" / f"{cam_id}_%H-%M-%S.mp4"),
        ])
    return cmd


def _camera_recorder_worker(cam_id: str, rtsp_url: str, record_24x7: bool, stop_evt: threading.Event) -> None:
    parsed = urlparse(rtsp_url)
    host = parsed.hostname or DECODER_HOST
    port = parsed.port or 8554
    cam_hls = HLS_DIR / cam_id
    cam_rec = RECORDINGS_DIR / cam_id
    use_mixer = True
    mixer = v380_talk.get_talkback_mixer(cam_id)

    while not stop_evt.is_set() and not _stop_event.is_set():
        ensure_date_dirs(cam_rec)
        dec_status = read_decoder_status(cam_id, CONFIG_DIR)
        if dec_status.startswith("auth_") or not tcp_probe(host, port, timeout=1.5):
            with _state_lock:
                _recorder_state[cam_id] = {"active": False, "last_error": dec_status or "Menunggu stream..."}
            stop_evt.wait(3.0)
            continue

        clear_dir_files(cam_hls)
        # Prefer pulling via go2rtc RTSP (:8556) so go2rtc keeps the keyframe cache HOT 24/7
        # (instant <0.3s WebRTC/MSE startup in browser & single RTSP consumer on v380-decoder!)
        ffmpeg_input = rtsp_url
        if tcp_probe("go2rtc", 8556, timeout=0.8):
            sync_go2rtc_streams()
            ffmpeg_input = f"rtsp://go2rtc:8556/{cam_id}"
        mix_port = mixer.port if use_mixer else 0
        cmd = build_ffmpeg_command(cam_id, ffmpeg_input, record_24x7, mix_port=mix_port)
        log(f"[{cam_id}] Starting FFmpeg HLS + 24/7 recorder (src={'go2rtc-hot' if ffmpeg_input.startswith('rtsp://go2rtc') else 'direct'}, record={record_24x7}, two_way_mix={mix_port > 0})...")
        proc: Optional[subprocess.Popen[str]] = None
        started_at = time.monotonic()
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            with _state_lock:
                _recorder_state[cam_id] = {"active": True, "last_error": ""}

            def kill_watcher() -> None:
                while proc and proc.poll() is None:
                    if stop_evt.is_set() or _stop_event.is_set():
                        proc.terminate()
                        return
                    time.sleep(1.0)

            threading.Thread(target=kill_watcher, daemon=True).start()
            stderr_tail: list[str] = []
            assert proc.stderr is not None
            for line in proc.stderr:
                clean = line.strip()
                if clean:
                    stderr_tail.append(clean)
                    if len(stderr_tail) > 6:
                        stderr_tail.pop(0)
                    log(f"[{cam_id}:ffmpeg] {clean}")
            rc = proc.wait(timeout=10)
            joined_err = " ".join(stderr_tail)
            if use_mixer and rc != 0 and (time.monotonic() - started_at) < 10.0 and ("matches no streams" in joined_err or "Invalid argument" in joined_err):
                log(f"[{cam_id}] Camera appears audio-less; falling back to single-input recorder.")
                use_mixer = False
            with _state_lock:
                _recorder_state[cam_id] = {"active": False, "last_error": stderr_tail[-1] if stderr_tail else f"exit({rc})"}
        except Exception as exc:
            with _state_lock:
                _recorder_state[cam_id] = {"active": False, "last_error": str(exc)}
            if proc and proc.poll() is None:
                proc.kill()
        stop_evt.wait(4.0)

    v380_talk.stop_talkback_mixer(cam_id)
    with _state_lock:
        _recorder_state.pop(cam_id, None)


def multi_recorder_manager_loop() -> None:
    """Reconcile active per-camera FFmpeg threads and go2rtc stream registrations."""
    active_workers: dict[str, Tuple[str, threading.Event]] = {}
    last_go2rtc_sync = 0.0

    while not _stop_event.is_set():
        store = load_store(CONFIG_DIR)
        desired: dict[str, Tuple[str, bool, str]] = {}
        for cam in store.get("cameras", []):
            if not cam.get("enabled", True):
                continue
            if cam.get("type") == "v380" and not cam.get("password"):
                continue
            cid = cam["id"]
            rtsp_url = get_camera_rtsp_source(store, cam)
            rec = bool(cam.get("record_24x7", True))
            sig = f"{rtsp_url}|{rec}"
            desired[cid] = (rtsp_url, rec, sig)

        # Stop removed or modified workers
        for cid in list(active_workers.keys()):
            if cid not in desired or active_workers[cid][0] != desired[cid][2]:
                active_workers[cid][1].set()
                del active_workers[cid]

        # Start new workers
        for cid, (rtsp_url, rec, sig) in desired.items():
            if cid not in active_workers:
                ev = threading.Event()
                active_workers[cid] = (sig, ev)
                threading.Thread(
                    target=_camera_recorder_worker,
                    args=(cid, rtsp_url, rec, ev),
                    name=f"rec-{cid}",
                    daemon=True,
                ).start()

        # Periodically sync go2rtc in case go2rtc restarted
        if time.time() - last_go2rtc_sync > 20.0:
            sync_go2rtc_streams(store)
            last_go2rtc_sync = time.time()

        _stop_event.wait(3.0)

    for _, ev in active_workers.values():
        ev.set()


def housekeeping_loop() -> None:
    while not _stop_event.is_set():
        try:
            store = load_store(CONFIG_DIR)
            for cam in store.get("cameras", []):
                ensure_date_dirs(RECORDINGS_DIR / cam["id"])
            res = run_retention_cleanup(RECORDINGS_DIR, RETENTION_DAYS, MAX_GB)
            if res["removed_files"] or res["removed_dirs"]:
                log(f"Retention cleanup: removed {res['removed_files']} clips, {res['removed_dirs']} old folders.")
        except Exception as exc:
            log(f"Housekeeping error: {exc}")
        _stop_event.wait(600.0)


def get_camera_runtime_status(store: dict[str, Any], cam: dict[str, Any], g2r_ok: bool) -> dict[str, Any]:
    cid = cam["id"]
    now = time.time()
    cached = _probe_cache.get(cid)
    if cached and (now - cached["ts"] < 4.0):
        cam_ok, dec_ok = cached["cam_ok"], cached["dec_ok"]
    else:
        cam_ok = tcp_probe(cam.get("ip", ""), int(cam.get("port", 8800)), timeout=0.9)
        if cam.get("type") == "v380":
            rtsp_port, _ = get_camera_ports(store, cid)
            dec_ok = tcp_probe(DECODER_HOST, rtsp_port, timeout=0.9) if bool(cam.get("password")) else False
        else:
            dec_ok = cam_ok
        _probe_cache[cid] = {"ts": now, "cam_ok": cam_ok, "dec_ok": dec_ok}

    dec_status = read_decoder_status(cid, CONFIG_DIR) if cam.get("type") == "v380" else ("connected" if cam_ok else "offline")
    configured = bool(cam.get("password")) if cam.get("type") == "v380" else bool(cam.get("rtsp_url"))
    realtime_ready = g2r_ok and dec_ok and (dec_status == "connected" or cam.get("type") == "rtsp")
    hls_live = is_hls_live(cid, HLS_DIR)
    with _state_lock:
        rst = _recorder_state.get(cid, {})

    pub = sanitize_camera_public(cam)
    pub.update({
        "configured": configured,
        "camera_online": cam_ok,
        "decoder_ready": dec_ok,
        "decoder_status": dec_status,
        "realtime_ready": realtime_ready,
        "stream_live": hls_live or realtime_ready,
        "recording_active": bool(rst.get("active", False)),
        "last_error": rst.get("last_error", ""),
    })
    return pub


def proxy_camera_decoder_request(store: dict[str, Any], cam_id: str, path: str, method: str = "GET", timeout: float = 5.0) -> Tuple[int, bytes, str]:
    cam = next((c for c in store.get("cameras", []) if c["id"] == cam_id), None)
    if not cam:
        return 404, json.dumps({"ok": False, "error": "Kamera tidak ditemukan"}).encode(), "application/json"
    if cam.get("type") != "v380":
        return 400, json.dumps({"ok": False, "error": "Kontrol PTZ/Lampu hanya tersedia pada kamera tipe V380."}).encode(), "application/json"
    _, http_port = get_camera_ports(store, cam_id)
    url = f"http://{DECODER_HOST}:{http_port}{path}"
    req = urllib.request.Request(url, method=method, data=b"" if method == "POST" else None)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), resp.headers.get("Content-Type", "application/octet-stream")
    except urllib.error.HTTPError as err:
        return err.code, err.read() or b"", err.headers.get("Content-Type", "text/plain")
    except Exception as exc:
        return 503, json.dumps({"ok": False, "error": f"Kamera belum tersambung: {exc}"}).encode(), "application/json"


class PortalHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 20.0

    def setup(self) -> None:
        super().setup()
        try:
            self.connection.settimeout(self.timeout)
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass

    def log_message(self, format: str, *args: Any) -> None:
        if args and isinstance(args[0], str) and ("/hls/" in args[0] or "favicon.ico" in args[0]):
            return
        log(f"{self.address_string()} {format % args}")

    def _send_common_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Connection", "close")
        self.close_connection = True

    def _send_json(self, data: Any, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_common_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, body: bytes, content_type: str, status: int = 200, cache_control: str = "no-store") -> None:
        self.send_response(status)
        self._send_common_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", cache_control)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _ws_recv_exact(self, sock: socket.socket, n: int) -> Optional[bytes]:
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def _ws_send_frame(self, sock: socket.socket, opcode: int, payload: bytes) -> None:
        header = bytearray([0x80 | (opcode & 0x0F)])
        ln = len(payload)
        if ln < 126:
            header.append(ln)
        elif ln < 65536:
            header.append(126)
            header.extend(ln.to_bytes(2, "big"))
        else:
            header.append(127)
            header.extend(ln.to_bytes(8, "big"))
        sock.sendall(bytes(header) + payload)

    def _handle_v380_talk_ws(self, cid: str) -> None:
        """Real-time RFC 6455 WebSocket handler (/api/cameras/<id>/talk/ws) for live V380 talkback."""
        ws_key = (self.headers.get("Sec-WebSocket-Key") or "").strip()
        if not ws_key:
            self._send_json({"ok": False, "error": "Header Sec-WebSocket-Key hilang"}, 400)
            return
        store = load_store(CONFIG_DIR)
        cam = next((c for c in store.get("cameras", []) if c["id"] == cid), None)
        if not cam or cam.get("type") != "v380" or not (cam.get("ip") and cam.get("device_id") and cam.get("password")):
            self._send_json({"ok": False, "error": "Kamera V380 tidak ditemukan atau belum dikonfigurasi"}, 404)
            return

        accept = base64.b64encode(
            hashlib.sha1((ws_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        sock = self.connection
        self.close_connection = True
        sock.sendall(
            (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
            ).encode("ascii")
        )
        sock.settimeout(25.0)

        session = v380_talk.V380LiveTalkSession(
            cid,
            cam["ip"],
            int(cam.get("port", 8800)),
            int(cam["device_id"]),
            str(cam.get("username", "admin")),
            str(cam["password"]),
        )
        ok, msg = session.open()
        try:
            self._ws_send_frame(
                sock,
                0x01,
                json.dumps({"ok": ok, "message": msg, "version": session.version}, ensure_ascii=False).encode("utf-8"),
            )
            if not ok:
                self._ws_send_frame(sock, 0x08, b"")
                return

            while not _stop_event.is_set():
                head = self._ws_recv_exact(sock, 2)
                if head is None:
                    break
                b1, b2 = head[0], head[1]
                opcode = b1 & 0x0F
                masked = bool(b2 & 0x80)
                length = b2 & 0x7F
                if length == 126:
                    ext = self._ws_recv_exact(sock, 2)
                    if ext is None:
                        break
                    length = int.from_bytes(ext, "big")
                elif length == 127:
                    ext = self._ws_recv_exact(sock, 8)
                    if ext is None:
                        break
                    length = int.from_bytes(ext, "big")
                if length > 262144:
                    break
                mask_key = self._ws_recv_exact(sock, 4) if masked else None
                if masked and mask_key is None:
                    break
                payload = self._ws_recv_exact(sock, length) if length else b""
                if payload is None:
                    break
                if masked and mask_key and payload:
                    payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

                if opcode == 0x08:  # close
                    try:
                        self._ws_send_frame(sock, 0x08, b"")
                    except OSError:
                        pass
                    break
                if opcode == 0x09:  # ping
                    self._ws_send_frame(sock, 0x0A, payload[:125])
                    continue
                if opcode == 0x02 and payload:  # binary 8kHz s16le PCM
                    session.push_pcm(payload)
        except (OSError, ssl.SSLError, BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        finally:
            session.close()

    def _proxy_go2rtc_websocket(self, qs: dict[str, list[str]]) -> None:
        """Same-origin WebSocket proxy (/api/ws?src=<cam>) to internal go2rtc:1984 (enables wss:// over HTTPS)."""
        src = (qs.get("src") or [""])[0].strip()
        if not src or not CAM_ID_RE.match(src):
            self._send_json({"error": "Parameter src tidak valid"}, 400)
            return
        up_parsed = urlparse(GO2RTC_INTERNAL_URL)
        up_host = up_parsed.hostname or "go2rtc"
        up_port = up_parsed.port or 1984
        upstream: Optional[socket.socket] = None
        try:
            upstream = socket.create_connection((up_host, up_port), timeout=5.0)
            upstream.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            upstream.settimeout(None)
            req_lines = [
                f"GET /api/ws?src={urllib.parse.quote(src)} HTTP/1.1",
                f"Host: {up_host}:{up_port}",
                "Upgrade: websocket",
                "Connection: Upgrade",
            ]
            for hname in ("Sec-WebSocket-Key", "Sec-WebSocket-Version", "Sec-WebSocket-Protocol", "Sec-WebSocket-Extensions", "Origin"):
                hval = self.headers.get(hname)
                if hval:
                    req_lines.append(f"{hname}: {hval}")
            req_lines.append("\r\n")
            upstream.sendall("\r\n".join(req_lines).encode("utf-8"))

            client_sock = self.connection
            client_sock.settimeout(None)
            self.close_connection = True

            while not _stop_event.is_set():
                # Handle buffered TLS plaintext bytes if client_sock is an SSLSocket
                if isinstance(client_sock, ssl.SSLSocket) and client_sock.pending() > 0:
                    data = client_sock.recv(65536)
                    if not data:
                        break
                    upstream.sendall(data)
                    continue
                rlist, _, xlist = select.select([client_sock, upstream], [], [client_sock, upstream], 15.0)
                if xlist:
                    break
                if not rlist:
                    continue
                if client_sock in rlist:
                    data = client_sock.recv(65536)
                    if not data:
                        break
                    upstream.sendall(data)
                if upstream in rlist:
                    data = upstream.recv(65536)
                    if not data:
                        break
                    client_sock.sendall(data)
        except (OSError, ssl.SSLError, BrokenPipeError, ConnectionResetError):
            pass
        finally:
            if upstream is not None:
                try:
                    upstream.close()
                except OSError:
                    pass

    def _read_json_body(self, max_bytes: int = 16384) -> Optional[dict[str, Any]]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        if length == 0:
            return {}
        if length < 0 or length > max_bytes:
            return None
        try:
            parsed = json.loads(self.rfile.read(length).decode("utf-8"))
            return parsed if isinstance(parsed, dict) else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None

    def _check_admin_pin(self, store: dict[str, Any], payload: dict[str, Any]) -> bool:
        pin = store["settings"].get("admin_pin", "")
        if not pin:
            return True
        supplied = str(payload.get("admin_pin") or self.headers.get("X-Admin-Pin") or "").strip()
        return hmac.compare_digest(supplied, pin)

    def _serve_video_file(self, path: Path, as_download: bool = False) -> None:
        if not path.is_file():
            self._send_json({"error": "File rekaman tidak ditemukan"}, 404)
            return
        file_size = path.stat().st_size
        range_header = self.headers.get("Range")
        disposition = f'attachment; filename="{path.name}"' if as_download else f'inline; filename="{path.name}"'

        if range_header and not as_download:
            parsed = parse_range_header(range_header, file_size)
            if parsed is None:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self._send_common_headers()
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start, end = parsed
            length = end - start + 1
            self.send_response(HTTPStatus.PARTIAL_CONTENT)
            self._send_common_headers()
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
            self.send_header("Content-Length", str(length))
            self.send_header("Content-Disposition", disposition)
            self.send_header("Cache-Control", "private, max-age=300")
            self.end_headers()
        else:
            start, length = 0, file_size
            self.send_response(HTTPStatus.OK)
            self._send_common_headers()
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            self.send_header("Content-Disposition", disposition)
            self.send_header("Cache-Control", "private, max-age=300")
            self.end_headers()

        remaining = length
        try:
            with path.open("rb") as fh:
                fh.seek(start)
                while remaining > 0:
                    data = fh.read(min(262144, remaining))
                    if not data:
                        break
                    self.wfile.write(data)
                    remaining -= len(data)
        except (BrokenPipeError, ConnectionResetError, socket.timeout, TimeoutError):
            pass

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        raw_path = parsed.path
        qs = parse_qs(parsed.query)

        if ".." in raw_path or ".." in unquote(raw_path):
            self._send_json({"error": "Permintaan tidak valid"}, 400)
            return

        if raw_path in ("/", "/index.html"):
            index_file = STATIC_DIR / "index.html"
            if not index_file.is_file():
                self._send_json({"error": "UI tidak ditemukan"}, 500)
                return
            self._send_bytes(index_file.read_bytes(), "text/html; charset=utf-8", cache_control="no-cache")
            return

        if raw_path in ("/favicon.ico", "/icon.svg"):
            svg = (
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">'
                '<rect width="128" height="128" rx="28" fill="#0f172a"/>'
                '<rect x="10" y="10" width="108" height="108" rx="22" fill="none" stroke="#10b981" stroke-width="5"/>'
                '<path d="M46 34h36l8 12h14a8 8 0 0 1 8 8v38a8 8 0 0 1-8 8H24a8 8 0 0 1-8-8V54a8 8 0 0 1 8-8h14z" fill="#1e293b" stroke="#38bdf8" stroke-width="5" stroke-linejoin="round"/>'
                '<circle cx="64" cy="70" r="18" fill="#0b0f14" stroke="#38bdf8" stroke-width="5"/>'
                '<circle cx="64" cy="70" r="7" fill="#10b981"/>'
                '<circle cx="96" cy="56" r="5" fill="#10b981"/>'
                '</svg>'
            ).encode("utf-8")
            self._send_bytes(svg, "image/svg+xml", cache_control="public, max-age=86400")
            return

        if raw_path == "/manifest.json":
            manifest = {
                "name": "RumahCam — Multi-Camera CCTV VMS",
                "short_name": "RumahCam",
                "start_url": "/",
                "display": "standalone",
                "background_color": "#0a0e13",
                "theme_color": "#0a0e13",
                "icons": [
                    {
                        "src": "/icon.svg",
                        "sizes": "any",
                        "type": "image/svg+xml",
                        "purpose": "any maskable",
                    }
                ],
            }
            self._send_bytes(json.dumps(manifest).encode("utf-8"), "application/manifest+json; charset=utf-8", cache_control="public, max-age=3600")
            return

        if raw_path == "/healthz":
            self._send_json({"ok": True})
            return

        if raw_path == "/api/ws" and (self.headers.get("Upgrade") or "").lower() == "websocket":
            self._proxy_go2rtc_websocket(qs)
            return

        m_talk_ws = re.fullmatch(r"/api/cameras/([a-z0-9_-]+)/talk/ws", raw_path)
        if m_talk_ws and (self.headers.get("Upgrade") or "").lower() == "websocket":
            self._handle_v380_talk_ws(m_talk_ws.group(1))
            return

        if raw_path == "/api/status":
            store = load_store(CONFIG_DIR)
            g2r_ok = tcp_probe("go2rtc", 1984, timeout=0.6)
            cams_status = [get_camera_runtime_status(store, c, g2r_ok) for c in store.get("cameras", [])]
            inv = list_recordings(RECORDINGS_DIR)
            with _discovery_lock:
                disc_copy = list(_discovered_cameras)
            first = cams_status[0] if cams_status else {}
            self._send_json({
                "app_name": "RumahCam",
                "cameras": cams_status,
                "discovered": disc_copy,
                "active_cameras": sum(1 for c in cams_status if c["stream_live"]),
                "total_cameras": len(cams_status),
                "has_admin_pin": bool(store["settings"].get("admin_pin")),
                "telegram_configured": bool(TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID),
                "telegram_notify": bool(store["settings"].get("telegram_notify", True)),
                "lan_subnet": store["settings"].get("lan_subnet", DEFAULT_SUBNET),
                "go2rtc_port": GO2RTC_API_PORT,
                "https_port": HTTPS_PORT,
                "disk_used_gb": round(inv["total_bytes"] / (1024 ** 3), 2),
                "disk_max_gb": MAX_GB,
                "retention_days": RETENTION_DAYS,
                "segment_minutes": round(SEGMENT_SECONDS / 60),
                "total_clips": inv["total_clips"],
                "server_time": datetime.now().strftime("%d %b %Y · %H:%M:%S WITA"),
                "lan_url": f"http://{LAN_IP}:{PORT}",
                "lan_https_url": f"https://{LAN_IP}:{HTTPS_PORT}" if HTTPS_PORT > 0 else "",
                "tailscale_url": f"http://{TAILSCALE_IP}:{PORT}" if TAILSCALE_IP else "",
                "tailscale_https_url": f"https://{TAILSCALE_IP}:{HTTPS_PORT}" if (TAILSCALE_IP and HTTPS_PORT > 0) else "",
                # Legacy top-level aliases for cam1
                "camera_name": first.get("name", DEFAULT_CAMERA_NAME),
                "camera_ip": first.get("ip", ""),
                "stream_live": any(c["stream_live"] for c in cams_status),
                "recording_active": any(c["recording_active"] for c in cams_status),
                "realtime_ready": g2r_ok,
            })
            return

        if raw_path == "/api/cameras":
            store = load_store(CONFIG_DIR)
            with _discovery_lock:
                disc_copy = list(_discovered_cameras)
            self._send_json({
                "cameras": [sanitize_camera_public(c) for c in store.get("cameras", [])],
                "discovered": disc_copy,
            })
            return

        if raw_path == "/api/settings":
            store = load_store(CONFIG_DIR)
            s = store["settings"]
            self._send_json({
                "has_admin_pin": bool(s.get("admin_pin")),
                "telegram_configured": bool(TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID),
                "telegram_notify": bool(s.get("telegram_notify", True)),
                "lan_subnet": s.get("lan_subnet", DEFAULT_SUBNET),
                "lan_url": f"http://{LAN_IP}:{PORT}",
                "tailscale_url": f"http://{TAILSCALE_IP}:{PORT}" if TAILSCALE_IP else "",
            })
            return

        if raw_path == "/api/recordings":
            cam_filter = (qs.get("camera_id") or [""])[0].strip()
            if cam_filter and not CAM_ID_RE.fullmatch(cam_filter):
                self._send_json({"error": "camera_id tidak valid"}, 400)
                return
            inv = list_recordings(RECORDINGS_DIR, camera_id=cam_filter or None)
            self._send_json({
                "camera_id": cam_filter or "all",
                "dates": inv["dates"],
                "total_clips": inv["total_clips"],
                "disk_used_gb": round(inv["total_bytes"] / (1024 ** 3), 2),
                "disk_max_gb": MAX_GB,
                "retention_days": RETENTION_DAYS,
            })
            return

        if raw_path.startswith("/hls/"):
            rest = raw_path[len("/hls/"):]
            parts = rest.split("/")
            if len(parts) == 2 and CAM_ID_RE.fullmatch(parts[0]) and validate_hls_filename(parts[1]):
                target = safe_resolve_child(HLS_DIR, parts[0], parts[1])
            elif len(parts) == 1 and validate_hls_filename(parts[0]):
                target = safe_resolve_child(HLS_DIR, "cam1", parts[0])
            else:
                self._send_json({"error": "File stream tidak valid"}, 400)
                return
            if not target or not target.is_file():
                self._send_json({"error": "Siaran belum tersedia"}, 404)
                return
            ctype = "application/vnd.apple.mpegurl" if target.name.endswith(".m3u8") else "video/mp2t"
            self._send_bytes(target.read_bytes(), ctype, cache_control="no-store")
            return

        if raw_path.startswith("/api/recordings/play/") or raw_path.startswith("/api/recordings/download/"):
            is_download = raw_path.startswith("/api/recordings/download/")
            prefix = "/api/recordings/download/" if is_download else "/api/recordings/play/"
            parts = raw_path[len(prefix):].split("/")
            if len(parts) == 3:
                cid, date_s, fname = parts
            elif len(parts) == 2:
                cid, date_s, fname = "cam1", parts[0], parts[1]
            else:
                self._send_json({"error": "Parameter rekaman tidak valid"}, 400)
                return
            target = resolve_recording_file(RECORDINGS_DIR, cid, date_s, fname)
            if not target:
                self._send_json({"error": "File rekaman tidak ditemukan"}, 404)
                return
            self._serve_video_file(target, as_download=is_download)
            return

        # Per-camera snapshot: /api/cameras/<id>/snapshot
        m_snap = re.fullmatch(r"/api/cameras/([a-z0-9_-]+)/snapshot", raw_path)
        if m_snap:
            store = load_store(CONFIG_DIR)
            code, body, ctype = proxy_camera_decoder_request(store, m_snap.group(1), "/snapshot", method="GET", timeout=6.0)
            self._send_bytes(body, ctype, status=code)
            return

        self._send_json({"error": "Endpoint tidak ditemukan"}, 404)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        raw_path = parsed.path

        if raw_path == "/api/discover":
            found = run_discovery_now(notify_new=False)
            self._send_json({"ok": True, "discovered": found, "count": len(found)})
            return

        if raw_path == "/api/cameras":
            payload = self._read_json_body()
            if payload is None:
                self._send_json({"ok": False, "error": "Body JSON tidak valid"}, 400)
                return
            store = load_store(CONFIG_DIR)
            if not self._check_admin_pin(store, payload):
                self._send_json({"ok": False, "error": "PIN Admin salah"}, 403)
                return
            ok, msg, cam = add_camera(payload, CONFIG_DIR)
            self._send_json({"ok": ok, "message": msg, "camera": cam}, 200 if ok else 400)
            return

        if raw_path == "/api/settings":
            payload = self._read_json_body()
            if payload is None:
                self._send_json({"ok": False, "error": "Body JSON tidak valid"}, 400)
                return
            store = load_store(CONFIG_DIR)
            if not self._check_admin_pin(store, payload):
                self._send_json({"ok": False, "error": "PIN Admin salah"}, 403)
                return
            ok, msg = update_global_settings(payload, CONFIG_DIR)
            self._send_json({"ok": ok, "message": msg}, 200 if ok else 400)
            return

        if raw_path == "/api/telegram/test":
            payload = self._read_json_body() or {}
            store = load_store(CONFIG_DIR)
            if not self._check_admin_pin(store, payload):
                self._send_json({"ok": False, "error": "PIN Admin salah"}, 403)
                return
            inv = list_recordings(RECORDINGS_DIR)
            total_gb = inv["total_bytes"] / (1024 ** 3)
            text = (
                f"🎥 <b>RumahCam — Tes Notifikasi Telegram</b>\n\n"
                f"✅ Notifikasi rekaman baru &amp; kamera baru aktif (teks saja, tanpa kirim video).\n"
                f"📷 Kamera terdaftar: <b>{len(store['cameras'])}</b>\n"
                f"📦 Arsip saat ini: <b>{inv['total_clips']} klip ({total_gb:.2f} / {MAX_GB:.0f} GB)</b>\n\n"
                f"🏠 Wi-Fi Rumah: http://{LAN_IP}:{PORT}\n"
                + (f"🌐 Remote Tailscale: http://{TAILSCALE_IP}:{PORT}" if TAILSCALE_IP else "")
            )
            ok, info = send_telegram_message(text)
            self._send_json({"ok": ok, "message": info}, 200 if ok else 503)
            return

        # ONVIF Device Password Change (for RTSP/ONVIF IP cameras): /api/cameras/<id>/onvif/password
        m_onvif_pw = re.fullmatch(r"/api/cameras/([a-z0-9_-]+)/onvif/password", raw_path)
        if m_onvif_pw:
            payload = self._read_json_body()
            if payload is None:
                self._send_json({"ok": False, "error": "Body JSON tidak valid"}, 400)
                return
            store = load_store(CONFIG_DIR)
            if not self._check_admin_pin(store, payload):
                self._send_json({"ok": False, "error": "PIN Admin salah"}, 403)
                return
            try:
                oport = int(payload.get("onvif_port", 80))
            except (TypeError, ValueError):
                self._send_json({"ok": False, "error": "Port ONVIF tidak valid"}, 400)
                return
            ok, msg = change_onvif_camera_password(
                m_onvif_pw.group(1),
                oport,
                str(payload.get("username", "admin")),
                str(payload.get("new_password", "")),
                CONFIG_DIR,
            )
            self._send_json({"ok": ok, "message": msg}, 200 if ok else 400)
            return

        # V380 Two-Way Audio Talkback Test Chime: /api/cameras/<id>/talk/test
        m_talk_test = re.fullmatch(r"/api/cameras/([a-z0-9_-]+)/talk/test", raw_path)
        if m_talk_test:
            cid = m_talk_test.group(1)
            store = load_store(CONFIG_DIR)
            cam = next((c for c in store.get("cameras", []) if c["id"] == cid), None)
            if not cam:
                self._send_json({"ok": False, "error": "Kamera tidak ditemukan"}, 404)
                return
            if cam.get("type") != "v380":
                self._send_json({"ok": False, "error": "Tes nada V380 khusus kamera tipe V380"}, 400)
                return
            if not (cam.get("ip") and cam.get("device_id") and cam.get("password")):
                self._send_json({"ok": False, "error": "Kredensial kamera V380 belum lengkap"}, 400)
                return
            try:
                pcm = v380_talk.generate_test_chime_pcm()
                ok, msg = v380_talk.send_pcm_to_v380(
                    cam["ip"],
                    int(cam.get("port", 8800)),
                    int(cam["device_id"]),
                    str(cam.get("username", "admin")),
                    str(cam["password"]),
                    pcm,
                    cam_id=cid,
                )
                self._send_json({"ok": ok, "message": msg}, 200 if ok else 502)
            except Exception as exc:
                self._send_json({"ok": False, "error": f"Gagal tes speaker V380: {exc}"}, 500)
            return

        # V380 Two-Way Audio Talkback Upload: /api/cameras/<id>/talk
        m_talk = re.fullmatch(r"/api/cameras/([a-z0-9_-]+)/talk", raw_path)
        if m_talk:
            cid = m_talk.group(1)
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            if length <= 0 or length > 4 * 1024 * 1024:
                self._send_json({"ok": False, "error": "Ukuran audio tidak valid (maks 4 MB)"}, 400)
                return
            audio_raw = self.rfile.read(length)
            store = load_store(CONFIG_DIR)
            cam = next((c for c in store.get("cameras", []) if c["id"] == cid), None)
            if not cam:
                self._send_json({"ok": False, "error": "Kamera tidak ditemukan"}, 404)
                return
            if cam.get("type") != "v380":
                self._send_json({"ok": False, "error": "Endpoint ini khusus talkback kamera V380 (RTSP/ONVIF gunakan WebRTC)"}, 400)
                return
            if not (cam.get("ip") and cam.get("device_id") and cam.get("password")):
                self._send_json({"ok": False, "error": "Kredensial kamera V380 belum lengkap"}, 400)
                return
            try:
                pcm = v380_talk.transcode_to_pcm_8k(audio_raw, max_seconds=30)
                ok, msg = v380_talk.send_pcm_to_v380(
                    cam["ip"],
                    int(cam.get("port", 8800)),
                    int(cam["device_id"]),
                    str(cam.get("username", "admin")),
                    str(cam["password"]),
                    pcm,
                    cam_id=cid,
                )
                self._send_json({"ok": ok, "message": msg}, 200 if ok else 502)
            except Exception as exc:
                self._send_json({"ok": False, "error": f"Gagal memproses audio: {exc}"}, 400)
            return

        # Per-camera controls: /api/cameras/<id>/<kind>/<action>
        m_ctrl = re.fullmatch(r"/api/cameras/([a-z0-9_-]+)/(ptz|light|image|siren)/([a-z]+)", raw_path)
        if m_ctrl:
            cid, kind, action = m_ctrl.groups()
            allow_map = {"ptz": ALLOWED_PTZ, "light": ALLOWED_LIGHT, "image": ALLOWED_IMAGE, "siren": ALLOWED_SIREN}
            if action not in allow_map[kind]:
                self._send_json({"ok": False, "error": f"Aksi {kind} tidak valid"}, 400)
                return
            store = load_store(CONFIG_DIR)
            subpath = f"/api/{kind}/{action}" + ("?seconds=10" if kind == "siren" and action == "on" else "")
            code, body, ctype = proxy_camera_decoder_request(store, cid, subpath, method="POST", timeout=4.0)
            self._send_bytes(body, ctype, status=code)
            return

        self._send_json({"error": "Endpoint POST tidak ditemukan"}, 404)

    def do_PUT(self) -> None:
        parsed = urlparse(self.path)
        m_cam = re.fullmatch(r"/api/cameras/([a-z0-9_-]+)", parsed.path)
        if not m_cam:
            self._send_json({"ok": False, "error": "Endpoint PUT tidak ditemukan"}, 404)
            return
        payload = self._read_json_body()
        if payload is None:
            self._send_json({"ok": False, "error": "Body JSON tidak valid"}, 400)
            return
        store = load_store(CONFIG_DIR)
        if not self._check_admin_pin(store, payload):
            self._send_json({"ok": False, "error": "PIN Admin salah"}, 403)
            return
        ok, msg, cam = update_camera(m_cam.group(1), payload, CONFIG_DIR)
        self._send_json({"ok": ok, "message": msg, "camera": cam}, 200 if ok else 400)

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        m_cam = re.fullmatch(r"/api/cameras/([a-z0-9_-]+)", parsed.path)
        if not m_cam:
            self._send_json({"ok": False, "error": "Endpoint DELETE tidak ditemukan"}, 404)
            return
        payload = self._read_json_body() or {}
        store = load_store(CONFIG_DIR)
        if not self._check_admin_pin(store, payload):
            self._send_json({"ok": False, "error": "PIN Admin salah"}, 403)
            return
        ok, msg = delete_camera(m_cam.group(1), CONFIG_DIR)
        self._send_json({"ok": ok, "message": msg}, 200 if ok else 404)


class TLSThreadingHTTPServer(ThreadingHTTPServer):
    """
    ThreadingHTTPServer that performs TLS handshake inside each per-client worker
    thread (with an 8s handshake timeout) so a stalled/half-open browser pre-connect
    or cancelled self-signed cert dialog can NEVER deadlock the accept() loop.
    """

    def __init__(self, server_address: Tuple[str, int], RequestHandlerClass: Any, ssl_context: ssl.SSLContext) -> None:
        self.ssl_context = ssl_context
        super().__init__(server_address, RequestHandlerClass)

    def process_request_thread(self, request: socket.socket, client_address: Any) -> None:
        tls_sock: Optional[ssl.SSLSocket] = None
        try:
            request.settimeout(8.0)
            tls_sock = self.ssl_context.wrap_socket(request, server_side=True, do_handshake_on_connect=False)
            tls_sock.settimeout(8.0)
            tls_sock.do_handshake()
            super().process_request_thread(tls_sock, client_address)
        except (ssl.SSLError, OSError, TimeoutError):
            target = tls_sock if tls_sock is not None else request
            try:
                self.shutdown_request(target)
            except OSError:
                pass


def ensure_tls_cert(config_dir: Path) -> Optional[Tuple[Path, Path]]:
    """Generate a persistent self-signed SAN TLS cert for LAN + Tailscale HTTPS microphone access."""
    cert_path = config_dir / "tls.crt"
    key_path = config_dir / "tls.key"
    if cert_path.is_file() and key_path.is_file():
        return cert_path, key_path
    san_items = ["DNS:localhost", "IP:127.0.0.1"]
    for ip_str in (LAN_IP, TAILSCALE_IP):
        if ip_str:
            try:
                ipaddress.ip_address(ip_str)
                entry = f"IP:{ip_str}"
                if entry not in san_items:
                    san_items.append(entry)
            except ValueError:
                pass
    for dns_name in (d.strip() for d in HTTPS_EXTRA_DNS.split(",") if d.strip()):
        if re.fullmatch(r"[A-Za-z0-9.-]{1,128}", dns_name):
            entry = f"DNS:{dns_name}"
            if entry not in san_items:
                san_items.append(entry)
    san = ",".join(san_items)
    try:
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(key_path),
                "-out", str(cert_path),
                "-days", "3650",
                "-subj", "/CN=RumahCam Local HTTPS",
                "-addext", f"subjectAltName={san}",
            ],
            capture_output=True,
            check=True,
            timeout=20,
        )
        os.chmod(key_path, 0o600)
        log(f"Generated self-signed HTTPS cert ({san}) at {cert_path}")
        return cert_path, key_path
    except Exception as exc:
        log(f"Failed to generate TLS cert: {exc}")
        return None


def main() -> None:
    RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    HLS_DIR.mkdir(parents=True, exist_ok=True)

    store = load_store(CONFIG_DIR)
    for cam in store.get("cameras", []):
        ensure_date_dirs(RECORDINGS_DIR / cam["id"])

    def handle_signal(signum: int, _frame: Any) -> None:
        log(f"Received signal {signum}, shutting down cleanly...")
        _stop_event.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    threading.Thread(target=housekeeping_loop, name="housekeeping", daemon=True).start()
    threading.Thread(target=clip_finalizer_loop, name="clip-finalizer", daemon=True).start()
    threading.Thread(target=multi_recorder_manager_loop, name="recorder-mgr", daemon=True).start()
    threading.Thread(target=discovery_loop, name="lan-discovery", daemon=True).start()

    server = ThreadingHTTPServer(("0.0.0.0", PORT), PortalHandler)
    server.daemon_threads = True
    log(f"RumahCam VMS listening on 0.0.0.0:{PORT} ({len(store['cameras'])} camera(s), LAN=http://{LAN_IP}:{PORT})")

    https_server: Optional[ThreadingHTTPServer] = None
    if HTTPS_PORT > 0:
        tls_files = ensure_tls_cert(CONFIG_DIR)
        if tls_files:
            cert_path, key_path = tls_files
            try:
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
                https_server = TLSThreadingHTTPServer(("0.0.0.0", HTTPS_PORT), PortalHandler, ctx)
                https_server.daemon_threads = True
                threading.Thread(target=https_server.serve_forever, name="https-server", daemon=True).start()
                log(f"RumahCam HTTPS listening on 0.0.0.0:{HTTPS_PORT} (LAN=https://{LAN_IP}:{HTTPS_PORT})")
            except Exception as exc:
                log(f"Failed to start HTTPS server on :{HTTPS_PORT}: {exc}")
                https_server = None

    def shutdown_watcher() -> None:
        _stop_event.wait()
        server.shutdown()
        if https_server is not None:
            https_server.shutdown()

    threading.Thread(target=shutdown_watcher, name="shutdown-watcher", daemon=True).start()

    try:
        server.serve_forever()
    finally:
        server.server_close()
        if https_server is not None:
            https_server.server_close()
        log("RumahCam stopped.")


if __name__ == "__main__":
    main()
