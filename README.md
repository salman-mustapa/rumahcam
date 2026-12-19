# RumahCam — Multi-Camera Realtime CCTV VMS & 24/7 Local Recorder

**RumahCam** adalah aplikasi web **NVR / VMS (Video Management System)** mandiri dan ringan berbasis Docker untuk memantau banyak kamera CCTV (1 hingga 64 layar sekaligus) secara **realtime (< 1 detik)**, merekam otomatis **24/7** ke server lokal, dan menonton ulang rekaman dari Wi-Fi rumah (LAN) maupun jarak jauh via **Tailscale** — tanpa langganan cloud berbayar.

---

## Fitur Utama

- **Multi-Kamera (1 hingga 64 Tampilan):**
  - Mendukung tata letak dinding CCTV: **1 · 4 (2×2) · 8 · 16 (4×4) · 36 (6×6) · 64 (8×8)** lengkap dengan paginasi.
  - **Klik 2× (Double-Click / Double-Tap)** pada layar kamera mana pun untuk langsung masuk ke **Single View** khusus kamera tersebut lengkap dengan nama kamera, kontrol, dan arsip rekamannya.
  - Mendukung **Kamera Wi-Fi V380 (port 8800, termasuk firmware `deviceVersion=31` / `comm=20`)** sekaligus **Kamera IP Standar RTSP / ONVIF (port 554)** (Tapo, Ezviz, Hikvision, Dahua, Bardi, dll).
- **Auto-Discovery Kamera Baru di LAN:**
  - Otomatis memindai jaringan rumah setiap 2 menit (plus tombol **Scan Kamera** manual) untuk mendeteksi kamera baru di port `8800` / `554` dan langsung memunculkannya di portal untuk dihubungkan dengan 1 klik.
- **Siaran Langsung Realtime (< 1 Detik) + Suara:**
  - Didukung **go2rtc** dengan urutan fallback otomatis: **WebRTC (< 0,5 detik) → MSE WebSocket (~1 detik) → Low-Latency HLS**.
  - Video **tanpa re-encode (`-c:v copy`)** sehingga sangat ringan di CPU/RAM server kecil, dengan audio **Opus / AAC** yang lancar di Android Chrome, iOS Safari, dan desktop.
- **Mode Layar Penuh + Tombol FAB Kontrol PTZ:**
  - Saat masuk mode **Penuh + PTZ**, sebuah **Floating Action Button (FAB)** responsif tetap mengambang di pojok kanan bawah video — ketuk untuk menggeser arah kamera (**Atas / Bawah / Kiri / Kanan / Stop**), nyalakan **Lampu**, atau bunyikan **Sirene 10 detik** langsung di atas layar penuh!
- **Rekam Otomatis 24/7 + Playback Instan (`+faststart`):**
  - Merekam potongan MP4 per 15 menit (tahan mati lampu berkat fragmented MP4 saat merekam), lalu otomatis di-remux **`+faststart`** (< 1 detik tanpa re-encode) segera setelah klip selesai agar pemutaran dan geser durasi (*scrubbing*) langsung jalan instan bahkan lewat Tailscale.
  - Retensi otomatis berdasarkan hari (**7 hari**) dan kapasitas maksimum (**50 GB**).
  - Tampilan keluarga bersifat **read-only** (bisa tonton live, dengar suara, putar & unduh rekaman, tanpa tombol hapus).
- **Notifikasi Telegram (Teks Saja, Tanpa Kirim Video):**
  - Mengirim ringkasan rapi ke Telegram setiap kali rekaman baru tersimpan atau kamera baru terdeteksi di LAN, bisa diaktifkan/matikan & dites langsung dari menu **Pengaturan**.
- **PIN Admin Opsional:**
  - Kunci menu **Pengaturan** dan **Tambah/Edit/Hapus Kamera** dengan PIN Admin langsung dari web; anggota keluarga tetap bebas memantau semua kamera & arsip tanpa perlu login.

---

## Arsitektur Sistem

```mermaid
flowchart LR
    Cam1["Kamera Wi-Fi V380 (:8800)"] --> Bridge["cctv-v380-decoder\n(Multi-Worker RTSP/API)"]
    Cam2["Kamera IP RTSP (:554)"] --> Go2RTC
    Cam2 --> Portal
    Bridge -->|"RTSP Internal"| Go2RTC["cctv-go2rtc\n(WebRTC / MSE < 1s)"]
    Bridge -->|"RTSP Internal"| Portal["cctv-portal\n(Web UI + FFmpeg 24/7\n+ Faststart + Discovery)"]
    Go2RTC -->|"WebRTC :8555 / WS :1984"| Browser["HP / Laptop\n(LAN & Tailscale)"]
    Portal -->|"Web UI & MP4 :8090"| Browser
    Portal -->|"MP4 15m + Auto Cleanup"| Disk[("./recordings/<cam_id>/YYYY-MM-DD/")]
    Portal -->|"Alert Teks Saja"| TG["Telegram Bot"]
```

