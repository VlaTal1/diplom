"""
Готує підмножину Mozilla Common Voice (uk, dev split, дзеркало fsicoli/common_voice_21_0)
для forced alignment через MFA: витягує обрані .mp3 з архіву, конвертує в
16кГц mono WAV (ffmpeg), і зберігає нормалізований текст поруч — саме той
формат, який очікує `mfa align` (пари <name>.wav + <name>.txt в одній
директорії).

Відбір: до MAX_PER_SPEAKER речень на диктора (для розмаїття голосів), поки
не набереться TARGET_SENTENCES.

Запуск: .venv-vosk/bin/python3 prepare_cv_corpus.py
"""

import csv
import subprocess
import tarfile
from collections import defaultdict
from pathlib import Path

from huggingface_hub import hf_hub_download

from vosk_benchmark import normalize

csv.field_size_limit(10**7)

REPO = "fsicoli/common_voice_21_0"
SPLIT = "dev"
TARGET_SENTENCES = 400
MAX_PER_SPEAKER = 4
OUT_DIR = Path("cv_corpus")


def main():
    tsv_path = hf_hub_download(REPO, f"transcript/uk/{SPLIT}.tsv", repo_type="dataset")
    tar_path = hf_hub_download(REPO, f"audio/uk/{SPLIT}/uk_{SPLIT}_0.tar", repo_type="dataset")

    rows = list(csv.DictReader(open(tsv_path, encoding="utf-8"), delimiter="\t"))

    selected = []
    per_speaker = defaultdict(int)
    for row in rows:
        if len(selected) >= TARGET_SENTENCES:
            break
        if per_speaker[row["client_id"]] >= MAX_PER_SPEAKER:
            continue
        text = normalize(row["sentence"])
        if len(text.split()) < 3:
            continue  # надто коротке речення, мало користі для forced alignment
        per_speaker[row["client_id"]] += 1
        selected.append(row)

    print(f"Обрано {len(selected)} речень від {len(per_speaker)} дикторів")

    OUT_DIR.mkdir(exist_ok=True)
    tar = tarfile.open(tar_path)
    members_by_name = {Path(m.name).name: m for m in tar.getmembers()}

    ok = 0
    for row in selected:
        mp3_name = row["path"]
        base = Path(mp3_name).stem
        wav_path = OUT_DIR / f"{base}.wav"
        txt_path = OUT_DIR / f"{base}.txt"
        if wav_path.exists() and txt_path.exists():
            ok += 1
            continue

        member = members_by_name.get(mp3_name)
        if member is None:
            continue
        mp3_bytes = tar.extractfile(member).read()
        tmp_mp3 = OUT_DIR / f"{base}.mp3"
        tmp_mp3.write_bytes(mp3_bytes)

        result = subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(tmp_mp3), "-ar", "16000", "-ac", "1", str(wav_path)],
            capture_output=True,
        )
        tmp_mp3.unlink()
        if result.returncode != 0 or not wav_path.exists():
            continue

        txt_path.write_text(normalize(row["sentence"]), encoding="utf-8")
        ok += 1

    print(f"Готово: {ok} пар wav+txt у {OUT_DIR}/")


if __name__ == "__main__":
    main()
