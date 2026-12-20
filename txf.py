"""台指期（TX 大台）K 線、即時報價與策略回測。

資料來源（皆為期交所公開資料）：
- 日線：www.taifex.com.tw/cht/3/futDataDown（每次最多一個月，含一般／盤後兩個時段、所有月份契約）
- 分 K：期交所每日「期貨每筆成交資料」zip（只保留最近 30 個交易日），抓下來合成 1 分 K 存起來，
  之後每天累積，所以分 K 歷史會越來越長
- 即時：mis.taifex.com.tw 報價清單

連續月：每天（每個時段）取成交量最大的月份契約；換月時用新舊契約同一天的價差做向後調整（back-adjust），
回測損益才不會被換月跳空污染。圖上的價格以「最新契約的實際價位」為準。
"""
import csv
import fcntl
import io
import os
import sqlite3
import threading
import time
import zipfile
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from flask import Blueprint, jsonify, request, render_template

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, 'txf.db')
LOCK = os.path.join(BASE, '.txf_sync.lock')
UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36'}
HIST_START = date(2012, 1, 1)
bp = Blueprint('txf', __name__)


def _db():
    con = sqlite3.connect(DB, timeout=30)
    con.execute('PRAGMA journal_mode=WAL')
    con.executescript('''
    CREATE TABLE IF NOT EXISTS daily(
        date TEXT, session TEXT, month TEXT, open REAL, high REAL, low REAL, close REAL,
        volume INTEGER, settle REAL, oi INTEGER, PRIMARY KEY(date, session, month));
    CREATE TABLE IF NOT EXISTS minute(
        ts TEXT PRIMARY KEY, month TEXT, open REAL, high REAL, low REAL, close REAL, volume INTEGER);
    CREATE TABLE IF NOT EXISTS sync_log(kind TEXT, key TEXT, status TEXT, at TEXT, PRIMARY KEY(kind, key));
    ''')
    return con


def _num(s):
    s = (s or '').strip()
    if s in ('', '-'):
        return None
    try:
        return float(s.replace(',', ''))
    except ValueError:
        return None


# ── 日線 ──
def fetch_daily_range(start, end):
    """抓 [start, end] 的 TX 日行情（期交所限制一次最多一個月）。回傳 list of row tuple。"""
    r = requests.post('https://www.taifex.com.tw/cht/3/futDataDown', headers=UA, timeout=30, data={
        'down_type': '1', 'commodity_id': 'TX', 'commodity_id2': '',
        'queryStartDate': start.strftime('%Y/%m/%d'), 'queryEndDate': end.strftime('%Y/%m/%d')})
    r.raise_for_status()
    text = r.content.decode('big5', 'replace')
    if text.lstrip().startswith('<'):
        raise RuntimeError('期交所回傳網頁而非 CSV（日期區間有誤或暫時無資料）')
    rows = []
    for rec in csv.reader(io.StringIO(text)):
        if len(rec) < 18 or not rec[0][:4].isdigit() or rec[1].strip() != 'TX':
            continue
        month = rec[2].strip()
        if not (len(month) == 6 and month.isdigit()):      # 排除週契約（202612W2）與價差
            continue
        o, h, l, c = (_num(x) for x in rec[3:7])
        if c is None:
            continue
        session = 'night' if '盤後' in rec[17] else 'day'
        rows.append((rec[0].replace('/', '-'), session, month, o, h, l, c,
                     int(_num(rec[9]) or 0), _num(rec[10]), int(_num(rec[11]) or 0)))
    return rows


def sync_daily():
    """補齊日線：逐月抓，抓成功的月份記在 sync_log；已經完整過去的月份不再重抓，失敗的下次自動補。"""
    with _db() as con:
        done = {r[0] for r in con.execute("SELECT key FROM sync_log WHERE kind='daily' AND status='ok'")}
    today = _tpe_now().date()
    start, n = HIST_START, 0
    while start <= today:
        end = min(today, (start.replace(day=1) + timedelta(days=32)).replace(day=1) - timedelta(days=1))
        key = start.strftime('%Y-%m')
        complete = (today - end).days > 7        # 月底過一週以上，資料就不會再變
        if not (complete and key in done):
            rows = None
            for attempt in range(3):
                try:
                    rows = fetch_daily_range(start, end)
                    break
                except Exception as e:
                    print(f'[txf] daily {key} (try {attempt + 1}): {e}', flush=True)
                    time.sleep(3)
            if rows is not None:
                with _db() as con:
                    con.executemany('INSERT OR REPLACE INTO daily VALUES (?,?,?,?,?,?,?,?,?,?)', rows)
                    if complete:
                        con.execute("INSERT OR REPLACE INTO sync_log VALUES ('daily',?,'ok',?)", (key, datetime.now().isoformat()))
                n += len(rows)
            time.sleep(0.6)
        start = end + timedelta(days=1)
    return n


