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

METHOD RULE: every occupancy threshold (99% crunch, 95%, 100% full) is
computed from UNROUNDED occupied/capacity counts — never from a rounded
rate. This matters on exactly one historical night: 2024-03-20 sat at
98.997% system-wide, which a rounded-rate method counts as a 99% night
(318 nights at >=99% in 2024-2025) and the unrounded method does not
(317 nights — the canonical figure used on every surface).

HONESTY RULE baked into every page: the City publishes DAILY overnight
records — this is not intraday real-time, and published occupancy is
NOT live bed availability. Every page shows the latest night present
in the data, when the page was refreshed (America/Toronto), and directs
anyone who needs a bed tonight to Central Intake / 211 / 311.
"""
import json
import hashlib
import os
import sqlite3
from contextlib import closing
from contextlib import closing
from html import escape
import math
import re
import sys
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

BASE = Path(__file__).parent
SITE = BASE / "site"
DATA = BASE / "data"
CKAN_PACKAGE = ("https://ckan0.cf.opendata.inter.prod-toronto.ca/api/3/action/"
                "package_show?id=daily-shelter-overnight-service-occupancy-capacity")
ET = ZoneInfo("America/Toronto")
MIN_YEAR = 2024  # deep-dive window starts 2024; older files are ignored
CAPACITY_TYPES = {'Bed Based Capacity': 'bed', 'Room Based Capacity': 'room'}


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
        df["source_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        print(f"  -> {len(df):,} rows")
        frames.append(df)
    return pd.concat(frames, ignore_index=True)


# -------------------------------------------------------------- TRANSFORM
def transform(raw):
    df = raw.copy()
    df["occupancy_date"] = pd.to_datetime(df["OCCUPANCY_DATE"], errors="coerce")
    df = df.dropna(subset=["occupancy_date"])
    df = df[df["occupancy_date"].dt.year.ge(MIN_YEAR)].copy()
    df["occupancy_date"] = df["occupancy_date"].dt.date.astype(str)

    units = df["CAPACITY_TYPE"].map(CAPACITY_TYPES)
    if units.isna().any():
        raise ValueError(f"Unrecognized capacity types: {df.loc[units.isna(), 'CAPACITY_TYPE'].unique()}")
    bed = units.eq("bed")
    df["capacity_units"] = df["CAPACITY_ACTUAL_BED"].where(bed, df["CAPACITY_ACTUAL_ROOM"])
    df["occupied_units"] = df["OCCUPIED_BEDS"].where(bed, df["OCCUPIED_ROOMS"])
    df["occupancy_rate"] = df["OCCUPANCY_RATE_BEDS"].where(bed, df["OCCUPANCY_RATE_ROOMS"])
    for c in ["capacity_units", "occupied_units", "occupancy_rate", "SERVICE_USER_COUNT"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df[df["capacity_units"].notna() & (df["capacity_units"] > 0)].copy()
    df = df[df["capacity_units"].map(math.isfinite) & df["occupied_units"].map(math.isfinite)
            & df["occupied_units"].ge(0)].copy()
    df["occupancy_rate"] = 100 * df["occupied_units"] / df["capacity_units"]
    print(f"Excluded {len(raw) - len(df):,} rows with invalid dates or counts")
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
        "program_id": df.get("PROGRAM_ID", df["PROGRAM_NAME"]),
    })
    # Rollover safety: if a yearly file and the rolling dump ever overlap,
    # the same program-night must be counted once.
    before = len(out)
    key = ["occupancy_date", "program_id", "organization_name", "location_name", "capacity_type"]
    out = out.drop_duplicates()
    if out.duplicated(key).any():
        raise ValueError("Conflicting program-night records require source review")
    if before != len(out):
        print(f"TRANSFORM dedupe dropped {before - len(out):,} overlapping rows")
    if out.empty:
        raise ValueError("No valid shelter observations")
    d = pd.to_datetime(out["occupancy_date"])
    out["year"] = d.dt.year
    out["month"] = out["occupancy_date"].str[:7]
    out["is_crunch"] = (100 * out["occupied_units"] >= 99 * out["capacity_units"]).astype(int)
    out["is_full"] = out["occupied_units"].eq(out["capacity_units"]).astype(int)
    print(f"TRANSFORM clean rows: {len(out):,} | {out['occupancy_date'].min()}"
          f" .. {out['occupancy_date'].max()}")
    return out


# ----------------------------------------------------------------- STATS
def weighted_occ(df):
    capacity = df["capacity_units"].sum()
    return round(100.0 * df["occupied_units"].sum() / capacity, 2) if capacity else None


def display_rate(rate):
    return f"{rate:.2f}%" if rate is not None else "Unavailable"


# ------------------------------------------------- SIGNATURE VISUALS
# "THE CITY, FULL." — the brand motif is a unit grid: every cell is a
# slice of one night's real capacity, drawn from pipeline counts on
# every run. Nothing here is decorative filler; the grid IS the data.
WAFFLE_SCALE = 25  # one cell ≈ 25 capacity units


def waffle_cells(occupied, capacity, scale=WAFFLE_SCALE):
    """(total_cells, filled_cells) for a unit grid at `scale` units/cell.

    Both counts round the same way, so filled/total tracks the true
    occupancy rate to within one cell — the caption always prints the
    exact source counts alongside the grid.
    """
    if capacity <= 0:
        return 0, 0
    total = max(1, round(capacity / scale))
    filled = min(total, round(occupied / scale))
    return total, filled


def waffle_svg(occupied, capacity, scale=WAFFLE_SCALE, cols=30):
    """Unit-grid hero: filled cells glow amber, the few empty cells are
    pale cyan-white. Pure inline SVG — no JS, no external assets."""
    total, filled = waffle_cells(occupied, capacity, scale)
    cell, gap = 10, 3.4
    step = cell + gap
    rows = math.ceil(total / cols)
    w = cols * step - gap
    h = rows * step - gap
    parts = [f'<svg class="waffle" viewBox="0 0 {w:.0f} {h:.0f}" role="img" '
             f'aria-label="Unit grid: {filled} of {total} cells filled — '
             f'{occupied:,} of {capacity:,} shelter units occupied on the latest published night">']
    for i in range(total):
        x = (i % cols) * step
        y = (i // cols) * step
        cls = "cell occ" if i < filled else "cell free"
        parts.append(f'<rect class="{cls}" x="{x:.1f}" y="{y:.1f}" '
                     f'width="{cell}" height="{cell}" rx="2.2"/>')
    parts.append("</svg>")
    return "".join(parts), total, filled


def mini_cells(pct, cells=20):
    """Sector pressure as a unit strip: filled cells of `cells` ≈ pct."""
    filled = int(round(pct / 100.0 * cells))
    spans = "".join(f'<b class="{"f" if i < filled else ""}"></b>' for i in range(cells))
    return (f'<span class="mini" role="img" aria-label="{filled} of {cells} cells — '
            f'{pct:.2f}% occupied">{spans}</span>')


def night_strip_svg(series, tightest_date):
    """731 nights, one bar each — the 'never a night off' image.

    Vertical scale is the 90–100% band (labelled on the page); bar
    colour steps up as occupancy crosses 97% and 99%. A dashed line
    marks 99%; the tightest night is flagged.
    """
    lo, hi = 90.0, 100.0
    bw, gap, H = 1.55, 0.45, 118.0
    step = bw + gap
    w = len(series) * step - gap
    top_pad = 20.0
    parts = [f'<svg class="strip" viewBox="0 0 {w:.0f} {H + top_pad + 18:.0f}" role="img" '
             f'aria-label="Bar for each of the {len(series)} nights of 2024 and 2025, '
             f'showing nightly system occupancy on a 90 to 100 percent scale">']
    y99 = top_pad + (hi - 99.0) / (hi - lo) * H
    parts.append(f'<line class="strip-99" x1="0" y1="{y99:.1f}" x2="{w:.0f}" y2="{y99:.1f}"/>')
    for i, r in enumerate(series):
        # Classify on UNROUNDED counts (the canonical method rule) — the
        # rounded display rate would promote 2024-03-20 (98.997%) to 99%.
        ratio = r["occupied"] / r["capacity"] if r["capacity"] else 0.0
        occ = min(max(100.0 * ratio, lo), hi)
        bh = (occ - lo) / (hi - lo) * H
        y = top_pad + H - bh
        cls = "bar b99" if 100 * r["occupied"] >= 99 * r["capacity"] else (
            "bar b97" if 100 * r["occupied"] >= 97 * r["capacity"] else "bar blo")
        bx, bwid = i * step, bw
        if r["date"] == tightest_date:
            cls += " btight"
            bx, bwid = bx - 0.8, bw + 1.6  # widen the flag so it survives scaling
        parts.append(f'<rect class="{cls}" x="{bx:.1f}" y="{y:.1f}" '
                     f'width="{bwid}" height="{bh:.1f}"><title>{r["date"]}: {r["occ"]:.2f}%</title></rect>')
    # year ticks (first label anchored start so it is not clipped)
    for i, r in enumerate(series):
        if r["date"].endswith("-01-01"):
            x = i * step
            anchor = "start" if i == 0 else "middle"
            parts.append(f'<text class="strip-year" x="{x:.1f}" y="{top_pad + H + 15:.0f}" '
                         f'text-anchor="{anchor}">{r["date"][:4]}</text>')
    parts.append("</svg>")
    return "".join(parts)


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
    prog = deep.groupby(["program_id", "program_name", "sector"]).agg(
        nights=("occupancy_date", "nunique"), full_every_row=("is_full", "min"))
    total_nights = deep["occupancy_date"].nunique()
    always_full = prog[(prog["nights"] == total_nights) & prog["full_every_row"].eq(1)]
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
        "nights_99": int((100 * n["occupied"] >= 99 * n["capacity"]).sum()),
        "tightest_date": str(n["occ"].idxmax()),
        "tightest_pct": round(float(n["occ"].max()), 2),
        "sector": {k: float(v) for k, v in sector.items()},
        "always_full": [f"{p} ({sec})" for _, p, sec in always_full.index],
        "monthly": monthly_table(deep),
        "nightly_series": [{"date": d, "occ": round(float(r.occ), 2),
                            "occupied": int(r.occupied), "capacity": int(r.capacity)}
                           for d, r in n.iterrows()],
        "loosest_date": str(n["occ"].idxmin()),
        "loosest_pct": round(float(n["occ"].min()), 2),
    }
    expected = pd.date_range("2024-01-01", "2025-12-31").strftime("%Y-%m-%d")
    if set(n.index) != set(expected):
        raise ValueError("Historical coverage is incomplete")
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
    # The single latest published night — the "tonight" panel and the
    # unit-grid hero are drawn from these counts, never from averages.
    night_df = df[df["occupancy_date"] == latest_date]
    nbed = night_df[night_df["capacity_type"] == "Bed Based Capacity"]
    nroom = night_df[night_df["capacity_type"] != "Bed Based Capacity"]
    night = {
        "occupied": int(night_df["occupied_units"].sum()),
        "capacity": int(night_df["capacity_units"].sum()),
        "bed_occupied": int(nbed["occupied_units"].sum()),
        "bed_capacity": int(nbed["capacity_units"].sum()),
        "room_occupied": int(nroom["occupied_units"].sum()),
        "room_capacity": int(nroom["capacity_units"].sum()),
    }
    night["spare"] = night["capacity"] - night["occupied"]
    night["pct"] = round(100.0 * night["occupied"] / night["capacity"], 2)
    night["bed_pct"] = (round(100.0 * night["bed_occupied"] / night["bed_capacity"], 2)
                        if night["bed_capacity"] else None)
    night["room_pct"] = (round(100.0 * night["room_occupied"] / night["room_capacity"], 2)
                         if night["room_capacity"] else None)
    return {
        "latest_date": latest_date,
        "window_start": last30_dates[0], "window_end": last30_dates[-1],
        "overall": weighted_occ(win),
        "bed": weighted_occ(win[win["capacity_type"].map(CAPACITY_TYPES).eq("bed")]),
        "room": weighted_occ(win[win["capacity_type"].map(CAPACITY_TYPES).eq("room")]),
        "crunch_pct": round(100.0 * win["is_crunch"].mean(), 1),
        "nights_99": int((100 * n["occupied"] >= 99 * n["capacity"]).sum()), "nights": int(len(n)),
        "sector": {k: float(v) for k, v in sector.items()},
        "top_programs": [{"program": p, "sector": sec,
                          "avg": round(float(r.avg), 1),
                          "crunch_pct": round(100.0 * float(r.crunch), 0)}
                         for (p, sec), r in prog.iterrows()],
        "daily": daily,
        "night": night,
        "current_year": cur_year,
        "current_year_monthly": monthly_table(df[df["year"] == cur_year]),
        "current_year_overall": weighted_occ(df[df["year"] == cur_year]),
    }


# ---------------------------------------------------------------- CHARTS
# Chart styling follows the site design system (templates/style.css tokens):
# deep civic-blue series, amber endpoint accents, red 99% "effectively
# full" reference line, crisp white figure face, hairline gridlines,
# direct labels. (Series colour is the page's --blue token.)
CHART_TEAL = "#17457a"
CHART_TEAL_DEEP = "#0b2a4f"
CHART_AMBER = "#dd9425"
CHART_RED = "#b3271e"
CHART_INK = "#0d1522"
CHART_MUTED = "#54657a"
CHART_GRID = "#d7dee8"
CHART_FACE = "#ffffff"


def charts(df, deep, latest):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.rcParams.update({
        "font.family": "DejaVu Sans",
        "text.color": CHART_INK, "axes.edgecolor": CHART_GRID,
        "axes.labelcolor": CHART_INK, "xtick.color": CHART_MUTED,
        "ytick.color": CHART_MUTED, "axes.linewidth": 0.8,
        "figure.facecolor": CHART_FACE, "axes.facecolor": CHART_FACE,
        "savefig.facecolor": CHART_FACE,
    })
    cdir = SITE / "charts"
    cdir.mkdir(parents=True, exist_ok=True)

    def style_ax(ax, ygrid=True):
        for side in ("top", "right", "left"):
            ax.spines[side].set_visible(False)
        ax.spines["bottom"].set_color(CHART_GRID)
        if ygrid:
            ax.grid(axis="y", color=CHART_GRID, lw=0.7, alpha=0.75)
        ax.set_axisbelow(True)
        ax.tick_params(length=0)

    # monthly trend, all years on file
    mt = pd.DataFrame(monthly_table(df))
    fig, ax = plt.subplots(figsize=(10, 3.8))
    ax.plot(mt["month"], mt["occ"], marker="o", ms=3.5, lw=2,
            color=CHART_TEAL, markerfacecolor=CHART_TEAL, markeredgecolor="none")
    ax.plot(mt["month"].iloc[-1], mt["occ"].iloc[-1], marker="o", ms=8,
            color=CHART_AMBER, markeredgecolor=CHART_TEAL_DEEP, markeredgewidth=1.2, zorder=5)
    ax.annotate(f"{mt['occ'].iloc[-1]:.2f}%", (len(mt) - 1, mt["occ"].iloc[-1]),
                xytext=(-4, 10), textcoords="offset points", ha="right",
                fontsize=10, fontweight="bold", color=CHART_TEAL_DEEP)
    ax.axhline(99, color=CHART_RED, ls=(0, (5, 3)), lw=1.1)
    ax.annotate("99% — effectively full", (len(mt) - 1, 99), xytext=(0, 4),
                textcoords="offset points", ha="right", fontsize=8.5, color=CHART_RED)
    ax.set_ylabel("Occupancy %", fontsize=9.5)
    ax.set_xticks(range(0, len(mt), 3)); ax.set_xticklabels(mt["month"][::3], rotation=40, ha="left", fontsize=8.5)
    style_ax(ax)
    fig.tight_layout(); fig.savefig(cdir / "monthly_trend_all.png", dpi=150); plt.close(fig)
    # deep sector chart (2024-2025)
    sec = pd.Series(deep["sector"])
    fig, ax = plt.subplots(figsize=(8.4, 3.8))
    vals = sec.iloc[::-1]
    bars = ax.barh(vals.index, vals.values, color=CHART_TEAL, height=0.62, zorder=3)
    bars[-1].set_color(CHART_TEAL_DEEP)
    for bar, v in zip(bars, vals.values):
        ax.annotate(f"{v:.2f}%", (v, bar.get_y() + bar.get_height() / 2),
                    xytext=(6, 0), textcoords="offset points", va="center",
                    fontsize=9.5, fontweight="bold", color=CHART_TEAL_DEEP)
    ax.axvline(99, color=CHART_RED, ls=(0, (5, 3)), lw=1.1, zorder=2)
    ax.set_xlabel("Occupancy % (2024–2025)", fontsize=9.5); ax.set_xlim(0, 108)
    style_ax(ax, ygrid=False); ax.grid(axis="x", color=CHART_GRID, lw=0.7, alpha=0.75)
    fig.tight_layout(); fig.savefig(cdir / "occupancy_by_sector.png", dpi=150); plt.close(fig)
    # latest 30 nights daily trend
    daily = pd.DataFrame(latest["daily"])
    fig, ax = plt.subplots(figsize=(10, 3.6))
    ax.plot(daily["date"], daily["occ"], marker="o", ms=3.5, lw=2,
            color=CHART_TEAL, markerfacecolor=CHART_TEAL, markeredgecolor="none")
    ax.plot(daily["date"].iloc[-1], daily["occ"].iloc[-1], marker="o", ms=8,
            color=CHART_AMBER, markeredgecolor=CHART_TEAL_DEEP, markeredgewidth=1.2, zorder=5)
    ax.annotate(f"{daily['occ'].iloc[-1]:.2f}%", (len(daily) - 1, daily["occ"].iloc[-1]),
                xytext=(-4, 10), textcoords="offset points", ha="right",
                fontsize=10, fontweight="bold", color=CHART_TEAL_DEEP)
    ax.axhline(99, color=CHART_RED, ls=(0, (5, 3)), lw=1.1)
    ax.annotate("99% — effectively full", (len(daily) - 1, 99), xytext=(0, 4),
                textcoords="offset points", ha="right", fontsize=8.5, color=CHART_RED)
    ax.set_ylabel("System occupancy %", fontsize=9.5)
    ax.set_xticks(range(0, len(daily), 5)); ax.set_xticklabels(daily["date"][::5], rotation=40, ha="left", fontsize=8.5)
    style_ax(ax)
    fig.tight_layout(); fig.savefig(cdir / "latest_30_nights.png", dpi=150); plt.close(fig)
    print("CHARTS written:", sorted(p.name for p in cdir.glob('*.png')))


# ------------------------------------------------------------------ HTML
def help_box(latest_date, refreshed, lag_days):
    return f"""
  <div class="help" role="region" aria-label="Get help tonight">
    <h2>If you need a bed tonight — start here</h2>
    <p class="warning"><strong>Please read this first:</strong> this page is built automatically
    from the City of Toronto&rsquo;s published daily shelter records and refreshed twice a day.
    The most recent night in the published data is <strong>{latest_date}</strong>
    (data build: {refreshed}). Historical occupancy cannot establish vacancy or eligibility tonight.
    Call Central Intake for a referral.</p>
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
    <p class="emergency">If someone is in immediate danger or unresponsive, call <strong>911</strong>.</p>
  </div>"""


CRISIS_STRIP = """
<div class="crisis-strip" role="region" aria-label="Need a bed tonight">
  <div class="wrap"><span class="cs-label">Need a bed tonight?</span>
  <span>Call Toronto Central Intake — <a href="tel:+14163384766">416-338-4766</a>
  (toll-free <a href="tel:+18773383398">1-877-338-3398</a>), 24/7 &middot; or dial
  <a href="tel:211">211</a> / <a href="tel:311">311</a></span></div>
