import threading

# matplotlib.pyplot memakai state global dan tidak thread-safe. Semua kode
# yang memanggil plt.figure()/savefig()/close() (PSD, HVSR, Spectrogram)
# harus mengambil lock yang SAMA ini.
PLOT_LOCK = threading.Lock()
