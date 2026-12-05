"""Manual, non-scheduled report: eight rolling calendars, then exact quote checks."""
from datetime import date, datetime
from urllib.parse import urlencode

import flight_prices as fares


def verified_report(day, key):
    calendars = {}
    for category in fares.CLASSES:
        for leg in fares.LEGS:
            snapshot = fares.fetch_calendar(leg, category, day, key)
            if not snapshot:
                raise fares.ServiceError(f"{leg} {fares.CLASSES[category]} 日曆未取得，沒有送出")
            calendars[f"{leg}/{category}"] = snapshot

    rows = []
    checks = {}
    for index, (name, outbound, inbound) in enumerate(fares.ROUTES):
        for category in fares.CLASSES:
            choices, out_count, in_count = fares.calendar_choices(day, calendars, outbound, inbound, category)
            if (out_count, in_count) != (90, 95) or not choices:
                raise fares.ServiceError(f"{name} {fares.CLASSES[category]} 日曆覆蓋不足（去 {out_count}/90・回 {in_count}/95），沒有送出")
            estimate, leaving, returning = choices[0]
            selected = []
            for leg, travel_day in ((outbound, leaving), (inbound, returning)):
                k = leg, travel_day
                if k not in checks:
                    checks[k] = fares.fetch_leg(leg, date.fromisoformat(travel_day), key, refresh=True)
                selected.append(checks[k].get("fares", {}).get(category))
            if not all(selected):
                raise fares.ServiceError(f"{name} {fares.CLASSES[category]} 未找到兩段即時報價，沒有送出")
            actual = sum(leg["price"] for leg in selected)
            if actual > estimate + 1:
                raise fares.ServiceError(f"{name} {fares.CLASSES[category]} 的日曆估價低於即時報價，不能確認最低，沒有送出")
            rows.append({"route": index, "category": category, "departures": out_count, "returns": in_count,
                         "estimate": choices[0],
                         "confirmed": (actual, leaving, returning, str(day), *selected)})
            print(f"{name} {fares.CLASSES[category]}：日曆候選已核對航班與即時票價", flush=True)
    return {"rows": rows}


def main():
    token, recipients = fares.line_credentials()
    if len(recipients) != 2:
        raise fares.ServiceError("未設定第二位收件人，沒有送出")
    key = fares.required_secret("SERPAPI_KEY")
    quota_url = "https://serpapi.com/account.json?" + urlencode({"api_key": key})
    quota = fares.get_json(quota_url, "SerpApi quota").get("plan_searches_left")
    # Maximum 24 searches; keep 12 for the next two scheduled days.
    if type(quota) is not int or quota < 36:
        raise fares.ServiceError("剩餘方案額度不足或無法確認，未額外查價或送出")
    day = datetime.now(fares.TAIPEI).date()
    if day != date(2026, 12, 5):
        raise fares.ServiceError("今天的單次推播已到期，未查價、未送出")
    state = verified_report(day, key)
    text = fares.render("morning", day, state).replace("機票早報", "機票即時加查", 1)
    message = fares.render_flex("morning", day, state)
    if message:
        message["altText"] = message["altText"].replace("機票早報", "機票即時加查", 1)
        for card in message["contents"]["contents"]:
            label = card["header"]["contents"][0]
            label["text"] = label["text"].replace("機票早報", "機票即時加查", 1)
    fares.notify(day, "one-off-verified", text, token, recipients, flex_message=message)
    print("LINE 已接受單次即時機票報表。")


if __name__ == "__main__":
    try:
        main()
    except fares.ServiceError as exc:
        raise SystemExit(str(exc)) from None
