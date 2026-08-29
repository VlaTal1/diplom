"""
Бенчмарк для тез: порівняння Classic vs Guided Decoding.
Виводить результати у форматі, готовому для вставки у таблицю тез.

Встановлення:
  pip install transformers torch torchaudio soundfile jiwer

Запуск:
  python thesis_benchmark.py
"""

import re
import time
import json
from pathlib import Path

import torch
import torchaudio
import soundfile as sf
from jiwer import wer, cer
from transformers import (
    MoonshineForConditionalGeneration,
    WhisperForConditionalGeneration,
    AutoProcessor,
    LogitsProcessor,
    LogitsProcessorList,
)


# ── Конфігурація ──

AUDIO_PATH = "records/vals-record.wav"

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

GUIDED_BIAS_VALUES = [2.0, 5.0, 10.0, 20.0]


# ── Нормалізація ──

def normalize(text: str) -> str:
    text = text.lower().strip()
    text = re.sub(r'[^\w\s]', '', text)
    text = re.sub(r'\s+', ' ', text)
    return text.strip()


# ── Guided Decoding Processor ──

class GuidedDecodingProcessor(LogitsProcessor):
    """Зміщує логіти у бік очікуваних токенів з лінійним затуханням у вікні."""

    def __init__(self, expected_token_ids: list[int], bias: float = 5.0, window: int = 5):
        self.expected = expected_token_ids
        self.bias = bias
        self.window = window

    def __call__(self, input_ids: torch.LongTensor, scores: torch.FloatTensor) -> torch.FloatTensor:
        for b in range(input_ids.shape[0]):
            pos = max(0, input_ids.shape[1] - 1)
            start = min(pos, len(self.expected))
            end = min(start + self.window, len(self.expected))
            if start >= len(self.expected):
                continue
            for i, tid in enumerate(self.expected[start:end]):
                decay = 1.0 - i / max(self.window, 1)
                scores[b, tid] += self.bias * decay
        return scores


# ── Завантаження аудіо ──

def load_audio(path: str, target_sr: int = 16000):
    arr, sr = sf.read(path, dtype="float32")
    if len(arr.shape) > 1:
        arr = arr.mean(axis=1)
    if sr != target_sr:
        t = torch.from_numpy(arr).unsqueeze(0)
        arr = torchaudio.transforms.Resample(sr, target_sr)(t).squeeze().numpy()
        sr = target_sr
    return arr, sr, len(arr) / sr


# ── Транскрибування ──

def transcribe(model, processor, audio, sr, model_type, config, device, dtype, lp=None):
    inputs = processor(audio, return_tensors="pt", sampling_rate=sr).to(device, dtype)
    kw = {}
    if model_type == "moonshine":
        factor = 8 / sr
        if hasattr(inputs, "attention_mask") and inputs.attention_mask is not None:
            sl = inputs.attention_mask.sum(dim=-1)
        else:
            sl = torch.tensor([inputs.input_values.shape[-1]], device=device)
        kw["max_length"] = max(int((sl * factor).max().item()), 50)
    elif model_type == "whisper":
        kw["language"] = config.get("language", "uk")
        kw["task"] = "transcribe"
    if lp:
        kw["logits_processor"] = lp

    t0 = time.perf_counter()
    with torch.no_grad():
        ids = model.generate(**inputs, **kw)
    t1 = time.perf_counter()
    return processor.decode(ids[0], skip_special_tokens=True), t1 - t0


# ── Main ──

