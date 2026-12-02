"""Timestamp (P1), spectrogram besar (P4), seleksi trace (P5/refactor),
station CSV (P8), middleware & keamanan HTTP (S7, P8)."""
import io
import random

import numpy as np
import pytest
from matplotlib import mlab
from obspy import Stream, Trace, UTCDateTime

from app.services.trace_selection import matching_traces, select_trace
from app.services.waveform_service import _iso_timestamps
from conftest import PAST_DAY, iso


# --- P1 ---------------------------------------------------------------------

@pytest.mark.parametrize("sr", [100.0, 40.0, 20.0, 1.0, 33.333, 0.1])
def test_iso_timestamps_identical_to_obspy(sr):
    rng = random.Random(sr)
    for _ in range(20):
        ns = rng.randint(1_600_000_000, 1_800_000_000) * 10**9 + rng.choice(
            [0, 500, 1500, 999_500, rng.randint(0, 10**9 - 1)]
        )
        start = UTCDateTime(ns=ns)
        offsets = np.arange(2000, dtype=float) / sr
        expected = [(start + t).isoformat() for t in offsets]
        assert _iso_timestamps(start, offsets) == expected


# --- P4 ---------------------------------------------------------------------

def test_reduced_spectrogram_matches_full_computation(monkeypatch):
    """Potongan kolom + reduksi baris == reduksi dari hasil penuh ObsPy."""
    import matplotlib.pyplot as plt
    from obspy.imaging.spectrogram import _nearest_pow_2

    import app.routers.spectrogram as spec

    rng = np.random.default_rng(0)
    sr = 100.0
    data = rng.normal(size=200_000)
    trace = Trace(data=data, header={"sampling_rate": sr})
    wlen = max(len(data) / sr / 1000.0, 128.0 / sr)

    monkeypatch.setattr(spec, "_CHUNK_CELLS", 50_000)  # paksa banyak potongan
    captured = {}
    fig, ax = plt.subplots()
    original_imshow = ax.imshow

    def capture(image, **kwargs):
        captured["image"], captured["kwargs"] = image, kwargs
        return original_imshow(image, **kwargs)

    ax.imshow = capture
    spec._render_reduced_spectrogram(ax, trace, wlen)
    plt.close(fig)

    nfft = int(_nearest_pow_2(wlen * sr))
    full, _, _ = mlab.specgram(
        data - data.mean(), Fs=sr, NFFT=nfft, pad_to=8 * nfft,
        noverlap=int(nfft * 0.5),
    )
    full_db = 10 * np.log10(full[1:, :])
    factor = int(np.ceil(full_db.shape[0] / spec._REDUCED_FREQ_ROWS))
    reference = np.maximum.reduceat(
        full_db, np.arange(0, full_db.shape[0], factor), axis=0
    )

    np.testing.assert_allclose(
        np.flipud(captured["image"]), reference, rtol=1e-5, atol=1e-4
    )
    assert captured["kwargs"]["vmin"] == pytest.approx(full_db.min())
    assert captured["kwargs"]["vmax"] == pytest.approx(full_db.max())


def test_small_spectrogram_keeps_obspy_path():
    import app.routers.spectrogram as spec

    one_hour = Trace(data=np.zeros(360_000), header={"sampling_rate": 100.0})
    one_day = Trace(data=np.zeros(8_640_000), header={"sampling_rate": 100.0})
    assert not spec._needs_reduced_spectrogram(one_hour, 3.6)
    assert spec._needs_reduced_spectrogram(one_day, 86.4)


def test_spectrogram_endpoint_large_range(client):
    response = client.get("/api/spectrogram", params={
        "network": "IA", "station": "AAI", "location": "*",
        "channel": "SHZ",
        "start_time": iso(PAST_DAY), "end_time": iso(PAST_DAY + 86400),
    })
    assert response.status_code == 200
    assert response.json()["spectrogram"].startswith("iVBOR")  # PNG


