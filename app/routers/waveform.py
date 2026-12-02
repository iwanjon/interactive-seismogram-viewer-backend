import logging

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from obspy.clients.fdsn.header import FDSNNoDataException

from app.services.inventory_service import (
    get_available_channels,
)
from app.services.waveform_service import (
    stream_to_json,
    WaveformDownloadError,
    WaveformNoDataError,
)

# Detail 500 hanya ke log backend, tidak ke client.
INTERNAL_ERROR_DETAIL = "Internal server error. See backend log."

from app.services.waveform_provider_service import (
    get_waveform,
    check_waveform_availability,
)
from app.services.persistent_instrument_response_cache import (
    preload_instrument_response,
)
from sqlalchemy.orm import Session

from app.core.database import get_db

logger = logging.getLogger(__name__)



router = APIRouter(
    prefix="/api",
    tags=["Waveform"]
)


@router.get("/waveform")
def get_waveform_endpoint(
    network: str,
    station: str,
    location: str,
    channel: str,
    start_time: str,
    end_time: str,
    max_points: int | None = Query(default=None, ge=1, le=1_000_000),
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db),
):
    try:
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
        if background_tasks is not None:
            background_tasks.add_task(
                preload_instrument_response,
                network,
                station,
            )

        return {
            **stream_to_json(
                stream=stream,
                station=station,
                max_points=max_points,
            ),
            "source": source,
        }

    except WaveformNoDataError as error:
        logger.exception(
            "Waveform no data %s.%s %s %s -> %s",
            network, station, channel, start_time, end_time,
        )
        raise HTTPException(
            status_code=404,
            detail=str(error),
        )

    except ValueError as error:
        logger.exception(
            "Invalid waveform request %s.%s %s %s -> %s",
            network, station, channel, start_time, end_time,
        )
        raise HTTPException(
            status_code=400,
            detail=str(error),
        )
    except WaveformDownloadError as error:
        raise HTTPException(
            status_code=502,
            detail=str(error),
        )
    except Exception:
        logger.exception(
            "Failed to load waveform %s.%s %s %s -> %s",
            network, station, channel, start_time, end_time,
        )
        raise HTTPException(
            status_code=500,
            detail=INTERNAL_ERROR_DETAIL,
        )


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
    try:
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
    except ValueError as error:
        logger.exception(
            "Invalid waveform status request %s.%s %s %s -> %s",
            network, station, channel, start_time, end_time,
        )
        raise HTTPException(
            status_code=400,
            detail=str(error),
        )
    except Exception:
        logger.exception(
            "Failed to check waveform status %s.%s %s %s -> %s",
            network, station, channel, start_time, end_time,
        )
        raise HTTPException(
            status_code=500,
            detail=INTERNAL_ERROR_DETAIL,
        )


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
    try:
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
    except WaveformNoDataError as error:
        logger.exception(
            "Waveform download no data %s.%s %s %s -> %s",
            network, station, channel, start_time, end_time,
        )
        raise HTTPException(
            status_code=404,
            detail=str(error),
        )
    except ValueError as error:
        logger.exception(
            "Invalid waveform download request %s.%s %s %s -> %s",
            network, station, channel, start_time, end_time,
        )
        raise HTTPException(
            status_code=400,
            detail=str(error),
        )
    except WaveformDownloadError as error:
        raise HTTPException(
            status_code=502,
            detail=str(error),
        )
    except Exception:
        logger.exception(
            "Failed to download waveform %s.%s %s %s -> %s",
            network, station, channel, start_time, end_time,
        )
        raise HTTPException(
            status_code=500,
            detail=INTERNAL_ERROR_DETAIL,
        )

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

        return {
            "channels": channels
        }

    except FDSNNoDataException:
        return {
            "channels": []
        }
    except Exception:
        logger.exception(
            "Failed to get channels %s.%s", network, station
        )
        raise HTTPException(
            status_code=502,
            detail="Server waveform (FDSN) tidak dapat dihubungi.",
        )