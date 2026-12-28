"""
Розпізнавання записів recordings_v2 моделями Whisper (усі розміри) і Moonshine на GPU.

Методика повністю збігається з recordings_v2/bench_v2.py:
  - запис ріжеться по паузах на фрагменти <= 25 с;
  - класичний режим + м'яке зміщення логітів β = 5, 10, 20 (вікно k = 5, лінійне затухання),
    очікуваний текст для кожного фрагмента починається з оціненої позиції читання;
  - нормалізація: нижній регістр, пунктуація -> пробіл, «й» = «і».

Скрипт лише розпізнає й зберігає гіпотези (results_gpu.json); метрики рахуються локально
тим самим score-скриптом, що й для решти експериментів.

Запуск:
  python gpu_bench.py                       # усі моделі, усі режими
  python gpu_bench.py --models whisper-small whisper-large-v3
  python gpu_bench.py --no-bias             # лише класичний режим
Перерваний прогін можна просто запустити знову – готові (модель, режим) пропускаються.
"""

import argparse
import json
import platform
import re
import sys
import time
from pathlib import Path

import numpy as np
import soundfile as sf
import torch
from transformers import (AutoProcessor, LogitsProcessor, LogitsProcessorList,
                          MoonshineForConditionalGeneration, WhisperForConditionalGeneration)

HERE = Path(__file__).resolve().parent
SR = 16000
MAX_SEG = 25.0
BIASES = [5.0, 10.0, 20.0]
EQUIV = {"й": "і"}

MODELS = {
    "whisper-tiny": ("whisper", "openai/whisper-tiny"),
    "whisper-base": ("whisper", "openai/whisper-base"),
    "whisper-small": ("whisper", "openai/whisper-small"),
    "whisper-medium": ("whisper", "openai/whisper-medium"),
    "whisper-large-v3-turbo": ("whisper", "openai/whisper-large-v3-turbo"),
    "whisper-large-v3": ("whisper", "openai/whisper-large-v3"),
    "moonshine-tiny-uk": ("moonshine", "UsefulSensors/moonshine-tiny-uk"),
    # Може не існувати – тоді модель просто пропускається з повідомленням.
    "moonshine-base-uk": ("moonshine", "UsefulSensors/moonshine-base-uk"),
}


def normalize(text: str) -> str:
    text = text.lower().replace("’", "").replace("'", "")
    text = re.sub(r"[^\w\s]", " ", text)
    return " ".join(EQUIV.get(w, w) for w in text.split())


