import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse

from app.core.logging_config import setup_logging
from app.core.config import (
    CACHE_CLEANUP_RETRY_SECONDS,
    CORS_ORIGINS,
    ENABLE_API_DOCS,
    HOURLY_CACHE_CLEAR_TIME,
    MAX_STATIONXML_BYTES,
    MAX_UPLOAD_BYTES,
    PROCESSING_SWEEP_INTERVAL_SECONDS,
)
from app.services.waveform_service import (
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


# ---------------------------------------------------------------------------
# Background tasks (dulu @app.on_event("startup"), kini lifespan)
# ---------------------------------------------------------------------------

async def _sweep_loop():
    """Bersihkan entry cache RAM yang kedaluwarsa secara berkala."""
    from app.services.processing_cache import processing_cache
    from app.services.upload_storage import sweep_sessions
    from app.services.ttl_cache import (
        psd_cache,
        spectrogram_cache,
        hvsr_cache,
        live_window_cache,
        no_data_cache,
    )

    while True:
        await asyncio.sleep(PROCESSING_SWEEP_INTERVAL_SECONDS)
        # Satu error sweep tidak boleh mematikan task ini selamanya
        # (cache akan tumbuh tanpa dibersihkan).
        try:
            removed = processing_cache.sweep()
            if removed:
                logger.info(
                    "[CACHE SWEEP] Removed %d expired entries", removed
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
                    "[CACHE SWEEP] Removed PSD=%d spectrogram=%d hvsr=%d",
                    removed_psd, removed_spec, removed_hvsr,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[CACHE SWEEP] Error — lanjut siklus berikut")


def _next_clear_time(from_time):
    """Waktu scheduled cleanup berikutnya setelah from_time."""
    clear_hour, clear_minute = map(int, HOURLY_CACHE_CLEAR_TIME.split(":"))
    candidate = from_time.replace(
        hour=clear_hour, minute=clear_minute, second=0, microsecond=0,
    )
    if candidate <= from_time:
        candidate += timedelta(days=1)
    return candidate


async def _daily_cleanup_loop():
    """Hapus seluruh cache waveform sekali sehari (HOURLY_CACHE_CLEAR_TIME)."""
    from app.services.waveform_storage_service import (
        get_last_cleanup_date,
        run_waveform_cache_cleanup,
        set_last_cleanup_date,
    )

    while True:
        try:
            last_cleanup = get_last_cleanup_date()
            today_start = datetime.now().replace(
                hour=0, minute=0, second=0, microsecond=0
            )

            if last_cleanup is None or last_cleanup < today_start:
                logger.info("[CACHE CLEANUP] Running missed daily cleanup")
                deleted_files, deleted_rows = run_waveform_cache_cleanup()
                set_last_cleanup_date()
                logger.info("[CACHE CLEANUP] Removed %d files", deleted_files)
                logger.info(
                    "[CACHE CLEANUP] Removed %d database records",
                    deleted_rows,
                )
                logger.info("[CACHE CLEANUP] Completed")
            else:
                logger.info(
                    "[CACHE CLEANUP] Daily cleanup already done, skipping"
                )

            # Tidur sampai jadwal berikutnya, bukan polling per detik.
            now = datetime.now()
            next_cleanup = _next_clear_time(now)
            logger.info(
                "[CACHE CLEANUP] Next cleanup at %s",
                next_cleanup.strftime("%Y-%m-%d %H:%M"),
            )
            await asyncio.sleep((next_cleanup - now).total_seconds())
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[CACHE CLEANUP] Error — retry in 1 hour")
            await asyncio.sleep(CACHE_CLEANUP_RETRY_SECONDS)


@asynccontextmanager
async def lifespan(_app):
    tasks = [
        asyncio.create_task(_sweep_loop()),
        asyncio.create_task(_daily_cleanup_loop()),
    ]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()


app = FastAPI(
    title="Interactive Seismogram Viewer API",
    version="0.1.0",
    lifespan=lifespan,
    # /docs, /redoc, /openapi.json hanya bila ENABLE_API_DOCS=true.
    docs_url="/docs" if ENABLE_API_DOCS else None,
    redoc_url="/redoc" if ENABLE_API_DOCS else None,
    openapi_url="/openapi.json" if ENABLE_API_DOCS else None,
)


# ---------------------------------------------------------------------------
# Middleware
# ---------------------------------------------------------------------------

class UploadSizeLimitMiddleware:
    """
    Tolak upload yang jelas terlalu besar dari header Content-Length,
    SEBELUM body dibaca. Middleware ASGI murni (lebih ringan daripada
    @app.middleware("http") yang membungkus setiap response). Pengecekan
    per-chunk di router tetap berlaku untuk request tanpa Content-Length.
    """

    def __init__(self, app, limit):
        self.app = app
        self.limit = limit

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] == "http"
            and scope["method"] == "POST"
            and scope["path"].startswith("/api/upload")
        ):
            declared = dict(scope["headers"]).get(b"content-length", b"")
            if declared.isdigit() and int(declared) > self.limit:
                response = JSONResponse(
                    status_code=413,
                    content={
                        "detail": (
                            "File terlalu besar (maksimum "
                            f"{self.limit / 1e6:.0f} MB). Batas diatur "
                            "lewat MAX_UPLOAD_BYTES di .env."
                        )
                    },
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


app.add_middleware(
    UploadSizeLimitMiddleware,
    limit=max(MAX_UPLOAD_BYTES, MAX_STATIONXML_BYTES) + 1_000_000,
)

# JSON waveform ~4-5 MB per trace -> ~0.6 MB setelah gzip. MiniSEED sudah
# terkompresi (Steim): gzip hanya membuang CPU, jadi dikecualikan.
# Ditambahkan SEBELUM CORS agar CORS tetap lapisan terluar.
app.add_middleware(
    GZipMiddleware,
    minimum_size=1024,
    compresslevel=5,
    exclude_content_types=("text/event-stream", "application/vnd.fdsn.mseed"),
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    # Frontend tidak memakai cookie/credential; menonaktifkannya membuat
    # browser tidak mengirim cookie lintas origin ke API ini.
    allow_credentials=False,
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


# ---------------------------------------------------------------------------
# Error handling terpusat. Router cukup melempar exception; pemetaan ke
# status HTTP ada di sini (dulu disalin di setiap router).
#   ValueError (termasuk RequestTooLargeError) -> 400
#   WaveformNoDataError                        -> 404
#   WaveformDownloadError                      -> 502
#   lainnya                                    -> 500 (detail hanya di log)
# ---------------------------------------------------------------------------

def _request_label(request):
    return f"{request.method} {request.url.path}?{request.url.query}"


@app.exception_handler(ValueError)
async def value_error_handler(request: Request, exc: ValueError):
    """Input tidak valid / melebihi batas -> 400 dengan pesan jelas."""
    logger.warning("Bad request %s: %s", _request_label(request), exc)
    return JSONResponse(status_code=400, content={"detail": str(exc)})


@app.exception_handler(WaveformNoDataError)
async def waveform_no_data_handler(request: Request, exc: WaveformNoDataError):
    """Server FDSN menjawab 'tidak ada data' -> 404 (bukan 500)."""
    logger.warning("No data %s: %s", _request_label(request), exc)
    return JSONResponse(status_code=404, content={"detail": str(exc)})


@app.exception_handler(WaveformDownloadError)
async def waveform_download_handler(request: Request, exc: WaveformDownloadError):
    """Download dari server FDSN gagal (auth/timeout/koneksi) -> 502."""
    logger.error("Upstream FDSN error %s: %s", _request_label(request), exc)
    return JSONResponse(status_code=502, content={"detail": str(exc)})


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """
    Log exception tak terduga (500). Detail internal (SQL, path, dsb)
    hanya masuk log backend — TIDAK dikirim ke client.
    """
    logger.exception("Unhandled error %s: %s", _request_label(request), exc)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error. See backend log."},
    )


@app.get("/")
def root():
    return {"message": "Interactive Seismogram Viewer API"}


@app.get("/health")
def health():
    return {"status": "ok"}
