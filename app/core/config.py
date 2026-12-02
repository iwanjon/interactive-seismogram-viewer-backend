import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parents[2]

DATA_DIR = BASE_DIR / "data"

STATION_CSV = DATA_DIR / "stations.csv"

BMKG_URL = os.getenv("BMKG_URL")
BMKG_USERNAME = os.getenv("BMKG_USERNAME")
BMKG_PASSWORD = os.getenv("BMKG_PASSWORD")
DEFAULT_NETWORK = "IA"

# Batas jumlah raw point per trace SEBELUM Time Bucket
# (temporal-order min/max decimation) mulai aktif.
# Trigger: raw_point_count > MAX_DISPLAY_POINTS.
# Sekaligus menentukan target output: target_buckets =
# MAX_DISPLAY_POINTS // 2, sehingga output akhir ≈
# MAX_DISPLAY_POINTS titik (2 per bucket dari temporal-order).
# Wajib dikonfigurasi di .env; config.py hanya membaca,
# tidak menyediakan fallback.
MAX_DISPLAY_POINTS = int(
    os.getenv("MAX_DISPLAY_POINTS")
)

# Ukuran satu jendela cache waveform dalam detik.
# Waveform disimpan dalam jendela UTC-aligned dengan
# lebar CACHE_WINDOW_SECONDS, bukan berdasarkan rentang
# request user. Contoh: 3600 = 1 jam.
CACHE_WINDOW_SECONDS = int(
    os.getenv("CACHE_WINDOW_SECONDS")
)

# Waktu harian pembersihan SELURUH Hourly Waveform Cache
# (format HH:MM, 24-jam). Contoh: "00:00" = tengah malam,
# "02:30" = jam 02:30. Konsep retention (umur file) sudah
# dihapus — cache dibersihkan menyeluruh setiap hari pada
# waktu ini. Wajib dikonfigurasi di .env; config.py membaca
# dan memvalidasi, tidak menyediakan fallback.
def _parse_hourly_cache_clear_time(value):
    if not value:
        raise ValueError(
            "HOURLY_CACHE_CLEAR_TIME wajib dikonfigurasi "
            "di .env dengan format HH:MM (contoh: 00:00)."
        )
    parts = value.split(":")
    if len(parts) != 2:
        raise ValueError(
            "HOURLY_CACHE_CLEAR_TIME harus berformat HH:MM, "
            f"ditemukan: {value!r}"
        )
    hour, minute = parts
    if len(hour) != 2 or len(minute) != 2:
        raise ValueError(
            "HOURLY_CACHE_CLEAR_TIME harus berformat HH:MM "
            f"dengan dua digit (contoh: 00:00), ditemukan: {value!r}"
        )
    try:
        hour = int(hour)
        minute = int(minute)
    except ValueError:
        raise ValueError(
            "HOURLY_CACHE_CLEAR_TIME harus berisi angka "
            f"HH:MM, ditemukan: {value!r}"
        ) from None
    if not (0 <= hour <= 23) or not (0 <= minute <= 59):
        raise ValueError(
            "HOURLY_CACHE_CLEAR_TIME di luar rentang "
            f"00:00–23:59, ditemukan: {value!r}"
        )
    return f"{hour:02d}:{minute:02d}"


HOURLY_CACHE_CLEAR_TIME = _parse_hourly_cache_clear_time(
    os.getenv("HOURLY_CACHE_CLEAR_TIME")
)


# --- Konfigurasi operasional (dapat di-tuning via .env) ---
# Nilai default di sini mencerminkan behavior existing; .env boleh
# menimpanya. Jangan ubah CACHE_WINDOW_SECONDS / HOURLY_CACHE_CLEAR_TIME.

# Timeout request FDSN/BMKG dalam detik.
FDSN_TIMEOUT_SECONDS = int(os.getenv("FDSN_TIMEOUT_SECONDS", "20"))

# Retry download waveform (total percobaan & delay antar percobaan).
MAX_DOWNLOAD_ATTEMPTS = int(os.getenv("MAX_DOWNLOAD_ATTEMPTS", "3"))
RETRY_DELAY_SECONDS = int(os.getenv("RETRY_DELAY_SECONDS", "2"))

# ProcessingCache (L1 hasil processing): TTL, jumlah entry, batas ukuran.
PROCESSING_CACHE_TTL_SECONDS = int(
    os.getenv("PROCESSING_CACHE_TTL_SECONDS", "300")
)
PROCESSING_CACHE_MAX_ENTRIES = int(
    os.getenv("PROCESSING_CACHE_MAX_ENTRIES", "20")
)
PROCESSING_CACHE_MAX_SIZE_BYTES = int(
    os.getenv("PROCESSING_CACHE_MAX_SIZE_BYTES", "200000000")
)

