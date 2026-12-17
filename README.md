# Website backend

One program for many websites: accounts, history, favorites, ratings, reports. The CMS deploys it on Railway.

Start: `python main.py`. The CMS gives this start command to Railway.

Environment: `DATABASE_URL`, `SECRET_KEY`, `SERVICE_KEY` (the CMS writes them), `PORT` (Railway).

Tests (PowerShell, in this folder):
`..\CMS\.venv\Scripts\python -m pip install -r requirements.txt httpx` then `..\CMS\.venv\Scripts\python -m unittest`
