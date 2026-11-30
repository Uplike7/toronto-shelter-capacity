import unittest
import tempfile
import sqlite3
from contextlib import closing
from contextlib import closing
import json
from pathlib import Path
from unittest.mock import patch
import pandas as pd
import fetch_and_build as pipeline


def row(**changes):
    values = dict(OCCUPANCY_DATE="2025-01-01", CAPACITY_TYPE="Bed Based Capacity",
        CAPACITY_ACTUAL_BED=200, OCCUPIED_BEDS=197, OCCUPANCY_RATE_BEDS=99,
        CAPACITY_ACTUAL_ROOM=10, OCCUPIED_ROOMS=10, OCCUPANCY_RATE_ROOMS=100,
        SERVICE_USER_COUNT=197, ORGANIZATION_NAME="Example", LOCATION_NAME="Example",
        PROGRAM_NAME="Program", PROGRAM_ID=1, SECTOR="Youth",
        source_file="shelter_2025.csv", source_sha256="fixture")
    return dict(values, **changes)


class PipelineTests(unittest.TestCase):
    def test_thresholds_use_counts(self):
        data = pd.DataFrame([row(), row(PROGRAM_ID=2, OCCUPIED_BEDS=201),
                             row(PROGRAM_ID=3, OCCUPIED_BEDS=200)])
        result = pipeline.transform(data)
        self.assertEqual(result.is_crunch.tolist(), [0, 1, 1])
        self.assertEqual(result.is_full.tolist(), [0, 0, 1])

    def test_duplicate_conflict_is_rejected(self):
        self.assertEqual(len(pipeline.transform(pd.DataFrame([row(), row()]))), 1)
        with self.assertRaisesRegex(ValueError, "Conflicting"):
            pipeline.transform(pd.DataFrame([row(), row(OCCUPIED_BEDS=198)]))

    def test_unknown_capacity_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Unrecognized"):
            pipeline.transform(pd.DataFrame([row(CAPACITY_TYPE="unexpected")]))

    def test_waffle_cells_track_occupancy(self):
        total, filled = pipeline.waffle_cells(7502, 7578)
        self.assertEqual((total, filled), (303, 300))
        # grid rate tracks the true rate to within one cell
        self.assertAlmostEqual(filled / total, 7502 / 7578, delta=1 / total)
        self.assertEqual(pipeline.waffle_cells(0, 0), (0, 0))
        self.assertEqual(pipeline.waffle_cells(100, 100), (4, 4))

    def test_latest_night_counts_come_from_single_night(self):
        raw = pd.DataFrame([
            row(OCCUPANCY_DATE="2025-01-01"),
            row(OCCUPANCY_DATE="2025-01-02", OCCUPIED_BEDS=150),
            row(OCCUPANCY_DATE="2025-01-02", PROGRAM_ID=2,
                CAPACITY_TYPE="Room Based Capacity", OCCUPIED_ROOMS=5),
        ])
        result = pipeline.latest_stats(pipeline.transform(raw))
        night = result["night"]
        self.assertEqual(result["latest_date"], "2025-01-02")
        self.assertEqual((night["bed_occupied"], night["bed_capacity"]), (150, 200))
        self.assertEqual((night["room_occupied"], night["room_capacity"]), (5, 10))
        self.assertEqual((night["occupied"], night["capacity"], night["spare"]), (155, 210, 55))

    def test_sqlite_matches_public_aggregates(self):
        raw = pd.DataFrame([row(), row(PROGRAM_ID=2, CAPACITY_TYPE="Room Based Capacity")])
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
            root = Path(folder)
            with patch.multiple(pipeline, SITE=root / "site", DATA=root / "data"):
                pipeline.write_evidence(raw, pipeline.transform(raw),
                                        {"shelter_2025": "https://example.org/source"})
                monthly = json.loads((pipeline.SITE / "monthly.json").read_text())
                with closing(sqlite3.connect(pipeline.DATA / "shelter.sqlite")) as db:
                    expected = db.execute(
                        "SELECT unit, SUM(occupied_units), SUM(capacity_units) FROM program_nights GROUP BY unit"
                    ).fetchall()
                actual = sorted((r["unit"], r["occupied"], r["capacity"]) for r in monthly if not r["sector"])
                self.assertEqual(actual, expected)
                self.assertEqual(len(expected), 2)
