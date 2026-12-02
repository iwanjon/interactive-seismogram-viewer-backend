import logging

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from obspy.clients.fdsn.header import FDSNNoDataException
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.services.inventory_service import get_available_channels
from app.services.persistent_instrument_response_cache import (
    preload_instrument_response,
)
from app.services.waveform_provider_service import (
    check_waveform_availability,
    get_waveform,
)
from app.services.waveform_service import stream_to_json

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["Waveform"])

# Error dipetakan terpusat di app.main:
#   ValueError -> 400, WaveformNoDataError -> 404,
#   WaveformDownloadError -> 502, lainnya -> 500 (detail hanya di log).


@router.get("/waveform")
def get_waveform_endpoint(
    network: str,
    station: str,
    location: str,
    channel: str,
    start_time: str,
    end_time: str,
    background_tasks: BackgroundTasks,
    max_points: int | None = Query(default=None, ge=1, le=1_000_000),
    db: Session = Depends(get_db),
):
    logger.info(
        "Load waveform %s.%s %s %s -> %s",
        network, station, channel, start_time, end_time,
    )
    stream, source = get_waveform(
        db=db,
        network=network,
        station=station,
        location=location,
        channel=channel,
        start_time=start_time,
        end_time=end_time,
        with_source=True,
    )

    # Preload Instrument Response (per station) di background agar
    # Instrument Correction berikutnya tidak menunggu FDSN. Best-effort:
    # kegagalan tidak memengaruhi response waveform.
    background_tasks.add_task(preload_instrument_response, network, station)

    return {
        **stream_to_json(
            stream=stream,
            station=station,
            max_points=max_points,
        ),
        "source": source,
    }


@router.get("/waveform/status")
def get_waveform_status(
    network: str,
    station: str,
    location: str,
    channel: str,
    start_time: str,
    end_time: str,
    db: Session = Depends(get_db),
):
    """
    Cek kelengkapan cache untuk request waveform — read-only, tanpa
    download. Dipakai frontend untuk memilih pesan loading:
    cache lengkap → "Loading waveform...", perlu download →
    "Downloading waveform from BMKG...".
    """
    available = check_waveform_availability(
        db=db,
        network=network,
        station=station,
        location=location,
        channel=channel,
        start_time=start_time,
        end_time=end_time,
    )
    return {"download_needed": not available}


@router.post("/waveform/download")
def download_waveform_endpoint(
    network: str,
    station: str,
    location: str,
    channel: str,
    start_time: str,
    end_time: str,
    db: Session = Depends(get_db),
):
    """
    Populasi cache: download window yang hilang dari BMKG lalu simpan,
    tanpa mengembalikan data waveform. Dipanggil frontend sebagai fase
    download terpisah; request load berikutnya akan menjadi cache hit
    (tidak ada double download).
    """
    _, source = get_waveform(
        db=db,
        network=network,
        station=station,
        location=location,
        channel=channel,
        start_time=start_time,
        end_time=end_time,
        with_source=True,
    )
    return {"downloaded": source == "download"}


@router.get("/channels")
def get_channels(
    network: str,
    station: str,
    start_time: str,
    end_time: str,
):
    try:
        channels = get_available_channels(
            network=network,
            station=station,
            start_time=start_time,
            end_time=end_time,
        )
        return {"channels": channels}
    except FDSNNoDataException:
        return {"channels": []}
    except ValueError:
        # Kode network/station atau waktu tidak valid -> 400 (app.main).
        raise
    except Exception:
        logger.exception("Failed to get channels %s.%s", network, station)
        raise HTTPException(
            status_code=502,
            detail="Server waveform (FDSN) tidak dapat dihubungi.",
        )