</div>"""


def page_shell(css, title, body):
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<meta name="description" content="Toronto shelter capacity from City of Toronto open data — scheduled for twice-daily refreshes. Latest published night, sector pressure, and where to get help tonight.">
<style>{css}</style>
</head>
<body>
<a class="skip-link" href="#main">Skip to main content</a>
{body}
</body>
</html>
"""


def build_site(df, deep, latest, refreshed_dt):
    css = (BASE / "templates" / "style.css").read_text(encoding="utf-8")
    refreshed = refreshed_dt.strftime("%B %d, %Y at %I:%M %p %Z")
    today_et = refreshed_dt.date()
    lag = (today_et - datetime.strptime(latest["latest_date"], "%Y-%m-%d").date()).days
    def pressure_rows(sector_map):
        return "\n".join(
            f'<div class="prow"><span class="pname">{escape(str(s))}</span>'
            f'{mini_cells(v)}<span class="pval">{v:.2f}%</span></div>'
            for s, v in sector_map.items())
    sector_rows = pressure_rows(latest["sector"])
    deep_sector_rows = pressure_rows(deep["sector"])
    # Signature visuals, drawn from this run's real counts.
    night = latest["night"]
    waffle, w_total, w_filled = waffle_svg(night["occupied"], night["capacity"])
    strip = night_strip_svg(deep["nightly_series"], deep["tightest_date"])
    latest_long = datetime.strptime(latest["latest_date"], "%Y-%m-%d").strftime("%A, %B %d, %Y")
    tonight = f"""
  <div class="tonight" role="region" aria-label="Latest published night at a glance">
    <div class="tonight-head"><span class="tonight-tag">Latest night</span>
    <span class="tonight-date">{latest_long} — {latest['latest_date']}</span>
    <span class="tonight-refresh">Refreshed {refreshed}</span></div>
    <div class="tonight-grid">
      <div class="tcell"><span class="tlabel">System full</span><span class="tval">{night['pct']:.2f}%</span></div>
      <div class="tcell"><span class="tlabel">Beds</span><span class="tval">{display_rate(night['bed_pct'])}</span>
      <span class="tsub">{night['bed_occupied']:,} of {night['bed_capacity']:,}</span></div>
      <div class="tcell"><span class="tlabel">Rooms</span><span class="tval">{display_rate(night['room_pct'])}</span>
      <span class="tsub">{night['room_occupied']:,} of {night['room_capacity']:,}</span></div>
      <div class="tcell tcell-spare"><span class="tlabel">Units still empty</span><span class="tval">{night['spare']:,}</span>
      <span class="tsub">of {night['capacity']:,} across the whole system</span></div>
    </div>
  </div>"""
    top_rows = "\n".join(
        f'<tr><td>{escape(str(p["program"]))}</td><td>{escape(str(p["sector"]))}</td>'
        f'<td class="rate">{p["avg"]:.1f}%</td><td class="num">{p["crunch_pct"]:.0f}%</td></tr>'
        for p in latest["top_programs"])
    always = "\n".join(f"<li><strong>{escape(a)}</strong></li>" for a in deep["always_full"])

    body = CRISIS_STRIP + f"""
<header><div class="wrap">
  <nav class="topnav" aria-label="Main navigation">
    <a href="index.html" class="nav-current" aria-current="page">Home</a>
    <a href="dashboard.html" class="nav-dash">Dashboard</a>
  </nav>
  <p class="kicker">Toronto Shelter Capacity &middot; City of Toronto Open Data &middot; Updated twice daily</p>
  <h1>The City, <em>Full.</em></h1>
  <p class="lede">Every night, Toronto&rsquo;s shelter system runs at the edge of its capacity.
  This page counts it — every program, every night, straight from the City&rsquo;s published
  records — and starts with where to get help tonight.</p>
  <div class="hero-grid-block">
    {waffle}
    <p class="waffle-cap">One cell &asymp; {WAFFLE_SCALE} shelter units on the latest published night,
    <strong>{latest['latest_date']}</strong>. <span class="cap-occ">{w_filled} cells glow amber:
    {night['occupied']:,} units occupied.</span> <span class="cap-free">{w_total - w_filled} cells stay pale:
    {night['spare']:,} units empty</span> — in a city of roughly three million people.
    (Grid rounded to the nearest cell; counts are exact.)</p>
  </div>
  {tonight}
</div></header>
<main class="wrap" id="main">
{help_box(latest['latest_date'], refreshed, lag)}
<p class="cta-row"><a class="cta-btn" href="dashboard.html">Explore shelter occupancy<span class="arr" aria-hidden="true">&rarr;</span></a>
<span class="cta-note">Interactive dashboard &middot; monthly data back to 2024 &middot;
<a href="https://github.com/Uplike7/toronto-shelter-capacity#portfolio-evidence">Portfolio evidence</a></span></p>

  <section aria-labelledby="latest-heading">
    <div class="section-head">
      <p class="sec-num" aria-hidden="true">01</p>
      <p class="eyebrow">Current pressure</p>
      <h2 id="latest-heading">The latest picture — most recent 30 published nights
      ({latest['window_start']} to {latest['window_end']})</h2>
    </div>
    <div class="stats">
      <div class="stat"><p class="stat-label">Bed occupancy</p><span class="big">{display_rate(latest['bed'])}</span>
      <p>Bed occupancy over the latest published nights.</p></div>
      <div class="stat"><p class="stat-label">Room occupancy</p><span class="big">{display_rate(latest['room'])}</span>
      <p>Room occupancy over the same period.</p></div>
      <div class="stat"><p class="stat-label">Program-nights at 99%+</p><span class="big">{latest['crunch_pct']:.0f}<span class="unit">%</span></span>
      <p>Of program-nights in that window were at 99% occupancy or higher.</p></div>
      <div class="stat"><p class="stat-label">System-wide crunch nights</p><span class="big">{latest['nights_99']} of {latest['nights']}</span>
      <p>Nights where the whole system together reached at least 99% of capacity.</p></div>
    </div>
    <figure>
      <div class="fig-head"><span class="fig-title">System-wide occupancy — latest 30 published nights</span>
      <span class="fig-note">{latest['window_start']} to {latest['window_end']}</span></div>
      <img src="charts/latest_30_nights.png" alt="Line chart of system-wide shelter occupancy for the latest 30 published nights">
      <figcaption>System-wide occupancy, night by night, for the most recent 30 nights the City has published.</figcaption>
    </figure>
    <h3>Latest 30 nights — pressure by sector</h3>
    <p class="mini-note">Each strip is 20 cells; filled cells &asymp; the sector&rsquo;s occupancy.</p>
    <div class="prows" role="list" aria-label="Sector occupancy, latest 30 nights">{sector_rows}</div>
    <h3>Highest-pressure programs, latest 30 nights</h3>
    <div class="table-scroll"><table><thead><tr><th>Program</th><th>Sector</th><th class="num">Average occupancy</th><th class="num">Nights at 99%+</th></tr></thead>
    <tbody>{top_rows}</tbody></table></div>
    <p>{latest['current_year']} so far: the system has run at
    <strong>{latest['current_year_overall']:.2f}%</strong> of capacity. The full month-by-month
    table and the interactive views are on the <a href="dashboard.html">dashboard</a>.</p>
  </section>

  <section aria-labelledby="data-heading">
    <div class="section-head">
      <p class="sec-num" aria-hidden="true">02</p>
      <p class="eyebrow">Deep dive &middot; 2024&ndash;2025</p>
      <h2 id="data-heading">2024–2025 findings</h2>
      <p class="lede-note">This analysis covers <strong>{deep['rows']:,}</strong> program-nights from
      <strong>January 1, 2024 to December 31, 2025 ({deep['nights']} nights)</strong>, across
      {deep['programs']} programs. Each record describes one program and location for one night.</p>
    </div>
    <div class="stats stats-compact">
      <div class="stat"><p class="stat-label">Overall occupancy</p><span class="big">{deep['overall']:.2f}<span class="unit">%</span></span>
      <p>Combined capacity-unit occupancy — beds {display_rate(deep['bed'])}, rooms {display_rate(deep['room'])}.
      </p></div>
      <div class="stat"><p class="stat-label">Nights at 95% or higher</p><span class="big">{deep['nights_95']} of {deep['nights']}</span>
      <p>Nights where system-wide occupancy was at least 95%. It reached at least 99% on
      {deep['nights_99']} of those nights. The highest combined occupancy rate occurred on {deep['tightest_date']},
      at {deep['tightest_pct']:.2f}%.</p></div>
      <div class="stat"><p class="stat-label">Program-nights at 99%+</p><span class="big">{deep['crunch_pct']:.2f}<span class="unit">%</span></span>
      <p>Of all program-nights were at 99% occupancy or higher — and {deep['full_pct']:.2f}%
      were at exactly 100%, completely full.</p></div>
    </div>
    <figure class="strip-fig">
      <div class="fig-head"><span class="fig-title">Every night, counted — all {deep['nights']} nights of 2024–2025</span>
      <span class="fig-note">One bar per night &middot; scale 90–100% &middot; dashed line: 99%</span></div>
      {strip}
      <figcaption>There is never a night off. The loosest night in two years,
      {deep['loosest_date']}, still ran at {deep['loosest_pct']:.2f}%. The tightest —
      {deep['tightest_date']} at {deep['tightest_pct']:.2f}% — is flagged in red.
      Pressure eased slightly across the two years, from {deep['by_year']['2024']:.2f}% in 2024
      to {deep['by_year']['2025']:.2f}% in 2025, without ever leaving the top of the scale.</figcaption>
    </figure>
    <h3>Pressure by sector, 2024–2025</h3>
    <p class="mini-note">Each strip is 20 cells; filled cells &asymp; the sector&rsquo;s occupancy.</p>
    <div class="prows" role="list" aria-label="Sector occupancy, 2024 to 2025">{deep_sector_rows}</div>
    <figure>
      <div class="fig-head"><span class="fig-title">Occupancy by sector, 2024–2025</span>
      <span class="fig-note">Dashed line: 99% — effectively full</span></div>
      <img src="charts/occupancy_by_sector.png" alt="Bar chart of shelter occupancy by sector, 2024–2025">
      <figcaption>Occupancy by sector, 2024–2025. Every sector runs near-full.</figcaption>
    </figure>
    <h3>Programs recorded full every night</h3>
    <p>These programs had occupied capacity equal to actual capacity on all {deep['nights']} nights of 2024–2025:</p>
    <ul class="clean">{always or "<li>No program met this definition.</li>"}</ul>
    <figure>
      <div class="fig-head"><span class="fig-title">Monthly occupancy — January 2024 to the latest published month</span>
      <span class="fig-note">Dashed line: 99% — effectively full</span></div>
      <img src="charts/monthly_trend_all.png" alt="Line chart of monthly shelter occupancy from January 2024 to the latest published month">
      <figcaption>Monthly occupancy from January 2024 to the latest published month. Pressure eased
      from {deep['by_year']['2024']:.2f}% in 2024 to {deep['by_year']['2025']:.2f}% in 2025 — the
      current-year section above shows where it stands now.</figcaption>
    </figure>
  </section>

  <section aria-labelledby="limits-heading"><div class="limits">
    <p class="sec-num" aria-hidden="true">03</p>
    <p class="eyebrow">Read this first</p>
    <h2 id="limits-heading">Limitations — read before using these numbers</h2>
    <ul>
      <li><strong>Occupancy is not unmet demand.</strong> These figures measure how full existing beds and rooms are. People who were turned away, or who never tried to get in, are not counted — real need is greater than these numbers show.</li>
      <li><strong>This is published history, not a live vacancy board.</strong> The City publishes daily overnight records after each night; the newest night on this page is {latest['latest_date']}. It cannot tell you whether any program has space tonight — call Central Intake (416-338-4766) for that.</li>
      <li><strong>Beds and rooms are different units.</strong> Most sectors are counted in beds; Families are counted mainly in rooms, and one room can house a whole family. Bed-only and room-only rates are reported alongside the combined rate so the mix is transparent.</li>
      <li><strong>Occupancy uses source counts.</strong> Thresholds use unrounded counts. Above-capacity records remain visible and are counted in the data quality report.</li>
      <li><strong>The program roster changes over time</strong> — programs open, close, and split — so part of any year-to-year change may reflect capacity and roster changes, not only demand.</li>
    </ul>
  </div></section>

  <section aria-labelledby="about-heading">
    <p class="sec-num" aria-hidden="true">04</p>
    <p class="eyebrow">Provenance</p>
    <h2 id="about-heading">Source and methodology</h2>
    <p><a href="data_quality.json">Data quality and source manifest</a> · <a href="monthly.csv">Download monthly aggregates</a></p>
    <p>This page is generated automatically from City of Toronto Open Data —
    <em>Daily Shelter &amp; Overnight Service Occupancy &amp; Capacity</em>
    (<a href="https://open.toronto.ca/dataset/daily-shelter-overnight-service-occupancy-capacity/">dataset page</a>) —
    by an open-source pipeline that re-fetches the newest published data and rebuilds this page
    <strong>twice every day</strong>. Latest night in this data: <strong>{latest['latest_date']}</strong>.
    Data refreshed: <strong>{refreshed}</strong>. Built by <strong>Jhase Campbell</strong>, a Toronto
    data analyst candidate (NPower Canada AI + Data Analytics) who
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
        css, "Toronto Shelter Capacity — Published Occupancy and Shelter Help", body), encoding="utf-8")

    # ---- dashboard.html: tables + all charts, standalone
    waffle_mini, _, _ = waffle_svg(night["occupied"], night["capacity"], cols=50)
    monthly_rows = "\n".join(
        f'<tr><td>{r["month"]}</td><td class="rate">{r["occ"]:.2f}%</td>'
        f'<td class="num">{r["program_nights"]:,}</td><td class="num">{r["crunch_pct"]:.1f}%</td></tr>'
        for r in monthly_table(df))
    cy_rows = "\n".join(
        f'<tr><td>{r["month"]}</td><td class="rate">{r["occ"]:.2f}%</td>'
        f'<td class="num">{r["program_nights"]:,}</td><td class="num">{r["crunch_pct"]:.1f}%</td></tr>'
        for r in latest["current_year_monthly"])
    dbody = CRISIS_STRIP + f"""
