"""Доопрацювання results/quiz_rows.json:
1) відповіді, які парсер застосунку не розібрав через згадку тегу <json_format> у міркуваннях моделі,
   розбираються за останнім блоком <json_format> і оцінюються (позначка app_parser_failed);
2) повтор генерацій зі збоєм API 400 INVALID_ARGUMENT."""
import json
import re

import quiz_bench as qb

path = qb.OUT / "quiz_rows.json"
rows = json.load(open(path, encoding="utf8"))
out = []
for r in rows:
    err = r.get("error", "")
    if "400 INVALID_ARGUMENT" in err:
        r = qb.run_one(r["model"], r["text"], r["level"], r["rep"], r["read"])
        print("повтор:", r["model"], r["text"], r["level"], r.get("valid"), r.get("error", "")[:80])
    elif "JSONDecodeError" in err:
        raw = r["raw"]
        body = raw[raw.rindex("<json_format>") + len("<json_format>"):raw.rindex("</json_format>")]
        qs = json.loads(body.strip())
        r["questions"] = []
        for q in qs:
            ok = (isinstance(q, dict) and "question" in q and len(q.get("answers", [])) == 4
                  and sum(bool(a.get("correct")) for a in q["answers"]) == 1)
            item = {"question": q.get("question", ""), "quote": q.get("quote", ""), "answers": q.get("answers", []),
                    "structure_ok": ok, "quote_found": qb.quote_found(q.get("quote", ""), r["read"])}
            if ok:
                item.update(key="ABCD"[[bool(a.get("correct")) for a in q["answers"]].index(True)], judge=qb.judge(r["read"], q))
            r["questions"].append(item)
        r["valid"] = 1 <= len(qs) <= 3 and all(x["structure_ok"] for x in r["questions"])
        r["app_parser_failed"] = True
        r.pop("error")
        print("перерозбір:", r["model"], r["text"], r["level"], r["valid"], len(qs))
    out.append(r)
json.dump(out, open(path, "w", encoding="utf8"), ensure_ascii=False, indent=1)
