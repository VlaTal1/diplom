"""Метрики для results_gpu.json (Whisper усіх розмірів, Moonshine tiny/base) разом з Vosk
з asr_rows.json; та сама методика, що в score_v2.py. Окремо – комбінації для гібриду."""
import itertools, json, sys
from collections import defaultdict
from pathlib import Path
from jiwer import wer, cer
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from bench_v2 import recording_truth, word_status, normalize  # noqa: E402

hyp, rtf = defaultdict(dict), defaultdict(dict)
for r in json.load(open(HERE / "results/asr_rows.json", encoding="utf8")):
    if r["system"].startswith("Vosk"):
        hyp[r["recording"]][r["system"]] = normalize(r["hyp"]); rtf[r["recording"]][r["system"]] = r["rtf"]
for r in json.load(open(HERE / "results/results_gpu.json", encoding="utf8")):
    s = f"{r['model']} {r['mode']}"
    hyp[r["recording"]][s] = normalize(r["hyp"]); rtf[r["recording"]][s] = r["rtf"]
if (HERE / "results/vosk_sizes.json").exists():  # усі розміри Vosk (vosk_sizes.py)
    for r in json.load(open(HERE / "results/vosk_sizes.json", encoding="utf8"))["rows"]:
        hyp[r["recording"]][r["system"]] = normalize(r["hyp"]); rtf[r["recording"]][r["system"]] = r["rtf"]
T = {rec: recording_truth(rec) for rec in hyp}
systems = list(dict.fromkeys(s for rec in hyp for s in hyp[rec]))

def flags(rec, s):
    return {i for i, x in enumerate(word_status(T[rec]["words"], hyp[rec][s].split())) if x != "ok"}
F = {(rec, s): flags(rec, s) for rec in hyp for s in systems}

def evaluate(det_fn):
    tp = fn = fp = nw = 0; sub = [0, 0]; ch = [0, 0]
    for rec, t in T.items():
        d = det_fn(rec)
        tp += len(d & t["read_error"]); fn += len(t["read_error"] - d); fp += len(d - t["read_error"]); nw += len(t["words"])
        for i in t["read_error"]:
            if i not in t["skipped"]:
                sub[0] += i in d; sub[1] += 1
            if t["mode"] == "natural":
                ch[0] += i in d; ch[1] += 1
    return {"found": tp, "total": tp + fn, "subs": sub, "child": ch, "fp100": 100 * fp / nw}

table = []
for s in systems:
    W = sum(wer(" ".join(T[r]["actual"]), hyp[r][s]) if hyp[r][s] else 1.0 for r in T) / len(T)
    C = sum(cer(" ".join(T[r]["actual"]), hyp[r][s]) if hyp[r][s] else 1.0 for r in T) / len(T)
    R = sum(rtf[r][s] for r in T) / len(T)
    e = evaluate(lambda rec, s=s: F[(rec, s)])
    table.append({"system": s, "wer": 100 * W, "cer": 100 * C, "rtf": R, **e})
print(f"{'система':36s} {'WER':>6s} {'CER':>6s} {'RTF':>6s}  знайдено  заміни  дитина  хибн/100")
for x in table:
    print(f"{x['system']:36s} {x['wer']:6.1f} {x['cer']:6.1f} {x['rtf']:6.3f}  {x['found']:>2}/{x['total']}   {x['subs'][0]:>2}/{x['subs'][1]}   {x['child'][0]}/{x['child'][1]}   {x['fp100']:5.1f}")

# комбінації: граматика ∨ X  та  граматика ∨ (X ∧ Y) для відкритих розпізнавачів (класичний режим)
open_sys = [s for s in systems if s.endswith("класичне")]
combos = []
for X in open_sys:
    combos.append((f"граматика ∨ {X}", evaluate(lambda rec, X=X: F[(rec, "Vosk граматика")] | F[(rec, X)])))
for X, Y in itertools.combinations(open_sys, 2):
    combos.append((f"граматика ∨ ({X} ∧ {Y})", evaluate(lambda rec, X=X, Y=Y: F[(rec, "Vosk граматика")] | (F[(rec, X)] & F[(rec, Y)]))))
print("\nКомбінації з виявленням >= 90 %, за зростанням хибних:")
good = sorted([c for c in combos if c[1]["found"] / c[1]["total"] >= 0.9], key=lambda c: c[1]["fp100"])
for name, e in good[:15]:
    print(f"  {name:75s} {e['found']}/{e['total']}  дитина {e['child'][0]}/{e['child'][1]}  хибн/100 {e['fp100']:.1f}")
json.dump({"systems": table, "combos": [{"name": n, **e} for n, e in combos]},
          open(HERE / "results/summary_gpu.json", "w", encoding="utf8"), ensure_ascii=False, indent=1)