# Instrument Response L1 cache (in-memory Inventory): TTL & jumlah entry.
RESPONSE_CACHE_TTL_SECONDS = int(
    os.getenv("RESPONSE_CACHE_TTL_SECONDS", "300")
)
RESPONSE_CACHE_MAX_ENTRIES = int(
    os.getenv("RESPONSE_CACHE_MAX_ENTRIES", "20")
)

# Interval sweep ProcessingCache (detik) & backoff cleanup error (detik).
PROCESSING_SWEEP_INTERVAL_SECONDS = int(
    os.getenv("PROCESSING_SWEEP_INTERVAL_SECONDS", "60")
)
CACHE_CLEANUP_RETRY_SECONDS = int(
    os.getenv("CACHE_CLEANUP_RETRY_SECONDS", "3600")
)

# Panjang segmen PSD (detik) utk ObsPy PPSD. Waveform lebih pendek
# dari nilai ini akan ditolak (error jelas). Developer dapat
# menyesuaikan via .env.
PPSD_LENGTH_SECONDS = int(os.getenv("PPSD_LENGTH_SECONDS", "300"))

# Overlap segmen PSD (0..1) utk ObsPy PPSD. Memengaruhi hasil PSD;
# default sama persis dengan behavior saat ini.
PPSD_OVERLAP = float(os.getenv("PPSD_OVERLAP", "0.5"))

# Cache hasil PSD (RAM-only, ephemeral).
PSD_CACHE_TTL_SECONDS = int(os.getenv("PSD_CACHE_TTL_SECONDS", "300"))
PSD_CACHE_MAX_ENTRIES = int(os.getenv("PSD_CACHE_MAX_ENTRIES", "20"))

# Cache hasil Spectrogram (RAM-only, ephemeral).
SPECTROGRAM_CACHE_TTL_SECONDS = int(
    os.getenv("SPECTROGRAM_CACHE_TTL_SECONDS", "300")
)
SPECTROGRAM_CACHE_MAX_ENTRIES = int(
    os.getenv("SPECTROGRAM_CACHE_MAX_ENTRIES", "20")
)

# Threshold persentase gap individual (bukan total gap) pada satu
# trace untuk workflow split → process per segment → merge(fill=0).
# Saat ini threshold HANYA dipakai untuk observability/logging (mis.
# menandai gap "signifikan" di log) — bukan untuk menentukan apakah
# trace masked boleh/tidak boleh diproses. Secara teknis ObsPy tetap
# butuh split() untuk memproses trace masked apa pun besar gap-nya,
# jadi split → process → merge(fill_value=0) selalu dijalankan untuk
# trace yang punya gap. Configurable via .env, jangan hard-code di
# logic.
GAP_THRESHOLD_PERCENT = float(
    os.getenv("GAP_THRESHOLD_PERCENT", "30")
)

if not 0 <= GAP_THRESHOLD_PERCENT <= 100:
    raise ValueError(
        "GAP_THRESHOLD_PERCENT harus berada pada rentang 0 sampai 100."
    )

# HVSR (Nakamura H/V) — parameter yang dikonfigurasi operator/developer.
# Detail metodologi (taper, bandwidth Konno-Ohmachi, jumlah titik grid,
# kombinasi horizontal, distribusi) menggunakan default reasonable hvsrpy
# di service, TIDAK diekspos ke .env.
HVSR_WINDOW_SECONDS = float(os.getenv("HVSR_WINDOW_SECONDS", "60"))
# Rentang frekuensi output (Hz). FMAX diklamp ke Nyquist di service.
HVSR_FMIN = float(os.getenv("HVSR_FMIN", "0.1"))
HVSR_FMAX = float(os.getenv("HVSR_FMAX", "50"))
# Window rejection (Cox et al. 2020) — default OFF, configurable.
HVSR_REJECTION_ENABLED = (
    os.getenv("HVSR_REJECTION_ENABLED", "false").lower()
    in ("1", "true", "yes", "on")
)

# Pencarian peak HVSR dibatasi di sekitar fp (fp/2 .. 2*fp). Ini heuristic
# internal aplikasi (BUKAN metode baku hvsrpy/SESAME) dan mengubah nilai
# peak/fn. Default OFF = perilaku standar hvsrpy (full spectrum).
HVSR_BOUNDED_PEAK_SEARCH = (
    os.getenv("HVSR_BOUNDED_PEAK_SEARCH", "false").lower()
    in ("1", "true", "yes", "on")
)

