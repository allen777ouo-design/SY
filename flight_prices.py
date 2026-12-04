"""Query two-adult Google Flights fares and prepare the daily LINE reports."""

import argparse
import json
import os
import re
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

TAIPEI = ZoneInfo("Asia/Taipei")
LEGS = {
    "out_kix": ("TPE", "KIX"),
    "out_ngo": ("TPE", "NGO"),
    "in_kix": ("KIX", "TPE"),
    "in_ngo": ("NGO", "TPE"),
}
ROUTES = (
    ("桃園↔大阪（關西）", "out_kix", "in_kix"),
    ("桃園↔名古屋", "out_ngo", "in_ngo"),
    ("大阪進・名古屋出", "out_kix", "in_ngo"),
    ("名古屋進・大阪出", "out_ngo", "in_kix"),
)
CLASSES = {"low_cost": "廉航", "full_service": "傳統航空"}
AIRLINE_CODES = {
    "low_cost": set("5J 7C 9C AK BX D7 FD GK HB IT JQ LJ MM RS SL TR TW UO VJ VZ XJ Z2 ZE ZG".split()),
    "full_service": set("BR CI CX JL JX KE MH NH OZ PR SQ TG VN".split()),
}
SERPAPI_URL = "https://serpapi.com/search.json"
LINE_URL = "https://api.line.me/v2/bot/message/multicast"
LINE_USER_PATTERN = r"U[0-9a-f]{32}"


class ServiceError(Exception):
    """An error whose message can be logged without credentials or response data."""


def plan(travel_day):
    """Pick one departure offset and one stay length from the 540 combinations."""
    length_index, departure_index = divmod(travel_day.toordinal() % 540, 90)
    departure = travel_day + timedelta(days=departure_index + 1)
    return departure, departure + timedelta(days=5 + length_index)


def get_json(request, service):
    try:
        with urlopen(request, timeout=30) as response:
            payload = json.load(response)
    except HTTPError as error:
        raise ServiceError(f"{service} HTTP {error.code}") from None
    except (URLError, TimeoutError, OSError, ValueError):
        raise ServiceError(f"{service} 連線失敗或回應格式錯誤") from None
    if not isinstance(payload, dict):
        raise ServiceError(f"{service} 回應格式錯誤")
    return payload


def fare_baggage(offer, flight):
    notes = []
    for item in [*(offer.get("extensions") or []), *(flight.get("extensions") or [])]:
        if isinstance(item, str) and re.search(r"carry.on bag|checked bag|baggage", item, re.I):
            note = " ".join(item.split())
            if len(note) <= 80 and note not in notes:
                notes.append(note)
    return "；".join(notes[:2]) or "未提供，請查票價明細"


def parse_fares(payload, origin, destination, flight_day, preferred):
    status = payload.get("search_metadata", {}).get("status")
    error = payload.get("error")
    if isinstance(error, str) and error.rstrip(".") in {
        "Google Flights hasn't returned any results for this query",
        "Google Flights didn't return any results for this query",
    }:
        return {}
    if error or status != "Success":
        raise ServiceError("SerpApi 查詢未成功")
    if not {"best_flights", "other_flights"}.intersection(payload):
        raise ServiceError("SerpApi 缺少航班結果欄位")

    minima = {}
    offers = [*payload.get("best_flights", []), *payload.get("other_flights", [])]
    for offer in offers:
        flights = offer.get("flights", [])
        price = offer.get("price")
        if len(flights) != 1 or offer.get("layovers") or type(price) is not int or price <= 0:
            continue
        flight = flights[0]
        departure = flight.get("departure_airport", {})
        arrival = flight.get("arrival_airport", {})
        flight_number = flight.get("flight_number", "").strip()
        number = re.fullmatch(r"([A-Z0-9]{2}) *[0-9]{1,4}[A-Z]?", flight_number)
        if (
            departure.get("id") != origin
            or arrival.get("id") != destination
            or departure.get("time", "").split(" ")[0] != flight_day.isoformat()
            or not number
        ):
            continue
        for category, codes in AIRLINE_CODES.items():
            if number[1] not in codes or (category in preferred and flight_number != preferred[category]):
                continue
            if category not in minima or price < minima[category]["price"]:
                minima[category] = {
                    "price": price,
                    "flight": flight_number,
                    "baggage": fare_baggage(offer, flight),
                }
    return minima


