"""
Konfigurasi backend dari .env.

Semua nilai dibaca lewat helper `_int_env` / `_float_env` / `_bool_env` /
`_required_int_env` sehingga nilai yang salah langsung gagal saat start
dengan pesan yang jelas (bukan error samar di tengah request).
Daftar lengkap & penjelasan: env_example dan ENV_CHANGES.md.
"""
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


# ---------------------------------------------------------------------------
# Helper pembaca env
# ---------------------------------------------------------------------------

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
        raise ValueError(f"{name} harus >= {minimum}, ditemukan: {value}")
    return value


def _required_int_env(name, minimum):
    """Integer WAJIB ada di .env (tanpa default)."""
    if os.getenv(name) in (None, ""):
        raise ValueError(f"{name} wajib dikonfigurasi di .env.")
    return _int_env(name, None, minimum)


def _float_env(name, default, minimum=None, maximum=None):
    """Baca float dari env dengan batas opsional; error jelas jika salah."""
    raw = os.getenv(name, str(default))
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(
            f"{name} harus berupa angka, ditemukan: {raw!r}"
        ) from None
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} harus >= {minimum}, ditemukan: {value}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} harus <= {maximum}, ditemukan: {value}")
    return value


def _bool_env(name, default):
    """true/1/yes/on -> True; nilai lain -> False."""
    return (
        os.getenv(name, "true" if default else "false").lower()
        in ("1", "true", "yes", "on")
    )


# ---------------------------------------------------------------------------
# Path & server FDSN
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parents[2]
DATA_DIR = BASE_DIR / "data"
STATION_CSV = DATA_DIR / "stations.csv"

BMKG_URL = os.getenv("BMKG_URL")
BMKG_USERNAME = os.getenv("BMKG_USERNAME")
BMKG_PASSWORD = os.getenv("BMKG_PASSWORD")
DEFAULT_NETWORK = "IA"

# Timeout request FDSN/BMKG dalam detik.
FDSN_TIMEOUT_SECONDS = _int_env("FDSN_TIMEOUT_SECONDS", 20, 1)

# Retry download waveform (total percobaan & delay antar percobaan).
MAX_DOWNLOAD_ATTEMPTS = _int_env("MAX_DOWNLOAD_ATTEMPTS", 3, 1)
RETRY_DELAY_SECONDS = _int_env("RETRY_DELAY_SECONDS", 2, 0)


# ---------------------------------------------------------------------------
# API / HTTP
# ---------------------------------------------------------------------------

# Origin frontend yang diizinkan (dipisah koma).
CORS_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        "CORS_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173,"
        "http://localhost:5174,http://127.0.0.1:5174",
    ).split(",")
    if origin.strip()
]

# Dokumentasi API interaktif (/docs, /redoc, /openapi.json). Matikan di
# server produksi agar daftar endpoint tidak terbuka untuk publik.
ENABLE_API_DOCS = _bool_env("ENABLE_API_DOCS", True)


# ---------------------------------------------------------------------------
# Tampilan & cache waveform
# ---------------------------------------------------------------------------

# Batas raw point per trace SEBELUM Time Bucket (temporal-order min/max
# decimation) aktif. Trigger: raw_point_count > MAX_DISPLAY_POINTS.
# Wajib dikonfigurasi di .env (tanpa fallback).
MAX_DISPLAY_POINTS = _required_int_env("MAX_DISPLAY_POINTS", 1)

# Ukuran satu jendela cache waveform (detik), UTC-aligned. 3600 = 1 jam.
# Wajib dikonfigurasi di .env (tanpa fallback).
CACHE_WINDOW_SECONDS = _required_int_env("CACHE_WINDOW_SECONDS", 1)


def _parse_hourly_cache_clear_time(value):
    """
    Waktu harian pembersihan SELURUH cache waveform (HH:MM, 24-jam).
    Wajib dikonfigurasi di .env; divalidasi tanpa fallback.
    """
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