# ── 分 K（由逐筆成交合成）──
def _tick_url(d):
    return f'https://www.taifex.com.tw/file/taifex/Dailydownload/DailydownloadCSV/Daily_{d:%Y_%m_%d}.zip'


def _bucket(hhmmss):
    """逐筆成交時間 → 1 分 K 起始時間（HH:MM）。收盤那一刻（13:45:00、05:00:00）併入前一分鐘。"""
    h, m, s = int(hhmmss[:2]), int(hhmmss[2:4]), int(hhmmss[4:6])
    if s == 0 and (h, m) in ((13, 45), (5, 0)):
        m -= 1
        if m < 0:
            h, m = h - 1, 59
    return h, m


def parse_ticks(raw):
    """期交所逐筆成交 CSV（big5）→ {(session, month): {ts: [o,h,l,c,v]}}。只取 TX 月契約。"""
    out = {}
    for line in raw.decode('big5', 'replace').splitlines():
        if not line.startswith('2') or ',TX ' not in line[:20]:
            continue
        p = line.split(',')
        month = p[2].strip()
        if not (len(month) == 6 and month.isdigit()):
            continue
        d, t, price, qty = p[0], p[3].strip().zfill(6), float(p[4]), int(p[5]) // 2   # 成交數量為 B+S
        hh = int(t[:2])
        session = 'day' if 8 <= hh < 14 else 'night'
        h, m = _bucket(t)
        ts = f'{d[:4]}-{d[4:6]}-{d[6:]} {h:02d}:{m:02d}'
        bars = out.setdefault((session, month), {})
        b = bars.get(ts)
        if b is None:
            bars[ts] = [price, price, price, price, qty]
        else:
            if price > b[1]: b[1] = price
            if price < b[2]: b[2] = price
            b[3] = price
            b[4] += qty
    return out


def sync_ticks(days=40):
    """抓最近 days 天內還沒抓過的逐筆成交檔，合成近月 1 分 K。"""
    with _db() as con:
        done = {r[0] for r in con.execute("SELECT key FROM sync_log WHERE kind='tick' AND status IN ('ok','none')")}
    got = 0
    for k in range(days, -1, -1):
        d = _tpe_now().date() - timedelta(days=k)
        key = d.isoformat()
        if d.weekday() >= 5 or key in done:
            continue
        try:
            r = requests.get(_tick_url(d), headers=UA, timeout=120)
            if r.status_code == 404 or not r.content.startswith(b'PK'):
                # 當天的檔案收盤後才會出來；超過兩天還沒有就當作休市
                if (_tpe_now().date() - d).days >= 2:
                    with _db() as con:
                        con.execute("INSERT OR REPLACE INTO sync_log VALUES ('tick',?,'none',?)", (key, datetime.now().isoformat()))
                continue
            z = zipfile.ZipFile(io.BytesIO(r.content))
            parsed = parse_ticks(z.read(z.namelist()[0]))
        except Exception as e:
            print(f'[txf] tick {key}: {e}', flush=True)
            continue
        rows = []
        for session in ('night', 'day'):
            cands = {m: bars for (s, m), bars in parsed.items() if s == session}
            if not cands:
                continue
            month = max(cands, key=lambda m: sum(b[4] for b in cands[m].values()))   # 成交量最大的就是近月
            rows += [(ts, month, *b) for ts, b in cands[month].items()]
        with _db() as con:
            con.executemany('INSERT OR REPLACE INTO minute VALUES (?,?,?,?,?,?,?)', rows)
            con.execute("INSERT OR REPLACE INTO sync_log VALUES ('tick',?,'ok',?)", (key, datetime.now().isoformat()))
        got += 1
        time.sleep(1)
    return got


