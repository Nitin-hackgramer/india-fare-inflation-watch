"""python -m unittest discover collector"""
import csv
import io
import tempfile
import unittest
import urllib.error
from pathlib import Path

import json

import collect
from collect import ignav_lowest, load_feed, lowest_by_airline, serp_lowest, store_file, tp_lowest
from select_routes import select
from unittest import mock


def offer(code, total):
    return {"itineraries": [{"segments": [{"carrierCode": code}]}], "price": {"grandTotal": total}}


class AmadeusParsing(unittest.TestCase):
    def test_lowest_fare_per_airline_ignores_bad_offers(self):
        got = lowest_by_airline([offer("6E", "5400.00"), offer("6E", "4999.50"), offer("AI", "6100"), {"price": {}}, offer("SG", "abc")])
        self.assertEqual(got, {"6E": 4999.5, "AI": 6100.0})
        self.assertEqual(lowest_by_airline(None), {})


class OtherSources(unittest.TestCase):
    def test_travelpayouts_keeps_cheapest_nonstop(self):
        items = [{"airline": "6E", "price": 5000, "transfers": 0}, {"airline": "6E", "price": 4500, "transfers": 0},
                 {"airline": "AI", "price": 3000, "transfers": 1}, {"airline": "QP", "price": "x"}, {}]
        self.assertEqual(tp_lowest(items), {"6E": 4500.0})

    def test_serpapi_nonstop_only_code_from_flight_number(self):
        flight = lambda n: {"flight_number": n}
        data = {"best_flights": [{"flights": [flight("6E 2134")], "price": 5200}],
                "other_flights": [{"flights": [flight("AI 805")], "price": 6100},
                                  {"flights": [flight("AI 1"), flight("AI 2")], "price": 100},  # connecting
                                  {"flights": [flight("6E 99")], "price": 4900}]}
        self.assertEqual(serp_lowest(data), {"6E": 4900.0, "AI": 6100.0})
        self.assertEqual(serp_lowest(None), {})

    def test_ignav_keeps_cheapest_nonstop_inr(self):
        def it(amount, *codes, currency="INR"):
            return {"price": {"amount": amount, "currency": currency},
                    "outbound": {"segments": [{"marketing_carrier_code": c} for c in codes]}}
        data = {"itineraries": [it(5200, "6E"), it(4900, "6E"), it(100, "AI", "AI"), it(60, "AI", currency="USD"), it(6100, "AI"), {}]}
        self.assertEqual(ignav_lowest(data), {"6E": 4900.0, "AI": 6100.0})
        self.assertEqual(ignav_lowest(None), {})

    def test_network_error_is_a_failed_attempt_not_a_crash(self):
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("down")):
            self.assertEqual(collect.http("GET", "https://example.invalid"), (0, None))

    def test_env_file_fills_gaps_only(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / ".env").write_text('# A=no\nA="file"\nB=file\nC=file\n', encoding="utf-8")
            env = {"B": "real", "C": ""}
            collect.load_env(Path(d) / ".env", env)
            self.assertEqual(env, {"A": "file", "B": "real", "C": "file"})


class FileStore(unittest.TestCase):
    def test_merge_does_not_duplicate_same_observation(self):
        row = {"route_id": "DEL-BOM", "airline_code": "6E", "source_id": "src-travelpayouts", "observed_date": "2026-10-25",
               "travel_date": "2026-11-01", "advance_days": 7, "fare": 5400.0, "collected_at": "2026-10-25T03:00:00+00:00", "error_code": None}
        basket = {"routes": [{"id": "DEL-BOM", "origin": "DEL", "destination": "BOM", "originCity": "Delhi", "destinationCity": "Mumbai", "trafficWeight": 1}]}
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "x" / "obs.json"
            store_file(path, basket, [row])
            store_file(path, basket, [row, {**row, "collected_at": "2026-10-26T03:00:00+00:00"}])
            self.assertEqual(len(json.loads(path.read_text())["obs"]), 2)


class Feed(unittest.TestCase):
    def test_keeps_only_valid_permitted_rows(self):
        text = (
            "route_id,airline_code,travel_date,advance_days,fare,collected_at\n"
            "DEL-BOM,6E,2026-11-01,7,5400,2026-10-25T03:00:00+00:00\n"  # ok
            "DEL-BOM,XX,2026-11-01,7,5400,2026-10-25T03:00:00+00:00\n"  # unknown airline
            "DEL-BOM,6E,2026-11-01,3,5400,2026-10-25T03:00:00+00:00\n"  # window not tracked
            "DEL-BOM,6E,2026-11-01,7,0,2026-10-25T03:00:00+00:00\n"  # bad fare
            "DEL-BOM,6E,2026-11-01,7,5400,2026-10-25T03:00:00\n"  # no timezone
        )
        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, encoding="utf-8") as f:
            f.write(text)
        rows = load_feed(f.name, {"DEL-BOM"}, "src-indigo")
        Path(f.name).unlink()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["observed_date"], "2026-10-25")
        self.assertEqual(rows[0]["source_id"], "src-indigo")
        self.assertEqual(rows[0]["status"], "success")


class RouteSelection(unittest.TestCase):
    def test_ranks_pairs_weights_and_direction(self):
        data = io.StringIO(
            "Year,Month,City1,City2,PaxToCity2,PaxFromCity2,FreightToCity2,FreightFromCity2,MailToCity2,MailFromCity2\n"
            "2026,07,MUMBAI (MUMBAI),DELHI,300,500,,,,\n"  # Delhi->Mumbai busier
            "2026,07,CHENNAI,DELHI,100,100,,,,\n"
            "2026,07,NOWHERE,DELHI,999,999,,,,\n"  # unmapped -> skipped
            "2024,01,CHENNAI,DELHI,9999,9999,,,,\n"  # outside window
        )
        out = select(csv.DictReader(data), top=2, months=12)
        self.assertEqual([r["id"] for r in out["routes"]], ["DEL-BOM", "MAA-DEL"])
        self.assertAlmostEqual(out["routes"][0]["trafficWeight"], 0.8)
        self.assertEqual(out["skippedUnmappedPairs"], ["DELHI-NOWHERE"])


if __name__ == "__main__":
    unittest.main()