def main():
    if not Path(AUDIO_PATH).exists():
        print(f"❌ Файл не знайдено: {AUDIO_PATH}")
        return

    device = "cuda:0" if torch.cuda.is_available() else "cpu"
    dtype = torch.float16 if torch.cuda.is_available() else torch.float32
    audio, sr, duration = load_audio(AUDIO_PATH)

    print(f"Аудіо: {duration:.1f}с | Пристрій: {device}\n")

    models = {
        "Moonshine Tiny UK": {
            "hf": "UsefulSensors/moonshine-tiny-uk",
            "type": "moonshine",
            "cls": MoonshineForConditionalGeneration,
        },
        "Whisper Tiny": {
            "hf": "openai/whisper-tiny",
            "type": "whisper",
            "cls": WhisperForConditionalGeneration,
            "language": "uk",
        },
    }

    ref_norm = normalize(REFERENCE_TEXT)
    rows = []

    for name, cfg in models.items():
        print(f"{'='*60}\n  Модель: {name}\n{'='*60}")
        proc = AutoProcessor.from_pretrained(cfg["hf"])
        mdl = cfg["cls"].from_pretrained(cfg["hf"]).to(device).to(dtype).eval()
        tgt_sr = proc.feature_extractor.sampling_rate

        # Ресемплінг якщо потрібно
        if sr != tgt_sr:
            a = torchaudio.transforms.Resample(sr, tgt_sr)(
                torch.from_numpy(audio).unsqueeze(0)
            ).squeeze().numpy()
        else:
            a = audio

        # 1) Класичне розпізнавання
        hyp, t = transcribe(mdl, proc, a, tgt_sr, cfg["type"], cfg, device, dtype)
        h = normalize(hyp)
        w = wer(ref_norm, h) if h else 1.0
        c = cer(ref_norm, h) if h else 1.0
        rtf = t / duration
        rows.append({"model": name, "mode": "Класичне", "wer": w, "cer": c, "rtf": rtf, "time": t})
        print(f"  Класичне:  WER={w:.1%}  CER={c:.1%}  RTF={rtf:.3f}  [{t:.1f}с]")
        print(f"  >> {hyp[:120]}...\n")

        # 2) Guided Decoding з різним bias
        tok_ids = proc.tokenizer.encode(REFERENCE_TEXT, add_special_tokens=False)
        for bias in GUIDED_BIAS_VALUES:
            gp = GuidedDecodingProcessor(tok_ids, bias=bias, window=5)
            hyp, t = transcribe(
                mdl, proc, a, tgt_sr, cfg["type"], cfg, device, dtype,
                lp=LogitsProcessorList([gp]),
            )
            h = normalize(hyp)
            w = wer(ref_norm, h) if h else 1.0
            c = cer(ref_norm, h) if h else 1.0
            rtf = t / duration
            mode = f"Guided (bias={bias})"
            rows.append({"model": name, "mode": mode, "wer": w, "cer": c, "rtf": rtf, "time": t})
            print(f"  {mode}:  WER={w:.1%}  CER={c:.1%}  RTF={rtf:.3f}  [{t:.1f}с]")
            print(f"  >> {hyp[:120]}...\n")

        del mdl, proc
        if device.startswith("cuda"):
            torch.cuda.empty_cache()

    # ── Консольна таблиця (повна) ──
    print("\n\n" + "=" * 90)
    print("  РЕЗУЛЬТАТИ БЕНЧМАРКУ")
    print("=" * 90)
    print(f"\n{'Модель':<22} {'Режим':<22} {'WER,%':>7} {'CER,%':>7} {'RTF':>7} {'Час,с':>7}")
    print("-" * 75)
    prev_model = None
    for r in rows:
        if prev_model and prev_model != r['model']:
            print("-" * 75)
        prev_model = r['model']
        print(
            f"{r['model']:<22} {r['mode']:<22} "
            f"{r['wer']*100:>6.1f} {r['cer']*100:>6.1f} "
            f"{r['rtf']:>6.3f} {r['time']:>6.1f}"
        )
    print("-" * 75)

    # ── Таблиця для тез (копіювати) ──
    print("\n\n" + "=" * 80)
    print("  ТАБЛИЦЯ ДЛЯ ТЕЗ (копіювати у роботу)")
    print("=" * 80)
    print(f"\n{'Модель':<22} {'Режим':<22} {'WER,%':>7} {'CER,%':>7} {'RTF':>7}")
    print("-" * 68)
    for r in rows:
        print(f"{r['model']:<22} {r['mode']:<22} {r['wer']*100:>6.1f} {r['cer']*100:>6.1f} {r['rtf']:>6.3f}")

    # ── Markdown таблиця ──
    print("\n\n## Markdown таблиця (для README / Google Docs)\n")
    print("| Модель | Режим | WER, % | CER, % | RTF |")
    print("|---|---|---|---|---|")
    for r in rows:
        print(f"| {r['model']} | {r['mode']} | {r['wer']*100:.1f} | {r['cer']*100:.1f} | {r['rtf']:.3f} |")

    # ── Таблиця у форматі LaTeX ──
    print("\n\n% LaTeX таблиця")
    print("\\begin{table}[h]")
    print("\\centering")
    print("\\caption{Порівняння моделей STT: класичне розпізнавання та Guided Decoding}")
    print("\\label{tab:stt-comparison}")
    print("\\begin{tabular}{|l|l|r|r|r|}")
    print("\\hline")
    print("Модель & Режим & WER, \\% & CER, \\% & RTF \\\\")
    print("\\hline")
    for r in rows:
        print(f"{r['model']} & {r['mode']} & {r['wer']*100:.1f} & {r['cer']*100:.1f} & {r['rtf']:.3f} \\\\")
    print("\\hline")
    print("\\end{tabular}")
    print("\\end{table}")

    # ── JSON ──
    with open("thesis_benchmark_results.json", "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)
    print("\n💾 JSON: thesis_benchmark_results.json")


if __name__ == "__main__":
    main()