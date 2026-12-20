# RumahCam — Multi-Camera Realtime CCTV VMS & 24/7 Local Recorder

**RumahCam** adalah aplikasi web **NVR / VMS (Video Management System)** self-hosted dan sangat ringan berbasis Docker untuk memantau **1 hingga 64 kamera CCTV sekaligus** secara **realtime (< 0,5–1 detik)**, merekam otomatis **24/7** ke server lokal, dan menonton ulang rekaman dari Wi-Fi rumah (LAN) maupun jarak jauh via **Tailscale** — tanpa langganan cloud dan tanpa membuka port ke internet publik.

---

## Fitur Lengkap

- **Multi-Kamera Wall (1 hingga 64 Layar):**
  - Tata letak dinding CCTV: **1 · 4 (2×2) · 8 · 16 (4×4) · 36 (6×6) · 64 (8×8)** dengan paginasi.
  - **Klik 2× (Double-Click / Double-Tap)** pada kotak kamera mana pun untuk langsung masuk ke **Single View** khusus kamera tersebut lengkap dengan nama kamera, kontrol, dan arsip rekamannya.
  - Mendukung **Kamera Wi-Fi V380 (port 8800, termasuk firmware `deviceVersion=31` / `comm=20`)** sekaligus **Kamera IP Standar RTSP / ONVIF (port 554)** (Tapo, Ezviz, Hikvision, Dahua, Reolink, Bardi ONVIF, dll).
- **Siaran Langsung Realtime Tanpa Delay (Hot Keyframe Cache):**
  - Engine **go2rtc** selalu menjaga *keyframe* tetap hangat di RAM 24/7 (FFmpeg recorder ikut menarik stream dari `go2rtc` sehingga hanya 1 koneksi ke kamera & buka live di browser langsung tampil dalam **< 0,3–0,8 detik**).
  - Fallback otomatis 3 lapis: **WebRTC (< 0,5 detik) → MSE WebSocket (< 1 detik) → Low-Latency HLS**.
  - Video **tanpa re-encode (`-c:v copy`)** sehingga sangat ringan di server RAM 4–8 GB, dengan audio **Opus / AAC** mulus di Android Chrome, iOS Safari, dan desktop.
- **Zoom Digital & Pan Halus (`1.0×` – `6.0×`):**
  - Perbesar objek hingga **6×** untuk melihat detail wajah, plat nomor, atau sudut ruangan — mendukung tombol **`−` / `1.0×` / `+`**, *mouse wheel*, *click-and-drag pan*, serta **cubit layar (*pinch-to-zoom*) & geser jari** di HP (berfungsi di Live, Playback, dan Fullscreen).
- **Layar Penuh (Fullscreen) + Tombol FAB Semua Kontrol:**
  - Di tampilan normal, layar video 100% bersih tanpa tombol menutupi gambar (seluruh kontrol ada di bawah video).
  - Begitu masuk mode **Penuh + Kontrol (Fullscreen)**, tombol **FAB `Kontrol`** otomatis muncul di pojok kanan bawah dan membuka panel *glass* berisi **semua fitur lengkap**: PTZ D-Pad (**↑ ↓ ← → Stop**), **Zoom**, **Suara**, **Bicara (Mic 2-Arah)**, **Lampu (Nyala/Auto/Mati)**, **Tampilan (Auto/Warna/Malam/Balik)**, **Sirene 10d**, **Ambil Foto**, dan **Keluar Penuh**.
