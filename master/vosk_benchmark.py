"""
Бенчмарк Vosk (класичне розпізнавання vs guided decoding через жорстку граматику)
на тому самому аудіо і еталоні, що й guided_benchmark.py / thesis_benchmark.py,
для чесного порівняння з Moonshine Tiny UK та Whisper Tiny.

Встановлення:
  uv pip install --python .venv-vosk vosk jiwer soundfile numpy

Модель:
  vosk-model-small-uk-v3-small, розпакована у vosk_models/

Запуск:
  .venv-vosk/bin/python3 vosk_benchmark.py
"""

import json
import re
import time
from pathlib import Path

import numpy as np
import soundfile as sf
from jiwer import wer, cer
from vosk import Model, KaldiRecognizer, SetLogLevel

SetLogLevel(-1)

AUDIO_PATH = "records/vals-record.wav"
MODEL_PATH = "vosk_models/vosk-model-small-uk-v3-small"
TARGET_SR = 16000

REFERENCE_TEXT = (
    "Не можу слухати меланхолійної музики. "
    "А вже найменше такої, що приваблює зразу душу ясними, до танцю визиваючими "
    "граціозними звуками, а відтак, зрікаючися їх незамітно, ллється лиш одною широкою "
    "струєю смутку! Я розпадаюся тоді в чуття і не можу опертися настроєві сумному, мов "
    "креповий флер, якого позбутися мені не так легко. Зате, як пронесеться музика блиску, "
    "я подвійно живу. "
    "Обнімала би тоді цілий світ, заявляючи далеко-широко, що музика грає! "
    "І класичну музику люблю. "
    "Навчила мене її розуміти й відгадувати по \"мотивах\", одна з моїх товаришок, якої "
    "душа немов складалася з тонів і була сама олицетворена музика. "
    "Вона вічно шукала гармонії. "
    "В людях, в їх відчуванні, в їх відносинах до себе і до природи..."
)


