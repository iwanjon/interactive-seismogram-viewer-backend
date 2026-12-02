import logging
import math
import socket
import threading
import time
import urllib.error

import numpy as np
from obspy import UTCDateTime
from obspy.clients.fdsn.header import (
    FDSNNoDataException,
    FDSNTimeoutException,
)
from app.core.fdsn_client import client
from app.core.config import (
    MAX_CONCURRENT_DOWNLOADS,
    MAX_DISPLAY_POINTS,
    MAX_DOWNLOAD_ATTEMPTS,
    RETRY_DELAY_SECONDS,
)
from app.models.processing import TraceResponse

logger = logging.getLogger(__name__)

_DOWNLOAD_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT_DOWNLOADS)


class WaveformNoDataError(Exception):
    pass


class RequestTooLargeError(ValueError):
    """
    Request melebihi batas yang dikonfigurasi (mis. rentang waktu).
    Subclass ValueError agar router yang sudah menangkap ValueError
    otomatis menjawab 400 dengan pesan ini.
    """


class WaveformDownloadError(Exception):
    """
    Download dari server FDSN GAGAL (auth, timeout, koneksi, server error)
    — berbeda dari WaveformNoDataError (server menjawab "tidak ada data").
    Pesannya aman ditampilkan ke user (tanpa detail internal); router
    memetakannya ke HTTP 502.
    """


# Error transient yang layak dicoba ulang: timeout dan
# kegagalan koneksi/network. FDSNNoDataException TIDAK
# termasuk — data memang tidak tersedia, retry tidak berguna.
try:
    import requests

    _REQUESTS_RETRYABLE = (
        requests.exceptions.ConnectionError,
        requests.exceptions.Timeout,
        requests.exceptions.ProxyError,
        requests.exceptions.SSLError,
    )
except ImportError:
    _REQUESTS_RETRYABLE = ()

RETRYABLE_ERRORS = (
    FDSNTimeoutException,
    TimeoutError,
    socket.timeout,
    ConnectionError,
    urllib.error.URLError,
    *_REQUESTS_RETRYABLE,
)

# Maksimal 3 attempt total (1 percobaan + 2 retry) — configurable.
# MAX_DOWNLOAD_ATTEMPTS / RETRY_DELAY_SECONDS dibaca dari config.


def download_waveform(
    network,
    station,
    location,
    channel,
    start_time,
    end_time,
):
    starttime = UTCDateTime(start_time)
    endtime = UTCDateTime(end_time)

    if endtime <= starttime:
        raise ValueError(
            "End time must be greater than start time."
        )

    last_exc = None

    for attempt in range(1, MAX_DOWNLOAD_ATTEMPTS + 1):
        try:
            # Batasi jumlah download FDSN paralel (melindungi server FDSN
            # dan threadpool backend dari banjir request).
            with _DOWNLOAD_SLOTS:
                stream = client.get_waveforms(
                    network=network,
                    station=station,
                    location=location,
                    channel=channel,
                    starttime=starttime,
                    endtime=endtime,
                )

            if attempt > 1:
                logger.info(
                    "DOWNLOAD SUCCESS %s.%s %s.%s "
                    "%s -> %s attempt=%d",
                    network, station, location, channel,
                    start_time, end_time, attempt,
                )
            return stream

        except FDSNNoDataException:
            raise WaveformNoDataError(
                f"No waveform data found for "
                f"{network}.{station}.{location}.{channel}"
            )

        except RETRYABLE_ERRORS as exc:
            last_exc = exc
            logger.warning(
                "DOWNLOAD RETRY %s.%s %s.%s "
                "%s -> %s attempt=%d/%d reason=%s",
                network, station, location, channel,
                start_time, end_time,
                attempt, MAX_DOWNLOAD_ATTEMPTS,
                type(exc).__name__,
            )
            if attempt < MAX_DOWNLOAD_ATTEMPTS:
                time.sleep(RETRY_DELAY_SECONDS)

        except Exception:
            logger.exception(
                "DOWNLOAD FAILED %s.%s %s.%s "
                "%s -> %s",
                network, station, location, channel,
                start_time, end_time,
            )
            raise

    # Semua retry habis untuk error transient — propagate
    # exception terakhir supaya caller tahu kegagalan.
    logger.error(
        "DOWNLOAD FAILED (retry habis) %s.%s %s.%s "
        "%s -> %s reason=%s",
        network, station, location, channel,
        start_time, end_time,
        type(last_exc).__name__ if last_exc else "unknown",
    )
    raise last_exc

def _decimate_temporal(data, decimation_factor, num_buckets):
    """
    Temporal-order Min/Max decimation — memilih sampel asli
    pada posisi argmin & argmax setiap bucket, lalu mengurutkan
    hasilnya berdasarkan urutan waktu asli (bukan bucket).

    Tidak mengambil semua sampel; tidak membuat envelope;
    output adalah subhimpunan yang tersebar di sepanjang trace
    dengan prioritas pada titik-titik dengan amplitudo ekstrem —
    baik positif maupun negatif.

    Seluruhnya vektorisasi NumPy (pad + reshape + argmin/argmax
    + merge-sort) — TIDAK ada loop Python untuk iterasi bucket.
    """
    pad_length = num_buckets * decimation_factor - len(data)

    padded = (
        np.pad(data, (0, pad_length), mode="edge")
        if pad_length > 0
        else data
    )

    buckets = padded.reshape(num_buckets, decimation_factor)

    idx_min = buckets.argmin(axis=1)
    idx_max = buckets.argmax(axis=1)

    offset = np.arange(num_buckets) * decimation_factor

    return np.unique(
        np.sort(
            np.concatenate([offset + idx_min, offset + idx_max])
        )
    )


