"""
Порівняння класичного STT та Guided Decoding для оцінки якості читання.

Моделі:
  1. Moonshine Tiny UK (27M) — спеціалізована українська
  2. Whisper Tiny (39M) — мультимовна baseline

Режими:
  A. Класичне розпізнавання (без підказок)
  B. Guided Decoding — LogitsProcessor, що зміщує ймовірності до очікуваних токенів

Встановлення:
  pip install transformers torch torchaudio soundfile jiwer

Запуск:
  python guided_benchmark.py
"""

import re
import time
import math
import json
from dataclasses import dataclass, asdict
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

# ──────────────────────────────────────────────────────────────
# Конфігурація
# ──────────────────────────────────────────────────────────────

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

# Сила зміщення логітів до очікуваних токенів (гіперпараметр для дослідження)
GUIDED_BIAS_STRENGTHS = [2.0, 5.0, 10.0, 20.0]


# ──────────────────────────────────────────────────────────────
# Нормалізація тексту
# ──────────────────────────────────────────────────────────────

def normalize_text(text: str) -> str:
    """Нормалізує текст для обчислення WER/CER."""
    text = text.lower().strip()
    text = re.sub(r'[^\w\s]', '', text)
    text = re.sub(r'\s+', ' ', text)
    return text.strip()


# ──────────────────────────────────────────────────────────────
# Guided Decoding LogitsProcessor
# ──────────────────────────────────────────────────────────────

class GuidedDecodingProcessor(LogitsProcessor):
    """
    Guided Decoding для оцінки якості читання.

    Ідея: ми знаємо, який текст має прочитати користувач.
    Замість того, щоб силувати модель видати саме цей текст,
    ми лише ЗМІЩУЄМО ймовірності у бік очікуваних токенів.

    Це дозволяє:
    - Підвищити точність розпізнавання коректно прочитаних слів
    - Зберегти здатність детектувати помилки (якщо bias не занадто великий)
    - Аналізувати різницю між "вільним" і "направленим" розпізнаванням

    Параметри:
    - expected_token_ids: токенізований очікуваний текст
    - bias_strength: наскільки сильно зміщувати логіти (гіперпараметр)
    - window_size: скільки наступних токенів враховувати (м'яке вікно)
    """

    def __init__(
            self,
            expected_token_ids: list[int],
            bias_strength: float = 5.0,
            window_size: int = 5,
            eos_token_id: int | None = None,
    ):
        self.expected_tokens = expected_token_ids
        self.bias_strength = bias_strength
        self.window_size = window_size
        self.eos_token_id = eos_token_id

        # Статистика для аналізу
        self.step_log: list[dict] = []

    def __call__(
            self, input_ids: torch.LongTensor, scores: torch.FloatTensor
    ) -> torch.FloatTensor:
        batch_size = input_ids.shape[0]

        for batch_idx in range(batch_size):
            # Поточна позиція генерації (без початкових токенів)
            current_len = input_ids.shape[1]
            # Позиція у очікуваному тексті
            # (приблизна оцінка — кількість вже згенерованих токенів)
            gen_position = max(0, current_len - 1)

            # Визначаємо вікно очікуваних токенів
            start_idx = min(gen_position, len(self.expected_tokens))
            end_idx = min(start_idx + self.window_size, len(self.expected_tokens))

            if start_idx >= len(self.expected_tokens):
                continue

            window_tokens = self.expected_tokens[start_idx:end_idx]

            # Зміщуємо логіти: чим ближче токен у вікні, тим більше bias
            for i, token_id in enumerate(window_tokens):
                # Лінійне затухання bias від першого до останнього в вікні
                decay = 1.0 - (i / max(self.window_size, 1))
                bias = self.bias_strength * decay
                scores[batch_idx, token_id] += bias

            # Логування для аналізу
            top_before = torch.topk(scores[batch_idx], k=5)
            self.step_log.append({
                "step": gen_position,
                "expected_window": window_tokens,
                "top5_tokens": top_before.indices.tolist(),
                "top5_scores": top_before.values.tolist(),
                "bias_applied": self.bias_strength,
            })

        return scores

    def get_analysis(self) -> dict:
        """Повертає аналіз роботи guided decoding."""
        if not self.step_log:
            return {}

        matched_steps = 0
        for entry in self.step_log:
            if any(t in entry["expected_window"] for t in entry["top5_tokens"][:1]):
                matched_steps += 1

        return {
            "total_steps": len(self.step_log),
            "matched_steps": matched_steps,
            "match_rate": matched_steps / len(self.step_log) if self.step_log else 0,
        }


