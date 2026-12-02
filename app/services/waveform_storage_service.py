import logging
import os
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.waveform import WaveformRecord
from app.core.config import (
    BASE_DIR,
    CACHE_WINDOW_SECONDS,
)
from app.services.persistent_instrument_response_cache import RESPONSES_DIR
from obspy import Stream, read

logger = logging.getLogger(__name__)


STORAGE_DIR = BASE_DIR / "storage" / "waveforms"

# Marker cleanup bersama untuk SELURUH storage cache (waveform + responses).
CLEANUP_MARKER = BASE_DIR / "storage" / ".last_cleanup"


def compute_hourly_windows(request_start: datetime, request_end: datetime):
    """
    Pecah rentang request user menjadi jendela UTC-aligned
    selebar CACHE_WINDOW_SECONDS.

    Contoh:
      08:45 → 10:45  dengan CACHE_WINDOW_SECONDS=3600
      menghasilkan:  [08:00-09:00, 09:00-10:00, 10:00-11:00]
    """
    seconds_since_midnight = (
        request_start.hour * 3600
        + request_start.minute * 60
        + request_start.second
    )
    floored = (
        seconds_since_midnight // CACHE_WINDOW_SECONDS
    ) * CACHE_WINDOW_SECONDS
    current = request_start.replace(
        hour=floored // 3600,
        minute=(floored % 3600) // 60,
        second=0,
        microsecond=0,
    )

    windows = []
    while current < request_end:
        window_end = current + timedelta(
            seconds=CACHE_WINDOW_SECONDS
        )
        windows.append((current, window_end))
        current = window_end
    return windows


def save_waveform_window(
    stream,
    db: Session,
    window_start: datetime,
    window_end: datetime,
):
    """
    Simpan SEMUA trace dalam stream sebagai record untuk
    SATU jendela cache (satu jam UTC-aligned).

    Satu (network, station, location, channel) = SATU file + SATU record,
    walau datanya terdiri dari beberapa segmen (gap). Sebelumnya tiap
    segmen menulis ke nama file yang sama (saling menimpa -> hanya segmen
    terakhir yang selamat) lalu insert ganda melanggar UNIQUE constraint.
    MiniSEED menyimpan banyak trace dalam satu file; gap tetap terwakili
    sebagai segmen terpisah dan di-merge saat dibaca.

    File ditulis ke .tmp lalu os.replace (atomic) supaya request lain tidak
    pernah membaca file setengah jadi. Jika request paralel sudah menyimpan
    window yang sama (IntegrityError), itu bukan error: data identik sudah ada.
    """
    STORAGE_DIR.mkdir(parents=True, exist_ok=True)

    groups = {}
    for trace in stream:
        identity = (
            trace.stats.network or "",
            trace.stats.station or "",
            trace.stats.location or "",
            trace.stats.channel or "",
        )
        groups.setdefault(identity, []).append(trace)

    for (network, station, location, channel), traces in groups.items():
        safe_location = location or "--"

        filename = (
            f"{network}.{station}."
            f"{safe_location}.{channel}."
            f"{window_start.strftime('%Y%m%dT%H%M%S')}."
            f"{window_end.strftime('%Y%m%dT%H%M%S')}"
            f".mseed"
        )
        file_path = STORAGE_DIR / filename
        tmp_path = STORAGE_DIR / (filename + ".tmp")

        Stream(traces=traces).write(str(tmp_path), format="MSEED")
        os.replace(str(tmp_path), str(file_path))

        existing = (
            db.query(WaveformRecord)
            .filter(
                WaveformRecord.network == network,
                WaveformRecord.station == station,
                WaveformRecord.location == location,
                WaveformRecord.channel == channel,
                WaveformRecord.start_time == window_start,
                WaveformRecord.end_time == window_end,
            )
            .first()
        )

        if existing is not None:
            continue

        db.add(
            WaveformRecord(
                network=network,
                station=station,
                location=location,
                channel=channel,
                start_time=window_start,
                end_time=window_end,
                file_path=str(file_path),
            )
        )

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        logger.info(
            "CACHE SAVE window %s sudah disimpan request lain",
            window_start.isoformat(),
        )


def load_cached_window(
    db: Session,
    network: str,
    station: str,
    location: str,
    channel: str,
    window_start: datetime,
    window_end: datetime,
):
    """
    Muat SEMUA trace yang sudah di-cache untuk SATU jendela.
    Wildcard-aware: channel menjadi SQL LIKE pattern.
    """
    location_pattern = location.replace("*", "%")
    channel_pattern = channel.replace("*", "%")

    records = (
        db.query(WaveformRecord)
        .filter(
            WaveformRecord.network == network,
            WaveformRecord.station == station,
            WaveformRecord.location.like(location_pattern),
            WaveformRecord.channel.like(channel_pattern),
            WaveformRecord.start_time == window_start,
            WaveformRecord.end_time == window_end,
        )
        .all()
    )

    stream = Stream()
    for record in records:
        file_path = Path(record.file_path)
        if not file_path.exists():
            continue
        stream += read(str(file_path))
    return stream


