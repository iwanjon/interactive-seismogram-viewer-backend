import logging
import os

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from app.core.logging_config import setup_logging
from app.core.config import MAX_STATIONXML_BYTES, MAX_UPLOAD_BYTES
from app.services.waveform_service import (
    RequestTooLargeError,
    WaveformDownloadError,
    WaveformNoDataError,
)
from app.routers.stations import router as station_router
from app.routers.waveform import router as waveform_router
from app.routers.processing import router as processing_router
from app.routers.upload import router as upload_router
from app.routers.spectrogram import router as spectrogram_router
from app.routers.download import router as download_router
from app.routers.psd import router as psd_router
from app.routers.hvsr import router as hvsr_router


setup_logging()

logger = logging.getLogger(__name__)

app = FastAPI(
    title="Interactive Seismogram Viewer API",
    version="0.1.0",
)

# app.add_middleware(
#     CORSMiddleware,
#     allow_origins=[
#         "http://localhost:5173",
#         "http://127.0.0.1:5173",
#         "http://localhost:5174",
#         "http://127.0.0.1:5174",
#     ],
#     allow_credentials=True,
#     allow_methods=["*"],
#     allow_headers=["*"],
#     expose_headers=["Content-Disposition"],
# )


# Read from .env and split by comma, with a fallback just in case
cors_origins_str = os.getenv(
    "CORS_ORIGINS", 
    "http://localhost:5173,http://127.0.0.1:5173,http://localhost:5174,http://127.0.0.1:5174"
)
origins = [origin.strip() for origin in cors_origins_str.split(",")]

# JSON waveform ~4-5 MB per trace (jutaan karakter timestamp) -> ~0.6 MB
# setelah gzip. Ditambahkan SEBELUM CORS agar CORS tetap lapisan terluar.
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition"],
)


app.include_router(station_router)
app.include_router(waveform_router)
app.include_router(processing_router)
app.include_router(upload_router)
app.include_router(spectrogram_router)
app.include_router(download_router)
app.include_router(psd_router)
app.include_router(hvsr_router)


@app.middleware("http")
async def reject_oversized_uploads(request: Request, call_next):
    """
    Tolak upload yang jelas terlalu besar dari header Content-Length,
    SEBELUM body dibaca/ditulis ke disk sementara. (Pengecekan per-chunk
    di router tetap berlaku untuk request tanpa Content-Length.)
    """
    if request.method == "POST" and request.url.path.startswith(
        "/api/upload"
    ):
        declared = request.headers.get("content-length")
        limit = max(MAX_UPLOAD_BYTES, MAX_STATIONXML_BYTES) + 1_000_000
        if declared and declared.isdigit() and int(declared) > limit:
            return JSONResponse(
                status_code=413,
                content={
                    "detail": (
                        "File terlalu besar (maksimum "
                        f"{limit / 1e6:.0f} MB). Batas diatur lewat "
                        "MAX_UPLOAD_BYTES di .env."
                    )
                },
            )
    return await call_next(request)


@app.exception_handler(RequestTooLargeError)
async def request_too_large_handler(
    request: Request, exc: RequestTooLargeError
):
    """Request melebihi batas yang dikonfigurasi -> 400 dengan pesan jelas."""
    return JSONResponse(status_code=400, content={"detail": str(exc)})


@app.exception_handler(WaveformNoDataError)
async def waveform_no_data_handler(request: Request, exc: WaveformNoDataError):
    """Server FDSN menjawab 'tidak ada data' -> 404 (bukan 500)."""
    return JSONResponse(status_code=404, content={"detail": str(exc)})


@app.exception_handler(WaveformDownloadError)
async def waveform_download_handler(request: Request, exc: WaveformDownloadError):
    """Download dari server FDSN gagal (auth/timeout/koneksi) -> 502."""
    logger.error(
        "Upstream FDSN error %s %s: %s",
        request.method, request.url.path, exc,
    )
    return JSONResponse(status_code=502, content={"detail": str(exc)})


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """
    Log exception tak terduga (500). Detail internal (SQL, path, dsb)
    hanya masuk log backend — TIDAK dikirim ke client.
    """
    logger.exception(
        "Unhandled error %s %s: %s",
        request.method,
        request.url.path,
        exc,
    )
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error. See backend log."},
    )


