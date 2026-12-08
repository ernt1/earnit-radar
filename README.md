# Earnit Radar

Finds Shorts-first YouTube channels doing 1M+ and 10M+ views in the last 48 hours.

- `collector.py` runs every 3 hours on GitHub Actions. It finds viral Shorts, tracks their channels, and writes `docs/data.json`.
- `docs/index.html` is the website, served free by GitHub Pages.
- "EST" 48h views = views on Shorts posted in the last 48h. They switch to "LIVE" (the exact channel gain) once a channel has been tracked for 48h.

Setup: see the steps in the chat, or below.

1. Get a YouTube Data API v3 key from Google Cloud Console.
2. Create a public GitHub repo, then upload `collector.py`, `README.md` and the `docs` folder.
3. Add file → Create new file → name it `.github/workflows/collect.yml` → paste the contents of that file → Commit.
4. Settings → Secrets and variables → Actions → New repository secret: name `YT_API_KEY`, value = your key.
5. Settings → Actions → General → Workflow permissions → "Read and write" → Save.
6. Settings → Pages → Deploy from a branch → `main` / `/docs` → Save.
7. Actions → Collect → Run workflow. When it goes green (2–5 min), open your Pages URL.

Optional: add `docs/logo.png` for your logo. Without it, the site shows a text wordmark.

Tuning knobs are at the top of `collector.py`.
