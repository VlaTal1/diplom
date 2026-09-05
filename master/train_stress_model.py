"""
Фінальний етап: збирає навчальну і дві тестові вибірки з усього зробленого
раніше (stress_dataset.jsonl + active_learning/eval_set/stress_samples
ручна розмітка) і навчає класифікатор наголосу поверх MFA-ознак.

Побудова вибірок:
  TRAIN = "впевнені" (margin>=0.2) слова з Common Voice (слабка мітка —
          припущення "диктор каже правильно") + active_learning (100,
          ручна розмітка, найсумнівніші випадки з CV)
          — все ІЗ ОДНОГО джерела (CV, багато різних дикторів).
  TEST A ("in-distribution") = eval_set (100, ручна розмітка, ВИПАДКОВА
          вибірка з CV, у навчання не входить)
  TEST B ("out-of-distribution", інший диктор) = 59 вручну розмічених слів
          з нашого власного запису (stress_samples/) — жодне з них не
          використовується в навчанні, перевіряє узагальнення на
          зовсім іншому голосі.

Кожен склад — окремий приклад для бінарної класифікації "цей склад
наголошений чи ні" (замість "вгадай один з N індексів на слово" — це
дає більше навчальних прикладів і дозволяє звичайний бінарний
класифікатор). Фінальне передбачення слова = склад з найвищою
ймовірністю від моделі.

Запуск: .venv-vosk/bin/python3 train_stress_model.py
"""

import csv
import json

import numpy as np
from sklearn.ensemble import GradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import GroupKFold, cross_val_predict
from vosk import Model, SetLogLevel

from stress_benchmark import align_words, run_recognizer_with_words
from stress_dictionary import count_vowels, reference_stress_indices
from stress_features import vowel_phones_in_span
from textgrid_utils import parse_textgrid
from vosk_benchmark import AUDIO_PATH, MODEL_PATH, REFERENCE_TEXT, TARGET_SR, load_audio_16k_mono_pcm16, normalize

SetLogLevel(-1)

CONFIDENT_MARGIN = 0.2


def zscore(x: np.ndarray) -> np.ndarray:
    x = np.asarray(x, dtype=np.float64)
    std = x.std()
    return (x - x.mean()) / std if std > 1e-9 else np.zeros_like(x)


def syllable_rows(word_row: dict, human_stress: int | None) -> list[dict]:
    """Розкладає один запис слова на N прикладів-складів (ознаки + бінарна мітка)."""
    energy = zscore(word_row["energy"])
    duration = zscore(word_row["duration"])
    pitch = zscore(word_row["pitch"])
    n = len(word_row["duration"])

    label_idx = human_stress if human_stress is not None else None
    if label_idx is None:
        ref = word_row["reference_stress"]
        label_idx = ref[0] if len(ref) == 1 else None  # неоднозначні слова без люд. мітки не йдуть у train
        if label_idx is None:
            return []

    rows = []
    for i in range(n):
        rows.append({
            "energy_z": energy[i],
            "duration_z": duration[i],
            "pitch_z": pitch[i],
            "position_ratio": i / max(1, n - 1),
            "n_syllables": n,
            "is_stressed": int((i + 1) == label_idx),
            "word": word_row["word"],
        })
    return rows


def load_cv_dataset() -> list[dict]:
    return [json.loads(line) for line in open("stress_dataset.jsonl", encoding="utf-8")]


def load_batch_labels(out_dir: str) -> dict[tuple, str]:
    """(audio_path, round(start,3), round(end,3)) -> human_stress (рядок)."""
    blind = {int(r["index"]): r["human_stress"].strip() for r in csv.DictReader(open(f"{out_dir}/manifest_blind.csv", encoding="utf-8"))}
    hidden = json.load(open(f"{out_dir}/ground_truth_hidden.json", encoding="utf-8"))
    out = {}
    for h in hidden:
        label = blind.get(h["index"], "")
        if label:
            stem = h["source"].split(":", 1)[1]
            audio_path = f"cv_corpus/{stem}.wav"
            key = (audio_path, round(h["start"], 3), round(h["end"], 3))
            out[key] = int(label)
    return out


