"""美股持股持續分析：每個帳號一份清單（股票、ETF、加密貨幣），背景定時更新、記錄每天的變化。

- 美股開盤時每 15 分鐘、其他時間每小時更新一次價格；財務與分析師資料每天一次。
- 狀態（偏多／中性／偏空）是固定規則加總：均線位置、EPS 預估修正、目標價空間，頁面上列出每一條理由。
  它描述現況，沒有經過回測，不是買賣建議。
- 事件（穿越均線、異常漲跌、一年新高新低、財報將至…）只用「已收盤」的日 K 判斷，避免盤中反覆觸發；
  寫進 events 表累積成時間軸，使用者可選擇推播。
- 三關（價格、前景、趨勢）回答「現在能不能買」：三關都過才是「可考慮」，見 gates()。
  只有趨勢關加停損用股價回測過（現有 S&P 500＋Nasdaq-100 成分股，2005～2026，隔天照前一天顯示的停損賣）：
  年化約 9.8%、最大跌幅 21%，SPY 是 11%、55%。價格和前景兩關沒有歷史預估資料，無法回測，改用長期追蹤驗證。
- 長期追蹤：每個收盤日把檢查過的公司三關判斷存進 daily 表（日後才有當時的估值與預估可回測），新推薦開一筆 trade，
  隔天開盤買、照前一天顯示的停利停損隔天開盤賣，和同期間 SPY 比，見 update_track()。
- 適合買進價：下限是 50／200 日均線較高者（跌破代表趨勢轉弱），上限是財報買進價、且不超過下限加 2 倍 ATR（不追高）。
  只用已收盤的日 K 計算，所以盤中不會跳動；每天存一筆到 plan 表，看得到歷史變化。
- 適合賣出價：見 sell()。停利是合理價與分析師目標價較低者；停損是 200 日均線減 1 倍 ATR，只看這一條線，買進試算用的也是同一個。
  （原本用最近的支撐均線，會隨均線往下換；2005～2026 回測年化 9.2%，不如只看 200 日均線的 9.8%。）
- 大廠推薦：在美國掛牌、市值最大的 100 家公司（含台積電等 ADR）每天收盤後跑同一套三關，全部過關、且合理價信心不是「低」的才列出，見 big_picks()。
  另外檢查 CYBER 名單裡的其他資安股，只列在「資安」分類。
股數與成本可以不填；填了才計算市值、損益與權重。
"""
import os
import re
import json
import time
import fcntl
import sqlite3
import threading

import numpy as np
import pandas as pd
import yfinance as yf
from flask import Blueprint, jsonify, render_template, request

import fa_scan
import financials
import notify
import picks
import quant
import userdata
import yahoo_fix

bp = Blueprint('us_watch', __name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, 'us_watch.db')
LOCK_FILE = os.path.join(BASE_DIR, '.us_watch.lock')
KEY = 'us_watch'                  # {'items': [{'code', 'shares', 'cost'}], 'notify': bool}
MAX_ITEMS = 60
FUND_TTL = 12 * 3600       # 每天美股收盤後那次更新一定會重抓
CRYPTO = {'BTC', 'ETH', 'SOL', 'XRP', 'DOGE', 'ADA', 'BNB'}       # 直接輸入 BTC 時當成比特幣
# 產業分類：Yahoo 只分到「科技」，這裡把半導體、資安、軟體拆出來。Yahoo 沒有資安類（都算軟體），所以用名單
CYBER = set('PANW CRWD FTNT ZS OKTA S CHKP GEN TENB QLYS RPD VRNS NET RBRK SAIL NTSK'.split())
SECTORS = {'Technology': '科技', 'Communication Services': '通訊服務', 'Healthcare': '醫療', 'Financial Services': '金融', 'Consumer Cyclical': '非必需消費',
           'Consumer Defensive': '必需消費', 'Industrials': '工業', 'Energy': '能源', 'Basic Materials': '原物料', 'Utilities': '公用事業', 'Real Estate': '不動產'}
GROUPS = ['半導體', '資安', '軟體', '其他科技', *list(SECTORS.values())[1:]]
_CODE = re.compile(r'^[A-Z0-9]{1,8}([.\-][A-Z]{1,3})?$')


def _db():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.execute('PRAGMA journal_mode=WAL')
    return con


def init_db():
    with _db() as con:
        con.executescript('''
        CREATE TABLE IF NOT EXISTS snap(code TEXT PRIMARY KEY, updated REAL, data TEXT);
        CREATE TABLE IF NOT EXISTS fund(code TEXT PRIMARY KEY, updated REAL, data TEXT);
        CREATE TABLE IF NOT EXISTS events(date TEXT, code TEXT, key TEXT, tone TEXT, text TEXT, PRIMARY KEY(date, code, key));
        CREATE TABLE IF NOT EXISTS big(code TEXT PRIMARY KEY, mcap REAL, updated REAL);
        CREATE TABLE IF NOT EXISTS daily(date TEXT, code TEXT, price REAL, result TEXT, sl REAL, tp REAL, sell TEXT, data TEXT, PRIMARY KEY(date, code));
        CREATE TABLE IF NOT EXISTS trade(code TEXT, date TEXT, grp TEXT, name TEXT, price REAL, extra INTEGER, entry_date TEXT, entry REAL, last_date TEXT, last REAL,
                                         ret REAL, spy REAL, exit_date TEXT, why TEXT, PRIMARY KEY(code, date));
        CREATE TABLE IF NOT EXISTS plan(date TEXT, code TEXT, close REAL, lo REAL, hi REAL, result TEXT, PRIMARY KEY(date, code));
        ''')
        for col in ('tp REAL', 'sl REAL', 'sell TEXT'):           # 舊資料庫補欄位；兩個服務同時啟動時可能已被另一個加好
            try:
                con.execute(f'ALTER TABLE plan ADD COLUMN {col}')
            except sqlite3.OperationalError:
                pass


def normalize(raw):
    c = str(raw or '').strip().upper()
    if c in CRYPTO:
        return c + '-USD'
    c = c.replace('.', '-')
    return c if _CODE.match(c) else None


def is_crypto(code):
    return code.endswith('-USD')


# ── 分析 ──────────────────────────────────────────────────────────────
def _f(v, d=4):
    v = quant._num(v)
    return None if v is None else round(v, d)


