"use strict";

const select = (id) => document.getElementById(id);
const statusText = select("filter-status");
const download = select("download");
const body = document.querySelector("#filtered-table tbody");
const number = new Intl.NumberFormat("en-CA");
const columns = ["month", "sector", "unit", "occupied", "capacity", "occupancy_pct", "nights"];
let filtered = [];

function rate(row) {
  return (100 * row.occupied / row.capacity).toFixed(2);
}

function unitValue() {
  const checked = document.querySelector('input[name="unit"]:checked');
  return checked ? checked.value : "bed";
}

function render(rows) {
  const start = select("from-month").value;
  const end = select("to-month").value;
  filtered = rows.filter(row => row.unit === unitValue()
    && row.sector === select("sector").value
    && (!start || row.month >= start) && (!end || row.month <= end));
  body.replaceChildren();
  const trend = select("occupancy-trend");
  trend.replaceChildren();
  const scale = Math.max(100, ...filtered.map(row => Number(rate(row))));
  for (const row of filtered) {
    const bar = document.createElement("span");
    bar.style.height = (100 * Number(rate(row)) / scale) + "%";
    bar.title = row.month + ": " + rate(row) + "%";
    trend.append(bar);
  }
  trend.hidden = filtered.length === 0;
  for (const row of filtered) {
    const tr = body.insertRow();
    const days = new Date(Number(row.month.slice(0, 4)), Number(row.month.slice(5)), 0).getDate();
    const values = [row.month, number.format(row.occupied), number.format(row.capacity),
      rate(row) + "%", row.nights + " / " + days];
    values.forEach((value, i) => {
      const cell = tr.insertCell();
      cell.textContent = value;
      if (i > 0) cell.className = i === 3 ? "rate" : "num";
    });
  }
  statusText.textContent = start && end && start > end
    ? "Choose a start month on or before the end month."
    : filtered.length ? filtered.length + " reported months. Coverage is shown as nights reported / calendar nights."
    : "No records for these filters.";
  download.disabled = filtered.length === 0;
}

function csvCell(value) {
  const text = String(value);
  const safe = /^[=+@\-]/.test(text) ? "'" + text : text;
  return '"' + safe.replaceAll('"', '""') + '"';
}

download.addEventListener("click", () => {
  const lines = [columns.join(",")];
  for (const row of filtered) {
    const record = {...row, sector: row.sector || "All sectors", occupancy_pct: rate(row)};
    lines.push(columns.map(key => csvCell(record[key])).join(","));
  }
  const url = URL.createObjectURL(new Blob([lines.join("\r\n") + "\r\n"], {type: "text/csv;charset=utf-8"}));
  const link = document.createElement("a");
  link.href = url;
  link.download = "toronto-shelter-monthly.csv";
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});

select("filters").addEventListener("submit", event => event.preventDefault());
fetch("monthly.json").then(response => {
  if (!response.ok) throw new Error("Monthly data unavailable");
  return response.json();
}).then(rows => {
  rows.sort((a, b) => a.month.localeCompare(b.month));
  const sectors = [...new Set(rows.map(row => row.sector).filter(Boolean))].sort();
  for (const sector of sectors) select("sector").add(new Option(sector, sector));
  select("filters").addEventListener("input", () => render(rows));
  render(rows);
}).catch(() => {
  select("occupancy-trend").hidden = true;
  statusText.textContent = "Monthly data could not load. The historical snapshot tables below remain available.";
});