- **Suara 2-Arah (*Two-Way Audio*) & Sirene:**
  - **Dengar suara dari kamera:** Aktif di semua kamera (V380 & RTSP/ONVIF) baik live maupun rekaman.
  - **Bicara 2-arah (Web → Speaker Kamera):**
    - **Kamera Wi-Fi V380 (v3, v31, v32):** ✅ **Walkie-Talkie 2-Arah (Bergantian) Jernih!** Klik **Bicara** → ucapkan pesan → klik **Kirim Suara** → suara dikirim dengan filter jernih (*bandpass 180–3400 Hz*, IMA-ADPCM sinkron 27.10 dB SNR, AES-128-ECB `libcrypto` — tanpa *kresek*) tanpa memutus live video, lalu Anda langsung bisa mendengar balasan dari ruangan. Suara masuk & keluar sama-sama otomatis terekam ke arsip MP4 24/7!
    - **Kamera RTSP / ONVIF:** ✅ Didukung lewat WebRTC full-duplex backchannel (`go2rtc`).
  - **HTTPS Bawaan (`:8443`) + Proxy `wss://`:** Sertifikat TLS SAN dibuat otomatis agar browser HP/laptop mengizinkan akses mikrofon langsung tanpa setup proxy tambahan.
  - **Alarm Sirene 10 detik:** Didukung langsung untuk kamera V380 lewat tombol **Sirene 10d**.
- **Ganti Password Perangkat Kamera Langsung dari Web (ONVIF):**
  - Untuk kamera IP standar (**RTSP / ONVIF**), tersedia panel **Ganti Password Perangkat (ONVIF)** di menu **Edit Kamera** yang mengirim perintah standar ONVIF `tds:SetUser` (WS-Security `PasswordDigest`) langsung ke kamera lalu otomatis memperbarui URL RTSP yang tersimpan.
- **Auto-Discovery Kamera Baru di LAN:**
  - Otomatis memindai jaringan rumah setiap 2 menit (plus tombol **Scan Kamera**) untuk mendeteksi kamera baru di port `8800` / `554` dan langsung menampilkannya agar siap dihubungkan dalam 1 klik.
- **Rekam 24/7 + Playback Instan (`+faststart`) + Retensi Otomatis:**
  - Merekam potongan MP4 per 15 menit secara *crash-safe* (aman meski listrik padam), lalu otomatis di-remux **`+faststart`** (< 1 detik, tanpa re-encode) segera setelah klip selesai sehingga pemutaran & geser durasi langsung instan bahkan melalui Tailscale.
  - Retensi otomatis berdasarkan hari (**7 hari**) dan kapasitas maksimum (**50 GB**). Tampilan keluarga bersifat **read-only** (tanpa tombol hapus).
- **Notifikasi Telegram Otomatis (Teks Saja, Tanpa Kirim Video):**
  - Otomatis mengirim ringkasan teks rapi ke Telegram setiap kali rekaman baru selesai tersimpan atau kamera baru terdeteksi di jaringan. Bisa di-ON/OFF dan dites langsung di menu **Pengaturan**.
- **PIN Admin Pengaturan Web (Opsional):**
  - Kunci menu **Pengaturan** serta **Tambah/Edit/Hapus Kamera** dengan PIN Admin dari web, sementara keluarga tetap bebas menonton semua kamera & rekaman tanpa PIN.

---

## Arsitektur Sistem

```mermaid
flowchart LR
    CamV380["Kamera Wi-Fi V380 (:8800)"] --> Bridge["cctv-v380-decoder\n(Multi-Worker RTSP/API)"]
    CamRTSP["Kamera IP RTSP/ONVIF (:554)"] --> Go2RTC
    Bridge -->|"1x RTSP Internal"| Go2RTC["cctv-go2rtc\n(Hot Cache + WebRTC/MSE\n+ 2-Way Audio)"]
    Go2RTC -->|"Hot RTSP (:8556)"| Portal["cctv-portal\n(Web VMS + FFmpeg 24/7\n+ Faststart + ONVIF + Discovery)"]
    Go2RTC -->|"WebRTC :8555 / WS :1984"| Browser["HP / Laptop\n(LAN & Tailscale)"]
    Portal -->|"Web UI & MP4 :8090"| Browser
    Portal -->|"MP4 15m + Auto Cleanup"| Disk[("./recordings/<cam_id>/YYYY-MM-DD/")]
    Portal -->|"Alert Teks Saja"| TG["Telegram Bot"]
```

---

## Cara Instalasi & Konfigurasi

