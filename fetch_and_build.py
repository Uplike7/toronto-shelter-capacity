#!/usr/bin/env python3
"""
Live pipeline — Toronto Shelter Capacity (public information service)
=====================================================================
Fetch : discovers the current CSV resources of the City of Toronto Open
        Data CKAN dataset "daily-shelter-overnight-service-occupancy-
        capacity" from the package metadata on EVERY run — yearly files
        (2024, 2025, ...) plus the rolling current-year datastore dump.
        Nothing about years is hardcoded, so the year rollover works.
Build : cleans the data (bed-based vs room-based capacity handled per
        row, exactly as the verified v1 analysis), computes
          * the deep 2024-2025 findings (asserted against the verified
            v1 headline: 98.68% overall occupancy), and
          * a "Latest 30 nights" + current-year section from the
            freshest data the City has published,
        renders charts, and writes a static site into site/:
          site/index.html, site/dashboard.html, site/charts/*.png,
          site/data_status.json
Run   : python3 fetch_and_build.py     (also run twice daily by
        .github/workflows/refresh.yml and deployed to GitHub Pages)

HONESTY RULE baked into every page: the City publishes DAILY overnight
records — this is not intraday real-time, and published occupancy is
NOT live bed availability. Every page shows the latest night present
in the data, when the page was refreshed (America/Toronto), and directs
anyone who needs a bed tonight to Central Intake / 211 / 311.
"""
import json
import re
import sys
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

BASE = Path(__file__).parent
SITE = BASE / "site"
DATA = BASE / "data"
CKAN_PACKAGE = ("https://ckan0.cf.opendata.inter.prod-toronto.ca/api/3/action/"
                "package_show?id=daily-shelter-overnight-service-occupancy-capacity")
ET = ZoneInfo("America/Toronto")
MIN_YEAR = 2024  # deep-dive window starts 2024; older files are ignored
VERIFIED_DEEP_OVERALL = 98.68  # v1 verified headline — build fails if the
                               # recomputation drifts (protects the findings)


# ------------------------------------------------------------------ FETCH
def discover_resources():
    """Return {label: dump_url} for every usable yearly/rolling CSV."""
    with urllib.request.urlopen(CKAN_PACKAGE, timeout=60) as r:
        pkg = json.load(r)["result"]
    chosen = {}
    for res in pkg["resources"]:
        if (res.get("format") or "").upper() != "CSV":
            continue
        if not res.get("datastore_active"):
            continue
        url = res.get("url") or ""
        if "/datastore/dump/" not in url:
            continue
        name = (res.get("name") or "").strip()
        m = re.search(r"-(20\d{2})$", name)
        if m:
            if int(m.group(1)) >= MIN_YEAR:
                chosen[f"shelter_{m.group(1)}"] = url
        elif name.lower() == "daily shelter overnight occupancy":
            # Rolling datastore dump = current year, not yet split into a
            # yearly file. Its true year is read from the data itself.
            chosen["shelter_current"] = url
    if not chosen:
        raise RuntimeError("CKAN discovery found no usable CSV resources")
    return chosen


def fetch(resources):
    DATA.mkdir(exist_ok=True)
    frames = []
    for label, url in sorted(resources.items()):
        path = DATA / f"{label}.csv"
        print(f"FETCH {label}: {url}")
        with urllib.request.urlopen(url, timeout=300) as r, open(path, "wb") as f:
            f.write(r.read())
        df = pd.read_csv(path, low_memory=False)
        df["source_file"] = path.name
        print(f"  -> {len(df):,} rows")
        frames.append(df)
    return pd.concat(frames, ignore_index=True)


