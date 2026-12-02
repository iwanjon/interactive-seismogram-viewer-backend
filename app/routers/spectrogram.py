import base64
import io
import logging

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import mlab
import numpy as np
from obspy.imaging.spectrogram import (
    _nearest_pow_2,
    spectrogram as obspy_spectrogram,
)
from obspy import Stream
from scipy.signal import spectrogram as scipy_spectrogram

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from obspy import UTCDateTime

from app.core.config import SPECTROGRAM_MAX_CELLS
from app.core.database import get_db
from app.services.waveform_provider_service import get_waveform
from app.services.upload_storage import get_stream as get_upload_stream
from app.services.ttl_cache import make_cache_key, spectrogram_cache
from app.services.plot_lock import PLOT_LOCK
from app.services.trace_selection import matching_traces, select_trace

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["Spectrogram"])


def _has_masked_gap(trace):
    """True hanya bila trace memiliki minimal satu sampel gap masked."""
    return (
        np.ma.isMaskedArray(trace.data)
        and np.ma.getmaskarray(trace.data).any()
    )


def _render_gap_aware_spectrogram(ax, trace, wlen):
    """Render tiap segmen valid tanpa menggambar energi pada gap.

    ObsPy spectrogram menerima satu array kontinu. Jika array masked
    diberikan langsung, gap dapat terinterpretasi sebagai nilai data.
    Karena itu hanya trace bergap yang di-split sementara di sini.
    Posisi tiap hasil spectrogram dikembalikan ke offset waktu aslinya;
    area gap tidak menerima artist apa pun dan tetap kosong.
    """
    spectra = []
    target_nperseg = max(
        2,
        int(round(wlen * trace.stats.sampling_rate)),
    )

    for segment in Stream(traces=[trace]).split():
        data = np.asarray(segment.data)
        if len(data) < 2:
            continue

        nperseg = min(target_nperseg, len(data))
        noverlap = min(
            nperseg - 1,
            int(nperseg * 0.5),
        )
        frequencies, times, power = scipy_spectrogram(
            data,
            fs=segment.stats.sampling_rate,
            nperseg=nperseg,
            noverlap=noverlap,
            scaling="density",
            mode="psd",
        )

        if power.size == 0:
            continue

        power_db = 10 * np.log10(
            np.maximum(power, np.finfo(float).tiny)
        )
        offset_seconds = float(
            segment.stats.starttime - trace.stats.starttime
        )
        spectra.append((frequencies, times + offset_seconds, power_db))

    if not spectra:
        raise HTTPException(
            400,
            "Spectrogram tidak dapat dibuat karena tidak ada segmen waveform valid.",
        )

    vmin = min(power_db.min() for _, _, power_db in spectra)
    vmax = max(power_db.max() for _, _, power_db in spectra)
    if vmin == vmax:
        vmax = vmin + 1

    image = None
    for frequencies, times, power_db in spectra:
        image = ax.pcolormesh(
            times,
            frequencies,
            power_db,
            shading="auto",
            cmap="viridis",
            vmin=vmin,
            vmax=vmax,
        )

    ax.set_facecolor("white")
    ax.set_xlim(
        0,
        len(trace.data) / trace.stats.sampling_rate,
    )
    return image


# Tinggi gambar spectrogram ~300 px; 1024 baris frekuensi sudah lebih
# halus dari resolusi layar.
_REDUCED_FREQ_ROWS = 1024
# Jumlah sel (frekuensi x kolom) yang dihitung sekaligus per potongan.
_CHUNK_CELLS = 2_000_000