def fetch_leg(key, flight_day, api_key, *, refresh, preferred=None):
    origin, destination = LEGS[key]
    query = {
        "engine": "google_flights",
        "departure_id": origin,
        "arrival_id": destination,
        "outbound_date": flight_day.isoformat(),
        "type": 2,
        "stops": 1,
        "travel_class": 1,
        "adults": 2,
        "currency": "TWD",
        "hl": "en",
        "gl": "tw",
        "api_key": api_key,
    }
    if refresh:
        query["no_cache"] = "true"
    try:
        payload = get_json(f"{SERPAPI_URL}?{urlencode(query)}", "SerpApi")
        return {"fares": parse_fares(payload, origin, destination, flight_day, preferred or {})}
    except (ServiceError, AttributeError, TypeError, KeyError) as error:
        message = str(error) if isinstance(error, ServiceError) else "SerpApi 回應格式錯誤"
        print(f"{origin}–{destination}：{message}", file=sys.stderr)
        return {"error": message, "fares": {}}


def total(legs, outbound, inbound, category):
    first = legs.get(outbound, {}).get("fares", {}).get(category)
    second = legs.get(inbound, {}).get("fares", {}).get(category)
    return first["price"] + second["price"] if first and second else None


def cheapest_route(legs):
    candidates = []
    for route_index, (_, outbound, inbound) in enumerate(ROUTES):
        for category in CLASSES:
            price = total(legs, outbound, inbound, category)
            if price is not None:
                candidates.append((price, route_index))
    return min(candidates)[1] if candidates else None


def google_flights_link(origin, destination, flight_day):
    search = f"{origin} to {destination} {flight_day} nonstop one way 2 adults economy"
    return f"https://www.google.com/travel/flights?{urlencode({'q': search, 'curr': 'TWD', 'hl': 'zh-TW'})}"


def morning_quote(day, key):
    departure, returning = plan(day)
    legs = {
        leg: fetch_leg(leg, departure if leg.startswith("out_") else returning, key, refresh=False)
        for leg in LEGS
    }
    return {"day": day.isoformat(), "departure": departure.isoformat(), "return": returning.isoformat(), "legs": legs}


def evening_quote(day, key, morning):
    if not morning or morning["day"] != day.isoformat():
        return None, None, {}
    selected = cheapest_route(morning["legs"])
    fresh = {}
    if selected is not None:
        _, outbound, inbound = ROUTES[selected]
        categories = [
            category for category in CLASSES
            if total(morning["legs"], outbound, inbound, category) is not None
        ]
        for leg, field in ((outbound, "departure"), (inbound, "return")):
            preferred = {category: morning["legs"][leg]["fares"][category]["flight"] for category in categories}
            fresh[leg] = fetch_leg(leg, date.fromisoformat(morning[field]), key, refresh=True, preferred=preferred)
    return morning, selected, fresh


def render(mode, day, morning, selected=None, fresh=None):
    header = f"✈️ 台日機票{'早報' if mode == 'morning' else '晚報'}｜{day}"
    if morning is None:
        return f"{header}\n找不到今天的早報紀錄，今晚沒有複查。"
    departure, returning = morning["departure"], morning["return"]
    nights = (date.fromisoformat(returning) - date.fromisoformat(departure)).days
    lines = [header, f"{departure} 出發／{returning} 回程（停留 {nights} 天）",
             "兩位成人・經濟艙・直飛。金額為兩張分開買的單程票之兩人含稅合計，行李費以票價明細為準。"]
    if mode == "evening" and selected is None:
        lines.append("早報沒有可複查的完整票價，今晚未查價。")
    references = {leg: index for index, leg in enumerate(LEGS, 1)}
    used_links = set()
    for index, (name, outbound, inbound) in enumerate(ROUTES):
        results = morning["legs"]
        if mode == "morning":
            label = "早上查價"
        elif index == selected and not any(result.get("error") for result in fresh.values()):
            results, label = fresh, "晚上重新查價"
        elif index == selected:
            label = "晚上複查未完成，以下為早報"
            lines.append("複查問題：" + "、".join(
                f"{'→'.join(LEGS[leg])} {result['error']}"
                for leg, result in fresh.items() if "error" in result
            ))
        else:
            label = "早報價格，晚上未重查"
        lines.append(f"\n{name}｜{label}")
        for category, title in CLASSES.items():
            price = total(results, outbound, inbound, category)
            if price is None:
                if any("error" in results.get(leg, {}) for leg in (outbound, inbound)):
                    lines.append(f"{title}｜查詢未完成，無法確認價格")
                elif index == selected and total(morning["legs"], outbound, inbound, category) is not None:
                    lines.append(f"{title}｜晚上未再找到早報班次的兩段報價")
                else:
                    lines.append(f"{title}｜本次未找到兩段都有報價的組合")
                continue
            first = results[outbound]["fares"][category]
            second = results[inbound]["fares"][category]
            lines.append(f"{title}｜NT$ {price:,}｜分開購買")
            lines.append(f"去 {first['flight']}：{first['baggage']}〔{references[outbound]}〕")
            lines.append(f"回 {second['flight']}：{second['baggage']}〔{references[inbound]}〕")
            used_links.update((outbound, inbound))
    if used_links:
        lines.append("\n查價連結（票價可能變動）")
        for key, (origin, destination) in LEGS.items():
            if key in used_links:
                flight_day = departure if key.startswith("out_") else returning
                lines.append(f"〔{references[key]}〕{origin}→{destination} {google_flights_link(origin, destination, flight_day)}")
    return "\n".join(lines)