# ──────────────────────────────────────────────────────────────
# Завантаження аудіо
# ──────────────────────────────────────────────────────────────

def load_audio(path: str, target_sr: int = 16000) -> tuple:
    """Завантажує аудіо через soundfile (без залежності від ffmpeg)."""
    audio_array, sr = sf.read(path, dtype="float32")

    # Конвертуємо стерео → моно
    if len(audio_array.shape) > 1:
        audio_array = audio_array.mean(axis=1)

    # Ресемплінг якщо потрібно
    if sr != target_sr:
        audio_tensor = torch.from_numpy(audio_array).unsqueeze(0)
        resampler = torchaudio.transforms.Resample(sr, target_sr)
        audio_tensor = resampler(audio_tensor)
        audio_array = audio_tensor.squeeze().numpy()
        sr = target_sr

    duration = len(audio_array) / sr
    return audio_array, sr, duration


# ──────────────────────────────────────────────────────────────
# Модель: транскрибування
# ──────────────────────────────────────────────────────────────

@dataclass
class TranscriptionResult:
    model_name: str
    mode: str  # "classic" або "guided_bias_X"
    hypothesis: str
    wer_score: float
    cer_score: float
    inference_time_s: float
    audio_duration_s: float
    rtf: float
    guided_analysis: dict | None = None


def transcribe(
        model,
        processor,
        audio_array,
        sampling_rate: int,
        model_type: str,
        model_config: dict,
        device: str,
        dtype: torch.dtype,
        logits_processor_list: LogitsProcessorList | None = None,
) -> tuple[str, float]:
    """Транскрибує аудіо. Повертає (текст, час)."""

    inputs = processor(
        audio_array,
        return_tensors="pt",
        sampling_rate=sampling_rate,
    )
    inputs = inputs.to(device, dtype)

    generate_kwargs = {}

    if model_type == "moonshine":
        token_limit_factor = 8 / sampling_rate
        if hasattr(inputs, "attention_mask") and inputs.attention_mask is not None:
            seq_lens = inputs.attention_mask.sum(dim=-1)
        else:
            seq_lens = torch.tensor([inputs.input_values.shape[-1]], device=device)
        max_length = int((seq_lens * token_limit_factor).max().item())
        generate_kwargs["max_length"] = max(max_length, 50)

    elif model_type == "whisper":
        generate_kwargs["language"] = model_config.get("language", "uk")
        generate_kwargs["task"] = model_config.get("task", "transcribe")

    if logits_processor_list is not None:
        generate_kwargs["logits_processor"] = logits_processor_list

    t_start = time.perf_counter()
    with torch.no_grad():
        generated_ids = model.generate(**inputs, **generate_kwargs)
    t_end = time.perf_counter()

    hypothesis = processor.decode(generated_ids[0], skip_special_tokens=True)
    return hypothesis, t_end - t_start


# ──────────────────────────────────────────────────────────────
# Основний бенчмарк
# ──────────────────────────────────────────────────────────────