def _obspy_specgram_shape(npts, samp_rate, wlen, per_lap=0.5, mult=8.0):
    """nfft, pad_to, noverlap, jumlah kolom — sama persis dgn ObsPy."""
    nfft = int(_nearest_pow_2(wlen * samp_rate))
    pad_to = int(_nearest_pow_2(mult)) * nfft
    nlap = int(nfft * float(per_lap))
    step = nfft - nlap
    ncols = max(0, (npts - nlap) // step)
    return nfft, pad_to, nlap, step, ncols


def _needs_reduced_spectrogram(trace, wlen):
    if SPECTROGRAM_MAX_CELLS <= 0:
        return False
    _, pad_to, _, _, ncols = _obspy_specgram_shape(
        len(trace.data), trace.stats.sampling_rate, wlen
    )
    return (pad_to // 2) * ncols > SPECTROGRAM_MAX_CELLS


def _render_reduced_spectrogram(ax, trace, wlen):
    """
    Spectrogram ObsPy (per_lap=0.5, mult=8, dbscale, imshow) untuk data
    besar, dengan memori terbatas:

    - Kolom dihitung per potongan dengan mlab.specgram (tiap kolom
      independen -> nilainya identik dgn perhitungan sekaligus).
    - Baris frekuensi diperkecil ke <= _REDUCED_FREQ_ROWS dengan nilai
      MAKSIMUM per kelompok (puncak energi tetap terlihat).
    - Skala warna memakai min/max data penuh, sama seperti ObsPy.
    """
    samp_rate = float(trace.stats.sampling_rate)
    data = np.asarray(trace.data, dtype=np.float64)
    data = data - data.mean()
    npts = len(data)

    nfft, pad_to, nlap, step, ncols = _obspy_specgram_shape(
        npts, samp_rate, wlen
    )
    if npts < nfft or ncols < 2:
        raise ValueError(
            f"Input signal too short ({npts} samples, nfft {nfft})."
        )

    nfreq = pad_to // 2  # tanpa baris frekuensi 0 (dibuang ObsPy)
    factor = int(np.ceil(nfreq / _REDUCED_FREQ_ROWS))
    group_starts = np.arange(0, nfreq, factor)
    cols_per_chunk = max(1, _CHUNK_CELLS // (nfreq + 1))

    reduced = np.empty((len(group_starts), ncols), dtype=np.float32)
    global_min = np.inf
    global_max = -np.inf

    with np.errstate(divide="ignore"):
        for c0 in range(0, ncols, cols_per_chunk):
            c1 = min(ncols, c0 + cols_per_chunk)
            segment = data[c0 * step:(c1 - 1) * step + nfft]
            power, _, _ = mlab.specgram(
                segment, Fs=samp_rate, NFFT=nfft, pad_to=pad_to,
                noverlap=nlap,
            )
            power_db = 10 * np.log10(power[1:, :])
            global_min = min(global_min, float(power_db.min()))
            global_max = max(global_max, float(power_db.max()))
            reduced[:, c0:c1] = np.maximum.reduceat(
                power_db, group_starts, axis=0
            )

    freq_step = samp_rate / pad_to
    times = (np.arange(ncols) * step + nfft / 2) / samp_rate
    halfbin_time = (times[1] - times[0]) / 2.0
    halfbin_freq = freq_step / 2.0
    extent = (
        times[0] - halfbin_time, times[-1] + halfbin_time,
        freq_step - halfbin_freq, nfreq * freq_step + halfbin_freq,
    )
    ax.imshow(
        np.flipud(reduced), interpolation="nearest", extent=extent,
        cmap="viridis", vmin=global_min, vmax=global_max,
    )
    ax.axis("tight")
    ax.set_xlim(0, npts / samp_rate)
    ax.grid(False)


@router.get("/spectrogram")
def get_spectrogram(
    network: str = None,
    station: str = None,
    location: str = None,
    channel: str = Query(...),
    start_time: str = None,
    end_time: str = None,
    session_id: str = None,
    trim_start: str = None,
    trim_end: str = None,
    db: Session = Depends(get_db),
):
    """
    Generate spectrogram dari RAW full-resolution waveform.

    Mendukung FDSN (network/station/location/start_time/end_time)
    dan Local File (session_id). Trim hanya mengubah rentang
    waktu — Filter TIDAK diterapkan. Hasil berupa base64 PNG.
    """
    logger.info(
        "Spectrogram %s.%s %s (session=%s)",
        network, station, channel, session_id,
    )

    # 1. Get raw full-resolution Stream
    if session_id:
        stream = get_upload_stream(session_id)
        if stream is None:
            raise HTTPException(
                404, "Upload session not found."
            )
    elif network and station and start_time and end_time:
        stream = get_waveform(
            db=db,
            network=network,
            station=station,
            location=location or "*",
            channel=channel,
            start_time=start_time,
            end_time=end_time,
        )
    else:
        raise HTTPException(
            400,
            "Provide either session_id or "
            "(network, station, start_time, end_time).",
        )

    # 2. Apply Trim to RAW (only Trim, no Filter)
    if trim_start and trim_end:
        # Salin HANYA trace yang cocok (bukan seluruh file upload); urutan
        # trim -> pilih trace pertama tetap sama seperti sebelumnya.
        stream = Stream(traces=[
            tr.copy()
            for tr in matching_traces(
                stream, network, station, location, channel
            )
        ])
        stream.trim(
            UTCDateTime(trim_start),
            UTCDateTime(trim_end),
        )

    # 3. Pilih trace berdasarkan identity lengkap. Untuk local upload,
    # satu session dapat memiliki beberapa station dengan channel sama;
    # memilih channel saja akan selalu mengambil trace pertama.
    trace = select_trace(stream, network, station, location, channel)

    if trace is None:
        raise HTTPException(
            404,
            "Trace tidak ditemukan untuk identity "
            f"{network}.{station}.{location}.{channel}.",
        )

    # Cache RAM (ephemeral) — HIT tanpa recompute.
    cache_key = make_cache_key(
        "gap-aware-v1",
        network, station, location, channel,
        start_time, end_time, trim_start, trim_end, session_id,
    )
    cached = spectrogram_cache.get(cache_key)
    if cached is not None:
        logger.info("SPECTROGRAM CACHE HIT %s.%s %s", network, station, channel)
        return {
            "channel": channel,
            "spectrogram": cached,
        }

    # 4. Compute spectrogram dari raw full-resolution data.
    duration = len(trace.data) / trace.stats.sampling_rate
    wlen = max(
        duration / 1000.0,
        128.0 / trace.stats.sampling_rate,
    )

    # Figure horizontal agar area data Spectrogram mengikuti
    # proporsi area plotting Waveform (lebar mendominasi), bukan
    # kotak kecil. Axes dibuat eksplisit dan diteruskan ke
    # obspy_spectrogram() — algoritma PSD/spectrogram tidak
    # berubah, hanya figure/axes layout. Aspect imshow default
    # ('equal') dipertahankan sehingga sumbu waktu/frekuensi
    # tidak terdistorsi.
    # matplotlib.pyplot memakai state global dan tidak thread-safe; request
    # spectrogram paralel (satu per trace) harus diserialkan dengan lock
    # yang sama dengan PSD/HVSR agar PNG tidak blank/rusak.
    with PLOT_LOCK:
        fig = plt.figure(figsize=(12, 3))
        try:
            ax = fig.add_subplot(111)

            if _has_masked_gap(trace):
                _render_gap_aware_spectrogram(
                    ax,
                    trace,
                    wlen,
                )
            elif _needs_reduced_spectrogram(trace, wlen):
                _render_reduced_spectrogram(ax, trace, wlen)
            else:
                obspy_spectrogram(
                    trace.data,
                    samp_rate=trace.stats.sampling_rate,
                    per_lap=0.5,
                    wlen=wlen,
                    dbscale=True,
                    cmap="viridis",
                    title=(
                        f"{trace.stats.network}.{trace.stats.station}."
                        f"{trace.stats.channel}"
                    ),
                    show=False,
                    axes=ax,
                )

            # Ketika `axes` diteruskan, obspy_spectrogram() mengembalikan
            # lebih awal dan TIDAK mengatur label sumbu/title. Set ulang
            # di sini supaya output identik dengan perilaku sebelumnya
            # (tanpa `axes`), selain ukuran figure yang kini horizontal.
            # Murni tipografi label (ukuran font/pad), bukan algoritma.
            ax.tick_params(axis="both", labelsize=6.5, pad=1.5)
            ax.set_xlabel("Time [s]", fontsize=7.5)
            ax.set_ylabel("Frequency [Hz]", fontsize=7.5, labelpad=0.5)
            ax.set_title(
                f"{trace.stats.network}.{trace.stats.station}."
                f"{trace.stats.channel}",
                fontsize=9,
            )

            # 5. Render ke PNG → base64
            buf = io.BytesIO()
            fig.savefig(buf, format="png", dpi=100, bbox_inches="tight")
        finally:
            # Selalu tutup figure (sebelumnya bocor bila render gagal).
            plt.close(fig)

    buf.seek(0)
    b64 = base64.b64encode(buf.read()).decode()
    spectrogram_cache.put(cache_key, b64)
    logger.info("SPECTROGRAM CACHE PUT %s.%s %s", network, station, channel)
    return {
        "channel": channel,
        "spectrogram": b64,
    }