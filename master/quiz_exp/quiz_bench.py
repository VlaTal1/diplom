"""
Експеримент з генерування тесту на розуміння після читання на швидкість (розділ 2.3).

Вхід: 4 власні тексти (recordings_v2/texts) + уривок «Valse mélancolique» (еталонний текст застосунку),
кожен «прочитаний» на 100 %, 66 % і 33 % (як у застосунку: у модель іде лише прочитана частина).
Запит – той самий, що в застосунку (utils/prompt_utils.py: SHORT_EXCERPT_PROMPT).
Моделі-генератори: gemini-3-flash-preview, gemini-3.1-flash-lite, gemini-3.5-flash-lite, gemini-3.5-flash, gemini-3.8-flash; кожен вхід – REPEATS разів.

Метрики (автоматичні):
  - валідна структура: JSON, 1–3 запитання, 4 варіанти, рівно 1 правильний;
  - цитата знайдена в прочитаному тексті;
  - узгодженість ключа: незалежна модель (JUDGE) відповідає на запитання лише за прочитаним текстом,
    і її відповідь збігається з позначеною правильною;
  - час генерування.
Результати: results/quiz_rows.json, results/quiz_questions.csv (для ручної перевірки).
Запуск: python quiz_bench.py  (ключ GEMINI_API_KEY з ~/unik/diplom/diplom/.env)
"""
import csv
import importlib.util
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from pathlib import Path

from dotenv import dotenv_values
from google import genai
from google.genai import types

HERE = Path(__file__).resolve().parent
OUT = HERE / "results"; OUT.mkdir(exist_ok=True)
BACKEND = Path.home() / "projects/book-wise/book-wise-be-python"
GENERATORS = ["gemini-3-flash-preview", "gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-3.8-flash"]
JUDGE = "gemini-3.1-pro-preview"  # інша лінійка, ніж генератори
LEVELS = [1.0, 0.66, 0.33]
REPEATS = 2

spec = importlib.util.spec_from_file_location("prompt_utils", BACKEND / "utils/prompt_utils.py")
prompt_utils = importlib.util.module_from_spec(spec); spec.loader.exec_module(prompt_utils)
client = genai.Client(api_key=dotenv_values(Path.home() / "unik/diplom/diplom/.env")["GEMINI_API_KEY"])


def texts():
    out = []
    for p in sorted((HERE.parent / "recordings_v2/texts").glob("text*.txt")):
        out.append((p.stem, p.read_text(encoding="utf8").split()))
    ref = json.load(open(BACKEND / "resources/reference_texts/text_1.json", encoding="utf8"))
    out.append(("valse", ref["text"].split()))
    return out


def parse(text):  # як utils.get_json_from_response у застосунку
    m = re.search(r"<json_format>(.*?)</json_format>", text, re.DOTALL) or re.search(r"```json(.*?)```", text, re.DOTALL)
    if not m:
        raise ValueError("JSON не знайдено")
    return json.loads(m.group(1).strip())


norm = lambda s: " ".join(re.sub(r"[^\w\s]", " ", s.lower().replace("’", "").replace("'", "")).split())


def quote_found(quote, text):
    q, t = norm(quote), norm(text)
    if q and q in t:
        return True
    # допускаємо дрібні розбіжності (пропущене слово, інший відмінок)
    n = len(q.split()); tw = t.split()
    return any(SequenceMatcher(None, q, " ".join(tw[i:i + n])).ratio() >= 0.9 for i in range(max(1, len(tw) - n + 1)))


def call(**kw):
    """generate_content з повторами при перевищенні квоти (429/503)."""
    for attempt in range(8):
        try:
            t0 = time.perf_counter()
            resp = client.models.generate_content(**kw)
            return resp, time.perf_counter() - t0  # час лише вдалої спроби, без пауз між повторами
        except Exception as e:
            if attempt == 7 or not any(c in str(e) for c in ("429", "503", "RESOURCE_EXHAUSTED", "UNAVAILABLE")):
                raise
            time.sleep(min(60, 5 * 2 ** attempt))


