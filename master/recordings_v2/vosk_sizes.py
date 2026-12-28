"""
Порівняння розмірів моделей Vosk для української на тих самих 20 записах:
small-uk-v3-nano, small-uk-v3-small, uk-v3-lgraph – класичний режим і граматика з повного тексту;
uk-v3 (статичний граф) – лише класичний режим, бо граматику ця модель не підтримує.
Методика та сама, що в bench_v2.py (VoskASR, нормалізація, «й» = «і»), CPU.
Результати: results/vosk_sizes.json (рядки у форматі asr_rows.json) + покриття текстів словником.
"""
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import bench_v2  # noqa: E402
from bench_v2 import KaldiRecognizer, Model, load_audio, normalize, recording_truth, MASTER, SR  # noqa: E402
import numpy as np  # noqa: E402

MODELS = [  # (назва, тека, чи підтримує граматику)
    ("vosk-nano", "vosk-model-small-uk-v3-nano", True),
    ("vosk-small", "vosk-model-small-uk-v3-small", True),
    ("vosk-lgraph", "vosk-model-uk-v3-lgraph", True),
    ("vosk-uk-v3", "vosk-model-uk-v3", False),
]


def vocab(model_dir: Path) -> set[str] | None:
    for p in (model_dir / "graph" / "words.txt", model_dir / "words.txt"):
        if p.exists():
            return {normalize(l.split()[0]) for l in p.open(encoding="utf8") if l.strip()}
    return None


def transcribe(model, audio, words):
    rec = KaldiRecognizer(model, SR) if words is None else \
        KaldiRecognizer(model, SR, json.dumps([" ".join(words), "<UNK>"], ensure_ascii=False))
    pcm = (np.clip(audio, -1, 1) * 32767).astype(np.int16).tobytes()
    parts = []
    for i in range(0, len(pcm), 4000):
        if rec.AcceptWaveform(pcm[i:i + 4000]):
            parts.append(json.loads(rec.Result()).get("text", ""))
    parts.append(json.loads(rec.FinalResult()).get("text", ""))
    return " ".join(w for w in " ".join(p for p in parts if p).split() if w not in ("<unk>", "[unk]"))


def main():
    recs = []
    for wav in sorted((HERE / "wav").glob("*.wav")):
        t = recording_truth(wav.stem); t.update(name=wav.stem, wav=wav.resolve()); recs.append(t)
    text_words = sorted({w for r in recs for w in r["words"]})
    rows, coverage = [], {}
    for name, folder, grammar in MODELS:
        d = MASTER / "vosk_models" / folder
        voc = vocab(d)
        if voc is not None:
            oov = [w for w in text_words if w not in voc]
            coverage[name] = {"vocab": len(voc), "text_words": len(text_words), "oov": oov}
            print(f"{name}: словник {len(voc)} слів, поза словником {len(oov)} з {len(text_words)}: {oov[:15]}", flush=True)
        t0 = time.perf_counter(); model = Model(str(d)); print(f"{name}: завантажено за {time.perf_counter() - t0:.0f} с", flush=True)
        modes = [("класичне", False)] + ([("граматика", True)] if grammar else [])
        for mode, use_g in modes:
            spent = total = 0.0
            for r in recs:
                audio, dur = load_audio(r["wav"])
                t0 = time.perf_counter()
                hyp = normalize(transcribe(model, audio, r["words"] if use_g else None))
                dt = time.perf_counter() - t0
                spent += dt; total += dur
                rows.append({"recording": r["name"], "system": f"{name} {mode}", "hyp": hyp, "rtf": dt / dur, "duration": dur})
            print(f"  {mode:10s} RTF {spent / total:.3f}", flush=True)
        del model
        json.dump({"rows": rows, "coverage": coverage}, open(HERE / "results/vosk_sizes.json", "w", encoding="utf8"),
                  ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
