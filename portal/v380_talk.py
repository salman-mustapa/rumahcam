#!/usr/bin/env python3
"""
V380 Two-Way Audio (Talkback / Intercom) sender for RumahCam.

Supports both legacy V380 (version <= 30, plaintext IMA-ADPCM) and
modern encrypted V380 cameras (version > 30, e.g. v31/v32 with AES-128-ECB).

Pure Python 3 stdlib + system `ffmpeg` and `openssl` (zero pip dependencies).
"""

import random
import socket
import string
import struct
import subprocess
import threading
import time
from typing import Tuple

MAGIC_1 = 0x618123462C14795C
MAGIC_2 = 0x82800DF0
V380_PASS_KEY = b"macrovideo+*#!^@"
AUDIO_HEADER_PREFIX = bytes.fromhex("b40000000100160000000000000001")
SAMPLES_PER_BLOCK = 505  # 1 initial PCM sample + 252 * 2 IMA nibbles = 256 bytes
BYTES_PER_PCM_BLOCK = SAMPLES_PER_BLOCK * 2  # 1010 bytes (16-bit mono @ 8 kHz)
BLOCK_DURATION_SEC = SAMPLES_PER_BLOCK / 8000.0  # 0.063125 s

T_INDEX = [-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8]
T_STEP = [
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45,
    50, 55, 60, 66, 73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190, 209, 230,
    253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796, 876, 963,
    1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327,
    3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487,
    12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767,
]

_talk_locks_guard = threading.Lock()
_talk_locks: dict[str, threading.Lock] = {}


def _get_cam_lock(cam_key: str) -> threading.Lock:
    with _talk_locks_guard:
        if cam_key not in _talk_locks:
            _talk_locks[cam_key] = threading.Lock()
        return _talk_locks[cam_key]


class ImaAdpcmEncoder:
    """IMA-ADPCM encoder matching V380 intercom 256-byte block layout."""

    def __init__(self) -> None:
        self.pred = 0
        self.idx = 0

    def _encode_sample(self, sample: int) -> int:
        delta = sample - self.pred
        if delta >= 0:
            code = 0
        else:
            code = 8
            delta = -delta

        step = T_STEP[self.idx]
        diff = step >> 3
        if delta >= step:
            code |= 4
            delta -= step
            diff += step
        step >>= 1
        if delta >= step:
            code |= 2
            delta -= step
            diff += step
        step >>= 1
        if delta >= step:
            code |= 1
            diff += step

        if code & 8:
            self.pred -= diff
        else:
            self.pred += diff

        if self.pred > 32767:
            self.pred = 32767
        elif self.pred < -32768:
            self.pred = -32768

        self.idx += T_INDEX[code]
        if self.idx < 0:
            self.idx = 0
        elif self.idx > 88:
            self.idx = 88
        return code

    def encode_block(self, pcm_chunk: bytes) -> bytes:
        if len(pcm_chunk) < BYTES_PER_PCM_BLOCK:
            pcm_chunk = pcm_chunk.ljust(BYTES_PER_PCM_BLOCK, b"\x00")
        samples = struct.unpack("<505h", pcm_chunk[:BYTES_PER_PCM_BLOCK])
        self._encode_sample(samples[0])
        out = bytearray(256)
        struct.pack_into("<hBB", out, 0, samples[0], self.idx, 0)
        pos = 4
        for i in range(1, SAMPLES_PER_BLOCK, 2):
            n1 = self._encode_sample(samples[i])
            n2 = self._encode_sample(samples[i + 1])
            out[pos] = ((n2 & 0x0F) << 4) | (n1 & 0x0F)
            pos += 1
        return bytes(out)


def _aes_ecb_nopad(key: bytes, data: bytes) -> bytes:
    proc = subprocess.run(
        ["openssl", "enc", "-aes-128-ecb", "-nopad", "-K", key.hex()],
        input=data,
        capture_output=True,
        check=True,
        timeout=15,
    )
    return proc.stdout


def _encrypt_v380_password(password: str) -> bytes:
    chars = string.ascii_letters + string.digits
    rk = "".join(random.choice(chars) for _ in range(16)).encode("ascii")
    pb = password.encode("ascii", errors="ignore")[:48]
    pad = pb + b"\x00" * (48 - len(pb))
    pad = _aes_ecb_nopad(V380_PASS_KEY, pad)
    pad = _aes_ecb_nopad(rk, pad)
    return rk + pad


def _recv_avail(sock: socket.socket, max_bytes: int, timeout: float = 3.5) -> bytes:
    sock.settimeout(timeout)
    buf = bytearray()
    deadline = time.monotonic() + timeout
    while len(buf) < max_bytes and time.monotonic() < deadline:
        try:
            chunk = sock.recv(max_bytes - len(buf))
            if not chunk:
                break
            buf.extend(chunk)
            sock.settimeout(0.15)
        except socket.timeout:
            if buf:
                break
    return bytes(buf)


