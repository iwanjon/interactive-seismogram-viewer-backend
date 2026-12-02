from typing import Literal

from pydantic import BaseModel, Field

from app.core.config import MAX_EXPORT_TRACES


class DownloadTraceRequest(BaseModel):
    station: str
    location: str = "*"
    channel: str


class MiniSeedDownloadRequest(BaseModel):
    source: Literal["fdsn", "local"]
    network: str | None = None
    # Daftar dibatasi (MAX_EXPORT_TRACES). Kombinasi stations x channels
    # juga dicek di service saat daftar `traces` kosong.
    stations: list[str] = Field(default=[], max_length=MAX_EXPORT_TRACES)
    location: str = "*"
    channels: list[str] = Field(default=[], max_length=MAX_EXPORT_TRACES)
    traces: list[DownloadTraceRequest] = Field(
        default=[], max_length=MAX_EXPORT_TRACES
    )
    start_time: str | None = None
    end_time: str | None = None
    trim_start: str | None = None
    trim_end: str | None = None
    session_id: str | None = None
