"""Measure how energetic a track sounds, as a second opinion next to Mixed In
Key's 1-10 Energy.

Mixed In Key doesn't publish its formula, but says its score mostly follows
high-frequency content (bright hi-hats, sharp synths) and how intense the
arrangement is. So this measures four things from a ~60 second excerpt out
of the middle of the track:

- loudness_db: average RMS level in dBFS (louder masters feel bigger)
- brightness: share of spectral energy above 4 kHz (MIK's main signal)
- centroid_hz: spectral centroid, a second brightness measure
- onset_rate: note/drum hits per second (how busy the beat is)

plus the BPM Serato already knows. Only numpy and soundfile are used (no
librosa/numba), which keeps the desktop app small. Nothing here writes to
the audio file.

Scoring has two modes. With at least MIN_CALIBRATION tracks that also have a
Mixed In Key energy, a least-squares fit maps the features onto that
library's own MIK scale, so a 7 here means roughly what a 7 means in that
DJ's library. Without enough MIK data, a fixed default formula is used.
"""

from __future__ import annotations

import math
import os
from dataclasses import asdict, dataclass

import numpy as np

# Formats libsndfile (via soundfile) can decode. M4A/AAC/ALAC isn't one of
# them, so those are listed as skipped rather than silently missing.
SUPPORTED_EXTENSIONS = {".mp3", ".wav", ".wave", ".aif", ".aiff", ".aifc", ".flac", ".ogg"}

EXCERPT_SECONDS = 60.0
FRAME = 2048
HOP = 1024
BRIGHT_CUTOFF_HZ = 4000.0
BASS_CUTOFF_HZ = 150.0
MIN_FLUX_SCALE = 20.0
MIN_CALIBRATION = 30

# Bump when the features change, so cached results are redone.
ANALYZER_VERSION = 1

FEATURE_NAMES = ("loudness_db", "brightness", "centroid_hz", "onset_rate", "bpm")


class EnergyAnalysisError(RuntimeError):
    pass


@dataclass
class EnergyFeatures:
    loudness_db: float
    brightness: float
    centroid_hz: float
    onset_rate: float
    duration: float

    def to_dict(self) -> dict:
        return asdict(self)


def is_supported(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in SUPPORTED_EXTENSIONS


def load_excerpt(path: str, seconds: float = EXCERPT_SECONDS) -> tuple[np.ndarray, int, float]:
    """Mono float32 samples from the middle of the track, its sample rate and
    the full track's duration in seconds."""
    import soundfile as sf  # imported lazily so the rest of the app never needs it

    if not os.path.isfile(path):
        raise EnergyAnalysisError("File not found")
    if not is_supported(path):
        raise EnergyAnalysisError(f"Unsupported format ({os.path.splitext(path)[1] or 'no extension'})")
    try:
        with sf.SoundFile(path) as f:
            sr = f.samplerate
            total = f.frames
            want = int(seconds * sr)
            start = max(0, (total - want) // 2) if total > want else 0
            if start and f.seekable():
                f.seek(start)
            data = f.read(min(want, total) if total > 0 else want, dtype="float32", always_2d=True)
    except EnergyAnalysisError:
        raise
    except Exception as exc:  # soundfile raises its own LibsndfileError, RuntimeError, etc.
        raise EnergyAnalysisError(f"Couldn't decode audio: {exc}") from exc
    if data.size == 0:
        raise EnergyAnalysisError("No audio data")
    duration = total / sr if total > 0 else len(data) / sr
    return data.mean(axis=1), sr, duration


@dataclass
class FrameFeatures:
    """Per-frame measurements (one frame every HOP samples). Importable on
    its own so other tools (e.g. LiteBoard's section scanner) can reduce
    them over their own time windows instead of the whole excerpt."""

    sr: int
    hop: int
    rms: np.ndarray  # linear RMS per frame
    power: np.ndarray  # (frames, bins) power spectrum
    freqs: np.ndarray  # bin centre frequencies in Hz
    flux: np.ndarray  # positive log-spectral flux, len(frames) - 1

    @property
    def frames_per_second(self) -> float:
        return self.sr / self.hop


def frame_features(samples: np.ndarray, sr: int) -> FrameFeatures:
    samples = np.asarray(samples, dtype=np.float32)
    if len(samples) < FRAME * 4:
        raise EnergyAnalysisError("Track too short to analyze")
    n_frames = 1 + (len(samples) - FRAME) // HOP
    idx = np.arange(FRAME)[None, :] + HOP * np.arange(n_frames)[:, None]
    frames = samples[idx]
    rms = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1))
    spectrum = np.abs(np.fft.rfft(frames * np.hanning(FRAME).astype(np.float32), axis=1)).astype(np.float64)
    flux = np.maximum(np.diff(np.log1p(spectrum * 10.0), axis=0), 0.0).sum(axis=1)
    return FrameFeatures(sr=sr, hop=HOP, rms=rms, power=spectrum**2, freqs=np.fft.rfftfreq(FRAME, 1.0 / sr), flux=flux)