# ── 連續月 ──
def continuous_daily(session='day'):
    """日線連續月。session='day' 只用一般時段；'all' = 前一晚夜盤 + 當天日盤合成一根。
    回傳 list of dict(day, open, high, low, close, volume, oi, month, adj, on, intra)：價格已向後調整，
    最新一段等於實際價位；adj 是該根被加上的調整點數。
    on = 隔夜點數（同一契約：前一天日盤收盤 → 當天日盤開盤，含夜盤與跳空）；
    intra = 日盤內點數（當天日盤開盤 → 收盤）。兩者都用同一契約的原始價，不受換月影響。"""
    with _db() as con:
        rows = con.execute('SELECT date, session, month, open, high, low, close, volume, oi FROM daily '
                           'ORDER BY date').fetchall()
    by = {}
    for d, s, m, o, h, l, c, v, oi in rows:
        by.setdefault(d, {}).setdefault(s, {})[m] = (o, h, l, c, v, oi)
    days = sorted(d for d in by if 'day' in by[d])
    bars, prev = [], None
    for d in days:
        day = by[d]['day']
        month = max(day, key=lambda m: day[m][4])
        o, h, l, c, v, oi = day[month]
        pc = prev.get(month, (None,) * 4)[3] if prev else None
        on = round(o - pc, 2) if o is not None and pc is not None else None
        intra = round(c - o, 2) if o is not None else None
        prev = day
        if session == 'all':
            nt = by[d].get('night', {}).get(month)
            if nt and nt[0] is not None:
                o = nt[0]
                h = max(x for x in (h, nt[1]) if x is not None)
                l = min(x for x in (l, nt[2]) if x is not None)
                v += nt[4]
        if o is None or h is None or l is None:
            o = h = l = c
        bars.append(dict(day=d, open=o, high=h, low=l, close=c, volume=v, oi=oi, month=month, raw=by[d]['day'],
                         on=on, intra=intra))
    # 向後調整：從最新往回走，遇到換月就把舊契約的價格平移到新契約的水位
    adj = 0.0
    for i in range(len(bars) - 1, -1, -1):
        b = bars[i]
        if i + 1 < len(bars) and bars[i + 1]['month'] != b['month']:
            nxt = bars[i + 1]
            old = nxt['raw'].get(b['month'])            # 換月當天舊契約的收盤（結算日當天通常還有）
            new = nxt['raw'].get(nxt['month'])
            if old and new and old[3] and new[3]:
                adj += new[3] - old[3]
            else:                                         # 沒有同日報價：用舊契約前一天 vs 新契約前一天
                same = b['raw'].get(nxt['month'])
                if same and same[3]:
                    adj += same[3] - b['close']
        b['adj'] = adj
        for k in ('open', 'high', 'low', 'close'):
            b[k] = round(b[k] + adj, 2)
    for b in bars:
        b.pop('raw')
    return bars


def minute_bars(session='all'):
    """1 分 K（近月實際價位，不做調整；換月那天會有一次跳空）。"""
    q = 'SELECT ts, month, open, high, low, close, volume FROM minute ORDER BY ts'
    with _db() as con:
        rows = con.execute(q).fetchall()
    out = []
    for ts, m, o, h, l, c, v in rows:
        hh = int(ts[11:13])
        is_day = 8 <= hh < 14
        if session == 'day' and not is_day:
            continue
        out.append(dict(ts=ts, month=m, open=o, high=h, low=l, close=c, volume=v, day_session=is_day))
    return out


# ── 即時報價（MIS）──
_q_cache = {}


