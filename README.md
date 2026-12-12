# Intern Radar

A personal dashboard that collects CS internship openings straight from company job boards. Built for my own daily use.

## What it does
- Pulls jobs from Greenhouse, Lever and Ashby feeds, Workday career sites, and (via a headless browser) other career pages
- Keeps internship-type roles only, split into **India** and **International (remote only)**
- Shows deadlines, graduation-year eligibility ("not mentioned" if absent), and a **NEW** tag
- Watchlist companies appear in **bold** with a ★
- List and card views, filters, applied checkboxes (saved in the browser)
- ATS keyword scanner: paste a job description to see the keywords it contains

## Run locally
```
python -m venv venv
venv\Scripts\Activate.ps1        # Mac/Linux: source venv/bin/activate
pip install -r requirements.txt
playwright install chromium
uvicorn app:app
```
Open http://127.0.0.1:8000. The first scan takes a few minutes, and it repeats every 30 minutes.
Don't use `--reload` on Windows, because it breaks the browser scraping.

## Add or change companies
Edit `companies.json`. Supported types: `greenhouse`, `lever`, `ashby`, `workday`, `browser`.
Check http://127.0.0.1:8000/api/status to see which companies failed and how many jobs each returned.

## Notes
Deadlines and graduation years are parsed from posting text, so they can be missing or wrong. Career-page scrapers can break when a site changes.
