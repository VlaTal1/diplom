"""
Одноразовий скрипт підбору формули акустичного скорингу складів на розміченій
вибірці (stress_samples/manifest_blind.csv, вже заповнена людиною).

Порівнює кілька варіантів "де наголос" (енергія / тривалість / основний тон)
проти slух людини, щоб обрати найкращий емпірично, а не за теорією. Переможець
переноситься у stress_acoustic.py вручну.

Запуск: .venv-vosk/bin/python3 tune_stress_acoustic.py
"""

import csv
import json

import numpy as np
from scipy.signal import find_peaks

from stress_acoustic import FRAME_MS, HOP_MS, _frame_rms
from vosk_benchmark import AUDIO_PATH, TARGET_SR, load_audio_16k_mono_pcm16

pcm_bytes, _ = load_audio_16k_mono_pcm16(AUDIO_PATH)
audio_full = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float64) / 32767.0

bres = json.load(open("stress_benchmark_results.json", encoding="utf-8"))
bres_words = [w for w in bres["words"] if not w["trivial"]]

blind = {int(r["index"]): r for r in csv.DictReader(open("stress_samples/manifest_blind.csv", encoding="utf-8"))}
hidden = json.load(open("stress_samples/ground_truth_hidden.json", encoding="utf-8"))

samples = []
for b, h in zip(bres_words, hidden):
    human = blind[h["index"]]["human_stress"].strip()
    if not human:
        continue
    start_sample = max(0, int(b["start"] * TARGET_SR))
    end_sample = min(len(audio_full), int(b["end"] * TARGET_SR))
    seg = audio_full[start_sample:end_sample]
    samples.append({"word": b["word"], "n_syllables": b["n_syllables"], "audio": seg, "human": int(human)})

print(f"Зразків з розміткою: {len(samples)}")


def frame_f0(audio: np.ndarray, sr: int, n_expected_frames: int, fmin=75, fmax=400) -> np.ndarray:
    frame_len = max(1, int(sr * FRAME_MS / 1000))
    hop_len = max(1, int(sr * HOP_MS / 1000))
    lag_min, lag_max = int(sr / fmax), int(sr / fmin)
    window = np.hanning(frame_len)

    f0 = np.zeros(n_expected_frames)
    for i in range(n_expected_frames):
        start = i * hop_len
        seg = audio[start:start + frame_len]
        if len(seg) < frame_len:
            seg = np.pad(seg, (0, frame_len - len(seg)))
        seg = seg * window
        ac = np.correlate(seg, seg, mode="full")[frame_len - 1:]
        ac0 = ac[0] + 1e-12
        lo, hi = lag_min, min(lag_max, len(ac) - 1)
        if hi <= lo:
            continue
        window_ac = ac[lo:hi]
        peak_lag = lo + int(np.argmax(window_ac))
        peak_val = ac[peak_lag] / ac0
        if peak_val > 0.3:
            f0[i] = sr / peak_lag
    return f0


def get_peaks(smoothed: np.ndarray, n_syllables: int):
    if len(smoothed) < n_syllables:
        grid = np.linspace(0, len(smoothed) - 1, n_syllables).astype(int)
        return sorted(set(grid.tolist()))
    min_distance = max(1, len(smoothed) // (n_syllables * 2))
    peaks, props = find_peaks(smoothed, distance=min_distance, prominence=smoothed.max() * 0.05)
    if len(peaks) < n_syllables:
        grid = np.linspace(0, len(smoothed) - 1, n_syllables).astype(int)
        peaks = np.array(sorted(set(peaks.tolist()) | set(grid.tolist())))
    top = sorted(sorted(peaks, key=lambda p: smoothed[p], reverse=True)[:n_syllables])
    return top


def duration_at(smoothed, p, frac=0.7):
    half = smoothed[p] * frac
    left = p
    while left > 0 and smoothed[left - 1] >= half:
        left -= 1
    right = p
    while right < len(smoothed) - 1 and smoothed[right + 1] >= half:
        right += 1
    return right - left + 1


def evaluate(score_fn) -> float:
    correct = 0
    for s in samples:
        rms = _frame_rms(s["audio"], TARGET_SR)
        smoothed = np.convolve(rms, np.ones(min(3, len(rms))) / min(3, len(rms)), mode="same")
        f0 = frame_f0(s["audio"], TARGET_SR, len(smoothed))
        peaks = get_peaks(smoothed, s["n_syllables"])
        scores = [score_fn(smoothed, f0, p) for p in peaks]
        predicted = int(np.argmax(scores)) + 1
        correct += predicted == s["human"]
    return correct / len(samples)


variants = {
    "V0 baseline (energy * (1+0.1*dur))": lambda sm, f0, p: sm[p] * (1 + 0.1 * duration_at(sm, p)),
    "V1 energy only (no duration bonus)": lambda sm, f0, p: sm[p],
    "V2 energy * duration, capped dur<=5": lambda sm, f0, p: sm[p] * (1 + 0.1 * min(duration_at(sm, p), 5)),
    "V3 energy + f0 (z-norm per word)": None,  # обробляється окремо нижче (потрібна нормалізація по слову)
    "V4 energy * duration * (1+f0 bonus)": None,
}


def evaluate_with_f0(mode: str) -> float:
    correct = 0
    for s in samples:
        rms = _frame_rms(s["audio"], TARGET_SR)
        smoothed = np.convolve(rms, np.ones(min(3, len(rms))) / min(3, len(rms)), mode="same")
        f0 = frame_f0(s["audio"], TARGET_SR, len(smoothed))
        peaks = get_peaks(smoothed, s["n_syllables"])

        f0_at_peaks = np.array([f0[p] for p in peaks])
        voiced = f0_at_peaks > 0
        if voiced.sum() >= 2 and f0_at_peaks[voiced].std() > 1e-6:
            f0_z = np.zeros_like(f0_at_peaks)
            f0_z[voiced] = (f0_at_peaks[voiced] - f0_at_peaks[voiced].mean()) / f0_at_peaks[voiced].std()
        else:
            f0_z = np.zeros_like(f0_at_peaks)

        energy = np.array([smoothed[p] for p in peaks])
        energy_z = (energy - energy.mean()) / (energy.std() + 1e-9)
        dur = np.array([duration_at(smoothed, p) for p in peaks])
        dur_z = (dur - dur.mean()) / (dur.std() + 1e-9)

        if mode == "energy_f0":
            scores = 0.7 * energy_z + 0.3 * f0_z
        elif mode == "energy_dur_f0":
            scores = 0.5 * energy_z + 0.3 * dur_z + 0.2 * f0_z
        else:
            raise ValueError(mode)

        predicted = int(np.argmax(scores)) + 1
        correct += predicted == s["human"]
    return correct / len(samples)


print("\n=== Результати (точність vs людський слух) ===")
for name, fn in variants.items():
    if fn is None:
        continue
    acc = evaluate(fn)
    print(f"{name:<45} {acc:.1%}")

for mode, label in [("energy_f0", "V3 energy_z*0.7 + f0_z*0.3"), ("energy_dur_f0", "V4 energy_z*0.5+dur_z*0.3+f0_z*0.2")]:
    acc = evaluate_with_f0(mode)
    print(f"{label:<45} {acc:.1%}")
