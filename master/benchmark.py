"""
Тестування моделей Moonshine STT на українській мові.

Скрипт порівнює:
1. Moonshine Tiny UK (27M параметрів) — спеціалізована модель для української
2. Whisper Tiny (39M) — мультимовна baseline модель
3. Whisper Medium (769M) — більша мультимовна модель (опціонально)

Метрики: WER (Word Error Rate), CER (Character Error Rate), час інференсу.

Встановлення залежностей:
    pip install --upgrade transformers datasets[audio] jiwer torch torchaudio accelerate
"""

import time
import json
import argparse
from pathlib import Path
from dataclasses import dataclass, field, asdict

import torch
import torchaudio
from transformers import (
    MoonshineForConditionalGeneration,
    WhisperForConditionalGeneration,
    AutoProcessor,
)
from datasets import load_dataset, Audio
from jiwer import wer, cer


# ──────────────────────────────────────────────
# Конфігурація
# ──────────────────────────────────────────────

MODELS = {
    "moonshine-tiny-uk": {
        "hf_id": "UsefulSensors/moonshine-tiny-uk",
        "type": "moonshine",
        "params": "27M",
    },
    "whisper-tiny": {
        "hf_id": "openai/whisper-tiny",
        "type": "whisper",
        "params": "39M",
        "language": "uk",
        "task": "transcribe",
    },
    # Розкоментуй для порівняння з більшою моделлю (потрібно ~3 ГБ VRAM)
    # "whisper-medium": {
    #     "hf_id": "openai/whisper-medium",
    #     "type": "whisper",
    #     "params": "769M",
    #     "language": "uk",
    #     "task": "transcribe",
    # },
}

# Датасети для тестування
DATASETS = {
    "multilingual_examples": {
        "path": "UsefulSensors/multilingual_examples",
        "split": "uk",
        "audio_col": "audio",
        "text_col": "text",
    },
    # Розкоментуй для тестування на Common Voice (потрібне завантаження)
    # "common_voice": {
    #     "path": "mozilla-foundation/common_voice_17_0",
    #     "name": "uk",
    #     "split": "test[:50]",  # перші 50 зразків для швидкого тесту
    #     "audio_col": "audio",
    #     "text_col": "sentence",
    # },
}


# ──────────────────────────────────────────────
# Типи даних
# ──────────────────────────────────────────────

@dataclass
class TranscriptionResult:
    reference: str
    hypothesis: str
    wer: float
    cer: float
    inference_time_s: float
    audio_duration_s: float
    rtf: float  # Real-Time Factor (менше = швидше)


@dataclass
class ModelBenchmark:
    model_name: str
    params: str
    dataset: str
    avg_wer: float = 0.0
    avg_cer: float = 0.0
    avg_inference_time_s: float = 0.0
    avg_rtf: float = 0.0
    total_samples: int = 0
    results: list = field(default_factory=list)


# ──────────────────────────────────────────────
# Нормалізація тексту
# ──────────────────────────────────────────────

def normalize_text(text: str) -> str:
    """Нормалізація тексту для коректного порівняння."""
    import re
    text = text.lower().strip()
    # Видаляємо пунктуацію
    text = re.sub(r'[^\w\s]', '', text)
    # Нормалізуємо пробіли
    text = re.sub(r'\s+', ' ', text)
    return text.strip()


# ──────────────────────────────────────────────
# Завантаження та інференс
# ──────────────────────────────────────────────

def load_model(model_config: dict, device: str, dtype: torch.dtype):
    """Завантажує модель та процесор з HuggingFace."""
    hf_id = model_config["hf_id"]
    model_type = model_config["type"]

    print(f"  Завантаження процесора: {hf_id}")
    processor = AutoProcessor.from_pretrained(hf_id)

    print(f"  Завантаження моделі: {hf_id}")
    if model_type == "moonshine":
        model = MoonshineForConditionalGeneration.from_pretrained(hf_id)
    else:
        model = WhisperForConditionalGeneration.from_pretrained(hf_id)

    model = model.to(device).to(dtype)
    model.eval()

    return model, processor


