"""
Єдиний бенчмарк (v2) для розділу 2: Moonshine Tiny UK, Whisper Tiny, Vosk uk-v3-lgraph
на записах recordings_v2 (3 диктори, 20 записів).

Що вимірюється:
  1. WER/CER відносно того, що ФАКТИЧНО прозвучало (з урахуванням пропусків/замін/повторів),
     однакова нормалізація для всіх моделей, RTF в одному прогоні на одній машині.
  2. Виявлення помилок читання: розпізнаний текст вирівнюється з ЕТАЛОНОМ (як у застосунку),
     слова зі статусом "помилка"/"пропуск" порівнюються з ground truth сценаріїв і ручної
     розмітки -> recall, precision, хибні спрацювання; повтор слова не має давати помилку.
  3. Перевірка наголосу тим самим алгоритмом, що в застосунку (MFA з еталонним текстом ->
     ознаки -> stress_model.joblib -> словник), recall на відомих помилках наголосу.

Виправлення відносно старих скриптів:
  - Whisper/Moonshine: довгі записи ріжуться по паузах на фрагменти <= 25 с
    (feature extractor Whisper обрізає вхід до 30 с — у старому прогоні друга половина
    50-секундного запису просто не потрапляла в модель);
  - Vosk: збираються проміжні Result() по паузах, а не лише FinalResult();
  - guided decoding: позиція в еталоні рахується від кількості згенерованих токенів після
    префікса декодера, а для кожного фрагмента еталон починається з оціненої позиції читання.

Запуск (з master/):  .venv-vosk/bin/python3 recordings_v2/bench_v2.py
"""

import csv
import json
import re
import subprocess
import sys
import time
from pathlib import Path

import joblib
import numpy as np
import soundfile as sf
import torch
from jiwer import cer, wer
from transformers import (AutoProcessor, LogitsProcessor, LogitsProcessorList,
                          MoonshineForConditionalGeneration, WhisperForConditionalGeneration)
from vosk import KaldiRecognizer, Model, SetLogLevel

HERE = Path(__file__).resolve().parent
MASTER = HERE.parent
sys.path.insert(0, str(MASTER))
from stress_dictionary import count_vowels, reference_stress_indices  # noqa: E402
from stress_features import extract_syllable_features, vowel_phones_in_span  # noqa: E402
from textgrid_utils import parse_textgrid  # noqa: E402

SetLogLevel(-1)
torch.set_num_threads(4)
SR = 16000
BIASES = [5.0, 10.0, 20.0]
MAX_SEG = 25.0
VOSK_PATH = MASTER / "vosk_models" / "vosk-model-uk-v3-lgraph"
MFA_BIN = MASTER / ".miniforge3" / "envs" / "mfa" / "bin"
OUT = HERE / "results"
OUT.mkdir(exist_ok=True)


# Сполучники «й» та «і» в українській мові чергуються за правилами милозвучності й у
# мовленні часто не розрізняються, тому для оцінювання вони вважаються одним словом.
EQUIV = {"й": "і"}


def normalize(text: str) -> str:
    text = text.lower().replace("’", "").replace("'", "")
    text = re.sub(r"[^\w\s]", " ", text)
    return " ".join(EQUIV.get(w, w) for w in text.split())


# ---------------------------------------------------------------- дані
GT = json.load(open(HERE / "ground_truth.json", encoding="utf8"))
DEV = json.load(open(HERE / "deviations.json", encoding="utf8"))


def load_annotation(text_id: str, n_words: int) -> list[dict]:
    rows = list(csv.reader(open(HERE / f"annotation_{text_id}.csv", encoding="utf-8-sig"), delimiter=";"))[1:]
    out = [{"status": "ok", "read_as": ""} for _ in range(n_words)]
    for r in rows:
        i = int(r[0]) - 1
        st = r[2].strip().lower()
        st = "наголос" if st.startswith("наголос") else st
        out[i] = {"status": st, "read_as": r[3].strip()}
    return out


