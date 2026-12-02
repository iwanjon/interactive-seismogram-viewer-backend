"""Waveform: validasi kode (S2), download paralel (P2), koneksi DB (P3),
pemetaan error terpusat, dan perilaku wildcard."""
import time

import numpy as np
import pytest
from obspy import UTCDateTime

from app.services.waveform_provider_service import get_waveform
from app.services.waveform_service import (
    WaveformDownloadError,
    WaveformNoDataError,
)
from conftest import FAKE, PAST_DAY, iso


def _params(**overrides):
    params = {
        "network": "IA", "station": "AAI", "location": "*",
        "channel": "SHZ",
        "start_time": iso(PAST_DAY + 3600),
        "end_time": iso(PAST_DAY + 2 * 3600),
    }
    params.update(overrides)
    return params


# --- S2: kode network/station ---------------------------------------------

@pytest.mark.parametrize("field,value", [
    ("station", "*"),
    ("station", "AA?"),
    ("station", "AAI,BBJI"),
    ("station", "TOOLONG"),
    ("network", "*"),
    ("network", "IA,GE"),
    ("channel", "SHZ,HNZ"),
    ("location", "0,1"),
])
def test_wildcard_or_list_codes_rejected(client, field, value):
    response = client.get("/api/waveform", params=_params(**{field: value}))
    assert response.status_code == 400
    assert field in response.json()["detail"]
    assert FAKE.calls == []  # tidak ada request ke server FDSN


def test_station_info_wildcard_rejected(client):
    response = client.get(
        "/api/station-info", params={"network": "IA", "station": "*"}
    )
    assert response.status_code == 400


def test_channel_and_location_wildcards_still_allowed(client):
    response = client.get(
        "/api/waveform", params=_params(channel="SH*", location="*")
    )
    assert response.status_code == 200
    assert {t["channel"] for t in response.json()["traces"]} == {
        "SHE", "SHN", "SHZ",
    }


# --- P2 / P3: download paralel, koneksi DB dilepas -------------------------

def test_windows_download_in_parallel_and_match_sequential(db):
    FAKE.delay = 0.3
    start, end = PAST_DAY, PAST_DAY + 6 * 3600  # 6 window x 0.3 s

    t = time.perf_counter()
    stream = get_waveform(db, "IA", "AAI", "*", "SHZ", iso(start), iso(end))
    elapsed = time.perf_counter() - t

    assert len(FAKE.calls) == 6
    assert FAKE.max_active > 1
    assert elapsed < 6 * 0.3 * 0.6, elapsed  # jauh di bawah sekuensial
    # Hasil tetap satu trace kontinu, sampel sama persis.
    assert len(stream) == 1
    trace = stream[0]
    assert trace.stats.starttime == start
    assert trace.stats.npts == int(6 * 3600 * 20)
    t0 = int(round(start.timestamp * 20))
    expected = (np.arange(trace.stats.npts) + t0) % 1000
    assert (np.asarray(trace.data) == expected).all()


def test_wildcard_channels_download_in_parallel(db):
    FAKE.delay = 0.3
    t = time.perf_counter()
    stream = get_waveform(
        db, "IA", "AAI", "*", "*",
        iso(PAST_DAY), iso(PAST_DAY + 2 * 3600),
    )
    elapsed = time.perf_counter() - t
    assert [tr.stats.channel for tr in stream] == ["SHE", "SHN", "SHZ"]
    assert len(FAKE.calls) == 6
    assert elapsed < 6 * 0.3 * 0.6, elapsed


def test_db_connection_released_while_downloading(db):
    get_waveform(db, "IA", "AAI", "*", "SHZ",
                 iso(PAST_DAY), iso(PAST_DAY + 3 * 3600))
    assert FAKE.db_checked_out_during_download
    assert set(FAKE.db_checked_out_during_download) == {0}


def test_second_load_is_cache_hit(client):
    first = client.get("/api/waveform", params=_params())
    calls = len(FAKE.calls)
    second = client.get("/api/waveform", params=_params())
    assert first.json()["source"] == "download"
    assert second.json()["source"] == "cache"
    assert len(FAKE.calls) == calls
    assert first.json()["traces"] == second.json()["traces"]


# --- Wildcard partial / error semantics (tidak berubah) --------------------

def test_wildcard_partial_when_some_channels_fail(db):
    FAKE.behaviour = {"SHE": "nodata", "SHN": "error"}
    stream = get_waveform(db, "IA", "AAI", "*", "*",
                          iso(PAST_DAY), iso(PAST_DAY + 3600))
    assert [tr.stats.channel for tr in stream] == ["SHZ"]


def test_wildcard_all_failed_reports_download_error(db):
    FAKE.behaviour = {"SHE": "nodata", "SHN": "error", "SHZ": "nodata"}
    with pytest.raises(WaveformDownloadError):
        get_waveform(db, "IA", "AAI", "*", "*",
                     iso(PAST_DAY), iso(PAST_DAY + 3600))


def test_wildcard_all_nodata_reports_no_data(db):
    FAKE.behaviour = {c: "nodata" for c in ("SHE", "SHN", "SHZ")}
    with pytest.raises(WaveformNoDataError):
        get_waveform(db, "IA", "AAI", "*", "*",
                     iso(PAST_DAY), iso(PAST_DAY + 3600))


# --- Pemetaan error HTTP terpusat ------------------------------------------

def test_error_mapping(client):
    assert client.get(
        "/api/waveform", params=_params(start_time="not-a-date")
    ).status_code == 400
    assert client.get(
        "/api/waveform",
        params=_params(end_time=iso(PAST_DAY + 3 * 86400)),
    ).status_code == 400  # melebihi MAX_REQUEST_DURATION_SECONDS

    FAKE.behaviour = {"SHZ": "nodata"}
    assert client.get("/api/waveform", params=_params()).status_code == 404

    FAKE.behaviour = {"SHZ": "error"}
    response = client.get(
        "/api/waveform", params=_params(start_time=iso(PAST_DAY + 7200),
                                        end_time=iso(PAST_DAY + 10800)),
    )
    assert response.status_code == 502
    assert "FDSN" in response.json()["detail"]


def test_unexpected_error_is_generic_500(client, monkeypatch):
    import app.routers.waveform as router

    def boom(**_):
        raise RuntimeError("secret internal detail /path/to/db")

    monkeypatch.setattr(router, "get_waveform", boom)
    response = client.get("/api/waveform", params=_params())
    assert response.status_code == 500
    assert "secret" not in response.text


def test_status_endpoint(client):
    assert client.get(
        "/api/waveform/status", params=_params()
    ).json() == {"download_needed": True}
    client.post("/api/waveform/download", params=_params())
    assert client.get(
        "/api/waveform/status", params=_params()
    ).json() == {"download_needed": False}


def test_partial_window_kept_in_ram_only(db):
    from app.models.waveform import WaveformRecord

    stream = get_waveform(
        db, "IA", "AAI", "*", "SHZ",
        iso(PAST_DAY + 600), iso(PAST_DAY + 900),
    )
    assert stream[0].stats.npts == 300 * 20
    assert FAKE.calls[0][3] == str(UTCDateTime(PAST_DAY + 600))
    assert db.query(WaveformRecord).count() == 0