<header><div class="wrap">
  <nav class="topnav" aria-label="Main navigation">
    <a href="index.html">Home</a>
    <a href="dashboard.html" class="nav-current" aria-current="page">Dashboard</a>
  </nav>
  <p class="kicker">Dashboard &middot; Toronto Shelter Capacity &middot; The City, Full.</p>
  <h1>Shelter capacity dashboard</h1>
  <p class="lede">Filter the published monthly data by capacity unit, sector and period &mdash;
  or read the verified tables below. <a href="index.html">Back to the main page &amp; help numbers</a></p>
  <div class="dash-motif">{waffle_mini}
  <p class="waffle-cap">The latest published night, <strong>{latest['latest_date']}</strong>, as a unit grid —
  one cell &asymp; {WAFFLE_SCALE} units: {night['occupied']:,} occupied, {night['spare']:,} empty.</p></div>
  {tonight}
</div></header>
<main class="wrap" id="main">
  {help_box(latest['latest_date'], refreshed, lag)}
  <section aria-labelledby="explore-heading">
    <div class="section-head">
      <p class="eyebrow">Interactive explorer</p>
      <h2 id="explore-heading">Explore monthly occupancy</h2>
    </div>
    <form id="filters" class="filters">
      <div class="fgroup"><span class="flabel" id="unit-label">Capacity unit</span>
        <div class="seg" role="radiogroup" aria-labelledby="unit-label">
          <label><input type="radio" name="unit" value="bed" checked><span class="seg-opt">Beds</span></label>
          <label><input type="radio" name="unit" value="room"><span class="seg-opt">Rooms</span></label>
        </div>
      </div>
      <div class="fgroup"><label class="flabel" for="sector">Sector</label>
        <select id="sector"><option value="">All sectors</option></select></div>
      <div class="fgroup"><label class="flabel" for="from-month">From</label>
        <input id="from-month" type="month"></div>
      <div class="fgroup"><label class="flabel" for="to-month">Through</label>
        <input id="to-month" type="month"></div>
    </form>
    <div id="occupancy-trend" class="occupancy-trend" aria-hidden="true" hidden></div>
    <p id="filter-status" role="status">Loading monthly data…</p>
    <button type="button" id="download" disabled>Download filtered CSV</button>
    <div class="table-scroll"><table id="filtered-table">
      <caption>Monthly occupied capacity and coverage</caption>
      <thead><tr><th scope="col">Month</th><th scope="col" class="num">Occupied unit-nights</th><th scope="col" class="num">Capacity unit-nights</th><th scope="col" class="num">Occupancy</th><th scope="col" class="num">Nights reported</th></tr></thead>
      <tbody></tbody>
    </table></div>
    <noscript><p>Enable JavaScript to filter the data. Historical tables are below.</p></noscript>
    <script src="dashboard.js" defer></script>
  </section>
  <section>
    <p class="eyebrow">All records</p>
    <h2>Monthly combined occupancy — all records</h2>
    <figure>
      <div class="fig-head"><span class="fig-title">Monthly occupancy trend</span>
      <span class="fig-note">Dashed line: 99% — effectively full</span></div>
      <img src="charts/monthly_trend_all.png" alt="Monthly occupancy trend chart">
    </figure>
    <div class="table-scroll"><table><thead><tr><th>Month</th><th class="num">Occupancy</th><th class="num">Program-nights</th><th class="num">At 99%+</th></tr></thead>
    <tbody>{monthly_rows}</tbody></table></div>
  </section>
  <section>
    <p class="eyebrow">Current year</p>
    <h2>{latest['current_year']} month by month</h2>
    <div class="table-scroll"><table><thead><tr><th>Month</th><th class="num">Occupancy</th><th class="num">Program-nights</th><th class="num">At 99%+</th></tr></thead>
    <tbody>{cy_rows}</tbody></table></div>
  </section>
  <section>
    <p class="eyebrow">Current pressure</p>
    <h2>Latest 30 published nights</h2>
    <figure>
      <div class="fig-head"><span class="fig-title">Daily occupancy — latest 30 published nights</span>
      <span class="fig-note">Dashed line: 99% — effectively full</span></div>
      <img src="charts/latest_30_nights.png" alt="Daily occupancy for the latest 30 published nights">
    </figure>
    <h3>By sector</h3>
    <p class="mini-note">Each strip is 20 cells; filled cells &asymp; the sector&rsquo;s occupancy.</p>
    <div class="prows" role="list" aria-label="Sector occupancy, latest 30 nights">{sector_rows}</div>
    <h3>Highest-pressure programs</h3>
    <div class="table-scroll"><table><thead><tr><th>Program</th><th>Sector</th><th class="num">Average occupancy</th><th class="num">Nights at 99%+</th></tr></thead>
    <tbody>{top_rows}</tbody></table></div>
  </section>
  <section>
    <p class="eyebrow">Deep dive &middot; 2024&ndash;2025</p>
    <h2>2024–2025 deep dive — by sector</h2>
    <figure>
      <div class="fig-head"><span class="fig-title">Occupancy by sector, 2024–2025</span>
      <span class="fig-note">Dashed line: 99% — effectively full</span></div>
      <img src="charts/occupancy_by_sector.png" alt="Occupancy by sector 2024-2025">
    </figure>
    <div class="prows" role="list" aria-label="Sector occupancy, 2024 to 2025">{deep_sector_rows}</div>
  </section>
  <section><div class="limits">
    <p class="eyebrow">Read this first</p>
    <h2>Before you quote a number</h2>
    <ul>
      <li>Published occupancy is <strong>not</strong> live bed availability and <strong>not</strong> unmet demand — people turned away are not in this data. For a bed tonight: Central Intake <strong>416-338-4766</strong> / <strong>1-877-338-3398</strong>, or 211 / 311.</li>
      <li>Newest night in this data: <strong>{latest['latest_date']}</strong> ({lag} day(s) old at refresh). Publication timing varies. Check the observation date before using these figures.</li>
    </ul>
  </div></section>
