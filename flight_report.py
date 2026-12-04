import argparse, json, os, re, sys, uuid
from datetime import datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

TZ = ZoneInfo('Asia/Taipei')
LEGS = ('TPE-KIX', 'TPE-NGO', 'KIX-TPE', 'NGO-TPE')
ROUTES = (
    ('大阪來回', 'TPE-KIX', 'KIX-TPE'),
    ('名古屋來回', 'TPE-NGO', 'NGO-TPE'),
    ('大阪進、名古屋出', 'TPE-KIX', 'NGO-TPE'),
    ('名古屋進、大阪出', 'TPE-NGO', 'KIX-TPE'),
)
TYPES = {'廉航': set('IT MM GK TR D7 FD SL VZ UO LJ 7C'.split()),
         '傳統': set('CI BR JX JL NH CX KE OZ TG SQ PR'.split())}
STATE = Path('morning-fares.json')
REPORT = Path('line-fare-report.txt')


class APIError(Exception):
    pass


def serp(path, key, **params):
    if not key:
        raise APIError('未設定 SERPAPI_KEY')
    url = 'https://serpapi.com/' + path + '?' + urlencode(dict(params, api_key=key))
    try:
        with urlopen(url, timeout=40) as response:
            data = json.load(response)
    except HTTPError as exc:
        raise APIError(f'HTTP {exc.code}') from None
    except (URLError, OSError, ValueError):
        raise APIError('網路或回傳格式錯誤') from None
    if not isinstance(data, dict) or data.get('error'):
        raise APIError('查價服務未回傳可用資料')
    return data