# -------------------------------------------------------------- TRANSFORM
def transform(raw):
    df = raw.copy()
    df["occupancy_date"] = pd.to_datetime(df["OCCUPANCY_DATE"], errors="coerce")
    df = df.dropna(subset=["occupancy_date"])
    df["occupancy_date"] = df["occupancy_date"].dt.date.astype(str)

    bed = df["CAPACITY_TYPE"] == "Bed Based Capacity"
    df["capacity_units"] = df["CAPACITY_ACTUAL_BED"].where(bed, df["CAPACITY_ACTUAL_ROOM"])
    df["occupied_units"] = df["OCCUPIED_BEDS"].where(bed, df["OCCUPIED_ROOMS"])
    df["occupancy_rate"] = df["OCCUPANCY_RATE_BEDS"].where(bed, df["OCCUPANCY_RATE_ROOMS"])
    for c in ["capacity_units", "occupied_units", "occupancy_rate", "SERVICE_USER_COUNT"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df[df["capacity_units"].notna() & (df["capacity_units"] > 0)].copy()
    m = df["occupancy_rate"].isna()
    df.loc[m, "occupancy_rate"] = (100.0 * df.loc[m, "occupied_units"]
                                   / df.loc[m, "capacity_units"])
    df = df.dropna(subset=["occupancy_rate", "occupied_units"])

    out = pd.DataFrame({
        "occupancy_date": df["occupancy_date"],
        "organization_name": df["ORGANIZATION_NAME"],
        "location_name": df["LOCATION_NAME"],
        "program_name": df["PROGRAM_NAME"],
        "sector": df["SECTOR"],
        "capacity_type": df["CAPACITY_TYPE"],
        "capacity_units": df["capacity_units"],
        "occupied_units": df["occupied_units"],
        "occupancy_rate": df["occupancy_rate"],
    })
    # Rollover safety: if a yearly file and the rolling dump ever overlap,
    # the same program-night must be counted once.
    before = len(out)
    out = out.drop_duplicates(subset=["occupancy_date", "program_name",
                                      "location_name"], keep="first")
    if before != len(out):
        print(f"TRANSFORM dedupe dropped {before - len(out):,} overlapping rows")
    d = pd.to_datetime(out["occupancy_date"])
    out["year"] = d.dt.year
    out["month"] = out["occupancy_date"].str[:7]
    out["is_crunch"] = (out["occupancy_rate"] >= 99).astype(int)
    out["is_full"] = (out["occupancy_rate"] >= 100).astype(int)
    print(f"TRANSFORM clean rows: {len(out):,} | {out['occupancy_date'].min()}"
          f" .. {out['occupancy_date'].max()}")
    return out


# ----------------------------------------------------------------- STATS
def weighted_occ(df):
    return round(100.0 * df["occupied_units"].sum() / df["capacity_units"].sum(), 2)


def nightly(df):
    g = df.groupby("occupancy_date").agg(occupied=("occupied_units", "sum"),
                                          capacity=("capacity_units", "sum"))
    g["occ"] = 100.0 * g["occupied"] / g["capacity"]
    return g


def deep_stats(df):
    """The verified 2024-2025 deep dive (subset, never the live tail)."""
    deep = df[df["year"].isin([2024, 2025])]
    n = nightly(deep)
    bed = deep[deep["capacity_type"] == "Bed Based Capacity"]
    room = deep[deep["capacity_type"] != "Bed Based Capacity"]
    sector = (deep.groupby("sector")
              .apply(weighted_occ)
              .sort_values(ascending=False))
    prog = deep.groupby(["program_name", "sector"]).agg(
        nights=("occupancy_date", "nunique"), avg=("occupancy_rate", "mean"))
    total_nights = deep["occupancy_date"].nunique()
    always_full = prog[(prog["nights"] == total_nights) & (prog["avg"] >= 99.995)]
    s = {
        "rows": int(len(deep)), "nights": int(total_nights),
        "programs": int(deep["program_name"].nunique()),
        "overall": weighted_occ(deep),
        "bed": weighted_occ(bed), "room": weighted_occ(room),
        "by_year": {str(y): weighted_occ(deep[deep["year"] == y])
                    for y in (2024, 2025)},
        "crunch_n": int(deep["is_crunch"].sum()),
        "crunch_pct": round(100.0 * deep["is_crunch"].mean(), 2),
        "full_pct": round(100.0 * deep["is_full"].mean(), 2),
        "nights_95": int((n["occ"] >= 95).sum()),
        "nights_99": int((n["occ"] >= 99).sum()),
        "tightest_date": str(n["occ"].idxmax()),
        "tightest_pct": round(float(n["occ"].max()), 2),
        "sector": {k: float(v) for k, v in sector.items()},
        "always_full": [f"{p} ({sec})" for p, sec in always_full.index],
        "monthly": monthly_table(deep),
    }
    assert abs(s["overall"] - VERIFIED_DEEP_OVERALL) < 0.05, (
        f"deep overall recomputed as {s['overall']} != verified "
        f"{VERIFIED_DEEP_OVERALL} — refusing to publish drifted findings")
    return s


def monthly_table(df):
    g = df.groupby("month").agg(occupied=("occupied_units", "sum"),
                                 capacity=("capacity_units", "sum"),
                                 pn=("occupancy_rate", "size"),
                                 crunch=("is_crunch", "mean"))
    return [{"month": m, "occ": round(100.0 * r.occupied / r.capacity, 2),
             "program_nights": int(r.pn), "crunch_pct": round(100.0 * r.crunch, 1)}
            for m, r in g.iterrows()]


def latest_stats(df):
    latest_date = df["occupancy_date"].max()
    dates = sorted(df["occupancy_date"].unique())
    last30_dates = dates[-30:]
    win = df[df["occupancy_date"].isin(last30_dates)]
    n = nightly(win)
    sector = (win.groupby("sector")
              .apply(weighted_occ)
              .sort_values(ascending=False))
    prog = (win.groupby(["program_name", "sector"])
            .agg(nights=("occupancy_date", "nunique"),
                 avg=("occupancy_rate", "mean"),
                 crunch=("is_crunch", "mean"))
            .query("nights >= 20").sort_values("avg", ascending=False).head(10))
    cur_year = int(latest_date[:4])
    daily = [{"date": d, "occ": round(float(r.occ), 2)}
             for d, r in nightly(win).iterrows()]
    return {
        "latest_date": latest_date,
        "window_start": last30_dates[0], "window_end": last30_dates[-1],
        "overall": weighted_occ(win),
        "crunch_pct": round(100.0 * win["is_crunch"].mean(), 1),
        "nights_99": int((n["occ"] >= 99).sum()), "nights": int(len(n)),
        "sector": {k: float(v) for k, v in sector.items()},
        "top_programs": [{"program": p, "sector": sec,
                          "avg": round(float(r.avg), 1),
                          "crunch_pct": round(100.0 * float(r.crunch), 0)}
                         for (p, sec), r in prog.iterrows()],
        "daily": daily,
        "current_year": cur_year,
        "current_year_monthly": monthly_table(df[df["year"] == cur_year]),
        "current_year_overall": weighted_occ(df[df["year"] == cur_year]),
    }


# ---------------------------------------------------------------- CHARTS
def charts(df, deep, latest):
    cdir = SITE / "charts"
    cdir.mkdir(parents=True, exist_ok=True)
    # monthly trend, all years on file
    mt = pd.DataFrame(monthly_table(df))
    plt.figure(figsize=(10, 3.6))
    plt.plot(mt["month"], mt["occ"], marker="o", ms=3, color="#0d5c56")
    plt.axhline(99, color="#a52a21", ls="--", lw=1)
    plt.ylabel("Occupancy %"); plt.title("Monthly shelter occupancy — all years on file")
    plt.xticks(range(0, len(mt), 3), mt["month"][::3], rotation=45, ha="left", fontsize=8)
    plt.tight_layout(); plt.savefig(cdir / "monthly_trend_all.png", dpi=110); plt.close()
    # deep sector chart (2024-2025)
    sec = pd.Series(deep["sector"])
    plt.figure(figsize=(8, 3.6))
    sec.iloc[::-1].plot.barh(color="#0d5c56")
    plt.xlabel("Occupancy % (2024–2025)"); plt.xlim(90, 100.5)
    plt.title("Occupancy by sector, 2024–2025"); plt.tight_layout()
    plt.savefig(cdir / "occupancy_by_sector.png", dpi=110); plt.close()
    # latest 30 nights daily trend
    daily = pd.DataFrame(latest["daily"])
    plt.figure(figsize=(10, 3.4))
    plt.plot(daily["date"], daily["occ"], marker="o", ms=3, color="#0d5c56")
    plt.axhline(99, color="#a52a21", ls="--", lw=1, label="99% — effectively full")
    plt.ylabel("System occupancy %"); plt.legend(fontsize=8)
    plt.title(f"Latest 30 nights in the published data ({latest['window_start']} to {latest['window_end']})")
    plt.xticks(range(0, len(daily), 5), daily["date"][::5], rotation=45, ha="left", fontsize=8)
    plt.tight_layout(); plt.savefig(cdir / "latest_30_nights.png", dpi=110); plt.close()
    print("CHARTS written:", sorted(p.name for p in cdir.glob('*.png')))


# ------------------------------------------------------------------ HTML
def help_box(latest_date, refreshed, lag_days):
    return f"""
  <div class="help" role="region" aria-label="Get help tonight">
    <h2>If you need a bed tonight — start here</h2>
    <p class="warning"><strong>Please read this first:</strong> this page is built automatically
    from the City of Toronto&rsquo;s published daily shelter records and refreshed twice a day.
    The most recent night in the published data is <strong>{latest_date}</strong>
    ({lag_days} day(s) before this page was refreshed — the City publishes each night after it
    happens). These numbers describe patterns; they do <strong>not</strong> show which shelters
    have space tonight. For tonight&rsquo;s availability, use the live services below — free,
    and answered by people, 24 hours a day.</p>
    <div class="help-grid">
      <div class="help-card">
        <p class="label">Toronto Central Intake — shelter referrals, 24/7</p>
        <p class="number"><a href="tel:+14163384766">416-338-4766</a></p>
        <p>Toll-free: <a href="tel:+18773383398">1-877-338-3398</a>. The City of Toronto&rsquo;s 24/7 phone service for referrals to emergency shelter and other overnight accommodation, and information about homelessness services.</p>
      </div>
      <div class="help-card">
        <p class="label">In Toronto — one number for city help</p>
        <p class="number"><a href="tel:311">311</a></p>
        <p>Call 311 in Toronto to reach Central Intake, or to request <strong>Streets to Homes</strong> street outreach for yourself or someone sleeping outdoors — outreach teams are available 24 hours a day, year-round.</p>
      </div>
      <div class="help-card">
        <p class="label">Anywhere in Ontario — community &amp; social services</p>
        <p class="number"><a href="tel:211">211</a></p>
        <p>Call or text <strong>211</strong>, or search <a href="https://211ontario.ca">211ontario.ca</a>. Free, confidential, 24/7 information and referral to community, social, health and government services across Ontario, in 150+ languages.</p>
      </div>
    </div>
    <p class="small" style="margin-top:16px">If someone is in immediate danger or unresponsive, call <strong>911</strong>.</p>
  </div>"""


def page_shell(css, title, body):
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<meta name="description" content="Toronto shelter capacity from City of Toronto open data — refreshed automatically twice daily. Latest published night, sector pressure, and where to get help tonight.">
<style>{css}</style>
</head>
<body>
{body}
</body>
</html>
"""


def build_site(df, deep, latest, refreshed_dt):
    css = (BASE / "templates" / "style.css").read_text()
    refreshed = refreshed_dt.strftime("%B %d, %Y at %I:%M %p %Z")
    today_et = refreshed_dt.date()
    lag = (today_et - datetime.strptime(latest["latest_date"], "%Y-%m-%d").date()).days
    sector_rows = "\n".join(
        f'<tr><td>{s}</td><td class="rate">{v:.2f}%</td></tr>'
        for s, v in latest["sector"].items())
    deep_sector_rows = "\n".join(
        f'<tr><td>{s}</td><td class="rate">{v:.2f}%</td></tr>'
        for s, v in deep["sector"].items())
    top_rows = "\n".join(
        f'<tr><td>{p["program"]}</td><td>{p["sector"]}</td>'
        f'<td class="rate">{p["avg"]:.1f}%</td><td>{p["crunch_pct"]:.0f}%</td></tr>'
        for p in latest["top_programs"])
    always = "\n".join(f"<li><strong>{a}</strong></li>" for a in deep["always_full"])

    body = f"""
<header><div class="wrap">
  <nav class="topnav" aria-label="Main navigation">
    <a href="index.html" class="nav-current" aria-current="page">Home</a>
    <a href="dashboard.html" class="nav-dash">Dashboard</a>
  </nav>
  <p class="kicker">A live public information service &middot; Toronto, Ontario</p>
  <h1>Toronto Shelter Capacity — What the Data Says, and How to Help</h1>
  <p class="lede">Built automatically from the City of Toronto&rsquo;s daily shelter records and
  refreshed twice a day. Toronto&rsquo;s shelter system ran at <strong>{deep['overall']:.2f}% of
  capacity</strong> across 2024–2025 — and the latest published data, below, shows whether that
  has changed.</p>
  <p class="lede" style="margin-top:12px"><strong>Latest night in this data:
  {latest['latest_date']}</strong> &middot; Data refreshed: {refreshed} &middot;
  The City publishes each night after it happens, so the newest night here is {lag} day(s) old —
  this is the freshest data that exists, not a live vacancy board.</p>
  <p class="cta-row"><a class="cta-btn" href="dashboard.html">Open the Interactive Dashboard &rarr;</a></p>
</div></header>
<main class="wrap">
{help_box(latest['latest_date'], refreshed, lag)}

  <section aria-labelledby="latest-heading">
    <h2 id="latest-heading">The latest picture — most recent 30 published nights
    ({latest['window_start']} to {latest['window_end']})</h2>
    <div class="stats">
      <div class="stat"><span class="big">{latest['overall']:.2f}%</span>
      <p>System-wide occupancy across the latest 30 published nights.</p></div>
      <div class="stat"><span class="big">{latest['crunch_pct']:.0f}%</span>
      <p>Of program-nights in that window were at 99% occupancy or higher.</p></div>
      <div class="stat"><span class="big">{latest['nights_99']} of {latest['nights']}</span>
      <p>Nights where the whole system together reached at least 99% of capacity.</p></div>
    </div>
    <figure>
      <img src="charts/latest_30_nights.png" alt="Line chart of system-wide shelter occupancy for the latest 30 published nights">
      <figcaption>System-wide occupancy, night by night, for the most recent 30 nights the City has published.</figcaption>
    </figure>
    <h3>Latest 30 nights — pressure by sector</h3>
    <table><thead><tr><th>Sector</th><th>Occupancy, latest 30 nights</th></tr></thead>
    <tbody>{sector_rows}</tbody></table>
    <h3>Highest-pressure programs, latest 30 nights</h3>
    <table><thead><tr><th>Program</th><th>Sector</th><th>Average occupancy</th><th>Nights at 99%+</th></tr></thead>
    <tbody>{top_rows}</tbody></table>
    <p>{latest['current_year']} so far: the system has run at
    <strong>{latest['current_year_overall']:.2f}%</strong> of capacity. The full month-by-month
    table and the interactive views are on the <a href="dashboard.html">dashboard</a>.</p>
  </section>

  <section aria-labelledby="data-heading">
    <h2 id="data-heading">The deep picture — 2024–2025, verified analysis</h2>
    <p>This analysis covers <strong>{deep['rows']:,}</strong> program-nights from
    <strong>January 1, 2024 to December 31, 2025 ({deep['nights']} nights)</strong>, across
    {deep['programs']} programs. A &ldquo;program-night&rdquo; is one program on one night.</p>
    <div class="stats">
      <div class="stat"><span class="big">{deep['overall']:.2f}%</span>
      <p>Overall occupancy across two years — beds {deep['bed']:.2f}%, rooms {deep['room']:.2f}%.
      The system does not have occasional bad nights; it is effectively full as a permanent condition.</p></div>
      <div class="stat"><span class="big">{deep['nights_95']} of {deep['nights']}</span>
      <p>Nights where system-wide occupancy was at least 95%. It reached at least 99% on
      {deep['nights_99']} of those nights. The tightest night was {deep['tightest_date']},
      at {deep['tightest_pct']:.2f}%.</p></div>
      <div class="stat"><span class="big">{deep['crunch_pct']:.2f}%</span>
      <p>Of all program-nights were at 99% occupancy or higher — and {deep['full_pct']:.2f}%
      were at exactly 100%, completely full.</p></div>
    </div>
    <h3>Pressure by sector, 2024–2025</h3>
    <table><thead><tr><th>Sector</th><th>Occupancy, 2024–2025</th></tr></thead>
    <tbody>{deep_sector_rows}</tbody></table>
    <figure>
      <img src="charts/occupancy_by_sector.png" alt="Bar chart of shelter occupancy by sector, 2024–2025">
      <figcaption>Occupancy by sector, 2024–2025. Every sector runs near-full.</figcaption>
    </figure>
    <h3>Some doors are never open</h3>
    <p>These programs averaged 100.00% occupancy across all {deep['nights']} nights of 2024–2025:</p>
    <ul>{always}</ul>
    <figure>
      <img src="charts/monthly_trend_all.png" alt="Line chart of monthly shelter occupancy from January 2024 to the latest published month">
      <figcaption>Monthly occupancy from January 2024 to the latest published month. Pressure eased
      from {deep['by_year']['2024']:.2f}% in 2024 to {deep['by_year']['2025']:.2f}% in 2025 — the
      current-year section above shows where it stands now.</figcaption>
    </figure>
    <p><strong>Half the system&rsquo;s programs are effectively always full</strong> (extended
    analysis): 92 of 186 programs with at least 30 recorded nights hit 99%+ on at least 90% of
    their nights, and a model trained on 2024 predicted 2025 crunch nights with 91.94% accuracy —
    because full programs stay full. Full method and findings are in the project repository.</p>
  </section>

  <section aria-labelledby="limits-heading"><div class="limits">
    <h2 id="limits-heading">Limitations — read before using these numbers</h2>
    <ul>
      <li><strong>Occupancy is not unmet demand.</strong> These figures measure how full existing beds and rooms are. People who were turned away, or who never tried to get in, are not counted — real need is greater than these numbers show.</li>
      <li><strong>This is published history, not a live vacancy board.</strong> The City publishes daily overnight records after each night; the newest night on this page is {latest['latest_date']}. It cannot tell you whether any program has space tonight — call Central Intake (416-338-4766) for that.</li>
      <li><strong>Beds and rooms are different units.</strong> Most sectors are counted in beds; Families are counted mainly in rooms, and one room can house a whole family. Bed-only and room-only rates are reported alongside the combined rate so the mix is transparent.</li>
      <li><strong>Published rates are whole percentages,</strong> so many program-nights sit at exactly 99% or 100%, and a small number are published slightly above 100% (kept as published).</li>
      <li><strong>The program roster changes over time</strong> — programs open, close, and split — so part of any year-to-year change may reflect capacity and roster changes, not only demand.</li>
    </ul>
  </div></section>

  <section aria-labelledby="about-heading">
    <h2 id="about-heading">About this live service</h2>
    <p>This page is generated automatically from City of Toronto Open Data —
    <em>Daily Shelter &amp; Overnight Service Occupancy &amp; Capacity</em>
    (<a href="https://open.toronto.ca/dataset/daily-shelter-overnight-service-occupancy-capacity/">dataset page</a>) —
    by an open-source pipeline that re-fetches the newest published data and rebuilds this page
    <strong>twice every day</strong>. Latest night in this data: <strong>{latest['latest_date']}</strong>.
    Data refreshed: <strong>{refreshed}</strong>. Built by <strong>Jhase Campbell</strong>, a Toronto
    data analyst (NPower Canada AI + Data Analytics / IBM Data Analyst Professional Certificate) who
    previously worked frontline in Toronto-area shelters and support services. Independent analysis of
    public data; not published by, or affiliated with, the City of Toronto or any shelter operator.</p>
  </section>
</main>
<footer><div class="wrap">
  <p><strong>Help contacts verified November 30, 2026</strong> from official sources: Central Intake numbers (416-338-4766, toll-free 1-877-338-3398, and 311), its 24/7 operation, and Streets to Homes access via 311 — City of Toronto, toronto.ca. 211 service (dial 211, 211ontario.ca, free and confidential, 24/7) — 211 Ontario. If a number here ever fails, go to toronto.ca or 211ontario.ca for the current listing.</p>
  <p>Deep findings (2024–2025) are drawn from the project&rsquo;s verified findings brief, computed from the dataset named above. The latest-30-nights section is recomputed from the freshest published data on every refresh.</p>
</div></footer>
"""
    (SITE / "index.html").write_text(page_shell(
        css, "Toronto Shelter Capacity — Live Data, What It Shows, and How to Help", body))

    # ---- dashboard.html: tables + all charts, standalone
    monthly_rows = "\n".join(
        f'<tr><td>{r["month"]}</td><td class="rate">{r["occ"]:.2f}%</td>'
        f'<td>{r["program_nights"]:,}</td><td>{r["crunch_pct"]:.1f}%</td></tr>'
        for r in monthly_table(df))
    cy_rows = "\n".join(
        f'<tr><td>{r["month"]}</td><td class="rate">{r["occ"]:.2f}%</td>'
        f'<td>{r["program_nights"]:,}</td><td>{r["crunch_pct"]:.1f}%</td></tr>'
        for r in latest["current_year_monthly"])
    dbody = f"""
<header><div class="wrap">
  <p class="kicker">Dashboard &middot; Toronto Shelter Capacity</p>
  <h1>Shelter capacity dashboard</h1>
  <p class="lede"><strong>Latest night in this data: {latest['latest_date']}</strong> &middot;
  Data refreshed: {refreshed} &middot; <a href="index.html" style="color:#e8a33d">Back to the main page &amp; help numbers</a></p>
</div></header>
<main class="wrap">
  <section>
    <h2>Monthly occupancy — every month on file</h2>
    <figure><img src="charts/monthly_trend_all.png" alt="Monthly occupancy trend chart"></figure>
    <table><thead><tr><th>Month</th><th>Occupancy</th><th>Program-nights</th><th>At 99%+</th></tr></thead>
    <tbody>{monthly_rows}</tbody></table>
  </section>
  <section>
    <h2>{latest['current_year']} month by month</h2>
    <table><thead><tr><th>Month</th><th>Occupancy</th><th>Program-nights</th><th>At 99%+</th></tr></thead>
    <tbody>{cy_rows}</tbody></table>
  </section>
  <section>
    <h2>Latest 30 published nights</h2>
    <figure><img src="charts/latest_30_nights.png" alt="Daily occupancy for the latest 30 published nights"></figure>
    <h3>By sector</h3>
    <table><thead><tr><th>Sector</th><th>Occupancy</th></tr></thead><tbody>{sector_rows}</tbody></table>
    <h3>Highest-pressure programs</h3>
    <table><thead><tr><th>Program</th><th>Sector</th><th>Average occupancy</th><th>Nights at 99%+</th></tr></thead>
    <tbody>{top_rows}</tbody></table>
  </section>
  <section>
    <h2>2024–2025 deep dive — by sector</h2>
    <figure><img src="charts/occupancy_by_sector.png" alt="Occupancy by sector 2024-2025"></figure>
    <table><thead><tr><th>Sector</th><th>Occupancy</th></tr></thead><tbody>{deep_sector_rows}</tbody></table>
  </section>
  <section><div class="limits">
    <h2>Before you quote a number</h2>
    <ul>
      <li>Published occupancy is <strong>not</strong> live bed availability and <strong>not</strong> unmet demand — people turned away are not in this data. For a bed tonight: Central Intake <strong>416-338-4766</strong> / <strong>1-877-338-3398</strong>, or 211 / 311.</li>
      <li>Newest night in this data: <strong>{latest['latest_date']}</strong> ({lag} day(s) old at refresh). The City publishes daily records after each night — that lag is the dataset&rsquo;s, not this page&rsquo;s.</li>
    </ul>
  </div></section>
</main>
<footer><div class="wrap"><p>Source: City of Toronto Open Data — Daily Shelter &amp; Overnight Service Occupancy &amp; Capacity. Refreshed automatically twice daily. Independent analysis; not affiliated with the City of Toronto.</p></div></footer>
"""
    (SITE / "dashboard.html").write_text(page_shell(
        css, "Dashboard — Toronto Shelter Capacity (Live Data)", dbody))

    status = {
        "latest_night_in_data": latest["latest_date"],
        "data_refreshed_et": refreshed_dt.isoformat(),
        "lag_days": lag,
        "rows_total": int(len(df)),
        "deep_2024_2025_overall_pct": deep["overall"],
        "latest_30_overall_pct": latest["overall"],
        "current_year": latest["current_year"],
        "current_year_overall_pct": latest["current_year_overall"],
    }
    (SITE / "data_status.json").write_text(json.dumps(status, indent=2))
    print("SITE built:", json.dumps(status))


def main():
    resources = discover_resources()
    print("DISCOVERED:", json.dumps(resources, indent=1))
    raw = fetch(resources)
    df = transform(raw)
    deep = deep_stats(df)
    latest = latest_stats(df)
    charts(df, deep, latest)
    build_site(df, deep, latest, datetime.now(ET))
    print("DONE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
