"""
Експортує дві окремі вибірки слів зі stress_dataset.jsonl для ручної розмітки:

  eval_set/          — ВИПАДКОВА вибірка (репрезентативна за впевненістю
                        детектора), для чесної фінальної оцінки точності.
                        НЕ використовується для навчання моделі.
  active_learning/   — вибірка з НАЙМЕНШИМ margin (найсумнівніші випадки),
                        для покращення навчальних даних там, де це
                        найбільш ефективно.

Обидві — той самий формат (wav/ + manifest_blind.csv), що й
stress_samples/, з "сліпими" метаданими (без предбаченого/еталонного
наголосу, щоб не підказувати відповідь).

Запуск: .venv-vosk/bin/python3 export_labeling_batch.py
"""

import csv
import json
import random
from pathlib import Path

import numpy as np
import soundfile as sf

from stress_dictionary import VOWELS

DATASET_PATH = "stress_dataset.jsonl"
EVAL_N = 100
ACTIVE_N = 100
MAX_PAD_S = 0.08
RNG_SEED = 42


def vowel_map(word: str) -> str:
    parts, n = [], 0
    for ch in word.lower():
        if ch in VOWELS:
            n += 1
            parts.append(f"{n}:{ch}")
    return ";".join(parts)


def export_batch(rows: list[dict], out_dir: Path):
    wav_dir = out_dir / "wav"
    wav_dir.mkdir(parents=True, exist_ok=True)

    audio_cache: dict[str, tuple[np.ndarray, int]] = {}
    blind_rows = []

    for i, r in enumerate(rows, start=1):
        path = r["audio_path"]
        if path not in audio_cache:
            audio, sr = sf.read(path, dtype="float32")
            if audio.ndim > 1:
                audio = audio.mean(axis=1)
            audio_cache[path] = (audio, sr)
        audio, sr = audio_cache[path]

        left_pad = MAX_PAD_S if r["prev_end"] is None else min(MAX_PAD_S, max(0.0, r["start"] - r["prev_end"]))
        right_pad = MAX_PAD_S if r["next_start"] is None else min(MAX_PAD_S, max(0.0, r["next_start"] - r["end"]))

        start_sample = max(0, int((r["start"] - left_pad) * sr))
        end_sample = min(len(audio), int((r["end"] + right_pad) * sr))
        clip = audio[start_sample:end_sample]

        fname = f"sample_{i:03d}.wav"
        sf.write(str(wav_dir / fname), clip, sr, subtype="PCM_16")

        blind_rows.append({
            "index": i,
            "audio_file": f"wav/{fname}",
            "word": r["word"],
            "vowel_map": vowel_map(r["word"]),
            "human_stress": "",
            "notes": "",
        })

    with open(out_dir / "manifest_blind.csv", "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(blind_rows[0].keys()))
        writer.writeheader()
        writer.writerows(blind_rows)

    # для зіставлення з предбаченнями моделі/евристики ПІСЛЯ розмітки
    hidden = [{"index": i + 1, **{k: v for k, v in r.items() if k not in ("audio_path",)}} for i, r in enumerate(rows)]
    with open(out_dir / "ground_truth_hidden.json", "w", encoding="utf-8") as f:
        json.dump(hidden, f, ensure_ascii=False, indent=2)

    print(f"{out_dir}/: {len(rows)} кліпів")


def main():
    all_rows = [json.loads(line) for line in open(DATASET_PATH, encoding="utf-8")]
    cv_rows = [r for r in all_rows if r["source"] != "own"]  # "own" вже розмічено окремо в stress_samples/

    rng = random.Random(RNG_SEED)
    rng.shuffle(cv_rows)

    active_pool = sorted(cv_rows, key=lambda r: r["duration_margin"])
    active_selected = active_pool[:ACTIVE_N]
    active_ids = {id(r) for r in active_selected}

    remaining = [r for r in cv_rows if id(r) not in active_ids]
    eval_selected = remaining[:EVAL_N]

    export_batch(eval_selected, Path("eval_set"))
    export_batch(active_selected, Path("active_learning"))

    print("\nЗаповніть human_stress у eval_set/manifest_blind.csv та active_learning/manifest_blind.csv")
    print("(номер голосної на слух, як і раніше у stress_samples/)")


if __name__ == "__main__":
    main()
