"""五因子評等（美股）＋ Seeking Alpha 文章標題。

Seeking Alpha 的 Quant 評等是付費內容，這裡不抓也不顯示它的分數；而是用公開資料（Yahoo 的財務與分析師預估、
本地日 K）自己算同樣五個面向：估值、成長、獲利、動能、預估修正。每個指標都和「同產業」的股票比百分位，
同一面向取平均，五個面向再等權平均，最後依全體排名換成 1～5 分。分數不會等於 Seeking Alpha 的分數。

文章標題來自 Seeking Alpha 官方 RSS，條款限個人、非商業使用且禁止公開轉載，所以只給管理員看，
只顯示標題並連回原站，不抓內文。其他帳號只有連到原站的連結。

有訂閱的人可以把自己看到的 Quant 分數貼進來（parse_scores），存在該帳號底下，其他帳號看不到。
"""
import os
import re
import csv
import time
import fcntl
import sqlite3
import threading
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree as ET

import numpy as np
import pandas as pd
import requests
import yfinance as yf
from flask import Blueprint, jsonify, render_template, request

import fa_scan
import picks
import tw_board
import userdata
from auth import admin_required

bp = Blueprint('quant', __name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, 'quant.db')
LOCK_FILE = os.path.join(BASE_DIR, '.quant.lock')
STALE_DAYS = 3          # 財務與預估變動慢，每檔 3 天更新一次；動能每天用本地收盤價重算
PACE = 1.0
MIN_FACTORS = 4         # 至少要有 4 個面向有資料才評分
MIN_COVER = 0.8         # 抓到的股票不到八成就不排名，樣本太少的名次沒有意義
MIN_PEERS = 8           # 同產業不足 8 檔時改和全體比

RAW = ['fwd_eps', 'ebitda_yield', 'sales_yield', 'fcf_yield', 'rev_g', 'eps_g', 'eps_g_next',
       'roe', 'op_margin', 'gross_margin', 'fcf_margin', 'rev0', 'rev1', 'breadth', 'target', 'rec', 'analysts']
# 面向 → [(欄位, 名稱, 顯示格式)]，全部都是越高越好
FACTORS = [
    ('value', '估值', [('earn_yield', '預估盈餘殖利率', 'pct'), ('ebitda_yield', 'EBITDA ÷ 企業價值', 'pct'),
                      ('sales_yield', '營收 ÷ 市值', 'pct'), ('fcf_yield', '自由現金流殖利率', 'pct')]),
    ('growth', '成長', [('rev_g', '營收年增率', 'pct'), ('eps_g', '單季盈餘年增率', 'pct'), ('eps_g_next', '明年 EPS 預估成長', 'pct')]),
    ('profit', '獲利', [('roe', 'ROE', 'pct'), ('op_margin', '營業利益率', 'pct'), ('gross_margin', '毛利率', 'pct'),
                       ('fcf_margin', '自由現金流率', 'pct')]),
    ('momentum', '動能', [('m3', '近 3 個月報酬', 'pct'), ('m6', '近 6 個月報酬', 'pct'), ('m12', '近 12 個月報酬', 'pct'),
                         ('v200', '距 200 日均線', 'pct')]),
    ('revision', '預估修正', [('rev0', '今年 EPS 近 90 天修正', 'pct'), ('rev1', '明年 EPS 近 90 天修正', 'pct'),
                           ('breadth', '近 30 天上修減下修家數比', 'pct')]),
]
GRADES = [(.95, 'A+'), (.88, 'A'), (.80, 'A-'), (.70, 'B+'), (.60, 'B'), (.50, 'B-'), (.40, 'C+'), (.30, 'C'),
          (.20, 'C-'), (.10, 'D'), (0, 'F')]
LEVELS = [(4.5, 'top', '強'), (3.5, 'up', '偏強'), (2.5, 'mid', '中性'), (1.5, 'down', '偏弱'), (0, 'low', '弱')]
# Nasdaq 的產業名稱 → S&P 500 用的 GICS 名稱
SECTOR_ALIAS = {'Technology': 'Information Technology', 'Telecommunications': 'Communication Services',
                'Basic Materials': 'Materials', 'Finance': 'Financials'}

NO_SECTOR = '未分類'


class RateLimited(Exception):
    pass


def _db():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.execute('PRAGMA journal_mode=WAL')
    return con


def init_db():
    with _db() as con:
        con.execute(f"CREATE TABLE IF NOT EXISTS fund(code TEXT PRIMARY KEY, updated TEXT, {', '.join(c + ' REAL' for c in RAW)})")