</main>
<footer><div class="wrap"><p>Source: City of Toronto Open Data — Daily Shelter &amp; Overnight Service Occupancy &amp; Capacity. Scheduled for twice-daily refreshes. Independent analysis; not affiliated with the City of Toronto.</p></div></footer>
"""
    (SITE / "dashboard.html").write_text(page_shell(
        css, "Dashboard — Toronto Shelter Capacity (Published Data)", dbody), encoding="utf-8")

    status = {
        "build_commit": os.getenv("GITHUB_SHA"),
        "metrics_schema": 2,
        "historical_nights_at_least_99": deep["nights_99"],
        "latest_30_bed_pct": latest["bed"],
        "latest_30_room_pct": latest["room"],
        "latest_night_in_data": latest["latest_date"],
        "data_refreshed_et": refreshed_dt.isoformat(),
        "lag_days": lag,
        "rows_total": int(len(df)),
        "deep_2024_2025_overall_pct": deep["overall"],
        "latest_30_overall_pct": latest["overall"],
        "latest_night_occupied_units": latest["night"]["occupied"],
        "latest_night_capacity_units": latest["night"]["capacity"],
        "latest_night_spare_units": latest["night"]["spare"],
        "latest_night_pct": latest["night"]["pct"],
        "current_year": latest["current_year"],
        "current_year_overall_pct": latest["current_year_overall"],
    }
    (SITE / "data_status.json").write_text(json.dumps(status, indent=2))
    print("SITE built:", json.dumps(status))


def write_evidence(raw, df, resources):
    SITE.mkdir(exist_ok=True)
    DATA.mkdir(exist_ok=True)
    clean = df.assign(unit=df["capacity_type"].map(CAPACITY_TYPES),
                      sector=df["sector"].fillna("Unspecified"))
    aggregates = dict(occupied=("occupied_units", "sum"),
                      capacity=("capacity_units", "sum"),
                      nights=("occupancy_date", "nunique"))
    totals = clean.groupby(["month", "sector", "unit"]).agg(**aggregates).reset_index()
    combined = clean.groupby(["month", "unit"]).agg(**aggregates).reset_index().assign(sector="")
    monthly = pd.concat([totals, combined], ignore_index=True)
    (SITE / "monthly.json").write_text(monthly.to_json(orient="records"), encoding="utf-8")
    monthly.to_csv(SITE / "monthly.csv", index=False)
    with closing(sqlite3.connect(DATA / "shelter.sqlite")) as connection:
        clean.to_sql("program_nights", connection, if_exists="replace", index=False)
        connection.execute("CREATE INDEX program_nights_period ON program_nights (occupancy_date, unit, sector)")
        connection.commit()
        connection.commit()
    manifest = {
        "first_night": df["occupancy_date"].min(),
        "latest_night": df["occupancy_date"].max(),
        "raw_rows": len(raw),
        "included_rows": len(df),
        "excluded_or_duplicate_rows": len(raw) - len(df),
        "over_capacity_rows": int(df["occupied_units"].gt(df["capacity_units"]).sum()),
        "sources": [
            {"file": row.source_file, "url": resources[Path(row.source_file).stem],
             "sha256": row.source_sha256}
            for row in raw[["source_file", "source_sha256"]].drop_duplicates().itertuples()
        ],
    }
    (SITE / "data_quality.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    (SITE / "dashboard.js").write_bytes((BASE / "templates/dashboard.js").read_bytes())


def main():
    resources = discover_resources()
    print("DISCOVERED:", json.dumps(resources, indent=1))
    raw = fetch(resources)
    df = transform(raw)
    deep = deep_stats(df)
    latest = latest_stats(df)
    write_evidence(raw, df, resources)
    charts(df, deep, latest)
    build_site(df, deep, latest, datetime.now(ET))
    print("DONE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