def mis_quote():
    """近月台指期即時報價（期交所 MIS，延遲約數秒）。快取 10 秒。"""
    hit = _q_cache.get('q')
    if hit and time.time() - hit[0] < 10:
        return hit[1]
    r = requests.post('https://mis.taifex.com.tw/futures/api/getQuoteList', headers={**UA, 'Content-Type': 'application/json'},
                      timeout=10, json={'MarketType': '0', 'SymbolType': 'F', 'KindID': '1', 'CID': 'TXF', 'ExpireMonth': '',
                                        'RowSize': '全部', 'PageNo': '', 'SortColumn': '', 'AscDesc': 'A'})
    lst = r.json()['RtData']['QuoteList']
    futs = [q for q in lst if q['SymbolID'].endswith('-F') and _num(q['CLastPrice'])]
    if not futs:
        return None
    q = max(futs, key=lambda q: int(_num(q['CTotalVolume']) or 0))
    spot = next((x for x in lst if x['SymbolID'] == 'TXF-S'), None)
    d, t = q['CDate'], q['CTime'].zfill(6)
    res = dict(symbol=q['SymbolID'], name=q['DispCName'], price=_num(q['CLastPrice']), open=_num(q['COpenPrice']),
               high=_num(q['CHighPrice']), low=_num(q['CLowPrice']), prev=_num(q['CRefPrice']),
               volume=int(_num(q['CTotalVolume']) or 0), oi=int(_num(q.get('OpenInterest')) or 0),
               date=f'{d[:4]}-{d[4:6]}-{d[6:]}', time=f'{t[:2]}:{t[2:4]}:{t[4:]}',
               spot=_num(spot['CLastPrice']) if spot else None)
    _q_cache['q'] = (time.time(), res)
    return res


def _tpe_now():
    return datetime.now(ZoneInfo('Asia/Taipei')).replace(tzinfo=None)    # 主機時區是 UTC


def _trading_now():
    """現在是否在交易時段（日盤 08:45–13:45、夜盤 15:00–05:00，週一夜盤到週六清晨）。"""
    n = _tpe_now()
    hm = n.hour * 100 + n.minute
    wd = n.weekday()
    if 845 <= hm <= 1345:
        return wd < 5
    if hm >= 1500:
        return wd < 5
    if hm <= 500:
        return 1 <= wd <= 5
    return False


def quote():
    res = dict(code='TXF', name='台指期近月', market='TAIFEX', industry='期貨', kind='future', realtime=False)
    try:
        q = mis_quote()
    except Exception as e:
        print(f'[txf] mis: {e}', flush=True)
        q = None
    if q:
        res.update(open=q['open'], high=q['high'], low=q['low'], price=q['price'], prev=q['prev'], volume=q['volume'],
                   date=q['date'], time=q['time'], contract=q['name'], spot=q['spot'], realtime=_trading_now())
    else:
        b = continuous_daily('day')[-2:]
        if b:
            res.update(date=b[-1]['day'], open=b[-1]['open'], high=b[-1]['high'], low=b[-1]['low'], price=b[-1]['close'],
                       prev=b[0]['close'] if len(b) > 1 else None, volume=b[-1]['volume'])
    if res.get('price') is not None and res.get('prev'):
        res['chg'] = round(res['price'] - res['prev'], 2)
        res['chg_pct'] = round(res['chg'] / res['prev'] * 100, 2)
    return res


