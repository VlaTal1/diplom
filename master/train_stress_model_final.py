"""
Фінальна версія навчання моделі наголосу — переносить у офіційний код
ad hoc експеримент з чату (ознака ідентичності фонеми, one-hot), який
дав найкращий задокументований результат (74.0% eval_set / 80.4% свій
диктор / 86.1% holdout, див. STRESS_WORKLOG.md, Етапи 6-7), і зберігає
навчену модель на диск через joblib для використання в застосунку
(п.2/3 розділу 5 STRESS_WORKLOG.md — обидва TODO закриваються тут).

Тренує на ВСІХ доступних мітках одразу (CV confident + active_learning +
eval_set + свій запис (stress_samples) + holdout_set + speed_test_set) —
на відміну від train_stress_model.py, який навмисно тримав eval_set/
own окремо як held-out тест для чесної оцінки під час R&D. Тут мета інша:
максимізувати якість фінальної моделі, яка піде в продакшн, використавши
всю ручну розмітку, що взагалі є. Чесні цифри точності для диплома вже
задокументовані в STRESS_WORKLOG.md (там, де вибірки не перетинались).

Запуск: .venv-vosk/bin/python3 train_stress_model_final.py
Результат: stress_model.joblib (+ виводить метадані ознак у консоль)
"""

import csv
import json

import joblib
import numpy as np
from sklearn.ensemble import GradientBoostingClassifier

from stress_benchmark import align_words, run_recognizer_with_words
from stress_dictionary import count_vowels, reference_stress_indices
from textgrid_utils import parse_textgrid
from vosk_benchmark import AUDIO_PATH, MODEL_PATH, REFERENCE_TEXT, TARGET_SR, load_audio_16k_mono_pcm16, normalize
from vosk import Model, SetLogLevel

SetLogLevel(-1)

CONFIDENT_MARGIN = 0.2

# Той самий список голосних фонем, що і VOWEL_PHONES у stress_features.py,
# але зафіксований у СТАЛОМУ порядку — порядок визначає порядок стовпців
# one-hot вектора, модель і inference-код МУСЯТЬ використовувати той самий
# список і порядок (зберігається в PHONE_LIST всередині .joblib).
PHONE_LIST = ["a", "ɑ", "ɐ", "e", "ɛ", "i", "iː", "ɪ", "o", "ɔ", "u", "ʊ"]
FEATURE_COLUMNS = ["energy_z", "duration_z", "pitch_z", "position_ratio", "n_syllables"] + [f"phone_{p}" for p in PHONE_LIST]


def zscore(x: np.ndarray) -> np.ndarray:
    x = np.asarray(x, dtype=np.float64)
    std = x.std()
    return (x - x.mean()) / std if std > 1e-9 else np.zeros_like(x)


def phone_onehot(phone_id: str) -> list[float]:
    return [1.0 if phone_id == p else 0.0 for p in PHONE_LIST]


def syllable_rows(word_row: dict, human_stress: int | None) -> list[dict]:
    energy = zscore(word_row["energy"])
    duration = zscore(word_row["duration"])
    pitch = zscore(word_row["pitch"])
    n = len(word_row["duration"])

    label_idx = human_stress
    if label_idx is None:
        ref = word_row["reference_stress"]
        label_idx = ref[0] if len(ref) == 1 else None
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
            "phone_id": word_row["phone_id"][i],
            "is_stressed": int((i + 1) == label_idx),
            "word": word_row["word"],
        })
    return rows


def load_cv_dataset(path: str) -> list[dict]:
    return [json.loads(line) for line in open(path, encoding="utf-8")]


def load_batch_labels(out_dir: str, audio_dir: str) -> dict[tuple, int]:
    blind = {int(r["index"]): r["human_stress"].strip() for r in csv.DictReader(open(f"{out_dir}/manifest_blind.csv", encoding="utf-8"))}
    hidden = json.load(open(f"{out_dir}/ground_truth_hidden.json", encoding="utf-8"))
    out = {}
    for h in hidden:
        label = blind.get(h["index"], "")
        if not label:
            continue
        stem = h["source"].split(":", 1)[1]
        audio_path = f"{audio_dir}/{stem}.wav"
        key = (audio_path, round(h["start"], 3), round(h["end"], 3))
        out[key] = int(label)
    return out


def own_recording_human_labels() -> dict[tuple, int]:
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
    cv_rows = [r for r in load_cv_dataset("stress_dataset.jsonl") if r["source"] != "own"]
    own_rows = [r for r in load_cv_dataset("stress_dataset.jsonl") if r["source"] == "own"]
    holdout_rows = load_cv_dataset("stress_dataset_holdout.jsonl")
    speed_rows = load_cv_dataset("stress_dataset_speed.jsonl")

    eval_labels = load_batch_labels("eval_set", "cv_corpus")
    active_labels = load_batch_labels("active_learning", "cv_corpus")
    own_labels = own_recording_human_labels()
    holdout_labels = load_batch_labels("holdout_set", "records")
    speed_labels = load_batch_labels("speed_test_set", "records")

    def key(r):
        return (r["audio_path"], round(r["start"], 3), round(r["end"], 3))

    train_syllables = []

    for r in cv_rows:
        k = key(r)
        if k in eval_labels:
            train_syllables += syllable_rows(r, eval_labels[k])
        elif k in active_labels:
            train_syllables += syllable_rows(r, active_labels[k])
        elif r["duration_margin"] >= CONFIDENT_MARGIN:
            train_syllables += syllable_rows(r, None)

    for r in own_rows:
        k = (round(r["start"], 3), round(r["end"], 3))
        if k in own_labels:
            train_syllables += syllable_rows(r, own_labels[k])

    for r in holdout_rows:
        k = key(r)
        if k in holdout_labels:
            train_syllables += syllable_rows(r, holdout_labels[k])

    for r in speed_rows:
        k = key(r)
        if k in speed_labels:
            train_syllables += syllable_rows(r, speed_labels[k])

    print(f"Усього навчальних складів: {len(train_syllables)}")

    def to_xy(rows):
        X = np.array([
            [r["energy_z"], r["duration_z"], r["pitch_z"], r["position_ratio"], r["n_syllables"]] + phone_onehot(r["phone_id"])
            for r in rows
        ])
        y = np.array([r["is_stressed"] for r in rows])
        return X, y

    X_train, y_train = to_xy(train_syllables)

    model = GradientBoostingClassifier(n_estimators=200, max_depth=2, learning_rate=0.05)
    model.fit(X_train, y_train)

    bundle = {
        "model": model,
        "feature_columns": FEATURE_COLUMNS,
        "phone_list": PHONE_LIST,
    }
    joblib.dump(bundle, "stress_model.joblib")
    print("Збережено stress_model.joblib")
    print(f"Ознаки ({len(FEATURE_COLUMNS)}): {FEATURE_COLUMNS}")


if __name__ == "__main__":
    main()