# Window baru boleh disimpan PERMANEN ke disk/DB hanya jika sudah berakhir
# lebih dari CACHE_SETTLE_SECONDS yang lalu (data terbaru bisa belum
# lengkap di server).
CACHE_SETTLE_SECONDS = _int_env("CACHE_SETTLE_SECONDS", 3600, 0)

# Window yang belum "settled" hanya ditahan di RAM sebentar supaya fase
# download -> load di frontend tidak mengunduh dua kali.
LIVE_WINDOW_CACHE_TTL_SECONDS = _int_env(
    "LIVE_WINDOW_CACHE_TTL_SECONDS", 300, 0
)
LIVE_WINDOW_CACHE_MAX_ENTRIES = _int_env(
    "LIVE_WINDOW_CACHE_MAX_ENTRIES", 200, 1
)

# Download hanya bagian window yang diminta (bukan satu jam penuh).
# false = perilaku lama (selalu download satu window penuh).
PARTIAL_WINDOW_DOWNLOAD = _bool_env("PARTIAL_WINDOW_DOWNLOAD", True)

# Hasil "server tidak punya data" diingat sebentar.
NO_DATA_CACHE_TTL_SECONDS = _int_env("NO_DATA_CACHE_TTL_SECONDS", 120, 0)
NO_DATA_CACHE_MAX_ENTRIES = _int_env("NO_DATA_CACHE_MAX_ENTRIES", 500, 1)

# Interval sweep cache RAM (detik) & backoff bila cleanup harian error.
PROCESSING_SWEEP_INTERVAL_SECONDS = _int_env(
    "PROCESSING_SWEEP_INTERVAL_SECONDS", 60, 1
)
CACHE_CLEANUP_RETRY_SECONDS = _int_env(
    "CACHE_CLEANUP_RETRY_SECONDS", 3600, 1
)


# ---------------------------------------------------------------------------
# Batas penggunaan (tanpa login, batas ini melindungi dari request yang
# tidak sengaja/berlebihan)
# ---------------------------------------------------------------------------

# Rentang waktu maksimum SATU request waveform (detik). Default 1 hari.
MAX_REQUEST_DURATION_SECONDS = _int_env(
    "MAX_REQUEST_DURATION_SECONDS", 86400, 1
)
# Jumlah download FDSN yang boleh berjalan bersamaan (seluruh backend).
MAX_CONCURRENT_DOWNLOADS = _int_env("MAX_CONCURRENT_DOWNLOADS", 8, 1)
# Ukuran maksimum upload MiniSEED / StationXML (byte).
MAX_UPLOAD_BYTES = _int_env("MAX_UPLOAD_BYTES", 200_000_000, 1)
MAX_STATIONXML_BYTES = _int_env("MAX_STATIONXML_BYTES", 50_000_000, 1)
# Session upload di RAM: jumlah maksimum & idle TTL (detik).
MAX_UPLOAD_SESSIONS = _int_env("MAX_UPLOAD_SESSIONS", 10, 1)
UPLOAD_SESSION_TTL_SECONDS = _int_env(
    "UPLOAD_SESSION_TTL_SECONDS", 21600, 60
)
# Jumlah trace maksimum dalam satu export MiniSEED.
MAX_EXPORT_TRACES = _int_env("MAX_EXPORT_TRACES", 500, 1)


# ---------------------------------------------------------------------------
# Cache RAM hasil processing / analisis
# ---------------------------------------------------------------------------

# ProcessingCache (L1 hasil processing): TTL, jumlah entry, ukuran.
PROCESSING_CACHE_TTL_SECONDS = _int_env(
    "PROCESSING_CACHE_TTL_SECONDS", 300, 0
)
PROCESSING_CACHE_MAX_ENTRIES = _int_env(
    "PROCESSING_CACHE_MAX_ENTRIES", 20, 1
)
# Batas SATU entry.
PROCESSING_CACHE_MAX_SIZE_BYTES = _int_env(
    "PROCESSING_CACHE_MAX_SIZE_BYTES", 200_000_000, 0
)
# Batas TOTAL semua entry.
PROCESSING_CACHE_MAX_TOTAL_BYTES = _int_env(
    "PROCESSING_CACHE_MAX_TOTAL_BYTES", 1_000_000_000, 1
)