# --- Seleksi trace ----------------------------------------------------------

def _trace(net, sta, loc, cha):
    return Trace(data=np.zeros(10), header={
        "network": net, "station": sta, "location": loc, "channel": cha,
    })


def test_select_trace_rules():
    stream = Stream([
        _trace("IA", "AAI", "", "SHZ"),
        _trace("IA", "BBJI", "00", "SHZ"),
        _trace("IA", "BBJI", "00", " HNZ "),
    ])
    assert select_trace(stream, None, None, None, "SHZ") is stream[0]
    assert select_trace(stream, "*", "BBJI", "*", "SHZ") is stream[1]
    assert select_trace(stream, "IA", "AAI", "--", "SHZ") is stream[0]
    assert select_trace(stream, "IA", "AAI", "", "SHZ") is stream[0]
    assert select_trace(stream, "IA", "BBJI", "10", "SHZ") is None
    assert select_trace(stream, "IA", "BBJI", "00", "HNZ") is None
    assert select_trace(
        stream, "IA", "BBJI", "00", "HNZ", strip_channel=True
    ) is stream[2]
    assert matching_traces(stream, None, None, "*", "SHZ") == [
        stream[0], stream[1],
    ]


# --- P8: station CSV --------------------------------------------------------

def test_station_list_cached_and_unchanged(client):
    import pandas as pd

    from app.core.config import STATION_CSV

    df = pd.read_csv(STATION_CSV)[["net", "kode_stasiun"]].dropna()
    expected = df.sort_values("kode_stasiun").to_dict(orient="records")

    first = client.get("/api/stations").json()
    first[0]["net"] = "CHANGED"  # mengubah hasil tidak merusak cache
    assert client.get("/api/stations").json() == expected


# --- HTTP: docs, CORS, gzip, upload limit -----------------------------------

def test_api_docs_disabled_by_config(client):
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404


def test_cors_does_not_allow_credentials(client):
    response = client.get(
        "/health", headers={"Origin": "http://localhost:5173"}
    )
    assert response.headers["access-control-allow-origin"] == (
        "http://localhost:5173"
    )
    assert "access-control-allow-credentials" not in response.headers


def test_json_is_gzipped_but_miniseed_is_not(client):
    params = {
        "network": "IA", "station": "AAI", "location": "*",
        "channel": "SHZ",
        "start_time": iso(PAST_DAY), "end_time": iso(PAST_DAY + 3600),
    }
    waveform = client.get("/api/waveform", params=params,
                          headers={"Accept-Encoding": "gzip"})
    assert waveform.headers.get("content-encoding") == "gzip"

    export = client.post(
        "/api/download/miniseed",
        json={"source": "fdsn", "network": "IA", "stations": ["AAI"],
              "channels": ["SHZ"], "start_time": params["start_time"],
              "end_time": params["end_time"]},
        headers={"Accept-Encoding": "gzip"},
    )
    assert export.status_code == 200
    assert "content-encoding" not in export.headers
    assert len(export.content) > 1000


def test_oversized_upload_rejected_before_reading(client):
    body = b"x" * 3_100_000  # > MAX_UPLOAD_BYTES (2 MB) + 1 MB
    response = client.post(
        "/api/upload/miniseed",
        files={"file": ("big.mseed", io.BytesIO(body))},
    )
    assert response.status_code == 413


def test_export_missing_session_is_404(client):
    response = client.post("/api/download/miniseed", json={
        "source": "local", "session_id": "does-not-exist",
        "channels": ["SHZ"],
    })
    assert response.status_code == 404


def test_log_messages_are_single_line():
    import logging

    from app.core.logging_config import _SingleLineFormatter

    record = logging.LogRecord(
        "x", logging.INFO, __file__, 1, "Load %s", ("AAI\nFAKE ERROR",), None
    )
    assert "\n" not in _SingleLineFormatter("%(message)s").format(record)
