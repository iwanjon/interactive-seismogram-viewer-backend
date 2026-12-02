import logging
import threading
from urllib.parse import urlsplit

from obspy.clients.fdsn import Client

from app.core.config import (
    BMKG_URL,
    BMKG_USERNAME,
    BMKG_PASSWORD,
    FDSN_TIMEOUT_SECONDS,
)

logger = logging.getLogger(__name__)


def normalize_base_url(url):
    """
    ObsPy butuh BASE URL saja (scheme://host:port[/prefix]); path layanan
    (/fdsnws/dataselect/1/queryauth, dst) ditambahkan ObsPy sendiri dan
    `queryauth` + Digest auth dipakai otomatis bila user/password diisi.
    Jika .env berisi endpoint lengkap, potong di '/fdsnws' dan beri warning
    daripada gagal dengan "No FDSN services could be discovered".
    """
    if not url:
        raise RuntimeError(
            "BMKG_URL belum dikonfigurasi di .env "
            "(contoh: http://host:8081)."
        )

    url = url.strip()
    parts = urlsplit(url)
    idx = parts.path.find("/fdsnws")
    if idx != -1:
        fixed = parts._replace(
            path=parts.path[:idx], query="", fragment=""
        ).geturl()
        logger.warning(
            "BMKG_URL berisi path layanan FDSN; dipakai base URL %s. "
            "Isi BMKG_URL dengan base URL saja.",
            fixed,
        )
        return fixed
    return url


# Satu Client per THREAD. urllib HTTPDigestAuthHandler menyimpan state
# (counter retry & nonce) pada handler yang dibagi bersama; request paralel
# pada Client yang sama menghasilkan "digest auth failed" (401) acak.
# Client juga dibuat lazy: service discovery (network) tidak lagi terjadi
# saat import, jadi backend tetap bisa start (Local File viewer, dsb) walau
# server FDSN sedang tidak terjangkau.
_local = threading.local()


def get_client():
    current = getattr(_local, "client", None)
    if current is None:
        current = Client(
            normalize_base_url(BMKG_URL),
            user=BMKG_USERNAME,
            password=BMKG_PASSWORD,
            timeout=FDSN_TIMEOUT_SECONDS,
        )
        _local.client = current
    return current


class _ThreadLocalClient:
    """Proxy: `client.get_waveforms(...)` dll memakai Client milik thread."""

    def __getattr__(self, name):
        return getattr(get_client(), name)


# Nama `client` dipertahankan agar semua import lama tetap bekerja.
client = _ThreadLocalClient()