def recording_truth(name: str) -> dict:
    """Повертає: words (еталон), actual (що прозвучало), read_error (set індексів з помилкою
    читання), stress_error (dict індекс -> опис), skipped (set), repeat (set)."""
    spk, tid, mode = name.split("_")
    g = GT[tid]
    words = [EQUIV.get(w, w) for w in g["words"]]
    read_error, stress_error, skipped, repeat, subs = set(), {}, set(), set(), {}
    if mode == "errors":
        sc = g["scenario"]
        skipped = {e["index"] for e in sc["skip"]}
        subs = {e["index"]: e["read_as"] for e in sc["substitution"]}
        repeat = {e["index"] for e in sc["repeat"]}
        stress_error = {e["index"]: e["spoken"] for e in sc["stress_error"]}
        read_error = skipped | set(subs)
    elif mode == "natural":
        ann = load_annotation(tid, len(words))
        for i, a in enumerate(ann):
            if a["status"] == "пропуск":
                skipped.add(i); read_error.add(i)
            elif a["status"] == "помилка":
                read_error.add(i)
                ra = normalize(a["read_as"])
                if ra:
                    subs[i] = ra
            elif a["status"] == "повтор":
                repeat.add(i)
            elif a["status"] == "наголос":
                stress_error[i] = a["read_as"] or "annotated"
    for d in DEV.get(name, {}).get("substitution", []):
        subs[d["index"]] = d["read_as"]; read_error.add(d["index"])
    for d in DEV.get(name, {}).get("skip", []):
        skipped.add(d["index"]); read_error.add(d["index"])
    actual = []
    for i, w in enumerate(words):
        if i in skipped:
            continue
        actual.append(subs.get(i, w))
        if i in repeat:
            actual.append(w)
    return {"speaker": spk, "text": tid, "mode": mode, "words": words, "actual": actual,
            "read_error": read_error, "stress_error": stress_error, "skipped": skipped, "repeat": repeat}


def load_audio(path: Path) -> tuple[np.ndarray, float]:
    a, sr = sf.read(str(path), dtype="float32")
    if a.ndim > 1:
        a = a.mean(axis=1)
    assert sr == SR, path
    return a, len(a) / SR


# ---------------------------------------------------------------- нарізка по паузах
def split_on_pauses(audio: np.ndarray, max_len: float = MAX_SEG) -> list[tuple[int, int]]:
    hop = int(0.02 * SR)
    rms = np.array([np.sqrt(np.mean(audio[i:i + hop] ** 2) + 1e-12) for i in range(0, len(audio), hop)])
    thr = np.percentile(rms, 20) * 1.5
    quiet = rms < thr
    segs, start = [], 0
    while (len(audio) - start) / SR > max_len:
        lo = start + int(0.5 * max_len * SR)
        hi = start + int(max_len * SR)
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


# ---------------------------------------------------------------- вирівнювання
def align(ref: list[str], hyp: list[str]) -> list[tuple[str, int | None, int | None]]:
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


def word_status(ref: list[str], hyp: list[str]) -> list[str]:
    st = ["ok"] * len(ref)
    for op, i, _ in align(ref, hyp):
        if op == "sub":
            st[i] = "error"
        elif op == "del":
            st[i] = "skipped"
    return st


def reading_position(ref: list[str], hyp_so_far: list[str]) -> int:
    """Індекс еталонного слова, з якого, ймовірно, продовжується читання."""
    if not hyp_so_far:
        return 0
    window = ref[: min(len(ref), len(hyp_so_far) + 15)]
    last = 0
    for op, i, _ in align(window, hyp_so_far):
        if op in ("ok", "sub") and i is not None:
            last = i + 1
    return last


# ---------------------------------------------------------------- guided decoding
class GuidedProcessor(LogitsProcessor):
    """Та сама логіка, що в guided_benchmark.py (вікно k=5, лінійне затухання), але позиція
    рахується від кількості токенів, згенерованих після префікса декодера."""

    def __init__(self, expected: list[int], bias: float, window: int = 5):
        self.expected, self.bias, self.window = expected, bias, window
        self.prefix_len = None

    def __call__(self, input_ids, scores):
        if self.prefix_len is None:
            self.prefix_len = input_ids.shape[1]
        pos = input_ids.shape[1] - self.prefix_len
        win = self.expected[pos:pos + self.window]
        for i, tok in enumerate(win):
            scores[:, tok] += self.bias * (1.0 - i / self.window)
        return scores


