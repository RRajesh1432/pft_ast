"""
PFT-AST Audio Processor — Paper-Aligned
=========================================
Paper Section 3.2: Log-Mel Spectrogram Features

Exact preprocessing pipeline from the paper:
  - 25 ms Hanning window
  - 10 ms hop
  - STFT → mel filterbank H_m(f) with 128 mel bands
  - Log transform: S(m,τ) = log(M(m,τ) + ε)

The ASTFeatureExtractor internally applies these parameters.
We also generate visualisations matching Figure 2 in the paper.
"""

import matplotlib
matplotlib.use("Agg")

import numpy as np
import librosa
import librosa.display
import matplotlib.pyplot as plt
import io
import base64

# ── Paper-specified preprocessing constants (Section 3.2) ─────────────────────
TARGET_SR     = 16000    # AST standard sample rate
N_MELS        = 128      # "mel filterbank H_m(f) comprising 128 mel bands"
WIN_LENGTH_MS = 25       # "25 ms Hanning window"
HOP_LENGTH_MS = 10       # "10 ms hop"
EPSILON       = 1e-6     # ε in S(m,τ) = log(M(m,τ) + ε)
FMAX          = 8000     # mel filterbank upper frequency


def _ms_to_samples(ms, sr):
    return int(sr * ms / 1000)


def load_audio(path):
    """Load and normalise audio at TARGET_SR, mono."""
    waveform, sr = librosa.load(path, sr=TARGET_SR, mono=True)
    # Normalise peak amplitude
    peak = np.max(np.abs(waveform))
    if peak > 0:
        waveform = waveform / peak
    return waveform, sr


def generate_spectrogram_base64(waveform, sr):
    """
    Log-mel spectrogram visualisation — matches paper Figure 2.

    Uses exact parameters from Section 3.2:
      S(m,τ) = log(M(m,τ) + ε)
      M(m,τ) = Σ_f H_m(f) · |X(τ,f)|²
    """
    win_len = _ms_to_samples(WIN_LENGTH_MS, sr)   # 25ms
    hop_len = _ms_to_samples(HOP_LENGTH_MS, sr)   # 10ms

    # Power mel spectrogram M(m,τ)
    S_power = librosa.feature.melspectrogram(
        y=waveform, sr=sr,
        n_mels=N_MELS,
        win_length=win_len,
        hop_length=hop_len,
        window="hann",         # Hanning window (paper Section 3.2)
        fmax=FMAX,
    )
    # Log transform: S(m,τ) = log(M(m,τ) + ε)
    S_log = np.log(S_power + EPSILON)

    fig, ax = plt.subplots(figsize=(9, 3.0))
    fig.patch.set_facecolor("#FFFFFF")
    ax.set_facecolor("#F8FAFF")

    img = librosa.display.specshow(
        S_log, sr=sr,
        x_axis="time", y_axis="mel",
        win_length=win_len, hop_length=hop_len,
        fmax=FMAX, cmap="viridis", ax=ax,
    )
    cbar = plt.colorbar(img, ax=ax)
    cbar.set_label("log magnitude", fontsize=7, color="#64748B")
    cbar.ax.tick_params(labelsize=6, colors="#64748B")

    ax.set_title(
        f"Log-Mel Spectrogram  |  128 mel bands · 25 ms window · 10 ms hop",
        fontsize=8.5, color="#1E293B", pad=6
    )
    ax.set_xlabel("Time (s)", fontsize=8, color="#64748B")
    ax.set_ylabel("Mel frequency", fontsize=8, color="#64748B")
    ax.tick_params(labelsize=7, colors="#64748B")

    plt.tight_layout(pad=0.8)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=110, facecolor="#FFFFFF", bbox_inches="tight")
    plt.close(fig)
    buf.seek(0)
    return base64.b64encode(buf.read()).decode("utf-8")


def generate_waveform_base64(waveform, sr):
    """Normalised waveform plot."""
    duration = len(waveform) / sr
    t        = np.linspace(0, duration, len(waveform))

    fig, ax = plt.subplots(figsize=(9, 1.8))
    fig.patch.set_facecolor("#FFFFFF")
    ax.set_facecolor("#F8FAFF")

    ax.fill_between(t, waveform, 0, where=(waveform >= 0), color="#4361EE", alpha=0.75)
    ax.fill_between(t, waveform, 0, where=(waveform < 0),  color="#7B61FF", alpha=0.75)
    ax.axhline(0, color="#CBD5E1", linewidth=0.6, zorder=0)
    ax.set_xlim(0, duration)
    ax.set_ylim(-1.05, 1.05)
    ax.set_xlabel("Time (s)", fontsize=8, color="#64748B")
    ax.set_ylabel("Amplitude", fontsize=8, color="#64748B")
    ax.set_title("Normalised Waveform", fontsize=8.5, color="#1E293B", pad=4)
    ax.tick_params(labelsize=7, colors="#64748B")

    plt.tight_layout(pad=0.6)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=110, facecolor="#FFFFFF", bbox_inches="tight")
    plt.close(fig)
    buf.seek(0)
    return base64.b64encode(buf.read()).decode("utf-8")
