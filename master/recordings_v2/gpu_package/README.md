# Розпізнавання записів на GPU (Whisper усіх розмірів + Moonshine)

1. Зібрати дані (`mkdir data && cp -r ../wav ../texts data/` у цій папці) і скопіювати папку `gpu_package` на сервер.
2. Встановити залежності (Python 3.10+):
   ```
   python -m venv venv && source venv/bin/activate
   pip install torch --index-url https://download.pytorch.org/whl/cu124   # під версію CUDA сервера
   pip install -r requirements.txt
   ```
3. Запуск (усі моделі, усі режими, ~10–20 хв на RTX 3090 + завантаження ~7 ГБ моделей):
   ```
   python gpu_bench.py
   ```
   Корисні варіанти:
   - `python gpu_bench.py --limit 1 --models whisper-tiny` – швидка перевірка, що все працює;
   - `python gpu_bench.py --models whisper-small whisper-large-v3` – лише вибрані моделі;
   - `nohup python gpu_bench.py > log.txt 2>&1 &` – у фоні, щоб не залежати від SSH-сесії.
   Перерваний прогін можна запустити знову: готові пари (модель, режим) пропускаються.
4. Забрати назад файл `results_gpu.json` (метрики рахуються локально).

Якщо `moonshine-base-uk` не існує на Hugging Face, скрипт просто пропустить її з повідомленням.