# --- Cache window waveform (konsistensi data) ---
# Window baru boleh disimpan PERMANEN ke disk/DB hanya jika sudah
# berakhir lebih dari CACHE_SETTLE_SECONDS yang lalu. Window yang masih
# berjalan / baru selesai bisa belum lengkap di server (data masih
# masuk atau terlambat); menyimpannya permanen membuat data parsial
# dianggap lengkap sampai cleanup harian.
def _int_env(name, default, minimum):
    """Baca integer dari env dengan batas minimum; error jelas jika salah."""
    raw = os.getenv(name, str(default))
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(
            f"{name} harus berupa bilangan bulat, ditemukan: {raw!r}"
        ) from None
    if value < minimum:
        raise ValueError(
            f"{name} harus >= {minimum}, ditemukan: {value}"
        )
    return value


CACHE_SETTLE_SECONDS = _int_env("CACHE_SETTLE_SECONDS", 3600, 0)

# Window yang belum "settled" hanya ditahan di RAM sebentar supaya fase
# download -> load di frontend tidak mengunduh dua kali.
LIVE_WINDOW_CACHE_TTL_SECONDS = _int_env(
    "LIVE_WINDOW_CACHE_TTL_SECONDS", 300, 0
)
LIVE_WINDOW_CACHE_MAX_ENTRIES = _int_env(
    "LIVE_WINDOW_CACHE_MAX_ENTRIES", 200, 1
)

# Download hanya bagian window yang diminta (bukan satu jam penuh) bila
# request tidak menutup seluruh window. Hasilnya hanya ditahan di RAM
# (live cache); cache permanen (disk + MySQL) hanya diisi untuk window
# PENUH yang sudah settled. false = perilaku lama (selalu download satu
# window penuh, mis. 1 jam untuk tampilan 5 menit).
PARTIAL_WINDOW_DOWNLOAD = (
    os.getenv("PARTIAL_WINDOW_DOWNLOAD", "true").lower()
    in ("1", "true", "yes", "on")
)

# --- Batas penggunaan (tanpa login, batas ini melindungi dari request
# yang tidak sengaja/berlebihan) ---
# Rentang waktu maksimum SATU request waveform (detik). Default 1 hari.
MAX_REQUEST_DURATION_SECONDS = _int_env(
    "MAX_REQUEST_DURATION_SECONDS", 86400, 1
)
# Jumlah download FDSN yang boleh berjalan bersamaan (melindungi server
# FDSN dan thread backend).
MAX_CONCURRENT_DOWNLOADS = _int_env("MAX_CONCURRENT_DOWNLOADS", 8, 1)
# Ukuran maksimum upload MiniSEED / StationXML (byte).
MAX_UPLOAD_BYTES = _int_env("MAX_UPLOAD_BYTES", 200_000_000, 1)
MAX_STATIONXML_BYTES = _int_env("MAX_STATIONXML_BYTES", 50_000_000, 1)
# Jumlah session upload di RAM; yang paling lama tidak dipakai dibuang
# bila penuh. Session yang idle lebih dari TTL (detik) dihapus.
MAX_UPLOAD_SESSIONS = _int_env("MAX_UPLOAD_SESSIONS", 10, 1)
UPLOAD_SESSION_TTL_SECONDS = _int_env(
    "UPLOAD_SESSION_TTL_SECONDS", 21600, 60
)
# Total ukuran ProcessingCache (byte). PROCESSING_CACHE_MAX_SIZE_BYTES
# hanya membatasi SATU entry.
PROCESSING_CACHE_MAX_TOTAL_BYTES = _int_env(
    "PROCESSING_CACHE_MAX_TOTAL_BYTES", 1_000_000_000, 1
)
# Jumlah trace maksimum dalam satu export MiniSEED.
MAX_EXPORT_TRACES = _int_env("MAX_EXPORT_TRACES", 500, 1)

# Hasil "server tidak punya data" diingat sebentar agar channel kosong
# tidak diminta ulang ke server di setiap load.
NO_DATA_CACHE_TTL_SECONDS = _int_env(
    "NO_DATA_CACHE_TTL_SECONDS", 120, 0
)
NO_DATA_CACHE_MAX_ENTRIES = _int_env(
    "NO_DATA_CACHE_MAX_ENTRIES", 500, 1
)

# Cache hasil HVSR (RAM-only, ephemeral).
HVSR_CACHE_TTL_SECONDS = int(
    os.getenv("HVSR_CACHE_TTL_SECONDS", "300")
)
HVSR_CACHE_MAX_ENTRIES = int(
    os.getenv("HVSR_CACHE_MAX_ENTRIES", "20")
)
