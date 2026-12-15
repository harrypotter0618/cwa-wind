import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("forecast_app", ROOT / "wrf3km-api/app.py")
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)

GPX = b"""<gpx><trk><trkseg>
<trkpt lat="24" lon="120"><ele>20</ele></trkpt>
<trkpt lat="24" lon="120.04"><ele>105</ele></trkpt>
<trkpt lat="24" lon="120.08"><ele>170</ele></trkpt>
</trkseg></trk></gpx>"""
DEPARTURE = "2026-12-15T05:50:00+08:00"


class ForecastRecalculationTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(api.app)
        self.init = api.parse_departure("2026-12-15T00:00:00+08:00")

    def forecast_field(self, fh, coords, init, gridmap):
        count = len(coords)
        return {
            "matches_expected_cycle": True,
            "matches_latest_cycle": True,
            "temperature_c": [20 + fh] * count,
            "u": {"values": [-fh / 3] * count, "points": [[{"distance_km": 0.4}]] * count},
            "v": {"values": [0] * count},
        }

    def update_forecast(self, gpx=GPX, **settings):
        with (
            patch.object(api, "_probe_remote_grib_meta", return_value={"init_epoch": self.init}),
            patch.object(api, "get_grid_mappings", return_value=None),
            patch.object(api, "load_uv_many_for_cycle", side_effect=self.forecast_field),
        ):
            return self.client.post("/route-forecast-upload", files={"file": ("ride.gpx", gpx)}, data={
                "departure": DEPARTURE, "retain_forecast": "true",
                "rest_points": json.dumps([{"km": 4, "minutes": 15, "name": "補給"}]),
                **settings,
            })

    def test_new_power_reuses_same_cycle_and_retimes_rest_and_wind(self):
        first = self.update_forecast(power_mode="true")
        self.assertEqual(first.status_code, 200, first.text)
        first = first.json()
        token = first["forecast_session"]
        self.assertEqual(first["ride"]["power_model"], {"power_w": 160, "cda": 0.38, "mass_kg": 94})
        self.assertGreater(len(first["elevation_profile"]), len(first["samples"]))

        with (
            patch.object(api, "_probe_remote_grib_meta", side_effect=AssertionError("remote cycle probe")),
            patch.object(api, "load_uv_many_for_cycle", side_effect=AssertionError("weather download")),
            patch.object(api, "build_uv10_cache", side_effect=AssertionError("weather cache rebuild")),
        ):
            result = self.client.post("/route-recalculate", data={
                "forecast_session": token, "power_mode": "true", "power_w": 125,
            })

        self.assertEqual(result.status_code, 200, result.text)
        after = result.json()
        self.assertEqual(after["forecast_session"], token)
        self.assertEqual(after["model_cycle"], first["model_cycle"])
        self.assertEqual(after["ride"]["power_model"], {"power_w": 125, "cda": 0.38, "mass_kg": 94})
        self.assertGreater(after["ride"]["estimated_arrival_taipei"], first["ride"]["estimated_arrival_taipei"])
        self.assertGreater(after["ride"]["rest_points"][0]["arrival_taipei"],
                           first["ride"]["rest_points"][0]["arrival_taipei"])
        self.assertEqual(after["ride"]["rest_minutes"], 15)
        self.assertGreater(after["samples"][-1]["headwind_mps"], first["samples"][-1]["headwind_mps"])
        self.assertGreater(after["samples"][-1]["wind_delay_minutes"], 0)
        self.assertGreater(after["samples"][-1]["calm_speed_kmh"],
                           after["samples"][-1]["estimated_speed_kmh"])

    def test_long_ride_uses_native_weather_spacing_without_prefetching_cold_hours(self):
        route = api.parse_gpx((ROOT / "ride-api/routes/current.gpx").read_bytes())
        with (
            patch.object(api, "load_current_route", return_value={"route": route, "source": "test"}),
            patch.object(api, "_probe_remote_grib_meta", return_value={"init_epoch": self.init}) as probe,
            patch.object(api, "get_grid_mappings", return_value=None) as mappings,
            patch.object(api, "saved_uv_for_cycle", return_value=None),
            patch.object(api, "load_uv_many_for_cycle", side_effect=self.forecast_field) as load_fields,
        ):
            response = self.client.get("/route-forecast", params={
                "departure": DEPARTURE, "retain_forecast": "true",
                "speed_kmh": 25, "step_km": 10, "end_km": 165,
            })
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        counters = result["performance"]
        self.assertGreater(counters["terrain_sample_points"], 650)
        self.assertLess(counters["weather_sample_points"], 75)
        self.assertEqual(len(mappings.call_args.args[0]), counters["weather_sample_points"])
        self.assertEqual(result["summary"]["samples_available"], 18)
        self.assertEqual(result["saved_forecast_hours"], [0, 6, 12, 18])
        self.assertEqual([call.args[0] for call in load_fields.call_args_list], [0, 6, 12, 18])
        self.assertNotIn(24, [call.args[0] for call in probe.call_args_list])

    def test_expired_snapshot_requires_explicit_update(self):
        response = self.client.post("/route-recalculate", data={"forecast_session": "a" * 32})
        self.assertEqual(response.status_code, 410)
        self.assertEqual(response.json()["detail"]["code"], "FORECAST_SESSION_EXPIRED")

    def test_outside_saved_hours_keeps_the_same_snapshot(self):
        gpx = GPX.replace(b'lon="120.08"', b'lon="122.08"')
        first = self.update_forecast(gpx, speed_kmh=55)
        self.assertEqual(first.status_code, 200, first.text)
        token = first.json()["forecast_session"]
        with patch.object(api, "_probe_remote_grib_meta", side_effect=AssertionError("remote cycle probe")):
            slower = self.client.post("/route-recalculate", data={
                "forecast_session": token, "speed_kmh": 8,
            })
            same = self.client.post("/route-recalculate", data={
                "forecast_session": token, "speed_kmh": 55,
            })
        self.assertEqual(slower.status_code, 409, slower.text)
        self.assertEqual(slower.json()["detail"]["forecast_session"], token)
        self.assertEqual(same.status_code, 200, same.text)

    def test_gpx_without_elevation_falls_back_to_fixed_speed(self):
        gpx = GPX.replace(b"<ele>20</ele>", b"")
        response = self.update_forecast(gpx, power_mode="true", speed_kmh=20)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["ride"]["elevation_missing"])
        self.assertIsNone(response.json()["ride"]["power_model"])


if __name__ == "__main__":
    unittest.main()
