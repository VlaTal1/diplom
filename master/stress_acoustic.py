"""
Акустичне визначення наголошеного складу в аудіо-сегменті одного слова.

Підхід (евристичний, без forced alignment на рівні фонем — модель Vosk
дає лише таймстемпи на рівні слів):

1. Кількість складів слова = кількість голосних літер (для укр. мови це
   практично завжди так, включно з я/ю/є/ї).
2. У межах аудіо-сегмента слова шукаємо N локальних максимумів короткочасної
   RMS-енергії — кандидатів на ядра складів (голосні зазвичай гучніші й
   довші за приголосні).
3. Кандидатів сортуємо за часом і зіставляємо з голосними зліва направо.
4. Для кожного кандидата рахуємо три ознаки — пікову енергію, тривалість
   плато над 70% висоти піку, і основний тон (F0, автокореляційним методом) —
   і об'єднуємо їх у зважену суму (кожна ознака z-нормалізована в межах
   слова, щоб бути порівнянною).

Ваги (0.3 енергія, 0.6 тривалість, 0.1 F0) підібрані емпірично на вибірці
59 слів зі stress_samples/ (порівняння з ручною слуховою розміткою,
дивись score_stress_samples.py) і перевірені 5-fold крос-валідацією:
- без жодної ваги на тривалість (лише енергія): ~46%
- ця комбінація на крос-валідації: ~56%
Тобто довгота складу виявилась НАДІЙНІШОЮ ознакою наголосу в цьому записі,
ніж сира гучність, — що узгоджується з фонетикою: в українській мові
наголошений склад передовсім довший, а вже потім — гучніший.

Це підсумкова, реалістична точність методу без форсованого фонемного
вирівнювання: ~55-60% узгодженості з людським слухом. Головне джерело
помилок — не ваги ознак, а неточність самих меж слова від Vosk та
кополодинамічні ефекти (подовження складу біля межі слова/паузи, що не
повʼязане з наголосом). Для суттєвого покращення потрібне вже фонемне
forced alignment, а не подальше тюнінгування цієї евристики.
"""

import numpy as np
from scipy.signal import find_peaks

FRAME_MS = 25.0
HOP_MS = 10.0
F0_MIN_HZ = 75.0
F0_MAX_HZ = 400.0
F0_VOICING_THRESHOLD = 0.3

W_ENERGY = 0.3
W_DURATION = 0.6
W_F0 = 0.1


def _frame_rms(audio: np.ndarray, sr: int) -> np.ndarray:
    frame_len = max(1, int(sr * FRAME_MS / 1000))
    hop_len = max(1, int(sr * HOP_MS / 1000))
    audio = audio.astype(np.float64)

    if len(audio) < frame_len:
        return np.array([np.sqrt(np.mean(audio**2) + 1e-12)])

    n_frames = 1 + (len(audio) - frame_len) // hop_len
    rms = np.empty(n_frames)
    for i in range(n_frames):
        start = i * hop_len
        seg = audio[start:start + frame_len]
        rms[i] = np.sqrt(np.mean(seg**2) + 1e-12)
    return rms


def _duration_at(smoothed: np.ndarray, peak: int, frac: float = 0.7) -> int:
    """К-сть кадрів плато над frac від висоти піку (proxy для довготи складу)."""
    half = smoothed[peak] * frac
    left = peak
    while left > 0 and smoothed[left - 1] >= half:
        left -= 1
    right = peak
    while right < len(smoothed) - 1 and smoothed[right + 1] >= half:
        right += 1
    return right - left + 1


def _frame_f0(audio: np.ndarray, sr: int, n_frames: int) -> np.ndarray:
    """F0 (Гц) для кожного з n_frames кадрів (та сама сітка, що й _frame_rms),
    автокореляційним методом. 0 — кадр не озвучений / впевненості замало."""
    frame_len = max(1, int(sr * FRAME_MS / 1000))
    hop_len = max(1, int(sr * HOP_MS / 1000))
    lag_min = max(1, int(sr / F0_MAX_HZ))
    lag_max = int(sr / F0_MIN_HZ)
    window = np.hanning(frame_len)

    audio = audio.astype(np.float64)
    f0 = np.zeros(n_frames)
    for i in range(n_frames):
        start = i * hop_len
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
            f0[i] = sr / peak_lag
    return f0