def _rsi(c, n=14):
    d = c.diff()
    up, dn = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean(), (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn.replace(0, np.nan))


def closed_bars(df, code, now=None):
    """去掉還沒收盤的最後一根。"""
    now = now or pd.Timestamp.now(tz='UTC')
    if is_crypto(code):
        today, done = now.strftime('%Y-%m-%d'), False
    else:
        ny = now.tz_convert('America/New_York')
        today, done = ny.strftime('%Y-%m-%d'), ny.hour * 100 + ny.minute >= 1615
    return df if done or df.index[-1].strftime('%Y-%m-%d') != today else df.iloc[:-1]


def technicals(df, code):
    c = df['Close']
    n, last = len(c), float(c.iloc[-1])
    ma = {k: float(c.tail(k).mean()) if n >= k else None for k in (20, 50, 200)}
    yr = df.tail(365 if is_crypto(code) else 252)
    ret = c.pct_change().dropna()
    per = 365 if is_crypto(code) else 252
    tr = pd.concat([df['High'] - df['Low'], (df['High'] - c.shift()).abs(), (df['Low'] - c.shift()).abs()], axis=1).max(axis=1)
    ago = lambda k: _f(last / float(c.iloc[-1 - k]) - 1) if n > k else None
    hi, lo = float(yr['High'].max()), float(yr['Low'].min())
    return {'price': last, 'date': str(c.index[-1].date()), 'bars': n, 'chg': ago(1),
            'm1': ago(30 if per == 365 else 21), 'm3': ago(91 if per == 365 else 63),
            'ma20': _f(ma[20]), 'ma50': _f(ma[50]), 'ma200': _f(ma[200]),
            'rsi': _f(_rsi(c).iloc[-1], 1) if n >= 20 else None, 'hi': hi, 'lo': lo, 'off_hi': _f(last / hi - 1),
            'full_year': n >= 250, 'vol': _f(ret.tail(60).std() * per ** .5) if n >= 20 else None,
            'atr': _f(tr.tail(14).mean()) if n >= 15 else None,
            'spark': [round(float(x), 4) for x in c.tail(60)]}


def verdict(t, f):
    """固定規則：每條 +1／-1，除以可判斷的條數。回傳 (狀態, [(方向, 理由)])。"""
    why = []
    add = lambda ok, a, b: why.append((1, a) if ok else (-1, b))
    p = t['price']
    if t['ma50']:
        add(p >= t['ma50'], '股價在 50 日均線之上', '股價在 50 日均線之下')
    if t['ma200']:
        add(p >= t['ma200'], '股價在 200 日均線之上', '股價在 200 日均線之下')
        add(t['ma50'] >= t['ma200'], '50 日均線高於 200 日均線', '50 日均線低於 200 日均線')
    if not why:
        return 'na', [(0, f"只有 {t['bars']} 天資料，還不能判斷趨勢")]
    r = f.get('rev1')
    if r is not None:
        why.append((1 if r > .02 else -1 if r < -.02 else 0, f'明年 EPS 預估近 90 天{"上修" if r > 0 else "下修" if r < 0 else "持平"} {"超過 100%" if abs(r) >= 1 else f"{abs(r) * 100:.1f}%"}'))
    if f.get('target') and (f.get('analysts') or 0) >= 5:
        u = f['target'] / p - 1
        why.append((1 if u > .15 else -1 if u < 0 else 0, f"{f['analysts']:.0f} 位分析師平均目標價{'高' if u >= 0 else '低'}於現價 {abs(u) * 100:.0f}%"))
    s = sum(x for x, _ in why) / len(why)
    return ('bull' if s >= .5 else 'bear' if s <= -.4 else 'neutral'), why


REC_ZH = dict(fa_scan.LEVELS)
SIBLING = {'GOOG': 'GOOGL', 'GOOGL': 'GOOG'}      # 同公司不同股別，估價應該接近


def _scan_ratings(codes):
    """每晚財報掃描的最新結果（只有 S&P 500 與 Nasdaq-100）。"""
    if not codes:
        return {}
    with fa_scan._db() as con:
        rows = con.execute(f"""SELECT s.code, s.rec, s.fair, s.buy_below, s.conf, s.date FROM snaps s JOIN
            (SELECT code, MAX(date) d FROM snaps WHERE market='us' AND code IN ({','.join('?' * len(codes))}) GROUP BY code) m
            ON s.code=m.code AND s.date=m.d WHERE s.market='us'""", sorted(codes)).fetchall()
    return {r[0]: dict(zip(('rec', 'fair', 'buy_below', 'conf', 'date'), r[1:])) for r in rows}


def zone(r, fa, trusted):
    """適合買進的價格區間 (下限, 上限, 說明)；沒有合適價格時前兩項是 None。"""
    if not r.get('atr'):
        return None, None, '資料不足'
    lo = max(r['ma50'], r['ma200'])
    hi = lo + 2 * r['atr']
    if r.get('type') == 'EQUITY':
        if not trusted:
            return None, None, '合理價無法確認'
        hi = min(hi, fa['buy_below'])
    if lo > hi:
        return None, None, f"目前沒有：財報買進價 {fa['buy_below']:,.2f} 低於均線 {lo:,.2f}，便宜時趨勢已轉弱"
    return round(lo, 2), round(hi, 2), ''


