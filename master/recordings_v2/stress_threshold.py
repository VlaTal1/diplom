"""Аналіз порогу впевненості для позначок помилки наголосу (recordings_v2).
Запас впевненості слова = P(передбачений склад) − max P(склад зі словника).
Позначка «помилка» ставиться лише при запасі >= τ."""
import csv, json, sys
from pathlib import Path
import joblib, numpy as np
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE)); sys.path.insert(0, str(HERE.parent))
from bench_v2 import recording_truth, load_audio, zscore, SR  # noqa
from stress_dictionary import count_vowels, reference_stress_indices  # noqa
from stress_features import extract_syllable_features, vowel_phones_in_span  # noqa
from textgrid_utils import parse_textgrid  # noqa

bundle = joblib.load(HERE.parent / "stress_model.joblib")
model, phones = bundle["model"], bundle["phone_list"]
key = json.load(open(HERE / "listening/key_hidden.json", encoding="utf8"))["stress"]
lab = list(csv.reader(open(HERE / "listening/наголос_бланк.csv", encoding="utf-8-sig"), delimiter=";"))[1:]
heard = {}
for r in lab:
    k = key[int(r[0]) - 1]
    if r[5].strip().isdigit():
        heard[(k["rec"], k["index"])] = (int(r[5]), k["refs"])

items = []  # (margin, label) label: 1 реальна помилка, 0 правильно, None невідомо
for wav in sorted((HERE / "wav").glob("*.wav")):
    rec = wav.stem; t = recording_truth(rec)
    tiers = parse_textgrid(str(HERE / "results/mfa_output" / t["speaker"] / f"{rec}.TextGrid"))
    wt = [(x, s, e) for x, s, e in tiers["words"] if x.strip()]
    audio, _ = load_audio(wav); audio = audio.astype(np.float64)
    for i in range(min(len(wt), len(t["words"]))):
        if i in t["read_error"]:
            continue
        w = t["words"][i]; nv = count_vowels(w); refs = reference_stress_indices(w)
        if nv <= 1 or refs is None:
            continue
        vp = vowel_phones_in_span(tiers["phones"], wt[i][1], wt[i][2])
        if len(vp) != nv:
            continue
        f = extract_syllable_features(vp, audio, SR)
        e, du, p, n = zscore(f["energy"]), zscore(f["duration"]), zscore(f["pitch"]), len(f["duration"])
        X = np.array([[e[j], du[j], p[j], j / max(1, n - 1), n] + [1.0 if f["phone_id"][j] == ph else 0.0 for ph in phones] for j in range(n)])
        pr = model.predict_proba(X)[:, 1]
        pred = int(np.argmax(pr)) + 1
        margin = 0.0 if pred in refs else float(pr[pred - 1] - max(pr[r - 1] for r in refs))
        if i in t["stress_error"]:
            src, label = "known", 1                       # сценарій або розмітка сестри
        elif (rec, i) in heard:
            h, rr = heard[(rec, i)]
            src, label = "blind", (0 if h in rr else 1)  # сліпе прослуховування
        else:
            src, label = "none", None
        items.append((margin, src, label, pred in refs))

n_words = len(items)
known = [m for m, src, l, ok in items if src == "known"]
blind_flag = [(m, l) for m, src, l, ok in items if src == "blind" and not ok]
other_flag = [m for m, src, l, ok in items if src != "known" and not ok]   # позначки поза відомими помилками
print(f"перевірених слів {n_words}; відомих помилок наголосу {len(known)}; позначок поза ними {len(other_flag)}; з них прослухано {len(blind_flag)}")
print(f"{'τ':>5} | {'знайдено відомих':>16} | {'позначок поза ними':>18} | {'з них справжніх*':>16} | {'хибних на 100 слів':>18}")
for tau in (0.0, 0.1, 0.2, 0.25, 0.3, 0.35, 0.4, 0.5):
    hit = lambda m: m > 0 and m >= tau
    k = sum(hit(m) for m in known)
    o = sum(hit(m) for m in other_flag)
    b = [l for m, l in blind_flag if hit(m)]
    real = (sum(b) / len(b)) if b else 0.0
    fp = o * (1 - real)
    print(f"{tau:5.2f} | {k:>7}/{len(known)} ({100*k/len(known):3.0f}%) | {o:>18} | {100*real:>14.0f}% | {100*fp/n_words:>18.1f}")
print("* частка справжніх відхилень серед прослуханих позначок вище порогу (сліпа вибірка, n зменшується з ростом τ)")
