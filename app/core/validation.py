"""Validasi kode SEED yang dikirim user sebelum diteruskan ke server FDSN.

Server FDSN menerima wildcard (`*`, `?`) dan daftar dipisah koma untuk
network/station. Tanpa validasi, satu request `station=*` meminta data
SEMUA station sekaligus (terukur: 476 station dalam satu request).

- network / station: hanya kode nyata (huruf/angka), TANPA wildcard/koma.
- location / channel: wildcard tetap boleh (dipakai UI: "*", "SH*"),
  karena selalu dibatasi ke satu station.
"""
import re

_NETWORK_RE = re.compile(r"^[A-Za-z0-9]{1,8}$")
_STATION_RE = re.compile(r"^[A-Za-z0-9]{1,5}$")
_LOCATION_RE = re.compile(r"^[A-Za-z0-9*?-]{0,2}$")
_CHANNEL_RE = re.compile(r"^[A-Za-z0-9*?]{1,3}$")


def _check(name, value, pattern, hint):
    if value is None or not pattern.match(value):
        raise ValueError(f"Kode {name} tidak valid: {value!r}. {hint}")


def validate_seed_codes(network, station, location=None, channel=None):
    """Raise ValueError (-> HTTP 400) bila ada kode yang tidak valid."""
    _check(
        "network", network, _NETWORK_RE,
        "Gunakan kode network nyata (huruf/angka, tanpa wildcard).",
    )
    _check(
        "station", station, _STATION_RE,
        "Gunakan kode station nyata (1-5 huruf/angka, tanpa wildcard).",
    )
    if location is not None:
        _check(
            "location", location, _LOCATION_RE,
            "Contoh: 00, --, atau *.",
        )
    if channel is not None:
        _check(
            "channel", channel, _CHANNEL_RE,
            "Contoh: SHZ, SH*, atau *.",
        )