# Instrument Response L1 cache (Inventory di RAM).
RESPONSE_CACHE_TTL_SECONDS = _int_env("RESPONSE_CACHE_TTL_SECONDS", 300, 0)
RESPONSE_CACHE_MAX_ENTRIES = _int_env("RESPONSE_CACHE_MAX_ENTRIES", 20, 1)

# Cache hasil PSD / Spectrogram / HVSR (RAM-only).
PSD_CACHE_TTL_SECONDS = _int_env("PSD_CACHE_TTL_SECONDS", 300, 0)
PSD_CACHE_MAX_ENTRIES = _int_env("PSD_CACHE_MAX_ENTRIES", 20, 1)
SPECTROGRAM_CACHE_TTL_SECONDS = _int_env(
    "SPECTROGRAM_CACHE_TTL_SECONDS", 300, 0
)
SPECTROGRAM_CACHE_MAX_ENTRIES = _int_env(
    "SPECTROGRAM_CACHE_MAX_ENTRIES", 20, 1
)
HVSR_CACHE_TTL_SECONDS = _int_env("HVSR_CACHE_TTL_SECONDS", 300, 0)
HVSR_CACHE_MAX_ENTRIES = _int_env("HVSR_CACHE_MAX_ENTRIES", 20, 1)


# ---------------------------------------------------------------------------
# Parameter analisis
# ---------------------------------------------------------------------------

# Panjang segmen PSD (detik) utk ObsPy PPSD. Waveform lebih pendek
# ditolak (error jelas).
PPSD_LENGTH_SECONDS = _int_env("PPSD_LENGTH_SECONDS", 300, 1)
# Overlap segmen PSD (0..1).
PPSD_OVERLAP = _float_env("PPSD_OVERLAP", 0.5)

# Spectrogram besar (frekuensi x waktu > nilai ini, mis. rentang > ~3 jam
# pada 100 Hz) dihitung per potongan dan baris frekuensinya diperkecil ke
# resolusi layar (nilai maksimum per kelompok baris) agar spectrogram 1 hari
# tidak memakan >1 GB RAM. Di bawah nilai ini hasilnya identik dengan
# sebelumnya. 0 = selalu resolusi penuh (perilaku lama).
SPECTROGRAM_MAX_CELLS = _int_env("SPECTROGRAM_MAX_CELLS", 8_000_000, 0)

# Threshold persentase gap individual pada satu trace. Saat ini HANYA
# untuk observability/logging (menandai gap "signifikan").
GAP_THRESHOLD_PERCENT = _float_env("GAP_THRESHOLD_PERCENT", 30, 0, 100)

# HVSR (Nakamura H/V). Detail metodologi memakai default hvsrpy.
HVSR_WINDOW_SECONDS = _float_env("HVSR_WINDOW_SECONDS", 60)
# Rentang frekuensi output (Hz). FMAX diklamp ke Nyquist di service.
HVSR_FMIN = _float_env("HVSR_FMIN", 0.1)
HVSR_FMAX = _float_env("HVSR_FMAX", 50)
# Window rejection (Cox et al. 2020) — default OFF.
HVSR_REJECTION_ENABLED = _bool_env("HVSR_REJECTION_ENABLED", False)
# Pencarian peak dibatasi fp/2..2*fp (heuristic aplikasi, BUKAN metode
# baku hvsrpy/SESAME). Default OFF = perilaku standar hvsrpy.
HVSR_BOUNDED_PEAK_SEARCH = _bool_env("HVSR_BOUNDED_PEAK_SEARCH", False)
