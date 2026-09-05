"""
Перевірка правильності наголосу в словах, розпізнаних Vosk, для української мови.

Доповнює звичайні метрики точності (WER/CER з vosk_benchmark.py) окремим
шаром: серед слів, які Vosk розпізнав ПРАВИЛЬНО (за текстом), перевіряє,
чи наголос у вимові диктора (за акустикою) співпадає з нормативним
наголосом цього слова (за словником).

Дві незалежні складові:
  - stress_dictionary.py — де наголос має бути (словник)
  - stress_acoustic.py   — де наголос акустично прозвучав (RMS-енергія,
                            без forced alignment на рівні фонем)

Це евристичний шар поверх Vosk, а не розширення самого Vosk: наголос
визначається виключно за таймстемпами слів (SetWords) і сирим аудіо.

Встановлення:
    uv pip install --python .venv-vosk vosk jiwer soundfile numpy scipy
    .venv-vosk/bin/pip install --no-deps ukrainian-word-stress
    .venv-vosk/bin/pip install marisa-trie

Запуск:
    .venv-vosk/bin/python3 stress_benchmark.py
"""

import difflib
import json
import re
import time
from pathlib import Path

import numpy as np
from vosk import KaldiRecognizer, Model, SetLogLevel

from stress_acoustic import estimate_stress_syllable
from stress_dictionary import count_vowels, reference_stress_indices
from vosk_benchmark import AUDIO_PATH, MODEL_PATH, REFERENCE_TEXT, TARGET_SR, load_audio_16k_mono_pcm16, normalize

SetLogLevel(-1)


def run_recognizer_with_words(model: Model, sample_rate: int, pcm_bytes: bytes) -> tuple[str, list[dict], float]:
    """Як vosk_benchmark.run_recognizer, але додатково повертає таймстемпи слів."""
    rec = KaldiRecognizer(model, sample_rate)
    rec.SetWords(True)

    chunk_size = 4000
    t0 = time.perf_counter()
    for i in range(0, len(pcm_bytes), chunk_size):
        rec.AcceptWaveform(pcm_bytes[i:i + chunk_size])
    final = json.loads(rec.FinalResult())
    t1 = time.perf_counter()

    return final.get("text", ""), final.get("result", []), t1 - t0


def clean_word(word: str) -> str:
    return re.sub(r"[^\wа-яіїєґ]", "", word.lower())


def align_words(ref_words: list[str], hyp_words: list[dict]) -> list[tuple[str, float, float, int, int]]:
    """
    Зіставляє еталонні слова з розпізнаними за допомогою SequenceMatcher.
    Повертає лише слова, розпізнані ПРАВИЛЬНО (рівні блоки 'equal'),
    разом з таймстемпами (start, end), індексом у hyp_words (потрібен, щоб
    знати справжніх сусідів слова в timeline — див. export_stress_samples.py)
    та індексом у ref_words (потрібен, щоб зіставити те саме слово з
    forced-alignment TextGrid від MFA — див. mfa_stress_tune.py).
    """
    hyp_texts = [clean_word(w.get("word", "")) for w in hyp_words]
    matcher = difflib.SequenceMatcher(None, ref_words, hyp_texts, autojunk=False)

    matched = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != "equal":
            continue
        for offset in range(i2 - i1):
            i = i1 + offset
            j = j1 + offset
            ref_word = ref_words[i]
            hyp_word = hyp_words[j]
            matched.append((ref_word, hyp_word["start"], hyp_word["end"], j, i))
    return matched


