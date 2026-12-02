"""Pemilihan satu trace dari Stream berdasarkan identity (dipakai PSD,
Spectrogram, HVSR — sebelumnya disalin di tiap router)."""


def select_trace(
    stream, network, station, location, channel, strip_channel=False
):
    """
    Trace PERTAMA yang cocok dengan channel + network/station/location.

    network/station/location bersifat wildcard bila "*", "" atau None
    (mis. Local Upload yang hanya mengirim channel + session_id). Lokasi
    kosong dinormalisasi menjadi "--". `strip_channel=True` mengabaikan
    spasi di awal/akhir kode channel (perilaku HVSR).
    """
    if strip_channel and channel is not None:
        channel = channel.strip()

    for trace in stream:
        tr_channel = trace.stats.channel
        if strip_channel:
            tr_channel = (tr_channel or "").strip()
        tr_location = trace.stats.location or "--"
        if (
            tr_channel == channel
            and (
                network in ("*", "", None)
                or (trace.stats.network or "") == network
            )
            and (
                station in ("*", "", None)
                or (trace.stats.station or "") == station
            )
            and (
                location in ("*", None)
                or tr_location == (location or "--")
            )
        ):
            return trace
    return None


def matching_traces(stream, network, station, location, channel):
    """Semua trace yang memenuhi kriteria `select_trace` (urutan tetap)."""
    return [
        trace for trace in stream
        if select_trace([trace], network, station, location, channel)
        is not None
    ]
