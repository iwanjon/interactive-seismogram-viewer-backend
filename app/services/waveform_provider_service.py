import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session
from obspy import Stream, UTCDateTime
from obspy.clients.fdsn.header import (
    FDSNException,
    FDSNForbiddenException,
    FDSNNoDataException,
    FDSNNoServiceException,
    FDSNRequestTooLargeException,
    FDSNUnauthorizedException,
)

logger = logging.getLogger(__name__)

from app.core.config import (
    CACHE_SETTLE_SECONDS,
    MAX_CONCURRENT_DOWNLOADS,
    MAX_REQUEST_DURATION_SECONDS,
    PARTIAL_WINDOW_DOWNLOAD,
)
from app.core.validation import validate_seed_codes
from app.services.inventory_service import (
    get_inventory as get_fdsn_inventory,
)
from app.services.ttl_cache import live_window_cache, no_data_cache
from app.services.waveform_service import (
    download_waveform,
    RequestTooLargeError,
    WaveformDownloadError,
    WaveformNoDataError,
)
from app.services.waveform_storage_service import (
    compute_hourly_windows,
    save_waveform_window,
    load_cached_window,
    get_cached_channels_for_window,
)


def _parse_utc(value):
    """ISO string -> datetime naive UTC (menerima 'Z' / offset)."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _validate_range(request_start, request_end):
    """
    Tolak request yang tidak masuk akal SEBELUM ada download:
    end <= start, atau rentang melebihi MAX_REQUEST_DURATION_SECONDS
    (mis. 2020 -> 2026 = 52.608 download per channel).
    """
    if request_end <= request_start:
        raise ValueError("End time must be greater than start time.")

    seconds = (request_end - request_start).total_seconds()
    if seconds > MAX_REQUEST_DURATION_SECONDS:
        raise RequestTooLargeError(
            f"Rentang waktu {seconds / 3600:.1f} jam melebihi batas "
            f"{MAX_REQUEST_DURATION_SECONDS / 3600:.1f} jam per request. "
            "Perkecil rentang, atau naikkan MAX_REQUEST_DURATION_SECONDS "
            "di .env."
        )


def _is_settled(window_end):
    """
    Window boleh disimpan PERMANEN hanya jika sudah berakhir lebih dari
    CACHE_SETTLE_SECONDS. Window yang masih berjalan / baru selesai bisa
    belum lengkap di server; menyimpannya permanen membuat data parsial
    dianggap lengkap (CACHE HIT) sampai cleanup harian.
    """
    return window_end + timedelta(seconds=CACHE_SETTLE_SECONDS) <= _utcnow()


def _effective_range(win_start, win_end, req_start, req_end):
    """
    Bagian window yang benar-benar perlu di-download.

    Return (start, end, is_full). Bila request menutup seluruh window,
    atau PARTIAL_WINDOW_DOWNLOAD=false: seluruh window (is_full=True) —
    boleh masuk cache permanen. Bila tidak: hanya irisan window dengan
    request (is_full=False) — hanya ditahan di RAM, karena file cache
    permanen harus selalu berisi window PENUH.

    Contoh: tampilan 5 menit tidak lagi mengunduh satu jam penuh.
    """
    if not PARTIAL_WINDOW_DOWNLOAD:
        return win_start, win_end, True

    start = max(win_start, req_start)
    end = min(win_end, req_end)
    return start, end, (start == win_start and end == win_end)


def _download_error_message(exc):
    """Pesan aman untuk user (tanpa detail internal) dari error download."""
    if isinstance(exc, (FDSNUnauthorizedException, FDSNForbiddenException)):
        return (
            "Autentikasi ke server waveform (FDSN) gagal. "
            "Periksa BMKG_USERNAME / BMKG_PASSWORD."
        )
    if isinstance(exc, FDSNRequestTooLargeException):
        return (
            "Permintaan terlalu besar untuk server waveform (FDSN). "
            "Perkecil rentang waktu."
        )
    if isinstance(exc, FDSNNoServiceException):
        # ObsPy gagal menemukan layanan FDSN di URL (server mati / URL salah).
        return (
            "Server waveform (FDSN) tidak dapat dihubungi atau BMKG_URL "
            "salah. Periksa BMKG_URL dan koneksi jaringan."
        )
    if isinstance(exc, FDSNException):
        return (
            "Server waveform (FDSN) menolak atau gagal memproses "
            f"permintaan ({type(exc).__name__})."
        )
    return (
        "Server waveform (FDSN) tidak dapat dihubungi "
        f"({type(exc).__name__}). Coba lagi beberapa saat."
    )


def _window_key(network, station, location, channel, start, end):
    return (
        network, station, location, channel,
        start.isoformat(), end.isoformat(),
    )


def _window_state(
    db, network, station, location, channel, win_start, win_end, req
):
    """
    Status satu window untuk satu channel konkret:
      "db"      -> window PENUH ada di cache permanen (disk + DB)
      "live"    -> bagian yang diminta ada di RAM sementara
      "nodata"  -> server baru saja menjawab "tidak ada data"
      "missing" -> perlu di-download
    `req` = (request_start, request_end) naive UTC.
    """
    cached = get_cached_channels_for_window(
        db=db,
        network=network,
        station=station,
        location=location,
        channel=channel,
        window_start=win_start,
        window_end=win_end,
    )
    if channel in cached:
        return "db"

    eff_start, eff_end, _ = _effective_range(
        win_start, win_end, req[0], req[1]
    )
    key = _window_key(
        network, station, location, channel, eff_start, eff_end
    )
    if live_window_cache.get(key) is not None:
        return "live"
    if no_data_cache.get(key) is not None:
        return "nodata"
    return "missing"


def _expand_channel_wildcard(
    db,
    network,
    station,
    location,
    channel,
    start_time,
    end_time,
):
    """
    Kembalikan daftar channel KONKRET untuk channel wildcard,
    berdasarkan inventory station (level="channel"), difilter pola.

    "*"   → semua channel konkret yang tersedia pada station.
    "SH*" → channel yang berawalan "SH".
    "S*"  → channel yang berawalan "S".

    Inventory menentukan channel apa yang TERSEDIA; cache hanya
    menjawab data apa yang sudah kita punya. Wildcard tidak pernah
    disimpan sebagai channel — hanya daftar channel konkret yang
    diproses lebih lanjut.
    """
    prefix = channel.replace("*", "").replace("?", "")

    try:
        inventory = get_fdsn_inventory(
            network=network,
            station=station,
            location="*",
            channel="*",
            starttime=UTCDateTime(start_time),
            endtime=UTCDateTime(end_time),
            level="channel",
        )
    except FDSNNoDataException:
        raise WaveformNoDataError(
            f"No channel available for {network}.{station}"
        )
    except Exception as exc:
        logger.exception(
            "INVENTORY FETCH FAILED %s.%s", network, station
        )
        raise WaveformDownloadError(
            _download_error_message(exc)
        ) from exc

    if not inventory or len(inventory) == 0:
        raise WaveformNoDataError(
            f"No channel available for {network}.{station}"
        )

    channels = []

    for net in inventory:
        for sta in net:
            for ch in sta:
                code = ch.code or ""
                if prefix and not code.startswith(prefix):
                    continue
                if code not in channels:
                    channels.append(code)

    channels.sort()

    if not channels:
        raise WaveformNoDataError(
            f"No channel matches pattern '{channel}' "
            f"for {network}.{station}"
        )

    return channels


def get_waveform(
    db: Session,
    network: str,
    station: str,
    location: str,
    channel: str,
    start_time: str,
    end_time: str,
    with_source: bool = False,
):
    """
    Return waveform — cek cache per jendela UTC-aligned,
    download hanya yang hilang (bagian window yang diminta), assemble,
    merge, trim ke rentang request user.

    `with_source=True` → return (stream, source) di mana source =
    "cache" (seluruh data dari cache) atau "download" (ada window yang
    di-download dari BMKG; termasuk mixed). Default False → return
    stream saja (call-site lain tidak terpengaruh).

    Error:
      ValueError / RequestTooLargeError → request tidak valid / terlalu besar.
      WaveformNoDataError    → server menjawab tidak ada data.
      WaveformDownloadError  → download gagal (auth/timeout/koneksi) dan
                               tidak ada data apa pun yang bisa dikembalikan.
    """
    validate_seed_codes(network, station, location, channel)
    request_start = _parse_utc(start_time)
    request_end = _parse_utc(end_time)
    _validate_range(request_start, request_end)
    req = (request_start, request_end)
    windows = compute_hourly_windows(request_start, request_end)

    is_wildcard = "*" in channel or "?" in channel

    # Wildcard adalah SYNTAX selection, BUKAN channel nyata.
    # Expansion berbasis inventory station → daftar channel konkret yang
    # tersedia. Cache/database hanya menyimpan channel konkret.
    channels = (
        _expand_channel_wildcard(
            db, network, station, location, channel,
            start_time, end_time,
        )
        if is_wildcard
        else [channel]
    )

    # 1. Kumpulkan SEMUA (channel, window) yang belum punya jawaban.
    jobs = []
    for concrete_channel in channels:
        for win_start, win_end in windows:
            state = _window_state(
                db, network, station, location, concrete_channel,
                win_start, win_end, req,
            )
            if state == "missing":
                jobs.append(
                    _DownloadJob(
                        concrete_channel, win_start, win_end,
                        *_effective_range(
                            win_start, win_end, request_start, request_end
                        ),
                    )
                )

    # 2. Download semuanya PARALEL, lalu simpan berurutan (sesi DB tidak
    #    thread-safe). Hasil per channel dicatat untuk pesan error.
    failures = {}
    if jobs:
        failures = _download_and_store(
            db, network, station, location, jobs
        )
    elif not is_wildcard:
        logger.info(
            "CACHE HIT %s.%s %s.%s %s -> %s",
            network, station, location, channel,
            start_time, end_time,
        )

    # 3. Assemble per channel (urutan channel tetap).
    combined = Stream()
    download_error = None
    for concrete_channel in channels:
        result = _assemble_and_trim(
            db, network, station, location, concrete_channel,
            windows, start_time, end_time,
        )
        any_window_failed, channel_error = failures.get(
            concrete_channel, (False, None)
        )

        if len(result) == 0:
            if channel_error is not None:
                exc = WaveformDownloadError(
                    _download_error_message(channel_error)
                )
                exc.__cause__ = channel_error
                if not is_wildcard:
                    raise exc
                # Satu channel gagal download: lanjutkan channel lain,
                # tapi ingat errornya agar tidak dilaporkan sebagai
                # "tidak ada data" bila hasil akhir kosong.
                download_error = exc
                logger.warning(
                    "WILDCARD PARTIAL %s.%s %s.%s gagal download: %s",
                    network, station, location, concrete_channel, exc,
                )
                continue
            if not is_wildcard:
                raise WaveformNoDataError(
                    f"No waveform data found for "
                    f"{network}.{station}.{location}.{concrete_channel} "
                    f"in {start_time} -> {end_time}"
                )
            # Partial: channel ini tidak punya data pada rentang waktu
            # tsb — jangan menggagalkan seluruh request.
            logger.warning(
                "WILDCARD PARTIAL %s.%s %s.%s tidak ada data",
                network, station, location, concrete_channel,
            )
            continue

        if any_window_failed:
            logger.warning(
                "DOWNLOAD PARTIAL %s.%s %s.%s — beberapa window gagal "
                "tetapi ada data yang bisa dikembalikan",
                network, station, location, concrete_channel,
            )
        combined += result

    # Stream sudah di RAM: kembalikan koneksi DB ke pool sebelum caller
    # melakukan pekerjaan lama (serialisasi JSON, PSD, spectrogram).
    _release_db_connection(db)

    if len(combined) == 0:
        # Hanya terjadi untuk wildcard (non-wildcard sudah raise di atas).
        if download_error is not None:
            raise download_error
        raise WaveformNoDataError(
            f"No waveform data found for "
            f"{network}.{station}.{location}.{channel} "
            f"in {start_time} -> {end_time}"
        )

    if with_source:
        # Wildcard: bisa campuran cache/download — dilaporkan sebagai
        # "download" (perilaku lama dipertahankan).
        source = "download" if (is_wildcard or jobs) else "cache"
        return combined, source
    return combined


class _DownloadJob:
    """Satu bagian (channel, window) yang perlu di-download."""

    __slots__ = (
        "channel", "win_start", "win_end", "eff_start", "eff_end", "is_full",
    )

    def __init__(self, channel, win_start, win_end, eff_start, eff_end,
                 is_full):
        self.channel = channel
        self.win_start = win_start
        self.win_end = win_end
        self.eff_start = eff_start
        self.eff_end = eff_end
        self.is_full = is_full


# Pool download FDSN bersama (thread dipakai ulang, sehingga Client FDSN
# per-thread juga dipakai ulang). Jumlah download bersamaan secara global
# tetap dibatasi MAX_CONCURRENT_DOWNLOADS (semaphore di download_waveform).
_DOWNLOAD_POOL = ThreadPoolExecutor(
    max_workers=MAX_CONCURRENT_DOWNLOADS,
    thread_name_prefix="fdsn-download",
)


def _release_db_connection(db):
    """
    Kembalikan koneksi DB ke pool. Session tetap bisa dipakai lagi
    (koneksi baru diambil otomatis). Tidak ada perubahan yang belum di-commit
    di sini — save_waveform_window selalu commit sendiri.
    """
    try:
        db.close()
    except Exception:
        logger.warning("Gagal melepas koneksi DB", exc_info=True)


def _download_one(network, station, location, job):
    logger.info(
        "DOWNLOAD %s %s.%s %s.%s %s -> %s",
        "WINDOW" if job.is_full else "PART-OF-WINDOW",
        network, station, location, job.channel,
        job.eff_start.isoformat(), job.eff_end.isoformat(),
    )
    return download_waveform(
        network=network,
        station=station,
        location=location,
        channel=job.channel,
        start_time=job.eff_start.isoformat(),
        end_time=job.eff_end.isoformat(),
    )


def _download_and_store(db, network, station, location, jobs):
    """
    Download semua job secara paralel; simpan hasilnya di thread ini.

    Koneksi DB dilepas selama download (bisa beberapa menit untuk satu
    hari data) agar request lain tidak kehabisan koneksi pool.

    Return {channel: (any_window_failed, last_download_error)}.
    """
    _release_db_connection(db)

    futures = [
        (job, _DOWNLOAD_POOL.submit(
            _download_one, network, station, location, job
        ))
        for job in jobs
    ]

    failures = {}
    for job, future in futures:
        key = _window_key(
            network, station, location, job.channel,
            job.eff_start, job.eff_end,
        )
        failed, last_error = failures.get(job.channel, (False, None))
        try:
            win_stream = future.result()
        except WaveformNoDataError as exc:
            no_data_cache.put(key, True)
            failures[job.channel] = (True, last_error)
            logger.warning(
                "DOWNLOAD NO DATA %s.%s %s.%s %s -> %s: %s",
                network, station, location, job.channel,
                job.eff_start.isoformat(), job.eff_end.isoformat(), exc,
            )
            continue
        except Exception as exc:
            failures[job.channel] = (True, exc)
            logger.error(
                "DOWNLOAD FAILED %s.%s %s.%s %s -> %s: %s",
                network, station, location, job.channel,
                job.eff_start.isoformat(), job.eff_end.isoformat(),
                exc, exc_info=exc,
            )
            continue

        if job.is_full and _is_settled(job.win_end):
            save_waveform_window(
                stream=win_stream,
                db=db,
                window_start=job.win_start,
                window_end=job.win_end,
            )
        else:
            # Hanya window PENUH yang sudah settled yang boleh masuk cache
            # permanen. Sisanya (sebagian window / masih berjalan) ditahan
            # di RAM sebentar agar fase load tidak download ulang.
            live_window_cache.put(key, win_stream)
            logger.info(
                "RAM ONLY %s.%s %s.%s %s -> %s (full=%s)",
                network, station, location, job.channel,
                job.eff_start.isoformat(), job.eff_end.isoformat(),
                job.is_full,
            )
        failures.setdefault(job.channel, (failed, last_error))

    return failures


def _assemble_and_trim(
    db,
    network,
    station,
    location,
    channel,
    windows,
    request_start,
    request_end,
):
    """Gabung semua jendela, merge, trim ke rentang user."""
    req_start = _parse_utc(request_start)
    req_end = _parse_utc(request_end)

    full_stream = Stream()
    for win_start, win_end in windows:
        win_stream = load_cached_window(
            db=db,
            network=network,
            station=station,
            location=location,
            channel=channel,
            window_start=win_start,
            window_end=win_end,
        )

        if len(win_stream) == 0:
            # Window belum settled / sebagian window disimpan di RAM
            # (bukan disk/DB), dengan key rentang efektif yang sama.
            eff_start, eff_end, _ = _effective_range(
                win_start, win_end, req_start, req_end
            )
            live = live_window_cache.get(
                _window_key(
                    network, station, location, channel,
                    eff_start, eff_end,
                )
            )
            if live is not None:
                win_stream = live.copy()

        full_stream += win_stream

    # Pertahankan gap sebagai masked array. Pemecahan menjadi segmen
    # valid hanya dilakukan sementara di processing_service, agar
    # response / cache tetap mempunyai satu trace per channel.
    full_stream.merge(method=1, fill_value=None)

    full_stream.trim(
        UTCDateTime(request_start),
        UTCDateTime(request_end),
    )

    return full_stream



def _is_channel_fully_cached(
    db, network, station, location, channel, windows, req
):
    """
    True jika SEMUA window sudah punya jawaban (cache permanen, RAM
    sementara, atau "tidak ada data" yang baru). Tidak ada download.
    """
    for win_start, win_end in windows:
        state = _window_state(
            db, network, station, location, channel,
            win_start, win_end, req,
        )
        if state == "missing":
            return False
    return True


def check_waveform_availability(
    db: Session,
    network: str,
    station: str,
    location: str,
    channel: str,
    start_time: str,
    end_time: str,
) -> bool:
    """
    Cek apakah request waveform sudah tersedia penuh di cache
    (tidak perlu download BMKG). Read-only — tidak ada download,
    tidak ada assembly. Untuk wildcard, semua channel konkret hasil
    expansion harus lengkap.
    """
    validate_seed_codes(network, station, location, channel)
    request_start = _parse_utc(start_time)
    request_end = _parse_utc(end_time)
    _validate_range(request_start, request_end)
    req = (request_start, request_end)
    windows = compute_hourly_windows(request_start, request_end)

    is_wildcard = "*" in channel or "?" in channel

    if is_wildcard:
        try:
            channels = _expand_channel_wildcard(
                db, network, station, location, channel,
                start_time, end_time,
            )
        except (WaveformNoDataError, WaveformDownloadError):
            return False

        if not channels:
            return False

        for concrete_channel in channels:
            if not _is_channel_fully_cached(
                db, network, station, location, concrete_channel,
                windows, req,
            ):
                return False
        return True

    return _is_channel_fully_cached(
        db, network, station, location, channel, windows, req
    )
