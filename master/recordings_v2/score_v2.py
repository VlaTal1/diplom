"""Підрахунок підсумкових метрик за results/*.json з урахуванням еквівалентності «й»/«і»,
підтверджених відхилень (deviations.json) і сліпої розмітки наголосу (listening/)."""
import csv, json, sys
from collections import defaultdict
from pathlib import Path
from jiwer import wer, cer
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from bench_v2 import recording_truth, word_status, normalize  # noqa: E402

rows = json.load(open(HERE / "results/asr_rows.json", encoding="utf8"))
hyp = defaultdict(dict); meta = {}
for r in rows:
    hyp[r["recording"]][r["system"]] = normalize(r["hyp"])
    meta[(r["recording"], r["system"])] = r
systems = list(dict.fromkeys(r["system"] for r in rows))
truth = {rec: recording_truth(rec) for rec in hyp}

def flags(rec, sysname):
    st = word_status(truth[rec]["words"], hyp[rec][sysname].split())
    return {i for i, x in enumerate(st) if x != "ok"}, {i for i, x in enumerate(st) if x == "skipped"}

def det_hybrid(rec):
    vg, vgs = flags(rec, "Vosk граматика"); vc, _ = flags(rec, "Vosk класичне"); mc, _ = flags(rec, "Moonshine Tiny UK класичне")
    return vg | (vc & mc)

GROUPS = [("Дорослі, чисте читання", "clean"), ("Дорослі, сценарій помилок", "errors"), ("Дитина", "natural"), ("Усі записи", None)]
out = {}
for gname, mode in GROUPS:
    recs = [r for r in hyp if mode is None or truth[r]["mode"] == mode]
    res = {}
    for s in systems + ["Гібрид"]:
        tp = fn = fp = nw = rep = 0; W = C = R = 0.0
        for rec in recs:
            t = truth[rec]
            if s == "Гібрид":
                d = det_hybrid(rec)
            else:
                d, _ = flags(rec, s)
                act = " ".join(t["actual"]); h = hyp[rec][s]
                W += wer(act, h) if h else 1.0; C += cer(act, h) if h else 1.0; R += meta[(rec, s)]["rtf"]
            tp += len(d & t["read_error"]); fn += len(t["read_error"] - d); fp += len(d - t["read_error"])
            nw += len(t["words"]); rep += len(d & t["repeat"])
        n = len(recs)
        res[s] = {"wer": 100 * W / n if s != "Гібрид" else None, "cer": 100 * C / n if s != "Гібрид" else None,
                  "rtf": R / n if s != "Гібрид" else None, "tp": tp, "fn": fn, "fp": fp,
                  "recall": tp / (tp + fn) if tp + fn else None, "precision": tp / (tp + fp) if tp + fp else None,
                  "fp100": 100 * fp / nw, "repeat_fp": rep, "words": nw}
    out[gname] = res
    print(f"\n== {gname} ({len(recs)} записів)")
    for s, v in res.items():
        f = lambda x, k=1: "–" if x is None else f"{x:.{k}f}"
        print(f"{s:28s} WER={f(v['wer'])} CER={f(v['cer'])} RTF={f(v['rtf'],3)} TP={v['tp']} FN={v['fn']} FP={v['fp']} "
              f"recall={f(v['recall'],2)} prec={f(v['precision'],2)} FP/100={v['fp100']:.1f} повт={v['repeat_fp']}")

# ---------------- наголос + сліпа розмітка
S = json.load(open(HERE / "results/stress_rows.json", encoding="utf8"))
key = {k["n"]: k for k in json.load(open(HERE / "listening/key_hidden.json", encoding="utf8"))["stress"]}
lab = list(csv.reader(open(HERE / "listening/наголос_бланк.csv", encoding="utf-8-sig"), delimiter=";"))[1:]
human = {}
for r in lab:
    k = key[int(r[0])]
    if r[5].strip().isdigit():
        human[(k["rec"], k["index"])] = (int(r[5]), k["group"], k["pred"], k["refs"])
agree_pred = agree_dict = 0
grp = defaultdict(lambda: [0, 0, 0, 0])  # n, людина==модель, людина∈словник, людина∉словник(реальне відхилення)
for (rec, i), (h, g, pred, refs) in human.items():
    a = grp[g]; a[0] += 1; a[1] += h == pred; a[2] += h in refs; a[3] += h not in refs
print("\n== Сліпа розмітка наголосу")
for g, (n, hp, hd, hdev) in grp.items():
    print(f"{g:8s} n={n} людина=модель {hp} ({100*hp/n:.0f}%), людина=словник {hd} ({100*hd/n:.0f}%), відхилення від словника {hdev}")
# детекція відомих помилок
stress_sum = {}
for mode in ("clean", "errors", "natural"):
    L = [s for s in S if s["mode"] == mode]
    ch = [s for s in L if s["checked"]]
    te = [s for s in L if s["true_error"]]
    te_ch = [s for s in te if s["checked"]]
    det = [s for s in te_ch if not s["correct"]]
    flagged = [s for s in ch if not s["correct"] and not s["true_error"]]
    stress_sum[mode] = {"words": len(L), "checked": len(ch), "true_errors": len(te), "true_checked": len(te_ch),
                        "detected": len(det), "flagged_other": len(flagged)}
    print(mode, stress_sum[mode])
json.dump({"asr": out, "stress": stress_sum, "stress_blind": {g: v for g, v in grp.items()}},
          open(HERE / "results/summary.json", "w", encoding="utf8"), ensure_ascii=False, indent=1)