def sell(r, fa, gs, trusted):
    """持有的人什麼價位賣。tp 到了分批賣、sl 跌破就賣；state：hold 續抱、take 已到停利、cut 已跌破停損、weak 趨勢已破先減碼。"""
    p, m20, m50, m200, atr = r['price'], r.get('ma20'), r.get('ma50'), r.get('ma200'), r.get('atr')
    if not m50 or not m200 or not atr:
        return {'state': 'na', 'text': '上市未滿 200 個交易日，算不出賣出價'}
    cand = []
    if trusted and fa and fa.get('fair') and fa.get('conf') != 'low':
        cand.append((fa['fair'], '合理價'))
    if r.get('target') and (r.get('analysts') or 0) >= 5:
        cand.append((r['target'], '分析師平均目標價'))
    tp, src = min(cand) if cand else (None, '')
    eq = r.get('type') == 'EQUITY'
    sound = eq and gs[0]['state'] in ('ok', 'part') and gs[1]['state'] == 'ok'
    sl, why = m200 - atr, f'200 日均線 {m200:,.2f} 減 1 倍 ATR'
    if p < sl:
        return {'state': 'cut', 'tp': None, 'sl': round(sl, 2),
                'text': f'已跌破停損 {sl:,.2f}（{why}），現價低 {(1 - p / sl) * 100:.1f}%，照規則該賣出；站回 {m200:,.2f} 之前不要加碼'}
    # 前景或價格也沒過關：不等目標價，反彈就先減碼。個股看 200 日均線；ETF 沒有這兩關，兩條均線都破才算
    if not sound and (p < m200 if eq else p < min(m50, m200)):
        tp, src = min(m for m in (m20, m50, m200) if m and m > p), '上方最近的均線'
    out = {'tp': round(tp, 2) if tp else None, 'sl': round(sl, 2), 'state': 'hold'}
    stop_txt = f'跌破 {sl:,.2f}（{why}）就賣'
    if tp and p >= tp:
        out.update(state='take', text=f'現價已高於{src} {tp:,.2f}，可以分批賣；其餘{stop_txt}')
    elif src == '上方最近的均線':
        out.update(state='weak', text=f'趨勢已破，反彈到 {tp:,.2f}（{src}）附近先減碼；{stop_txt}')
    else:
        out['text'] = (f'續抱，漲到 {tp:,.2f}（{src}）分批賣；' if tp else '續抱，沒有合理價可參考，跟著停損走；') + stop_txt
    return out


def gates(r, fa=None, sib=None):
    """三關判斷。r：價格與預估；fa：財報建議；sib：同公司另一股別的財報建議。
    每關 ok／part（只過一半）／no／na。結論 buy 可考慮、wait 等待、no 不買、na 資料不足。"""
    p, eq = r['price'], r.get('type') == 'EQUITY'
    out, notes = [], []
    if eq:
        if not fa or not fa.get('buy_below'):
            g = ('na', '算不出合理價，無法判斷')
        else:
            txt = f"財報建議「{REC_ZH.get(fa['rec'], fa['rec'])}」，買進價 {fa['buy_below']:,.2f} 以下"
            if fa['rec'] in ('buy', 'accumulate') and p <= fa['buy_below']:
                g = ('ok', txt)
            else:
                g = ('no', txt + ('，現價太高' if p > fa['buy_below'] else ''))
            if fa.get('conf') == 'low':
                notes.append('合理價的估算信心低，不要只因為看起來便宜就買')
            if sib and sib['rec'] != fa['rec']:
                g = ('part' if g[0] == 'ok' else g[0], g[1] + '；但同公司另一股別的估價差很多，先不採信')
        out.append(dict(name='價格合理', state=g[0], text=g[1]))
        v = r.get('rev1')
        size = '' if v is None else '超過 100%' if abs(v) >= 1 else f'{abs(v) * 100:.1f}%'
        out.append(dict(name='前景沒變差', state='na' if v is None else 'ok' if v > 0 else 'no' if v < 0 else 'part',
                        text='沒有分析師預估' if v is None else f'明年 EPS 預估近 90 天上修 {size}' if v > 0 else f'明年 EPS 預估近 90 天下修 {size}' if v < 0 else '明年 EPS 預估近 90 天沒有變動'))
    m50, m200 = r.get('ma50'), r.get('ma200')
    if not m50 or not m200:
        out.append(dict(name='趨勢向上', state='na', text=f"只有 {r['bars']} 天資料，200 日均線還算不出來"))
        return {'result': 'na', 'gates': out, 'notes': notes, 'next': '等上市滿 200 個交易日再判斷', 'sell': sell(r, fa, out, False)}
    above = (p >= m50) + (p >= m200)
    need = [f'站回 {k} 日均線 {m:,.2f}' for k, m in ((50, m50), (200, m200)) if p < m]
    out.append(dict(name='趨勢向上', state=('no', 'part', 'ok')[above], text='股價在 50 日與 200 日均線之上' if above == 2 else '還沒' + '、'.join(need)))
    if not eq:
        notes.append('ETF 與加密貨幣沒有財報可判斷，只看趨勢這一關')
    states = [g['state'] for g in out]
    lo, hi, znote = zone(r, fa, eq and states[0] in ('ok', 'no') and bool(fa))
    if eq and ((fa and fa['rec'] == 'avoid') or (states[1] == 'no' and p < m200)):
        lo, hi, znote = None, None, '不買'
        res, nxt = 'no', '財報建議「避開」' if fa and fa['rec'] == 'avoid' else '前景在下修，股價也在 200 日均線之下'
    elif all(s == 'ok' for s in states):
        res, nxt = 'buy', '分 2～3 次買，不要一次買滿'
        if hi and p > hi:
            res, nxt = 'wait', f'漲離均線太遠，等拉回到 {hi:,.2f} 以下'
        elif r.get('days_to_earnings') is not None and 0 <= r['days_to_earnings'] <= 7:
            res, nxt = 'wait', f"{r['earnings']} 公布財報，公布後再看"
        elif (r.get('rsi') or 0) >= 70:
            notes.append(f"RSI {r['rsi']:.0f}，短線過熱，等拉回比較好")
    else:
        res, todo = 'wait', []
        if eq and states[0] != 'ok':
            todo.append(f"跌到買進價 {fa['buy_below']:,.2f} 以下" if states[0] == 'no' and p > fa['buy_below'] else '財報建議轉為買進' if states[0] == 'no' else '合理價能確認')
        if eq and states[1] != 'ok':
            todo.append('EPS 預估轉為上修')
        nxt = '等' + '、'.join(todo + need)
    g = {'result': res, 'gates': out, 'notes': notes, 'next': nxt}
    g.update(lo=lo, hi=hi, zone_note=znote, sell=sell(r, fa, out, states[0] != 'part'))
    if lo and m200 > r['atr']:
        stop = m200 - r['atr']                                  # 和 sell() 的停損相同
        ref = p if lo <= p <= hi else lo                        # 不在區間內就以下限試算
        # 每檔最多虧總資金 1%，換算成每 1 萬美元資金的股數上限
        n = min(100 / (ref - stop), 10000 / ref)
        g.update(ref=round(ref, 2), stop=round(stop, 2), per10k=round(n, 4) if is_crypto(r['code']) else int(n))
    return g