def normalize(text: str) -> str:
    text = text.lower().strip()
    # заміна (не видалення!) пунктуації на пробіл — інакше "далеко-широко"
    # склеюється в одне неіснуюче слово "далекошироко"
    text = re.sub(r"[^\w\s]", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def load_audio_16k_mono_pcm16(path: str, target_sr: int = TARGET_SR) -> tuple[bytes, float]:
    """Завантажує WAV, конвертує в моно/16кГц/PCM16, повертає сирі байти + тривалість."""
    audio, sr = sf.read(path, dtype="float32")
    if audio.ndim > 1:
        audio = audio.mean(axis=1)

    if sr != target_sr:
        # проста lінійна інтерполяція для ресемплінгу (без залежності від torchaudio)
        duration = len(audio) / sr
        n_target = int(round(duration * target_sr))
        x_old = np.linspace(0, duration, num=len(audio), endpoint=False)
        x_new = np.linspace(0, duration, num=n_target, endpoint=False)
        audio = np.interp(x_new, x_old, audio)
        sr = target_sr

    duration = len(audio) / sr
    pcm16 = (np.clip(audio, -1.0, 1.0) * 32767).astype(np.int16)
    return pcm16.tobytes(), duration


def run_recognizer(model: Model, sample_rate: int, pcm_bytes: bytes, grammar: list[str] | None) -> tuple[str, float]:
    if grammar is not None:
        rec = KaldiRecognizer(model, sample_rate, json.dumps(grammar, ensure_ascii=False))
    else:
        rec = KaldiRecognizer(model, sample_rate)
    rec.SetWords(True)

    chunk_size = 4000  # bytes per feed, ~0.125s at 16kHz/16bit mono
    t0 = time.perf_counter()
    for i in range(0, len(pcm_bytes), chunk_size):
        rec.AcceptWaveform(pcm_bytes[i:i + chunk_size])
    final = json.loads(rec.FinalResult())
    t1 = time.perf_counter()

    return final.get("text", ""), t1 - t0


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
    print(f"Аудіо: {duration:.2f}с, {TARGET_SR}Hz mono PCM16\n")

    ref_norm = normalize(REFERENCE_TEXT)
    ref_words = sorted(set(ref_norm.split()))
    print(f"Унікальних слів у еталоні: {len(ref_words)}")

    rows = []

    # 1) Класичне розпізнавання (повний словник моделі)
    print("\n=== Класичне розпізнавання (без граматики) ===")
    hyp, t = run_recognizer(model, TARGET_SR, pcm_bytes, grammar=None)
    h_norm = normalize(hyp)
    w = wer(ref_norm, h_norm) if h_norm else 1.0
    c = cer(ref_norm, h_norm) if h_norm else 1.0
    rtf = t / duration
    rows.append({"model": "Vosk small-uk-v3", "mode": "Класичне", "wer": w, "cer": c, "rtf": rtf, "time": t})
    print(f"Текст: {hyp}")
    print(f"WER={w:.1%}  CER={c:.1%}  RTF={rtf:.3f}  [{t:.2f}с]")

    # 2) Guided decoding — жорстка граматика як bag-of-words (список унікальних слів)
    print("\n=== Guided decoding: bag-of-words (список унікальних слів + [unk]) ===")
    grammar = ref_words + ["[unk]"]
    hyp, t = run_recognizer(model, TARGET_SR, pcm_bytes, grammar=grammar)
    h_norm = normalize(hyp)
    w = wer(ref_norm, h_norm) if h_norm else 1.0
    c = cer(ref_norm, h_norm) if h_norm else 1.0
    rtf = t / duration
    rows.append({"model": "Vosk small-uk-v3", "mode": "Guided (bag-of-words)", "wer": w, "cer": c, "rtf": rtf, "time": t})
    print(f"Текст: {hyp}")
    print(f"WER={w:.1%}  CER={c:.1%}  RTF={rtf:.3f}  [{t:.2f}с]")

    # 3) Guided decoding — граматика як одна повна фраза (весь еталонний текст одним рядком)
    #    Це змушує декодер шукати рівно цю послідовність слів (справжній forced-decoding),
    #    а не довільний порядок слів зі списку.
    print("\n=== Guided decoding: full-phrase (весь текст як одна фраза + [unk]) ===")
    grammar = [ref_norm, "[unk]"]
    hyp, t = run_recognizer(model, TARGET_SR, pcm_bytes, grammar=grammar)
    h_norm = normalize(hyp)
    w = wer(ref_norm, h_norm) if h_norm else 1.0
    c = cer(ref_norm, h_norm) if h_norm else 1.0
    rtf = t / duration
    rows.append({"model": "Vosk small-uk-v3", "mode": "Guided (full-phrase)", "wer": w, "cer": c, "rtf": rtf, "time": t})
    print(f"Текст: {hyp}")
    print(f"WER={w:.1%}  CER={c:.1%}  RTF={rtf:.3f}  [{t:.2f}с]")

    # ── Підсумкова таблиця ──
    print("\n\n" + "=" * 75)
    print("  РЕЗУЛЬТАТИ VOSK BENCHMARK")
    print("=" * 75)
    print(f"\n{'Модель':<20} {'Режим':<22} {'WER,%':>7} {'CER,%':>7} {'RTF':>7} {'Час,с':>7}")
    print("-" * 68)
    for r in rows:
        print(
            f"{r['model']:<20} {r['mode']:<22} "
            f"{r['wer']*100:>6.1f} {r['cer']*100:>6.1f} "
            f"{r['rtf']:>6.3f} {r['time']:>6.2f}"
        )

    print("\n\n## Markdown таблиця\n")
    print("| Модель | Режим | WER, % | CER, % | RTF |")
    print("|---|---|---|---|---|")
    for r in rows:
        print(f"| {r['model']} | {r['mode']} | {r['wer']*100:.1f} | {r['cer']*100:.1f} | {r['rtf']:.3f} |")

    with open("vosk_benchmark_results.json", "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)
    print("\nJSON: vosk_benchmark_results.json")


if __name__ == "__main__":
    main()
