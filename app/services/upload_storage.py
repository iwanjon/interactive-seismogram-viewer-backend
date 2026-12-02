import logging
import threading
import time
import uuid

from obspy import Inventory, Stream

from app.core.config import (
    MAX_UPLOAD_SESSIONS,
    UPLOAD_SESSION_TTL_SECONDS,
)

logger = logging.getLogger(__name__)

# Local Upload Storage — in-process dict, keyed by session_id.
# Terpisah dari Raw FDSN Cache (disk+MySQL) dan
# ProcessingCache (TTL/LRU untuk hasil processing).
#
# Batas: paling banyak MAX_UPLOAD_SESSIONS session (yang paling lama tidak
# dipakai dibuang), dan session idle lebih dari UPLOAD_SESSION_TTL_SECONDS
# dihapus oleh sweep. Tanpa batas ini setiap upload menetap di RAM sampai
# backend restart.
upload_storage: dict[str, dict] = {}
_lock = threading.RLock()


def _touch(entry):
    entry["last_access"] = time.time()


def _evict_if_full():
    """Buang session paling lama tidak dipakai agar muat satu session baru."""
    while len(upload_storage) >= MAX_UPLOAD_SESSIONS:
        oldest = min(
            upload_storage,
            key=lambda sid: upload_storage[sid].get("last_access", 0),
        )
        upload_storage.pop(oldest, None)
        logger.warning(
            "UPLOAD SESSION evicted %s (batas MAX_UPLOAD_SESSIONS=%d)",
            oldest, MAX_UPLOAD_SESSIONS,
        )


def sweep_sessions():
    """Hapus session idle > TTL; return jumlah yang dihapus."""
    with _lock:
        now = time.time()
        expired = [
            sid
            for sid, entry in upload_storage.items()
            if now - entry.get("last_access", 0)
            > UPLOAD_SESSION_TTL_SECONDS
        ]
        for sid in expired:
            upload_storage.pop(sid, None)
        return len(expired)


def create_session():
    """Buat session_id baru dan entry kosong di storage."""
    with _lock:
        _evict_if_full()
        session_id = uuid.uuid4().hex
        upload_storage[session_id] = {}
        _touch(upload_storage[session_id])
        return session_id


def _bump_revision(session_id):
    entry = upload_storage[session_id]
    entry["revision"] = entry.get("revision", 0) + 1
    _touch(entry)


def get_revision(session_id):
    """
    Nomor revisi session: naik setiap MiniSEED/StationXML berubah.
    Dipakai sebagai bagian cache key supaya hasil cache (processing, PSD)
    tidak dipakai ulang setelah isi session berubah.
    """
    entry = upload_storage.get(session_id)
    if entry is None:
        return 0
    return entry.get("revision", 0)


def store_stream(session_id, stream: Stream):
    """Simpan MiniSEED Stream ke session."""
    with _lock:
        if session_id not in upload_storage:
            upload_storage[session_id] = {}
        upload_storage[session_id]["stream"] = stream
        _bump_revision(session_id)


def store_inventory(
    session_id,
    inventory: Inventory,
    filename: str | None = None,
):
    """Tambah atau perbarui satu StationXML Inventory pada session."""
    with _lock:
        if session_id not in upload_storage:
            upload_storage[session_id] = {}

        # Satu session local dapat memakai beberapa StationXML, misalnya
        # AAFM.xml dan ABJI.xml. Key nama file membuat upload ulang file
        # yang sama memperbarui inventory tersebut, bukan menduplikasinya.
        inventories = upload_storage[session_id].setdefault(
            "stationxml_inventories",
            {},
        )
        inventory_key = (
            filename or f"stationxml-{len(inventories) + 1}"
        )
        inventories[inventory_key] = inventory
        _bump_revision(session_id)


def get_stream(session_id):
    """Ambil Stream dari session. None jika tidak ada."""
    entry = upload_storage.get(session_id)
    if entry is None:
        return None
    _touch(entry)
    return entry.get("stream")


def get_inventory(session_id):
    """Ambil gabungan seluruh StationXML Inventory pada session."""
    entry = upload_storage.get(session_id)
    if entry is None:
        return None
    _touch(entry)

    inventories = list(
        entry.get("stationxml_inventories", {}).values()
    )
    if not inventories:
        return None

    combined = inventories[0].copy()
    for inventory in inventories[1:]:
        combined = combined + inventory
    return combined


def get_stationxml_filenames(session_id):
    """Ambil seluruh nama StationXML yang tersimpan pada session."""
    entry = upload_storage.get(session_id)
    if entry is None:
        return []
    return list(
        entry.get("stationxml_inventories", {}).keys()
    )


def session_exists(session_id):
    entry = upload_storage.get(session_id)
    if entry is None:
        return False
    _touch(entry)
    return True


def remove_session(session_id):
    """Hapus session dan semua datanya."""
    with _lock:
        upload_storage.pop(session_id, None)


def clear_all():
    """Hapus semua session (dipanggil saat backend restart)."""
    with _lock:
        upload_storage.clear()