@app.on_event("startup")
async def startup_processing_cache_sweep():
    import asyncio

    from app.core.config import PROCESSING_SWEEP_INTERVAL_SECONDS
    from app.services.processing_cache import processing_cache
    from app.services.upload_storage import sweep_sessions
    from app.services.ttl_cache import (
        psd_cache,
        spectrogram_cache,
        hvsr_cache,
        live_window_cache,
        no_data_cache,
    )

    async def sweep_loop():
        while True:
            await asyncio.sleep(PROCESSING_SWEEP_INTERVAL_SECONDS)
            # Satu error sweep tidak boleh mematikan task ini selamanya
            # (cache akan tumbuh tanpa dibersihkan).
            try:
                removed = processing_cache.sweep()
                if removed:
                    logger.info(
                        "[CACHE SWEEP] Removed %d expired entries",
                        removed,
                    )
                removed_psd = psd_cache.sweep()
                removed_spec = spectrogram_cache.sweep()
                removed_hvsr = hvsr_cache.sweep()
                live_window_cache.sweep()
                no_data_cache.sweep()
                expired_sessions = sweep_sessions()
                if expired_sessions:
                    logger.info(
                        "[CACHE SWEEP] Removed %d idle upload sessions",
                        expired_sessions,
                    )
                if removed_psd or removed_spec or removed_hvsr:
                    logger.info(
                        "[CACHE SWEEP] Removed PSD=%d spectrogram=%d "
                        "hvsr=%d",
                        removed_psd,
                        removed_spec,
                        removed_hvsr,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("[CACHE SWEEP] Error — lanjut siklus berikut")

    asyncio.create_task(sweep_loop())


@app.on_event("startup")
async def startup_hourly_cache_cleanup():
    import asyncio
    from datetime import datetime, timedelta

    from app.core.config import HOURLY_CACHE_CLEAR_TIME
    from app.core.config import CACHE_CLEANUP_RETRY_SECONDS
    from app.services.waveform_storage_service import (
        get_last_cleanup_date,
        run_waveform_cache_cleanup,
        set_last_cleanup_date,
    )

    clear_hour, clear_minute = map(
        int, HOURLY_CACHE_CLEAR_TIME.split(":")
    )

    def next_clear_time(from_time):
        """Waktu scheduled cleanup berikutnya setelah from_time."""
        candidate = from_time.replace(
            hour=clear_hour,
            minute=clear_minute,
            second=0,
            microsecond=0,
        )
        if candidate <= from_time:
            candidate += timedelta(days=1)
        return candidate

    async def cleanup_loop():
        while True:
            try:
                last_cleanup = get_last_cleanup_date()
                today_start = datetime.now().replace(
                    hour=0, minute=0, second=0, microsecond=0
                )

                if (
                    last_cleanup is None
                    or last_cleanup < today_start
                ):
                    logger.info(
                        "[CACHE CLEANUP] Running missed daily cleanup"
                    )
                    deleted_files, deleted_rows = (
                        run_waveform_cache_cleanup()
                    )
                    set_last_cleanup_date()
                    logger.info(
                        "[CACHE CLEANUP] Removed %d files",
                        deleted_files,
                    )
                    logger.info(
                        "[CACHE CLEANUP] Removed %d database records",
                        deleted_rows,
                    )
                    logger.info("[CACHE CLEANUP] Completed")
                else:
                    logger.info(
                        "[CACHE CLEANUP] Daily cleanup "
                        "already done, skipping"
                    )

                # Hitung waktu menuju scheduled cleanup
                # berikutnya, bukan polling per detik.
                now = datetime.now()
                next_cleanup = next_clear_time(now)
                wait_seconds = (
                    next_cleanup - now
                ).total_seconds()

                logger.info(
                    "[CACHE CLEANUP] Next cleanup at %s",
                    next_cleanup.strftime("%Y-%m-%d %H:%M"),
                )
                await asyncio.sleep(wait_seconds)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "[CACHE CLEANUP] Error — retry in 1 hour"
                )
                await asyncio.sleep(CACHE_CLEANUP_RETRY_SECONDS)

    asyncio.create_task(cleanup_loop())


@app.get("/")
def root():
    return {
        "message": "Interactive Seismogram Viewer API"
    }


@app.get("/health")
def health():
    return {
        "status": "ok"
    }
