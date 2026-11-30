# Toronto Shelter Capacity — a live public information service

**Live site:** https://uplike7.github.io/toronto-shelter-capacity/

A public page that answers, from the City of Toronto's own published
records: *how full is Toronto's shelter and overnight services system —
overall, by sector, by program, and right now (the latest night the City
has published)?* — and, first and most prominently, **where to get a bed
tonight** (Central Intake 416-338-4766 / 1-877-338-3398, 211, 311).

Built by Jhase Campbell (Toronto data analyst — NPower Canada AI + Data
Analytics / IBM Data Analyst Professional Certificate; previously
frontline in Toronto-area shelters and support services) as an
independent analysis of public data. Not published by, or affiliated
with, the City of Toronto or any shelter operator.

## How the "live" part works — honestly

- The City of Toronto publishes this dataset as **daily overnight
  records**. It is not intraday real-time, and published occupancy is
  **not live bed availability**. Every page states this, shows the
  newest night present in the data, and points anyone who needs a bed
  tonight to Central Intake / 211 / 311.
- A GitHub Actions workflow (`.github/workflows/refresh.yml`) runs
  **twice daily — 11:00 UTC (06:00 EST / 07:00 EDT) and 17:00 UTC
  (12:00 EST / 13:00 EDT)** — plus on demand (`workflow_dispatch`).
  Each run:
  1. Discovers the dataset's current CSV resources from the CKAN
     package metadata — yearly files plus the rolling current-year
     dump, found dynamically, never hardcoded, so the year rollover
     (e.g. the first 2027 file) is picked up automatically.
  2. Downloads the newest data, cleans it (bed-based vs room-based
     capacity handled per row; Families are counted in rooms), and
     recomputes both the verified 2024–2025 deep findings and a
     "Latest 30 nights" + current-year section from the freshest data.
  3. Regenerates `site/` (index page, dashboard, charts,
     `data_status.json`), commits it back **only if it changed**
     (commit message carries the latest data date), and deploys to
     GitHub Pages.
- Every generated page displays **"Latest night in this data: \<date\>"**
  and **"Data refreshed: \<timestamp, Toronto time\>"**, including the
  dataset's own publication lag in days.

## Headline findings (2024–2025 deep dive, recomputed on every run)

- Overall occupancy **98.68%** across 100,337 program-nights (731
  nights); at least 95% on every night, at least 99% on 318 nights.
- **79.26%** of program-nights were at 99% occupancy or higher;
  **78.51%** were at exactly 100%.
- Sector pressure: Women 99.35%, Families 99.22%, Men 98.76%,
  Mixed Adult 98.67%, Youth 96.93%.
- The build asserts the recomputed 2024–2025 headline against the
  verified 98.68% figure and fails rather than publish drifted numbers.

## Run it yourself

```bash
pip install -r requirements.txt
python fetch_and_build.py   # writes site/
```

## Files

| Path | What it is |
|---|---|
| `fetch_and_build.py` | The whole pipeline: CKAN discovery → fetch → clean → stats → charts → static site |
| `templates/style.css` | Page styling shared by the generated pages |
| `site/` | Generated output served by GitHub Pages (do not hand-edit; it is rebuilt on every run) |
| `.github/workflows/refresh.yml` | Twice-daily refresh, commit-if-changed, Pages deploy |

## Data source & limitations

City of Toronto Open Data — *Daily Shelter & Overnight Service
Occupancy & Capacity*
(https://open.toronto.ca/dataset/daily-shelter-overnight-service-occupancy-capacity/),
via the CKAN API. Occupancy measures use of existing beds/rooms, **not**
unmet demand: people turned away are not in this data, so real need is
greater than these figures show. Published rates are whole percentages;
beds and rooms are different units and are also reported separately on
the site.