def run_model_benchmark(
        model_name: str,
        model_config: dict,
        audio_array,
        sampling_rate: int,
        audio_duration: float,
        reference: str,
        device: str,
        dtype: torch.dtype,
) -> list[TranscriptionResult]:
    """Запускає всі режими для однієї моделі."""

    results = []
    hf_id = model_config["hf_id"]
    model_type = model_config["type"]

    print(f"\n{'=' * 65}")
    print(f"  Модель: {model_name} ({model_config['params']})")
    print(f"  HF ID: {hf_id}")
    print(f"{'=' * 65}")

    # Завантаження
    print("  ⏳ Завантаження моделі та процесора...")
    processor = AutoProcessor.from_pretrained(hf_id)
    if model_type == "moonshine":
        model = MoonshineForConditionalGeneration.from_pretrained(hf_id)
    else:
        model = WhisperForConditionalGeneration.from_pretrained(hf_id)
    model = model.to(device).to(dtype).eval()

    target_sr = processor.feature_extractor.sampling_rate
    ref_norm = normalize_text(reference)

    # ── A) Класичне розпізнавання ──
    print("\n  🔵 Режим: Класичне розпізнавання")
    hyp, inf_time = transcribe(
        model, processor, audio_array, target_sr,
        model_type, model_config, device, dtype,
    )
    hyp_norm = normalize_text(hyp)
    w = wer(ref_norm, hyp_norm) if hyp_norm else 1.0
    c = cer(ref_norm, hyp_norm) if hyp_norm else 1.0
    rtf = inf_time / audio_duration

    result = TranscriptionResult(
        model_name=model_name,
        mode="classic",
        hypothesis=hyp,
        wer_score=w,
        cer_score=c,
        inference_time_s=round(inf_time, 3),
        audio_duration_s=round(audio_duration, 2),
        rtf=round(rtf, 4),
    )
    results.append(result)

    print(f"     Текст:  {hyp[:100]}...")
    print(f"     WER:    {w:.1%}")
    print(f"     CER:    {c:.1%}")
    print(f"     Час:    {inf_time:.2f}с (RTF={rtf:.3f})")

    # ── B) Guided Decoding з різною силою bias ──
    # Токенізуємо очікуваний текст
    expected_token_ids = processor.tokenizer.encode(
        reference, add_special_tokens=False
    )
    print(f"\n  📊 Очікуваний текст: {len(expected_token_ids)} токенів")

    # Показуємо перші токени для розуміння
    first_tokens = expected_token_ids[:10]
    decoded_first = [processor.tokenizer.decode([t]) for t in first_tokens]
    print(f"     Перші токени: {list(zip(decoded_first, first_tokens))}")

    for bias_strength in GUIDED_BIAS_STRENGTHS:
        mode_name = f"guided_bias_{bias_strength}"
        print(f"\n  🟢 Режим: Guided Decoding (bias={bias_strength})")

        guided_processor = GuidedDecodingProcessor(
            expected_token_ids=expected_token_ids,
            bias_strength=bias_strength,
            window_size=5,
        )

        hyp, inf_time = transcribe(
            model, processor, audio_array, target_sr,
            model_type, model_config, device, dtype,
            logits_processor_list=LogitsProcessorList([guided_processor]),
        )
        hyp_norm = normalize_text(hyp)
        w = wer(ref_norm, hyp_norm) if hyp_norm else 1.0
        c = cer(ref_norm, hyp_norm) if hyp_norm else 1.0
        rtf = inf_time / audio_duration

        analysis = guided_processor.get_analysis()

        result = TranscriptionResult(
            model_name=model_name,
            mode=mode_name,
            hypothesis=hyp,
            wer_score=w,
            cer_score=c,
            inference_time_s=round(inf_time, 3),
            audio_duration_s=round(audio_duration, 2),
            rtf=round(rtf, 4),
            guided_analysis=analysis,
        )
        results.append(result)

        print(f"     Текст:  {hyp[:100]}...")
        print(f"     WER:    {w:.1%}")
        print(f"     CER:    {c:.1%}")
        print(f"     Час:    {inf_time:.2f}с (RTF={rtf:.3f})")
        if analysis:
            print(f"     Match rate: {analysis.get('match_rate', 0):.1%}")

    # Вивільнення пам'яті
    del model, processor
    if device.startswith("cuda"):
        torch.cuda.empty_cache()

    return results


# ──────────────────────────────────────────────────────────────
# Детальне порівняння слів (Word-level alignment)
# ──────────────────────────────────────────────────────────────

