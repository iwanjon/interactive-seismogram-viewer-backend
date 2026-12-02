import base64
import logging
import os
import tempfile
import threading
import warnings

from obspy.signal import PPSD

from app.core.config import (
    PPSD_LENGTH_SECONDS,
    PPSD_OVERLAP,
)

logger = logging.getLogger(__name__)

# matplotlib.pyplot global-state tidak thread-safe. Beberapa request
# PSD paralel (mis. SHE/SHN/SHZ) memanggil PPSD.plot() bersamaan →
# plt.figure()/plt.savefig()/plt.close() di thread berbeda bisa
# menghasilkan PNG blank/parsial. Lock ini menserialkan tahap plot.
from app.services.plot_lock import PLOT_LOCK as _PLOT_LOCK  # noqa: E402


def compute_psd_image(
    trace,
    inventory,
    ppsd_length=None,
    overlap=None,
):
    """
    Hitung PSD menggunakan ObsPy PPSD dan render ke PNG (base64).

    - Menggunakan Inventory (StationXML) utk instrument response
      correction (PPSD mengoreksi response secara internal).
    - `ppsd_length` & `overlap` default dari config (PPSD_LENGTH_SECONDS,
      PPSD_OVERLAP) — keduanya memengaruhi hasil dan masuk cache key.
    - Waveform lebih pendek dari ppsd_length -> ValueError (error jelas),
      TIDAK ada fallback ke durasi yang lebih pendek.
    - Output: PNG base64 (konsisten dgn mekanisme image spectrogram).
    """
    if ppsd_length is None:
        ppsd_length = PPSD_LENGTH_SECONDS
    if overlap is None:
        overlap = PPSD_OVERLAP

    duration = trace.stats.endtime - trace.stats.starttime

    if duration < ppsd_length:
        raise ValueError(
            f"Waveform terlalu pendek untuk PSD "
            f"(durasi {duration:.1f}s < ppsd_length {ppsd_length}s)."
        )

    # skip_on_gaps=True: ObsPy PPSD secara default (False) mengisi gap
    # pada masked trace dengan NOL sebelum memotongnya jadi segmen
    # ppsd_length ([McNamara2004] behavior) — ini melanggar aturan gap
    # tidak boleh diisi/dihilangkan. Dengan True, segmen yang beririsan
    # dengan gap dilewati sepenuhnya; hanya segmen data valid penuh yang
    # dipakai untuk PSD, persis seperti spectrogram gap-aware Local/FDSN.
    ppsd = PPSD(
        stats=trace.stats,
        metadata=inventory,
        ppsd_length=float(ppsd_length),
        overlap=overlap,
        skip_on_gaps=True,
    )

    # ObsPy tidak melempar error bila response tidak cocok / segmen
    # dilewati; ia hanya mengeluarkan warning dan tidak memproses segmen.
    # Tangkap warning itu agar penyebab sebenarnya bisa dilaporkan.
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        ppsd.add(trace)

    if not ppsd.times_processed:
        if duration >= ppsd_length:
            messages = [" ".join(str(w.message).split()) for w in caught]
            detail = next(
                (m for m in messages if "response" in m.lower()),
                messages[0] if messages else "tidak ada keterangan",
            )[:220]
            logger.warning(
                "PSD no valid segment for %s: %s", trace.id, detail
            )
            raise ValueError(
                f"PSD tidak dapat dihitung untuk {trace.id}: tidak ada "
                f"segmen {ppsd_length:.0f}s yang valid. Penyebab umum: "
                "response instrumen tidak cocok dengan trace ini, atau "
                f"gap data. Detail ObsPy: {detail}"
            )
        raise ValueError(
            f"Waveform terlalu pendek untuk PSD "
            f"(minimal {ppsd_length}s)."
        )

    ppsd.calculate_histogram()

    fd, path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        with _PLOT_LOCK:
            ppsd.plot(
                filename=path,
                show=False,
                show_noise_models=True,
                show_percentiles=True,
                percentiles=[50],
                grid=True,
            )
        with open(path, "rb") as f:
            data = f.read()
    finally:
        if os.path.exists(path):
            os.remove(path)

    return base64.b64encode(data).decode()