def transcode_to_pcm_8k(audio_bytes: bytes, max_seconds: int = 30) -> bytes:
    """Transcode uploaded browser audio (WebM/Opus/MP4/OGG/WAV) to 8kHz s16le mono PCM."""
    if not audio_bytes:
        raise ValueError("Data audio kosong")
    proc = subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", "pipe:0",
            "-vn", "-t", str(max_seconds),
            "-af", "highpass=f=180,lowpass=f=3600,volume=2.2,alimiter=limit=0.95",
            "-ar", "8000", "-ac", "1", "-f", "s16le", "pipe:1",
        ],
        input=audio_bytes,
        capture_output=True,
        timeout=25,
    )
    if proc.returncode != 0 or not proc.stdout:
        err = proc.stderr.decode("utf-8", "replace").strip()[:160]
        raise RuntimeError(f"FFmpeg gagal mengonversi audio: {err or 'format tidak didukung'}")
    return proc.stdout


def generate_test_chime_pcm() -> bytes:
    """Generate a pleasant 1.2s two-tone chime (660 Hz -> 880 Hz) at 8kHz s16le mono."""
    proc = subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "sine=frequency=660:duration=0.45",
            "-f", "lavfi", "-i", "sine=frequency=880:duration=0.55",
            "-filter_complex", "[0:a][1:a]concat=n=2:v=0:a=1,volume=0.85",
            "-ar", "8000", "-ac", "1", "-f", "s16le", "pipe:1",
        ],
        capture_output=True,
        check=True,
        timeout=10,
    )
    return proc.stdout


def _v380_auth_1167(ip: str, port: int, device_id: int, username: str, password: str) -> Tuple[bytes, int]:
    sock = socket.create_connection((ip, port), timeout=5.0)
    try:
        enc_pw = _encrypt_v380_password(password)
        cmd = bytearray(520)
        struct.pack_into("<IIBI", cmd, 0, 1167, 120, 31, 10)
        struct.pack_into("<I", cmd, 13, int(device_id))
        ub = username.encode("ascii", errors="ignore")[:32]
        cmd[49 : 49 + len(ub)] = ub
        cmd[81 : 81 + len(enc_pw)] = enc_pw
        sock.sendall(cmd)
        resp = _recv_avail(sock, 256, timeout=4.0)
        if len(resp) < 25:
            raise RuntimeError("Kamera V380 tidak merespons login talkback")
        rcmd, rres = struct.unpack_from("<II", resp, 0)
        if rcmd != 1168 or rres != 1001:
            raise RuntimeError(f"Autentikasi V380 ditolak (cmd={rcmd}, res={rres})")
        ver = resp[12]
        handle_bytes = resp[13:17]
        return handle_bytes, ver
    finally:
        sock.close()


def send_pcm_to_v380(
    ip: str,
    port: int,
    device_id: int,
    username: str,
    password: str,
    pcm_s16le_8k: bytes,
) -> Tuple[bool, str]:
    """Authenticate and stream 8kHz mono s16le PCM to a V380 camera speaker."""
    if not pcm_s16le_8k or len(pcm_s16le_8k) < 320:
        return False, "Rekaman suara terlalu singkat"

    lock = _get_cam_lock(f"{ip}:{port}:{device_id}")
    if not lock.acquire(timeout=15.0):
        return False, "Speaker kamera sedang dipakai, coba lagi sebentar"

    try:
        handle_bytes, ver = _v380_auth_1167(ip, port, int(device_id), username, password)

        encoder = ImaAdpcmEncoder()
        raw_blocks = [
            encoder.encode_block(pcm_s16le_8k[off : off + BYTES_PER_PCM_BLOCK])
            for off in range(0, len(pcm_s16le_8k), BYTES_PER_PCM_BLOCK)
        ]
        if not raw_blocks:
            return False, "Tidak ada blok audio untuk dikirim"

        raw_all = b"".join(raw_blocks)
        if ver > 30:
            aes_key = handle_bytes + struct.pack("<QI", MAGIC_1, MAGIC_2)
            payload_all = _aes_ecb_nopad(aes_key, raw_all)
        else:
            payload_all = raw_all

        n_blocks = len(raw_blocks)
        sock = socket.create_connection((ip, int(port)), timeout=5.0)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            hs = bytearray(85)
            struct.pack_into("<II", hs, 0, 377, int(device_id))
            hs[8:12] = handle_bytes
            sock.sendall(hs)

            resp = _recv_avail(sock, 64, timeout=3.0)
            if len(resp) < 8:
                return False, "Kamera V380 tidak merespons handshake talkback (cmd 377)"
            rcmd, rres = struct.unpack_from("<II", resp, 0)
            if rcmd != 477 or rres != 1001:
                return False, f"Handshake talkback ditolak kamera (cmd={rcmd}, res={rres})"

            t0 = time.monotonic()
            for i in range(n_blocks):
                blk = payload_all[i * 256 : (i + 1) * 256]
                pkt = AUDIO_HEADER_PREFIX + bytes([(i + 1) & 0xFF]) + blk
                sock.sendall(pkt)
                slp = (t0 + (i + 1) * BLOCK_DURATION_SEC) - time.monotonic()
                if slp > 0:
                    time.sleep(slp)
            # Let camera finish draining its last audio frame before closing TCP
            time.sleep(0.25)
        finally:
            sock.close()

        dur = round(n_blocks * BLOCK_DURATION_SEC, 1)
        return True, f"Suara terkirim ke speaker kamera ({dur} detik · V380 v{ver})"
    except Exception as exc:
        return False, f"Gagal kirim suara ke V380: {exc}"
    finally:
        lock.release()
