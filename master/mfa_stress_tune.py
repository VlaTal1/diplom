"""
Те саме тюнінгування ваг (energy/duration/F0), що й tune_stress_acoustic.py,
але замість наближеного peak-picking по word-level таймстемпах Vosk —
ТОЧНІ межі кожної голосної фонеми з forced alignment (Montreal Forced
Aligner, модель ukrainian_mfa). Порівнює той самий приріст точності на тій
самій розміченій вибірці (stress_samples/), щоб чесно оцінити, наскільки
покращення сегментації важливіше за підбір ваг ознак.

Передумова: вже виконано
    mfa align mfa_corpus ukrainian_mfa ukrainian_mfa mfa_output
і отримано mfa_output/vals-record.TextGrid.

Запуск: .venv-vosk/bin/python3 mfa_stress_tune.py
"""

import csv
import json

import numpy as np
from vosk import Model, SetLogLevel

from stress_acoustic import F0_MAX_HZ, F0_MIN_HZ, F0_VOICING_THRESHOLD
from stress_benchmark import align_words, run_recognizer_with_words
from stress_dictionary import count_vowels, reference_stress_indices
from textgrid_utils import parse_textgrid
from vosk_benchmark import AUDIO_PATH, MODEL_PATH, REFERENCE_TEXT, TARGET_SR, load_audio_16k_mono_pcm16, normalize

SetLogLevel(-1)

VOWEL_PHONES = {"a", "ɑ", "ɐ", "e", "ɛ", "i", "iː", "ɪ", "o", "ɔ", "u", "ʊ"}
TEXTGRID_PATH = "mfa_output/vals-record.TextGrid"


def frame_f0_scalar(audio: np.ndarray, sr: int) -> float:
    """Середній F0 (Гц) по озвучених кадрах короткого сегмента; 0, якщо жодного озвученого."""
    frame_len = min(len(audio), max(1, int(sr * 0.025)))
    hop_len = max(1, int(sr * 0.010))
    lag_min = max(1, int(sr / F0_MAX_HZ))
    lag_max = int(sr / F0_MIN_HZ)
    window = np.hanning(frame_len) if frame_len > 1 else np.ones(1)

    voiced_f0 = []
    for start in range(0, max(1, len(audio) - frame_len + 1), hop_len):
        seg = audio[start:start + frame_len]
        if len(seg) < frame_len:
            seg = np.pad(seg, (0, frame_len - len(seg)))
        seg = seg * window
        ac = np.correlate(seg, seg, mode="full")[frame_len - 1:]
        ac0 = ac[0] + 1e-12
        hi = min(lag_max, len(ac) - 1)
        if hi <= lag_min:
            continue
        peak_lag = lag_min + int(np.argmax(ac[lag_min:hi]))
        if ac[peak_lag] / ac0 > F0_VOICING_THRESHOLD:
            voiced_f0.append(sr / peak_lag)
    return float(np.mean(voiced_f0)) if voiced_f0 else 0.0