class NeuralASR:
    def __init__(self, kind: str):
        self.kind = kind
        hf = "UsefulSensors/moonshine-tiny-uk" if kind == "moonshine" else "openai/whisper-tiny"
        self.proc = AutoProcessor.from_pretrained(hf)
        cls = MoonshineForConditionalGeneration if kind == "moonshine" else WhisperForConditionalGeneration
        self.model = cls.from_pretrained(hf).eval()

    def _decode(self, seg: np.ndarray, processors=None) -> str:
        inputs = self.proc(seg, return_tensors="pt", sampling_rate=SR)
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

    def transcribe(self, audio: np.ndarray, ref_words: list[str] | None, bias: float | None) -> str:
        hyp: list[str] = []
        for a, b in split_on_pauses(audio):
            procs = None
            if bias is not None:
                pos = reading_position(ref_words, hyp)
                rest = " ".join(ref_words[pos:])
                expected = self.proc.tokenizer.encode(" " + rest, add_special_tokens=False)
                procs = [GuidedProcessor(expected, bias)]
            hyp += normalize(self._decode(audio[a:b], procs)).split()
        return " ".join(hyp)


class VoskASR:
    def __init__(self):
        self.model = Model(str(VOSK_PATH))

    def transcribe(self, audio: np.ndarray, ref_words: list[str] | None) -> str:
        if ref_words is None:
            rec = KaldiRecognizer(self.model, SR)
        else:
            rec = KaldiRecognizer(self.model, SR, json.dumps([" ".join(ref_words), "<UNK>"], ensure_ascii=False))
        pcm = (np.clip(audio, -1, 1) * 32767).astype(np.int16).tobytes()
        parts = []
        for i in range(0, len(pcm), 4000):
            if rec.AcceptWaveform(pcm[i:i + 4000]):
                parts.append(json.loads(rec.Result()).get("text", ""))
        parts.append(json.loads(rec.FinalResult()).get("text", ""))
        text = " ".join(p for p in parts if p)
        return " ".join(w for w in text.split() if w not in ("<unk>", "[unk]"))


# ---------------------------------------------------------------- наголос (алгоритм застосунку)
def run_mfa(recs: list[dict]) -> Path:
    corpus, out = OUT / "mfa_corpus", OUT / "mfa_output"
    for r in recs:
        d = corpus / r["speaker"]
        d.mkdir(parents=True, exist_ok=True)
        dst = d / f"{r['name']}.wav"
        if not dst.exists():
            dst.symlink_to(r["wav"])
        (d / f"{r['name']}.txt").write_text(" ".join(r["words"]), encoding="utf8")
    if not out.exists():
        env = {"PATH": f"{MFA_BIN}:/usr/bin:/bin", "HOME": str(Path.home())}
        subprocess.run([str(MFA_BIN / "mfa"), "align", str(corpus), "ukrainian_mfa", "ukrainian_mfa", str(out),
                        "--clean", "-j", "4", "--beam", "100", "--retry_beam", "400"], check=True, env=env)
    return out


def zscore(x):
    x = np.asarray(x, dtype=np.float64)
    s = x.std()
    return (x - x.mean()) / s if s > 1e-9 else np.zeros_like(x)


