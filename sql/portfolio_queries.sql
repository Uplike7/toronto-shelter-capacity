-- Run against data/shelter.sqlite after python fetch_and_build.py.
-- Monthly occupancy by unit and sector. Ratios use sums, not averages of percentages.
SELECT month, unit, COALESCE(sector, 'Unspecified') AS sector,
       SUM(occupied_units) AS occupied_unit_nights,
       SUM(capacity_units) AS capacity_unit_nights,
       ROUND(100.0 * SUM(occupied_units) / SUM(capacity_units), 2) AS occupancy_pct,
       COUNT(DISTINCT occupancy_date) AS nights_reported
FROM program_nights
GROUP BY month, unit, COALESCE(sector, 'Unspecified')
ORDER BY month DESC, unit, sector;

-- Reconcile historical occupancy and count exactly full program-night records.
SELECT unit, COUNT(*) AS records,
       ROUND(100.0 * SUM(occupied_units) / SUM(capacity_units), 2) AS occupancy_pct,
       SUM(is_full) AS exactly_full_records,
       SUM(CASE WHEN occupied_units > capacity_units THEN 1 ELSE 0 END) AS above_capacity_records
FROM program_nights
WHERE occupancy_date >= '2024-01-01' AND occupancy_date < '2026-01-01'
GROUP BY unit;

-- Nightly combined capacity-unit occupancy. A room and a bed are different units.
WITH nightly AS (
  SELECT occupancy_date, SUM(occupied_units) AS occupied, SUM(capacity_units) AS capacity
  FROM program_nights
  WHERE occupancy_date >= '2024-01-01' AND occupancy_date < '2026-01-01'
  GROUP BY occupancy_date
)
SELECT COUNT(*) AS nights_reported,
       SUM(CASE WHEN 100 * occupied >= 99 * capacity THEN 1 ELSE 0 END) AS nights_at_least_99_pct
FROM nightly;