def split_on_pauses(audio: np.ndarray, max_len: float = MAX_SEG) -> list[tuple[int, int]]:
    hop = int(0.02 * SR)
    rms = np.array([np.sqrt(np.mean(audio[i:i + hop] ** 2) + 1e-12) for i in range(0, len(audio), hop)])
    quiet = rms < np.percentile(rms, 20) * 1.5
    segs, start = [], 0
    while (len(audio) - start) / SR > max_len:
        lo, hi = start + int(0.5 * max_len * SR), start + int(max_len * SR)
        best, best_len, run = None, 0, 0
        for f in range(lo // hop, hi // hop):
            run = run + 1 if quiet[f] else 0
            if run >= best_len and run > 0:
                best_len, best = run, f
        cut = (best - best_len // 2) * hop if best is not None else hi
        segs.append((start, cut))
        start = cut
    segs.append((start, len(audio)))
    return segs


def align(ref, hyp):
    n, m = len(ref), len(hyp)
    d = np.zeros((n + 1, m + 1), dtype=np.int32)
    d[:, 0] = np.arange(n + 1)
    d[0, :] = np.arange(m + 1)
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            d[i, j] = min(d[i - 1, j] + 1, d[i, j - 1] + 1, d[i - 1, j - 1] + (ref[i - 1] != hyp[j - 1]))
    ops, i, j = [], n, m
    while i > 0 or j > 0:
        if i > 0 and j > 0 and d[i, j] == d[i - 1, j - 1] + (ref[i - 1] != hyp[j - 1]):
            ops.append(("ok" if ref[i - 1] == hyp[j - 1] else "sub", i - 1, j - 1)); i -= 1; j -= 1
        elif i > 0 and d[i, j] == d[i - 1, j] + 1:
            ops.append(("del", i - 1, None)); i -= 1
        else:
            ops.append(("ins", None, j - 1)); j -= 1
    return ops[::-1]


def reading_position(ref, hyp_so_far):
    if not hyp_so_far:
        return 0
    window = ref[: min(len(ref), len(hyp_so_far) + 15)]
    last = 0
    for op, i, _ in align(window, hyp_so_far):
        if op in ("ok", "sub") and i is not None:
            last = i + 1
    return last


class GuidedProcessor(LogitsProcessor):
    def __init__(self, expected, bias, window=5):
        self.expected, self.bias, self.window = expected, bias, window
        self.prefix_len = None

    def __call__(self, input_ids, scores):
        if self.prefix_len is None:
            self.prefix_len = input_ids.shape[1]
        pos = input_ids.shape[1] - self.prefix_len
        for i, tok in enumerate(self.expected[pos:pos + self.window]):
            scores[:, tok] += self.bias * (1.0 - i / self.window)
        return scores


class ASR:
    def __init__(self, kind, hf_id, device, dtype):
        self.kind, self.device, self.dtype = kind, device, dtype
        self.proc = AutoProcessor.from_pretrained(hf_id)
        cls = MoonshineForConditionalGeneration if kind == "moonshine" else WhisperForConditionalGeneration
        self.model = cls.from_pretrained(hf_id).to(device=device, dtype=dtype).eval()

    def _decode(self, seg, processors=None):
        inputs = self.proc(seg, return_tensors="pt", sampling_rate=SR)
        inputs = {k: (v.to(self.device, self.dtype) if v.is_floating_point() else v.to(self.device)) for k, v in inputs.items()}
        kw = {}
        if self.kind == "moonshine":
            kw["max_length"] = max(int(len(seg) * 8 / SR), 50)
        else:
            kw.update(language="uk", task="transcribe")
        if processors:
            kw["logits_processor"] = LogitsProcessorList(processors)
        with torch.no_grad():
            ids = self.model.generate(**inputs, **kw)
        return self.proc.decode(ids[0], skip_special_tokens=True)

    def transcribe(self, audio, ref_words, bias):
        hyp = []
        for a, b in split_on_pauses(audio):
            procs = None
            if bias is not None:
                rest = " ".join(ref_words[reading_position(ref_words, hyp):])
                procs = [GuidedProcessor(self.proc.tokenizer.encode(" " + rest, add_special_tokens=False), bias)]
            hyp += normalize(self._decode(audio[a:b], procs)).split()
        return " ".join(hyp)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=str(HERE / "data"))
    ap.add_argument("--out", default=str(HERE / "results_gpu.json"))
    ap.add_argument("--models", nargs="*", default=list(MODELS))
    ap.add_argument("--no-bias", action="store_true", help="лише класичний режим")
    ap.add_argument("--fp16", action="store_true", help="float16 замість float32 (швидше, трохи інша точність)")
    ap.add_argument("--device", default="cuda" if torch.cuda.is_available() else "cpu")
    ap.add_argument("--limit", type=int, default=0, help="лише перші N записів (для швидкої перевірки)")
    args = ap.parse_args()

    dtype = torch.float16 if args.fp16 and args.device.startswith("cuda") else torch.float32
    data = Path(args.data)
    recs = []
    for wav in sorted((data / "wav").glob("*.wav")):
        audio, sr = sf.read(str(wav), dtype="float32")
        assert sr == SR, f"{wav}: очікується 16 кГц"
        tid = wav.stem.split("_")[1]
        words = normalize((data / "texts" / f"{tid}.txt").read_text(encoding="utf8")).split()
        recs.append((wav.stem, audio, len(audio) / SR, words))
    if args.limit:
        recs = recs[:args.limit]
    total_audio = sum(r[2] for r in recs)

    out = Path(args.out)
    rows = json.load(open(out, encoding="utf8")) if out.exists() else []
    # (модель, режим) вважається готовою, лише якщо пораховано всі поточні записи
    names = {r[0] for r in recs}
    got = {}
    for r in rows:
        got.setdefault((r["model"], r["mode"]), set()).add(r["recording"])
    done = {k for k, v in got.items() if names <= v}
    rows = [r for r in rows if (r["model"], r["mode"]) in done]
    env = {"device": args.device, "dtype": str(dtype), "gpu": torch.cuda.get_device_name(0) if torch.cuda.is_available() else None,
           "torch": torch.__version__, "python": platform.python_version()}
    print(f"{len(recs)} записів, {total_audio / 60:.1f} хв аудіо | {env}")

    modes = [("класичне", None)] + ([] if args.no_bias else [(f"β={int(b)}", b) for b in BIASES])
    for name in args.models:
        kind, hf_id = MODELS[name]
        todo = [(m, b) for m, b in modes if (name, m) not in done]
        if not todo:
            print(f"{name}: уже готово, пропускаю")
            continue
        try:
            t0 = time.perf_counter()
            asr = ASR(kind, hf_id, args.device, dtype)
            print(f"\n{name}: модель завантажено за {time.perf_counter() - t0:.0f} с")
        except Exception as e:
            print(f"\n{name}: ПРОПУЩЕНО – не вдалося завантажити ({e.__class__.__name__}: {e})")
            continue
        for mode, bias in todo:
            t_mode = time.perf_counter()
            for rec, audio, dur, words in recs:
                if args.device.startswith("cuda"):
                    torch.cuda.synchronize()
                t0 = time.perf_counter()
                hyp = asr.transcribe(audio, words, bias)
                if args.device.startswith("cuda"):
                    torch.cuda.synchronize()
                dt = time.perf_counter() - t0
                rows.append({"recording": rec, "model": name, "mode": mode, "hyp": hyp,
                             "duration": dur, "seconds": dt, "rtf": dt / dur, **env})
            json.dump(rows, open(out, "w", encoding="utf8"), ensure_ascii=False, indent=1)
            spent = time.perf_counter() - t_mode
            print(f"  {mode:10s} готово за {spent:6.1f} с (RTF {spent / total_audio:.3f})")
        del asr
        if args.device.startswith("cuda"):
            torch.cuda.empty_cache()
    print(f"\nРезультати: {out}")


if __name__ == "__main__":
    sys.exit(main())