def generate(model, text):
    resp, dt = call(model=model, contents=prompt_utils.get_comprehension_quiz_prompt(text))
    return resp.text or "", dt


def judge(text, q):
    letters = "ABCD"
    opts = "\n".join(f"{letters[i]}. {a['answer']}" for i, a in enumerate(q["answers"]))
    prompt = (f"Прочитай текст і дай відповідь на запитання з вибором відповіді, спираючись лише на текст.\n\n"
              f"Текст:\n{text}\n\nЗапитання: {q['question']}\n{opts}\n\n"
              f"Відповідай однією літерою (A, B, C або D). Якщо в тексті немає відповіді, напиши X.")
    resp, _ = call(model=JUDGE, contents=prompt,
                                          config=types.GenerateContentConfig(temperature=0))
    m = re.search(r"\b([ABCDX])\b", (resp.text or "").strip().upper())
    return m.group(1) if m else "?"


LOCK = threading.Lock()


def run_one(model, tid, level, rep, read):
    row = {"model": model, "text": tid, "level": level, "rep": rep, "n_words": len(read.split()), "read": read}
    try:
        raw, dt = generate(model, read)
        row.update(seconds=dt, raw=raw)
        qs = parse(raw)
        assert isinstance(qs, list)
        row["questions"] = []
        for q in qs:
            ok = (isinstance(q, dict) and len(q.get("answers", [])) == 4
                  and sum(bool(a.get("correct")) for a in q["answers"]) == 1)
            item = {"question": q.get("question", ""), "quote": q.get("quote", ""), "answers": q.get("answers", []),
                    "structure_ok": ok, "quote_found": quote_found(q.get("quote", ""), read)}
            if ok:
                item.update(key="ABCD"[[bool(a.get("correct")) for a in q["answers"]].index(True)], judge=judge(read, q))
            row["questions"].append(item)
        row["valid"] = 1 <= len(qs) <= 3 and all(x["structure_ok"] for x in row["questions"])
    except Exception as e:
        row.update(valid=False, error=f"{type(e).__name__}: {e}")
    return row


def run_model(model, jobs, rows, done, path):
    for tid, level, rep, read in jobs:
        if (model, tid, level, rep) in done:
            continue
        row = run_one(model, tid, level, rep, read)
        with LOCK:
            rows.append(row)
            json.dump(rows, open(path, "w", encoding="utf8"), ensure_ascii=False, indent=1)
            print(f"{model:24s} {tid:6s} {int(level * 100):3d}% rep{rep} valid={row.get('valid')} "
                  f"q={len(row.get('questions', []))} t={row.get('seconds', 0):.1f}s {row.get('error', '')[:150]}", flush=True)


def main():
    path = OUT / "quiz_rows.json"
    rows = json.load(open(path, encoding="utf8")) if path.exists() else []
    # повторюються лише збої API (квота, недоступність); невалідна відповідь моделі – це результат
    api_err = lambda r: any(c in r.get("error", "") for c in ("429", "503", "RESOURCE_EXHAUSTED", "UNAVAILABLE", "402", "404"))
    rows = [r for r in rows if not api_err(r)]
    done = {(r["model"], r["text"], r["level"], r["rep"]) for r in rows}
    jobs = [(tid, level, rep, " ".join(words[:max(15, round(len(words) * level))]))
            for tid, words in texts() for level in LEVELS for rep in range(REPEATS)]
    with ThreadPoolExecutor(len(GENERATORS)) as ex:
        list(ex.map(lambda m: run_model(m, jobs, rows, done, path), GENERATORS))

    with open(OUT / "quiz_questions.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["model", "text", "level", "rep", "question", "answers", "key", "judge", "quote_found", "оцінка (1 – коректне, 0 – ні)"])
        for r in rows:
            for q in r.get("questions", []):
                w.writerow([r["model"], r["text"], r["level"], r["rep"], q["question"],
                            " | ".join(("*" if a.get("correct") else "") + str(a.get("answer")) for a in q["answers"]),
                            q.get("key", ""), q.get("judge", ""), q["quote_found"], ""])


if __name__ == "__main__":
    main()