def word_level_comparison(reference: str, hypothesis: str) -> list[dict]:
    """
    Порівнює розпізнаний текст з еталоном на рівні слів.
    Використовує просте послідовне вирівнювання (alignment).
    """
    ref_words = normalize_text(reference).split()
    hyp_words = normalize_text(hypothesis).split()

    # Dynamic programming alignment (Levenshtein-based)
    n, m = len(ref_words), len(hyp_words)
    dp = [[0] * (m + 1) for _ in range(n + 1)]

    for i in range(n + 1):
        dp[i][0] = i
    for j in range(m + 1):
        dp[0][j] = j

    for i in range(1, n + 1):
        for j in range(1, m + 1):
            if ref_words[i - 1] == hyp_words[j - 1]:
                dp[i][j] = dp[i - 1][j - 1]
            else:
                dp[i][j] = 1 + min(
                    dp[i - 1][j],  # deletion
                    dp[i][j - 1],  # insertion
                    dp[i - 1][j - 1],  # substitution
                )

    # Backtrack
    alignment = []
    i, j = n, m
    while i > 0 or j > 0:
        if i > 0 and j > 0 and ref_words[i - 1] == hyp_words[j - 1]:
            alignment.append({
                "type": "correct",
                "ref": ref_words[i - 1],
                "hyp": hyp_words[j - 1],
            })
            i -= 1
            j -= 1
        elif i > 0 and j > 0 and dp[i][j] == dp[i - 1][j - 1] + 1:
            alignment.append({
                "type": "substitution",
                "ref": ref_words[i - 1],
                "hyp": hyp_words[j - 1],
            })
            i -= 1
            j -= 1
        elif j > 0 and dp[i][j] == dp[i][j - 1] + 1:
            alignment.append({
                "type": "insertion",
                "ref": "",
                "hyp": hyp_words[j - 1],
            })
            j -= 1
        elif i > 0:
            alignment.append({
                "type": "deletion",
                "ref": ref_words[i - 1],
                "hyp": "",
            })
            i -= 1
        else:
            break

    alignment.reverse()
    return alignment


# ──────────────────────────────────────────────────────────────
# Звіт
# ──────────────────────────────────────────────────────────────

def print_report(all_results: list[TranscriptionResult]):
    """Друкує підсумковий звіт."""

    print("\n")
    print("╔" + "═" * 78 + "╗")
    print("║" + "  ПІДСУМКОВИЙ ЗВІТ: Classic vs Guided Decoding (українська)".center(78) + "║")
    print("╚" + "═" * 78 + "╝")

    # Групуємо за моделлю
    models = {}
    for r in all_results:
        models.setdefault(r.model_name, []).append(r)

    for model_name, results in models.items():
        print(f"\n  📌 {model_name}")
        print(f"  {'Режим':<25} {'WER':>8} {'CER':>8} {'RTF':>8} {'Час (с)':>10}")
        print(f"  {'-' * 60}")

        for r in results:
            print(
                f"  {r.mode:<25} "
                f"{r.wer_score:>7.1%} "
                f"{r.cer_score:>7.1%} "
                f"{r.rtf:>7.3f} "
                f"{r.inference_time_s:>9.2f}"
            )

    # Детальне порівняння слів для classic та найкращого guided
    print("\n" + "─" * 80)
    print("  📝 ДЕТАЛЬНЕ ПОРІВНЯННЯ СЛІВ")
    print("─" * 80)

    for model_name, results in models.items():
        classic = next((r for r in results if r.mode == "classic"), None)
        best_guided = min(
            (r for r in results if r.mode.startswith("guided")),
            key=lambda r: r.wer_score,
            default=None,
        )

        if classic:
            print(f"\n  🔵 {model_name} — Classic (WER={classic.wer_score:.1%})")
            alignment = word_level_comparison(REFERENCE_TEXT, classic.hypothesis)
            _print_alignment(alignment)

        if best_guided:
            print(f"\n  🟢 {model_name} — {best_guided.mode} (WER={best_guided.wer_score:.1%})")
            alignment = word_level_comparison(REFERENCE_TEXT, best_guided.hypothesis)
            _print_alignment(alignment)