def _zscore(values: np.ndarray) -> np.ndarray:
    std = values.std()
    return (values - values.mean()) / std if std > 1e-9 else np.zeros_like(values)


def estimate_stress_syllable(audio: np.ndarray, sr: int, n_syllables: int) -> dict:
    """
    Визначає індекс (1-based, зліва направо) складу з найбільшою акустичною
    виразністю в межах слова.

    Повертає dict:
        stress_index — передбачений номер наголошеного складу (або None,
                        якщо в сегменті взагалі немає сигналу)
        scores        — акустичний показник кожного складу зліва направо
        confident     — False, якщо піків енергії було менше, ніж складів,
                         і довелось добудовувати кандидатів евристично
    """
    if n_syllables <= 0:
        return {"stress_index": None, "scores": [], "confident": False}
    if n_syllables == 1:
        return {"stress_index": 1, "scores": [], "confident": True}
    if len(audio) == 0:
        return {"stress_index": None, "scores": [], "confident": False}

    rms = _frame_rms(audio, sr)
    smoothed = np.convolve(rms, np.ones(min(3, len(rms))) / min(3, len(rms)), mode="same")

    confident = True
    if len(smoothed) < n_syllables:
        # Сегмент закороткий для стількох кадрів — рівномірно ділимо його
        # на n_syllables частин і використовуємо максимум енергії в кожній.
        confident = False
        bounds = np.linspace(0, len(smoothed), n_syllables + 1).astype(int)
        top_peaks = []
        for i in range(n_syllables):
            lo, hi = bounds[i], max(bounds[i] + 1, bounds[i + 1])
            chunk = smoothed[lo:hi]
            top_peaks.append(lo + int(np.argmax(chunk)))
    else:
        min_distance = max(1, len(smoothed) // (n_syllables * 2))
        peaks, _ = find_peaks(smoothed, distance=min_distance, prominence=smoothed.max() * 0.05)

        if len(peaks) < n_syllables:
            confident = False
            grid = np.linspace(0, len(smoothed) - 1, n_syllables).astype(int)
            peaks = np.array(sorted(set(peaks.tolist()) | set(grid.tolist())))

        # n_syllables найгучніших піків, потім упорядковані за часом зліва направо
        top_peaks = sorted(sorted(peaks, key=lambda p: smoothed[p], reverse=True)[:n_syllables])

    f0 = _frame_f0(audio, sr, len(smoothed))

    energy = np.array([smoothed[p] for p in top_peaks])
    duration = np.array([_duration_at(smoothed, p) for p in top_peaks])
    pitch = np.array([f0[p] for p in top_peaks])

    scores = W_ENERGY * _zscore(energy) + W_DURATION * _zscore(duration) + W_F0 * _zscore(pitch)
    stress_index = int(np.argmax(scores)) + 1

    return {"stress_index": stress_index, "scores": scores.tolist(), "confident": confident}


if __name__ == "__main__":
    # Самоперевірка на синтетичному сигналі: 3 "склади"-сплески шуму різної
    # гучності — очікуємо, що найгучніший (другий) буде визначено як наголошений.
    rng = np.random.default_rng(0)
    sr = 16000
    syllables = [0.2, 1.0, 0.4]  # відносна амплітуда 3 складів
    segment_len = int(0.12 * sr)
    gap_len = int(0.03 * sr)

    chunks = []
    for amp in syllables:
        chunks.append(rng.normal(0, amp, segment_len))
        chunks.append(np.zeros(gap_len))
    audio = np.concatenate(chunks)

    result = estimate_stress_syllable(audio, sr, n_syllables=len(syllables))
    print(f"Очікуваний наголошений склад: 2, отримано: {result['stress_index']}")
    print(result)
    assert result["stress_index"] == 2, "Самоперевірка не пройшла"
    print("OK")
