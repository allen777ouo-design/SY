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


def get_json(request, service):
    try:
        with urlopen(request, timeout=30) as response:
            payload = json.load(response)
    except HTTPError as error:
        raise ServiceError(f"{service} HTTP {error.code}") from None
    except TimeoutError:
        raise ServiceError(f"{service} 連線或讀取逾時") from None
    except URLError as error:
        reason = "連線或讀取逾時" if isinstance(error.reason, TimeoutError) else "連線失敗"
        raise ServiceError(f"{service} {reason}") from None
    except OSError:
        raise ServiceError(f"{service} 連線失敗") from None
    except ValueError:
        raise ServiceError(f"{service} 回應不是有效 JSON") from None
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
        local_time = re.fullmatch(r"(\d{4}-\d\d-\d\d) ([0-2]\d:[0-5]\d)", departure.get("time", ""))
        airline = " ".join(str(flight.get("airline") or "").split())[:70]
        if (
            departure.get("id") != origin
            or arrival.get("id") != destination
            or not local_time or local_time[1] != flight_day.isoformat() or not airline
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
                    "airline": airline,
                    "departure_time": local_time[2],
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


def fetch_calendar(leg, category, day, key, *, start=None, end=None, raise_errors=False):
    origin, destination = LEGS[leg]
    start = start or day + timedelta(days=1)
    # Three extra days keep the rolling window populated between scheduled refreshes.
    end = end or day + timedelta(days=93 if leg.startswith("out_") else 103)
    params = {
        "engine": "google_flights_calendar", "departure_id": origin,
        "arrival_id": destination, "date_range_start": str(start), "date_range_end": str(end),
        "type": 2, "stops": 1, "adults": 2, "travel_class": 1,
        "currency": "TWD", "gl": "tw", "hl": "en",
        "include_airlines": ",".join(sorted(AIRLINE_CODES[category])), "api_key": key,
    }
    try:
        data = get_json(f"{SERPAPI_URL}?{urlencode(params)}", "SerpApi")
        error = data.get("error")
        if isinstance(error, str) and ("hasn\'t returned any results" in error or "didn\'t return any results" in error):
            raise ServiceError("供應商回傳無結果")
        if error or data.get("search_metadata", {}).get("status") != "Success":
            raise ServiceError("供應商回傳查詢失敗")
        if not isinstance(data.get("prices"), list):
            raise ServiceError("供應商回傳格式不符（缺少價格清單）")
        table = {}
        for row in data["prices"]:
            price = row.get("price")
            d = date.fromisoformat(row["outbound_date"])
            if start <= d <= end and type(price) is int and price > 0:
                table[str(d)] = min(price, table.get(str(d), price))
        return {"day": str(day), "prices": table}
    except (ServiceError, KeyError, TypeError, AttributeError, ValueError) as exc:
        reason = str(exc) if isinstance(exc, ServiceError) else "供應商回傳格式不符（日期或價格欄）"
        message = f"{origin}–{destination} {CLASSES[category]}（{start}～{end}）：{reason}"
        print(message, file=sys.stderr)
        if raise_errors:
            raise ServiceError(message) from None
        return None


def recent(snapshot, day, age=7):
    return snapshot and date.fromisoformat(snapshot["day"]) >= day - timedelta(days=age)


def calendar_choices(day, calendars, outbound, inbound, category):
    left = calendars.get(f"{outbound}/{category}")
    right = calendars.get(f"{inbound}/{category}")
    if not recent(left, day) or not recent(right, day):
        return [], 0, 0
    start, end = day + timedelta(days=1), day + timedelta(days=90)
    left_days = {d: p for d, p in left["prices"].items() if str(start) <= d <= str(end)}
    right_days = {d: p for d, p in right["prices"].items()
                  if str(start + timedelta(days=5)) <= d <= str(end + timedelta(days=10))}
    matches = []
    for leaving, first in left_days.items():
        for stay in range(5, 11):
            returning = str(date.fromisoformat(leaving) + timedelta(days=stay))
            if returning in right_days:
                matches.append((first + right_days[returning], leaving, returning))
    return sorted(matches), len(left_days), len(right_days)


def morning_quote(day, key, previous=None):
    previous = previous if previous and previous.get("schema") == 2 else {}
    calendars = {k: v for k, v in previous.get("calendars", {}).items() if recent(v, day)}
    details = {k: v for k, v in previous.get("details", {}).items() if recent(v, day)}
    tried = {k: v for k, v in previous.get("tried", {}).items() if recent({"day": v}, day)}
    # Oldest-attempt-first prevents failing routes from starving the other calendars.
    series = [(leg, cat) for cat in CLASSES for leg in LEGS]
    for leg, cat in sorted(series, key=lambda x: tried.get("/".join(x), ""))[:2]:
        k = f"{leg}/{cat}"
        tried[k] = str(day)
        if snapshot := fetch_calendar(leg, cat, day, key):
            calendars[k] = snapshot

    def collect():
        return {(index, cat): calendar_choices(day, calendars, outbound, inbound, cat)
                for index, (_, outbound, inbound) in enumerate(ROUTES) for cat in CLASSES}

    all_choices = collect()
    attempts = dict(previous.get("detail_attempts", {}))
    candidate_attempts = {k: v for k, v in previous.get("candidate_attempts", {}).items() if recent({"day": v}, day, 4)}
    # Check both legs on the best calendar candidate of the least recently checked group.
    pending = [(index, cat) for (index, cat), (choices, _, _) in all_choices.items() if choices]
    if pending:
        index, cat = min(pending, key=lambda g: (attempts.get(f"{g[0]}/{g[1]}", ""),
                                                  all_choices[g][0][0][0], g))
        shortlist = all_choices[index, cat][0][:5]
        _, leaving, returning = min(shortlist, key=lambda c: (
            f"{index}/{cat}/{c[1]}/{c[2]}" in candidate_attempts, c))
        candidate_attempts[f"{index}/{cat}/{leaving}/{returning}"] = str(day)
        _, outbound, inbound = ROUTES[index]
        attempts[f"{index}/{cat}"] = str(day)
        for leg, flight_day in ((outbound, leaving), (inbound, returning)):
            quote = fetch_leg(leg, date.fromisoformat(flight_day), key, refresh=False)
            if "error" not in quote:
                details[f"{leg}/{flight_day}"] = {"day": str(day), **quote}

    rows = []
    for (index, cat), (choices, departures, returns) in all_choices.items():
        _, outbound, inbound = ROUTES[index]
        confirmed = []
        for _, leaving, returning in choices:
            first = details.get(f"{outbound}/{leaving}", {})
            second = details.get(f"{inbound}/{returning}", {})
            a, b = first.get("fares", {}).get(cat), second.get("fares", {}).get(cat)
            if a and b:
                confirmed.append((a["price"] + b["price"], leaving, returning,
                                  min(first["day"], second["day"]), a, b))
        rows.append({"route": index, "category": cat, "departures": departures, "returns": returns,
                     "estimate": choices[0] if choices else None,
                     "confirmed": min(confirmed, key=lambda x: x[:3]) if confirmed else None})

    return {"schema": 2, "day": str(day), "calendars": calendars, "tried": tried,
            "details": details, "detail_attempts": attempts, "candidate_attempts": candidate_attempts, "rows": rows}


def evening_quote(day, key, morning):
    if not morning or morning.get("day") != str(day) or morning.get("schema") != 2:
        return None, None, None
    complete = [row for row in morning["rows"] if row["confirmed"]]
    if not complete:
        return morning, None, None
    row = min(complete, key=lambda r: r["confirmed"][0])
    cat = row["category"]
    _, leaving, returning, _, a, b = row["confirmed"]
    _, outbound, inbound = ROUTES[row["route"]]
    results = [fetch_leg(leg, date.fromisoformat(flight_day), key, refresh=True,
                         preferred={cat: fare["flight"]})
               for leg, flight_day, fare in ((outbound, leaving, a), (inbound, returning, b))]
    x, y = (result["fares"].get(cat) for result in results)
    if any("error" in result for result in results):
        return morning, row, "晚上複查失敗，以下保留先前查價"
    if not (x and y):
        return morning, row, "晚上未找到原班次的兩段報價，以下保留先前查價"
    return morning, row, (x["price"] + y["price"], leaving, returning, str(day), x, y)


def flight_link(leg, flight_day):
    origin, dest = LEGS[leg]
    q = urlencode({"q": f"{origin} to {dest} {flight_day} nonstop one way 2 adults", "curr": "TWD"})
    return f"https://www.google.com/travel/flights?{q}"


def flex_text(text, *, size="sm", color="#243449", **style):
    return {"type": "text", "text": text, "size": size, "color": color, "wrap": True, **style}


def flex_box(items, *, spacing="sm", **style):
    return {"type": "box", "layout": "vertical", "contents": items, "spacing": spacing, **style}


def flex_fare(row, outbound, inbound, selected, fresh):
    quoted = row["confirmed"]
    check_note = None
    if row is selected:
        if isinstance(fresh, str):
            check_note = fresh
        elif fresh:
            quoted, check_note = fresh, "晚間已複查原班次"

    items = [flex_text(CLASSES[row["category"]], weight="bold"),
             flex_text(f"日曆有價：去 {row['departures']}/90 天・回 {row['returns']}/95 天",
                       size="xs", color="#536579")]
    if quoted:
        price, leaving, returning, checked, first, second = quoted
        items += [flex_text(f"NT$ {price:,}", size="xl", color="#136A60", weight="bold"),
                  flex_text(f"已核實候選最低｜較早查價日 {checked[5:]}", size="xs", color="#536579")]
        for label, leg, flight_day, fare in (("去", outbound, leaving, first),
                                             ("回", inbound, returning, second)):
            origin, dest = LEGS[leg]
            items += [flex_text(f"{label} {origin}→{dest}｜{flight_day[5:]} {fare['departure_time']}",
                                weight="bold"),
                      flex_text(f"{fare['airline']} {fare['flight']}"),
                      {"type": "button", "height": "sm", "style": "link", "color": "#136A60",
                       "action": {"type": "uri", "label": f"查{label}程票價", "uri": flight_link(leg, flight_day)}}]
        if check_note:
            items.append(flex_text(check_note, size="xs", color="#536579"))
    if row["estimate"]:
        price, leaving, returning = row["estimate"]
        items.append(flex_text(f"日曆最低估價 NT$ {price:,}｜{leaving[5:]}～{returning[5:]}",
                               size="xs", color="#536579"))
    if not quoted:
        note = "待核實航空與起飛時間" if row["estimate"] else "暫無兩段都有報價的候選"
        items.append(flex_text(note, size="xs", color="#536579"))
    return flex_box(items)


def render_flex(mode, day, morning, selected=None, fresh=None):
    if not morning:
        return None  # Keep the short explanatory text when there is no report.
    title = f"台日機票{'早報' if mode == 'morning' else '晚報'}｜{day}"
    scope = f"出發 {(day + timedelta(days=1)):%m/%d}～{(day + timedelta(days=90)):%m/%d}｜停留 5–10 天"
    bubbles = []
    for index, (name, outbound, inbound) in enumerate(ROUTES):
        header = flex_box([
            flex_text(title, size="xs", color="#FFFFFF"),
            flex_text(name, size="lg", color="#FFFFFF", weight="bold"),
            flex_text(scope, size="xs", color="#FFFFFF"),
        ], backgroundColor="#176D65")
        body = [flex_text("兩位成人・經濟艙・直飛｜去回分開買", size="xs", color="#536579")]
        if mode == "evening":
            note = "僅複查最低已核實組合，其他為先前查價" if selected else "沒有完整的已核實組合，今晚未複查"
            body.append(flex_text(note, size="xs", color="#536579"))
        for row in morning["rows"]:
            if row["route"] == index:
                body += [{"type": "separator"}, flex_fare(row, outbound, inbound, selected, fresh)]
        footer = flex_box([flex_text("兩人含稅合計・當地起飛時間。日曆分批更新，未報價日期不算入最低價。托運行李與票價請開連結查明細。",
                                     size="xs", color="#536579")])
        bubbles.append({"type": "bubble", "size": "mega", "header": header,
                        "body": flex_box(body, spacing="md"), "footer": footer})
    contents = {"type": "carousel", "contents": bubbles}
    size = lambda value: len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    if size(contents) > 50_000 or any(size(bubble) > 30_000 for bubble in bubbles):
        return None  # Fall back to the text report if LINE's size limits are exceeded.
    return {"type": "flex", "altText": f"{title}｜左右滑動比較大阪與名古屋四種航線", "contents": contents}


def render(mode, day, morning, selected=None, fresh=None):
    header = f"✈️ 台日機票{'早報' if mode == 'morning' else '晚報'}｜{day}"
    if not morning:
        return f"{header}\n找不到今天的早報紀錄，今晚沒有複查。"
    lines = [header, f"出發 {day + timedelta(days=1)}～{day + timedelta(days=90)}｜停留 5–10 天",
             "兩位成人・經濟艙・直飛；去回程分開買，金額為兩人含稅合計。日曆分批更新，未報價日期不算入最低價。"]
    if mode == "evening":
        lines.append("晚間只複查最低的已確認組合，其他保留先前查價。" if selected else
                     "早報沒有已確認的完整來回報價，今晚未複查。")
    links = {}
    for row in morning["rows"]:
        index, cat = row["route"], row["category"]
        name, outbound, inbound = ROUTES[index]
        if cat == next(iter(CLASSES)):
            lines.append(f"\n{name}")
        departure_count, return_count = row["departures"], row["returns"]
        lines.append(f"{CLASSES[cat]}｜日曆有價 去 {departure_count}/90 天、回 {return_count}/95 天")
        estimate, quoted = row["estimate"], row["confirmed"]
        if row is selected:
            if isinstance(fresh, str):
                lines.append(fresh)
            elif fresh:
                quoted = fresh
                lines.append("晚間已複查原班次")
        if estimate:
            price, leaving, returning = estimate
            lines.append(f"日曆最低估價 NT$ {price:,}｜{leaving[5:]}～{returning[5:]}")
        if not quoted:
            lines.append("待核實航空公司、起飛時間及實際票價" if estimate else "暫無兩段都有報價的候選")
            continue
        price, leaving, returning, checked, first, second = quoted
        lines.append(f"已核實候選最低 NT$ {price:,}（較早查價日 {checked[5:]}）")
        for label, leg, flight_day, fare in (("去", outbound, leaving, first), ("回", inbound, returning, second)):
            ref = links.setdefault((leg, flight_day), len(links) + 1)
            lines.append(f"{label} {flight_day[5:]} {fare['departure_time']} {fare['airline']} {fare['flight']} 〔{ref}〕")
    lines.append("\n時刻為各機場當地時間；托運行李與訂位價格以購票頁為準。")
    for (leg, flight_day), ref in links.items():
        lines.append(f"〔{ref}〕 {flight_link(leg, flight_day)}")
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


def notify(day, mode, message, token, recipients, *, flex_message=None):
    if not flex_message and len(message.encode("utf-16-le")) // 2 > 5000:
        raise ServiceError("LINE 報告超過 5000 字，未送出")
    single = len(recipients) == 1
    url = LINE_URL.replace("/multicast", "/push") if single else LINE_URL
    body = {"to": recipients[0] if single else recipients,
            "messages": [flex_message or {"type": "text", "text": message}]}
    retry_key = uuid5(NAMESPACE_URL, f"{os.environ.get('GITHUB_REPOSITORY', 'SY')}/flights/{day}/{mode}")
    request = Request(
        url, json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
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
    cards = args.directory / "report-flex.json"
    if args.action == "notify":
        flex_message = json.loads(cards.read_text(encoding="utf-8")) if cards.is_file() else None
        notify(args.day, args.mode, report.read_text(encoding="utf-8"), *line_credentials(), flex_message=flex_message)
        print("LINE 已接受報表。")
        return

    key = required_secret("SERPAPI_KEY")
    args.directory.mkdir(parents=True, exist_ok=True)
    if args.mode == "morning":
        prior_path = args.directory / "previous" / "morning.json"
        previous = json.loads(prior_path.read_text(encoding="utf-8")) if prior_path.is_file() else None
        morning = morning_quote(args.day, key, previous)
        state.write_text(json.dumps(morning, ensure_ascii=False), encoding="utf-8")
        quote = (morning,)
    else:
        morning = json.loads(state.read_text(encoding="utf-8")) if state.is_file() else None
        quote = evening_quote(args.day, key, morning)
    message = render(args.mode, args.day, *quote)
    if flex_message := render_flex(args.mode, args.day, *quote):
        cards.write_text(json.dumps(flex_message, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    else:
        cards.unlink(missing_ok=True)
    report.write_text(message, encoding="utf-8")
    print(message)


if __name__ == "__main__":
    try:
        main()
    except ServiceError as error:
        sys.exit(str(error))
