import json
import math
import unittest
from unittest import mock

import lambda_api


class SeriesTests(unittest.TestCase):
    def test_smps_defaults_to_total_concentration_and_applies_time_filter(self):
        silver = "\n".join([
            "Scan Number,DateTime Sample Start,Total Concentration (#/cm³),Detector Status",
            "1,6/10/2025 16:25:06,5497.34,1",
            "2,6/10/2025 17:25:06,4858.09,1",
        ])
        event = {
            "queryStringParameters": {
                "instrument": "SMPS",
                "start": "2025-10-06T17:00:00",
            }
        }

        with mock.patch.object(lambda_api, "get_silver_text", return_value=silver):
            result = lambda_api.get_series(event)

        payload = json.loads(result["body"])
        self.assertEqual(200, result["statusCode"])
        self.assertEqual("Total Concentration (#/cm³)", payload["measurement"])
        self.assertEqual(1, payload["plotted_rows"])
        self.assertEqual(4858.09, payload["series"][0]["v"])

    def test_smps_below_20_integrates_bin_overlap_and_skips_incomplete_scans(self):
        silver = "\n".join([
            "DateTime Sample Start,Total Concentration (#/cm³),18.77,19.46,20.17,20.91",
            "2026-12-08 10:04:00,100,64,128,3200,99999",
            "2026-12-08 10:05:00,200,64,,3200,99999",
            "2026-12-08 10:19:00,300,0,0,0,99999",
        ])
        measurement = lambda_api.SMPS_BELOW_20_NM
        event = {"queryStringParameters": {"instrument": "SMPS"}}
        hourly, quarter = {}, {}
        baseline = json.loads(lambda_api.get_series(
            event, silver_text=silver, materialized=hourly, quarter_hour=quarter)["body"])
        expected = 3 + 3200 * (math.log10(20 / 20.17) + 1 / 128)

        self.assertEqual("Total Concentration (#/cm³)", baseline["measurement"])
        self.assertEqual(200, baseline["series"][0]["v"])
        self.assertIn(measurement, baseline["measurements"])
        self.assertEqual(2, hourly[measurement]["payload"]["plotted_rows"])
        self.assertEqual(1, hourly[measurement]["payload"]["skipped_invalid_measurement"])
        self.assertEqual(round(expected / 2, 3), hourly[measurement]["payload"]["series"][0]["v"])
        self.assertEqual([round(expected, 3), 0], [p["v"] for p in quarter[measurement]["payload"]["series"]])
        for width, gold in ((60, hourly), (15, quarter)):
            event["queryStringParameters"].update(measurement=measurement, bucket_minutes=str(width))
            computed = json.loads(lambda_api.get_series(event, silver_text=silver)["body"])
            self.assertEqual(gold[measurement]["payload"], computed)

    def test_smps_below_20_is_unavailable_when_the_bin_grid_has_a_gap(self):
        columns = ["DateTime Sample Start", "Total Concentration (#/cm³)", "18.77", "20.17"]
        self.assertNotIn(lambda_api.SMPS_BELOW_20_NM,
                         lambda_api.series_measurement_options("SMPS", columns, columns[1:]))

    def test_smps_ambiguous_csv_date_is_day_first(self):
        parsed = lambda_api.datetime_for_instrument("SMPS", "11/08/2026 10:40:50")
        self.assertEqual((2026, 8, 11, 17, 40, 50), (
            parsed.year, parsed.month, parsed.day,
            parsed.hour, parsed.minute, parsed.second,
        ))

    def test_neph_reports_pm25_by_default_and_hides_raw_bscat(self):
        silver = "\n".join([
            "Date_Time,Raw Scat coefficient (10^-6 m^-1),BScat (10^-4 m^-1),PM2.5 (µg/m³)",
            "2026-09-17 13:13:50,8.174,0.08174,4.937764",
        ])

        with mock.patch.object(lambda_api, "get_silver_text", return_value=silver):
            result = lambda_api.get_series({
                "queryStringParameters": {"instrument": "NEPH-PM25"}
            })

        payload = json.loads(result["body"])
        self.assertEqual("PM2.5 (µg/m³)", payload["measurement"])
        self.assertNotIn(
            "Raw Scat coefficient (10^-6 m^-1)", payload["measurements"]
        )
        self.assertIn("BScat (10^-4 m^-1)", payload["measurements"])
        self.assertNotIn("Major State", payload["measurements"])
        self.assertNotIn("PC_minus_instrument_s", payload["measurements"])

    def test_no2_hhmmss_is_not_offered_as_a_measurement(self):
        silver = "\n".join([
            "HHMMSS,Concentration,Loss,Pressure,Temperature,Signal,Span,Status,"
            "LastBaseline,Timestamp,Instrument_Timestamp,PC_minus_instrument_s",
            "201311,10.255,1411.510,747.55,301.87,68031,1.3365,10104,"
            "1374.746,2026-10-07 20:13:11,2026-10-07 20:13:11,0",
        ])

        with mock.patch.object(lambda_api, "get_silver_text", return_value=silver):
            result = lambda_api.get_series({
                "queryStringParameters": {"instrument": "NO2-CAPS"}
            })

        payload = json.loads(result["body"])
        self.assertEqual("Concentration", payload["measurement"])
        self.assertNotIn("HHMMSS", payload["measurements"])

    def test_minute_buckets_are_utc_and_preserve_flyby_resolution(self):
        silver = "\n".join([
            "Date_Time,PM2.5 (µg/m³)",
            "2026-07-15 12:03:10,4.0",
            "2026-07-15 12:03:50,6.0",
            "2026-07-15 12:04:05,9.0",
        ])
        event = {"queryStringParameters": {
            "instrument": "NEPH-PM25",
            "measurement": "PM2.5 (µg/m³)",
            "bucket_minutes": "1",
        }}

        with mock.patch.object(lambda_api, "get_silver_text", return_value=silver):
            payload = json.loads(lambda_api.get_series(event)["body"])

        self.assertEqual(1, payload["bucket_minutes"])
        self.assertEqual("2026-07-15T19:03:00Z", payload["series"][0]["t"])
        self.assertEqual(5.0, payload["series"][0]["v"])
        self.assertEqual("2026-07-15T19:04:00Z", payload["series"][1]["t"])

    def test_invalid_bucket_minutes_is_rejected(self):
        silver = "Date_Time,PM2.5 (µg/m³)\n2026-07-15 12:03:10,4.0"
        with mock.patch.object(lambda_api, "get_silver_text", return_value=silver):
            result = lambda_api.get_series({"queryStringParameters": {
                "instrument": "NEPH-PM25",
                "bucket_minutes": "2",
            }})
        self.assertEqual(400, result["statusCode"])


if __name__ == "__main__":
    unittest.main()
