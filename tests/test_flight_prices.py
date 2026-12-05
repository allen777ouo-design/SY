import json
import unittest
from datetime import date, datetime, timedelta
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock, patch

import flight_prices as app

DAY = date(2026, 12, 5)
USER_IDS = ["U" + char * 32 for char in "ab"]


def offer(origin, destination, day, number, price, *, notes=()):
    return {
        "price": price,
        "flights": [{
            "departure_airport": {"id": origin, "time": f"{day} 09:00"},
            "arrival_airport": {"id": destination},
            "flight_number": number,
            "airline": "Sample Airline",
            "extensions": list(notes),
        }],
    }


def response(*offers):
    return {
        "search_metadata": {"status": "Success"},
        "best_flights": list(offers[:1]),
        "other_flights": list(offers[1:]),
    }


class FlightPricesTests(unittest.TestCase):
    def test_calendar_pairs_whole_window_and_all_stay_lengths(self):
        days = {str(DAY + timedelta(days=i)): 7000 for i in range(1, 101)}
        calendars = {"out_kix/low_cost": {"day": str(DAY), "prices": days},
                     "in_kix/low_cost": {"day": str(DAY), "prices": days}}
        pairs, out_days, in_days = app.calendar_choices(DAY, calendars, "out_kix", "in_kix", "low_cost")
        self.assertEqual((len(pairs), out_days, in_days), (540, 90, 95))
        self.assertIn((14000, str(DAY + timedelta(days=90)), str(DAY + timedelta(days=100))), pairs)

    def test_four_days_populate_eight_series_under_daily_cap(self):
        def sample(url, service):
            q = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
            self.assertEqual((q["stops"], q["adults"], q["currency"]), ("1", "2", "TWD"))
            orig, dest = q["departure_id"], q["arrival_id"]
            if q["engine"] == "google_flights_calendar":
                allowed = q["include_airlines"].split(",")
                self.assertNotEqual("IT" in allowed, "BR" in allowed)
                start, end = map(date.fromisoformat, (q["date_range_start"], q["date_range_end"]))
                self.assertEqual((end - start).days + 1, 93 if orig == "TPE" else 103)
                return {"search_metadata": {"status": "Success"}, "prices": [
                    {"outbound_date": str(start + timedelta(days=i)), "price": 6000 if "IT" in allowed else 9000}
                    for i in range((end - start).days + 1)
                ]}
            return response(offer(orig, dest, q["outbound_date"], "IT 200", 6000),
                            offer(orig, dest, q["outbound_date"], "BR 200", 9000))

        state = None
        with patch.object(app, "get_json", side_effect=sample) as search:
            for offset in range(4):
                search.reset_mock()
                day = DAY + timedelta(days=offset)
                state = app.morning_quote(day, "unused", state)
                self.assertIn(search.call_count, (2, 4))
            self.assertEqual(len(state["calendars"]), 8)
            self.assertTrue(all(row["estimate"] for row in state["rows"]))
            self.assertTrue(all(row["departures"] == 90 and row["returns"] == 95 for row in state["rows"]))
            report = app.render("morning", day, state)
            self.assertIn("日曆最低估價", report)
            self.assertIn("09:00 Sample Airline", report)
            self.assertIn("www.google.com/travel/flights?", report)
            self.assertLessEqual(len(report.encode("utf-16-le")) // 2, 5000)
            search.reset_mock()
            result = app.evening_quote(day, "unused", state)
            self.assertEqual(search.call_count, 2)
            self.assertIn("晚間已複查原班次", app.render("evening", day, *result))
            for call in search.call_args_list:
                self.assertEqual(parse_qs(urlsplit(call.args[0]).query)["no_cache"], ["true"])

    def test_detail_requires_nonstop_and_departure_time(self):
        bad = offer("TPE", "KIX", DAY, "IT 299", 1)
        bad["flights"][0]["departure_airport"]["time"] = str(DAY)
        connecting = offer("TPE", "KIX", DAY, "IT 899", 2)
        connecting["flights"].append(connecting["flights"][0])
        valid = offer("TPE", "KIX", DAY, "IT 206", 5000, notes=["Checked bag included"])
        fares = app.parse_fares(response(bad, connecting, valid), "TPE", "KIX", DAY, {})
        self.assertEqual(fares["low_cost"]["flight"], "IT 206")
        self.assertEqual(fares["low_cost"]["departure_time"], "09:00")
        self.assertEqual(fares["low_cost"]["airline"], "Sample Airline")

    def test_missing_or_old_morning_skips_queries(self):
        with patch.object(app, "get_json") as search:
            for state in (None, {"day": "2026-12-04"}, {"day": str(DAY), "legs": {}}):
                report = app.render("evening", DAY, *app.evening_quote(DAY, "unused", state))
                self.assertIn("晚", report)
                self.assertNotIn("NT$", report)
        search.assert_not_called()

    def test_search_failure_is_distinct_from_empty_airfares(self):
        with patch.object(app, "get_json", return_value={
            "search_metadata": {"status": "Error"},
            "error": "Google Flights hasn't returned any results for this query.",
        }):
            self.assertEqual(app.fetch_leg("out_kix", DAY, "unused", refresh=False), {"fares": {}})
        with patch.object(app, "urlopen", side_effect=URLError("test credential must not appear")):
            with patch("sys.stderr"):
                result = app.fetch_leg("out_kix", DAY, "unused", refresh=False)
        self.assertIn("error", result)
        self.assertNotIn("test credential", result["error"])

    def test_line_request_sent_once_to_two_recipients_and_reuses_retry_key(self):
        mock_response = Mock(status=200)
        with patch.object(app, "urlopen") as network:
            network.return_value.__enter__.return_value = mock_response
            app.notify(DAY, "evening", "offline test", "unused-test-token", USER_IDS)
        network.assert_called_once()
        request = network.call_args.args[0]
        self.assertEqual(request.full_url, app.LINE_URL)
        self.assertEqual(request.method, "POST")
        self.assertEqual(json.loads(request.data), {
            "to": USER_IDS, "messages": [{"type": "text", "text": "offline test"}],
        })
        accepted = HTTPError(app.LINE_URL, 409, "Duplicate", {"X-Line-Accepted-Request-Id": "test"}, None)
        with patch.object(app, "urlopen", side_effect=accepted) as network:
            app.notify(DAY, "evening", "offline test", "unused-test-token", USER_IDS)
        self.assertEqual(network.call_args.args[0].headers["X-line-retry-key"], request.headers["X-line-retry-key"])

    def test_line_requires_two_distinct_ids(self):
        env = {"LINE_CHANNEL_ACCESS_TOKEN": "unused-test-token", "LINE_USER_ID": USER_IDS[0]}
        with patch.dict("os.environ", env, clear=True):
            self.assertEqual(app.line_credentials()[1], [USER_IDS[0]])
            with patch.dict("os.environ", {"LINE_USER_ID_2": USER_IDS[0]}):
                with self.assertRaisesRegex(app.ServiceError, "不同收件人"):
                    app.line_credentials()

    def test_taipei_slot_uses_the_cron_event_and_skips_expired_windows(self):
        def local(hour, minute):
            return datetime.combine(DAY, datetime.min.time(), app.TAIPEI).replace(hour=hour, minute=minute)

        self.assertEqual(app.schedule_slot("45 23 * * *", local(7, 45)), "morning")
        self.assertEqual(app.schedule_slot("45 11 * * *", local(19, 45)), "evening")
        self.assertEqual(app.schedule_slot("45 23 * * *", local(19, 45)), "")
        self.assertEqual(app.schedule_slot("45 11 * * *", local(0, 5)), "")


if __name__ == "__main__":
    unittest.main()