### Prasyarat
- Linux Server / Mini PC / Raspberry Pi dengan **Docker** dan **Docker Compose v2**.
- Kamera CCTV terhubung ke jaringan LAN yang sama dengan server.

### 1. Clone Repository & Siapkan `.env`
```bash
git clone https://github.com/salman-mustapa/rumahcam.git
cd rumahcam
cp .env.example .env
chmod 600 .env
nano .env
```

Isi variabel utama di `.env`:
```env
# IP server di LAN & Tailscale (opsional untuk remote luar rumah)
LAN_IP=192.168.1.10
LAN_SUBNET=192.168.1.0/24
TAILSCALE_IP=
PORTAL_PORT=8090
GO2RTC_API_PORT=1984
GO2RTC_WEBRTC_PORT=8555

# Retensi otomatis (hapus klip lama saat melewati batas hari atau GB)
CCTV_SEGMENT_SECONDS=900
CCTV_RETENTION_DAYS=7
CCTV_MAX_GB=50
TZ=Asia/Makassar

# Opsional: Notifikasi Telegram (teks saja)
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
```

### 2. Build & Jalankan Stack
```bash
docker compose build v380-decoder
docker compose build cctv-portal
docker compose up -d
```
*(Build satu per satu disarankan pada server dengan RAM 4–8 GB.)*

### 3. Buka Portal & Tambahkan Kamera
- **Dari Wi-Fi Rumah (LAN):** `http://<LAN_IP>:8090`
- **Dari Luar Rumah (Tailscale):** `http://<TAILSCALE_IP>:8090`

Klik **Scan Kamera** atau **+ Tambah**:
- **Kamera Wi-Fi V380:** Masukkan IP kamera, ID Perangkat (angka), Username (firmware `v31` umumnya sama dengan ID Perangkat; firmware lama `admin`), dan Password Perangkat Kamera.
- **Kamera IP RTSP/ONVIF:** Masukkan URL `rtsp://user:password@ip:554/stream1`.