def transcribe_sample(
    model,
    processor,
    audio_array,
    sampling_rate: int,
    model_config: dict,
    device: str,
    dtype: torch.dtype,
) -> tuple[str, float]:
    """Транскрибує один аудіо зразок. Повертає (текст, час_інференсу)."""

    inputs = processor(
        audio_array,
        return_tensors="pt",
        sampling_rate=sampling_rate,
    )
    inputs = inputs.to(device, dtype)

    generate_kwargs = {}
    model_type = model_config["type"]

    if model_type == "moonshine":
        # Обмежуємо довжину для запобігання галюцинацій
        token_limit_factor = 8 / sampling_rate
        if hasattr(inputs, "attention_mask") and inputs.attention_mask is not None:
            seq_lens = inputs.attention_mask.sum(dim=-1)
        else:
            seq_lens = torch.tensor([inputs.input_values.shape[-1]], device=device)
        max_length = int((seq_lens * token_limit_factor).max().item())
        generate_kwargs["max_length"] = max(max_length, 10)

    elif model_type == "whisper":
        generate_kwargs["language"] = model_config.get("language", "uk")
        generate_kwargs["task"] = model_config.get("task", "transcribe")

    # Інференс з вимірюванням часу
    torch.cuda.synchronize() if device.startswith("cuda") else None
    t_start = time.perf_counter()

    with torch.no_grad():
        generated_ids = model.generate(**inputs, **generate_kwargs)

    torch.cuda.synchronize() if device.startswith("cuda") else None
    t_end = time.perf_counter()

    hypothesis = processor.decode(generated_ids[0], skip_special_tokens=True)
    inference_time = t_end - t_start

    return hypothesis, inference_time


# ──────────────────────────────────────────────
# Бенчмарк
# ──────────────────────────────────────────────

def run_benchmark(
    model_name: str,
    model_config: dict,
    dataset_name: str,
    dataset_config: dict,
    device: str,
    dtype: torch.dtype,
    max_samples: int | None = None,
) -> ModelBenchmark:
    """Запускає бенчмарк моделі на датасеті."""

    print(f"\n{'='*60}")
    print(f"Модель: {model_name} ({model_config['params']})")
    print(f"Датасет: {dataset_name}")
    print(f"Пристрій: {device}")
    print(f"{'='*60}")

    # Завантаження моделі
    model, processor = load_model(model_config, device, dtype)
    sr = processor.feature_extractor.sampling_rate

    # Завантаження датасету
    print(f"  Завантаження датасету: {dataset_config['path']}")
    ds_kwargs = {"path": dataset_config["path"], "split": dataset_config["split"]}
    if "name" in dataset_config:
        ds_kwargs["name"] = dataset_config["name"]

    dataset = load_dataset(**ds_kwargs, trust_remote_code=True)
    dataset = dataset.cast_column(dataset_config["audio_col"], Audio(sr))

    if max_samples is not None:
        dataset = dataset.select(range(min(max_samples, len(dataset))))

    print(f"  Зразків для тестування: {len(dataset)}")

    benchmark = ModelBenchmark(
        model_name=model_name,
        params=model_config["params"],
        dataset=dataset_name,
        total_samples=len(dataset),
    )

    all_refs, all_hyps = [], []

    for i, sample in enumerate(dataset):
        audio = sample[dataset_config["audio_col"]]
        reference = sample[dataset_config["text_col"]]

        audio_array = audio["array"]
        audio_duration = len(audio_array) / sr

        hypothesis, inference_time = transcribe_sample(
            model, processor, audio_array, sr, model_config, device, dtype
        )

        ref_norm = normalize_text(reference)
        hyp_norm = normalize_text(hypothesis)

        # Уникаємо помилок при порожніх рядках
        if not ref_norm:
            continue

        sample_wer = wer(ref_norm, hyp_norm) if hyp_norm else 1.0
        sample_cer = cer(ref_norm, hyp_norm) if hyp_norm else 1.0
        rtf = inference_time / audio_duration if audio_duration > 0 else float("inf")

        result = TranscriptionResult(
            reference=reference,
            hypothesis=hypothesis,
            wer=sample_wer,
            cer=sample_cer,
            inference_time_s=round(inference_time, 4),
            audio_duration_s=round(audio_duration, 2),
            rtf=round(rtf, 4),
        )
        benchmark.results.append(result)
        all_refs.append(ref_norm)
        all_hyps.append(hyp_norm)

        # Прогрес
        status = "✅" if sample_wer < 0.3 else "⚠️" if sample_wer < 0.6 else "❌"
        print(
            f"  [{i+1}/{len(dataset)}] {status} "
            f"WER={sample_wer:.1%} | RTF={rtf:.2f} | "
            f'"{hypothesis[:60]}..."'
        )

    # Агреговані метрики (corpus-level)
    if all_refs and all_hyps:
        benchmark.avg_wer = wer(all_refs, all_hyps)
        benchmark.avg_cer = cer(all_refs, all_hyps)
    benchmark.avg_inference_time_s = (
        sum(r.inference_time_s for r in benchmark.results) / len(benchmark.results)
        if benchmark.results
        else 0
    )
    benchmark.avg_rtf = (
        sum(r.rtf for r in benchmark.results) / len(benchmark.results)
        if benchmark.results
        else 0
    )

    # Вивільняємо пам'ять
    del model, processor
    if device.startswith("cuda"):
        torch.cuda.empty_cache()

    return benchmark