def find_events(df, code, f):
    """已收盤的最後一天發生的事：[(key, 好壞, 文字)]。"""
    out = []
    c = df['Close']
    if len(c) < 22:
        return out
    a, b = float(c.iloc[-2]), float(c.iloc[-1])
    for k in (50, 200):
        if len(c) > k:
            m = c.rolling(k).mean()
            m0, m1 = float(m.iloc[-2]), float(m.iloc[-1])
            if a < m0 and b >= m1:
                out.append((f'ma{k}', 'up', f'站上 {k} 日均線（{m1:,.2f}）'))
            elif a >= m0 and b < m1:
                out.append((f'ma{k}', 'down', f'跌破 {k} 日均線（{m1:,.2f}）'))
    chg, sd = b / a - 1, float(c.pct_change().iloc[-61:-1].std())
    if sd and abs(chg) >= max(2.5 * sd, .03):
        out.append(('move', 'up' if chg > 0 else 'down', f'單日{"大漲" if chg > 0 else "大跌"} {abs(chg) * 100:.1f}%，是平常波動的 {abs(chg) / sd:.1f} 倍'))
    if len(c) >= 252:
        prev = c.iloc[-252:-1]
        if b > prev.max():
            out.append(('hi', 'up', '收盤創一年新高'))
        elif b < prev.min():
            out.append(('lo', 'down', '收盤創一年新低'))
    r = _rsi(c)
    r0, r1 = float(r.iloc[-2]), float(r.iloc[-1])
    if r0 < 70 <= r1:
        out.append(('rsi', 'info', f'RSI 升到 {r1:.0f}，短線過熱'))
    elif r0 > 30 >= r1:
        out.append(('rsi', 'info', f'RSI 降到 {r1:.0f}，短線超賣'))
    if f.get('earnings'):
        left = (pd.Timestamp(f['earnings']) - c.index[-1].tz_localize(None).normalize()).days
        if 0 <= left <= 7:
            out.append(('earn:' + f['earnings'], 'info', f"財報預計 {f['earnings']} 公布，公布前後波動通常會放大"))
    return out


# ── 更新 ──────────────────────────────────────────────────────────────
def fetch_fund(code):
    tk = yf.Ticker(code)
    i = quant._guard(lambda: tk.info) or {}
    if not i.get('quoteType'):
        return None
    f = {'name': i.get('longName') or i.get('shortName') or code, 'type': i['quoteType'], 'sector': i.get('sector'), 'industry': i.get('industry')}
    if f['type'] == 'EQUITY':
        cal = quant._guard(lambda: tk.calendar)
        dates = (cal or {}).get('Earnings Date') if isinstance(cal, dict) else None
        f.update({'fpe': _f(i.get('forwardPE'), 1), 'target': _f(i.get('targetMeanPrice')), 'target_lo': _f(i.get('targetLowPrice')),
                  'target_hi': _f(i.get('targetHighPrice')), 'analysts': _f(i.get('numberOfAnalystOpinions'), 0), 'rec': _f(i.get('recommendationMean'), 2),
                  'rev_g': _f(i.get('revenueGrowth')), 'op_margin': _f(i.get('operatingMargins')), 'mcap': _f(i.get('marketCap'), 0),
                  'short_pct': _f(i.get('shortPercentOfFloat')), 'fcf': _f(i.get('freeCashflow'), 0),
                  'rev1': _f(quant._revision(quant._guard(lambda: tk.eps_trend), '+1y')),
                  'earnings': str(dates[0]) if dates else None})
        res = quant._guard(lambda: financials.analyze(code)[0])
        if res:
            fv = res.get('fair') or {}
            f['fa'] = {'rec': res['rec']['level'], 'fair': fv.get('value'), 'buy_below': fv.get('buy_below'), 'conf': fv.get('confidence')}
    return f


def _load(table, codes=None):
    with _db() as con:
        rows = con.execute(f'SELECT code, updated, data FROM {table}').fetchall()
    return {c: (u, json.loads(d)) for c, u, d in rows if codes is None or c in codes}


def _save(table, code, data):
    with _db() as con:
        con.execute(f'INSERT OR REPLACE INTO {table} VALUES(?,?,?)', (code, time.time(), json.dumps(picks._clean(data), ensure_ascii=False)))


def _fill_crypto(df, code):
    """Yahoo 的加密貨幣日線常漏掉前一天，漲跌會變成跨兩天；最近 4 天有缺就用小時線補。"""
    want = pd.date_range(end=df.index[-1], periods=4, freq='D')
    miss = want.difference(df.index)
    if not len(miss):
        return df
    h = quant._guard(lambda: yf.Ticker(code).history(period='5d', interval='1h', auto_adjust=True))
    if h is None or h.empty:
        return df
    g = h.tz_convert('UTC').resample('1D')
    d = pd.DataFrame({'Open': g['Open'].first(), 'High': g['High'].max(), 'Low': g['Low'].min(), 'Close': g['Close'].last()}).dropna()
    d = d[d.index.isin(miss)]
    return pd.concat([df, d]).sort_index() if len(d) else df


def refresh(codes):
    """更新這些代碼；回傳這次新出現的事件 [(代碼, 文字)]。限流時往外丟 quant.RateLimited。"""
    funds, known, new = _load('fund'), set(_load('snap')), []
    for code in codes:
        hit = funds.get(code)
        f = hit[1] if hit else None
        if not hit or time.time() - hit[0] > FUND_TTL:
            fresh = fetch_fund(code)
            if fresh:
                f = fresh
                _save('fund', code, f)
        df = quant._guard(lambda: yf.Ticker(code).history(period='2y', interval='1d', auto_adjust=True, keepna=True))
        if df is None or df.empty or not f:
            continue
        df = _fill_crypto(df.dropna(subset=['Close']), code) if is_crypto(code) else quant._guard(lambda: yahoo_fix.fill_missing(df, code))
        if df is None or df.empty:
            continue
        t = technicals(df, code)
        lv, why = verdict(t, f)
        rets = df['Close'].pct_change().dropna().tail(120)
        t.update(level=lv, why=why, rets={str(d.date()): round(float(v), 5) for d, v in rets.items()})
        done = closed_bars(df, code)
        if len(done):
            c = technicals(done, code)
            t['closed'] = {k: c[k] for k in ('date', 'price', 'ma20', 'ma50', 'ma200', 'atr', 'rsi', 'bars')}
        _save('snap', code, t)
        if len(done):
            day = str(done.index[-1].date())
            with _db() as con:
                for key, tone, text in find_events(done, code, f):
                    if key.startswith('earn:') and con.execute('SELECT 1 FROM events WHERE code=? AND key=?', (code, key)).fetchone():
                        continue                                    # 同一次財報只提醒一次
                    n = con.execute('INSERT OR IGNORE INTO events VALUES(?,?,?,?,?)', (day, code, key, tone, text)).rowcount
                    if n and code in known:                         # 剛加入的股票不推播既有事件
                        new.append((code, text))
    _save_plan(codes)
    return new