### 4. Akses HTTPS Bawaan (untuk Suara 2-Arah / Mikrofon Browser)
Browser modern mewajibkan **HTTPS** agar tombol **Bicara (Mic 2-Arah)** dapat mengakses mikrofon HP/laptop. RumahCam sudah menyediakan **HTTPS bawaan di port `8443`** lengkap dengan proxy WebSocket `wss://` same-origin:
- **Wi-Fi Rumah:** `https://<LAN_IP>:8443`
- **Remote Tailscale:** `https://<TAILSCALE_IP>:8443`
*(Saat pertama kali membuka alamat HTTPS lokal, klik **Lanjutan / Advanced → Lanjutkan** karena memakai sertifikat TLS lokal. Atau aktifkan `tailscale serve --bg 8090` jika ingin sertifikat Let's Encrypt otomatis dari Tailscale.)*

### 5. Opsional: Deteksi ID Perangkat & MAC Kamera V380 di Host
```bash
python3 discover.py
```
File hasil (`./config/discovered_udp.json`) otomatis digabung saat menekan tombol **Scan Kamera** di Web UI.

---

## Rekomendasi Jaringan (MikroTik / Router Rumah)
1. **Static DHCP Lease:** Kunci IP lokal setiap kamera dan IP server di router/MikroTik agar alamat IP tidak berubah setelah mati lampu.
2. **Jangan Port-Forward Publik:** Gunakan **Tailscale** untuk akses luar rumah yang terenkripsi end-to-end.

---

## Ringkasan REST API (Untuk Pengembang)

| Method & Endpoint | Fungsi |
|---|---|
| `GET /api/status` | Status semua kamera, hasil auto-discovery, kapasitas disk, & info URL |
| `GET /api/cameras` | Daftar kamera terdaftar (password tidak pernah dikembalikan) |
| `POST /api/cameras` | Tambah kamera baru (`v380` atau `rtsp`) |
| `PUT /api/cameras/<id>` | Perbarui nama, IP, kredensial, status aktif, atau rekam 24/7 |
| `DELETE /api/cameras/<id>` | Hapus kamera dari daftar (file rekaman di disk tetap aman) |
| `POST /api/cameras/<id>/onvif/password` | Ganti password perangkat fisik kamera IP standar via ONVIF `SetUser` |
| `GET /api/cameras/<id>/talk/ws` | WebSocket realtime live talkback (8 kHz PCM → IMA-ADPCM + AES → speaker V380 & rekaman 24/7) |
| `POST /api/cameras/<id>/talk` | Kirim rekaman suara mikrofon (WebM/MP4/WAV) ke speaker kamera V380 (fallback) |
| `POST /api/cameras/<id>/talk/test` | Kirim nada uji singkat ke speaker kamera V380 |
| `POST /api/cameras/<id>/(ptz\|light\|image\|siren)/<action>` | Kontrol PTZ, lampu, mode gambar, & sirene kamera |
| `POST /api/discover` | Pindai cepat jaringan LAN untuk kamera baru (`:8800` & `:554`) |
| `GET /api/recordings?camera_id=<id>` | Daftar rekaman per tanggal (terbaru dulu) |
| `GET /api/recordings/play/<id>/<date>/<file>` | Pemutaran MP4 dengan dukungan penuh HTTP Range `206` |
| `GET /api/recordings/download/<id>/<date>/<file>` | Unduh file MP4 |
| `POST /api/telegram/test` | Kirim notifikasi tes ke Telegram |

---

## FAQ Teknis

1. **Apakah suara 2-arah (bicara dari web ke kamera & dengar dari kamera) bisa jalan?**
   - **Kamera Wi-Fi V380 (v3/v31/v32):** ✅ **Bisa (mode walkie-talkie bergantian, jernih tanpa kresek)!** Buka RumahCam lewat HTTPS (`https://<IP>:8443`), klik **Bicara**, ucapkan pesan, lalu klik **Kirim Suara** — video tetap berjalan mulus tanpa loading ulang, suara dikirim jernih ke speaker CCTV (dan ikut terekam di arsip MP4 24/7), lalu Anda langsung bisa mendengar balasan dari kamera.
   - **Kamera IP RTSP / ONVIF (dengan backchannel audio):** ✅ **Bisa!** Gunakan tombol **Bicara** melalui koneksi HTTPS (WebRTC full-duplex via `go2rtc`).
2. **Apakah password kamera fisik bisa diganti langsung dari web?**
   - **Kamera IP RTSP / ONVIF:** ✅ **Bisa** lewat panel **Ganti Password Perangkat (ONVIF)** di menu **Edit Kamera** (selama password lama masih tersimpan).
   - **Kamera Wi-Fi V380:** Belum tersedia di protokol open-source decoder (tetap lewat aplikasi V380 Pro, lalu perbarui di **Edit Kamera** RumahCam).
   - **PIN Admin Web RumahCam:** ✅ Bisa dibuat/diubah kapan saja dari menu **Pengaturan**.
3. **Berapa kamera yang sanggup direkam 24/7 secara bersamaan?**
   - UI mendukung dinding hingga **64 kamera (8×8)**. Jumlah kamera aktif 24/7 tergantung RAM & bandwidth jaringan server Anda (estimasi ~80–120 MB RAM & ~0,7 Mbps per kamera HD 720p).

---

## Pengujian Unit
```bash
python3 test_portal.py
```

---

## Kontribusi & Kredit
Pull request, issue, dan pengembangan fitur baru (misalnya dukungan *backchannel* V380, deteksi gerak AI, atau profil kamera tambahan) sangat terbuka!

- Dibangun oleh **Salman Mustapa** (`salman-mustapa`).
- Menggunakan [AlexxIT/go2rtc](https://github.com/AlexxIT/go2rtc) untuk engine realtime WebRTC/MSE & backchannel audio.
- Bridge dekoder protokol V380 dibangun saat Docker build dari [PyanSofyan/V380Decoder](https://github.com/PyanSofyan/V380Decoder) dengan patch kompatibilitas firmware `deviceVersion=31` (`patches/v31-stream.patch`).
