"""
Набір для сліпого прослуховування після bench_v2.py.

A) asr/   – слова, у яких обидва розпізнавачі без тексту (Vosk класичне і Moonshine класичне)
           бачать помилку, хоча за сценарієм / розміткою її немає. Мета: з'ясувати, чи це
           непомічена реальна обмовка диктора, чи хибне спрацювання. Кліп містить слово
           разом із сусідніми словами, у бланку показано фразу.
B) stress/ – слова, які детектор наголосу позначив як помилку без підстав, вперемішку з
           контрольними словами без позначки. Кліп містить лише саме слово; у бланку –
           нумерація голосних, треба вписати номер почутого наголошеного складу.

Відповіді (ключ) лежать окремо в key_hidden.json – не відкривати до кінця розмітки.
Запуск (з master/): .venv-vosk/bin/python3 recordings_v2/make_listening.py
"""
import csv
import json
import random
import sys
from pathlib import Path

import numpy as np
import soundfile as sf

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE)); sys.path.insert(0, str(HERE.parent))
from bench_v2 import recording_truth, word_status  # noqa: E402
from textgrid_utils import parse_textgrid  # noqa: E402

SR = 16000
VOWELS = "аеєиіїоуюя"
OUT = HERE / "listening"
rng = random.Random(42)
N_STRESS_FLAGGED, N_STRESS_CONTROL = 50, 30


def words_tier(rec):
    spk = rec.split("_")[0]
    tiers = parse_textgrid(str(HERE / "results" / "mfa_output" / spk / f"{rec}.TextGrid"))
    return [(t, s, e) for t, s, e in tiers["words"] if t.strip()]


def cut(rec, start, end, path):
    audio, sr = sf.read(str(HERE / "wav" / f"{rec}.wav"), dtype="float32")
    a, b = max(0, int(start * sr)), min(len(audio), int(end * sr))
    seg = audio[a:b]
    fade = min(len(seg) // 4, int(0.01 * sr))
    if fade:
        seg[:fade] *= np.linspace(0, 1, fade); seg[-fade:] *= np.linspace(1, 0, fade)
    sf.write(str(path), seg, sr)


def vowel_map(w):
    k, parts = 0, []
    for ch in w:
        if ch in VOWELS:
            k += 1; parts.append(f"{k}:{ch}")
    return ";".join(parts)


def main():
    rows = json.load(open(HERE / "results" / "asr_rows.json", encoding="utf8"))
    hyp = {}
    for r in rows:
        hyp.setdefault(r["recording"], {})[r["system"]] = r["hyp"]

    # ---------------- A) ASR
    asr_items = []
    for rec in sorted(hyp):
        t = recording_truth(rec)
        fl = []
        for s in ("Vosk класичне", "Moonshine Tiny UK класичне"):
            st = word_status(t["words"], hyp[rec][s].split())
            fl.append({i for i, x in enumerate(st) if x != "ok"})
        cand = (fl[0] & fl[1]) - t["read_error"]
        wt = words_tier(rec)
        for i in sorted(cand):
            lo, hi = max(0, i - 1), min(len(wt) - 1, i + 1)
            phrase = " ".join(t["words"][lo:i] + [t["words"][i].upper()] + t["words"][i + 1:hi + 1])
            asr_items.append({"rec": rec, "index": i, "word": t["words"][i], "phrase": phrase,
                              "start": wt[lo][1] - 0.15, "end": wt[hi][2] + 0.15})
    rng.shuffle(asr_items)

    # ---------------- B) наголос
    S = json.load(open(HERE / "results" / "stress_rows.json", encoding="utf8"))
    flagged = [s for s in S if s["checked"] and not s["correct"] and not s["true_error"]]
    control = [s for s in S if s["checked"] and s["correct"] and not s["true_error"]]
    sample = [dict(s, group="flagged") for s in rng.sample(flagged, min(N_STRESS_FLAGGED, len(flagged)))]
    sample += [dict(s, group="control") for s in rng.sample(control, N_STRESS_CONTROL)]
    rng.shuffle(sample)

    (OUT / "asr").mkdir(parents=True, exist_ok=True)
    (OUT / "stress").mkdir(parents=True, exist_ok=True)
    key = {"asr": [], "stress": []}

    with open(OUT / "asr_бланк.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["№", "файл", "фраза (перевірити слово ВЕЛИКИМИ)", "відповідь (ok / інше / пропуск / нечітко)", "що прозвучало", "примітка"])
        for n, it in enumerate(asr_items, 1):
            fn = f"asr/a{n:03d}.wav"
            cut(it["rec"], it["start"], it["end"], OUT / fn)
            w.writerow([n, fn, it["phrase"], "", "", ""])
            key["asr"].append({"n": n, **{k: it[k] for k in ("rec", "index", "word")}})

    with open(OUT / "наголос_бланк.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["№", "файл", "слово", "голосні", "почутий наголос (номер голосної)", "примітка"])
        for n, s in enumerate(sample, 1):
            fn = f"stress/s{n:03d}.wav"
            cut(s["recording"], s["start"] - 0.05, s["end"] + 0.05, OUT / fn)
            w.writerow([n, fn, s["word"], vowel_map(s["word"]), "", ""])
            key["stress"].append({"n": n, "rec": s["recording"], "index": s["index"], "word": s["word"],
                                  "group": s["group"], "pred": s["pred"], "refs": s["refs"]})

    json.dump(key, open(OUT / "key_hidden.json", "w", encoding="utf8"), ensure_ascii=False, indent=1)
    print(f"asr: {len(asr_items)} фрагментів, наголос: {len(sample)} фрагментів "
          f"({min(N_STRESS_FLAGGED, len(flagged))} позначених з {len(flagged)} + {N_STRESS_CONTROL} контрольних)")


if __name__ == "__main__":
    main()