def decide(code, f, t, scan, live=True):
    """現價（live）或收盤價對照「已收盤日 K」算出的均線與波動。"""
    c = t.get('closed') or t
    r = {'code': code, 'type': f.get('type'), 'rev1': f.get('rev1'), 'earnings': f.get('earnings'),
         'target': f.get('target'), 'analysts': f.get('analysts'), **c}
    if live:
        r.update(price=t['price'], rsi=t['rsi'])
    if r['earnings']:
        r['days_to_earnings'] = (pd.Timestamp(r['earnings']) - pd.Timestamp.now(tz='America/New_York').tz_localize(None).normalize()).days
    return gates(r, scan.get(code), scan.get(SIBLING.get(code)))


def _ratings(codes):
    """財報建議：自己每天算的優先，沒有才用每晚掃描的；連同公司另一股別一起查。"""
    codes = _with_sibling(codes)
    out = _scan_ratings(codes)
    out.update({c: f['fa'] for c, (_, f) in _load('fund', codes).items() if f.get('fa')})
    return out


def _with_sibling(codes):
    return set(codes) | {SIBLING[c] for c in codes if c in SIBLING}


def _save_plan(codes):
    """把最近一個收盤日的買進價存起來；財報掃描較晚完成，同一天會重算覆蓋。"""
    codes = set(codes)
    snaps, funds, scan = _load('snap', codes), _load('fund', codes), _ratings(codes)
    with _db() as con:
        for code, (_, t) in snaps.items():
            c = t.get('closed')
            if c and code in funds:
                g = decide(code, funds[code][1], t, scan, live=False)
                con.execute('INSERT OR REPLACE INTO plan(date, code, close, lo, hi, result, tp, sl, sell) VALUES(?,?,?,?,?,?,?,?,?)',
                            (c['date'], code, c['price'], g.get('lo'), g.get('hi'), g['result'], g['sell'].get('tp'), g['sell'].get('sl'), g['sell']['state']))


def _market_open(now=None):
    ny = (now or pd.Timestamp.now(tz='UTC')).tz_convert('America/New_York')
    return ny.weekday() < 5 and 930 <= ny.hour * 100 + ny.minute <= 1630


# ── 大廠推薦 ──────────────────────────────────────────────────────────
BIG_CAP, BIG_N = 5e10, 100          # 先抓市值 500 億以上，再取最大的 100 家
BIG_TOP = 10
_COMMON = re.compile(r'^[A-Z]{1,5}(-[AB])?$')          # 排除特別股（JPM-PC、BAC-PK…）


def sync_big():
    """市值最大的 100 家（普通股與 ADR），加上名單裡其他資安股；每天更新一次。抓不到就沿用舊名單。"""
    from yfinance import EquityQuery as Q
    q = Q('and', [Q('eq', ['region', 'us']), Q('gt', ['intradaymarketcap', BIG_CAP]), Q('is-in', ['exchange', 'NMS', 'NYQ'])])
    res = quant._guard(lambda: yf.screen(q, sortField='intradaymarketcap', sortAsc=False, size=250))
    rows, seen = [], set()
    for x in (res or {}).get('quotes', []):
        name = x.get('longName') or x.get('shortName')
        if not x.get('marketCap') or not _COMMON.match(x['symbol']) or name in seen or x['symbol'] == 'BRK-A':
            continue
        seen.add(name)                                   # 同公司多種股別只留市值大的
        rows.append((x['symbol'], x['marketCap'], time.time()))
    rows = sorted(rows, key=lambda r: -r[1])[:BIG_N]
    if len(rows) < 20:
        return False
    rows += [(c, None, time.time()) for c in sorted(CYBER - {r[0] for r in rows})]      # 市值不到前 100 的資安股也檢查，mcap 留空當記號
    with _db() as con:
        con.execute('DELETE FROM big')
        con.executemany('INSERT INTO big VALUES(?,?,?)', rows)
    return True


def _big():
    with _db() as con:
        return dict(con.execute('SELECT code, mcap FROM big ORDER BY mcap DESC').fetchall())


def refresh_big(force=False):
    """每晚財報掃描完成後，把大廠更新到同一個收盤日；中途限流或重啟，下次只補沒做完的。"""
    with fa_scan._db() as con:
        day = con.execute("SELECT MAX(date) FROM runs WHERE market='us' AND finished IS NOT NULL").fetchone()[0]
    if not day:
        return
    with _db() as con:
        last = con.execute('SELECT MAX(updated) FROM big').fetchone()[0] or 0
    if time.time() - last > FUND_TTL and (force or fa_scan._offpeak(pd.Timestamp.now(tz='Asia/Taipei'))):
        sync_big()
    codes = _big()
    snaps = _load('snap', set(codes))
    for c in codes:
        if c in snaps and ((snaps[c][1].get('closed') or {}).get('date') or '') >= day:
            continue
        if not force and not fa_scan._offpeak(pd.Timestamp.now(tz='Asia/Taipei')):
            return
        refresh([c])
        time.sleep(1)
    update_track()


