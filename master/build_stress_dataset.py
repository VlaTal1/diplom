"""
Будує пул кандидатів для датасету наголосу з Common Voice (уже вирівняного
через MFA у cv_mfa_output/) + нашого запису (mfa_output/).

Для кожного слова (2+ голосних, є у словнику, к-сть голосних фонем MFA
збіглася з к-стю голосних літер) рахує ознаки по кожній голосній (енергія,
довгота, F0) і "слабку" мітку — позицію зі словника (припускаючи, що диктор
каже правильно). Також рахує margin поточної евристики (тільки довгота,
найсильніша ознака з mfa_stress_tune.py) — найменший margin означає
найбільш сумнівний випадок, вартий ручної розмітки (active learning).

Результат: stress_dataset.jsonl (по одному запису на слово) +
надрукований список N слів з найменшим margin для активного дорозмічування.

Запуск: .venv-vosk/bin/python3 build_stress_dataset.py
"""

import json
from pathlib import Path

import numpy as np
import soundfile as sf

from stress_dictionary import count_vowels, reference_stress_indices
from stress_features import extract_syllable_features, vowel_phones_in_span
from textgrid_utils import parse_textgrid

CV_AUDIO_DIR = Path("cv_corpus")
CV_TEXTGRID_DIR = Path("cv_mfa_output")
OWN_AUDIO_PATH = "records/vals-record.wav"
OWN_TEXTGRID_PATH = "mfa_output/vals-record.TextGrid"
OUT_PATH = "stress_dataset.jsonl"


def process_file(audio_path: Path, textgrid_path: Path, source: str) -> list[dict]:
    if not textgrid_path.exists():
        return []
    tiers = parse_textgrid(str(textgrid_path))
    words = [(t, s, e) for t, s, e in tiers["words"] if t.strip()]
    phones = tiers["phones"]

    audio, sr = sf.read(str(audio_path), dtype="float32")
    if audio.ndim > 1:
        audio = audio.mean(axis=1)
    audio = audio.astype(np.float64)

    rows = []
    for idx, (word, wstart, wend) in enumerate(words):
        n_vowels = count_vowels(word)
        if n_vowels <= 1:
            continue
        ref_indices = reference_stress_indices(word)
        if ref_indices is None:
            continue

        vp = vowel_phones_in_span(phones, wstart, wend)
        if len(vp) != n_vowels:
            continue

        feats = extract_syllable_features(vp, audio, sr)
        duration = np.array(feats["duration"])
        pred = int(np.argmax(duration)) + 1
        sorted_dur = np.sort(duration)
        margin = float((sorted_dur[-1] - sorted_dur[-2]) / sorted_dur[-1]) if len(duration) > 1 else 1.0

        prev_end = words[idx - 1][2] if idx > 0 else None
        next_start = words[idx + 1][1] if idx + 1 < len(words) else None

        rows.append({
            "source": source,
            "audio_path": str(audio_path),
            "word": word,
            "start": wstart,
            "end": wend,
            "prev_end": prev_end,
            "next_start": next_start,
            "n_syllables": n_vowels,
            "reference_stress": sorted(ref_indices),
            "energy": feats["energy"],
            "duration": feats["duration"],
            "pitch": feats["pitch"],
            "phone_id": feats["phone_id"],
            "duration_pred": pred,
            "duration_margin": margin,
            "weak_label_correct": pred in ref_indices,  # припущення "диктор каже правильно"
        })
    return rows


def main():
    all_rows = []

    print("Обробка нашого запису...")
    all_rows += process_file(Path(OWN_AUDIO_PATH), Path(OWN_TEXTGRID_PATH), source="own")

    print("Обробка Common Voice...")
    cv_files = sorted(CV_AUDIO_DIR.glob("*.wav"))
    for i, wav_path in enumerate(cv_files):
        tg_path = CV_TEXTGRID_DIR / f"{wav_path.stem}.TextGrid"
        all_rows += process_file(wav_path, tg_path, source=f"cv:{wav_path.stem}")
        if (i + 1) % 100 == 0:
            print(f"  {i+1}/{len(cv_files)} файлів, {len(all_rows)} кандидатів слів")

    with open(OUT_PATH, "w", encoding="utf-8") as f:
        for row in all_rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    print(f"\nВсього кандидатів слів: {len(all_rows)}")
    print(f"Збережено у {OUT_PATH}")

    margins = np.array([r["duration_margin"] for r in all_rows])
    confident = (margins >= 0.2).sum()
    print(f"\n'Впевнені' (margin>=0.2, слабка мітка = авторозмітка): {confident} ({confident/len(all_rows):.0%})")
    print(f"'Сумнівні' (margin<0.2, кандидати для активного дорозмічування): {len(all_rows)-confident}")

    order = np.argsort(margins)
    print("\n20 найменш впевнених слів (топ кандидатів на ручну розмітку):")
    for i in order[:20]:
        r = all_rows[i]
        print(f"  {r['word']:<20} margin={r['duration_margin']:.3f} source={r['source']}")


if __name__ == "__main__":
    main()