# ── 抓資料 ────────────────────────────────────────────────────────────
def _num(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if np.isfinite(v) else None


def _div(a, b):
    a, b = _num(a), _num(b)
    return a / b if a is not None and b else None


def _guard(fn):
    """限流要往外丟（整批暫停）；其他錯誤代表這檔沒有這項資料。"""
    try:
        return fn()
    except Exception as e:
        if 'Too Many Requests' in str(e) or 'Rate limit' in str(e):
            raise RateLimited(str(e))
        return None


def _revision(trend, period):
    """90 天前到現在的 EPS 預估變化；分母取絕對值，虧損縮小才會是正的。"""
    try:
        cur, old = _num(trend.loc[period, 'current']), _num(trend.loc[period, '90daysAgo'])
    except (KeyError, AttributeError):
        return None
    if cur is None or not old:
        return None
    return max(-1.0, min(1.0, (cur - old) / abs(old)))


def fetch(code):
    """一檔的原始資料；抓不到基本資料回傳 None（保留舊資料）。"""
    tk = yf.Ticker(code)
    i = _guard(lambda: tk.info) or {}
    if not _num(i.get('marketCap')):
        return None
    trend, est, revs = (_guard(lambda: tk.eps_trend), _guard(lambda: tk.earnings_estimate), _guard(lambda: tk.eps_revisions))
    same_ccy = i.get('financialCurrency') in (None, i.get('currency'))      # 財報幣別不同時，和市值相除沒有意義
    ev = _num(i.get('enterpriseValue'))
    r = {
        'fwd_eps': _num(i.get('forwardEps')),
        'ebitda_yield': _div(i.get('ebitda'), ev) if same_ccy and ev and ev > 0 else None,
        'sales_yield': _div(i.get('totalRevenue'), i.get('marketCap')) if same_ccy else None,
        'fcf_yield': _div(i.get('freeCashflow'), i.get('marketCap')) if same_ccy else None,
        'rev_g': _num(i.get('revenueGrowth')), 'eps_g': _num(i.get('earningsGrowth')),
        'roe': _num(i.get('returnOnEquity')), 'op_margin': _num(i.get('operatingMargins')),
        # Yahoo 對銀行等沒有毛利的公司給 0，不是真的毛利率 0
        'gross_margin': _num(i.get('grossMargins')) or None,
        'fcf_margin': _div(i.get('freeCashflow'), i.get('totalRevenue')),
        'rev0': _revision(trend, '0y'), 'rev1': _revision(trend, '+1y'),
        'target': _num(i.get('targetMeanPrice')), 'rec': _num(i.get('recommendationMean')),
        'analysts': _num(i.get('numberOfAnalystOpinions')),
    }
    try:
        r['eps_g_next'] = _num(est.loc['+1y', 'growth'])
    except (KeyError, AttributeError):
        r['eps_g_next'] = None
    try:
        up, dn = _num(revs.loc['+1y', 'upLast30days']) or 0, _num(revs.loc['+1y', 'downLast30days']) or 0
        r['breadth'] = (up - dn) / (up + dn) if up + dn else 0.0
    except (KeyError, AttributeError):
        r['breadth'] = None
    return r


def scan(force=False):
    """更新過期的股票，最舊的先跑。白天或限流就停，下次接著跑。"""
    with picks._us_db() as con:
        codes = [r[0] for r in con.execute('SELECT code FROM us_stocks ORDER BY code')]
    with _db() as con:
        have = dict(con.execute('SELECT code, updated FROM fund'))
    now = tw_board._now()
    cut = (now - pd.Timedelta(days=STALE_DAYS)).strftime('%Y-%m-%d %H:%M')
    todo = sorted((c for c in codes if have.get(c, '') < cut), key=lambda c: have.get(c, ''))
    ok = fail = 0
    for c in todo:
        if not force and not fa_scan._offpeak(tw_board._now()):
            break
        try:
            r = fetch(c)
        except RateLimited:
            fa_scan._cool_until = time.time() + fa_scan.COOLDOWN      # 和財報掃描共用暫停時間
            print(f'[quant] rate limited at {c}, pausing', flush=True)
            break
        if r:
            with _db() as con:
                con.execute(f"INSERT OR REPLACE INTO fund(code, updated, {', '.join(RAW)}) VALUES({','.join('?' * (len(RAW) + 2))})",
                            [c, tw_board._now().strftime('%Y-%m-%d %H:%M')] + [r.get(k) for k in RAW])
            ok += 1
        else:
            fail += 1
        time.sleep(PACE)
    if ok or fail:
        print(f'[quant] {ok} updated, {fail} failed, {len(todo) - ok - fail} left', flush=True)
    return ok, fail


def _loop():
    lock = open(LOCK_FILE, 'w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        return
    time.sleep(420)
    while True:
        try:
            busy = any(s.get('running') for s in fa_scan.read_status().values())   # 不和財報掃描同時打 Yahoo
            if not busy and fa_scan._offpeak(tw_board._now()) and time.time() >= fa_scan._cool_until:
                scan()
        except Exception as e:
            print(f'[quant] {e}', flush=True)
        time.sleep(900)


# ── 評分 ──────────────────────────────────────────────────────────────
def _momentum():
    since = (tw_board._now() - pd.Timedelta(days=400)).strftime('%Y-%m-%d')
    with picks._us_db() as con:
        px = pd.read_sql_query('SELECT code, date, close FROM us_daily WHERE date>=?', con, params=(since,))
    if px.empty:
        return pd.DataFrame(columns=['close', 'm3', 'm6', 'm12', 'v200']), None
    C = px.pivot(index='date', columns='code', values='close').sort_index().ffill(limit=5)
    last = C.iloc[-1]
    ago = lambda n: last / C.iloc[-1 - n] - 1 if len(C) > n else last * np.nan
    ma = C.tail(200).mean().where(C.tail(200).notna().sum() >= 200)
    return pd.DataFrame({'close': last, 'm3': ago(63), 'm6': ago(126), 'm12': ago(252), 'v200': last / ma - 1}), C.index[-1]


def grade(p):
    return next(g for lo, g in GRADES if p >= lo)


def score(df):
    """df：index 代碼，含 sector 與所有指標欄位。回傳加上各面向百分位、rating（1～5）的表，依分數排序。"""
    df = df.copy()
    size = df.groupby('sector')['sector'].transform('size')
    peer = df['sector'].where((size >= MIN_PEERS) & (df['sector'] != NO_SECTOR), '全體')
    keys = [k for k, _, _ in FACTORS]
    for key, _, metrics in FACTORS:
        ranks = pd.DataFrame(index=df.index)
        for col, _, _ in metrics:
            v = pd.to_numeric(df[col], errors='coerce')
            r = v.groupby(peer).rank(pct=True)
            ranks[col] = r.where(peer != '全體', v.rank(pct=True))
        # 面向內取平均後再排一次，等級的分布才會一致
        avg = ranks.mean(axis=1)
        r = avg.groupby(peer).rank(pct=True)
        df['f_' + key] = r.where(peer != '全體', avg.rank(pct=True))
    f = df[['f_' + k for k in keys]]
    comp = f.mean(axis=1).where(f.notna().sum(axis=1) >= MIN_FACTORS)
    n = comp.notna().sum()
    df['rating'] = 1 + 4 * (comp.rank() - 1) / max(n - 1, 1)
    return df[df['rating'].notna()].sort_values('rating', ascending=False)


_cache = {'t': 0, 'v': None}
_cache_lock = threading.Lock()


def ranking():
    with _cache_lock:
        if _cache['v'] and time.time() - _cache['t'] < 600:
            return _cache['v']
        with _db() as con:
            fund = pd.read_sql_query('SELECT * FROM fund', con).set_index('code')
        with picks._us_db() as con:
            meta = pd.read_sql_query('SELECT code, name, sector FROM us_stocks', con).set_index('code')
        mom, date = _momentum()
        df = meta.join(fund, how='inner').join(mom, how='inner')
        if df.empty or len(df) < len(meta) * MIN_COVER:
            return None
        df['sector'] = df['sector'].replace(SECTOR_ALIAS).replace('', NO_SECTOR).fillna(NO_SECTOR)
        df['earn_yield'] = df['fwd_eps'] / df['close']
        df['upside'] = df['target'] / df['close'] - 1
        res = score(df)
        rows = []
        for rank, (code, r) in enumerate(res.iterrows(), 1):
            lv = next((k, n) for lo, k, n in LEVELS if r['rating'] >= lo)
            rows.append({'rank': rank, 'code': code, 'name': r['name'], 'sector': r['sector'], 'close': r['close'],
                         'rating': round(r['rating'], 2), 'level': lv[0], 'level_name': lv[1],
                         'grades': {k: grade(r['f_' + k]) if pd.notna(r['f_' + k]) else None for k, _, _ in FACTORS},
                         'raw': {c: r[c] for _, _, ms in FACTORS for c, _, _ in ms},
                         'upside': r['upside'], 'target': r['target'], 'rec': r['rec'], 'analysts': r['analysts'],
                         'updated': r['updated']})
        out = picks._clean({'date': date, 'total': len(meta), 'scored': len(rows), 'oldest': res['updated'].min(), 'rows': rows,
                            'factors': [{'key': k, 'name': n, 'metrics': [{'key': c, 'name': m} for c, m, _ in ms]}
                                        for k, n, ms in FACTORS]})
        _cache.update(t=time.time(), v=out)
        return out


# ── Seeking Alpha RSS ────────────────────────────────────────────────
_rss = {}
RSS_TTL = 1800


def parse_rss(xml):
    out = []
    for it in ET.fromstring(xml).iter('item'):
        title, link = (it.findtext('title') or '').strip(), (it.findtext('link') or '').strip()
        if not title or not link.startswith('https://seekingalpha.com/'):
            continue
        try:
            t = parsedate_to_datetime(it.findtext('pubDate')).isoformat()
        except (TypeError, ValueError):
            t = None
        out.append({'title': title, 'url': link, 'time': t,
                    'author': (it.findtext('{https://seekingalpha.com/api/1.0}author_name') or '').strip(),
                    'kind': 'article' if '/article/' in link else 'news'})
    return out


@bp.route('/api/quant')
def api_quant():
    res = ranking()
    if not res:
        return jsonify(error='評等資料還在準備：每天晚上 8:30 後離峰時段才更新，第一次約需半小時到一小時'), 503
    return jsonify(res)


@bp.route('/api/quant/sa/<code>')
@admin_required
def api_sa(code):
    code = code.upper().replace('.', '-')
    if not re.fullmatch(r'[A-Z0-9]{1,8}(-[A-Z]{1,3})?', code):
        return jsonify(error='代碼格式不正確'), 400
    sym = code if code.endswith('-USD') else code.replace('-', '.')
    hit = _rss.get(code)
    if not hit or time.time() - hit[0] > RSS_TTL:
        try:
            r = requests.get(f"https://seekingalpha.com/api/sa/combined/{sym}.xml", timeout=10)
            r.raise_for_status()
            hit = (time.time(), parse_rss(r.content))
        except (requests.RequestException, ET.ParseError) as e:
            print(f'[quant] rss {code}: {e}')
            if not hit:
                return jsonify(error='暫時讀不到 Seeking Alpha，請稍後再試'), 502
        _rss[code] = hit
    return jsonify(items=hit[1][:15])


# ── 自己匯入的 Seeking Alpha 分數 ─────────────────────────────────────
MINE_KEY = 'sa_quant'
_SYM = re.compile(r'^[A-Z]{1,6}([.\-][A-Z]{1,2})?$')


def _rating(v):
    v = v.strip()
    return round(float(v), 2) if re.fullmatch(r'[1-5](\.\d+)?', v) and float(v) <= 5 else None


def parse_scores(text):
    """每行「代碼 分數」，或含標題列（Symbol/Ticker、Quant…）的 CSV／試算表貼上。回傳 {代碼: 分數}。"""
    lines = [x for x in text.splitlines() if x.strip()]
    if not lines:
        return {}
    delim = next((d for d in ('\t', ',') if d in lines[0]), None)
    rows = list(csv.reader(lines, delimiter=delim)) if delim else [x.split() for x in lines]
    head = [c.strip().lower() for c in rows[0]]
    sym = next((i for i, c in enumerate(head) if c in ('symbol', 'ticker', '代碼')), None)
    val = next((i for i, c in enumerate(head) if 'quant' in c), None)
    out = {}
    for r in rows:
        if sym is not None and val is not None:
            code, cells = (r[sym] if sym < len(r) else ''), r[val:val + 1]
        else:
            code, cells = r[0], r[1:]
        code = code.strip().upper()
        score = next((x for x in map(_rating, cells) if x is not None), None)
        if _SYM.match(code) and score is not None:
            out[code.replace('.', '-')] = score
    return out


@bp.route('/api/quant/mine', methods=['GET', 'POST', 'DELETE'])
def api_mine():
    user = userdata.current()
    if request.method == 'DELETE':
        userdata.delete(user, MINE_KEY)
        return jsonify(items={})
    items = userdata.get(user, MINE_KEY, {})
    if request.method == 'POST':
        b = request.get_json(silent=True) or {}
        text, date = b.get('text'), b.get('date')
        if not isinstance(text, str) or len(text) > 200_000:
            return jsonify(error='內容格式錯誤或太大'), 400
        if not isinstance(date, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', date):
            return jsonify(error='請填分數的日期'), 400
        new = parse_scores(text)
        if not new:
            return jsonify(error='讀不到分數，請用「代碼 分數」一行一檔，例如 AVGO 4.75'), 400
        items.update({c: {'score': v, 'date': date} for c, v in new.items()})
        userdata.put(user, MINE_KEY, items)
        return jsonify(items=items, added=len(new))
    return jsonify(items=items)


def init(app, login_required):
    init_db()
    app.register_blueprint(bp)

    @app.route('/quant')
    @login_required
    def quant_page():
        return render_template('quant.html')

    if not os.environ.get('TW_BOARD_NO_BG'):
        threading.Thread(target=_loop, daemon=True).start()