def summarize(ff: FrameFeatures, start: int = 0, end: int | None = None) -> dict:
    """Loudness, brightness, bass share, centroid and onset rate over frames
    [start, end). Used for the whole excerpt here, and per window by
    windowed_features()."""
    end = len(ff.rms) if end is None else end
    rms = ff.rms[start:end]
    power = ff.power[start:end]
    voiced = rms > 1e-4  # ignore silent stretches so they don't drag the level down
    level = float(np.mean(rms[voiced] ** 2)) if voiced.any() else 0.0
    total = power.sum()
    mags = np.sqrt(power)
    mag_sum = mags.sum()
    return {
        "loudness_db": round(10 * math.log10(level), 2) if level > 0 else -90.0,
        "brightness": round(float(power[:, ff.freqs >= BRIGHT_CUTOFF_HZ].sum() / total), 4) if total > 0 else 0.0,
        "bass": round(float(power[:, ff.freqs < BASS_CUTOFF_HZ].sum() / total), 4) if total > 0 else 0.0,
        "centroid_hz": round(float((mags * ff.freqs[None, :]).sum() / mag_sum), 1) if mag_sum > 0 else 0.0,
        "onset_rate": round(_onset_rate(ff.flux[start : max(start, end - 1)], ff.frames_per_second, ff.flux.max()), 2),
    }


def windowed_features(samples: np.ndarray, sr: int, window_seconds: float = 4.0) -> list[dict]:
    """summarize() over consecutive windows, each with its start time."""
    ff = frame_features(samples, sr)
    step = max(1, int(round(window_seconds * ff.frames_per_second)))
    out = []
    for start in range(0, len(ff.rms), step):
        end = min(len(ff.rms), start + step)
        if end - start < 4:
            break
        out.append({"start": round(start / ff.frames_per_second, 2), **summarize(ff, start, end)})
    return out


def compute_features(samples: np.ndarray, sr: int, duration: float | None = None) -> EnergyFeatures:
    ff = frame_features(samples, sr)
    s = summarize(ff)
    return EnergyFeatures(
        loudness_db=s["loudness_db"],
        brightness=s["brightness"],
        centroid_hz=s["centroid_hz"],
        onset_rate=s["onset_rate"],
        duration=round(duration if duration is not None else len(samples) / sr, 1),
    )


