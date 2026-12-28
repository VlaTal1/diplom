"""Метрики експерименту з тестами (results/quiz_rows.json) за моделями.
Збої API (квота) не враховуються; невалідна відповідь моделі (немає JSON, помилка структури) – невдала генерація.
failures_from_logs.json – невдалі генерації, які в першому запуску були перезаписані повтором."""
import json
import statistics as st
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
API = ("429", "503", "RESOURCE_EXHAUSTED", "UNAVAILABLE", "402", "404")
rows = [r for r in json.load(open(HERE / "results/quiz_rows.json", encoding="utf8"))
        if not any(c in r.get("error", "") for c in API)]
extra = defaultdict(int)
for f in json.load(open(HERE / "failures_from_logs.json", encoding="utf8")):
    extra[f["model"]] += 1
by = defaultdict(list)
for r in rows:
    by[r["model"]].append(r)

summary = {}
print(f"{'модель':24s} {'спроб':>5s} {'валід':>9s} {'запит':>5s} {'цитата':>9s} {'ключ':>9s} {'сер,с':>6s} {'макс,с':>6s}  запитань 100/66/33 %")
for m in ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-3-flash-preview", "gemini-3.5-flash", "gemini-3.8-flash"]:
    rs = by[m]
    att = len(rs) + extra[m]
    val = sum(bool(r.get("valid")) for r in rs)
    qs = [q for r in rs if r.get("valid") for q in r["questions"]]
    judged = [q for q in qs if "judge" in q]
    t = [r["seconds"] for r in rs if "seconds" in r]
    nq = {lv: st.mean(len(r["questions"]) for r in rs if r["level"] == lv and r.get("valid")) for lv in (1.0, 0.66, 0.33)}
    s = {"attempts": att, "valid": val, "questions": len(qs),
         "quote_found": sum(q["quote_found"] for q in qs), "key_agree": sum(q["judge"] == q["key"] for q in judged),
         "judged": len(judged), "no_answer": sum(q["judge"] == "X" for q in judged),
         "t_mean": st.mean(t), "t_max": max(t), "nq": nq}
    summary[m] = s
    print(f"{m:24s} {att:5d} {val:4d} ({100 * val / att:3.0f}%) {len(qs):5d} {s['quote_found']:4d}/{len(qs):<4d} "
          f"{s['key_agree']:4d}/{len(judged):<4d} {s['t_mean']:6.1f} {s['t_max']:6.1f}  "
          + " / ".join(f"{nq[lv]:.1f}" for lv in (1.0, 0.66, 0.33)))
json.dump(summary, open(HERE / "results/quiz_summary.json", "w", encoding="utf8"), ensure_ascii=False, indent=1)