def _iso_timestamps(starttime, offsets):
    """
    Timestamp ISO untuk setiap offset (detik dari starttime) — hasilnya
    IDENTIK dengan `[(starttime + t).isoformat() for t in offsets]`,
    tetapi divektorisasi NumPy (~10x lebih cepat untuk 150 ribu titik).

    Meniru ObsPy persis:
      UTCDateTime.__add__  : ns = start_ns + int(round(t * 1e9))
      UTCDateTime.datetime : ns dibulatkan (half-even) ke mikrodetik
      datetime.isoformat   : ".ffffff" dihilangkan bila mikrodetik = 0
    """
    if starttime.precision != 6:
        # Presisi non-default: pakai jalur ObsPy asli (jarang terjadi).
        return [(starttime + float(t)).isoformat() for t in offsets]

    offsets = np.asarray(offsets, dtype=np.float64)
    ns = np.int64(starttime.ns) + np.rint(offsets * 1e9).astype(np.int64)

    # round(ns, -3) Python (half-to-even pada bilangan bulat).
    quotient, remainder = np.divmod(ns, 1000)
    round_up = (remainder > 500) | ((remainder == 500) & (quotient % 2 == 1))
    micros = quotient + round_up

    text = micros.astype("datetime64[us]").astype("U26")
    whole_second = micros % 1_000_000 == 0
    if whole_second.any():
        text[whole_second] = text[whole_second].astype("U19")
    return text.tolist()


def trace_to_json(trace, max_points=None):
    """
    Serialize SATU trace ke dict response.

    Time Bucket decimation (temporal-order min/max) hanya
    diterapkan PALING AKHIR, yaitu di titik serialisasi ini —
    SETELAH seluruh operasi matematis (filter/trim) berjalan
    di atas data mentah.

    Trigger: raw_point_count > MAX_DISPLAY_POINTS.
    Target output: `max_points` bucket, masing-masing
    menghasilkan hingga 2 titik (argmin + argmax), sehingga
    output akhir ≈ 2 × max_points ≈ MAX_DISPLAY_POINTS.

    Output SELALU menggunakan format `time[]` + `amplitude[]`,
    baik raw maupun decimated. Decimation adalah
    detail implementasi internal yang tidak mengubah skema
    response.
    """
    # max_points <= 0 dulu menyebabkan ZeroDivisionError (HTTP 500).
    if max_points is not None and max_points < 1:
        raise ValueError("max_points harus >= 1.")

    # Assembly mempertahankan gap sebagai masked array supaya operasi
    # processing dapat split() lebih dulu. Response JSON tidak dapat
    # membawa masked value, jadi hanya pada batas serialisasi gap
    # direpresentasikan sebagai nol tanpa mengubah trace sumber.
    data = (
        np.asarray(trace.data.filled(0))
        if np.ma.isMaskedArray(trace.data)
        else trace.data
    )

    raw_point_count = len(data)

    stats = None

    if raw_point_count > 0:
        stats = {
            "min": float(data.min()),
            "max": float(data.max()),
        }

    # Trigger: raw_point_count > MAX_DISPLAY_POINTS.
    # max_points=None = decimation dimatikan (benchmark).
    should_decimate = (
        max_points is not None
        and raw_point_count > MAX_DISPLAY_POINTS
    )

    trace_fields = {
        "network": trace.stats.network,
        "station": trace.stats.station,
        "location": trace.stats.location,
        "channel": trace.stats.channel,
        "sampling_rate": trace.stats.sampling_rate,

        "decimated": should_decimate,
        "raw_point_count": raw_point_count,
        "requested_max_points": max_points,

        "stats": stats,
    }

    # Unit hasil processing (set oleh Instrument Correction pada
    # trace.stats.units). Frontend bisa menampilkan unit fisik.
    units = getattr(trace.stats, "units", None)
    if units is not None:
        trace_fields["output_unit"] = units.get("output")
        trace_fields["unit_label"] = units.get("type")

    if should_decimate:
        decimation_factor = math.ceil(
            raw_point_count / max_points
        )
        num_buckets = math.ceil(
            raw_point_count / decimation_factor
        )

        selected_indices = _decimate_temporal(
            data,
            decimation_factor,
            num_buckets,
        )

        # trace.times() pada masked trace ikut membawa mask data gap.
        # Saat masked value dijumlahkan dengan starttime, ObsPy dapat
        # menghasilkan NaN pada time[]. Hitung dari indeks sampel agar
        # timestamp tetap kontigu; gap hanya direpresentasikan oleh
        # amplitude 0 pada data serialisasi di atas.
        all_times = (
            np.arange(raw_point_count, dtype=float)
            / trace.stats.sampling_rate
        )

        returned_point_count = len(selected_indices)

        trace_fields.update({
            "time": _iso_timestamps(
                trace.stats.starttime, all_times[selected_indices]
            ),

            "returned_point_count": returned_point_count,

            "amplitude": data[selected_indices].tolist(),
        })

    else:
        trace_fields.update({
            "time": _iso_timestamps(
                trace.stats.starttime,
                np.arange(raw_point_count, dtype=float)
                / trace.stats.sampling_rate,
            ),

            "returned_point_count": raw_point_count,

            "amplitude": data.tolist(),
        })
    return TraceResponse(**trace_fields).model_dump(
        exclude_none=True
    )


def stream_to_json(stream, station, max_points=None):
    """
    Serialize seluruh Stream menjadi response {"station", "traces"}.
    Decimation (kalau `max_points` diisi) diterapkan per trace di
    trace_to_json() - yang selalu berjalan setelah operasi apa pun.
    """
    traces = [
        trace_to_json(trace, max_points)
        for trace in stream
    ]

    return {

        "station": station,

        "traces": traces

    }