def main():
    tiers = parse_textgrid(TEXTGRID_PATH)
    mfa_words = [(t, s, e) for t, s, e in tiers["words"] if t.strip()]
    phones = tiers["phones"]

    pcm_bytes, _ = load_audio_16k_mono_pcm16(AUDIO_PATH)
    audio = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float64) / 32767.0

    print("Завантаження моделі Vosk і розпізнавання (для того самого списку 59 слів)...")
    model = Model(MODEL_PATH)
    ref_words = normalize(REFERENCE_TEXT).split()
    _, hyp_words, _ = run_recognizer_with_words(model, TARGET_SR, pcm_bytes)
    matched = align_words(ref_words, hyp_words)

    blind = {int(r["index"]): r for r in csv.DictReader(open("stress_samples/manifest_blind.csv", encoding="utf-8"))}

    samples = []
    idx = 0
    mismatched_vowel_count = 0
    for word, _, _, _, ref_index in matched:
        n_vowels = count_vowels(word)
        if n_vowels <= 1:
            continue
        ref_indices = reference_stress_indices(word)
        if ref_indices is None:
            continue

        idx += 1
        human_raw = blind[idx]["human_stress"].strip()
        assert blind[idx]["word"] == word, f"Розбіжність порядку на індексі {idx}: {blind[idx]['word']} != {word}"
        if not human_raw:
            continue

        mword, wstart, wend = mfa_words[ref_index]
        assert mword == word

        vowel_phones = [(t, s, e) for t, s, e in phones if s >= wstart - 1e-6 and e <= wend + 1e-6 and t in VOWEL_PHONES]
        if len(vowel_phones) != n_vowels:
            mismatched_vowel_count += 1
            continue  # словникова к-сть голосних не збіглася з тим, що вирівняв MFA — пропускаємо, не гадаємо

        energy, duration, pitch = [], [], []
        for _, s, e in vowel_phones:
            seg = audio[int(s * TARGET_SR):int(e * TARGET_SR)]
            energy.append(np.sqrt(np.mean(seg**2) + 1e-12) if len(seg) else 0.0)
            duration.append(e - s)
            pitch.append(frame_f0_scalar(seg, TARGET_SR))

        def z(x):
            x = np.array(x, dtype=np.float64)
            std = x.std()
            return (x - x.mean()) / std if std > 1e-9 else np.zeros_like(x)

        samples.append({
            "word": word,
            "energy_z": z(energy),
            "duration_z": z(duration),
            "f0_z": z(pitch),
            "human": int(human_raw),
            "reference": ref_indices,
        })

    print(f"Зразків з голосними, що збіглися зі словником: {len(samples)} "
          f"(пропущено через розбіжність к-сті голосних: {mismatched_vowel_count})\n")

    def acc_for_weights(items, we, wd, wf):
        correct = 0
        for s in items:
            scores = we * s["energy_z"] + wd * s["duration_z"] + wf * s["f0_z"]
            pred = int(np.argmax(scores)) + 1
            correct += pred == s["human"]
        return correct / len(items)

    print("=== Точність на повній вибірці (для довідки, без CV) ===")
    for name, (we, wd, wf) in {
        "лише енергія": (1.0, 0.0, 0.0),
        "лише тривалість": (0.0, 1.0, 0.0),
        "лише F0": (0.0, 0.0, 1.0),
        "попередні ваги (0.3/0.6/0.1)": (0.3, 0.6, 0.1),
    }.items():
        print(f"{name:<35} {acc_for_weights(samples, we, wd, wf):.1%}")

    best = (0, None)
    for we in np.arange(0, 1.01, 0.1):
        for wd in np.arange(0, 1.01 - we, 0.1):
            wf = round(1 - we - wd, 2)
            a = acc_for_weights(samples, we, wd, wf)
            if a > best[0]:
                best = (a, (round(we, 1), round(wd, 1), wf))
    print(f"\nНайкраща комбінація на повній вибірці: {best[1]} -> {best[0]:.1%} (можливе перенавчання)")

    # 5-fold CV для чесної оцінки
    rng = np.random.default_rng(0)
    idxs = np.arange(len(samples))
    rng.shuffle(idxs)
    k = 5
    folds = np.array_split(idxs, k)
    test_correct = test_total = 0
    for i in range(k):
        test_idx = folds[i]
        train_idx = np.concatenate([folds[j] for j in range(k) if j != i])
        train_items = [samples[t] for t in train_idx]
        test_items = [samples[t] for t in test_idx]

        best_train = (0, None)
        for we in np.arange(0, 1.01, 0.1):
            for wd in np.arange(0, 1.01 - we, 0.1):
                wf = round(1 - we - wd, 2)
                a = acc_for_weights(train_items, we, wd, wf)
                if a > best_train[0]:
                    best_train = (a, (round(we, 1), round(wd, 1), wf))
        we, wd, wf = best_train[1]
        tacc = acc_for_weights(test_items, we, wd, wf)
        test_correct += round(tacc * len(test_items))
        test_total += len(test_items)
        print(f"fold {i}: ваги={best_train[1]} train={best_train[0]:.1%} test={tacc:.1%} (n_test={len(test_items)})")

    print(f"\nЧесна крос-валідована точність (MFA-межі): {test_correct/test_total:.1%}")


if __name__ == "__main__":
    main()
