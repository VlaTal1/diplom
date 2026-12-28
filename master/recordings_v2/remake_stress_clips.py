"""Перебудова фрагментів наголосу з контекстом (сусідні слова), той самий порядок і нумерація."""
import csv, json, subprocess, sys
from pathlib import Path
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE)); sys.path.insert(0, str(HERE.parent))
from make_listening import words_tier, cut, vowel_map  # noqa: E402
from bench_v2 import recording_truth  # noqa: E402
L = HERE / "listening"
key = json.load(open(L / "key_hidden.json", encoding="utf8"))
rows = []
tmp = L / "_tmp.wav"
for k in key["stress"]:
    t = recording_truth(k["rec"]); wt = words_tier(k["rec"]); i = k["index"]
    lo, hi = max(0, i - 1), min(len(wt) - 1, i + 1)
    cut(k["rec"], wt[lo][1] - 0.15, wt[hi][2] + 0.15, tmp)
    fn = f"stress/s{k['n']:03d}.wav"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(tmp), "-af", "adelay=800:all=1,apad=pad_dur=0.5",
                    "-ar", "44100", "-ac", "1", "-c:a", "pcm_s16le", str(L / fn)], check=True)
    phrase = " ".join(t["words"][lo:i] + [t["words"][i].upper()] + t["words"][i + 1:hi + 1])
    rows.append([k["n"], fn, phrase, k["word"], vowel_map(k["word"]), "", ""])
tmp.unlink()
with open(L / "наголос_бланк.csv", "w", newline="", encoding="utf-8-sig") as f:
    w = csv.writer(f, delimiter=";")
    w.writerow(["№", "файл", "фраза (слово ВЕЛИКИМИ)", "слово", "голосні", "почутий наголос (номер голосної)", "примітка"])
    w.writerows(rows)
print(len(rows))