def sample_dates(day):
    n = day.toordinal()
    out = day + timedelta(days=1 + (n % 3) * 30 + ((n // 3) * 7) % 30)
    return out.isoformat(), (out + timedelta(days=5 + (n // 3) % 6)).isoformat()


def options(data, leg, date):
    start, end = leg.split('-')
    best = {}
    for row in (data.get('best_flights') or []) + (data.get('other_flights') or []):
        flights, price = row.get('flights') or [], row.get('price')
        if row.get('layovers') or len(flights) != 1 or type(price) not in (int, float) or not 0 < price < 1000000:
            continue
        seg = flights[0]
        dep, arr = seg.get('departure_airport') or {}, seg.get('arrival_airport') or {}
        if dep.get('id') != start or arr.get('id') != end or not str(dep.get('time', '')).startswith(date):
            continue
        number = str(seg.get('flight_number') or '')
        match = re.match(r'^([A-Z0-9]{2}) *[0-9]+', number)
        carrier = str(seg.get('airline') or '')
        operating = seg.get('operating_airline') or seg.get('operated_by')
        if (not match or 'operated by' in carrier.casefold()
                or (operating and str(operating).strip().casefold() != carrier.strip().casefold())):
            continue
        kind = next((name for name, codes in TYPES.items() if match[1] in codes), None)
        if kind and (kind not in best or price < best[kind]['price']):
            best[kind] = {'price': price, 'flight': number[:20]}
    return best


def scan_leg(key, leg, date):
    start, end = leg.split('-')
    data = serp('search.json', key, engine='google_flights', type=2, adults=2, stops=1,
                travel_class=1, currency='TWD', gl='tw', hl='en', deep_search='true',
                no_cache='true', departure_id=start, arrival_id=end, outbound_date=date)
    return options(data, leg, date)


def pairs(legs):
    for title, go, back in ROUTES:
        for kind in TYPES:
            g = legs.get(go, {}).get('options', {}).get(kind)
            b = legs.get(back, {}).get('options', {}).get(kind)
            if g and b:
                yield g['price'] + b['price'], title, kind, go, back, g, b


def render(day, slot, out, back, legs, note):
    name = '早報' if slot == 'am' else '晚報'
    lines = [f'小BO出國｜{day} {name}｜大阪・名古屋',
             f'本次抽查：{out} 出發／{back} 回程',
             '兩位成人・經濟艙・兩段直飛。全部是兩張單程分開買，托運未核實；不是 90 天全查或聯票比價。']
    if note:
        lines.append(note)
    if slot == 'pm':
        lines.append('晚間複查早報最低組合的兩段，其餘沿用早報。')
    available = {(title, kind): (total, go, ret, g, b)
                 for total, title, kind, go, ret, g, b in pairs(legs)}
    cheapest = min((val[0] for val in available.values()), default=None)
    for title, _, _ in ROUTES:
        lines.append('\n' + title)
        for kind in TYPES:
            quote = available.get((title, kind))
            if not quote:
                lines.append(f'{kind}：本次無符合的兩段組合')
                continue
            total, go, ret, g, b = quote
            n = sum(legs[k]['slot'] == 'pm' for k in (go, ret))
            freshness = ('｜晚查' if n == 2 else '｜早晚混合' if n == 1 else '｜早上查到') if slot == 'pm' else ''
            marker = '（本報最低）' if total == cheapest else ''
            lines.append(f'{kind}：台幣 {total:,.0f}｜{g["flight"]}＋{b["flight"]}{freshness}{marker}')
    lines.append('\n單程查詢連結（價格以訂票頁為準）：')
    for leg in LEGS:
        dep, arr = leg.split('-')
        date = out if dep == 'TPE' else back
        q = urlencode({'q': f'one way nonstop flights from {dep} to {arr} on {date} for 2 adults'})
        lines.append(leg + ' https://www.google.com/travel/flights?' + q)
    return '\n'.join(lines)


def scan(slot):
    day = datetime.now(TZ).date()
    out, back = sample_dates(day)
    legs, note, target = {}, '', LEGS
    if slot == 'pm':
        try:
            state = json.loads(STATE.read_text(encoding='utf-8'))
            if state['day'] != str(day):
                raise ValueError('old snapshot')
            out, back, legs = state['out'], state['back'], state['legs']
        except (OSError, KeyError, ValueError):
            note, target = '今天沒有可複查的早報，晚間不額外抽查。', ()
        else:
            cheapest = min(pairs(legs), key=lambda row: row[0], default=None)
            target = cheapest[3:5] if cheapest else ()
            if not target:
                note = '早上沒有找到兩段都符合的組合，晚上沒有可複查的票。'
    key = os.environ.get('SERPAPI_KEY', '').strip()
    if target:
        try:
            left = serp('account.json', key).get('plan_searches_left')
            if type(left) is not int or left < len(target):
                raise APIError('免費查價額度不足或無法確認')
        except APIError as exc:
            note, target = f'這次未重新查價：{exc}。', ()
    failures = []
    for leg in target:
        date = out if leg.startswith('TPE-') else back
        try:
            legs[leg] = {'options': scan_leg(key, leg, date), 'slot': slot}
        except APIError as exc:
            failures.append(f'{leg}（{exc}）')
    if failures:
        note = '部分航段未取得新價格：' + '、'.join(failures) + '。'
    if slot == 'am':
        STATE.write_text(json.dumps(dict(day=str(day), out=out, back=back, legs=legs)), encoding='utf-8')
    message = render(day, slot, out, back, legs, note)
    REPORT.write_text(message, encoding='utf-8')
    print(message)


def send(slot):
    primary = os.environ.get('LINE_USER_ID', '').strip()
    ids = {primary, os.environ.get('LINE_USER_ID_2', '').strip()} - {''}
    token = os.environ.get('LINE_CHANNEL_ACCESS_TOKEN', '').strip()
    if not token or not primary or any(not re.fullmatch('U[0-9a-f]{32}', u) for u in ids):
        sys.exit('Check the LINE token and recipient secrets.')
    report = REPORT.read_text(encoding='utf-8')
    if len(report.encode('utf-16-le')) // 2 > 5000:
        sys.exit('LINE report exceeds the message length limit.')
    day = datetime.now(TZ).date()
    errors = []
    for uid in sorted(ids):
        body = json.dumps({'to': uid, 'messages': [{'type': 'text', 'text': report}]}).encode()
        retry = str(uuid.uuid5(uuid.NAMESPACE_URL, f'flight-report/SY/{day}/{slot}/{uid}'))
        req = Request('https://api.line.me/v2/bot/message/push', data=body, headers={
            'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json',
            'X-Line-Retry-Key': retry,
        }, method='POST')
        try:
            with urlopen(req, timeout=25) as res:
                print(f'LINE accepted one report ({res.status}).')
        except HTTPError as exc:
            if exc.code == 409 and exc.headers.get('x-line-accepted-request-id'):
                print('LINE had already accepted this report.')
            else:
                errors.append(f'HTTP {exc.code}')
        except (URLError, OSError):
            errors.append('network error')
    if errors:
        sys.exit('LINE message error: ' + ', '.join(errors))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('scan', 'send'))
    parser.add_argument('slot', choices=('am', 'pm'))
    args = parser.parse_args()
    (scan if args.action == 'scan' else send)(args.slot)