def own_recording_human_labels() -> dict[tuple, int]:
    """Перераховує ref_index/старт-кінець для 59 слів з stress_samples/ і повертає
    (start,end)->human_stress для зіставлення з mfa_output/vals-record.TextGrid."""
    blind = {int(r["index"]): r["human_stress"].strip() for r in csv.DictReader(open("stress_samples/manifest_blind.csv", encoding="utf-8"))}

    model = Model(MODEL_PATH)
    pcm_bytes, _ = load_audio_16k_mono_pcm16(AUDIO_PATH)
    ref_words = normalize(REFERENCE_TEXT).split()
    _, hyp_words, _ = run_recognizer_with_words(model, TARGET_SR, pcm_bytes)
    matched = align_words(ref_words, hyp_words)

    tiers = parse_textgrid("mfa_output/vals-record.TextGrid")
    mfa_words = [(t, s, e) for t, s, e in tiers["words"] if t.strip()]

    out = {}
    idx = 0
    for word, _, _, _, ref_index in matched:
        if count_vowels(word) <= 1 or reference_stress_indices(word) is None:
            continue
        idx += 1
        label = blind.get(idx, "")
        if not label:
            continue
        _, wstart, wend = mfa_words[ref_index]
        out[(round(wstart, 3), round(wend, 3))] = int(label)
    return out


def main():
    all_rows = load_cv_dataset()
    cv_rows = [r for r in all_rows if r["source"] != "own"]
    own_rows = [r for r in all_rows if r["source"] == "own"]

    eval_labels = load_batch_labels("eval_set")
    active_labels = load_batch_labels("active_learning")
    own_labels = own_recording_human_labels()

    def key(r):
        return (r["audio_path"], round(r["start"], 3), round(r["end"], 3))

    train_syllables, eval_syllables, test_own_syllables = [], [], []

    for r in cv_rows:
        k = key(r)
        if k in eval_labels:
            eval_syllables += syllable_rows(r, eval_labels[k])
        elif k in active_labels:
            train_syllables += syllable_rows(r, active_labels[k])
        elif r["duration_margin"] >= CONFIDENT_MARGIN:
            train_syllables += syllable_rows(r, None)  # слабка мітка (словник)
        # інші (невпевнені, нерозмічені) - пропускаємо, ненадійна мітка

    for r in own_rows:
        k = (round(r["start"], 3), round(r["end"], 3))
        if k in own_labels:
            test_own_syllables += syllable_rows(r, own_labels[k])

    print(f"Навчальних складів: {len(train_syllables)} (з {sum(1 for s in train_syllables)} прикладів)")
    print(f"Тест A (eval_set, CV, in-distribution): {len(eval_syllables)} складів, "
          f"{len({s['word'] for s in eval_syllables})} унікальних слів")
    print(f"Тест B (наш запис, інший диктор): {len(test_own_syllables)} складів\n")

    feat_cols = ["energy_z", "duration_z", "pitch_z", "position_ratio", "n_syllables"]

    def to_xy(rows):
        X = np.array([[r[c] for c in feat_cols] for r in rows])
        y = np.array([r["is_stressed"] for r in rows])
        groups = np.array([r["word"] for r in rows])  # для групування по словах при виборі складу
        return X, y, groups

    X_train, y_train, _ = to_xy(train_syllables)

    models = {
        "Logistic Regression": LogisticRegression(max_iter=1000, class_weight="balanced"),
        "Gradient Boosting": GradientBoostingClassifier(n_estimators=200, max_depth=2, learning_rate=0.05),
    }

    def word_level_accuracy(rows, probs) -> float:
        """Групує склади назад по словах (вони йдуть підряд), бере argmax(prob)."""
        correct = total = 0
        i = 0
        while i < len(rows):
            n = rows[i]["n_syllables"]
            word_probs = probs[i:i + n]
            true_idx = next(j for j in range(n) if rows[i + j]["is_stressed"] == 1)
            pred_idx = int(np.argmax(word_probs))
            correct += pred_idx == true_idx
            total += 1
            i += n
        return correct / total if total else 0.0

    for name, model in models.items():
        model.fit(X_train, y_train)

        print(f"=== {name} ===")

        X_eval, y_eval, _ = to_xy(eval_syllables)
        probs_eval = model.predict_proba(X_eval)[:, 1]
        acc_eval = word_level_accuracy(eval_syllables, probs_eval)
        print(f"Тест A (eval_set, in-distribution, n_words={len(eval_syllables)//1}...): точність по словах = {acc_eval:.1%}")

        X_own, y_own, _ = to_xy(test_own_syllables)
        probs_own = model.predict_proba(X_own)[:, 1]
        acc_own = word_level_accuracy(test_own_syllables, probs_own)
        print(f"Тест B (наш запис, інший диктор): точність по словах = {acc_own:.1%}")
        print()


if __name__ == "__main__":
    main()
