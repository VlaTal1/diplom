"""
Експорт окремих аудіо-кліпів слів для СЛІПОЇ ручної перевірки детектора наголосу.

Навіщо: щоб оцінити реальну точність stress_acoustic.py, потрібен ground truth —
де диктор дійсно поставив наголос (на слух), а не лише припущення, що читання
"правильне". Автоматичний вердикт (correct/ПОМИЛКА) та еталон зі словника
навмисно НЕ потрапляють у файл, який бачить людина під час розмітки (manifest_blind.csv),
щоб не підганяти відповідь під те, що вже "показав" алгоритм. Вони лежать окремо,
у ground_truth_hidden.json, і використовуються тільки на етапі підрахунку
узгодженості (score_stress_samples.py), вже ПІСЛЯ розмітки.

Важливо про межі кліпів: Vosk віддає таймстемпи слів практично впритул одне
до одного (~80% пар сусідніх слів мають нульовий проміжок), тому невеликий
відступ з країв кліпу (щоб не обрізати саме слово) обмежується РЕАЛЬНИМ
проміжком до сусіднього слова в timeline — інакше в кліп потрапляє шматок
чужого слова.

Запуск:
    .venv-vosk/bin/python3 export_stress_samples.py

Результат:
    stress_samples/wav/sample_XXX.wav      — аудіо-кліпи (16кГц mono)
    stress_samples/manifest_blind.csv      — заповнити колонку human_stress
    stress_samples/ground_truth_hidden.json — не відкривати до завершення розмітки
"""

import csv
import json
from pathlib import Path

import numpy as np
import soundfile as sf
from vosk import Model, SetLogLevel

from stress_benchmark import align_words, check_stress, run_recognizer_with_words
from stress_dictionary import VOWELS
from vosk_benchmark import AUDIO_PATH, MODEL_PATH, REFERENCE_TEXT, TARGET_SR, load_audio_16k_mono_pcm16, normalize

SetLogLevel(-1)

OUT_DIR = Path("stress_samples")
MAX_PAD_S = 0.08  # бажаний запас з країв кліпу; фактично обрізається до вільного проміжку


def vowel_map(word: str) -> str:
    parts = []
    n = 0
    for ch in word.lower():
        if ch in VOWELS:
            n += 1
            parts.append(f"{n}:{ch}")
    return ";".join(parts)


def safe_padding(hyp_words: list[dict], j: int, start: float, end: float) -> tuple[float, float]:
    """Відступи з країв, обмежені вільним проміжком до сусіднього слова (щоб не влізти в нього)."""
    gap_before = start - hyp_words[j - 1]["end"] if j > 0 else MAX_PAD_S
    gap_after = hyp_words[j + 1]["start"] - end if j + 1 < len(hyp_words) else MAX_PAD_S
    left_pad = min(MAX_PAD_S, max(0.0, gap_before))
    right_pad = min(MAX_PAD_S, max(0.0, gap_after))
    return left_pad, right_pad


def load_existing_labels(path: Path) -> dict[int, dict[str, str]]:
    """Читає раніше заповнені human_stress/notes за індексом слова (word як звірка)."""
    if not path.exists():
        return {}
    with open(path, encoding="utf-8") as f:
        return {
            int(row["index"]): {"word": row["word"], "human_stress": row["human_stress"], "notes": row["notes"]}
            for row in csv.DictReader(f)
        }


def main():
    print("Завантаження моделі Vosk...")
    model = Model(MODEL_PATH)

    pcm_bytes, _ = load_audio_16k_mono_pcm16(AUDIO_PATH)
    audio = np.frombuffer(pcm_bytes, dtype=np.int16)

    ref_words = normalize(REFERENCE_TEXT).split()

    print("Розпізнавання...")
    _, hyp_words, _ = run_recognizer_with_words(model, TARGET_SR, pcm_bytes)
    matched = align_words(ref_words, hyp_words)

    wav_dir = OUT_DIR / "wav"
    wav_dir.mkdir(parents=True, exist_ok=True)

    existing_labels = load_existing_labels(OUT_DIR / "manifest_blind.csv")
    if existing_labels:
        print(f"Знайдено попередню розмітку ({sum(1 for v in existing_labels.values() if v['human_stress'])} "
              f"заповнених з {len(existing_labels)}) — збережу її, якщо слова на тих самих індексах збіглися.")

    blind_rows = []
    hidden_rows = []
    i = 0

    for word, start, end, j, _ in matched:
        result = check_stress(word, start, end, audio.astype(np.float32) / 32767.0, TARGET_SR)
        if result is None or result["trivial"]:
            continue

        i += 1
        left_pad, right_pad = safe_padding(hyp_words, j, start, end)
        start_sample = max(0, int((start - left_pad) * TARGET_SR))
        end_sample = min(len(audio), int((end + right_pad) * TARGET_SR))
        clip = audio[start_sample:end_sample]

        fname = f"sample_{i:03d}.wav"
        sf.write(str(wav_dir / fname), clip, TARGET_SR, subtype="PCM_16")

        prior = existing_labels.get(i)
        carried_over = prior if prior and prior["word"] == word else {"human_stress": "", "notes": ""}

        blind_rows.append({
            "index": i,
            "audio_file": f"wav/{fname}",
            "word": word,
            "vowel_map": vowel_map(word),
            "human_stress": carried_over["human_stress"],  # <- сюди вписати номер голосної (1,2,3...) на слух
            "notes": carried_over["notes"],
        })
        hidden_rows.append({
            "index": i,
            "word": word,
            "reference_stress": result["reference_stress"],
            "predicted_stress": result["predicted_stress"],
            "auto_correct": result["correct"],
            "confident": result["confident"],
            "left_pad_s": round(left_pad, 3),
            "right_pad_s": round(right_pad, 3),
        })

    with open(OUT_DIR / "manifest_blind.csv", "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(blind_rows[0].keys()))
        writer.writeheader()
        writer.writerows(blind_rows)

    with open(OUT_DIR / "ground_truth_hidden.json", "w", encoding="utf-8") as f:
        json.dump(hidden_rows, f, ensure_ascii=False, indent=2)

    tight = sum(1 for h in hidden_rows if h["left_pad_s"] < 0.02 or h["right_pad_s"] < 0.02)
    print(f"Експортовано {i} кліпів у {wav_dir}/")
    print(f"З них {tight} мають відступ <20мс хоча б з одного боку (сусіднє слово впритул — "
          f"можлива легка обрізаність самого слова, але БЕЗ чужого слова в кліпі).")
    print(f"Заповніть колонку human_stress у {OUT_DIR / 'manifest_blind.csv'}")
    print("(номер голосної, на яку, на ваш слух, падає наголос: 1, 2, 3...)")
    print(f"Потім запустіть: .venv-vosk/bin/python3 score_stress_samples.py")


if __name__ == "__main__":
    main()
