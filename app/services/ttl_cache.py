import hashlib
import logging
import threading
import time
from collections import OrderedDict

from app.core.config import (
    PSD_CACHE_TTL_SECONDS,
    PSD_CACHE_MAX_ENTRIES,
    SPECTROGRAM_CACHE_TTL_SECONDS,
    SPECTROGRAM_CACHE_MAX_ENTRIES,
    HVSR_CACHE_TTL_SECONDS,
    HVSR_CACHE_MAX_ENTRIES,
    LIVE_WINDOW_CACHE_TTL_SECONDS,
    LIVE_WINDOW_CACHE_MAX_ENTRIES,
    NO_DATA_CACHE_TTL_SECONDS,
    NO_DATA_CACHE_MAX_ENTRIES,
)

logger = logging.getLogger(__name__)


def make_cache_key(*parts):
    """
    Cache key dari identity lengkap (network, station, location, channel,
    waktu, dll). Semua bagian yang None dinormalisasi ke "". Menggunakan
    sha256 agar aman dari karakter aneh.
    """
    raw = "|".join(
        "" if p is None else str(p) for p in parts
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class TTLCache:
    """
    RAM-only TTL/LRU cache generic (pola ProcessingCache):
    - OrderedDict + TTL lazy + max_entries LRU.
    - Hilang saat backend restart; tidak disimpan ke disk.
    - Thread-safe (RLock): endpoint sync berjalan di threadpool sementara
      sweep berjalan di event loop; tanpa lock iterasi sweep bisa
      "OrderedDict mutated during iteration".
    - Entry: {"value": <objek>, "created_at": <ts>}.
    """

    def __init__(self, ttl, max_entries):
        self._cache = OrderedDict()
        self._ttl = ttl
        self._max_entries = max_entries
        self._lock = threading.RLock()

    def get(self, key):
        with self._lock:
            entry = self._cache.get(key)

            if entry is None:
                return None

            if time.time() - entry["created_at"] > self._ttl:
                del self._cache[key]
                return None

            self._cache.move_to_end(key)
            return entry["value"]

    def put(self, key, value):
        with self._lock:
            if key in self._cache:
                # Refresh timestamp.
                del self._cache[key]

            while len(self._cache) >= self._max_entries:
                self._cache.popitem(last=False)

            self._cache[key] = {
                "value": value,
                "created_at": time.time(),
            }
            self._cache.move_to_end(key)

    def has(self, key):
        return self.get(key) is not None

    def sweep(self):
        """Hapus semua entry yang expired; return jumlah yang dihapus."""
        with self._lock:
            now = time.time()
            expired = [
                k
                for k, v in self._cache.items()
                if now - v["created_at"] > self._ttl
            ]
            for k in expired:
                del self._cache[k]
            return len(expired)

    def clear(self):
        with self._lock:
            self._cache.clear()


# Singleton — satu instance per fitur, konfigurasi dari .env.
psd_cache = TTLCache(
    ttl=PSD_CACHE_TTL_SECONDS,
    max_entries=PSD_CACHE_MAX_ENTRIES,
)
spectrogram_cache = TTLCache(
    ttl=SPECTROGRAM_CACHE_TTL_SECONDS,
    max_entries=SPECTROGRAM_CACHE_MAX_ENTRIES,
)
hvsr_cache = TTLCache(
    ttl=HVSR_CACHE_TTL_SECONDS,
    max_entries=HVSR_CACHE_MAX_ENTRIES,
)

# Window waveform yang belum settled (masih bisa berubah di server):
# hanya di RAM, TTL pendek. Value = obspy Stream (salin saat dipakai).
live_window_cache = TTLCache(
    ttl=LIVE_WINDOW_CACHE_TTL_SECONDS,
    max_entries=LIVE_WINDOW_CACHE_MAX_ENTRIES,
)

# Negative cache: window/channel yang server jawab "tidak ada data".
no_data_cache = TTLCache(
    ttl=NO_DATA_CACHE_TTL_SECONDS,
    max_entries=NO_DATA_CACHE_MAX_ENTRIES,
)