def big_picks(live=True):
    """(推薦, 只差趨勢且距離 3% 內的, 全部檢查過的, 資料日期)。依合理價空間排序，不混入主觀判斷。"""
    caps = _big()
    codes = set(caps)
    snaps, funds, scan = _load('snap', codes), _load('fund', codes), _ratings(codes)
    ok, near, every, day = [], [], [], None
    for c in codes:
        t, f = snaps.get(c, (0, None))[1], funds.get(c, (0, None))[1]
        if not t or not f or not t.get('closed'):
            continue
        day = max(day or '', t['closed']['date'])
        fa = scan.get(c) or {}
        g = decide(c, f, t, scan, live)
        if not live:
            t = dict(t, price=t['closed']['price'], rsi=t['closed'].get('rsi'))
        row = {'code': c, 'name': f['name'], 'sector': f.get('sector'), 'group': group(c, f), 'result': g['result'], 'rec': fa.get('rec'), 'gates': [x['state'] for x in g['gates']], 'closed': t['closed']['date'], 'mcap': caps[c] or f.get('mcap'), 'extra': caps[c] is None, 'price': t['price'], 'chg': t['chg'], 'rsi': t['rsi'],
               'vol': t['vol'], 'lo': g.get('lo'), 'hi': g.get('hi'), 'stop': g.get('stop') if g['result'] == 'buy' else g['sell'].get('sl'), 'per10k': g.get('per10k'), 'tp': g['sell'].get('tp'), 'sell': g['sell']['state'], 'fair': fa.get('fair'), 'conf': fa.get('conf'),
               'upside': fa['fair'] / t['price'] - 1 if fa.get('fair') else None, 'rev1': f.get('rev1'), 'earnings': f.get('earnings'), 'notes': g['notes'], 'next': g['next'], 'updated': snaps[c][0]}
        every.append(row)
        if fa.get('conf') not in ('mid', 'high') or not g.get('lo'):
            if g['result'] == 'buy':                       # 三關過了但合理價不可靠：不推薦，看產業時也要講清楚
                row.update(result='wait', next='三關都過，但合理價信心低，不列入推薦')
            continue
        if row['extra']:                                   # 不是大廠：只出現在資安分類，不進大廠推薦
            continue
        if g['result'] == 'buy':
            ok.append(row)
        elif g['result'] == 'wait' and [x['state'] for x in g['gates']][:2] == ['ok', 'ok'] and (t['price'] >= g['lo'] * .97) and t['price'] <= g['hi'] * 1.03:
            near.append(row)
    key = lambda r: -r['upside'] if r['upside'] is not None else 9
    order = {'buy': 0, 'wait': 1, 'no': 2}
    return sorted(ok, key=key), sorted(near, key=key), sorted(every, key=lambda r: (order.get(r['result'], 3), key(r))), day


@bp.route('/api/us/big')
def api_big():
    ok, near, every, day = big_picks()
    mine = {i['code'] for i in (userdata.get(userdata.current(), KEY) or {}).get('items', [])}
    for r in every:
        r['mine'] = r['code'] in mine
    top = ok[:BIG_TOP]
    sec = pd.Series([r['sector'] for r in top if r['sector']]).value_counts()
    return jsonify(picks._clean({'rows': top, 'more': len(ok) - len(top), 'near': near[:6], 'all': every, 'checked': sum(not r['extra'] for r in every), 'extra': sum(r['extra'] for r in every),
                                 'groups': [[g, k] for g in GROUPS if (k := sum(r['group'] == g for r in every))], 'total': len(_big()), 'date': day,
                                 'crowded': {'sector': SECTORS.get(sec.index[0], sec.index[0]), 'n': int(sec.iloc[0])} if len(sec) and len(top) >= 3 and sec.iloc[0] >= len(top) / 2 else None}))


# ── 長期追蹤 ──────────────────────────────────────────────────────────
def follow(px, spy, signal, plans):
    """一筆推薦照規則走到現在。px、spy 是還原權值日 K；plans：{日期: (收盤價, 停利, 停損, sell 狀態)}。
    推薦隔天開盤買；某天收盤碰到前一天顯示的停利或停損，再隔天開盤賣。還沒開盤可買時回傳 None。"""
    px = px.assign(d=[str(x.date()) for x in px.index]).set_index('d')
    s = spy.assign(d=[str(x.date()) for x in spy.index]).set_index('d')
    days = [d for d in px.index if d > signal and d in s.index]
    if not days or signal not in px.index:
        return None
    first, why, out = days[0], None, None
    seen, close = signal, px['Close']
    for d in days:
        if why:
            out = d
            break
        p = plans.get(seen)
        if p and p[0]:                                   # 用漲跌幅比，分割或除息不會誤判
            now = p[0] * close[d] / close[seen]
            why = '停損' if p[2] and now < p[2] else '停利' if p[1] and p[3] != 'weak' and now >= p[1] else None
        if d in plans:
            seen = d
    k, col = (out, 'Open') if out else (days[-1], 'Close')
    entry = float(px['Open'][first])
    return {'entry_date': first, 'entry': entry, 'last_date': k, 'last': float(px[col][k]), 'ret': float(px[col][k]) / entry - 1,
            'spy': float(s[col][k]) / float(s['Open'][first]) - 1, 'exit_date': out, 'why': why}


def update_track():
    """大廠全部更新到同一個收盤日後跑一次：存當天判斷、開新的推薦、更新還沒結束的。"""
    _, _, every, _ = big_picks(live=False)
    if not every:
        return
    day = pd.Series([r['closed'] for r in every]).mode().iloc[-1]
    every = [r for r in every if r['closed'] == day]
    with _db() as con:
        if not con.execute('SELECT 1 FROM daily WHERE date=? LIMIT 1', (day,)).fetchone():       # 存過就不改，避免事後用新資料改寫
            keep = ('group', 'gates', 'rec', 'fair', 'conf', 'rev1', 'lo', 'hi', 'mcap', 'extra')
            con.executemany('INSERT INTO daily VALUES(?,?,?,?,?,?,?,?)',
                            [(day, r['code'], r['price'], r['result'], r['stop'], r['tp'], r['sell'], json.dumps(picks._clean({k: r.get(k) for k in keep}), ensure_ascii=False)) for r in every])
            held = {c for c, in con.execute('SELECT code FROM trade WHERE exit_date IS NULL')}
            con.executemany('INSERT OR IGNORE INTO trade(code, date, grp, name, price, extra) VALUES(?,?,?,?,?,?)',
                            [(r['code'], day, r['group'], r['name'], r['price'], int(r['extra'])) for r in every if r['result'] == 'buy' and r['code'] not in held])
        todo = con.execute('SELECT code, date FROM trade WHERE exit_date IS NULL AND date < ? AND (last_date IS NULL OR last_date < ?)', (day, day)).fetchall()
        plans = {}
        for c in {c for c, _ in todo}:
            plans[c] = {d: tuple(x) for d, *x in con.execute('SELECT date, price, tp, sl, sell FROM daily WHERE code=?', (c,))}
    if not todo:
        return
    start = str((pd.Timestamp(min(d for _, d in todo)) - pd.Timedelta(days=7)).date())
    hist = lambda c: closed_bars(quant._guard(lambda: yahoo_fix.daily(c, start=start)).dropna(subset=['Open', 'Close']), c)
    spy = hist('SPY')
    for c, d in todo:
        r = follow(hist(c), spy, d, plans[c])
        if r:
            with _db() as con:
                con.execute(f"UPDATE trade SET {', '.join(k + '=?' for k in r)} WHERE code=? AND date=?", (*r.values(), c, d))