# ── 圖表資料 ──
def _resample_minutes(rows, n):
    """1 分 K → n 分 K。以各時段開盤時間（08:45 / 15:00）為起點切段，不跨時段。"""
    out, cur, key = [], None, None
    for r in rows:
        t = datetime.strptime(r['ts'], '%Y-%m-%d %H:%M')
        if r['day_session']:
            start = t.replace(hour=8, minute=45)
        else:   # 夜盤跨午夜：00:00–05:00 接在前一天 15:00 之後
            start = t.replace(hour=15, minute=0) - (timedelta(days=1) if t.hour < 15 else timedelta(0))
        mins = int((t - start).total_seconds() // 60)
        k = (start, mins // n)
        if k != key:
            if cur: out.append(cur)
            key = k
            cur = dict(r, ts=(start + timedelta(minutes=mins // n * n)).strftime('%Y-%m-%d %H:%M'))
        else:
            cur['high'] = max(cur['high'], r['high'])
            cur['low'] = min(cur['low'], r['low'])
            cur['close'] = r['close']
            cur['volume'] += r['volume']
    if cur: out.append(cur)
    return out


def _to_chart(b, intraday):
    if intraday:
        t = datetime.strptime(b['ts'], '%Y-%m-%d %H:%M')
        # lightweight-charts 以 UTC 顯示；把台北牆上時間當成 UTC，圖上看到的就是台北時間
        tv = int((t - datetime(1970, 1, 1)).total_seconds())
        return dict(time=tv, day=b['ts'][:10], open=b['open'], high=b['high'], low=b['low'], close=b['close'],
                    volume=b['volume'], sess='D' if b['day_session'] else 'N')
    return dict(time=b['day'], day=b['day'], open=b['open'], high=b['high'], low=b['low'], close=b['close'],
                volume=b['volume'], oi=b.get('oi'), adj=b.get('adj', 0), on=b.get('on'), intra=b.get('intra'))


def _resample_days(bars, period):
    if period == 'D':
        return bars
    out = []
    for b in bars:
        d = date.fromisoformat(b['day'])
        k = d.isocalendar()[:2] if period == 'W' else (d.year, d.month)
        if out and out[-1]['_k'] == k:
            o = out[-1]
            o['high'] = max(o['high'], b['high']); o['low'] = min(o['low'], b['low'])
            o['close'] = b['close']; o['volume'] += b['volume']; o['oi'] = b.get('oi')
            for k in ('on', 'intra'):       # 週／月：把每天的隔夜、日盤點數加總
                if b.get(k) is not None:
                    o[k] = round((o.get(k) or 0) + b[k], 2)
        else:
            out.append(dict(b, _k=k))
    for o in out:
        o.pop('_k')
    return out


def chart(period, session='day'):
    """回傳跟 /api/tw/board/chart 相同格式的資料，讓技術分析頁直接畫。"""
    if period in ('1', '5', '15', '60'):
        rows = minute_bars(session)
        bars = [_to_chart(b, True) for b in (rows if period == '1' else _resample_minutes(rows, int(period)))]
        note = '分 K 由期交所逐筆成交合成（近月實際價位，換月日會跳空）；期交所只提供最近 30 個交易日，之後每天累積。'
        if _trading_now():
            note += '盤中的分 K 要等收盤後期交所出檔才會補上。'
    else:
        daily = continuous_daily(session)
        if daily:
            try:   # 盤中：把今天接上去（MIS 的價位是實際價，連續月最新一段沒有調整，可直接接）
                q = mis_quote()
                if q and q['date'] > daily[-1]['day'] and q['price'] and q['open']:
                    daily.append(dict(day=q['date'], open=q['open'], high=q['high'], low=q['low'], close=q['price'],
                                      volume=q['volume'], oi=q['oi'], adj=0,
                                      on=round(q['open'] - daily[-1]['close'], 2), intra=round(q['price'] - q['open'], 2)))
            except Exception as e:
                print(f'[txf] mis: {e}', flush=True)
        bars = [_to_chart(b, False) for b in _resample_days(daily, period)]
        note = '日 K 為期交所近月連續（成交量最大的月份），換月已向後調整，最新價位與實際契約一致。'
    empty = {k: [] for k in ('foreign', 'trust', 'dealer', 'total')}
    return dict(code='TXF', name='台指期近月', market='TAIFEX', kind='future', unit='口', period=period,
                session=session, source='taifex', note=note, bars=bars,
                inst=dict(days=[], hold=empty, net=dict(empty), foreign_anchor=False))


# ── 背景同步 ──
def _loop():
    lock = open(LOCK, 'w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return
    while True:
        try:
            sync_daily()
            sync_ticks()
        except Exception as e:
            print(f'[txf] sync: {e}', flush=True)
        # 期交所日盤收盤後約 15:00 出日行情、逐筆檔；每 30 分鐘檢查一次就夠
        time.sleep(1800)


@bp.route('/api/tw/txf/chart')
def api_chart():
    period = request.args.get('period', 'D')
    session = request.args.get('session', 'day')
    if period not in ('1', '5', '15', '60', 'D', 'W', 'M') or session not in ('day', 'all'):
        return jsonify(error='參數錯誤'), 400
    return jsonify(chart(period, session))


@bp.route('/api/tw/txf/quote')
def api_quote():
    return jsonify(quote())


def init(app, login_required):
    app.register_blueprint(bp)      # 登入檢查由 auth 的 before_request 統一處理
    if not os.environ.get('TW_BOARD_NO_BG'):
        threading.Thread(target=_loop, daemon=True).start()