def required_secret(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise ServiceError(f"缺少 GitHub Actions secret：{name}")
    return value


def line_credentials():
    token = required_secret("LINE_CHANNEL_ACCESS_TOKEN")
    recipients = [required_secret("LINE_USER_ID")]
    if second := os.environ.get("LINE_USER_ID_2", "").strip():
        recipients.append(second)
    if any(not re.fullmatch(LINE_USER_PATTERN, recipient) for recipient in recipients):
        raise ServiceError("LINE_USER_ID 或 LINE_USER_ID_2 格式不符")
    if len(set(recipients)) != len(recipients):
        raise ServiceError("LINE_USER_ID 與 LINE_USER_ID_2 必須是不同收件人")
    return token, recipients


def notify(day, mode, message, token, recipients):
    if len(message.encode("utf-16-le")) // 2 > 5000:
        raise ServiceError("LINE 報告超過 5000 字，未送出")
    single = len(recipients) == 1
    url = LINE_URL.replace("/multicast", "/push") if single else LINE_URL
    body = {"to": recipients[0] if single else recipients, "messages": [{"type": "text", "text": message}]}
    retry_key = uuid5(NAMESPACE_URL, f"{os.environ.get('GITHUB_REPOSITORY', 'SY')}/flights/{day}/{mode}")
    request = Request(
        url, json.dumps(body).encode(),
        {"Content-Type": "application/json", "Authorization": f"Bearer {token}",
         "X-Line-Retry-Key": str(retry_key)},
        method="POST",
    )
    try:
        with urlopen(request, timeout=30) as response:
            if response.status != 200:
                raise ServiceError(f"LINE HTTP {response.status}")
    except HTTPError as error:
        if error.code != 409 or not error.headers.get("X-Line-Accepted-Request-Id"):
            raise ServiceError(f"LINE HTTP {error.code}") from None
    except (URLError, TimeoutError, OSError):
        raise ServiceError("LINE 連線失敗，無法確認是否送達") from None


def schedule_slot(schedule, now):
    clock = now.time()
    if schedule == "45 23 * * *" and time(7, 45) <= clock < time(19, 45):
        return "morning"
    if schedule == "45 11 * * *" and clock >= time(19, 45):
        return "evening"
    return ""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    tasks = parser.add_subparsers(dest="action", required=True)
    tasks.add_parser("preflight")
    tasks.add_parser("slot")
    for command in ("quote", "notify"):
        task = tasks.add_parser(command)
        task.add_argument("mode", choices=("morning", "evening"))
        task.add_argument("day", type=date.fromisoformat)
        task.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()

    if args.action == "slot":
        now = datetime.now(TAIPEI)
        mode = schedule_slot(os.environ.get("GITHUB_EVENT_SCHEDULE", ""), now)
        if mode:
            print(f"day={now.date()}\nmode={mode}")
        return
    if args.action == "preflight":
        names = ("SERPAPI_KEY", "LINE_CHANNEL_ACCESS_TOKEN", "LINE_USER_ID")
        missing = [name for name in names if not os.environ.get(name, "").strip()]
        if missing:
            raise ServiceError("缺少 GitHub Actions secrets：" + "、".join(missing))
        line_credentials()
        return

    state = args.directory / "morning.json"
    report = args.directory / "report.txt"
    if args.action == "notify":
        notify(args.day, args.mode, report.read_text(encoding="utf-8"), *line_credentials())
        print("LINE 已接受報表。")
        return

    key = required_secret("SERPAPI_KEY")
    args.directory.mkdir(parents=True, exist_ok=True)
    if args.mode == "morning":
        morning = morning_quote(args.day, key)
        state.write_text(json.dumps(morning, ensure_ascii=False), encoding="utf-8")
        message = render(args.mode, args.day, morning)
    else:
        morning = json.loads(state.read_text(encoding="utf-8")) if state.is_file() else None
        message = render(args.mode, args.day, *evening_quote(args.day, key, morning))
    report.write_text(message, encoding="utf-8")
    print(message)


if __name__ == "__main__":
    try:
        main()
    except ServiceError as error:
        sys.exit(str(error))