---

## Cara Instalasi Cepat

### Prasyarat
- Linux Server / Mini PC / Raspberry Pi dengan **Docker** dan **Docker Compose v2** terpasang.
- Kamera CCTV berada di jaringan LAN yang sama dengan server.

### 1. Clone Repository & Siapkan `.env`
```bash
git clone https://github.com/salman-mustapa/rumahcam.git
cd rumahcam
cp .env.example .env
chmod 600 .env
nano .env
```

Minimal isi bagian berikut di `.env`:
```env
LAN_IP=192.168.1.10           # IP lokal server ini di Wi-Fi/LAN rumah
LAN_SUBNET=192.168.1.0/24     # Subnet LAN untuk auto-discovery kamera
TAILSCALE_IP=                 # Opsional: IP Tailscale server (contoh: 100.x.x.x)
PORTAL_PORT=8090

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
*(Disarankan build satu per satu pada server dengan RAM terbatas 4–8 GB.)*

### 3. Buka Portal RumahCam & Hubungkan Kamera
- **Dari Wi-Fi Rumah (Keluarga):** `http://<LAN_IP>:8090`
- **Dari Luar Rumah (Remote via Tailscale):** `http://<TAILSCALE_IP>:8090`

Klik **Scan Kamera** (atau **+ Tambah**) di bagian atas, lalu masukkan:
- **Kamera Wi-Fi V380:** IP kamera, ID Perangkat (angka), Username (pada firmware `v31` umumnya sama dengan ID Perangkat; firmware lama `admin`), dan Password Perangkat Kamera.
- **Kamera IP RTSP:** URL stream `rtsp://user:password@ip:554/stream1`.

### Opsional: Deteksi ID Perangkat & MAC Kamera V380 di Host
Jika Anda ingin mencari ID Perangkat & MAC semua kamera V380 di LAN secara otomatis:
```bash
python3 discover.py
```
Hasilnya otomatis terbaca oleh tombol **Scan Kamera** di Web UI.

---

## Rekomendasi Jaringan (MikroTik / Router Rumah)
1. **Static DHCP Lease:** Kunci IP lokal kamera dan IP server di DHCP Server router/MikroTik agar alamat IP tidak berubah setelah mati lampu.
2. **Akses Luar Rumah Aman:** Gunakan **Tailscale** di server dan HP Anda — **jangan** melakukan port-forwarding port `8090` / `1984` langsung ke internet publik.

---

## FAQ Teknis (Jujur & Transparan)

1. **Apakah mendukung suara 2-arah (*talkback* / bicara balik ke speaker kamera)?**
   - **Audio 1-arah (mendengar suara dari kamera ke HP/laptop):** ✅ Didukung penuh di live & rekaman.
   - **Alarm Sirene (mengeluarkan bunyi sirene di speaker kamera V380):** ✅ Didukung langsung dari tombol **Sirene 10d** di Single View & FAB Fullscreen.
   - **Bicara balik (*two-way talkback*) untuk kamera V380:** ⚠️ Belum didukung oleh protokol open-source decoder V380 saat ini karena *backchannel* audio terenkripsi masih proprietary.
2. **Apakah bisa ganti password perangkat fisik kamera V380 dari web jika lupa?**
   - **PIN Admin Web & Kredensial Tersimpan di RumahCam:** ✅ Bisa diganti kapan saja langsung dari menu **Pengaturan** & **Edit Kamera** di web.
   - **Password di chip firmware kamera V380:** Hardware kamera tidak mengizinkan reset password lewat jaringan tanpa password lama. Untuk mengganti password di sisi firmware kamera V380 tetap dilakukan di aplikasi V380 Pro (atau tekan tombol fisik Reset jika lupa), lalu perbarui di menu **Edit Kamera** RumahCam.
3. **Berapa banyak kamera yang bisa direkam 24/7 bersamaan?**
   - Tampilan web mendukung hingga **64 layar (8×8)**. Kapasitas perekaman 24/7 aktual bergantung pada RAM & bandwidth Wi-Fi server Anda (estimasi ~80–120 MB RAM dan ~0,7 Mbps per kamera HD 720p).

---

## Pengujian & Verifikasi
Jalankan unit test backend (validasi multi-kamera, migrasi config, path traversal, HTTP Range `206`, dan retensi penyimpanan):
```bash
python3 test_portal.py
```

---

## Kredit & Lisensi
- Dibangun oleh **Salman Mustapa** (`salman-mustapa`).
- Menggunakan [AlexxIT/go2rtc](https://github.com/AlexxIT/go2rtc) untuk engine WebRTC/MSE realtime.
- Bridge dekoder protokol V380 dibangun saat Docker build dari [PyanSofyan/V380Decoder](https://github.com/PyanSofyan/V380Decoder) dengan patch kompatibilitas firmware `deviceVersion=31` (`patches/v31-stream.patch`).
