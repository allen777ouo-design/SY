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
    def test_rotation_covers_every_offset_and_stay(self):
        dates = set()
        for offset in range(540):
            today = DAY + timedelta(days=offset)
            leaving, returning = app.plan(today)
            dates.add(((leaving - today).days, (returning - leaving).days))
        self.assertEqual(dates, {(i, j) for i in range(1, 91) for j in range(5, 11)})

    def test_morning_uses_four_queries_and_ranks_eight_combinations(self):
        def sample(url, service):
            params = parse_qs(urlsplit(url).query)
            expected = {
                "engine": "google_flights", "type": "2", "stops": "1",
                "travel_class": "1", "adults": "2", "currency": "TWD",
            }
            for parameter, value in expected.items():
                self.assertEqual(params[parameter], [value])
            self.assertNotIn("no_cache", params)
            origin, destination, outbound = (
                params[key][0] for key in ("departure_id", "arrival_id", "outbound_date")
            )
            connecting = offer(origin, destination, outbound, "MM 998", 40)
            connecting["flights"].append(connecting["flights"][0])
            return response(
                offer(origin, destination, outbound, "MM 900", 4000),
                offer(origin, destination, outbound, "IT 200", 3000),
                offer(origin, destination, outbound, "BR 100", 6000, notes=["Checked bag included"]),
                offer(origin, destination, DAY, "IT 299", 20),
                offer(origin, destination, outbound, "XX 999", 30),
                connecting,
            )

        with patch.object(app, "get_json", side_effect=sample) as search:
            morning = app.morning_quote(DAY, "unused-test-value")
        self.assertEqual(search.call_count, 4)
        queries = [parse_qs(urlsplit(call.args[0]).query) for call in search.call_args_list]
        self.assertEqual(
            {(query["departure_id"][0], query["arrival_id"][0]) for query in queries},
            set(app.LEGS.values()),
        )
        for query in queries:
            expected_day = morning["departure"] if query["departure_id"] == ["TPE"] else morning["return"]
            self.assertEqual(query["outbound_date"], [expected_day])
        report = app.render("morning", DAY, morning)
        self.assertEqual(report.count("分開購買"), 8)
        self.assertEqual(report.count("NT$ 6,000"), 4)
        self.assertEqual(report.count("NT$ 12,000"), 4)
        self.assertEqual(report.count("https://www.google.com/travel/flights?"), 4)
        self.assertIn("Checked bag included", report)
        self.assertIn("未提供，請查票價明細", report)
        self.assertLessEqual(len(report.encode("utf-16-le")) // 2, 5000)

    def test_evening_rechecks_exact_cheapest_open_jaw_flights_in_two_queries(self):
        leaving, returning = app.plan(DAY)
        scores = {"out_kix": 1000, "out_ngo": 5000, "in_kix": 6000, "in_ngo": 2000}

        def morning_leg(key, *args, **kwargs):
            return {"fares": {"low_cost": {"price": scores[key], "flight": "IT 200", "baggage": "未提供"}}}

        def evening_response(url, service):
            params = parse_qs(urlsplit(url).query)
            self.assertEqual(params["no_cache"], ["true"])
            origin, destination, day = (
                params[key][0] for key in ("departure_id", "arrival_id", "outbound_date")
            )
            return response(offer(origin, destination, day, "IT 999", 100),
                            offer(origin, destination, day, "IT 200", 2500))

        with patch.object(app, "fetch_leg", side_effect=morning_leg):
            morning = app.morning_quote(DAY, "unused")
        with patch.object(app, "get_json", side_effect=evening_response) as search:
            args = app.evening_quote(DAY, "unused", morning)
        self.assertEqual(search.call_count, 2)
        queries = [parse_qs(urlsplit(call.args[0]).query) for call in search.call_args_list]
        self.assertEqual(
            [(q["departure_id"][0], q["arrival_id"][0], q["outbound_date"][0]) for q in queries],
            [("TPE", "KIX", str(leaving)), ("NGO", "TPE", str(returning))],
        )
        report = app.render("evening", DAY, *args)
        self.assertIn("大阪進・名古屋出｜晚上重新查價", report)
        self.assertIn("NT$ 5,000", report)
        self.assertIn("早報價格，晚上未重查", report)
        self.assertNotIn("IT 999", report)

        fresh = {"out_kix": {"fares": {}}, "in_ngo": args[2]["in_ngo"]}
        self.assertIn("晚上未再找到早報班次", app.render("evening", DAY, morning, 2, fresh))
        fresh["out_kix"]["error"] = "SerpApi HTTP 429"
        failed = app.render("evening", DAY, morning, 2, fresh)
        self.assertIn("晚上複查未完成", failed)
        self.assertIn("NT$ 3,000", failed)

    def test_missing_morning_skips_queries(self):
        with patch.object(app, "get_json") as search:
            for state in (None, {"day": "2026-12-04"}, {
                "day": str(DAY), "departure": "2026-12-09", "return": "2026-12-14", "legs": {},
            }):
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
            with self.assertRaisesRegex(app.ServiceError, "LINE_USER_ID_2"):
                app.line_credentials()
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
