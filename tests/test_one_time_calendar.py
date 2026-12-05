import io
import unittest
from datetime import date, timedelta
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch
import flight_prices as fares
import one_time_fares as manual

DAY = date(2026, 12, 5)


class RecoveryTests(unittest.TestCase):
    def test_timeout_then_two_disjoint_45_day_windows(self):
        def sample(url, service):
            q = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
            a, b = map(date.fromisoformat, (q["date_range_start"], q["date_range_end"]))
            self.assertEqual((q["adults"], q["stops"], q["arrival_id"]), ("2", "1", "NGO"))
            self.assertIn("BR", q["include_airlines"].split(","))
            count = (b - a).days + 1
            if count > 45:
                raise fares.ServiceError("SerpApi 連線或讀取逾時")
            return {"search_metadata": {"status": "Success"}, "prices": [
                {"outbound_date": str(a + timedelta(days=n)), "price": 8000} for n in range(count)]}

        with patch.object(fares, "get_json", side_effect=sample) as api, patch("sys.stdout", new_callable=io.StringIO), patch("sys.stderr", new_callable=io.StringIO):
            result = manual.manual_calendar("out_ngo", "full_service", DAY, "unused")
        self.assertEqual(api.call_count, 3)
        self.assertEqual(sorted(result["prices"]), [str(DAY + timedelta(days=i)) for i in range(1, 91)])

    def test_does_not_retry_quota_error(self):
        with patch.object(fares, "get_json", side_effect=fares.ServiceError("SerpApi HTTP 429")) as api, patch("sys.stderr"):
            with self.assertRaisesRegex(fares.ServiceError, "HTTP 429"):
                manual.manual_calendar("out_ngo", "full_service", DAY, "unused")
        api.assert_called_once()

    def test_distinguishes_missing_prices_from_empty_results(self):
        for body, reason in [({"search_metadata": {"status": "Success"}}, "缺少價格清單"),
                             ({"error": "Google Flights Calendar hasn't returned any results for this query."}, "無結果")]:
            with patch.object(fares, "get_json", return_value=body), patch("sys.stderr"):
                with self.assertRaisesRegex(fares.ServiceError, reason):
                    fares.fetch_calendar("out_ngo", "full_service", DAY, "unused", raise_errors=True)
