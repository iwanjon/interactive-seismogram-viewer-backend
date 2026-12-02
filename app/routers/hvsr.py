import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from obspy import UTCDateTime

from app.core.database import get_db
from app.core.config import (
    HVSR_WINDOW_SECONDS,
    HVSR_FMIN,
    HVSR_FMAX,
    HVSR_REJECTION_ENABLED,
    HVSR_BOUNDED_PEAK_SEARCH,
)
from app.services.waveform_provider_service import get_waveform
from app.services.hvsr_service import compute_hvsr_result
from app.services.trace_selection import select_trace
from app.services.ttl_cache import make_cache_key, hvsr_cache
from app.services.upload_storage import (
    get_stream as get_upload_stream,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["HVSR"])


def _select_trace(stream, network, station, location, channel):
    """Pilih trace komponen HVSR (spasi pada kode channel diabaikan)."""
    return select_trace(
        stream, network, station, location, channel, strip_channel=True
    )


@router.get("/hvsr")
def get_hvsr(
    network: str = None,
    station: str = None,
    location: str = None,
    channel_n: str = None,
    channel_e: str = None,
    channel_z: str = None,
    start_time: str = None,
    end_time: str = None,
    session_id: str = None,
    trim_start: str = None,
    trim_end: str = None,
    db: Session = Depends(get_db),
):
    """
    Hitung HVSR (Nakamura H/V) dari tiga komponen N/E/Z yang sedang
    ditampilkan (channel konkret, bukan wildcard). Menggunakan RAW
    waveform + trim (konsisten dgn PSD/Spectrogram). Output PNG base64.

    Error dipetakan terpusat di app.main (ValueError -> 400,
    WaveformNoDataError -> 404, WaveformDownloadError -> 502).
    """
    logger.info(
        "HVSR %s.%s [%s, %s, %s] %s -> %s (session=%s)",
        network, station, channel_n, channel_e, channel_z,
        start_time, end_time, session_id,
    )
    components = (channel_n, channel_e, channel_z)

    if session_id:
        stream = get_upload_stream(session_id)
        if stream is None:
            raise HTTPException(404, "Upload session not found.")
        traces = [
            _select_trace(stream, network, station, location, ch)
            for ch in components
        ]
    else:
        traces = [
            _select_trace(
                get_waveform(
                    db=db,
                    network=network,
                    station=station,
                    location=location,
                    channel=ch,
                    start_time=start_time,
                    end_time=end_time,
                ),
                network, station, location, ch,
            )
            for ch in components
        ]

    missing = [
        ch for ch, trace in zip(components, traces) if trace is None
    ]
    if missing:
        raise ValueError(
            "Komponen tidak tersedia untuk HVSR: " + ", ".join(missing)
        )

    if trim_start and trim_end:
        traces = [trace.copy() for trace in traces]
        for trace in traces:
            trace.trim(UTCDateTime(trim_start), UTCDateTime(trim_end))
    n_trace, e_trace, z_trace = traces

    cache_key = make_cache_key(
        network, station, location,
        channel_n, channel_e, channel_z,
        start_time, end_time, trim_start, trim_end, session_id,
        HVSR_WINDOW_SECONDS, HVSR_FMIN, HVSR_FMAX,
        HVSR_REJECTION_ENABLED, HVSR_BOUNDED_PEAK_SEARCH,
    )
    result = hvsr_cache.get(cache_key)
    if result is not None:
        logger.info(
            "HVSR CACHE HIT %s.%s [%s, %s, %s]",
            network, station, channel_n, channel_e, channel_z,
        )
    else:
        result = compute_hvsr_result(
            n_trace, e_trace, z_trace,
            window_seconds=HVSR_WINDOW_SECONDS,
            fmin=HVSR_FMIN,
            fmax=HVSR_FMAX,
            rejection_enabled=HVSR_REJECTION_ENABLED,
        )
        hvsr_cache.put(cache_key, result)
        logger.info(
            "HVSR CACHE PUT %s.%s [%s, %s, %s]",
            network, station, channel_n, channel_e, channel_z,
        )

    return {
        "network": network,
        "station": station,
        "location": location,
        "channels": [channel_n, channel_e, channel_z],
        "hvsr_image": result["image"],
        "meta": result["meta"],
    }