def _onset_rate(flux: np.ndarray, frames_per_sec: float, scale: float | None = None) -> float:
    """Hits per second: peaks in log-spectral flux above a moving threshold.
    scale normalizes flux (pass the whole track's max so windows compare)."""
    if flux.size < 3:
        return 0.0
    # The floor keeps near-silent or perfectly steady audio (raw flux well
    # under 1) from having its noise normalized up into "hits"; real drums
    # and note changes produce flux in the hundreds.
    scale = max(scale if scale else flux.max(), MIN_FLUX_SCALE)
    flux = flux / scale
    window = max(3, int(frames_per_sec * 0.5))  # half-second local mean
    local_mean = np.convolve(flux, np.ones(window) / window, mode="same")
    threshold = 1.5 * local_mean + 0.1  # well above the local level, not just noise
    is_peak = (flux[1:-1] > flux[:-2]) & (flux[1:-1] >= flux[2:]) & (flux[1:-1] > threshold[1:-1])
    min_gap = max(1, int(frames_per_sec * 0.05))  # no two hits closer than ~50 ms
    last = -min_gap
    count = 0
    for i in np.flatnonzero(is_peak):
        if i - last >= min_gap:
            count += 1
            last = i
    return count / (len(flux) / frames_per_sec)


def analyze_file(path: str) -> EnergyFeatures:
    samples, sr, duration = load_excerpt(path)
    return compute_features(samples, sr, duration)


# ---------------------------------------------------------------- scoring


def parse_bpm(value) -> float | None:
    try:
        bpm = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if bpm <= 0:
        return None
    # Fold half/double-time readings into one 70-140 range so a 64 BPM
    # half-time read of a 128 track isn't treated as slow.
    while bpm < 70:
        bpm *= 2
    while bpm > 140:
        bpm /= 2
    return bpm


def _clip01(x: float) -> float:
    return min(1.0, max(0.0, x))


def default_score(features: dict, bpm: float | None) -> float:
    """1-10 from fixed ranges, used until there's enough MIK data to calibrate."""
    loud = _clip01((features["loudness_db"] + 24.0) / 16.0)  # -24 dBFS .. -8 dBFS
    bright = _clip01((features["brightness"] - 0.01) / 0.14)  # 1% .. 15% above 4 kHz
    busy = _clip01((features["onset_rate"] - 1.0) / 6.0)  # 1 .. 7 hits/sec
    tempo = _clip01(((bpm or 105.0) - 85.0) / 45.0)  # 85 .. 130 BPM
    combined = 0.3 * loud + 0.35 * bright + 0.25 * busy + 0.1 * tempo
    return 1.0 + 9.0 * combined


def _vector(features: dict, bpm: float | None) -> list[float]:
    return [
        features["loudness_db"],
        features["brightness"],
        features["centroid_hz"] / 1000.0,
        features["onset_rate"],
        bpm if bpm is not None else 105.0,
    ]


@dataclass
class EnergyModel:
    """Linear fit of MIK energy on standardized features (None = default formula)."""

    mean: list[float] | None = None
    std: list[float] | None = None
    coef: list[float] | None = None
    intercept: float = 0.0
    trained_on: int = 0

    @property
    def calibrated(self) -> bool:
        return self.coef is not None

    def score(self, features: dict, bpm: float | None) -> float:
        if not self.calibrated:
            raw = default_score(features, bpm)
        else:
            x = (np.array(_vector(features, bpm)) - np.array(self.mean)) / np.array(self.std)
            raw = float(x @ np.array(self.coef) + self.intercept)
        return min(10.0, max(1.0, raw))


def fit_model(samples: list[tuple[dict, float | None, int]], ridge: float = 1.0) -> EnergyModel:
    """samples: (features, bpm, mik_energy). Falls back to the default formula
    below MIN_CALIBRATION samples."""
    if len(samples) < MIN_CALIBRATION:
        return EnergyModel()
    X = np.array([_vector(f, b) for f, b, _ in samples], dtype=np.float64)
    y = np.array([e for _, _, e in samples], dtype=np.float64)
    mean = X.mean(axis=0)
    std = X.std(axis=0)
    std[std == 0] = 1.0
    Z = (X - mean) / std
    intercept = float(y.mean())
    # Ridge keeps the fit sane when features are correlated (brightness and centroid are).
    coef = np.linalg.solve(Z.T @ Z + ridge * np.eye(Z.shape[1]), Z.T @ (y - intercept))
    return EnergyModel(mean=mean.tolist(), std=std.tolist(), coef=coef.tolist(), intercept=intercept, trained_on=len(samples))
