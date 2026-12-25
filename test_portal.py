#!/usr/bin/env python3
"""Unit tests for RumahCam Multi-Camera VMS backend & security controls."""

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "portal"))
import server  # noqa: E402


class TestRumahCamVMS(unittest.TestCase):
    def test_validate_recording_parts(self):
        self.assertTrue(server.validate_recording_parts("2026-12-19", "cam1_18-30-00.mp4"))
        self.assertFalse(server.validate_recording_parts("../etc", "passwd"))
        self.assertFalse(server.validate_recording_parts("2026-12-19", "../secret.mp4"))
        self.assertFalse(server.validate_recording_parts("2026-12-19", "shell.php"))

    def test_validate_hls_filename(self):
        self.assertTrue(server.validate_hls_filename("live.m3u8"))
        self.assertTrue(server.validate_hls_filename("seg_00042.ts"))
        self.assertFalse(server.validate_hls_filename("../etc/passwd"))
        self.assertFalse(server.validate_hls_filename("foo/live.m3u8"))

    def test_safe_resolve_child_blocks_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            valid = base / "cam1" / "2026-12-19"
            valid.mkdir(parents=True)
            f = valid / "cam1_10-00-00.mp4"
            f.write_bytes(b"0" * 2048)
            self.assertEqual(server.safe_resolve_child(base, "cam1", "2026-12-19", "cam1_10-00-00.mp4"), f.resolve())
            self.assertIsNone(server.safe_resolve_child(base, "..", "etc", "passwd"))

    def test_parse_range_header(self):
        self.assertEqual(server.parse_range_header("bytes=0-99", 1000), (0, 99))
        self.assertEqual(server.parse_range_header("bytes=500-", 1000), (500, 999))
        self.assertEqual(server.parse_range_header("bytes=-200", 1000), (800, 999))
        self.assertIsNone(server.parse_range_header("bytes=1000-1100", 1000))
        self.assertIsNone(server.parse_range_header("bytes=500-400", 1000))

    def test_legacy_migration_and_multi_camera_crud(self):
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp)
            (cdir / "camera.cfg").write_text(
                "camera_name=Kamera Teras\nip=192.168.1.50\nport=8800\ndevice_id=12345678\nusername=12345678\npassword=secret123\nadmin_pin=4321\ntelegram_notify=true\n",
                encoding="utf-8",
            )
            store = server.load_store(cdir)
            self.assertEqual(len(store["cameras"]), 1)
            self.assertEqual(store["cameras"][0]["id"], "cam1")
            self.assertEqual(store["cameras"][0]["name"], "Kamera Teras")
            self.assertEqual(store["settings"]["admin_pin"], "4321")
            self.assertTrue((cdir / "v380_workers.tsv").is_file())

            # Add second RTSP camera
            ok, _, cam2 = server.add_camera({
                "name": "Garasi RTSP",
                "type": "rtsp",
                "rtsp_url": "rtsp://admin:pass@192.168.1.60:554/stream1",
            }, config_dir=cdir)
            self.assertTrue(ok)
            self.assertEqual(cam2["id"], "cam2")
            self.assertNotIn("password", cam2)

            # Reject bad V380 payload (empty password & bad IP)
            ok_bad, _, _ = server.add_camera({"type": "v380", "ip": "999.1.1.1", "device_id": "12345678", "password": "abc"}, config_dir=cdir)
            self.assertFalse(ok_bad)
            ok_empty_pw, _, _ = server.add_camera({"type": "v380", "ip": "192.168.1.70", "device_id": "12345678", "password": ""}, config_dir=cdir)
            self.assertFalse(ok_empty_pw)

            # Update cam1 keeping existing password when blank
            ok_upd, _, upd = server.update_camera("cam1", {"name": "Teras Depan", "password": ""}, config_dir=cdir)
            self.assertTrue(ok_upd)
            self.assertEqual(upd["name"], "Teras Depan")
            self.assertEqual(server.load_store(cdir)["cameras"][0]["password"], "secret123")

            # Delete cam2
            ok_del, _ = server.delete_camera("cam2", config_dir=cdir)
            self.assertTrue(ok_del)
            self.assertEqual(len(server.load_store(cdir)["cameras"]), 1)

    def test_multi_camera_recordings_and_legacy_compat(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Legacy root folder (cam1)
            (root / "2026-12-18").mkdir()
            (root / "2026-12-18" / "cam1_08-00-00.mp4").write_bytes(b"a" * 4096)
            # New per-camera folders
            (root / "cam1" / "2026-12-19").mkdir(parents=True)
            (root / "cam1" / "2026-12-19" / "cam1_09-15-00.mp4").write_bytes(b"b" * 4096)
            (root / "cam2" / "2026-12-19").mkdir(parents=True)
            (root / "cam2" / "2026-12-19" / "cam2_10-30-00.mp4").write_bytes(b"c" * 4096)

            res_cam1 = server.list_recordings(root, camera_id="cam1", now_ts=datetime.now().timestamp() + 100)
            self.assertEqual(res_cam1["total_clips"], 2)
            res_cam2 = server.list_recordings(root, camera_id="cam2", now_ts=datetime.now().timestamp() + 100)
            self.assertEqual(res_cam2["total_clips"], 1)
            res_all = server.list_recordings(root, camera_id=None, now_ts=datetime.now().timestamp() + 100)
            self.assertEqual(res_all["total_clips"], 3)

            # Resolve both new & legacy paths
            self.assertIsNotNone(server.resolve_recording_file(root, "cam1", "2026-12-18", "cam1_08-00-00.mp4"))
            self.assertIsNotNone(server.resolve_recording_file(root, "cam2", "2026-12-19", "cam2_10-30-00.mp4"))

            # Verify active recording state keeps newest clip marked recording=True between keyframe flushes
            with server._state_lock:
                server._recorder_state["cam1"] = {"active": True, "last_error": ""}
            try:
                inv_active = server.list_recordings(root, camera_id="cam1", now_ts=datetime.now().timestamp() + 70)
                c1_clips = inv_active["dates"][0]["clips"]
                self.assertTrue(c1_clips[0]["recording"])
                self.assertEqual(c1_clips[0]["status"], "recording")
                # Older clip on previous date must remain saved
                old_clips = inv_active["dates"][1]["clips"]
                self.assertFalse(old_clips[0]["recording"])
                self.assertEqual(old_clips[0]["status"], "saved")
            finally:
                with server._state_lock:
                    server._recorder_state.pop("cam1", None)

    def test_retention_cleanup_across_cameras(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now = datetime(2026, 12, 19, 12, 0, 0)
            old_dir = root / "cam1" / "2026-12-05"
            keep_dir = root / "cam2" / "2026-12-18"
            old_dir.mkdir(parents=True)
            keep_dir.mkdir(parents=True)

            (old_dir / "cam1_01-00-00.mp4").write_bytes(b"x" * 4096)
            f1 = keep_dir / "cam2_01-00-00.mp4"
            f2 = keep_dir / "cam2_02-00-00.mp4"
            f1.write_bytes(b"y" * (2 * 1024 * 1024))
            f2.write_bytes(b"z" * (2 * 1024 * 1024))
            old_mtime = (now - timedelta(hours=2)).timestamp()
            os.utime(f1, (old_mtime, old_mtime))
            os.utime(f2, (old_mtime, old_mtime))

            result = server.run_retention_cleanup(root, retention_days=7, max_gb=0.003, now=now)
            self.assertFalse(old_dir.exists())
            self.assertFalse(f1.exists())
            self.assertTrue(f2.exists())
            self.assertEqual(result["removed_files"], 2)

    def test_onvif_soap_and_password_validation(self):
        xml = server.build_onvif_set_user_soap("admin", "old<pass>", "admin", "new&pass")
        self.assertIn("<tds:SetUser>", xml)
        self.assertIn("PasswordDigest", xml)
        self.assertIn("new&amp;pass", xml)
        self.assertNotIn("old<pass>", xml)

        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp)
            server.add_camera({
                "name": "V380 Cam",
                "type": "v380",
                "ip": "192.168.1.50",
                "device_id": "12345678",
                "password": "secret",
            }, config_dir=cdir)
            # Must reject ONVIF password change on V380 camera
            ok_v380, _ = server.change_onvif_camera_password("cam1", 80, "admin", "newpass123", config_dir=cdir)
            self.assertFalse(ok_v380)
            # Must reject invalid port / short password
            ok_port, _ = server.change_onvif_camera_password("cam1", 99999, "admin", "newpass123", config_dir=cdir)
            self.assertFalse(ok_port)
            ok_short, _ = server.change_onvif_camera_password("cam1", 80, "admin", "12", config_dir=cdir)
            self.assertFalse(ok_short)

    def test_v380_ima_adpcm_and_tls_cert(self):
        import struct
        import v380_talk

        enc = v380_talk.ImaAdpcmEncoder()
        # Full 505-sample (1010-byte) block -> exact 256-byte IMA-ADPCM block
        pcm = struct.pack("<505h", *[int(12000 * ((i % 16) - 8) / 8) for i in range(505)])
        blk = enc.encode_block(pcm)
        self.assertEqual(len(blk), 256)
        self.assertEqual(blk[3], 0)
        # Short trailing block must pad cleanly to 256 bytes
        short_blk = enc.encode_block(b"\x00\x00" * 10)
        self.assertEqual(len(short_blk), 256)

        # NIST AES-128-ECB test vector via libcrypto/openssl
        key = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
        pt = bytes.fromhex("6bc1bee22e409f96e93d7e117393172a")
        ct = v380_talk._aes_ecb_nopad(key, pt)
        self.assertEqual(ct.hex(), "3ad77bb40d7a3660a89ecaf32466ef97")

        # Per-camera TalkbackMixer + FFmpeg two-way recording command
        mixer = v380_talk.CameraTalkbackMixer("testcam")
        try:
            self.assertGreater(mixer.port, 0)
            mixer.push_pcm(b"\x10\x20" * 160)
            cmd = server.build_ffmpeg_command("testcam", "rtsp://go2rtc:8556/testcam", True, mix_port=mixer.port)
            joined = " ".join(cmd)
            self.assertIn(f"tcp://127.0.0.1:{mixer.port}", joined)
            self.assertIn("amix=inputs=2:duration=first:dropout_transition=0:normalize=0,asplit=2[a_hls][a_rec]", joined)
        finally:
            mixer.close()

        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp)
            tls = server.ensure_tls_cert(cdir)
            self.assertIsNotNone(tls)
            crt, key = tls
            self.assertTrue(crt.is_file() and key.is_file())
            self.assertEqual(key.stat().st_mode & 0o777, 0o600)

            # Verify stalled non-TLS TCP pre-connect NEVER blocks subsequent HTTPS requests
            import socket, ssl, threading, urllib.request
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(certfile=str(crt), keyfile=str(key))
            srv = server.TLSThreadingHTTPServer(("127.0.0.1", 0), server.PortalHandler, ctx)
            srv.daemon_threads = True
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            stalled = socket.create_connection(("127.0.0.1", port), timeout=2.0)
            try:
                # Hold stalled TCP socket open without sending TLS ClientHello, then do real HTTPS GET
                client_ctx = ssl._create_unverified_context()
                with urllib.request.urlopen(f"https://127.0.0.1:{port}/healthz", context=client_ctx, timeout=3.0) as resp:
                    self.assertEqual(resp.status, 200)
            finally:
                stalled.close()
                srv.shutdown()
                srv.server_close()

    def test_clip_alert_anti_spam_guard(self):
        # Micro-clip (<1 MB) due to brief camera WiFi drop is suppressed
        ok, reason = server.should_send_clip_alert(220_000, now_ts=1000.0, last_alert_ts=0.0)
        self.assertFalse(ok)
        self.assertEqual(reason, "micro_clip")

        # Normal clip (>=1 MB) with no prior alert is allowed
        ok, reason = server.should_send_clip_alert(2_500_000, now_ts=1000.0, last_alert_ts=0.0)
        self.assertTrue(ok)
        self.assertEqual(reason, "ok")

        # Normal clip within 60s cooldown is suppressed
        ok, reason = server.should_send_clip_alert(2_500_000, now_ts=1040.0, last_alert_ts=1000.0)
        self.assertFalse(ok)
        self.assertEqual(reason, "cooldown")

        # Normal clip after cooldown (>=60s) is allowed
        ok, reason = server.should_send_clip_alert(2_500_000, now_ts=1065.0, last_alert_ts=1000.0)
        self.assertTrue(ok)
        self.assertEqual(reason, "ok")


if __name__ == "__main__":
    unittest.main(verbosity=2)