def check_stress(word: str, start: float, end: float, audio: np.ndarray, sr: int) -> dict | None:
    """Перевіряє наголос одного слова. None — слово поза словником (не перевіряється)."""
    ref_indices = reference_stress_indices(word)
    if ref_indices is None:
        return None

    n_vowels = count_vowels(word)
    start_sample = max(0, int(start * sr))
    end_sample = min(len(audio), int(end * sr))
    segment = audio[start_sample:end_sample]

    result = estimate_stress_syllable(segment, sr, n_syllables=n_vowels)
    predicted = result["stress_index"]
    is_trivial = n_vowels <= 1

    return {
        "word": word,
        "start": start,
        "end": end,
        "n_syllables": n_vowels,
        "reference_stress": sorted(ref_indices),
        "predicted_stress": predicted,
        "correct": predicted in ref_indices,
        "confident": result["confident"],
        "trivial": is_trivial,
    }


def main():
    if not Path(AUDIO_PATH).exists():
        print(f"Файл не знайдено: {AUDIO_PATH}")
        return
    if not Path(MODEL_PATH).exists():
        print(f"Модель не знайдено: {MODEL_PATH}")
        return

    print("Завантаження моделі Vosk...")
    model = Model(MODEL_PATH)

    pcm_bytes, duration = load_audio_16k_mono_pcm16(AUDIO_PATH)
    # Той самий буфер, який "чув" Vosk — гарантує посемпловий збіг з таймстемпами.
    audio = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32767.0
    print(f"Аудіо: {duration:.2f}с, {TARGET_SR}Hz mono PCM16\n")

    ref_words = normalize(REFERENCE_TEXT).split()

    print("Розпізнавання (Vosk, класичний режим)...")
    hyp_text, hyp_words, t = run_recognizer_with_words(model, TARGET_SR, pcm_bytes)
    print(f"Розпізнано за {t:.2f}с: {hyp_text}\n")

    matched = align_words(ref_words, hyp_words)
    print(f"Правильно розпізнаних слів (за текстом): {len(matched)} з {len(ref_words)}\n")

    checks = []
    for word, start, end, _, _ in matched:
        result = check_stress(word, start, end, audio, TARGET_SR)
        if result is not None:
            checks.append(result)

    diagnostic = [c for c in checks if not c["trivial"]]
    correct = [c for c in diagnostic if c["correct"]]
    incorrect = [c for c in diagnostic if not c["correct"]]
    unknown_count = len(matched) - len(checks)

    print("=" * 78)
    print("  РЕЗУЛЬТАТИ ПЕРЕВІРКИ НАГОЛОСУ")
    print("=" * 78)
    print(f"{'Слово':<20} {'склад еталон':<14} {'склад передбач.':<16} {'OK?':<5} {'впевн.'}")
    print("-" * 78)
    for c in checks:
        mark = "-" if c["trivial"] else ("OK" if c["correct"] else "ПОМИЛКА")
        print(
            f"{c['word']:<20} {str(c['reference_stress']):<14} "
            f"{str(c['predicted_stress']):<16} {mark:<7} {c['confident']}"
        )

    print("-" * 78)
    if diagnostic:
        accuracy = len(correct) / len(diagnostic)
        print(f"\nСлів перевірено (2+ складів, є у словнику): {len(diagnostic)}")
        print(f"Правильний наголос: {len(correct)}  Неправильний: {len(incorrect)}")
        print(f"Точність наголосу (stress accuracy): {accuracy:.1%}")
    else:
        accuracy = None
        print("\nНемає слів, придатних для перевірки наголосу (2+ складів, є у словнику).")
    print(f"Односкладових слів (наголос тривіальний, не рахуються): {len([c for c in checks if c['trivial']])}")
    print(f"Слів поза словником наголосів (не перевірялись): {unknown_count}")

    with open("stress_benchmark_results.json", "w", encoding="utf-8") as f:
        json.dump(
            {
                "stress_accuracy": accuracy,
                "diagnostic_words": len(diagnostic),
                "correct": len(correct),
                "incorrect": len(incorrect),
                "trivial_single_syllable": len([c for c in checks if c["trivial"]]),
                "out_of_dictionary": unknown_count,
                "words": checks,
            },
            f,
            ensure_ascii=False,
            indent=2,
        )
    print("\nJSON: stress_benchmark_results.json")


if __name__ == "__main__":
    main()
