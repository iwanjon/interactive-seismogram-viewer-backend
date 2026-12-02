import logging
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
    MAX_REQUEST_DURATION_SECONDS,
    PARTIAL_WINDOW_DOWNLOAD,
)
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
    request_start = _parse_utc(start_time)
    request_end = _parse_utc(end_time)
    _validate_range(request_start, request_end)
    req = (request_start, request_end)
    windows = compute_hourly_windows(request_start, request_end)

    is_wildcard = "*" in channel or "?" in channel

    if is_wildcard:
        # Wildcard adalah SYNTAX selection, BUKAN channel nyata.
        # Expansion berbasis inventory station → daftar channel
        # konkret yang tersedia. Setiap channel konkret diproses
        # lewat jalur cache/download existing (rekursif, non-wildcard).
        # Cache/database hanya menyimpan channel konkret.
        channels = _expand_channel_wildcard(
            db, network, station, location, channel,
            start_time, end_time,
        )

        combined = Stream()
        download_error = None

        for concrete_channel in channels:
            try:
                combined += get_waveform(
                    db=db,
                    network=network,
                    station=station,
                    location=location,
                    channel=concrete_channel,
                    start_time=start_time,
                    end_time=end_time,
                )
            except WaveformNoDataError:
                # Partial: channel ini tidak punya data pada rentang
                # waktu tsb — jangan menggagalkan seluruh request.
                logger.warning(
                    "WILDCARD PARTIAL %s.%s %s.%s tidak ada data",
                    network, station, location, concrete_channel,
                )
                continue
            except WaveformDownloadError as exc:
                # Satu channel gagal download: lanjutkan channel lain,
                # tapi ingat errornya agar tidak dilaporkan sebagai
                # "tidak ada data" bila hasil akhir kosong.
                download_error = exc
                logger.warning(
                    "WILDCARD PARTIAL %s.%s %s.%s gagal download: %s",
                    network, station, location, concrete_channel, exc,
                )
                continue

        if len(combined) == 0:
            if download_error is not None:
                raise download_error
            raise WaveformNoDataError(
                f"No waveform data found for "
                f"{network}.{station}.{location}.{channel} "
                f"in {start_time} -> {end_time}"
            )

        # Wildcard: bisa campuran cache/download — dilaporkan sebagai
        # "download" (mixed dianggap perlu ambil dari BMKG).
        if with_source:
            return combined, "download"
        return combined

    # Cek kelengkapan: setiap jendela sudah punya jawaban (cache permanen,
    # RAM sementara, atau "tidak ada data")? Tidak ada download.
    all_windows_complete = _is_channel_fully_cached(
        db, network, station, location, channel, windows, req
    )

    if all_windows_complete:
        logger.info(
            "CACHE HIT %s.%s %s.%s %s -> %s",
            network, station, location, channel,
            start_time, end_time,
        )
        stream = _assemble_or_raise(
            db, network, station, location, channel,
            windows, start_time, end_time,
        )
        if with_source:
            return stream, "cache"
        return stream

    # Download jendela yang belum lengkap
    download_error = None
    any_window_failed = False
    for win_start, win_end in windows:
        state = _window_state(
            db, network, station, location, channel,
            win_start, win_end, req,
        )
        if state != "missing":
            continue

        eff_start, eff_end, is_full = _effective_range(
            win_start, win_end, request_start, request_end
        )

        logger.info(
            "DOWNLOAD %s %s.%s %s.%s %s -> %s",
            "WINDOW" if is_full else "PART-OF-WINDOW",
            network, station, location, channel,
            eff_start.isoformat(), eff_end.isoformat(),
        )

        key = _window_key(
            network, station, location, channel, eff_start, eff_end
        )

        try:
            win_stream = download_waveform(
                network=network,
                station=station,
                location=location,
                channel=channel,
                start_time=eff_start.isoformat(),
                end_time=eff_end.isoformat(),
            )
        except WaveformNoDataError as exc:
            any_window_failed = True
            no_data_cache.put(key, True)
            logger.warning(
                "DOWNLOAD NO DATA %s.%s %s.%s "
                "%s -> %s: %s",
                network, station, location, channel,
                eff_start.isoformat(), eff_end.isoformat(), exc,
            )
            continue
        except Exception as exc:
            any_window_failed = True
            download_error = exc
            logger.exception(
                "DOWNLOAD FAILED %s.%s %s.%s "
                "%s -> %s",
                network, station, location, channel,
                eff_start.isoformat(), eff_end.isoformat(),
            )
            continue

        if is_full and _is_settled(win_end):
            save_waveform_window(
                stream=win_stream,
                db=db,
                window_start=win_start,
                window_end=win_end,
            )
        else:
            # Hanya window PENUH yang sudah settled yang boleh masuk cache
            # permanen. Sisanya (sebagian window / masih berjalan) ditahan
            # di RAM sebentar agar fase load tidak download ulang.
            live_window_cache.put(key, win_stream)
            logger.info(
                "RAM ONLY %s.%s %s.%s %s -> %s (full=%s)",
                network, station, location, channel,
                eff_start.isoformat(), eff_end.isoformat(), is_full,
            )

    result = _assemble_and_trim(
        db, network, station, location, channel,
        windows, start_time, end_time,
    )

    if len(result) == 0:
        if download_error is not None:
            raise WaveformDownloadError(
                _download_error_message(download_error)
            ) from download_error
        raise WaveformNoDataError(
            f"No waveform data found for "
            f"{network}.{station}.{location}.{channel} "
            f"in {start_time} -> {end_time}"
        )

    if any_window_failed:
        logger.warning(
            "DOWNLOAD PARTIAL %s.%s %s.%s — beberapa window gagal "
            "tetapi ada data yang bisa dikembalikan",
            network, station, location, channel,
        )

    if with_source:
        return result, "download"
    return result


def _assemble_or_raise(
    db,
    network,
    station,
    location,
    channel,
    windows,
    request_start,
    request_end,
):
    """
    Gabung semua window yang tersedia. Jika hasil akhir kosong
    (tidak ada cache yang valid dan tidak ada download yang
    berhasil), raise WaveformNoDataError agar router dapat
    menghasilkan 404, BUKAN HTTP 200 dengan traces kosong.
    """
    stream = _assemble_and_trim(
        db, network, station, location, channel,
        windows, request_start, request_end,
    )

    if len(stream) == 0:
        raise WaveformNoDataError(
            f"No waveform data found for "
            f"{network}.{station}.{location}.{channel} "
            f"in {request_start} -> {request_end}"
        )

    return stream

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
