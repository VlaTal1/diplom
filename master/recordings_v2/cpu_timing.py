"""
Замір швидкодії кандидатів для гібридної перевірки на CPU (як на сервері застосунку):
Moonshine tiny-uk / base-uk (transformers), Whisper large-v3-turbo (transformers fp32 і
faster-whisper int8). Та сама нарізка по паузах <= 25 с, жадібне декодування, 4 потоки.
Результати: results/cpu_timing.json (гіпотези + час) – для метрик гібриду.
"""
import json
import sys
import time
from pathlib import Path

import numpy as np
import torch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from bench_v2 import load_audio, normalize, split_on_pauses, SR  # noqa: E402

THREADS = 4
torch.set_num_threads(THREADS)
wavs = sorted((HERE / "wav").glob("*.wav"))
SUBSET = ["s1_text1_clean", "s2_text2_errors", "s3_text3_natural", "s1_text4_errors"]


def run_transformers(kind, hf_id, recs):
    from transformers import AutoProcessor, MoonshineForConditionalGeneration, WhisperForConditionalGeneration
    proc = AutoProcessor.from_pretrained(hf_id)
    cls = MoonshineForConditionalGeneration if kind == "moonshine" else WhisperForConditionalGeneration
    model = cls.from_pretrained(hf_id).float().eval()
    out = []
    for wav in recs:
        audio, dur = load_audio(wav)
        t0 = time.perf_counter(); words = []
        for a, b in split_on_pauses(audio):
            seg = audio[a:b]
            inp = proc(seg, return_tensors="pt", sampling_rate=SR)
            kw = {"max_length": max(int(len(seg) * 8 / SR), 50)} if kind == "moonshine" else {"language": "uk", "task": "transcribe"}
            with torch.no_grad():
                ids = model.generate(**inp, **kw)
            words += normalize(proc.decode(ids[0], skip_special_tokens=True)).split()
        out.append({"recording": wav.stem, "hyp": " ".join(words), "seconds": time.perf_counter() - t0, "duration": dur})
    return out


def run_faster_whisper(recs):
    from faster_whisper import WhisperModel
    model = WhisperModel("mobiuslabsgmbh/faster-whisper-large-v3-turbo", device="cpu", compute_type="int8", cpu_threads=THREADS)
    out = []
    for wav in recs:
        audio, dur = load_audio(wav)
        t0 = time.perf_counter(); words = []
        for a, b in split_on_pauses(audio):
            segs, _ = model.transcribe(audio[a:b], language="uk", beam_size=1, vad_filter=False,
                                       condition_on_previous_text=False, without_timestamps=True)
            words += normalize(" ".join(s.text for s in segs)).split()
        out.append({"recording": wav.stem, "hyp": " ".join(words), "seconds": time.perf_counter() - t0, "duration": dur})
    return out


results = json.load(open(HERE / 'results/cpu_timing.json', encoding='utf8')) if (HERE / 'results/cpu_timing.json').exists() else {}
plan = [
    ("moonshine-tiny-uk (transformers)", lambda: run_transformers("moonshine", "UsefulSensors/moonshine-tiny-uk", wavs)),
    ("moonshine-base-uk (transformers)", lambda: run_transformers("moonshine", "UsefulSensors/moonshine-base-uk", wavs)),
    ("whisper-large-v3-turbo (faster-whisper int8)", lambda: run_faster_whisper(wavs)),
    ("whisper-large-v3-turbo (transformers fp32)", lambda: run_transformers("whisper", "openai/whisper-large-v3-turbo",
                                                                            [w for w in wavs if w.stem in SUBSET])),
]
for name, fn in plan:
    if name in results:
        continue
    t0 = time.perf_counter()
    rows = fn()
    rtf = sum(r["seconds"] for r in rows) / sum(r["duration"] for r in rows)
    per40 = 40 * rtf
    results[name] = {"rows": rows, "rtf": rtf, "threads": THREADS}
    print(f"{name:48s} записів {len(rows):2d}  RTF {rtf:.3f}  ≈ {per40:5.1f} с на 40 с читання  (всього {time.perf_counter() - t0:.0f} с)", flush=True)
    json.dump(results, open(HERE / "results/cpu_timing.json", "w", encoding="utf8"), ensure_ascii=False, indent=1)
