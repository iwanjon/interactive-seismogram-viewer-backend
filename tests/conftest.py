"""
Test harness: FDSN server palsu, SQLite sementara, folder storage sementara.

Tidak ada koneksi ke BMKG/MySQL dan TIDAK menyentuh storage/ asli:
semua path cache dialihkan ke folder temp sebelum test berjalan.
Lifespan app (sweep & cleanup harian) tidak dijalankan karena TestClient
tidak dipakai sebagai context manager.
"""
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

import numpy as np
import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

_TMP = Path(tempfile.mkdtemp(prefix="seisviewer_tests_"))

# Env di-set SEBELUM import app (load_dotenv tidak menimpa env yang ada).
os.environ.update({
    "DATABASE_URL": f"sqlite:///{(_TMP / 'test.sqlite').as_posix()}",
    "BMKG_URL": "http://fdsn.invalid:8081",
    "BMKG_USERNAME": "",
    "BMKG_PASSWORD": "",
    "MAX_DISPLAY_POINTS": "150000",
    "CACHE_WINDOW_SECONDS": "3600",
    "HOURLY_CACHE_CLEAR_TIME": "00:00",
    "ENABLE_API_DOCS": "false",
    "MAX_UPLOAD_BYTES": "2000000",
    "MAX_STATIONXML_BYTES": "1000000",
    "RETRY_DELAY_SECONDS": "0",
    "MAX_CONCURRENT_DOWNLOADS": "8",
})

import app.core.logging_config as logging_config  # noqa: E402

logging_config.setup_logging = lambda *a, **k: None

from obspy import Stream, Trace, UTCDateTime  # noqa: E402
from obspy.clients.fdsn.header import FDSNNoDataException  # noqa: E402
from obspy.core.inventory import (  # noqa: E402
    Channel, Inventory, Network, Station,
)

import app.core.database as database  # noqa: E402
from app.models.waveform import WaveformRecord  # noqa: E402
from app.services import (  # noqa: E402
    inventory_service,
    persistent_instrument_response_cache as responses,
    waveform_service,
    waveform_storage_service as storage,
)

# Semua storage ke folder temp (termasuk referensi RESPONSES_DIR yang
# di-import by-value oleh waveform_storage_service).
storage.STORAGE_DIR = _TMP / "waveforms"
storage.CLEANUP_MARKER = _TMP / ".last_cleanup"
storage.RESPONSES_DIR = _TMP / "responses"
responses.RESPONSES_DIR = _TMP / "responses"

WaveformRecord.__table__.create(database.engine, checkfirst=True)

SAMPLING_RATE = 20.0


class FakeFdsnClient:
    """
    Pengganti obspy Client. `behaviour[channel]` = "ok" | "nodata" |
    "error". Mencatat panggilan, jumlah download paralel maksimum, dan
    jumlah koneksi DB yang sedang dipinjam saat download berlangsung.
    """

    def __init__(self):
        self.reset()

    def reset(self):
        self.behaviour = {}
        self.channels = ["SHE", "SHN", "SHZ"]
        self.delay = 0.0
        self.calls = []
        self.active = 0
        self.max_active = 0
        self.db_checked_out_during_download = []
        self._lock = threading.Lock()

    def get_waveforms(self, network, station, location, channel,
                      starttime, endtime):
        with self._lock:
            self.calls.append((network, station, channel,
                               str(starttime), str(endtime)))
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.db_checked_out_during_download.append(
                database.engine.pool.checkedout()
            )
        try:
            if self.delay:
                time.sleep(self.delay)
            mode = self.behaviour.get(channel, "ok")
            if mode == "nodata":
                raise FDSNNoDataException("No data")
            if mode == "error":
                raise ConnectionError("simulated network failure")
            npts = int(round((endtime - starttime) * SAMPLING_RATE))
            # Data deterministik dari waktu absolut: window yang di-download
            # terpisah tetap menyambung mulus.
            t0 = int(round(starttime.timestamp * SAMPLING_RATE))
            data = ((np.arange(npts) + t0) % 1000).astype(np.int32)
            return Stream([Trace(data=data, header={
                "network": network, "station": station, "location": "",
                "channel": channel, "sampling_rate": SAMPLING_RATE,
                "starttime": starttime,
            })])
        finally:
            with self._lock:
                self.active -= 1

    def get_stations(self, network, station, location="*", channel="*",
                     starttime=None, endtime=None, level="channel"):
        channels = [
            Channel(code=code, location_code="", latitude=0, longitude=0,
                    elevation=0, depth=0)
            for code in self.channels
        ]
        return Inventory(networks=[Network(code=network, stations=[
            Station(code=station, latitude=0, longitude=0, elevation=0,
                    channels=channels)
        ])], source="test")


FAKE = FakeFdsnClient()
waveform_service.client = FAKE
inventory_service.client = FAKE


@pytest.fixture(autouse=True)
def clean_state():
    """Setiap test mulai dari cache & DB kosong."""
    from app.services.ttl_cache import (
        hvsr_cache, live_window_cache, no_data_cache, psd_cache,
        spectrogram_cache,
    )

    FAKE.reset()
    for cache in (live_window_cache, no_data_cache, psd_cache,
                  spectrogram_cache, hvsr_cache):
        cache.clear()
    with database.SessionLocal() as db:
        db.query(WaveformRecord).delete()
        db.commit()
    shutil.rmtree(storage.STORAGE_DIR, ignore_errors=True)
    yield


@pytest.fixture
def db():
    session = database.SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture(scope="session")
def client():
    from fastapi.testclient import TestClient
    from app.main import app

    return TestClient(app, raise_server_exceptions=False)


# Hari yang sudah lama lewat (settled -> boleh masuk cache permanen).
PAST_DAY = UTCDateTime(2026, 1, 10)


def iso(t):
    return UTCDateTime(t).strftime("%Y-%m-%dT%H:%M:%S")


def pytest_sessionfinish(session, exitstatus):
    database.engine.dispose()
    shutil.rmtree(_TMP, ignore_errors=True)