def _print_alignment(alignment: list[dict], max_show: int = 40):
    """Друкує вирівнювання слів з кольоровими індикаторами."""
    stats = {"correct": 0, "substitution": 0, "insertion": 0, "deletion": 0}

    for a in alignment[:max_show]:
        stats[a["type"]] += 1
        if a["type"] == "correct":
            icon = "  ✅"
            detail = a["ref"]
        elif a["type"] == "substitution":
            icon = "  ❌"
            detail = f'{a["ref"]} → {a["hyp"]}'
        elif a["type"] == "insertion":
            icon = "  ➕"
            detail = f'(додано: {a["hyp"]})'
        elif a["type"] == "deletion":
            icon = "  ➖"
            detail = f'(пропущено: {a["ref"]})'
        print(f"    {icon} {detail}")

    if len(alignment) > max_show:
        print(f"    ... (ще {len(alignment) - max_show} слів)")

    total = sum(stats.values())
    print(
        f"\n    Разом: {total} слів — "
        f"✅ {stats['correct']} правильних, "
        f"❌ {stats['substitution']} замін, "
        f"➕ {stats['insertion']} вставок, "
        f"➖ {stats['deletion']} пропусків"
    )


def save_results(all_results: list[TranscriptionResult], path: str):
    """Зберігає результати у JSON."""
    data = [asdict(r) for r in all_results]
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(f"\n💾 Результати збережено: {path}")


# ──────────────────────────────────────────────────────────────
# Main
# ──────────────────────────────────────────────────────────────

def main():
    print("🎙️  Benchmark: Classic vs Guided Decoding")
    print(f"   Аудіо: {AUDIO_PATH}")
    print(f"   Еталон: {REFERENCE_TEXT[:80]}...")

    # Перевірка файлу
    if not Path(AUDIO_PATH).exists():
        print(f"\n❌ Файл не знайдено: {AUDIO_PATH}")
        print("   Переконайся, що WAV файл лежить за вказаним шляхом.")
        return

    device = "cuda:0" if torch.cuda.is_available() else "cpu"
    dtype = torch.float16 if torch.cuda.is_available() else torch.float32
    print(f"   Пристрій: {device}, dtype: {dtype}")

    # Завантаження аудіо
    audio_array, sr, duration = load_audio(AUDIO_PATH)
    print(f"   Аудіо: {duration:.1f}с, SR={sr}Hz")

    # Моделі для тестування
    model_configs = {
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
    }

    all_results = []

    for model_name, config in model_configs.items():
        results = run_model_benchmark(
            model_name=model_name,
            model_config=config,
            audio_array=audio_array,
            sampling_rate=sr,
            audio_duration=duration,
            reference=REFERENCE_TEXT,
            device=device,
            dtype=dtype,
        )
        all_results.extend(results)

    # Звіт
    print_report(all_results)
    save_results(all_results, "guided_decoding_results.json")

    # Підсумок для дипломної роботи
    print("\n" + "═" * 80)
    print("  📚 ВИСНОВКИ ДЛЯ ДИПЛОМНОЇ РОБОТИ")
    print("═" * 80)
    print("""
    Цей експеримент демонструє базову ідею guided decoding:

    1. КЛАСИЧНЕ розпізнавання — модель не знає, що саме читає користувач.
       Результат залежить лише від акустичної моделі.

    2. GUIDED DECODING — модель отримує "підказку" у вигляді зміщення логітів.
       Різні значення bias_strength показують trade-off:
       - Малий bias (2.0): м'яка корекція, зберігає здатність виявляти помилки
       - Середній bias (5.0-10.0): баланс між точністю та виявленням помилок
       - Великий bias (20.0): сильна корекція, може маскувати реальні помилки

    Для оцінки якості читання оптимальним є СЕРЕДНІЙ bias, який:
    - Покращує розпізнавання правильно прочитаних слів
    - Все ще детектує значні відхилення від тексту
    - Дозволяє відрізнити помилки моделі від помилок читача

    Наступні кроки:
    - Підібрати оптимальний bias_strength на більшому датасеті
    - Реалізувати пословне вирівнювання з часовими мітками
    - Додати фонетичне порівняння для кращого виявлення помилок
    """)


if __name__ == "__main__":
    main()