@bp.route('/api/us/track')
def api_track():
    with _db() as con:
        cur = con.execute('SELECT * FROM trade ORDER BY date DESC, code')
        rows = [dict(zip([x[0] for x in cur.description], r)) for r in cur.fetchall()]
        days, first, n = con.execute('SELECT COUNT(DISTINCT date), MIN(date), COUNT(*) FROM daily').fetchone()
    live, done = [r for r in rows if r['ret'] is not None], [r for r in rows if r['exit_date']]
    avg = lambda k: float(np.mean([r[k] for r in live])) if live else None
    return jsonify(picks._clean({'rows': rows[:100], 'n': len(rows), 'done': len(done), 'days': days, 'first': first, 'records': n, 'ret': avg('ret'), 'spy': avg('spy'),
                                 'win': sum(r['ret'] > 0 for r in done) / len(done) if done else None,
                                 'beat': sum(r['ret'] > r['spy'] for r in live) / len(live) if live else None}))


SENT_KEY = 'us_watch_sent'        # 每日買進價最後推播的資料日期


def send_daily(now=None):
    """開啟推播的帳號，每個美股收盤日送一次買進價（台北 08:00 後，財報掃描已跑完）。"""
    now = now or pd.Timestamp.now(tz='Asia/Taipei')
    if now.hour < 8:
        return
    for u, c in userdata.users_with(KEY):
        codes = [i['code'] for i in c.get('items', [])]
        if not c.get('notify') or not codes or not notify.ready(u):
            continue
        with _db() as con:
            q = ','.join('?' * len(codes))
            day = con.execute(f"SELECT MAX(date) FROM plan WHERE code IN ({q}) AND code NOT LIKE '%-USD'", codes).fetchone()[0]
            if not day or (userdata.get(u, SENT_KEY) or '') >= day:
                continue
            rows = con.execute(f"SELECT code, close, lo, hi, result FROM plan p WHERE code IN ({q}) AND lo IS NOT NULL AND result IN ('buy', 'wait') "
                               'AND date=(SELECT MAX(date) FROM plan WHERE code=p.code) ORDER BY result, code', codes).fetchall()
            out = con.execute(f"SELECT code, close, tp, sl, sell FROM plan p WHERE code IN ({q}) AND (sell='take' OR sell='cut' AND COALESCE((SELECT sell FROM plan WHERE code=p.code AND date<p.date ORDER BY date DESC LIMIT 1), '')<>'cut') "      # 跌破停損只在第一天通知
                             
                              'AND date=(SELECT MAX(date) FROM plan WHERE code=p.code) ORDER BY code', codes).fetchall()
        userdata.put(u, SENT_KEY, day)
        sells = [f"{show(r[0])} 收盤 {r[1]:,.2f}，" + (f'已到停利價 {r[2]:,.2f}' if r[4] == 'take' else f'已跌破停損價 {r[3]:,.2f}') for r in out]
        line = lambda r: f'{show(r[0])} {r[2]:,.2f}～{r[3]:,.2f}（收盤 {r[1]:,.2f}）'
        ok, wait = [line(r) for r in rows if r[4] == 'buy'], [line(r) for r in rows if r[4] == 'wait']
        notify.send(u, f'【買賣價位】{day[5:]} 收盤更新\n' + ('到賣出價：\n' + '\n'.join(sells) + '\n\n' if sells else '') + '可考慮買：' + ('\n' + '\n'.join(ok) if ok else '今天沒有') + ('\n\n等待買點：\n' + '\n'.join(wait) if wait else ''),
                    url='/us/holdings')


def run_once():
    users = [(u, c) for u, c in userdata.users_with(KEY) if c.get('items')]
    ok, near, _, _ = big_picks()                       # 推薦名單的現價跟著持股一起更新
    new = refresh(sorted({i['code'] for _, c in users for i in c['items']} | {r['code'] for r in ok[:BIG_TOP] + near[:6]}))
    for u, c in users:
        if not c.get('notify'):
            continue
        mine = {i['code'] for i in c['items']}
        msgs = [f'{show(code)} {text}' for code, text in new if code in mine]
        if msgs and notify.ready(u):
            notify.send(u, f'【美股持股】{len(msgs)} 則變化\n' + '\n'.join(msgs[:20]), url='/us/holdings')
    send_daily()
    refresh_big()


