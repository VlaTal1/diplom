"""
Підрахунок результатів після ручної розмітки stress_samples/manifest_blind.csv.

Порівнює людську розмітку (human_stress — де наголос ЧУЄ людина) з двома речами
окремо:
  1. predicted_stress  — що визначив акустичний детектор (stress_acoustic.py)
     -> це РЕАЛЬНА точність детектора (заради чого весь цей layer)
  2. reference_stress  — що має бути за словником (stress_dictionary.py)
     -> це показує, чи диктор дійсно помиляється у вимові, чи ні

Запуск:
    .venv-vosk/bin/python3 score_stress_samples.py
"""

import csv
import json
from pathlib import Path

OUT_DIR = Path("stress_samples")


def main():
    with open(OUT_DIR / "manifest_blind.csv", encoding="utf-8") as f:
        blind = {int(row["index"]): row for row in csv.DictReader(f)}

    hidden = json.load(open(OUT_DIR / "ground_truth_hidden.json", encoding="utf-8"))

    unlabeled = [i for i, row in blind.items() if not row["human_stress"].strip()]
    if unlabeled:
        print(f"Ще не розмічено {len(unlabeled)} з {len(blind)} слів "
              f"(індекси: {unlabeled[:10]}{'...' if len(unlabeled) > 10 else ''})")
        print("Порахую тільки те, що вже заповнено.\n")

    detector_agree = detector_total = 0
    dict_agree = dict_total = 0
    mismatches = []

    for h in hidden:
        row = blind[h["index"]]
        human_raw = row["human_stress"].strip()
        if not human_raw:
            continue
        human = int(human_raw)

        detector_total += 1
        det_ok = human == h["predicted_stress"]
        detector_agree += det_ok

        dict_total += 1
        dict_ok = human in h["reference_stress"]
        dict_agree += dict_ok

        if not det_ok or not dict_ok:
            mismatches.append({
                "word": h["word"],
                "human": human,
                "predicted": h["predicted_stress"],
                "reference": h["reference_stress"],
                "detector_correct": det_ok,
                "speaker_matches_dictionary": dict_ok,
            })

    print("=" * 70)
    print("  УЗГОДЖЕНІСТЬ З РУЧНОЮ РОЗМІТКОЮ (ground truth)")
    print("=" * 70)
    if detector_total:
        print(f"Точність акустичного детектора (детектор vs слух людини): "
              f"{detector_agree}/{detector_total} = {detector_agree/detector_total:.1%}")
    if dict_total:
        print(f"Диктор дійсно вимовляє за нормою (слух людини vs словник): "
              f"{dict_agree}/{dict_total} = {dict_agree/dict_total:.1%}")

    print(f"\nРозбіжності ({len(mismatches)}):")
    print(f"{'Слово':<20} {'слух':<6} {'детектор':<10} {'словник':<12} {'детектор?':<11} {'диктор вірно?'}")
    for m in mismatches:
        print(
            f"{m['word']:<20} {m['human']:<6} {m['predicted']:<10} "
            f"{str(m['reference']):<12} {str(m['detector_correct']):<11} {m['speaker_matches_dictionary']}"
        )


if __name__ == "__main__":
    main()