def get_cached_channels_for_window(
    db: Session,
    network: str,
    station: str,
    location: str,
    channel: str,
    window_start: datetime,
    window_end: datetime,
):
    """
    Kembalikan set channel code yang SUDAH di-cache
    untuk SATU jendela. Dipakai provider untuk mengecek
    kelengkapan per-jendela sebelum cache hit.
    """
    location_pattern = location.replace("*", "%")
    channel_pattern = channel.replace("*", "%")

    rows = (
        db.query(WaveformRecord.channel)
        .filter(
            WaveformRecord.network == network,
            WaveformRecord.station == station,
            WaveformRecord.location.like(location_pattern),
            WaveformRecord.channel.like(channel_pattern),
            WaveformRecord.start_time == window_start,
            WaveformRecord.end_time == window_end,
        )
        .distinct()
        .all()
    )

    return {row[0] for row in rows}


def get_seen_channels(
    db: Session,
    network: str,
    station: str,
    location: str = "*",
    channel: str = "*",
):
    """
    Kembalikan UNION channel code yang PERNAH di-cache
    untuk station ini — lintas jendela waktu.

    `location` dan `channel` menjadi pola filter (wildcard-aware,
    sama seperti lookup lainnya): hasilnya dibatasi hanya pada
    channel yang sesuai dengan pola request. Ini penting untuk
    completeness check wildcard — mis. request `SH*` hanya boleh
    mengecek kelengkapan SHE/SHN/SHZ, BUKAN seluruh channel yang
    pernah ada di station.

    Kalau kosong, berarti belum pernah ada request untuk
    station ini — provider akan skip cache check dan
    langsung download.
    """
    location_pattern = location.replace("*", "%")
    channel_pattern = channel.replace("*", "%")

    rows = (
        db.query(WaveformRecord.channel)
        .filter(
            WaveformRecord.network == network,
            WaveformRecord.station == station,
            WaveformRecord.location.like(location_pattern),
            WaveformRecord.channel.like(channel_pattern),
        )
        .distinct()
        .all()
    )

    return {row[0] for row in rows}


def run_waveform_cache_cleanup():
    """
    Hapus SELURUH Hourly Waveform Cache (file MiniSEED + WaveformRecord)
    DAN seluruh Instrument Response StationXML (storage/responses/*.xml),
    lalu commit DB.

    Tidak ada lagi retention / created_at cutoff — cache dibersihkan
    menyeluruh setiap hari pada waktu HOURLY_CACHE_CLEAR_TIME.

    Reusable — dipanggil oleh scripts/cleanup_cache.py (manual)
    dan background task otomatis di app/main.py. Mengelola
    session DB sendiri.
    """
    from app.core.database import SessionLocal

    db = SessionLocal()
    deleted_files = 0
    deleted_rows = 0

    try:
        # 1. Hapus semua file cache di folder Hourly Waveform.
        #    Marker .last_cleanup kini berada di storage/ (bukan sini).
        if STORAGE_DIR.exists():
            for entry in STORAGE_DIR.iterdir():
                if entry.is_file() and entry.name != ".last_cleanup":
                    try:
                        entry.unlink()
                        deleted_files += 1
                    except Exception as exc:
                        logger.warning(
                            "CACHE CLEANUP Gagal hapus file %s: %s",
                            entry, exc,
                        )

        # 2. Hapus seluruh Instrument Response StationXML (L2).
        if RESPONSES_DIR.exists():
            deleted_responses = 0
            for entry in RESPONSES_DIR.iterdir():
                if entry.is_file() and (
                    entry.suffix == ".xml"
                    or entry.name.endswith(".xml.tmp")
                ):
                    try:
                        entry.unlink()
                        deleted_responses += 1
                    except Exception as exc:
                        logger.warning(
                            "CACHE CLEANUP Gagal hapus file %s: %s",
                            entry, exc,
                        )
            if deleted_responses:
                logger.info(
                    "CACHE CLEANUP Removed %d response files",
                    deleted_responses,
                )

        # 3. Hapus semua DB record (termasuk yang file-nya
        #    sudah hilang). Commit setelah seluruh record
        #    dihapus supaya file & DB bersih bersamaan.
        records = db.query(WaveformRecord).all()
        for record in records:
            db.delete(record)
        db.commit()
        deleted_rows = len(records)

        return deleted_files, deleted_rows
    finally:
        db.close()


def get_last_cleanup_date():
    """
    Baca tanggal terakhir cleanup sukses dari marker file
    (storage/.last_cleanup — untuk seluruh storage cache).
    None jika belum pernah.
    """
    marker = CLEANUP_MARKER

    if not marker.exists():
        return None

    try:
        text = marker.read_text().strip()
        return datetime.strptime(text, "%Y-%m-%d")
    except Exception:
        return None


def set_last_cleanup_date(date=None):
    """
    Tulis tanggal cleanup terakhir ke marker file (storage/.last_cleanup).
    Dipanggil SETELAH cleanup berhasil, supaya catch-up
    tidak berulang pada hari yang sama.
    """
    CLEANUP_MARKER.parent.mkdir(parents=True, exist_ok=True)
    marker = CLEANUP_MARKER

    if date is None:
        date = datetime.now()

    marker.write_text(date.strftime("%Y-%m-%d"))
