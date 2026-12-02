import os
import threading

import pandas as pd

from app.core.fdsn_client import client
from app.services.inventory_service import (
    get_inventory,
    unique_channels,
    unique_locations,
)
from app.core.config import (
    DEFAULT_NETWORK,
    STATION_CSV,
)


# Hasil stations.csv di-cache; dibaca ulang hanya bila file berubah
# (mtime/ukuran), bukan pada setiap request /api/stations.
_stations_cache = {"signature": None, "records": None}
_stations_lock = threading.Lock()


def get_all_stations():
    stat = os.stat(STATION_CSV)
    signature = (stat.st_mtime_ns, stat.st_size)

    with _stations_lock:
        if _stations_cache["signature"] != signature:
            df = pd.read_csv(STATION_CSV)
            df = df[["net", "kode_stasiun"]]
            df = df.dropna()
            df = df.sort_values("kode_stasiun")
            _stations_cache["records"] = df.to_dict(orient="records")
            _stations_cache["signature"] = signature
        # Salinan per request: caller tidak bisa mengubah cache.
        return [dict(row) for row in _stations_cache["records"]]


def get_station_info(network, station):

    inventory = get_inventory(
        network=network,
        station=station,
        level="channel",
    )

    return {
        "locations": unique_locations(inventory),
        "channels": unique_channels(inventory),
    }

def download_station_csv():
    inventory = client.get_stations(
        network=DEFAULT_NETWORK,
        level="station",
    )

    rows = []

    for network in inventory:
        for station in network:

            rows.append(
                {
                    "net": network.code,
                    "kode_stasiun": station.code,
                }
            )

    dataframe = (
        pd.DataFrame(rows)
        .drop_duplicates()
        .sort_values("kode_stasiun")
    )

    dataframe.to_csv(
        STATION_CSV,
        index=False,
    )