# ──────────────────────────────────────────────
# Звіт
# ──────────────────────────────────────────────

def print_report(benchmarks: list[ModelBenchmark]):
    """Друкує підсумковий звіт."""
    print("\n")
    print("=" * 70)
    print("  ПІДСУМКОВИЙ ЗВІТ — Moonshine STT Benchmark (українська)")
    print("=" * 70)

    # Таблиця
    header = f"{'Модель':<25} {'Параметри':>10} {'WER':>8} {'CER':>8} {'RTF':>8} {'Час (с)':>10}"
    print(header)
    print("-" * 70)

    for b in benchmarks:
        row = (
            f"{b.model_name:<25} "
            f"{b.params:>10} "
            f"{b.avg_wer:>7.1%} "
            f"{b.avg_cer:>7.1%} "
            f"{b.avg_rtf:>7.3f} "
            f"{b.avg_inference_time_s:>9.3f}"
        )
        print(row)

    print("-" * 70)
    print("\nWER = Word Error Rate (менше — краще)")
    print("CER = Character Error Rate (менше — краще)")
    print("RTF = Real-Time Factor (< 1.0 = швидше за реальний час)")
    print()

    # Приклади транскрипцій
    for b in benchmarks:
        print(f"\n--- Приклади: {b.model_name} ---")
        for r in b.results[:3]:
            print(f"  Еталон:      {r.reference[:80]}")
            print(f"  Розпізнано:  {r.hypothesis[:80]}")
            print(f"  WER: {r.wer:.1%} | CER: {r.cer:.1%}")
            print()


def save_results(benchmarks: list[ModelBenchmark], output_path: str):
    """Зберігає результати у JSON."""
    data = []
    for b in benchmarks:
        entry = {
            "model_name": b.model_name,
            "params": b.params,
            "dataset": b.dataset,
            "avg_wer": round(b.avg_wer, 4),
            "avg_cer": round(b.avg_cer, 4),
            "avg_rtf": round(b.avg_rtf, 4),
            "avg_inference_time_s": round(b.avg_inference_time_s, 4),
            "total_samples": b.total_samples,
            "samples": [asdict(r) for r in b.results],
        }
        data.append(entry)

    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(f"\nРезультати збережено: {output_path}")


# ──────────────────────────────────────────────
# Тест з локального WAV файлу
# ──────────────────────────────────────────────