def _loop():
    lock = open(LOCK_FILE, 'w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        return
    time.sleep(45)
    while True:
        try:
            if time.time() >= fa_scan._cool_until:
                run_once()
        except quant.RateLimited:
            fa_scan._cool_until = time.time() + fa_scan.COOLDOWN
            print('[us_watch] rate limited, pausing', flush=True)
        except Exception as e:
            print(f'[us_watch] {e}', flush=True)
        time.sleep(900 if _market_open() else 3600)


# ── 查詢 ──────────────────────────────────────────────────────────────
def group(code, f):
    """產業分類；ETF、加密貨幣與沒有資料的回傳 None。"""
    ind, sec = f.get('industry') or '', f.get('sector')
    if code in CYBER:
        return '資安'
    if ind.startswith('Semiconductor'):
        return '半導體'
    if ind.startswith('Software'):
        return '軟體'
    return '其他科技' if sec == 'Technology' else SECTORS.get(sec, sec)


def show(code):
    return code[:-4] if is_crypto(code) else code


def _overview(rows, rets):
    cnt = {k: sum(r.get('level') == k for r in rows) for k in ('bull', 'neutral', 'bear', 'na')}
    df = pd.DataFrame({c: pd.Series(v) for c, v in rets.items()}).sort_index()
    corr = df.corr(min_periods=60) if len(df.columns) > 1 else pd.DataFrame()
    cs, pairs, vals = list(corr.columns), [], []
    for i, a in enumerate(cs):
        for b in cs[i + 1:]:
            v = corr.loc[a, b]
            if pd.notna(v):
                vals.append(v)
                if v >= .7:
                    pairs.append({'a': show(a), 'b': show(b), 'corr': round(float(v), 2)})
    pairs.sort(key=lambda x: -x['corr'])
    buy = {k: sum((r.get('buy') or {}).get('result') == k for r in rows) for k in ('buy', 'wait', 'no', 'na')}
    return {'count': cnt, 'buy': buy, 'pairs': pairs[:8], 'n_pairs': len(pairs), 'avg_corr': round(float(np.mean(vals)), 2) if vals else None}


def view(user):
    cfg = userdata.get(user, KEY) or {}
    items = cfg.get('items', [])
    codes = {i['code'] for i in items}
    snaps, funds = _load('snap', codes), _load('fund', codes)
    try:
        rank = {r['code']: r for r in (quant.ranking() or {}).get('rows', [])}
    except Exception as e:
        print(f'[us_watch] ranking: {e}')
        rank = {}
    sa = userdata.get(user, quant.MINE_KEY, {})
    scan = _ratings(codes)
    plans = {}
    if codes:
        with _db() as con:
            for d, c, close, lo, hi, res, tp, sl in con.execute(
                    f"SELECT date, code, close, lo, hi, result, tp, sl FROM plan WHERE code IN ({','.join('?' * len(codes))}) ORDER BY date DESC", sorted(codes)):
                if len(plans.setdefault(c, [])) < 10:
                    plans[c].append({'date': d, 'close': close, 'lo': lo, 'hi': hi, 'result': res, 'tp': tp, 'sl': sl})
    rows, rets, total = [], {}, 0
    for i in items:
        c = i['code']
        r = {'code': c, 'show': show(c), 'shares': i.get('shares'), 'cost': i.get('cost'), 'name': c}
        r.update(funds.get(c, (0, {}))[1])
        r['group'] = '加密貨幣' if is_crypto(c) else 'ETF' if r.get('type') == 'ETF' else group(c, r)
        if c in snaps:
            t = dict(snaps[c][1])
            rets[c] = t.pop('rets', {})
            r.update(t, updated=snaps[c][0])
            r['buy'], r['plan'] = decide(c, r, t, scan), plans.get(c, [])
            if r['shares']:
                r['value'] = r['shares'] * r['price']
                total += r['value']
                if r['cost']:
                    r['pnl'], r['pnl_pct'] = (r['price'] - r['cost']) * r['shares'], r['price'] / r['cost'] - 1
        q = rank.get(c) or (rank.get('GOOGL') if c == 'GOOG' else None)
        r['rating'] = {'score': q['rating'], 'name': q['level_name']} if q else None
        r['sa'] = sa.get(c) or (sa.get('GOOGL') if c == 'GOOG' else None)
        rows.append(r)
    for r in rows:
        r['weight'] = r['value'] / total if r.get('value') and total else None
    ev = []
    if codes:
        with _db() as con:
            ev = [dict(zip(('date', 'code', 'tone', 'text'), x)) for x in con.execute(
                f"SELECT date, code, tone, text FROM events WHERE code IN ({','.join('?' * len(codes))}) ORDER BY date DESC, code LIMIT 80", sorted(codes))]
        for e in ev:
            e['show'] = show(e['code'])
    pnl = [r['pnl'] for r in rows if r.get('pnl') is not None]
    return picks._clean({'rows': rows, 'events': ev, 'overview': _overview(rows, rets), 'total': total or None, 'pnl': sum(pnl) if pnl else None,
                         'notify': bool(cfg.get('notify')), 'ready': notify.ready(user),
                         'updated': max((s[0] for s in snaps.values()), default=None)})


def _amount(v):
    """空白 → None；其他必須是正數。"""
    if v in (None, ''):
        return None
    v = quant._num(v)
    if v is None or v <= 0:
        raise ValueError
    return v


@bp.route('/api/us/holdings', methods=['GET', 'POST'])
def api_holdings():
    user = userdata.current()
    if request.method == 'GET':
        return jsonify(view(user))
    b = request.get_json(silent=True) or {}
    act = b.get('action')
    cfg = userdata.get(user, KEY) or {}
    items = cfg.setdefault('items', [])
    if act == 'notify':
        cfg['notify'] = bool(b.get('on'))
    else:
        code = normalize(b.get('code'))
        cur = next((i for i in items if i['code'] == code), None)
        if not code:
            return jsonify(error='代碼格式不正確'), 400
        if act == 'add':
            if cur:
                return jsonify(error='已經在清單裡'), 400
            if len(items) >= MAX_ITEMS:
                return jsonify(error=f'最多 {MAX_ITEMS} 檔'), 400
            if code not in _load('snap', {code}):
                try:
                    refresh([code])
                except quant.RateLimited:
                    return jsonify(error='資料來源暫時限流，請稍後再加'), 503
                if code not in _load('snap', {code}):
                    return jsonify(error=f'查不到 {show(code)}'), 404
            items.append({'code': code, 'shares': None, 'cost': None})
        elif act == 'edit' and cur:
            try:
                cur.update(shares=_amount(b.get('shares')), cost=_amount(b.get('cost')))
            except ValueError:
                return jsonify(error='股數與成本要大於 0，或留空'), 400
        elif act == 'remove' and cur:
            items.remove(cur)
        else:
            return jsonify(error='找不到這檔或不支援的操作'), 400
    userdata.put(user, KEY, cfg)
    return jsonify(view(user))


def init(app, login_required):
    init_db()
    app.register_blueprint(bp)

    @app.route('/us/holdings')
    @login_required
    def us_holdings_page():
        return render_template('us_holdings.html')

    if not os.environ.get('TW_BOARD_NO_BG'):
        threading.Thread(target=_loop, daemon=True).start()