def stress_check(r: dict, mfa_out: Path, bundle: dict) -> list[dict]:
    tg = mfa_out / r["speaker"] / f"{r['name']}.TextGrid"
    tiers = parse_textgrid(str(tg))
    words_tier = [(t, s, e) for t, s, e in tiers["words"] if t.strip()]
    audio, _ = load_audio(r["wav"])
    audio = audio.astype(np.float64)
    model, phones = bundle["model"], bundle["phone_list"]
    out = []
    for idx in range(min(len(words_tier), len(r["words"]))):
        w = r["words"][idx]
        nv, refs = count_vowels(w), reference_stress_indices(w)
        if nv <= 1 or refs is None:
            out.append({"index": idx, "checked": False}); continue
        vp = vowel_phones_in_span(tiers["phones"], words_tier[idx][1], words_tier[idx][2])
        if len(vp) != nv:
            out.append({"index": idx, "checked": False}); continue
        f = extract_syllable_features(vp, audio, SR)
        e, du, p, n = zscore(f["energy"]), zscore(f["duration"]), zscore(f["pitch"]), len(f["duration"])
        X = np.array([[e[i], du[i], p[i], i / max(1, n - 1), n] + [1.0 if f["phone_id"][i] == ph else 0.0 for ph in phones]
                      for i in range(n)])
        pred = int(np.argmax(model.predict_proba(X)[:, 1])) + 1
        out.append({"index": idx, "checked": True, "pred": pred, "refs": sorted(refs), "correct": pred in refs,
                    "start": words_tier[idx][1], "end": words_tier[idx][2]})
    return out


# ---------------------------------------------------------------- головний прогін
def main():
    recs = []
    for wav in sorted((HERE / "wav").glob("*.wav")):
        t = recording_truth(wav.stem)
        t.update(name=wav.stem, wav=wav.resolve())
        recs.append(t)
    print(f"{len(recs)} записів")

    systems = []  # (назва, функція(audio, rec) -> hyp)
    vosk = VoskASR()
    systems.append(("Vosk класичне", lambda a, r: vosk.transcribe(a, None)))
    systems.append(("Vosk граматика", lambda a, r: vosk.transcribe(a, r["words"])))
    for kind, label in (("moonshine", "Moonshine Tiny UK"), ("whisper", "Whisper Tiny")):
        asr = NeuralASR(kind)
        systems.append((f"{label} класичне", lambda a, r, asr=asr: asr.transcribe(a, None, None)))
        for b in BIASES:
            systems.append((f"{label} β={int(b)}", lambda a, r, asr=asr, b=b: asr.transcribe(a, r["words"], b)))

    rows = []
    for r in recs:
        audio, dur = load_audio(r["wav"])
        actual = " ".join(r["actual"])
        for name, fn in systems:
            t0 = time.perf_counter()
            hyp = normalize(fn(audio, r))
            dt = time.perf_counter() - t0
            st = word_status(r["words"], hyp.split())
            det = {i for i, s in enumerate(st) if s != "ok"}
            truth = r["read_error"]
            rows.append({
                "recording": r["name"], "speaker": r["speaker"], "mode": r["mode"], "system": name,
                "wer": wer(actual, hyp) if hyp else 1.0, "cer": cer(actual, hyp) if hyp else 1.0,
                "rtf": dt / dur, "duration": dur, "n_words": len(r["words"]),
                "tp": len(det & truth), "fn": len(truth - det), "fp": len(det - truth),
                "repeat_fp": len(det & r["repeat"]),
                "hyp": hyp,
            })
            print(f"{r['name']:22s} {name:26s} WER={rows[-1]['wer']:.3f} TP={rows[-1]['tp']} FN={rows[-1]['fn']} FP={rows[-1]['fp']} RTF={rows[-1]['rtf']:.3f}")
    json.dump(rows, open(OUT / "asr_rows.json", "w", encoding="utf8"), ensure_ascii=False, indent=1)

    # наголос
    mfa_out = run_mfa(recs)
    bundle = joblib.load(MASTER / "stress_model.joblib")
    srows = []
    for r in recs:
        for v in stress_check(r, mfa_out, bundle):
            i = v["index"]
            if i in r["skipped"] or i in r["read_error"]:
                continue  # слово не прочитано або прочитано інше слово
            srows.append({"recording": r["name"], "speaker": r["speaker"], "mode": r["mode"], "index": i,
                          "word": r["words"][i], "true_error": i in r["stress_error"],
                          "true_desc": r["stress_error"].get(i, ""), **v})
    json.dump(srows, open(OUT / "stress_rows.json", "w", encoding="utf8"), ensure_ascii=False, indent=1)
    print("done")


if __name__ == "__main__":
    main()