def test_local_wav(
    wav_path: str,
    reference_text: str | None = None,
    model_names: list[str] | None = None,
):
    """Тестує модель(і) на локальному WAV файлі."""
    device = "cuda:0" if torch.cuda.is_available() else "cpu"
    dtype = torch.float16 if torch.cuda.is_available() else torch.float32

    if model_names is None:
        model_names = ["moonshine-tiny-uk"]

    # Завантаження аудіо
    waveform, sample_rate = torchaudio.load(wav_path)

    # Конвертуємо в моно якщо стерео
    if waveform.shape[0] > 1:
        waveform = waveform.mean(dim=0, keepdim=True)

    print(f"\nАудіо: {wav_path}")
    print(f"Тривалість: {waveform.shape[1] / sample_rate:.2f} с")
    print(f"Sample rate: {sample_rate} Hz")
    if reference_text:
        print(f"Еталон: {reference_text}")

    for model_name in model_names:
        config = MODELS[model_name]
        model, processor = load_model(config, device, dtype)
        target_sr = processor.feature_extractor.sampling_rate

        # Ресемплінг якщо потрібно
        audio = waveform
        if sample_rate != target_sr:
            resampler = torchaudio.transforms.Resample(sample_rate, target_sr)
            audio = resampler(audio)

        audio_np = audio.squeeze().numpy()

        hypothesis, inference_time = transcribe_sample(
            model, processor, audio_np, target_sr, config, device, dtype
        )

        print(f"\n  [{model_name}]")
        print(f"  Розпізнано: {hypothesis}")
        print(f"  Час: {inference_time:.3f} с")

        if reference_text:
            ref_n = normalize_text(reference_text)
            hyp_n = normalize_text(hypothesis)
            if ref_n:
                print(f"  WER: {wer(ref_n, hyp_n):.1%}")
                print(f"  CER: {cer(ref_n, hyp_n):.1%}")

        del model, processor


# ──────────────────────────────────────────────
# Тест з мікрофону (потокове розпізнавання)
# ──────────────────────────────────────────────

def test_microphone_streaming():
    """
    Тест потокового розпізнавання з мікрофону через moonshine-voice.
    Потребує: pip install moonshine-voice
    """
    try:
        import moonshine_voice
    except ImportError:
        print("Для потокового тесту встановіть: pip install moonshine-voice")
        print("Потім запустіть: python -m moonshine_voice.mic_transcriber --language uk")
        return

    print("\n🎤 Запуск потокового розпізнавання з мікрофону...")
    print("   Мова: українська")
    print("   Натисніть Ctrl+C для зупинки\n")

    # Використовуємо CLI утиліту moonshine-voice
    import subprocess
    subprocess.run([
        "python", "-m", "moonshine_voice.mic_transcriber",
        "--language", "uk"
    ])


# ──────────────────────────────────────────────
# Main
# ──────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Бенчмарк Moonshine STT для української мови"
    )
    parser.add_argument(
        "--mode",
        choices=["benchmark", "wav", "mic"],
        default="benchmark",
        help="Режим: benchmark (датасети), wav (локальний файл), mic (мікрофон)",
    )
    parser.add_argument("--wav", type=str, help="Шлях до WAV файлу (для --mode wav)")
    parser.add_argument("--ref", type=str, help="Еталонний текст (для --mode wav)")
    parser.add_argument(
        "--models",
        nargs="+",
        default=list(MODELS.keys()),
        choices=list(MODELS.keys()),
        help="Моделі для тестування",
    )
    parser.add_argument(
        "--max-samples",
        type=int,
        default=None,
        help="Максимальна кількість зразків з датасету",
    )
    parser.add_argument(
        "--output",
        type=str,
        default="benchmark_results.json",
        help="Файл для збереження результатів",
    )
    args = parser.parse_args()

    if args.mode == "mic":
        test_microphone_streaming()
        return

    if args.mode == "wav":
        if not args.wav:
            print("Вкажіть шлях до WAV: --wav path/to/file.wav")
            return
        test_local_wav(args.wav, args.ref, args.models)
        return

    # Benchmark mode
    device = "cuda:0" if torch.cuda.is_available() else "cpu"
    dtype = torch.float16 if torch.cuda.is_available() else torch.float32

    print(f"Пристрій: {device}")
    print(f"Dtype: {dtype}")
    print(f"Моделі: {args.models}")

    benchmarks = []

    for ds_name, ds_config in DATASETS.items():
        for model_name in args.models:
            if model_name not in MODELS:
                print(f"Невідома модель: {model_name}")
                continue

            bench = run_benchmark(
                model_name=model_name,
                model_config=MODELS[model_name],
                dataset_name=ds_name,
                dataset_config=ds_config,
                device=device,
                dtype=dtype,
                max_samples=args.max_samples,
            )
            benchmarks.append(bench)

    print_report(benchmarks)
    save_results(benchmarks, args.output)


if __name__ == "__main__":
    main()