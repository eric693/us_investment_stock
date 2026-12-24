from flask import Flask, render_template, jsonify, request, session, redirect, url_for
import yfinance as yf
import pandas as pd
import numpy as np
import warnings
import time
import threading
import json
import os
import requests as _requests
from xml.etree import ElementTree as ET
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
warnings.filterwarnings('ignore')

app = Flask(__name__)

# ── 登入（帳號 + 密碼）：見 auth.py ─────────────────────────────────────
from auth import init_auth, login_required, load_users as _load_users, USERS_FILE   # noqa: F401
import userdata
import notify

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
init_auth(app)
app.register_blueprint(userdata.bp)
app.context_processor(userdata.page_context)
# 改版前的共用資料（自選股、推播、LINE、策略、盯盤）歸給當時的管理員帳號
_legacy = next((u for u, v in _load_users().items() if v.get('role') == 'admin'), None)
if _legacy and not os.environ.get('STOCKLENS_SKIP_MIGRATION'):
    userdata.migrate_shared_files(_legacy)
app.config.update(SEND_FILE_MAX_AGE_DEFAULT=86400 * 365)   # 靜態檔以 ?v= 版本號更新


@app.after_request
def _gzip(resp):
    """JSON / HTML 回應壓縮（行情清單約可從 270KB 降到 60KB）。"""
    if (resp.status_code < 200 or resp.status_code >= 300 or resp.direct_passthrough
            or 'gzip' not in request.headers.get('Accept-Encoding', '')
            or resp.headers.get('Content-Encoding')
            or resp.mimetype not in ('application/json', 'text/html', 'text/css',
                                     'application/javascript', 'text/javascript')):
        return resp
    data = resp.get_data()
    if len(data) < 1024:
        return resp
    import gzip as _gz
    resp.set_data(_gz.compress(data, compresslevel=5))
    resp.headers['Content-Encoding'] = 'gzip'
    resp.headers['Content-Length'] = str(len(resp.get_data()))
    resp.headers.add('Vary', 'Accept-Encoding')
    return resp


# ── Server-side Monitor ────────────────────────────────────────────────
MONITOR_FILE = os.path.join(os.path.dirname(__file__), 'monitor_config.json')
_monitor_lock = threading.Lock()

def _load_monitor_cfg():
    """盯盤清單：key = '帳號|代碼'，每筆記錄 owner；改版前沒有 owner 的歸給原帳號。"""
    cfg = {'tickers': {}}
    try:
        if os.path.exists(MONITOR_FILE):
            with open(MONITOR_FILE, 'r', encoding='utf-8') as f:
                cfg = json.load(f)
    except Exception:
        pass
    legacy = None
    for key in list(cfg.get('tickers', {})):
        entry = cfg['tickers'][key]
        if 'owner' not in entry:
            legacy = legacy or userdata.get(userdata.SYSTEM, 'legacy_owner') or ''
            entry.update(owner=legacy, ticker=key)
            cfg['tickers'][f'{legacy}|{key}'] = cfg['tickers'].pop(key)
    # 共用的 LINE 金鑰已搬到各帳號（userdata 'line'），不再留在共用檔或各筆監控
    cfg.pop('line_token', None)
    cfg.pop('line_user_id', None)
    for entry in cfg.get('tickers', {}).values():
        entry.pop('line_token', None)
        entry.pop('line_user_id', None)
    return cfg


def _mon_key(user, ticker):
    return f'{user}|{ticker}'


def _flush_outbox(outbox):
    """同一輪掃描產生的通知，每個帳號合併成一則送出（省 LINE 額度）。"""
    for user, msgs in outbox.items():
        if len(msgs) == 1:
            text = msgs[0]
        else:
            text = (f"【StockLens 盯盤通知】{pd.Timestamp.now(tz='Asia/Taipei'):%H:%M}　共 {len(msgs)} 則\n\n"
                    + '\n\n'.join(msgs))
        ok, err = notify.send(user, text, url='/tw', low=True)    # 盯盤訊號多，不佔重要通知的保留額度
        if not ok:
            print(f'[Monitor] notify {user}: {err}')

def _save_monitor_cfg(cfg):
    with open(MONITOR_FILE, 'w', encoding='utf-8') as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)

def _build_line_text(sig):
    return (
        f"【伺服器訊號】{sig.get('ticker','')} {sig.get('name','')}\n"
        f"動作: {sig.get('actionCn','')}\n"
        f"信心: {sig.get('confidence','-')}\n"
        f"時間: {sig.get('timestamp','')}\n"
        f"{sig.get('reason','')[:120]}\n"
        f"停損: {sig.get('trailingStop','')[:80]}"
    )

def _run_server_scan(outbox=None):
    own_outbox = outbox is None
    outbox = {} if own_outbox else outbox
    with _monitor_lock:
        cfg = _load_monitor_cfg()
    tickers_cfg = cfg.get('tickers', {})
    if not tickers_cfg:
        return
    now_str = pd.Timestamp.now(tz='Asia/Taipei').strftime('%Y-%m-%d %H:%M')
    users = _load_users()
    for key, settings in list(tickers_cfg.items()):
        ticker = settings.get('ticker') or key.split('|')[-1]
        if settings.get('owner') not in users:     # 帳號已刪除
            continue
        try:
            profile = settings.get('profile', 'aggressive')
            stock = yf.Ticker(ticker)
            info = stock.info
            price = safe_float(info.get('currentPrice', info.get('regularMarketPrice', 0)))
            if price <= 0:
                continue
            name = info.get('shortName', info.get('longName', ticker))
            result = (_aggressive_signal(stock, ticker, price, name)
                      if profile == 'aggressive'
                      else _steady_signal(stock, ticker, price, name))
            action = result.get('action', 'WAIT')
            with _monitor_lock:
                cfg2 = _load_monitor_cfg()
                if key not in cfg2['tickers']:
                    continue
                cfg2['tickers'][key]['last_signal'] = result
                cfg2['tickers'][key]['last_scan'] = now_str
                entry        = cfg2['tickers'][key]
                last_notify  = entry.get('last_notify_time', '')
                cooldown_ok  = (not last_notify or
                    (pd.Timestamp.now(tz='Asia/Taipei') -
                     pd.Timestamp(last_notify, tz='Asia/Taipei')).total_seconds() > 1800)
                if action == 'BUY' and cooldown_ok and notify.ready(entry['owner']):
                    cfg2['tickers'][key]['last_notify_time'] = now_str
                    outbox.setdefault(entry['owner'], []).append(_build_line_text(result))
                _save_monitor_cfg(cfg2)
        except Exception as e:
            print(f'[Monitor] scan {ticker}: {e}')
    if own_outbox:
        _flush_outbox(outbox)

def _server_scan_loop():
    # 多個 gunicorn worker 只讓拿到檔案鎖的那一個跑監控，避免 LINE 重複推播
    import fcntl
    time.sleep(15)  # let app finish startup
    while True:
        lock = open(os.path.join(_BASE_DIR, '.monitor.lock'), 'w')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            lock.close()
            time.sleep(60)
    while True:
        try:
            _run_server_scan()
        except Exception as e:
            print(f'[Monitor] loop error: {e}')
        time.sleep(300)  # 5 minutes

if not os.environ.get('TW_BOARD_NO_BG'):  # 網頁 worker 不跑背景工作，交給 bg_worker.py
    threading.Thread(target=_server_scan_loop, daemon=True).start()

import tw_board
import picks
import commodity
import financials
import fa_scan
import portfolio_risk
import etf_tw
import tdcc
import fear
import nsf
import txf
import quant
import us_watch
import yahoo_fix


def _hist(stock, period='1y', interval='1d', **kw):
    """日線歷史：台股用證交所／櫃買中心官方資料（yfinance 常漏交易日），其他照舊用 yfinance。"""
    if not isinstance(stock, yf.Ticker):
        stock = yf.Ticker(stock)
    if interval == '1d':
        try:
            df = tw_board.history_df(stock.ticker, period)
            if df is not None and len(df):
                return df
        except Exception as e:
            print(f'[hist] {stock.ticker}: {e}')
    if interval != '1d':
        return stock.history(period=period, interval=interval, **kw)
    return yahoo_fix.daily(stock.ticker, period=period, **kw)


# ── TTL Cache ─────────────────────────────────────────────────────────
_CACHE = {}
_CACHE_MAX = 500                 # 上限：過期的項目只在讀取時被略過、不會自動刪除，沒有上限會一直累積
_CACHE_LOCK = threading.Lock()   # gthread worker 多執行緒同時寫入

def _cache_get(key):
    e = _CACHE.get(key)
    return e['v'] if e and time.time() < e['t'] else None

def _cache_set(key, val, ttl=300):
    now = time.time()
    with _CACHE_LOCK:
        if len(_CACHE) >= _CACHE_MAX:
            for k in [k for k, e in _CACHE.items() if e['t'] <= now]:
                del _CACHE[k]
            while len(_CACHE) >= _CACHE_MAX:     # 仍然太多時，刪除最早放入的項目
                del _CACHE[next(iter(_CACHE))]
        _CACHE[key] = {'v': val, 't': now + ttl}

def _quote_2d(sym):
    """最新收盤與前一日的漲跌幅；抓不到回 None。"""
    try:
        h = _hist(yf.Ticker(sym), period='5d')
        if len(h) >= 2:
            cur  = safe_float(h['Close'].iloc[-1])
            prev = safe_float(h['Close'].iloc[-2])
            pct  = (cur / prev - 1) * 100 if prev else 0
            return {'v': round(cur, 2), 'pct': round(pct, 2)}
        if len(h) == 1:
            return {'v': round(safe_float(h['Close'].iloc[-1]), 2), 'pct': 0}
    except Exception:
        pass
    return None


# ── Helpers ───────────────────────────────────────────────────────
def safe_float(v, default=0.0):
    try:
        if v is None: return default
        f = float(v)
        return default if (np.isnan(f) or np.isinf(f)) else f
    except:
        return default

def last_valid(series, default=0.0):
    """Return last non-NaN value from a pandas Series (handles today's NaN for TW stocks)."""
    try:
        s = series.dropna()
        return safe_float(s.iloc[-1]) if len(s) else default
    except:
        return default

def safe_int(v, default=0):
    try:
        return int(safe_float(v))
    except:
        return default

# ── Technical Indicators ──────────────────────────────────────────
def calc_macd(close, fast=12, slow=26, sig=9):
    e1 = close.ewm(span=fast, adjust=False).mean()
    e2 = close.ewm(span=slow, adjust=False).mean()
    macd = e1 - e2
    signal = macd.ewm(span=sig, adjust=False).mean()
    return macd, signal, macd - signal

def calc_rsi(close, period=14):
    d = close.diff()
    gain = d.clip(lower=0).rolling(period).mean()
    loss = (-d.clip(upper=0)).rolling(period).mean()
    rs = gain / loss.replace(0, np.nan)
    return 100 - (100 / (1 + rs))

def calc_bollinger(close, period=20, std_dev=2):
    ma  = close.rolling(period).mean()
    std = close.rolling(period).std()
    return ma + std_dev * std, ma, ma - std_dev * std

def calc_gmma(close):
    """Guppy Multiple Moving Average — returns (short_vals, long_vals) as lists"""
    short_periods = [3, 5, 8, 10, 12, 15]
    long_periods  = [30, 35, 40, 45, 50, 60]
    short_vals = [safe_float(close.ewm(span=p, adjust=False).mean().iloc[-1]) for p in short_periods]
    long_vals  = [safe_float(close.ewm(span=p, adjust=False).mean().iloc[-1]) for p in long_periods]
    return short_vals, long_vals


# ── Signal Engines ────────────────────────────────────────────────────
def _aggressive_signal(stock, ticker, price, name):
    """激進爆發型：5分K帶量突破 + MACD 放大"""
    hist = stock.history(period='5d', interval='5m')
    if hist.empty or len(hist) < 30:
        return _signal_wait(ticker, name, price, 'aggressive', '盤中資料不足，無法判斷')

    close  = hist['Close']
    volume = hist['Volume']

    # MACD on 5-min bars
    macd_s, sig_s, hist_s = calc_macd(close)
    hist_val  = safe_float(hist_s.iloc[-1])
    hist_prev = safe_float(hist_s.iloc[-2]) if len(hist_s) > 1 else 0
    macd_bullish = hist_val > 0 and hist_val > hist_prev

    # 20-bar SMA for stop loss reference
    ma20 = close.rolling(20).mean()
    ma20_val = safe_float(ma20.iloc[-1])

    # Breakout: price > max of last 20 bars (excluding current)
    recent_high = safe_float(hist['High'].iloc[-21:-1].max()) if len(hist) >= 21 else safe_float(hist['High'].max())
    is_breakout = price > recent_high

    # Volume: current > 1.5x rolling 20-bar mean
    avg_vol  = safe_float(volume.rolling(20).mean().iloc[-1])
    curr_vol = safe_float(volume.iloc[-1])
    vol_ratio = curr_vol / avg_vol if avg_vol > 0 else 0
    vol_confirmed = vol_ratio >= 1.5

    stop_loss = round(ma20_val * 0.985, 2)
    bull_count = sum([is_breakout, vol_confirmed, macd_bullish])

    if bull_count >= 2:
        action, action_cn = 'BUY', '動能追擊！建議買進'
        conf = '高' if bull_count == 3 else '中'
        reason = (f'5分K帶量突破盤整區（量比 {vol_ratio:.1f}x），短線動能強勁。'
                  f'MACD 柱狀翻紅放大，此為高勝率突破訊號，請注意控制部位風險。')
    elif is_breakout and not vol_confirmed:
        action, action_cn = 'WATCH', '盤整突破！量能待確認'
        conf = '低'
        reason = (f'價格突破近期高點 {recent_high:.2f} 元，但量能不足（量比 {vol_ratio:.1f}x < 1.5x）。'
                  f'建議等待放量確認再進場，避免假突破。')
    else:
        action, action_cn = 'WAIT', '持續觀望，尚未觸發'
        conf = '-'
        reason = (f'未出現帶量突破信號。近期高點 {recent_high:.2f} 元，'
                  f'當前量比 {vol_ratio:.1f}x，MACD {"多頭" if hist_val > 0 else "空頭"}。')

    return {
        'ticker': ticker, 'name': name, 'price': round(price, 2),
        'profile': 'aggressive', 'action': action, 'actionCn': action_cn,
        'confidence': conf, 'reason': reason, 'stopLoss': stop_loss,
        'trailingStop': f'跌破 15分K MA20（{ma20_val:.2f} 元）時建議獲利了結',
        'details': {
            'breakout': is_breakout, 'breakoutLevel': round(recent_high, 2),
            'volRatio': round(vol_ratio, 2), 'volConfirmed': vol_confirmed,
            'macdBullish': macd_bullish, 'macdHist': round(hist_val, 4),
            'ma20': round(ma20_val, 2),
        },
        'timeframe': '5分K',
        'timestamp': pd.Timestamp.now(tz='Asia/Taipei').strftime('%Y-%m-%d %H:%M'),
    }


def _steady_signal(stock, ticker, price, name):
    """穩健保守型：日K GMMA 支撐 + MACD 底部轉強"""
    hist = _hist(stock, period='6mo', interval='1d')
    if hist.empty or len(hist) < 60:
        return _signal_wait(ticker, name, price, 'steady', '歷史資料不足，無法判斷')

    close  = hist['Close']
    volume = hist['Volume']

    # GMMA
    short_vals, long_vals = calc_gmma(close)
    long_min = min(long_vals); long_max = max(long_vals)

    near_support  = long_min * 0.97 <= price <= long_max * 1.08
    above_support = price > long_min
    broke_support = price < long_min * 0.97

    # MACD daily
    macd_s, sig_s, hist_s = calc_macd(close)
    macd_val   = safe_float(macd_s.iloc[-1])
    macd_prev  = safe_float(macd_s.iloc[-2])
    sig_val    = safe_float(sig_s.iloc[-1])
    sig_prev   = safe_float(sig_s.iloc[-2])
    hist_val   = safe_float(hist_s.iloc[-1])
    hist_prev  = safe_float(hist_s.iloc[-2])

    golden_cross  = macd_val > sig_val and macd_prev <= sig_prev
    macd_turning  = hist_val > hist_prev and hist_val < 0      # improving from negative
    macd_positive = hist_val > 0

    # Volume shrinking (縮量打底)
    recent_vol = safe_float(volume.iloc[-5:].mean())
    older_vol  = safe_float(volume.iloc[-20:-5].mean())
    vol_shrink = recent_vol < older_vol * 0.85 if older_vol > 0 else False

    # RSI
    rsi_val = safe_float(calc_rsi(close).iloc[-1])
    oversold = rsi_val < 40

    stop_loss = round(long_min * 0.96, 2)

    if (near_support or above_support) and (golden_cross or macd_positive) and vol_shrink:
        action, action_cn = 'BUY', '安全打底！逢低佈局'
        conf = '高' if (golden_cross and vol_shrink) else '中'
        reason = (f'日線回測 GMMA 長期均線支撐（{long_min:.2f}~{long_max:.2f} 元）不破，'
                  f'量縮打底，MACD {"出現黃金交叉" if golden_cross else "底部轉強"}，'
                  f'適合做中長線的資金投入。')
    elif near_support and (macd_turning or oversold):
        action, action_cn = 'WATCH', '接近支撐！持續觀察'
        conf = '低'
        reason = (f'股價逼近 GMMA 長期均線支撐區（{long_min:.2f}~{long_max:.2f} 元）。'
                  f'{"RSI " + str(round(rsi_val, 0)) + " 超賣，" if oversold else ""}'
                  f'MACD 底部出現轉強跡象，若量縮確認後可逢低佈局。')
    elif broke_support:
        action, action_cn = 'AVOID', '趨勢偏弱，暫時迴避'
        conf = '-'
        reason = (f'股價跌破 GMMA 長期均線支撐（{long_min:.2f} 元），趨勢轉弱。'
                  f'建議等待重新站回長期均線後再考慮進場。')
    else:
        action, action_cn = 'WAIT', '持續觀望，尚未觸發'
        conf = '-'
        reason = (f'股價 {price:.2f} 元，GMMA 長期支撐 {long_min:.2f}~{long_max:.2f} 元。'
                  f'未達最佳進場條件，建議尾盤再次確認日K型態。')

    return {
        'ticker': ticker, 'name': name, 'price': round(price, 2),
        'profile': 'steady', 'action': action, 'actionCn': action_cn,
        'confidence': conf, 'reason': reason, 'stopLoss': stop_loss,
        'trailingStop': f'跌破前波大頸線（{stop_loss:.2f} 元）才建議停損，給予較寬防守空間',
        'details': {
            'gmmaLongMin': round(long_min, 2), 'gmmaLongMax': round(long_max, 2),
            'gmmaShortMin': round(min(short_vals), 2),
            'nearSupport': near_support, 'brokeSupport': broke_support,
            'goldenCross': golden_cross, 'macdTurning': macd_turning,
            'volShrink': vol_shrink, 'rsi': round(rsi_val, 1),
        },
        'timeframe': '日K',
        'timestamp': pd.Timestamp.now(tz='Asia/Taipei').strftime('%Y-%m-%d %H:%M'),
    }


def _signal_wait(ticker, name, price, profile, reason):
    return {
        'ticker': ticker, 'name': name, 'price': round(price, 2),
        'profile': profile, 'action': 'WAIT', 'actionCn': '持續觀望',
        'confidence': '-', 'reason': reason, 'stopLoss': 0,
        'trailingStop': '', 'details': {},
        'timeframe': '5分K' if profile == 'aggressive' else '日K',
        'timestamp': pd.Timestamp.now(tz='Asia/Taipei').strftime('%Y-%m-%d %H:%M'),
    }

def calc_returns(hist):
    c   = hist['Close']
    cur = safe_float(c.iloc[-1])
    out = {}
    for label, days in [('1W', 5), ('1M', 21), ('3M', 63), ('6M', 126), ('1Y', 252)]:
        if len(c) > days:
            past = safe_float(c.iloc[-(days + 1)])
            out[label] = round((cur / past - 1) * 100, 2) if past else None
        elif label == '1Y' and len(c) >= 240:            # 一年的資料通常只有 250 根上下，用最早那天
            past = safe_float(c.iloc[0])
            out[label] = round((cur / past - 1) * 100, 2) if past else None
        else:
            out[label] = None
    return out

def get_levels(hist):
    h, l = hist['High'], hist['Low']
    return {
        'resistance2': round(safe_float(h.max()), 2),
        'resistance1': round(safe_float(h.rolling(20).max().iloc[-1]), 2),
        'support1':    round(safe_float(l.rolling(20).min().iloc[-1]), 2),
        'support2':    round(safe_float(l.rolling(60).min().iloc[-1]), 2),
    }

# ── Analysis Generators ───────────────────────────────────────────
def gen_conclusions(price, ma5, ma20, ma60, macd, dea, rsi, vol_ratio):
    out = []
    if price > ma5 > ma20 > ma60:
        out.append({'type': 'star',     'text': '三均線多頭完美排列，趨勢強勢向上'})
    elif price > ma20 > ma60:
        out.append({'type': 'positive', 'text': '股價站穩 MA20 均線，中期趨勢偏多'})
    elif price < ma60:
        out.append({'type': 'negative', 'text': '股價跌破 MA60 均線，趨勢偏空需謹慎'})
    else:
        out.append({'type': 'neutral',  'text': '股價在均線間整理，方向待確認'})

    if macd > dea and macd > 0:
        out.append({'type': 'positive', 'text': f'MACD 金叉且在零軸上方，多頭動能強勁（DIF: {macd:.2f}）'})
    elif macd > dea:
        out.append({'type': 'positive', 'text': 'MACD 低位出現金叉，技術面轉強訊號'})
    else:
        out.append({'type': 'warning',  'text': 'MACD 死叉，短期動能偏弱，觀望為主'})

    if vol_ratio >= 2.0:
        out.append({'type': 'positive', 'text': f'成交量爆量（均量 {vol_ratio:.1f}x），主力資金大幅介入'})
    elif vol_ratio >= 1.5:
        out.append({'type': 'positive', 'text': f'成交量放大（均量 {vol_ratio:.1f}x），資金積極流入'})
    else:
        out.append({'type': 'neutral',  'text': f'成交量正常（均量 {vol_ratio:.1f}x），市場觀望情緒'})

    if rsi > 80:
        out.append({'type': 'warning',  'text': f'RSI {rsi:.0f} 極度超買，注意獲利了結回調'})
    elif rsi > 70:
        out.append({'type': 'warning',  'text': f'RSI {rsi:.0f} 進入超買區，短線謹慎追高'})
    elif rsi < 30:
        out.append({'type': 'positive', 'text': f'RSI {rsi:.0f} 超賣區，技術性反彈機會提升'})
    elif 50 <= rsi <= 70:
        out.append({'type': 'positive', 'text': f'RSI {rsi:.0f} 健康多頭區間，上漲動能充足'})
    else:
        out.append({'type': 'neutral',  'text': f'RSI {rsi:.0f} 中性區間，等待方向確認'})

    return out[:5]

def gen_catalysts(price, ma5, ma20, ma60, macd, dea, rsi, vol_ratio, week52h, info):
    cats = []

    # ── Technical catalysts (objective, data-driven) ──
    if price >= week52h * 0.97:
        cats.append({'num': 1, 'text': '突破或接近52週高點，強勢創高訊號',
                     'sub': '價格創歷史新高，市場認可度顯著提升，突破後動能往往延續'})
    if macd > dea and macd > 0:
        cats.append({'num': len(cats)+1, 'text': 'MACD 金叉且在零軸上方，多頭動能確立',
                     'sub': '短中期均偏多，技術訊號轉強，趨勢延續性高'})
    if vol_ratio >= 1.5:
        cats.append({'num': len(cats)+1, 'text': f'成交量放大 {vol_ratio:.1f}x，資金積極進場',
                     'sub': '量能配合價格上漲，籌碼結構改善，機構介入意願增強'})
    if price > ma5 > ma20 > ma60:
        cats.append({'num': len(cats)+1, 'text': '均線多頭排列完整，中長期趨勢向上',
                     'sub': '短中長期均線同向支撐，回撤即布局機會，趨勢延續性高'})
    target = safe_float(info.get('targetMeanPrice', 0))
    if target > price * 1.1:
        upside = (target / price - 1) * 100
        cats.append({'num': len(cats)+1,
                     'text': f'分析師共識目標 ${target:.2f}（潛在漲幅 +{upside:.0f}%）',
                     'sub': '華爾街分析師看好後市，平均目標價相對現價仍有顯著上漲空間'})

    # ── Fundamental catalysts — only include when data is genuinely positive ──
    sector     = info.get('sector', '')
    industry   = info.get('industry', '')
    div_yield  = safe_float(info.get('dividendYield', 0))  # already in % format
    inst_pct   = round(safe_float(info.get('heldPercentInstitutions', 0)) * 100, 1)
    rev_growth = round(safe_float(info.get('revenueGrowth', 0)) * 100, 1)
    fwd_pe     = safe_float(info.get('forwardPE', 0))
    pe         = safe_float(info.get('trailingPE', 0))
    rec        = info.get('recommendationKey', '')
    beta       = safe_float(info.get('beta', 0))

    extras = []

    # Sector — neutral, fact-based description (no macro timing claims)
    if 'Semiconductor' in industry or 'Technology' in sector:
        extras.append({'text': 'AI / 半導體長期成長邏輯清晰，產業地位穩固',
                       'sub':  '受惠全球算力需求擴張，數據中心與終端裝置需求雙驅動'})
    elif 'Health' in sector:
        extras.append({'text': '醫療健康產業具防禦特性，長期成長確定',
                       'sub':  '老齡化社會驅動醫療支出長期成長，研發管線具催化潛力'})
    elif 'Financial' in sector:
        extras.append({'text': '金融業務多元化，利差與手續費收入組合穩定',
                       'sub':  '業務橫跨零售銀行、財富管理、資本市場，收入來源分散'})
    elif 'Energy' in sector:
        extras.append({'text': '能源公司現金流充沛，資本回報計畫積極',
                       'sub':  '高自由現金流支撐股票回購與股息計畫，股東回報率具競爭力'})
    elif 'Consumer' in sector:
        extras.append({'text': '品牌護城河穩固，定價能力強',
                       'sub':  '高品牌忠誠度保護利潤率，消費者支出需求具韌性'})
    elif 'Communication' in sector:
        extras.append({'text': '平台效應顯著，用戶黏著度高',
                       'sub':  '數位廣告市場份額持續擴大，AI 整合提升商業化效率'})

    # Revenue growth — only if genuinely positive
    if rev_growth > 20:
        extras.append({'text': f'營收年增 {rev_growth:.0f}%，業績高速成長',
                       'sub':  '高速成長印證商業模式可行，機構法人持續上調目標價'})
    elif rev_growth > 5:
        extras.append({'text': f'營收成長 {rev_growth:.0f}%，基本面持續改善',
                       'sub':  '成長軌道持續，盈利品質穩定，估值有基本面支撐'})
    elif rev_growth > 0:
        extras.append({'text': f'營收小幅成長 {rev_growth:.1f}%，業績逐步回穩',
                       'sub':  '成長動能初步回升，若下季加速將成強力催化劑'})
    # rev_growth <= 0：不加入，負成長不是催化劑

    # Institutional holdings — only if meaningfully high
    if inst_pct >= 60:
        extras.append({'text': f'機構持股 {inst_pct:.0f}%，主力資金深度佈局',
                       'sub':  '大型機構長線持有，籌碼結構穩定，護盤意願強'})
    elif inst_pct >= 40:
        extras.append({'text': f'機構持股 {inst_pct:.0f}%，法人籌碼穩固',
                       'sub':  '機構持倉比重高，短期賣壓有限，股價支撐較強'})
    # inst_pct < 40：不加入，低機構持股不是催化劑

    # Dividend — only if actually paying
    if div_yield >= 4:
        extras.append({'text': f'高殖利率 {div_yield:.1f}%，現金流收益豐厚',
                       'sub':  '穩定高股息提供下跌緩衝，吸引退休金與長線存股資金'})
    elif div_yield >= 1:
        extras.append({'text': f'殖利率 {div_yield:.1f}%，股東回饋穩定',
                       'sub':  '定期現金股利顯示公司財務健康，長線資金偏好'})
    # div_yield < 1：不加入，無配息不是催化劑

    # Valuation — only if forward PE is attractive
    if 0 < fwd_pe < 18 and (pe <= 0 or fwd_pe < pe * 0.85):
        extras.append({'text': f'預估本益比 {fwd_pe:.1f}x，估值具吸引力',
                       'sub':  '前瞻本益比相對合理，盈利成長空間尚未完全被市場定價'})
    elif rec in ('buy', 'strong_buy'):
        extras.append({'text': '分析師評級偏向買進，市場共識看好後市',
                       'sub':  '主流券商維持或上調評級，基本面與技術面催化劑逐步匯聚'})

    # Fill to 4 using genuine positives
    for item in extras:
        if len(cats) >= 4:
            break
        cats.append({'num': len(cats) + 1, **item})

    # Fallback: add factual items if still short (avoid fake positives)
    if len(cats) < 2:
        ref_pe = fwd_pe if fwd_pe > 0 else pe
        if ref_pe > 0:
            cats.append({'num': len(cats)+1,
                         'text': f'本益比 {ref_pe:.1f}x，與同業比較評估合理性',
                         'sub':  '建議對照產業平均本益比，判斷當前估值是否具佈局價值'})
        if beta > 0 and len(cats) < 2:
            cats.append({'num': len(cats)+1,
                         'text': f'Beta {beta:.2f}，{"波動低於大盤，適合穩健布局" if beta < 1 else "波動高於大盤，適合積極型投資人"}',
                         'sub':  '波動性數據有助於評估個股在投資組合中的風險貢獻'})

    return cats[:4]

def gen_investment_value(price, ma5, ma20, ma60, macd_v, dea_v, rsi_v,
                         pe, fwd_pe, roe, profit_margin, rev_growth, eps_growth,
                         beta, debt_equity, vol_ratio):
    s = {}
    # Momentum (0-4)
    if price > ma5 > ma20 > ma60 and macd_v > dea_v and macd_v > 0:
        s['momentum'] = 4
    elif price > ma5 > ma20 > ma60:
        s['momentum'] = 3
    elif price > ma20 > ma60:
        s['momentum'] = 2
    elif price > ma60:
        s['momentum'] = 1
    else:
        s['momentum'] = 0

    # Valuation (0-4)
    ref_pe = fwd_pe if fwd_pe and fwd_pe > 0 else (pe if pe and pe > 0 else 0)
    if   ref_pe <= 0:  s['valuation'] = 2
    elif ref_pe < 15:  s['valuation'] = 4
    elif ref_pe < 25:  s['valuation'] = 3
    elif ref_pe < 40:  s['valuation'] = 2
    elif ref_pe < 60:  s['valuation'] = 1
    else:              s['valuation'] = 0

    # Growth (0-4)
    avg_g = (rev_growth + eps_growth) / 2 if eps_growth else rev_growth
    if   avg_g > 30: s['growth'] = 4
    elif avg_g > 15: s['growth'] = 3
    elif avg_g > 5:  s['growth'] = 2
    elif avg_g > 0:  s['growth'] = 1
    else:            s['growth'] = 0

    # Financial health (0-4)
    h = 2
    if roe > 20:           h += 1
    elif roe < 0:          h -= 1
    if profit_margin > 15: h += 1
    elif profit_margin < 0:h -= 1
    if debt_equity > 200:  h -= 1
    elif debt_equity < 50: h += 1
    s['health'] = max(0, min(4, h))

    def grade(v):
        return 'A+' if v >= 4 else 'A' if v == 3 else 'B' if v == 2 else 'C' if v == 1 else 'D'

    total = sum(s.values()); pct = total / 16
    if   pct >= 0.75: sig, sig_cn, sig_cls = 'STRONG BUY', '強烈買入', 'sv-strong-buy'
    elif pct >= 0.60: sig, sig_cn, sig_cls = 'BUY',        '買入',     'sv-buy'
    elif pct >= 0.45: sig, sig_cn, sig_cls = 'HOLD',       '持有',     'sv-hold'
    elif pct >= 0.30: sig, sig_cn, sig_cls = 'CAUTION',    '觀望',     'sv-caution'
    else:             sig, sig_cn, sig_cls = 'AVOID',      '迴避',     'sv-avoid'

    strengths, weaknesses = [], []
    if s['momentum'] >= 3:  strengths.append('技術趨勢強勁，均線多頭排列完整')
    if s['growth']   >= 3:  strengths.append(f'高速成長，營收 +{rev_growth:.0f}% / EPS +{eps_growth:.0f}%')
    if s['valuation']>= 3:  strengths.append(f'估值合理，預期本益比 {ref_pe:.0f}x 具吸引力')
    if s['health']   >= 3:  strengths.append(f'財務健康，ROE {roe:.0f}%，淨利率 {profit_margin:.0f}%')
    if vol_ratio >= 1.5:    strengths.append(f'量能放大（{vol_ratio:.1f}x），機構積極介入')
    if rsi_v < 40:          strengths.append(f'RSI {rsi_v:.0f} 低檔，技術性反彈空間大')

    if s['valuation'] <= 1 and ref_pe > 0: weaknesses.append(f'估值偏高（本益比 {ref_pe:.0f}x），需業績持續兌現')
    if rsi_v > 70:          weaknesses.append(f'RSI {rsi_v:.0f} 超買，短線追高風險')
    if s['growth'] <= 1:    weaknesses.append('成長動能偏弱，需觀察業績轉機')
    if debt_equity > 150:   weaknesses.append(f'負債比 {debt_equity:.0f}% 偏高，財務槓桿風險')
    if s['momentum'] <= 1:  weaknesses.append('趨勢偏弱，建議等待均線翻多再布局')

    return {
        'signal':   sig,
        'signalCn': sig_cn,
        'signalCls': sig_cls,
        'score':    round(pct * 100),
        'grades': {
            'momentum':  grade(s['momentum']),
            'valuation': grade(s['valuation']),
            'growth':    grade(s['growth']),
            'health':    grade(s['health']),
        },
        'strengths':  strengths[:3],
        'weaknesses': weaknesses[:2],
    }

def gen_etf_investment_value(price, ma5, ma20, ma60, macd_v, dea_v, rsi_v,
                             div_yield, expense_ratio, total_assets, vol_ratio,
                             ytd_return=0, three_yr=0):
    s = {}
    # Momentum (0-4)
    if price > ma5 > ma20 > ma60 and macd_v > dea_v:
        s['momentum'] = 4
    elif price > ma5 > ma20 > ma60:
        s['momentum'] = 3
    elif price > ma20 > ma60:
        s['momentum'] = 2
    elif price > ma60:
        s['momentum'] = 1
    else:
        s['momentum'] = 0

    # Dividend (0-4)
    if   div_yield >= 6:  s['dividend'] = 4
    elif div_yield >= 4:  s['dividend'] = 3
    elif div_yield >= 2:  s['dividend'] = 2
    elif div_yield >= 1:  s['dividend'] = 1
    else:                 s['dividend'] = 0

    # Cost (0-4) — lower expense ratio is better
    if   expense_ratio == 0:    s['cost'] = 2
    elif expense_ratio < 0.2:   s['cost'] = 4
    elif expense_ratio < 0.5:   s['cost'] = 3
    elif expense_ratio < 1.0:   s['cost'] = 2
    elif expense_ratio < 1.5:   s['cost'] = 1
    else:                       s['cost'] = 0

    # Scale (0-4) — larger AUM means more liquidity
    if   total_assets >= 500:   s['scale'] = 4
    elif total_assets >= 100:   s['scale'] = 3
    elif total_assets >= 30:    s['scale'] = 2
    elif total_assets >= 5:     s['scale'] = 1
    else:                       s['scale'] = 0

    def grade(v):
        return 'A+' if v >= 4 else 'A' if v == 3 else 'B' if v == 2 else 'C' if v == 1 else 'D'

    total = sum(s.values()); pct = total / 16
    if   pct >= 0.75: sig, sig_cn, sig_cls = 'STRONG BUY', '強烈買入', 'sv-strong-buy'
    elif pct >= 0.60: sig, sig_cn, sig_cls = 'BUY',        '買入',     'sv-buy'
    elif pct >= 0.45: sig, sig_cn, sig_cls = 'HOLD',       '持有',     'sv-hold'
    elif pct >= 0.30: sig, sig_cn, sig_cls = 'CAUTION',    '觀望',     'sv-caution'
    else:             sig, sig_cn, sig_cls = 'AVOID',      '迴避',     'sv-avoid'

    strengths, weaknesses = [], []
    if s['momentum'] >= 3:  strengths.append('技術趨勢強勁，均線多頭排列，適合趁拉回進場')
    if s['dividend'] >= 3:  strengths.append(f'殖利率 {div_yield:.1f}%，配息豐厚，適合長期存股')
    if s['cost']     >= 3:  strengths.append(f'費用率 {expense_ratio:.2f}%，成本低廉，長期複利效果佳')
    if s['scale']    >= 3:  strengths.append(f'規模 {total_assets:.0f} 億元，流動性充足，買賣彈性高')
    if three_yr > 10:       strengths.append(f'3年年化報酬 {three_yr:.1f}%，長期績效優異')
    if rsi_v < 40:          strengths.append(f'RSI {rsi_v:.0f} 低檔，技術面偏低，分批布局機會')

    if s['momentum'] <= 1:  weaknesses.append('短期趨勢偏弱，建議等待均線翻多再布局，避免追高')
    if s['dividend'] <= 1 and div_yield > 0:  weaknesses.append(f'殖利率 {div_yield:.1f}% 偏低，作為存股工具吸引力有限')
    if s['cost']     <= 1 and expense_ratio > 0: weaknesses.append(f'費用率 {expense_ratio:.2f}% 偏高，長期拖累報酬不可忽視')
    if s['scale']    <= 1:  weaknesses.append('規模較小，流動性風險較高，注意買賣價差')
    if rsi_v > 70:          weaknesses.append(f'RSI {rsi_v:.0f} 超買，短線追高需謹慎，等待拉回再進場')

    return {
        'signal':    sig,
        'signalCn':  sig_cn,
        'signalCls': sig_cls,
        'score':     round(pct * 100),
        'grades': {
            'momentum': grade(s['momentum']),
            'dividend': grade(s['dividend']),
            'cost':     grade(s['cost']),
            'scale':    grade(s['scale']),
        },
        'strengths':  strengths[:3],
        'weaknesses': weaknesses[:2],
        'isEtfScore': True,
    }


def gen_risks(price, ma20, rsi, vol_ratio, week52h,
              pe=0, fwd_pe=0, beta=1.0, debt_equity=0,
              sector='', industry=''):
    risks = []
    from_high = (price - week52h) / week52h * 100 if week52h > 0 else 0
    ref_pe = fwd_pe if fwd_pe > 0 else pe

    # Valuation risk
    if ref_pe > 60:
        risks.append({'level':'high',   'category':'估值風險', 'text':f'本益比 {ref_pe:.0f}x 極高，一旦業績不如預期將面臨大幅估值修正，建議分批布局'})
    elif ref_pe > 35:
        risks.append({'level':'medium', 'category':'估值風險', 'text':f'本益比 {ref_pe:.0f}x 偏高，成長需持續兌現以支撐目前股價'})

    # Technical risk
    if rsi > 75:
        risks.append({'level':'high',   'category':'技術風險', 'text':f'RSI {rsi:.0f} 嚴重超買，技術面高度過熱，短線回調風險極高'})
    elif rsi > 70:
        risks.append({'level':'medium', 'category':'技術風險', 'text':f'RSI {rsi:.0f} 進入超買區，短線追高需謹慎，建議等待拉回'})

    if from_high > -5:
        risks.append({'level':'medium', 'category':'技術風險', 'text':f'股價距52週高點僅 {abs(from_high):.1f}%，面臨歷史強壓力區，突破需大量確認'})

    # Trend risk
    if price < ma20:
        risks.append({'level':'high',   'category':'趨勢風險', 'text':'股價跌破 MA20 均線，中期趨勢可能轉弱，建議降低部位等待均線翻多'})

    # Market risk
    if beta > 1.5:
        risks.append({'level':'medium', 'category':'市場風險', 'text':f'Beta {beta:.1f}，波動性高於大盤 {(beta-1)*100:.0f}%，市場修正時跌幅將顯著放大'})

    # Financial risk
    if debt_equity > 200:
        risks.append({'level':'high',   'category':'財務風險', 'text':f'負債股東權益比 {debt_equity:.0f}%，財務槓桿偏高，升息或景氣下行壓力大'})
    elif debt_equity > 100:
        risks.append({'level':'medium', 'category':'財務風險', 'text':f'負債比 {debt_equity:.0f}%，需關注現金流與利息覆蓋能力'})

    # Chip / volume risk
    if vol_ratio > 3.5:
        risks.append({'level':'medium', 'category':'籌碼風險', 'text':f'成交量爆量（{vol_ratio:.1f}x 均量），短期獲利了結賣壓可能增加，注意籌碼鬆動'})

    # Macro risk — severity depends on valuation and sector
    is_high_pe = ref_pe > 30 or ref_pe == 0  # unknown PE treated as growth
    macro_level = 'medium' if (is_high_pe or 'Technology' in sector) else 'low'
    risks.append({'level': macro_level, 'category': '總經風險',
                  'text': '聯準會利率政策仍具不確定性，高本益比成長股對利率敏感度高' if is_high_pe
                          else '宏觀經濟與通膨走勢仍需追蹤，景氣下行時需評估盈利韌性'})

    # Geopolitical risk — only meaningful for tech/semiconductor exposed to China trade
    is_supply_chain = 'Semiconductor' in industry or 'Electronic' in industry or 'Technology' in sector
    if is_supply_chain:
        risks.append({'level': 'low', 'category': '地緣風險',
                      'text': '中美科技競爭持續，出口管制政策可能影響供應鏈佈局與市場准入'})
    else:
        risks.append({'level': 'low', 'category': '業務風險',
                      'text': '市場競爭加劇與技術迭代加速，財報不如預期或展望保守將引發短期波動'})

    return risks[:6]

def gen_strategy(price, ma5, ma20, ma60, rsi, levels, info=None):
    stop = max(levels['support1'] * 0.97, price * 0.90)

    # Leveraged / inverse ETFs need completely different strategy language
    _info     = info or {}
    _sym      = _info.get('symbol', '').upper().replace('.TWO','').replace('.TW','')
    _name     = (_info.get('longName','') + _info.get('shortName','')).upper()
    _is_lev   = _sym.endswith('L') or '槓桿' in _name or '2倍' in _name
    _is_inv   = _sym.endswith('R') or _sym.endswith('B') or '反向' in _name

    if _is_lev:
        long_t  = '不適合長期持有，槓桿耗損效應將侵蝕長期報酬，建議操作週期以日至週為限'
        swing_t = f'趨勢明確時可短線追進，突破 ${levels["resistance1"]:.2f} 加碼，嚴格設 MA20 止損'
        short_t = f'短線支撐參考 ${levels["support1"]:.2f}，重倉風險極高，部位控制在總資金 10% 內'
    elif _is_inv:
        long_t  = '不適合長期持有，僅限短線空頭避險，持有超過 2 週複利效應將大幅偏離 -1 倍報酬'
        swing_t = f'看空市場時可短線介入，指數反彈（本ETF回落至 ${levels["support1"]:.2f}）時注意止損'
        short_t = f'操作週期建議 1-5 個交易日，平倉後勿持有過夜部位過重'
    elif price > ma20 and rsi < 70:
        long_t  = f'逢回布局，回測 MA20（${ma20:.2f}）附近加倉，止損設 MA60（${ma60:.2f}）下方 3%'
        swing_t = f'波段操作：突破近期高點 ${levels["resistance1"]:.2f} 後加碼，回踩 MA20 止損'
        short_t = f'短線留意支撐位 ${levels["support1"]:.2f} 附近反彈機會，嚴格設止損'
    else:
        long_t  = f'等待股價站穩 MA60（${ma60:.2f}）後再布局，降低進場風險'
        swing_t = f'等待回測 MA20（${ma20:.2f}）確認支撐後入場，止損設前低'
        short_t = f'技術面偏弱，觀望為主，等待均線金叉信號再行動'

    # Price targets: prefer analyst data, fall back to technical levels
    t_mean = safe_float((info or {}).get('targetMeanPrice', 0))
    t_high = safe_float((info or {}).get('targetHighPrice', 0))
    t_low  = safe_float((info or {}).get('targetLowPrice',  0))

    if t_mean > price:
        bull_t    = round(t_high if t_high > t_mean else t_mean * 1.08, 1)
        neutral_t = round(t_mean, 1)
        bear_t    = round(t_low  if 0 < t_low < price else price * 0.90, 1)
    else:
        # No valid analyst coverage — derive from technical levels
        bull_t    = round(max(levels['resistance2'], price * 1.15), 1)
        neutral_t = round(levels['resistance1'] if levels['resistance1'] > price else price * 1.08, 1)
        bear_t    = round(levels['support2']    if levels['support2']    < price else price * 0.90, 1)

    return {
        'long': long_t, 'swing': swing_t, 'short': short_t,
        'stopLoss':       round(stop, 2),
        'bullTarget':     bull_t,
        'neutralTarget':  neutral_t,
        'bearTarget':     bear_t,
    }

# ── Routes ────────────────────────────────────────────────────────
@app.route('/')
@login_required
def index():
    return render_template('index.html')


@app.route('/api/market')
def get_market():
    cached = _cache_get('market')
    if cached: return jsonify(cached)
    syms = {
        'vix':    '^VIX',
        'sp500':  '^GSPC',
        'nasdaq': '^IXIC',
        'dow':    '^DJI',
        'gold':   'GC=F',
        'oil':    'CL=F',          # WTI 原油期貨
        'dxy':    'DX-Y.NYB',
    }
    result = {}
    # 幾個報價同時抓（原本一個一個排隊）
    with ThreadPoolExecutor(max_workers=max(1, len(syms))) as ex:
        for key, val in zip(syms, ex.map(_quote_2d, syms.values())):
            result[key] = val

    # VIX 分級：20 以下屬正常波動，不代表「貪婪」；與恐慌指標頁同一套
    label, cls = fear.vix_label((result.get('vix') or {}).get('v'))
    result['vixLabel'] = label
    result['vixCls']   = cls
    _cache_set('market', result, ttl=60)
    return jsonify(result)


@app.route('/api/fundamentals/<ticker>')
def get_fundamentals(ticker):
    ticker = ticker.upper().strip()
    cached = _cache_get(f'fund:{ticker}')
    if cached: return jsonify(cached)
    try:
        stock  = yf.Ticker(ticker)
        info   = stock.info

        # ── Cash Flow ──
        ocf_val = fcf_val = 0
        try:
            cf = stock.cashflow
            if cf is not None and not cf.empty:
                for lbl in ['Operating Cash Flow', 'Total Cash From Operating Activities']:
                    if lbl in cf.index:
                        ocf_val = safe_float(cf.loc[lbl].iloc[0]); break
                for lbl in ['Free Cash Flow']:
                    if lbl in cf.index:
                        fcf_val = safe_float(cf.loc[lbl].iloc[0]); break
                if fcf_val == 0 and ocf_val != 0:
                    for lbl in ['Capital Expenditure', 'Capital Expenditures']:
                        if lbl in cf.index:
                            fcf_val = ocf_val + safe_float(cf.loc[lbl].iloc[0]); break
        except:
            pass

        # ── Institutional holders ──
        top_holders = []
        try:
            ih = stock.institutional_holders
            if ih is not None and not ih.empty:
                cols = [str(c) for c in ih.columns]
                # Find the holder name column (non-numeric, non-date column)
                name_col = next((c for c in cols if 'holder' in c.lower() or 'institution' in c.lower()), None)
                pct_col  = next((c for c in cols if 'pct' in c.lower() or '%' in c or 'out' in c.lower()), None)
                val_col  = next((c for c in cols if 'value' in c.lower()), None)
                if name_col:
                    for _, row in ih.head(5).iterrows():
                        holder = str(row[name_col])
                        if holder and holder != 'nan' and not holder[:4].isdigit():
                            pct = safe_float(row[pct_col]) if pct_col else 0
                            val = safe_float(row[val_col]) if val_col else 0
                            pct_disp = round(pct * 100, 2) if pct < 1 else round(pct, 2)
                            top_holders.append({
                                'holder': holder[:35],
                                'pct':    pct_disp,
                                'value':  round(val / 1e9, 2),
                            })
        except:
            pass

        # ── Earnings date ──
        earnings_date = None
        try:
            cal = stock.calendar
            if cal is not None and not cal.empty:
                col = cal.columns[0]
                earnings_date = str(col.date()) if hasattr(col, 'date') else str(col)[:10]
        except:
            pass

        mktcap = safe_float(info.get('marketCap', 0))
        fcf_yield = round(fcf_val / mktcap * 100, 2) if mktcap and fcf_val else 0
        price = safe_float(info.get('currentPrice', info.get('regularMarketPrice', 0)))
        pfcf = round(mktcap / fcf_val, 1) if fcf_val and fcf_val > 0 else None

        result = {
            'ticker':       ticker,
            'ocf':          round(ocf_val / 1e9, 2),
            'fcf':          round(fcf_val / 1e9, 2),
            'fcfYield':     fcf_yield,
            'pfcf':         pfcf,
            'debtEquity':   round(safe_float(info.get('debtToEquity', 0)), 1),
            'currentRatio': round(safe_float(info.get('currentRatio', 0)), 2),
            'roe':          round(safe_float(info.get('returnOnEquity', 0)) * 100, 1),
            'roa':          round(safe_float(info.get('returnOnAssets', 0)) * 100, 1),
            'profitMargin': round(safe_float(info.get('profitMargins', 0)) * 100, 1),
            'grossMargin':  round(safe_float(info.get('grossMargins', 0)) * 100, 1),
            'instPct':      round(safe_float(info.get('heldPercentInstitutions', 0)) * 100, 1),
            'insiderPct':   round(safe_float(info.get('heldPercentInsiders', 0)) * 100, 1),
            'shortRatio':   round(safe_float(info.get('shortRatio', 0)), 1),
            'shortPct':     round(safe_float(info.get('shortPercentOfFloat', 0)) * 100, 2),
            'earningsDate': earnings_date,
            'epsEst':       round(safe_float(info.get('forwardEps', 0)), 2),
            'revGrowth':    round(safe_float(info.get('revenueGrowth', 0)) * 100, 1),
            'epsGrowth':    round(safe_float(info.get('earningsGrowth', 0)) * 100, 1),
            'topHolders':   top_holders,
        }
        _cache_set(f'fund:{ticker}', result)
        return jsonify(result)
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/stock/<ticker>')
def get_stock(ticker):
    ticker = ticker.upper().strip()
    cached = _cache_get(f'stock:{ticker}')
    if cached: return jsonify(cached)
    try:
        stock  = yf.Ticker(ticker)
        info   = stock.info
        hist   = _hist(stock, period='1y')

        if hist.empty:
            return jsonify({'error': f'找不到股票 {ticker}，請確認代碼是否正確'}), 404

        # ── Indicators ──
        hist['MA5']  = hist['Close'].rolling(5).mean()
        hist['MA20'] = hist['Close'].rolling(20).mean()
        hist['MA60'] = hist['Close'].rolling(60).mean()

        macd_s, sig_s, hist_s = calc_macd(hist['Close'])
        hist['MACD']     = macd_s
        hist['Signal']   = sig_s
        hist['MACDHist'] = hist_s
        hist['RSI']      = calc_rsi(hist['Close'])

        bb_upper, bb_mid, bb_lower = calc_bollinger(hist['Close'])
        hist['BB_upper'] = bb_upper
        hist['BB_mid']   = bb_mid
        hist['BB_lower'] = bb_lower

        # ── Core values ──
        price = last_valid(hist['Close'])
        prev  = safe_float(hist['Close'].dropna().iloc[-2]) if len(hist['Close'].dropna()) > 1 else price
        change     = price - prev
        change_pct = change / prev * 100 if prev else 0

        ma5    = last_valid(hist['MA5'])
        ma20   = last_valid(hist['MA20'])
        ma60   = last_valid(hist['MA60'])
        macd_v = last_valid(hist['MACD'])
        dea_v  = last_valid(hist['Signal'])
        macd_h = last_valid(hist['MACDHist'])
        rsi_v  = last_valid(hist['RSI'])

        avg_vol   = safe_float(hist['Volume'].rolling(20).mean().iloc[-1])
        curr_vol  = last_valid(hist['Volume'])
        vol_ratio = curr_vol / avg_vol if avg_vol > 0 else 1.0

        week52h = safe_float(info.get('fiftyTwoWeekHigh', hist['High'].max()))
        week52l = safe_float(info.get('fiftyTwoWeekLow',  hist['Low'].min()))

        bb_u = last_valid(hist['BB_upper'])
        bb_m = last_valid(hist['BB_mid'])
        bb_l = last_valid(hist['BB_lower'])
        bb_width = round((bb_u - bb_l) / bb_m * 100, 2) if bb_m else 0
        bb_pos   = round((price - bb_l) / (bb_u - bb_l) * 100, 1) if (bb_u - bb_l) else 50

        # ── Quick financials from info (fast) ──
        short_ratio   = round(safe_float(info.get('shortRatio', 0)), 1)
        short_pct     = round(safe_float(info.get('shortPercentOfFloat', 0)) * 100, 2)
        profit_margin = round(safe_float(info.get('profitMargins', 0)) * 100, 1)
        roe           = round(safe_float(info.get('returnOnEquity', 0)) * 100, 1)
        gross_margin  = round(safe_float(info.get('grossMargins', 0)) * 100, 1)
        debt_equity   = round(safe_float(info.get('debtToEquity', 0)), 1)
        inst_pct      = round(safe_float(info.get('heldPercentInstitutions', 0)) * 100, 1)
        insider_pct   = round(safe_float(info.get('heldPercentInsiders', 0)) * 100, 1)
        rev_growth    = round(safe_float(info.get('revenueGrowth', 0)) * 100, 1)
        eps_growth    = round(safe_float(info.get('earningsGrowth', 0)) * 100, 1)
        fwd_eps       = round(safe_float(info.get('forwardEps', 0)), 2)

        levels      = get_levels(hist)
        conclusions = gen_conclusions(price, ma5, ma20, ma60, macd_v, dea_v, rsi_v, vol_ratio)
        catalysts   = gen_catalysts(price, ma5, ma20, ma60, macd_v, dea_v, rsi_v, vol_ratio, week52h, info)
        risks       = gen_risks(price, ma20, rsi_v, vol_ratio, week52h,
                                pe=safe_float(info.get('trailingPE',0)),
                                fwd_pe=safe_float(info.get('forwardPE',0)),
                                beta=safe_float(info.get('beta',1)),
                                debt_equity=safe_float(info.get('debtToEquity',0)),
                                sector=info.get('sector',''),
                                industry=info.get('industry',''))
        strategy    = gen_strategy(price, ma5, ma20, ma60, rsi_v, levels, info=info)
        returns     = calc_returns(hist)
        invest_val  = gen_investment_value(
            price, ma5, ma20, ma60, macd_v, dea_v, rsi_v,
            pe=safe_float(info.get('trailingPE',0)),
            fwd_pe=safe_float(info.get('forwardPE',0)),
            roe=roe, profit_margin=profit_margin,
            rev_growth=rev_growth, eps_growth=eps_growth,
            beta=safe_float(info.get('beta',1)),
            debt_equity=debt_equity, vol_ratio=vol_ratio)

        # ── Quarterly revenue ──
        quarterly = []
        try:
            qf = stock.quarterly_financials
            if not qf.empty:
                for label in ['Total Revenue', 'Revenue']:
                    if label in qf.index:
                        row = qf.loc[label]
                        for col in row.index[:5]:
                            v = safe_float(row[col])
                            if v > 0:
                                quarterly.append({'period': str(col)[:7], 'revenue': round(v / 1e6, 1)})
                        break
        except:
            pass

        def clean(lst):
            res = []
            for x in lst:
                try:
                    f = float(x)
                    res.append(None if (np.isnan(f) or np.isinf(f)) else round(f, 4))
                except:
                    res.append(None)
            return res

        dates = hist.index.strftime('%Y-%m-%d').tolist()

        result = {
            'ticker':       ticker,
            'name':         info.get('longName', info.get('shortName', ticker)),
            'sector':       info.get('sector', ''),
            'industry':     info.get('industry', ''),
            'country':      info.get('country', ''),
            'description':  (info.get('longBusinessSummary', '') or '')[:300],
            'price':        round(price, 3),
            'change':       round(change, 3),
            'changePct':    round(change_pct, 2),
            'open':         round(last_valid(hist['Open']), 2),
            'high':         round(last_valid(hist['High']), 2),
            'low':          round(last_valid(hist['Low']), 2),
            'prevClose':    round(prev, 2),
            'volume':       safe_int(curr_vol),
            'avgVolume':    safe_int(avg_vol),
            'volRatio':     round(vol_ratio, 2),
            'marketCap':    safe_float(info.get('marketCap', 0)),
            'pe':           round(safe_float(info.get('trailingPE', 0)), 2),
            'forwardPe':    round(safe_float(info.get('forwardPE', 0)), 2),
            'eps':          round(safe_float(info.get('trailingEps', 0)), 2),
            'fwdEps':       fwd_eps,
            'beta':         round(safe_float(info.get('beta', 0)), 2),
            'divYield':     round(safe_float(info.get('dividendYield', 0)), 2),
            'sharesOut':    safe_int(info.get('sharesOutstanding', 0)),
            'week52High':   round(week52h, 2),
            'week52Low':    round(week52l, 2),
            'analystTarget': round(safe_float(info.get('targetMeanPrice', 0)), 2),
            'analystHigh':   round(safe_float(info.get('targetHighPrice', 0)), 2),
            'analystLow':    round(safe_float(info.get('targetLowPrice', 0)), 2),
            'recMean':       round(safe_float(info.get('recommendationMean', 3)), 2),
            'numAnalysts':   safe_int(info.get('numberOfAnalystOpinions', 0)),
            'shortRatio':   short_ratio,
            'shortPct':     short_pct,
            'profitMargin': profit_margin,
            'grossMargin':  gross_margin,
            'roe':          roe,
            'debtEquity':   debt_equity,
            'instPct':      inst_pct,
            'insiderPct':   insider_pct,
            'revGrowth':    rev_growth,
            'epsGrowth':    eps_growth,
            'ma5':    round(ma5, 2),
            'ma20':   round(ma20, 2),
            'ma60':   round(ma60, 2),
            'macdVal':  round(macd_v, 2),
            'deaVal':   round(dea_v, 2),
            'macdHist': round(macd_h, 2),
            'rsi':      round(rsi_v, 2),
            'bbUpper':  round(bb_u, 2),
            'bbMid':    round(bb_m, 2),
            'bbLower':  round(bb_l, 2),
            'bbWidth':  bb_width,
            'bbPos':    bb_pos,
            'levels':      levels,
            'conclusions': conclusions,
            'catalysts':   catalysts,
            'risks':       risks,
            'strategy':    strategy,
            'returns':     returns,
            'investValue': invest_val,
            'quarterly':   quarterly,
            'dates': dates,
            'ohlcv': {
                'open':   clean(hist['Open'].tolist()),
                'high':   clean(hist['High'].tolist()),
                'low':    clean(hist['Low'].tolist()),
                'close':  clean(hist['Close'].tolist()),
                'volume': [safe_int(x) for x in hist['Volume'].tolist()],
            },
            'ma': {
                'ma5':  clean(hist['MA5'].tolist()),
                'ma20': clean(hist['MA20'].tolist()),
                'ma60': clean(hist['MA60'].tolist()),
            },
            'macd': {
                'dif':  clean(hist['MACD'].tolist()),
                'dea':  clean(hist['Signal'].tolist()),
                'hist': clean(hist['MACDHist'].tolist()),
            },
            'bollinger': {
                'upper': clean(hist['BB_upper'].tolist()),
                'mid':   clean(hist['BB_mid'].tolist()),
                'lower': clean(hist['BB_lower'].tolist()),
            },
            'rsiSeries': clean(hist['RSI'].tolist()),
        }
        _cache_set(f'stock:{ticker}', result)
        return jsonify(result)
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'error': str(e)}), 500


def _yahoo_news(ticker):
    """Yahoo 新聞。yfinance 的新聞路徑常壞（會丟 YAHOO! FINANCE IS CURRENTLY DOWN），壞了改用搜尋 API。"""
    try:
        out = []
        for item in (yf.Ticker(ticker).news or []):
            c = item.get('content', {})
            if c.get('title'):
                out.append({'title': c['title'], 'publisher': (c.get('provider') or {}).get('displayName', ''),
                            'url': (c.get('canonicalUrl') or {}).get('url', ''),
                            'summary': (c.get('summary', '') or '')[:180], 'pubTime': c.get('pubDate', '')})
        return out
    except Exception as e:
        print(f'[news] yfinance {ticker}: {e}')
    r = _requests.get('https://query1.finance.yahoo.com/v1/finance/search', timeout=10,
                      params={'q': ticker, 'newsCount': 12, 'quotesCount': 0}, headers={'User-Agent': 'Mozilla/5.0'})
    return [{'title': n['title'], 'publisher': n.get('publisher', ''), 'url': n.get('link', ''), 'summary': '',
             'pubTime': pd.Timestamp(n['providerPublishTime'], unit='s', tz='UTC').strftime('%Y-%m-%dT%H:%M:%SZ') if n.get('providerPublishTime') else ''}
            for n in r.json().get('news', []) if n.get('title')]


@app.route('/api/news/<ticker>')
def get_news(ticker):
    ticker = ticker.upper().strip()
    cached = _cache_get(f'news:{ticker}')
    if cached: return jsonify(cached)
    try:
        result = {'ticker': ticker, 'articles': _yahoo_news(ticker)[:12]}
        _cache_set(f'news:{ticker}', result, ttl=180)
        return jsonify(result)
    except Exception as e:
        return jsonify({'ticker': ticker, 'articles': [], 'error': str(e)})


import re as _re
_TICKER_RE = _re.compile(r'^[A-Z0-9\.\-\^]{1,20}$')
_TW_TICKER_RE = _re.compile(r'^[0-9]{4,6}([A-Z]{0,2})?(\.(TW|TWO))?$', _re.IGNORECASE)

# ── Taiwan Chinese Name Cache ─────────────────────────────────────────
_TW_NAME_CACHE: dict = {}
_TW_NAME_LOADED = False
_TW_NAME_LOCK   = threading.Lock()

def _load_tw_names():
    global _TW_NAME_CACHE, _TW_NAME_LOADED
    if _TW_NAME_LOADED:
        return
    with _TW_NAME_LOCK:
        if _TW_NAME_LOADED:
            return
        try:
            r = _requests.get(
                'https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL',
                timeout=8, headers={'User-Agent': 'Mozilla/5.0'}
            )
            for item in r.json():
                code = item.get('Code', '')
                name = item.get('Name', '')
                if code and name:
                    _TW_NAME_CACHE[code] = name
        except:
            pass
        try:
            r = _requests.get(
                'https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes',
                timeout=8, headers={'User-Agent': 'Mozilla/5.0'}
            )
            for item in r.json():
                code = item.get('SecuritiesCompanyCode', '')
                name = item.get('CompanyAbbreviation', '')
                if code and name:
                    _TW_NAME_CACHE[code] = name
        except:
            pass
        _TW_NAME_LOADED = True

def get_tw_cn_name(ticker, fallback=''):
    _load_tw_names()
    code = ticker.replace('.TWO','').replace('.TW','')
    if code in _TW_NAME_CACHE:
        return _TW_NAME_CACHE[code]
    return tw_board.stock_name(code) or fallback

# 在背景預先載入
threading.Thread(target=_load_tw_names, daemon=True).start()

def _valid_ticker(t):
    return bool(_TICKER_RE.match(t))

def _valid_tw_ticker(raw):
    return bool(_TW_TICKER_RE.match(raw.strip().upper()))

def safe_div_yield_pct(info):
    raw = safe_float(info.get('dividendYield', 0))
    return raw if raw > 1 else raw * 100

def calc_bias(close, periods=(5, 20, 60)):
    result = {}
    for p in periods:
        ma = close.rolling(p).mean()
        result[p] = ((close - ma) / ma * 100).round(2)
    return result

def calc_vwma(close, volume, period=20):
    pv = close * volume
    return pv.rolling(period).sum() / volume.rolling(period).sum()

# ── Taiwan Helpers ────────────────────────────────────────────────────
def tw_normalize(raw):
    raw = raw.strip().upper()
    if raw.endswith('.TW') or raw.endswith('.TWO'):
        return raw
    return raw + '.TW'

def tw_display(ticker):
    return ticker.replace('.TWO', '').replace('.TW', '')

def gen_tw_strategy(price, ma5, ma20, ma60, rsi, levels, week52h, week52l, info):
    pe           = safe_float(info.get('trailingPE', 0))
    fwd_eps      = safe_float(info.get('forwardEps', 0))
    trailing_eps = safe_float(info.get('trailingEps', 0))
    div_rate     = safe_float(info.get('dividendRate', 0))
    analyst_t    = safe_float(info.get('targetMeanPrice', 0))
    r1           = levels['resistance1']
    s1           = levels['support1']
    bull_candidates = []
    if analyst_t > price * 1.02:
        bull_candidates.append(analyst_t)
    if week52h > price * 1.01:
        bull_candidates.append(week52h * 1.03)
    eps = fwd_eps if fwd_eps > 0 else trailing_eps
    if eps > 0 and pe > 0:
        bull_candidates.append(eps * min(pe * 1.1, 30))
    bull_candidates.append(r1 * 1.05)
    bull_t = round(max(c for c in bull_candidates if c > price * 1.01), 1) \
             if any(c > price * 1.01 for c in bull_candidates) \
             else round(r1 * 1.05, 1)
    if eps > 0 and pe > 0:
        neutral_t = round(eps * pe, 1)
    else:
        neutral_t = round(r1, 1)
    bear_t = round(s1 * 0.97, 1)
    if div_rate > 0:
        yield_floor = round(div_rate / 0.07, 1)
        bear_t = max(bear_t, yield_floor)
    stop = max(s1 * 0.97, price * 0.90)
    if price > ma20 and rsi < 70:
        long_t  = f'逢回布局，回測 MA20（{ma20:.2f}）附近加倉，止損設 MA60（{ma60:.2f}）下方 3%'
        swing_t = f'波段操作：突破近期高點 {r1:.2f} 後加碼，回踩 MA20 止損'
        short_t = f'短線留意支撐位 {s1:.2f} 附近反彈機會，嚴格設止損'
    else:
        long_t  = f'等待股價站穩 MA60（{ma60:.2f}）後再布局，降低進場風險'
        swing_t = f'等待回測 MA20（{ma20:.2f}）確認支撐後入場，止損設前低'
        short_t = f'技術面偏弱，觀望為主，等待均線金叉信號再行動'
    return {
        'long': long_t, 'swing': swing_t, 'short': short_t,
        'stopLoss':      round(stop, 2),
        'bullTarget':    bull_t,
        'neutralTarget': neutral_t,
        'bearTarget':    bear_t,
    }

def gen_tw_risks(price, ma20, rsi, vol_ratio, week52h,
                 pe=0, fwd_pe=0, beta=1.0, debt_equity=0,
                 is_etf=False, inst_pct=0, ticker='', etf_name=''):
    risks = []
    from_high = (price - week52h) / week52h * 100 if week52h > 0 else 0
    ref_pe = fwd_pe if fwd_pe > 0 else pe

    if not is_etf:  # PE is not a meaningful metric for ETFs
        if ref_pe > 30:
            risks.append({'level':'high',   'category':'估值風險', 'text':f'本益比 {ref_pe:.0f}x 高於台股歷史均值（約15-20x），業績須持續超預期才能支撐估值'})
        elif ref_pe > 20:
            risks.append({'level':'medium', 'category':'估值風險', 'text':f'本益比 {ref_pe:.0f}x 略高，需關注業績成長是否持續兌現'})

    if rsi > 75:
        risks.append({'level':'high',   'category':'技術風險', 'text':f'RSI {rsi:.0f} 嚴重超買，技術面過熱，短線回調風險高，建議等待拉回再布局'})
    elif rsi > 70:
        risks.append({'level':'medium', 'category':'技術風險', 'text':f'RSI {rsi:.0f} 進入超買區，短線追高需謹慎，可等待拉回均線再進場'})

    if from_high > -5:
        risks.append({'level':'medium', 'category':'技術風險', 'text':f'接近52週高點（距頂 {abs(from_high):.1f}%），面臨歷史強壓力區，突破需大量配合'})

    if price < ma20:
        risks.append({'level':'high',   'category':'趨勢風險', 'text':'跌破 MA20 均線，中期趨勢可能轉弱，建議降低部位等待均線翻多'})

    if beta > 1.5:
        risks.append({'level':'medium', 'category':'市場風險', 'text':f'Beta {beta:.1f}，波動性顯著高於大盤，市場修正時跌幅將放大'})

    if debt_equity > 150:
        risks.append({'level':'high',   'category':'財務風險', 'text':f'負債股東權益比 {debt_equity:.0f}%，財務槓桿偏高，利率上升或景氣下行壓力大'})
    elif debt_equity > 80:
        risks.append({'level':'medium', 'category':'財務風險', 'text':f'負債比 {debt_equity:.0f}%，需關注現金流與利息覆蓋能力'})

    if vol_ratio > 3.5:
        risks.append({'level':'medium', 'category':'籌碼風險', 'text':f'成交量爆量（{vol_ratio:.1f}x 均量），短期獲利了結賣壓可能增加，注意籌碼鬆動'})

    # ETF-specific risk: differentiate leveraged/inverse from regular
    if is_etf:
        sym  = ticker.upper().replace('.TWO', '').replace('.TW', '')
        name_upper = etf_name.upper()
        is_lev = sym.endswith('L') or '槓桿' in name_upper or '2倍' in name_upper
        is_inv = sym.endswith('R') or sym.endswith('B') or '反向' in name_upper or 'INVERSE' in name_upper
        if is_lev:
            risks.append({'level':'high', 'category':'槓桿耗損風險',
                          'text':'槓桿ETF每日重新平衡，長期持有因複利衰減效應（beta slippage）報酬將顯著偏離2倍指數，不適合長期持有或定期定額'})
        elif is_inv:
            risks.append({'level':'high', 'category':'方向風險',
                          'text':'反向ETF僅適合短線避險，長期持有因複利效應將顯著偏離預期報酬，須嚴格設定停利停損'})
        else:
            risks.append({'level':'low', 'category':'追蹤風險',
                          'text':'ETF追蹤誤差與折溢價可能影響實際報酬，建議定期確認 NAV 與市價差異'})

    # Geopolitical risk — always relevant for Taiwan
    risks.append({'level':'medium', 'category':'地緣風險',
                  'text':'兩岸關係緊張及地緣政治局勢仍是台股最大不確定因素，可能引發外資快速撤離並衝擊市場'})

    # Macro risk — always relevant for Taiwan
    risks.append({'level':'medium', 'category':'總經風險',
                  'text':'台灣央行利率政策、新台幣匯率走勢及全球景氣循環均對台股形成壓力，需密切追蹤'})

    # Foreign ownership risk — only if inst_pct is actually high
    if inst_pct >= 25:
        risks.append({'level':'low', 'category':'外資風險',
                      'text':f'外資持股 {inst_pct:.0f}%，全球風險趨避情緒升溫時可能引發大量賣超，衝擊市場流動性'})

    return risks[:6]

def gen_tw_catalysts(price, ma5, ma20, ma60, macd, dea, rsi,
                     vol_ratio, week52h, info, is_etf=False):
    cats = []
    if price >= week52h * 0.97:
        cats.append({'num': 1, 'text': '突破或接近52週高點，強勢創高訊號',
                     'sub': '價格創新高，市場認可度提升，突破確認後動能強勁'})
    if macd > dea and macd > 0:
        cats.append({'num': len(cats)+1, 'text': 'MACD 金叉且在零軸上方，多頭動能強勁',
                     'sub': '短中期均偏多，技術面轉強訊號確立'})
    if vol_ratio >= 1.5:
        cats.append({'num': len(cats)+1, 'text': f'成交量放大（{vol_ratio:.1f}x 均量），法人積極介入',
                     'sub': '三大法人買超，籌碼結構改善，主力護盤意願強'})
    if price > ma5 > ma20 > ma60:
        cats.append({'num': len(cats)+1, 'text': '均線多頭排列完整，趨勢強勢',
                     'sub': '短中長期均線支撐，回撐布局機會，趨勢延續性高'})

    if is_etf:
        name      = (info.get('longName', '') + ' ' + info.get('shortName', '')).upper()
        # yfinance returns dividendYield as a percentage for TW tickers (e.g. 6.65 = 6.65%)
        div_yield = safe_float(info.get('dividendYield', 0))
        sym       = info.get('symbol', '').upper().replace('.TWO', '').replace('.TW', '')

        is_leveraged = sym.endswith('L') or '槓桿' in name or '2倍' in name
        is_inverse   = sym.endswith('R') or '反向' in name or 'INVERSE' in name
        is_bond      = '債' in name or 'BOND' in name
        is_esg       = 'ESG' in name or '永續' in name
        is_income    = '高息' in name or '高股息' in name or div_yield >= 4

        if is_leveraged:
            item0 = {'text': '短線波段放大工具，掌握指數趨勢倍數報酬',
                     'sub':  '適合有操作經驗的短線投資人，不適合長期持有或定期定額'}
        elif is_inverse:
            item0 = {'text': '空頭避險工具，指數下跌時反向獲利',
                     'sub':  '適合短線避險或看空操作，不適合長期持有'}
        elif is_bond:
            item0 = {'text': '固定收益特性，股債配置降低整體波動',
                     'sub':  '與股票低相關性，有效分散組合風險，適合穩健型投資人'}
        elif is_esg:
            item0 = {'text': 'ESG永續趨勢，國際機構資金優先配置標的',
                     'sub':  '符合全球ESG投資潮流，機構法人偏好，長期估值支撐佳'}
        else:
            item0 = {'text': '長期定期定額最佳工具，分散風險效果佳',
                     'sub':  '追蹤指數，分散個股風險，適合長期穩健投資人'}

        item1 = {'text': '費用率低廉，長期複利效果顯著優越',
                 'sub':  '相較主動基金費用低，長期績效差異大'}

        if is_leveraged or is_inverse:
            item2 = {'text': '短線操作為主，嚴格控制持有時間與部位',
                     'sub':  '複利衰減效應使長期持有報酬大幅偏離預期，建議持有週期不超過數週'}
        elif div_yield == 0:
            item2 = {'text': '不配息設計，股息自動滾入淨值複利效果佳',
                     'sub':  '股利完整保留於淨值，免配息扣稅，長期資本累積效率更高'}
        elif is_income:
            item2 = {'text': f'高殖利率 {div_yield:.1f}%，現金流穩定豐厚',
                     'sub':  '高額定期配息，適合退休規劃與追求現金流的存股族'}
        else:
            item2 = {'text': f'配息 {div_yield:.1f}%，適合退休規劃與現金流需求',
                     'sub':  '定期配息提供穩定現金流，適合保守型投資人'}

        item3 = {'text': '流動性佳，買賣彈性高於一般基金',
                 'sub':  '交易所掛牌，隨時買賣，不受申購贖回限制'}

        extras = [item0, item1, item2, item3]
    else:
        sector     = info.get('sector', '')
        industry   = info.get('industry', '')
        div_yield  = safe_float(info.get('dividendYield', 0))   # TW: already %
        inst_pct   = round(safe_float(info.get('heldPercentInstitutions', 0)) * 100, 1)
        rev_growth = round(safe_float(info.get('revenueGrowth', 0)) * 100, 1)
        target     = safe_float(info.get('targetMeanPrice', 0))

        extras = []

        # Analyst target — only if meaningful upside
        if target > price * 1.1:
            upside = (target / price - 1) * 100
            extras.append({'text': f'分析師共識目標 ${target:.1f}（潛在漲幅 +{upside:.0f}%）',
                           'sub':  '券商看好後市，平均目標價相對現價仍有顯著上漲空間'})

        # Sector — neutral, fact-based (no macro timing claims)
        if 'Semiconductor' in industry or 'Electronic' in industry or 'Technology' in sector:
            extras.append({'text': 'AI / 半導體供應鏈長期成長邏輯清晰',
                           'sub':  '受惠全球算力與終端裝置需求擴張，台廠在供應鏈中地位穩固'})
        elif 'Financial' in sector or 'Insurance' in industry or 'Bank' in industry:
            extras.append({'text': '金融業務多元化，利差與手續費收入組合穩定',
                           'sub':  '業務涵蓋零售銀行、壽險、財管等，收入結構分散'})
        elif 'Basic Materials' in sector or 'Chemical' in industry or 'Steel' in industry:
            extras.append({'text': '原材料產業具景氣循環特性，現金流相對充沛',
                           'sub':  '景氣回升期間受惠產品報價上漲，自由現金流改善'})
        elif 'Consumer' in sector:
            extras.append({'text': '品牌護城河穩固，定價能力強',
                           'sub':  '高品牌忠誠度保護利潤率，消費需求具韌性'})

        # Revenue growth — only when positive
        if rev_growth > 15:
            extras.append({'text': f'營收年增 {rev_growth:.0f}%，業績高速成長',
                           'sub':  '高速成長印證商業模式可行，機構法人持續上調目標價'})
        elif rev_growth > 5:
            extras.append({'text': f'營收成長 {rev_growth:.0f}%，基本面持續改善',
                           'sub':  '成長軌道持續，盈利品質穩定，本益比有基本面支撐'})
        elif rev_growth > 0:
            extras.append({'text': f'營收小幅成長 {rev_growth:.1f}%，業績逐步回穩',
                           'sub':  '成長動能初步回升，若下季加速將成更強力催化劑'})
        # rev_growth <= 0：不加，負成長不是催化劑

        # Institutional holding — only if meaningfully high
        if inst_pct >= 30:
            extras.append({'text': f'外資持股 {inst_pct:.0f}%，法人籌碼穩固',
                           'sub':  '機構長線佈局，籌碼結構穩定，護盤意願強'})

        # Dividend — only if actually paying a meaningful yield
        if div_yield >= 5:
            extras.append({'text': f'高殖利率 {div_yield:.1f}%，現金流豐厚',
                           'sub':  '高股息防禦特性，適合存股族，配息穩定提供抗跌保護'})
        elif div_yield >= 2:
            extras.append({'text': f'殖利率 {div_yield:.1f}%，股東回饋穩定',
                           'sub':  '定期現金股利，配息政策明確，適合長線持有'})

    for item in extras:
        if len(cats) >= 4:
            break
        cats.append({'num': len(cats) + 1, **item})

    # Fallback: factual items to avoid faking positives
    if len(cats) < 2:
        fwd_pe = safe_float(info.get('forwardPE', 0))
        pe     = safe_float(info.get('trailingPE', 0))
        beta   = safe_float(info.get('beta', 0))
        ref_pe = fwd_pe if fwd_pe > 0 else pe
        if ref_pe > 0:
            cats.append({'num': len(cats)+1,
                         'text': f'本益比 {ref_pe:.1f}x，評估當前估值合理性',
                         'sub':  '建議與同業及歷史均值比較，判斷是否仍有布局價值'})
        if beta > 0 and len(cats) < 2:
            cats.append({'num': len(cats)+1,
                         'text': f'Beta {beta:.2f}，{"波動低於大盤，適合穩健布局" if beta < 1 else "波動較高，適合積極型投資人"}',
                         'sub':  '了解個股波動性有助於設定適當部位與停損點'})

    return cats[:4]


# ── Taiwan Routes ─────────────────────────────────────────────────────
@app.route('/tv')
@login_required
def tv_page():
    return render_template('tv.html')


@app.route('/portfolio')
@login_required
def portfolio():
    return render_template('portfolio.html')


@app.route('/api/compare')
def compare_stocks():
    tickers_raw = request.args.get('tickers', '')
    tickers = [t.strip().upper() for t in tickers_raw.split(",") if t.strip()][:10]
    if not tickers:
        return jsonify([])

    def fetch_compare(ticker):
        is_tw = ticker.endswith('.TW') or ticker.endswith('.TWO')
        cache_key = f'cmp:{ticker}'
        cached = _cache_get(cache_key)
        if cached:
            return cached
        try:
            t = tw_normalize(ticker) if is_tw else ticker
            stock = yf.Ticker(t)
            info  = stock.info
            hist  = _hist(stock, period='6mo')
            if hist.empty:
                return {'ticker': ticker, 'error': '找不到資料'}

            close = hist['Close']
            price = last_valid(close)
            prev  = safe_float(close.dropna().iloc[-2]) if len(close.dropna()) > 1 else price
            change_pct = (price / prev - 1) * 100 if prev else 0

            n = len(close)
            ma20 = safe_float(close.rolling(min(20, n)).mean().iloc[-1])
            ma60 = safe_float(close.rolling(min(60, n)).mean().iloc[-1])
            rsi  = safe_float(calc_rsi(close).iloc[-1])
            macd_s, sig_s, hist_s = calc_macd(close)
            macd_v = safe_float(macd_s.iloc[-1])
            sig_v  = safe_float(sig_s.iloc[-1])

            week52h = safe_float(info.get('fiftyTwoWeekHigh', hist['High'].max()))
            week52l = safe_float(info.get('fiftyTwoWeekLow',  hist['Low'].min()))
            from52h = round((price / week52h - 1) * 100, 1) if week52h > 0 else 0

            avg_vol   = safe_float(hist['Volume'].rolling(min(20, n)).mean().iloc[-1])
            curr_vol  = last_valid(hist['Volume'])
            vol_ratio = curr_vol / avg_vol if avg_vol > 0 else 1.0

            bull = sum([price > ma20, price > ma60,
                        macd_v > sig_v, rsi < 50, vol_ratio > 1.3])
            if   bull >= 4: sig_label, sig_cls = '強勢多頭', 'sv-strong-buy'
            elif bull >= 3: sig_label, sig_cls = '偏多',     'sv-buy'
            elif bull >= 2: sig_label, sig_cls = '中性',     'sv-hold'
            else:           sig_label, sig_cls = '偏弱',     'sv-caution'

            div_yield = round(safe_float(info.get('dividendYield', 0)), 2)

            analyst_target = round(safe_float(info.get('targetMeanPrice', 0)), 2)
            upside = round((analyst_target / price - 1) * 100, 1) if analyst_target > 0 and price > 0 else 0

            result = {
                'ticker':       ticker,
                'name':         (info.get('shortName') or info.get('longName') or ticker)[:25],
                'price':        round(price, 2),
                'changePct':    round(change_pct, 2),
                'pe':           round(safe_float(info.get('trailingPE',  0)), 1),
                'fwdPe':        round(safe_float(info.get('forwardPE',   0)), 1),
                'roe':          round(safe_float(info.get('returnOnEquity', 0)) * 100, 1),
                'divYield':     div_yield,
                'beta':         round(safe_float(info.get('beta', 0)), 2),
                'instPct':      round(safe_float(info.get('heldPercentInstitutions', 0)) * 100, 1),
                'revGrowth':    round(safe_float(info.get('revenueGrowth', 0)) * 100, 1),
                'profitMargin': round(safe_float(info.get('profitMargins', 0)) * 100, 1),
                'mktCap':       safe_float(info.get('marketCap', 0)),
                'rsi':          round(rsi, 1),
                'macdBull':     macd_v > sig_v,
                'volRatio':     round(vol_ratio, 2),
                'week52High':   round(week52h, 2),
                'week52Low':    round(week52l, 2),
                'from52High':   from52h,
                'analystTarget':analyst_target,
                'upside':       upside,
                'signal':       sig_label,
                'signalCls':    sig_cls,
                'aboveMa20':    price > ma20,
                'aboveMa60':    price > ma60,
                'isTw':         is_tw,
            }
            _cache_set(cache_key, result, ttl=180)
            return result
        except Exception as e:
            return {'ticker': ticker, 'error': str(e)[:80]}

    with ThreadPoolExecutor(max_workers=5) as ex:
        futures = {ex.submit(fetch_compare, t): t for t in tickers}
        results = {}
        for f in as_completed(futures):
            r = f.result()
            results[r.get('ticker', '')] = r

    return jsonify([results.get(t, {'ticker': t, 'error': '載入失敗'}) for t in tickers])


@app.route('/tw')
@login_required
def tw_index():
    return render_template('tw_stock.html')


def _tw_index_from_snapshot(now=None, max_age=90):
    """加權／櫃買指數：背景程式的即時快照（tw_realtime.json）夠新就直接用，不必再打一次證交所 MIS。

    MIS 一次要 1～6 秒，而且這個端點每個頁面都會叫。快照可以用的兩種情況：
    1. 盤中有人在看盤（背景每幾十秒輪詢一次）：快照在 max_age 秒內。
    2. 已收盤：指數那一筆的成交時間在 13:30 之後，而且是「最近一個平日」的資料
       （週末、隔天開盤前都算）。平日遇到休市日判斷不出來，就回 None 照舊打 MIS。
    兩個指數都要有，缺一個就回 None。
    """
    try:
        snap = tw_board._read_rt() or {}
        q = snap.get('quotes') or {}
        now = now or tw_board._now()
        today = now.strftime('%Y%m%d')
        fresh = False
        ts = snap.get('ts')
        if ts:
            age = (now.tz_localize(None) - pd.Timestamp(ts)).total_seconds()
            fresh = 0 <= age <= max_age and snap.get('date') == today
        # 最近一個「已經收盤」的平日
        d = now
        if d.weekday() < 5 and d.hour * 100 + d.minute < 1335:
            d = d - pd.Timedelta(days=1)
        while d.weekday() >= 5:
            d = d - pd.Timedelta(days=1)
        last_session = d.strftime('%Y%m%d')
        in_session = now.weekday() < 5 and 900 <= now.hour * 100 + now.minute < 1335
        out = {}
        for key, code in (('twii', 't00'), ('twoii', 'o00')):
            m = q.get(code) or {}
            cur, prev = safe_float(m.get('price')), safe_float(m.get('prev'))
            final = (not in_session) and m.get('date') == last_session and (m.get('time') or '') >= '13:30'
            if cur <= 0 or not (fresh or final):
                return None
            out[key] = {'v': round(cur, 2), 'pct': round((cur / prev - 1) * 100, 2) if prev else 0}
        return out
    except Exception as e:
        print(f'[tw_market] snapshot: {e}')
        return None


@app.route('/api/tw/market')
def get_tw_market():
    cached = _cache_get('tw_market')
    if cached: return jsonify(cached)
    # 加權 / 櫃買指數用證交所 MIS 即時資料（Yahoo 沒有 ^TWOII）
    result = _tw_index_from_snapshot() or {}
    if not result:
      try:
        r = _requests.get('https://mis.twse.com.tw/stock/api/getStockInfo.jsp?json=1&delay=0'
                          '&ex_ch=tse_t00.tw|otc_o00.tw',
                          headers={'User-Agent': 'Mozilla/5.0'}, timeout=8).json()
        for m in r.get('msgArray', []):
            cur, prev = safe_float(m.get('z')), safe_float(m.get('y'))
            if cur > 0:
                key = 'twii' if m.get('c') == 't00' else 'twoii'
                result[key] = {'v': round(cur, 2),
                               'pct': round((cur / prev - 1) * 100, 2) if prev else 0}
      except Exception as e:
        print(f'[tw_market] MIS index: {e}')
    syms = {
        'usdtwd': 'USDTWD=X',
        'gold':   'GC=F',
        'oil':    'CL=F',          # WTI 原油期貨
        'vix':    '^VIX',
    }
    if 'twii' not in result:
        syms['twii'] = '^TWII'
    # 幾個報價同時抓（原本一個一個排隊）
    with ThreadPoolExecutor(max_workers=max(1, len(syms))) as ex:
        for key, val in zip(syms, ex.map(_quote_2d, syms.values())):
            result[key] = val

    # VIX 分級：20 以下屬正常波動，不代表「貪婪」；與恐慌指標頁同一套
    label, cls = fear.vix_label((result.get('vix') or {}).get('v'))
    result['vixLabel'] = label
    result['vixCls']   = cls
    _cache_set('tw_market', result, ttl=60)
    return jsonify(result)


@app.route('/api/tw/stock/<ticker>')
def get_tw_stock(ticker):
    ticker = tw_normalize(ticker)
    cached = _cache_get(f'tw_stock:{ticker}')
    if cached: return jsonify(cached)
    try:
        stock = yf.Ticker(ticker)
        info  = stock.info
        hist  = _hist(stock, period='1y')

        # Fallback .TWO
        if hist.empty and ticker.endswith('.TW'):
            alt   = ticker.replace('.TW', '.TWO')
            stock = yf.Ticker(alt)
            info  = stock.info
            hist  = _hist(stock, period='1y')
            if not hist.empty:
                ticker = alt

        if hist.empty:
            return jsonify({'error': f'找不到股票 {ticker}，請確認代碼是否正確'}), 404

        is_etf = info.get('quoteType', '').upper() == 'ETF'

        hist['MA5']  = hist['Close'].rolling(5).mean()
        hist['MA20'] = hist['Close'].rolling(20).mean()
        hist['MA60'] = hist['Close'].rolling(60).mean()
        macd_s, sig_s, hist_s = calc_macd(hist['Close'])
        hist['MACD']     = macd_s
        hist['Signal']   = sig_s
        hist['MACDHist'] = hist_s
        hist['RSI']      = calc_rsi(hist['Close'])
        bb_u, bb_m, bb_l = calc_bollinger(hist['Close'])
        hist['BB_upper'] = bb_u
        hist['BB_mid']   = bb_m
        hist['BB_lower'] = bb_l

        price = last_valid(hist['Close'])
        prev  = safe_float(hist['Close'].dropna().iloc[-2]) if len(hist['Close'].dropna()) > 1 else price
        change     = price - prev
        change_pct = change / prev * 100 if prev else 0

        ma5    = last_valid(hist['MA5'])
        ma20   = last_valid(hist['MA20'])
        ma60   = last_valid(hist['MA60'])
        macd_v = last_valid(hist['MACD'])
        dea_v  = last_valid(hist['Signal'])
        macd_h = last_valid(hist['MACDHist'])
        rsi_v  = last_valid(hist['RSI'])

        avg_vol  = safe_float(hist['Volume'].rolling(20).mean().iloc[-1])
        curr_vol = last_valid(hist['Volume'])
        vol_ratio = curr_vol / avg_vol if avg_vol > 0 else 1.0

        week52h = safe_float(info.get('fiftyTwoWeekHigh', hist['High'].max()))
        week52l = safe_float(info.get('fiftyTwoWeekLow',  hist['Low'].min()))

        bbu = last_valid(hist['BB_upper'])
        bbm = last_valid(hist['BB_mid'])
        bbl = last_valid(hist['BB_lower'])
        bb_width = round((bbu - bbl) / bbm * 100, 2) if bbm else 0
        bb_pos   = round((price - bbl) / (bbu - bbl) * 100, 1) if (bbu - bbl) else 50

        profit_margin = round(safe_float(info.get('profitMargins',     0)) * 100, 1)
        roe           = round(safe_float(info.get('returnOnEquity',     0)) * 100, 1)
        gross_margin  = round(safe_float(info.get('grossMargins',       0)) * 100, 1)
        debt_equity   = round(safe_float(info.get('debtToEquity',       0)), 1)
        inst_pct      = round(safe_float(info.get('heldPercentInstitutions', 0)) * 100, 1)
        insider_pct   = round(safe_float(info.get('heldPercentInsiders', 0)) * 100, 1)
        rev_growth    = round(safe_float(info.get('revenueGrowth',      0)) * 100, 1)
        eps_growth    = round(safe_float(info.get('earningsGrowth',     0)) * 100, 1)
        short_ratio   = round(safe_float(info.get('shortRatio',         0)), 1)
        short_pct     = round(safe_float(info.get('shortPercentOfFloat',0)) * 100, 2)
        fwd_eps       = round(safe_float(info.get('forwardEps',         0)), 2)

        levels      = get_levels(hist)
        conclusions = gen_conclusions(price, ma5, ma20, ma60, macd_v, dea_v, rsi_v, vol_ratio)
        catalysts   = gen_tw_catalysts(price, ma5, ma20, ma60, macd_v, dea_v, rsi_v,
                                       vol_ratio, week52h, info, is_etf)
        risks       = gen_tw_risks(price, ma20, rsi_v, vol_ratio, week52h,
                                   pe=safe_float(info.get('trailingPE', 0)),
                                   fwd_pe=safe_float(info.get('forwardPE', 0)),
                                   beta=safe_float(info.get('beta', 1)),
                                   debt_equity=safe_float(info.get('debtToEquity', 0)),
                                   is_etf=is_etf,
                                   inst_pct=inst_pct,
                                   ticker=ticker,
                                   etf_name=info.get('longName', '') + info.get('shortName', '') if is_etf else '')
        strategy    = gen_strategy(price, ma5, ma20, ma60, rsi_v, levels, info=info)
        returns     = calc_returns(hist)
        invest_val  = gen_investment_value(
            price, ma5, ma20, ma60, macd_v, dea_v, rsi_v,
            pe=safe_float(info.get('trailingPE', 0)),
            fwd_pe=safe_float(info.get('forwardPE', 0)),
            roe=roe, profit_margin=profit_margin,
            rev_growth=rev_growth, eps_growth=eps_growth,
            beta=safe_float(info.get('beta', 1)),
            debt_equity=debt_equity, vol_ratio=vol_ratio)

        quarterly = []
        try:
            qf = stock.quarterly_financials
            if not qf.empty:
                for lbl in ['Total Revenue', 'Revenue']:
                    if lbl in qf.index:
                        row = qf.loc[lbl]
                        for col in row.index[:5]:
                            v = safe_float(row[col])
                            if v > 0:
                                quarterly.append({'period': str(col)[:7], 'revenue': round(v / 1e6, 1)})
                        break
        except:
            pass

        # ETF extra data
        etf_data = None
        if is_etf:
            ta = safe_float(info.get('totalAssets', 0))
            er = safe_float(info.get('annualReportExpenseRatio', info.get('totalExpenseRatio', 0)))
            if er > 1: er /= 100
            ta_yi = round(ta / 1e8, 1)
            er_pct = round(er * 100, 4) if er > 0 else 0
            three_yr = round(safe_float(info.get('threeYearAverageReturn', 0)) * 100, 2)
            five_yr  = round(safe_float(info.get('fiveYearAverageReturn',  0)) * 100, 2)
            ytd_ret  = round(safe_float(info.get('ytdReturn', 0)) * 100, 2)
            etf_data = {
                'totalAssets':   ta_yi,
                'expenseRatio':  er_pct,
                'threeYrReturn': three_yr,
                'fiveYrReturn':  five_yr,
                'ytdReturn':     ytd_ret,
                'category':      info.get('category', ''),
                'fundFamily':    info.get('fundFamily', ''),
            }
            invest_val = gen_etf_investment_value(
                price, ma5, ma20, ma60, macd_v, dea_v, rsi_v,
                div_yield=round(safe_float(info.get('dividendYield', 0)), 2),
                expense_ratio=er_pct,
                total_assets=ta_yi,
                vol_ratio=vol_ratio,
                ytd_return=ytd_ret,
                three_yr=three_yr)

        def clean(lst):
            res = []
            for x in lst:
                try:
                    f = float(x)
                    res.append(None if (np.isnan(f) or np.isinf(f)) else round(f, 4))
                except:
                    res.append(None)
            return res

        dates = hist.index.strftime('%Y-%m-%d').tolist()
        result = {
            'ticker':        ticker,
            'displayTicker': tw_display(ticker),
            'name':          get_tw_cn_name(ticker) or info.get('shortName', info.get('longName', ticker)),
            'sector':        info.get('sector', ''),
            'industry':      info.get('industry', ''),
            'country':       info.get('country', 'Taiwan'),
            'description':   (info.get('longBusinessSummary', '') or '')[:300],
            'price':         round(price, 2),
            'change':        round(change, 2),
            'changePct':     round(change_pct, 2),
            'open':          round(last_valid(hist['Open']), 2),
            'high':          round(last_valid(hist['High']), 2),
            'low':           round(last_valid(hist['Low']), 2),
            'prevClose':     round(prev, 2),
            'volume':        safe_int(curr_vol),
            'avgVolume':     safe_int(avg_vol),
            'volRatio':      round(vol_ratio, 2),
            'marketCap':     safe_float(info.get('marketCap', 0)),
            'pe':            round(safe_float(info.get('trailingPE',  0)), 2),
            'forwardPe':     round(safe_float(info.get('forwardPE',   0)), 2),
            'eps':           round(safe_float(info.get('trailingEps', 0)), 2),
            'fwdEps':        fwd_eps,
            'beta':          round(safe_float(info.get('beta',        0)), 2),
            'divYield':      round(safe_float(info.get('dividendYield', 0)), 2),
            'sharesOut':     safe_int(info.get('sharesOutstanding', 0)),
            'week52High':    round(week52h, 2),
            'week52Low':     round(week52l, 2),
            'analystTarget': round(safe_float(info.get('targetMeanPrice', 0)), 2),
            'analystHigh':   round(safe_float(info.get('targetHighPrice',  0)), 2),
            'analystLow':    round(safe_float(info.get('targetLowPrice',   0)), 2),
            'recMean':       round(safe_float(info.get('recommendationMean', 3)), 2),
            'numAnalysts':   safe_int(info.get('numberOfAnalystOpinions', 0)),
            'shortRatio':    short_ratio, 'shortPct':    short_pct,
            'profitMargin':  profit_margin, 'grossMargin': gross_margin,
            'roe':           roe, 'debtEquity': debt_equity,
            'instPct':       inst_pct, 'insiderPct': insider_pct,
            'revGrowth':     rev_growth, 'epsGrowth':  eps_growth,
            'ma5':     round(ma5, 2),  'ma20': round(ma20, 2), 'ma60': round(ma60, 2),
            'macdVal': round(macd_v, 2), 'deaVal': round(dea_v, 2), 'macdHist': round(macd_h, 2),
            'rsi':     round(rsi_v, 2),
            'bbUpper': round(bbu, 2), 'bbMid': round(bbm, 2), 'bbLower': round(bbl, 2),
            'bbWidth': bb_width, 'bbPos': bb_pos,
            'levels': levels, 'conclusions': conclusions, 'catalysts': catalysts,
            'risks': risks, 'strategy': strategy, 'returns': returns,
            'investValue': invest_val, 'quarterly': quarterly,
            'isEtf': is_etf, 'etfData': etf_data,
            'dates': dates,
            'ohlcv': {
                'open':   clean(hist['Open'].tolist()),
                'high':   clean(hist['High'].tolist()),
                'low':    clean(hist['Low'].tolist()),
                'close':  clean(hist['Close'].tolist()),
                'volume': [safe_int(x) for x in hist['Volume'].tolist()],
            },
            'ma':        {'ma5': clean(hist['MA5'].tolist()), 'ma20': clean(hist['MA20'].tolist()), 'ma60': clean(hist['MA60'].tolist())},
            'macd':      {'dif': clean(hist['MACD'].tolist()), 'dea': clean(hist['Signal'].tolist()), 'hist': clean(hist['MACDHist'].tolist())},
            'bollinger': {'upper': clean(hist['BB_upper'].tolist()), 'mid': clean(hist['BB_mid'].tolist()), 'lower': clean(hist['BB_lower'].tolist())},
            'rsiSeries': clean(hist['RSI'].tolist()),
        }
        _cache_set(f'tw_stock:{ticker}', result)
        return jsonify(result)
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'error': str(e)}), 500


def _fetch_gnews(query, max_results=10):
    try:
        q   = urllib.parse.quote(query)
        url = f'https://news.google.com/rss/search?q={q}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant'
        r   = _requests.get(url, timeout=6, headers={'User-Agent': 'Mozilla/5.0'})
        if r.status_code != 200:
            return []
        root  = ET.fromstring(r.content)
        items = root.findall('.//item')
        out   = []
        for item in items[:max_results]:
            title = item.findtext('title', '').strip()
            link  = item.findtext('link', '').strip()
            pub   = item.findtext('pubDate', '')
            src   = item.find('source')
            publisher = src.text.strip() if src is not None else 'Google News'
            if title and link:
                out.append({'title': title, 'publisher': publisher, 'url': link,
                            'summary': '', 'pubTime': pub})
        return out
    except Exception:
        return []


@app.route('/api/tw/news/<ticker>')
def get_tw_news(ticker):
    ticker = tw_normalize(ticker)
    cached = _cache_get(f'tw_news:{ticker}')
    if cached: return jsonify(cached)
    try:
        articles = []
        seen_titles = set()
        try:
            yahoo = _yahoo_news(ticker)
        except Exception as e:
            print(f'[news] {ticker}: {e}')
            yahoo = []                   # Yahoo 抓不到還有 Google 新聞
        for a in yahoo[:12]:
            if a['title'] not in seen_titles:
                seen_titles.add(a['title'])
                articles.append(a)

        # Supplement with Google News if fewer than 6 articles
        if len(articles) < 6:
            code = ticker.replace('.TWO','').replace('.TW','')
            query = f'{code} 台股'
            gn = _fetch_gnews(query, max_results=12)
            for a in gn:
                if a['title'] not in seen_titles:
                    seen_titles.add(a['title'])
                    articles.append(a)
                    if len(articles) >= 15:
                        break

        result = {'ticker': ticker, 'articles': articles}
        _cache_set(f'tw_news:{ticker}', result, ttl=180)
        return jsonify(result)
    except Exception as e:
        return jsonify({'ticker': ticker, 'articles': [], 'error': str(e)})


@app.route('/api/tw/fundamentals/<ticker>')
def get_tw_fundamentals(ticker):
    ticker = tw_normalize(ticker)
    cached = _cache_get(f'tw_fund:{ticker}')
    if cached: return jsonify(cached)
    try:
        stock = yf.Ticker(ticker)
        info  = stock.info

        ocf_val = fcf_val = 0
        try:
            cf = stock.cashflow
            if cf is not None and not cf.empty:
                for lbl in ['Operating Cash Flow', 'Total Cash From Operating Activities']:
                    if lbl in cf.index:
                        ocf_val = safe_float(cf.loc[lbl].iloc[0]); break
                for lbl in ['Free Cash Flow']:
                    if lbl in cf.index:
                        fcf_val = safe_float(cf.loc[lbl].iloc[0]); break
                if fcf_val == 0 and ocf_val != 0:
                    for lbl in ['Capital Expenditure', 'Capital Expenditures']:
                        if lbl in cf.index:
                            fcf_val = ocf_val + safe_float(cf.loc[lbl].iloc[0]); break
        except:
            pass

        top_holders = []
        try:
            ih = stock.institutional_holders
            if ih is not None and not ih.empty:
                cols = [str(c) for c in ih.columns]
                name_col = next((c for c in cols if 'holder' in c.lower() or 'institution' in c.lower()), None)
                pct_col  = next((c for c in cols if 'pct' in c.lower() or '%' in c or 'out' in c.lower()), None)
                val_col  = next((c for c in cols if 'value' in c.lower()), None)
                if name_col:
                    for _, row in ih.head(5).iterrows():
                        holder = str(row[name_col])
                        if holder and holder != 'nan' and not holder[:4].isdigit():
                            pct = safe_float(row[pct_col]) if pct_col else 0
                            val = safe_float(row[val_col]) if val_col else 0
                            pct_disp = round(pct * 100, 2) if pct < 1 else round(pct, 2)
                            top_holders.append({'holder': holder[:35], 'pct': pct_disp,
                                                'value': round(val / 1e9, 2)})
        except:
            pass

        earnings_date = None
        try:
            cal = stock.calendar
            if cal is not None and not cal.empty:
                col = cal.columns[0]
                earnings_date = str(col.date()) if hasattr(col, 'date') else str(col)[:10]
        except:
            pass

        mktcap    = safe_float(info.get('marketCap', 0))
        fcf_yield = round(fcf_val / mktcap * 100, 2) if mktcap and fcf_val else 0
        result = {
            'ticker':       ticker,
            'ocf':          round(ocf_val / 1e8, 2),
            'fcf':          round(fcf_val / 1e8, 2),
            'fcfYield':     fcf_yield,
            'pfcf':         round(mktcap / fcf_val, 1) if fcf_val and fcf_val > 0 else None,
            'debtEquity':   round(safe_float(info.get('debtToEquity',       0)), 1),
            'currentRatio': round(safe_float(info.get('currentRatio',        0)), 2),
            'roe':          round(safe_float(info.get('returnOnEquity',      0)) * 100, 1),
            'roa':          round(safe_float(info.get('returnOnAssets',      0)) * 100, 1),
            'profitMargin': round(safe_float(info.get('profitMargins',       0)) * 100, 1),
            'grossMargin':  round(safe_float(info.get('grossMargins',        0)) * 100, 1),
            'instPct':      round(safe_float(info.get('heldPercentInstitutions', 0)) * 100, 1),
            'insiderPct':   round(safe_float(info.get('heldPercentInsiders', 0)) * 100, 1),
            'shortRatio':   round(safe_float(info.get('shortRatio',          0)), 1),
            'shortPct':     round(safe_float(info.get('shortPercentOfFloat', 0)) * 100, 2),
            'earningsDate': earnings_date,
            'epsEst':       round(safe_float(info.get('forwardEps',          0)), 2),
            'revGrowth':    round(safe_float(info.get('revenueGrowth',       0)) * 100, 1),
            'epsGrowth':    round(safe_float(info.get('earningsGrowth',      0)) * 100, 1),
            'topHolders':   top_holders,
        }
        _cache_set(f'tw_fund:{ticker}', result)
        return jsonify(result)
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/tw/etf/<ticker>')
def get_tw_etf(ticker):
    ticker = tw_normalize(ticker)
    cached = _cache_get(f'tw_etf:{ticker}')
    if cached: return jsonify(cached)
    try:
        stock = yf.Ticker(ticker)
        info  = stock.info

        # ── Dividend history ──
        div_history = []
        div_frequency = '未知'
        div_months = []
        try:
            divs = stock.dividends
            if divs is not None and not divs.empty:
                divs_sorted = divs.sort_index(ascending=False)
                for date, amount in divs_sorted.head(16).items():
                    div_history.append({'date': str(date)[:10], 'amount': round(float(amount), 4)})
                if len(div_history) >= 2:
                    dates = [pd.Timestamp(d['date']) for d in div_history[:10]]
                    gaps  = [(dates[i] - dates[i+1]).days for i in range(len(dates)-1) if i+1 < len(dates)]
                    avg_gap = sum(gaps) / len(gaps) if gaps else 365
                    if   avg_gap < 45:  div_frequency = '月配'
                    elif avg_gap < 100: div_frequency = '季配'
                    elif avg_gap < 200: div_frequency = '半年配'
                    else:               div_frequency = '年配'
                    div_months = sorted(list(set([d.month for d in dates[:8]])))
        except:
            pass

        # ── Top holdings ──
        holdings = []
        try:
            fd = stock.funds_data
            if fd is not None:
                th = fd.top_holdings
                if th is not None and not th.empty:
                    for sym, row in th.iterrows():
                        name = str(row.get('Name', sym))
                        pct  = safe_float(row.get('Holding Percent', 0))
                        if pct > 1: pct /= 100
                        if name and name != 'nan':
                            holdings.append({'symbol': str(sym).replace('.TWO','').replace('.TW','')[:10],
                                             'name': name[:30], 'pct': round(pct * 100, 2)})
        except:
            pass

        # ── NAV & premium/discount ──
        nav          = safe_float(info.get('navPrice', info.get('regularMarketPrice', 0)))
        market_price = safe_float(info.get('currentPrice', info.get('regularMarketPrice', 0)))
        premium_disc = round((market_price / nav - 1) * 100, 3) if nav > 0 else 0

        # ── Next ex-dividend ──
        last_div_date = info.get('lastDividendDate', None)
        ex_div_date   = info.get('exDividendDate',   None)
        for attr in ['last_div_date', 'ex_div_date']:
            val = locals()[attr]
            if val:
                try:
                    locals()[attr] = str(pd.Timestamp(val, unit='s').date())
                except:
                    locals()[attr] = None

        if last_div_date:
            try: last_div_date = str(pd.Timestamp(last_div_date, unit='s').date())
            except: last_div_date = None
        if ex_div_date:
            try: ex_div_date = str(pd.Timestamp(ex_div_date, unit='s').date())
            except: ex_div_date = None

        # ── Annual yield calculation from history ──
        annual_div = 0
        if div_history:
            if div_frequency == '月配':
                annual_div = sum(d['amount'] for d in div_history[:12])
            elif div_frequency == '季配':
                annual_div = sum(d['amount'] for d in div_history[:4])
            elif div_frequency == '半年配':
                annual_div = sum(d['amount'] for d in div_history[:2])
            else:
                annual_div = div_history[0]['amount'] if div_history else 0
        hist_yield = round(annual_div / market_price * 100, 2) if market_price > 0 and annual_div > 0 else 0

        result = {
            'ticker':          ticker,
            'nav':             round(nav, 4),
            'premiumDiscount': premium_disc,
            'lastDividend':    round(safe_float(info.get('lastDividendValue', 0)), 4),
            'lastDividendDate':last_div_date,
            'exDividendDate':  ex_div_date,
            'dividendFrequency': div_frequency,
            'dividendMonths':  div_months,
            'dividendHistory': div_history,
            'histYield':       hist_yield,
            'holdings':        holdings,
            'totalAssets':     round(safe_float(info.get('totalAssets', 0)) / 1e8, 1),
        }
        _cache_set(f'tw_etf:{ticker}', result, ttl=600)
        return jsonify(result)
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/tw/realtime/<ticker>')
def get_tw_realtime(ticker):
    ticker = tw_normalize(ticker)
    cached = _cache_get(f'tw_rt:{ticker}')
    if cached: return jsonify(cached)
    try:
        stock = yf.Ticker(ticker)
        info  = stock.info
        price = safe_float(info.get('currentPrice', info.get('regularMarketPrice', 0)))
        prev  = safe_float(info.get('previousClose', info.get('regularMarketPreviousClose', 0)))
        change = price - prev
        change_pct = change / prev * 100 if prev else 0
        result = {
            'ticker':    ticker,
            'price':     round(price, 2),
            'change':    round(change, 2),
            'changePct': round(change_pct, 2),
            'volume':    safe_int(info.get('regularMarketVolume', 0)),
            'high':      round(safe_float(info.get('dayHigh', info.get('regularMarketDayHigh', 0))), 2),
            'low':       round(safe_float(info.get('dayLow',  info.get('regularMarketDayLow',  0))), 2),
        }
        _cache_set(f'tw_rt:{ticker}', result, ttl=30)
        return jsonify(result)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/tw/signal/<ticker>')
def get_tw_signal(ticker):
    ticker  = tw_normalize(ticker)
    profile = request.args.get('profile', 'steady')
    cached  = _cache_get(f'tw_sig:{ticker}:{profile}')
    if cached: return jsonify(cached)
    try:
        stock = yf.Ticker(ticker)
        info  = stock.info
        price = safe_float(info.get('currentPrice', info.get('regularMarketPrice', 0)))
        name  = info.get('shortName', info.get('longName', ticker))
        result = (_aggressive_signal(stock, ticker, price, name)
                  if profile == 'aggressive'
                  else _steady_signal(stock, ticker, price, name))
        _cache_set(f'tw_sig:{ticker}:{profile}', result, ttl=120)
        return jsonify(result)
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/tw/notify/line', methods=['POST'])
def send_line_notify():
    """頁面上的「發送通知」：由伺服器用這個帳號的通知設定送出（金鑰不經過瀏覽器，也受每月額度限制）。"""
    message = ((request.json or {}).get('message') or '').strip()
    if not message:
        return jsonify({'error': '訊息是空的'}), 400
    user = userdata.current()
    if not notify.ready(user):
        return jsonify({'error': '還沒有設定通知管道，請到「帳號設定 → 通知管道」設定 LINE 或手機通知'}), 400
    ok, err = notify.send(user, message, url='/tw')
    return (jsonify({'ok': True, 'warning': err}), 200) if ok else (jsonify({'error': err}), 400)


@app.route('/api/tw/line/config', methods=['GET', 'POST'])
def line_config():
    """目前帳號的 LINE 金鑰（每個帳號各自一組）。"""
    user = userdata.current()
    if request.method == 'POST':
        data = request.json or {}
        token, uid, secret = data.get('line_token', ''), data.get('line_user_id', ''), data.get('line_secret')
        if not token.strip() and not uid.strip() and secret is None:
            # 清除要明確帶 line_secret=''（帳號頁的「清除」），什麼都沒填就按儲存不算清除
            return jsonify({'error': '請貼上要更新的 token 或 secret'}), 400
        if not token.strip() and (uid.strip() or (secret or '').strip()):
            token = (userdata.get(user, 'line') or {}).get('token', '')    # 沒貼新的 token 就沿用
        err = notify.save_line(user, token, uid, secret)
        return (jsonify({'error': err}), 400) if err else jsonify({'ok': True})
    c = userdata.get(user, 'line') or {}
    # token 只留在伺服器，不回傳給瀏覽器
    return jsonify({'has_token': bool(c.get('token')), 'line_user_id': c.get('user_id', ''),
                    'has_secret': bool(c.get('secret'))})


@app.route('/api/tw/monitor/register', methods=['POST'])
def monitor_register():
    data = request.json or {}
    ticker = tw_normalize(data.get('ticker', '').strip())
    if not ticker:
        return jsonify({'error': 'ticker required'}), 400
    profile      = data.get('profile', 'aggressive')
    now_str = pd.Timestamp.now(tz='Asia/Taipei').strftime('%Y-%m-%d %H:%M')
    user = userdata.current()
    with _monitor_lock:
        cfg = _load_monitor_cfg()
        existing = cfg['tickers'].get(_mon_key(user, ticker), {})
        cfg['tickers'][_mon_key(user, ticker)] = {
            'owner':            user,
            'ticker':           ticker,
            'profile':          profile,
            'last_signal':      existing.get('last_signal'),
            'last_scan':        existing.get('last_scan', ''),
            'last_notify_time': existing.get('last_notify_time', ''),
            'registered_at':    existing.get('registered_at', now_str),
        }
        _save_monitor_cfg(cfg)
    return jsonify({'ok': True, 'ticker': ticker, 'profile': profile})


@app.route('/api/tw/monitor/unregister', methods=['POST'])
def monitor_unregister():
    data = request.json or {}
    ticker = tw_normalize(data.get('ticker', '').strip())
    with _monitor_lock:
        cfg = _load_monitor_cfg()
        cfg['tickers'].pop(_mon_key(userdata.current(), ticker), None)
        _save_monitor_cfg(cfg)
    return jsonify({'ok': True, 'ticker': ticker})


@app.route('/api/tw/monitor/list')
def monitor_list():
    user = userdata.current()
    with _monitor_lock:
        cfg = _load_monitor_cfg()
    hide = ('line_token', 'line_user_id', 'owner')
    return jsonify({e['ticker']: {k: v for k, v in e.items() if k not in hide}
                    for e in cfg.get('tickers', {}).values() if e.get('owner') == user})


@app.route('/api/tw/monitor/scan_now', methods=['POST'])
def monitor_scan_now():
    threading.Thread(target=_run_server_scan, daemon=True).start()
    return jsonify({'ok': True})


# ── Restored Taiwan API endpoints ─────────────────────────────────────

@app.route('/api/tw/quote/<ticker>')
def get_tw_quote(ticker):
    if not _valid_tw_ticker(ticker):
        return jsonify({'error': '無效代碼'}), 400
    ticker = tw_normalize(ticker)
    cached = _cache_get(f'tw_quote:{ticker}')
    if cached: return jsonify(cached)
    try:
        stock = yf.Ticker(ticker)
        info  = stock.info
        if not info.get('regularMarketPrice') and ticker.endswith('.TW'):
            alt   = ticker.replace('.TW', '.TWO')
            info  = yf.Ticker(alt).info
        price      = safe_float(info.get('regularMarketPrice') or info.get('currentPrice') or info.get('previousClose', 0))
        prev_close = safe_float(info.get('regularMarketPreviousClose') or info.get('previousClose', price))
        change     = round(price - prev_close, 2)
        change_pct = round((change / prev_close * 100) if prev_close else 0, 2)
        result = {
            'price':     round(price, 2),
            'change':    change,
            'changePct': change_pct,
            'high':      safe_float(info.get('regularMarketDayHigh',  0)),
            'low':       safe_float(info.get('regularMarketDayLow',   0)),
            'volume':    safe_int(info.get('regularMarketVolume',     0)),
        }
        _cache_set(f'tw_quote:{ticker}', result, ttl=30)
        return jsonify(result)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


def _infer_etf_methodology(name, sectors, holdings):
    n = (name or '').lower()
    if 'top 50' in n or '台灣50' in n:
        return '追蹤「臺灣50指數」，從上市公司中選出市值最大前50家，採市值加權，為台股藍籌股代表性指標。'
    if 'mid-cap' in n or 'midcap' in n or '中型' in n:
        return '追蹤台股中型股指數，補足大型股以外的中市值企業曝險，市值介於大型股與小型股之間。'
    if 'nasdaq' in n:
        return '追蹤 NASDAQ-100 指數，涵蓋美國那斯達克交易所市值最大100家非金融企業，科技比重高達50%以上。'
    if 'sp500' in n or 's&p 500' in n or 'sp 500' in n:
        return '追蹤 S&P 500 指數，涵蓋美國500大市值企業，分散投資於全市場，為全球最具代表性的股市指標。'
    if 'semiconductor' in n or '半導體' in n:
        return '聚焦半導體產業鏈（IC設計、晶圓代工、封測等），隨AI需求與科技週期波動，適合積極型投資人。'
    if 'high dividend' in n or '高息' in n or '高股息' in n or 'dividend' in n:
        return '以高殖利率為主要選股邏輯，篩選配息穩定且殖利率高於市場平均個股，重視現金流的收益型投資人首選。'
    if 'esg' in n:
        return '依 ESG（環境、社會、公司治理）標準篩選，排除高碳排或治理不佳企業，兼顧長期報酬與永續理念。'
    if '正2' in n or 'leveraged' in n or '2x' in n:
        return '正向2倍槓桿ETF，每日追蹤標的指數2倍報酬，適合短線波段，長期持有有複利衰減風險，非長線工具。'
    if '反1' in n or '空' in n or 'inverse' in n or 'bear' in n:
        return '反向1倍ETF，追蹤標的指數的負1倍日報酬，可作空頭避險工具，不適合長期持有。'
    if 'reit' in n or 'real estate' in n:
        return '投資不動產投資信託（REITs），透過持有商業不動產或抵押貸款提供穩定租金收益，配息頻率通常較高。'
    if 'bond' in n or 'government' in n or '公債' in n or '債' in n:
        return '追蹤固定收益（債券）指數，以政府或公司債為主要持倉，低波動、穩定息收，可作投資組合防禦配置。'
    if sectors:
        top_sec = max(sectors, key=sectors.get)
        sec_names = {
            'technology': '科技產業', 'financial_services': '金融業',
            'healthcare': '醫療保健', 'consumer_cyclical': '消費類',
            'industrials': '工業', 'basic_materials': '原物料',
            'communication_services': '通訊服務', 'energy': '能源',
        }
        s = sec_names.get(top_sec, top_sec)
        return f'採指數化被動管理策略，{s}產業權重最高，追蹤特定指數以分散個股集中風險、降低管理費用。'
    return '採指數化被動管理策略，追蹤特定基準指數，以分散投資降低個股集中風險。'


def _gen_etf_entry(price, nav, rsi, ma20, ma60, div_yield, is_lev):
    score = 0
    signals = []
    if nav > 0:
        prem = round((price - nav) / nav * 100, 2)
        if prem < -2:   score += 2; signals.append(('buy',  f'折價 {abs(prem):.1f}%，低於淨值具吸引力'))
        elif prem > 3:  score -= 1; signals.append(('warn', f'溢價 {prem:.1f}%，高於淨值謹慎追價'))
        else:           score += 1; signals.append(('ok',   f'溢/折價 {prem:.1f}%，接近淨值合理'))
    if price > ma20 and ma20 > 0 and ma60 > 0 and ma20 > ma60:
        score += 1; signals.append(('buy',  '站上 MA20/60，中長期趨勢偏多'))
    elif ma60 > 0 and price < ma60:
        score -= 1; signals.append(('warn', '跌破 MA60，中期趨勢偏弱'))
    if rsi > 0:
        if rsi < 35:    score += 2; signals.append(('buy',  f'RSI {rsi:.0f} 超賣，逢低布局機會'))
        elif rsi > 72:  score -= 1; signals.append(('warn', f'RSI {rsi:.0f} 超買，短線謹慎'))
        elif 45 <= rsi <= 65: score += 1; signals.append(('ok', f'RSI {rsi:.0f} 健康動能區間'))
    if div_yield > 4:   score += 1; signals.append(('buy',  f'殖利率 {div_yield:.1f}%，息收具吸引力'))
    elif div_yield > 2: signals.append(('ok',   f'殖利率 {div_yield:.1f}%，一般水準'))
    if is_lev:          signals.append(('warn', '槓桿/反向ETF，僅適合短線波段，不宜長期持有'))
    if score >= 4:   rec, col = '強力建議進場',    '#00d68f'
    elif score >= 2: rec, col = '可分批布局',       '#3d8ef8'
    elif score >= 0: rec, col = '觀望等待時機',     '#f0b429'
    else:            rec, col = '暫不建議，等待回調', '#e84646'
    return {'score': score, 'rec': rec, 'color': col, 'signals': signals}


@app.route('/api/tw/etf_detail/<ticker>')
def get_tw_etf_detail(ticker):
    if not _valid_tw_ticker(ticker):
        return jsonify({'error': '無效的股票代碼格式'}), 400
    ticker = tw_normalize(ticker)
    cached = _cache_get(f'tw_etf_detail:{ticker}')
    if cached: return jsonify(cached)
    try:
        stock = yf.Ticker(ticker)
        info  = stock.info
        div_history = []
        div_freq_label = 'N/A'
        next_div_est   = None
        try:
            divs = stock.dividends
            if not divs.empty:
                divs_sorted = divs.sort_index()
                div_history = [{'date': d.strftime('%Y-%m-%d'), 'amount': round(float(v), 4)}
                               for d, v in divs_sorted.items()]
                if len(div_history) >= 2:
                    from datetime import datetime as _dt, timedelta as _td
                    dates = [_dt.strptime(x['date'], '%Y-%m-%d') for x in div_history]
                    gaps  = [(dates[i+1]-dates[i]).days for i in range(len(dates)-1)]
                    avg   = sum(gaps[-6:]) / min(6, len(gaps))
                    if avg <= 105:   div_freq_label = '季配'
                    elif avg <= 200: div_freq_label = '半年配'
                    else:            div_freq_label = '年配'
                    from datetime import timedelta as _td2
                    nxt = dates[-1] + _td(days=int(avg))
                    next_div_est = nxt.strftime('%Y-%m')
        except Exception:
            pass
        holdings = []
        sectors  = {}
        asset_classes = {}
        try:
            fd = stock.funds_data
            if fd is not None:
                th = fd.top_holdings
                if th is not None and not th.empty:
                    for sym, row in th.iterrows():
                        holdings.append({
                            'symbol': str(sym).replace('.TWO','').replace('.TW',''),
                            'name':   str(row.get('Name', sym))[:25],
                            'pct':    round(float(row.get('Holding Percent', 0)) * 100, 2)
                        })
                sw = fd.sector_weightings
                if sw is not None:
                    for k, v in (sw.items() if isinstance(sw, dict) else sw.to_dict().items()):
                        if float(v) > 0.001:
                            sectors[k] = round(float(v) * 100, 2)
                ac = fd.asset_classes
                if ac is not None:
                    for k, v in (ac.items() if isinstance(ac, dict) else ac.to_dict().items()):
                        if float(v) > 0.001:
                            asset_classes[k] = round(float(v) * 100, 2)
        except Exception:
            pass
        nav   = safe_float(info.get('navPrice', 0))
        price = safe_float(info.get('regularMarketPrice', info.get('previousClose', 0)))
        prem  = round((price - nav) / nav * 100, 2) if nav > 0 else 0
        er    = safe_float(info.get('annualReportExpenseRatio', info.get('totalExpenseRatio', 0)))
        if er > 1: er /= 100
        ta    = safe_float(info.get('totalAssets', 0))
        dy    = round(safe_div_yield_pct(info), 2)
        name  = info.get('longName', info.get('shortName', ticker))
        is_lev = any(x in (name or '').lower() for x in ['正2','leveraged','2x','inverse','反1','bear'])
        inception = info.get('fundInceptionDate', 0)
        from datetime import datetime as _dt
        inception_str = _dt.utcfromtimestamp(inception).strftime('%Y-%m-%d') if inception else ''
        methodology = _infer_etf_methodology(name, sectors, holdings)
        result = {
            'ticker': ticker,
            'nav': nav,
            'premium': prem,
            'totalAssets': round(ta / 1e8, 1),
            'expenseRatio': round(er * 100, 4) if er > 0 else 0,
            'divYield': dy,
            'divFreq': div_freq_label,
            'nextDivEst': next_div_est,
            'divHistory': div_history[-12:],
            'holdings': holdings[:10],
            'sectors': sectors,
            'assetClasses': asset_classes,
            'methodology': methodology,
            'inceptionDate': inception_str,
            'isLeveraged': is_lev,
        }
        _cache_set(f'tw_etf_detail:{ticker}', result, ttl=3600)
        return jsonify(result)
    except Exception as e:
        return jsonify({'error': str(e)})


# ── Broker Chips / 三大法人 ───────────────────────────────────────────

_BROKER_TAGS = {
    '美林': '外資', '摩根大通': '外資', '摩根士丹利': '外資',
    '高盛': '外資', '瑞銀': '外資', '瑞士信貸': '外資', '瑞信': '外資',
    '德意志': '外資', '花旗': '外資', '匯豐': '外資', '麥格理': '外資',
    '野村': '外資', '巴克萊': '外資', '法國巴黎': '外資', '里昂': '外資',
    '元大': '本土大型', '凱基': '本土大型', '富邦': '本土大型',
    '國泰': '本土大型', '永豐金': '本土大型', '玉山': '本土大型',
    '群益': '本土大型', '兆豐': '本土大型', '中信': '本土大型',
}

def _broker_tag(name):
    for kw, tag in _BROKER_TAGS.items():
        if kw in name:
            return tag
    return ''

def _recent_trading_dates(n=7):
    from datetime import date, timedelta
    d = date.today() - timedelta(days=1)
    out = []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.strftime('%Y%m%d'))
        d -= timedelta(days=1)
    return out

def _t86_parse_int(v):
    s = str(v).strip().replace(',', '')
    return int(s) if s and s.lstrip('-').isdigit() else 0

def _fetch_t86_for_stock(stock_no, date_str, hdrs):
    r   = _requests.get('https://www.twse.com.tw/rwd/zh/fund/T86',
                        params={'date': date_str, 'selectType': 'ALLBUT0999', 'response': 'json'},
                        headers=hdrs, timeout=8)
    jd  = r.json()
    if jd.get('stat') != 'OK':
        return None
    for row in (jd.get('data') or []):
        if str(row[0]).strip() == stock_no:
            p = _t86_parse_int
            return {
                'date':    date_str,
                'foreign': p(row[4])  + p(row[7]),
                'trust':   p(row[10]),
                'dealer':  p(row[11]),
                'total':   p(row[18]),
            }
    return None

def _fetch_tpex_3insti(stock_no, date_str, hdrs):
    yr  = int(date_str[:4]) - 1911
    dp  = f'{yr}/{date_str[4:6]}/{date_str[6:8]}'
    r   = _requests.get(
            'https://www.tpex.org.tw/web/stock/3insti/daily_trade/3itrade_hedge.php',
            params={'d': dp, 'stkno': stock_no, 'o': 'json'},
            headers=hdrs, timeout=8)
    jd  = r.json()
    for row in (jd.get('aaData') or []):
        if str(row[0]).strip() == stock_no:
            p = _t86_parse_int
            return {
                'date':    date_str,
                'foreign': p(row[4]),
                'trust':   p(row[7]),
                'dealer':  p(row[10]),
                'total':   p(row[4]) + p(row[7]) + p(row[10]),
            }
    return None


@app.route('/api/tw/broker_chips/<ticker>')
def get_tw_broker_chips(ticker):
    if not _valid_tw_ticker(ticker):
        return jsonify({'hasData': False, 'days': [], 'aggregate': {}}), 400
    raw      = tw_normalize(ticker)
    stock_no = raw.split('.')[0]
    is_otc   = raw.endswith('.TWO')
    cache_key = f'tw_broker:{stock_no}'
    cached = _cache_get(cache_key)
    if cached: return jsonify(cached)
    hdrs = {
        'User-Agent':      'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
        'Accept':          'application/json',
        'X-Requested-With':'XMLHttpRequest',
    }
    dates    = _recent_trading_dates(8)
    day_data = []
    for date_str in dates:
        if len(day_data) >= 5:
            break
        try:
            row = (_fetch_tpex_3insti if is_otc else _fetch_t86_for_stock)(stock_no, date_str, hdrs)
            if row:
                day_data.append(row)
        except Exception:
            pass
    agg_f = sum(d['foreign'] for d in day_data)
    agg_t = sum(d['trust']   for d in day_data)
    agg_d = sum(d['dealer']  for d in day_data)
    agg_total = sum(d['total'] for d in day_data)
    result = {
        'stockNo':  stock_no,
        'hasData':  len(day_data) > 0,
        'days':     day_data,
        'aggregate': {'foreign': agg_f, 'trust': agg_t, 'dealer': agg_d, 'total': agg_total},
    }
    _cache_set(cache_key, result, ttl=3600)
    return jsonify(result)


def _twse_daily(kind, check_date, headers):
    """證交所全市場的每日報表（三大法人 T86、融資融券 MI_MARGN），依日期快取。
    原本每查一檔股票都要重新下載最多 20 天的全市場報表；過去日期的資料不會再變，
    所以整份快取起來讓所有股票共用，只保留用得到的數字。抓取失敗回傳 None（不快取，下次重試）。"""
    from datetime import date
    date_str = check_date.strftime('%Y%m%d')
    key = f'twse:{kind}:{date_str}'
    hit = _cache_get(key)
    if hit is not None:
        return hit
    def num(s):
        try: return int(str(s).replace(',', '').replace(' ', ''))
        except Exception: return 0
    try:
        if kind == 'T86':
            url = f'https://www.twse.com.tw/rwd/zh/fund/T86?date={date_str}&selectType=ALLBUT0999&response=json'
            rows = _requests.get(url, headers=headers, timeout=8).json().get('data', []) or []
            table = {r[0]: {'foreign': num(r[4]), 'trust': num(r[10]), 'dealer': num(r[11]), 'total': num(r[18])} for r in rows if len(r) > 18}
        else:
            url = f'https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?date={date_str}&selectType=ALL&response=json'
            tables = _requests.get(url, headers=headers, timeout=8).json().get('tables', []) or []
            t = next((t for t in tables if len(t.get('fields', [])) > 8), None)
            table = {r[0]: {'marginBuy': num(r[2]), 'marginSell': num(r[3]), 'marginBal': num(r[6]),
                            'shortBuy': num(r[8]), 'shortSell': num(r[9]), 'shortBal': num(r[12])}
                     for r in (t or {}).get('data', []) if len(r) > 12}
    except Exception:
        return None
    # 今天的報表收盤後才公布，只短暫快取；過去日期（含休市日的空資料）快取 12 小時
    _cache_set(key, table, ttl=600 if check_date >= date.today() else 43200)
    return table


@app.route('/api/tw/margin/<ticker>')
def get_tw_margin(ticker):
    if not _valid_tw_ticker(ticker):
        return jsonify({'error': '無效代碼'}), 400
    raw      = tw_normalize(ticker)
    stock_no = raw.split('.')[0]
    cache_key = f'tw_margin:{stock_no}'
    cached = _cache_get(cache_key)
    if cached: return jsonify(cached)
    from datetime import date, timedelta
    headers = {'User-Agent': 'Mozilla/5.0'}
    days_collected = []
    check_date = date.today()
    for _ in range(20):
        if len(days_collected) >= 5:
            break
        day = _twse_daily('MI_MARGN', check_date, headers)
        if day and stock_no in day:
            days_collected.append({'date': check_date.strftime('%m/%d'), **day[stock_no]})
        check_date -= timedelta(days=1)
    days_collected.reverse()
    result = {'stockNo': stock_no, 'days': days_collected}
    _cache_set(cache_key, result, ttl=1800)
    return jsonify(result)


@app.route('/api/tw/institutional/<ticker>')
def get_tw_institutional(ticker):
    """三大法人近5個交易日買賣超（TWSE T86）"""
    if not _valid_tw_ticker(ticker):
        return jsonify({'error': '無效代碼'}), 400
    raw      = tw_normalize(ticker)
    stock_no = raw.split('.')[0]
    is_otc   = raw.endswith('.TWO')
    cache_key = f'tw_inst:{stock_no}'
    cached = _cache_get(cache_key)
    if cached: return jsonify(cached)
    from datetime import date, timedelta
    headers = {'User-Agent': 'Mozilla/5.0'}
    days_collected = []
    check_date = date.today()
    for _ in range(20):
        if len(days_collected) >= 5:
            break
        date_str = check_date.strftime('%Y%m%d')
        try:
            if is_otc:
                row = _fetch_tpex_3insti(stock_no, date_str, headers)
                if row:
                    row['date'] = check_date.strftime('%m/%d')
                    days_collected.append(row)
            else:
                day = _twse_daily('T86', check_date, headers)
                if day and stock_no in day:
                    days_collected.append({'date': check_date.strftime('%m/%d'), **day[stock_no]})
        except Exception:
            pass
        check_date -= timedelta(days=1)
    days_collected.reverse()
    result = {'stockNo': stock_no, 'days': days_collected}
    _cache_set(cache_key, result, ttl=1800)
    return jsonify(result)


@app.route('/api/tw/tick_stats/<ticker>')
def get_tw_tick_stats(ticker):
    if not _valid_tw_ticker(ticker):
        return jsonify({'error': '無效代碼'}), 400
    raw = tw_normalize(ticker)
    cache_key = f'tw_tick:{raw}'
    cached = _cache_get(cache_key)
    if cached: return jsonify(cached)
    try:
        stock = yf.Ticker(raw)
        hist  = stock.history(period='5d', interval='1m')        # 休市日取最後一個交易日
        if hist.empty and raw.endswith('.TW'):
            alt  = raw.replace('.TW', '.TWO')
            hist = yf.Ticker(alt).history(period='5d', interval='1m')
        if hist.empty:
            return jsonify({'error': '暫無分鐘資料'}), 404
        last_date = hist.index.date[-1]
        hist = hist[hist.index.date == last_date]
        times   = hist.index.tz_convert('Asia/Taipei').strftime('%H:%M').tolist()
        volumes = [safe_int(v) for v in hist['Volume'].tolist()]
        closes  = [round(float(c), 2) if not np.isnan(float(c)) else None for c in hist['Close'].tolist()]
        big, mid, small = 0, 0, 0
        big_vol, mid_vol, small_vol = 0, 0, 0
        bars = []
        for t, v, c in zip(times, volumes, closes):
            lots = v // 1000
            cat = 'big' if lots >= 100 else 'mid' if lots >= 10 else 'small'
            if cat == 'big':   big += 1;   big_vol   += v
            elif cat == 'mid': mid += 1;   mid_vol   += v
            else:              small += 1; small_vol += v
            bars.append({'time': t, 'volume': v, 'close': c, 'cat': cat})
        result = {
            'date':  str(last_date),
            'bars':  bars,
            'stats': {
                'big':   {'count': big,   'volume': big_vol},
                'mid':   {'count': mid,   'volume': mid_vol},
                'small': {'count': small, 'volume': small_vol},
            }
        }
        _cache_set(cache_key, result, ttl=60)
        return jsonify(result)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/tw/screener')
def get_tw_screener():
    cache_key = 'tw_screener_simple'
    cached = _cache_get(cache_key)
    if cached: return jsonify(cached)
    SCAN_LIST = [
        '2330.TW','2317.TW','2454.TW','2382.TW','2308.TW','2303.TW',
        '2881.TW','2882.TW','2891.TW','2892.TW','2884.TW',
        '2412.TW','4938.TW','2395.TW','3711.TW','6669.TW','2379.TW',
        '2615.TW','2609.TW','2603.TW','3008.TW','2207.TW','2474.TW',
    ]
    results = []
    for ticker in SCAN_LIST:
        try:
            stock = yf.Ticker(ticker)
            hist  = _hist(stock, period='3mo')
            if hist is None or len(hist) < 30:
                continue
            close  = hist['Close']
            high   = hist['High']
            low    = hist['Low']
            volume = hist['Volume']
            price  = safe_float(close.iloc[-1])
            prev   = safe_float(close.iloc[-2])
            chg_pct = round((price - prev) / prev * 100, 2) if prev else 0
            ma5  = safe_float(close.rolling(5).mean().iloc[-1])
            ma20 = safe_float(close.rolling(20).mean().iloc[-1])
            rsi  = safe_float(calc_rsi(close).iloc[-1])
            k, d_line = calc_kd(high, low, close)
            k_val = safe_float(k.iloc[-1])
            d_val = safe_float(d_line.iloc[-1])
            avg_vol  = safe_float(volume.rolling(10).mean().iloc[-1])
            cur_vol  = safe_float(volume.iloc[-1])
            vol_ratio = round(cur_vol / avg_vol, 1) if avg_vol else 1
            code = ticker.split('.')[0]
            info = stock.info
            name = (get_tw_cn_name(ticker) or info.get('shortName', code))[:8]
            signals = []
            if k_val > d_val and k_val < 80 and rsi < 60:
                signals.append('KD黃金交叉')
            if rsi < 30:
                signals.append('RSI超賣')
            if price > ma5 > ma20:
                signals.append('多頭排列')
            if vol_ratio >= 2.0:
                signals.append('放量')
            if chg_pct >= 5:
                signals.append('強勢漲停')
            results.append({
                'ticker':   code,
                'name':     name,
                'price':    round(price, 2),
                'chgPct':   chg_pct,
                'rsi':      round(rsi, 1),
                'kVal':     round(k_val, 1),
                'dVal':     round(d_val, 1),
                'volRatio': vol_ratio,
                'signals':  signals,
            })
        except Exception:
            continue
    results.sort(key=lambda x: len(x['signals']), reverse=True)
    result = {'stocks': results, 'scanned': len(SCAN_LIST)}
    _cache_set(cache_key, result, ttl=600)
    return jsonify(result)


@app.route('/api/tw/sector_heatmap')
def get_tw_sector_heatmap():
    cache_key = 'tw_sector'
    cached = _cache_get(cache_key)
    if cached: return jsonify(cached)
    SECTORS = [
        {'name':'半導體', 'ticker':'5460.TW'},
        {'name':'台積電', 'ticker':'2330.TW'},
        {'name':'鴻海', 'ticker':'2317.TW'},
        {'name':'聯發科', 'ticker':'2454.TW'},
        {'name':'台達電', 'ticker':'2308.TW'},
        {'name':'中華電', 'ticker':'2412.TW'},
        {'name':'國泰金', 'ticker':'2882.TW'},
        {'name':'富邦金', 'ticker':'2881.TW'},
        {'name':'廣達', 'ticker':'2382.TW'},
        {'name':'台塑', 'ticker':'1301.TW'},
        {'name':'中鋼', 'ticker':'2002.TW'},
        {'name':'長榮', 'ticker':'2603.TW'},
    ]
    stocks = []
    for s in SECTORS:
        try:
            info = yf.Ticker(s['ticker']).info
            price = safe_float(info.get('regularMarketPrice') or info.get('currentPrice', 0))
            prev  = safe_float(info.get('regularMarketPreviousClose') or info.get('previousClose', price))
            chg   = round((price - prev) / prev * 100, 2) if prev else 0
            vol   = safe_int(info.get('regularMarketVolume', 0))
            stocks.append({'name': s['name'], 'ticker': s['ticker'].replace('.TW',''), 'price': round(price,2), 'chgPct': chg, 'volume': vol})
        except Exception:
            continue
    result = {'sectors': stocks}
    _cache_set(cache_key, result, ttl=120)
    return jsonify(result)


@app.route('/api/tw/peers/<ticker>')
def get_tw_peers(ticker):
    if not _valid_tw_ticker(ticker):
        return jsonify({'error': '無效代碼'}), 400
    raw = tw_normalize(ticker)
    cache_key = f'tw_peers:{raw}'
    cached = _cache_get(cache_key)
    if cached: return jsonify(cached)
    TW_CN_NAMES = {
        '2330':'台積電','2454':'聯發科','2303':'聯電','3711':'日月光投控','2379':'瑞昱',
        '6669':'緯穎','2337':'旺宏','2317':'鴻海','2382':'廣達','2357':'華碩',
        '3231':'緯創','2354':'鴻準','2353':'宏碁','2881':'富邦金','2882':'國泰金',
        '2891':'中信金','2892':'第一金','2884':'玉山金','2886':'兆豐金',
        '2603':'長榮','2615':'萬海','2609':'陽明','2610':'華航','5880':'合庫金',
        '2412':'中華電','2308':'台達電','2301':'光寶科',
        '2395':'研華','3008':'大立光','6415':'矽力-KY',
        '2345':'智邦','3034':'聯詠','4966':'譜瑞-KY','2347':'聯強',
        '2352':'佳世達','1301':'台塑','1303':'南亞','1326':'台化',
        '2002':'中鋼','2912':'統一超','2207':'和泰車','2408':'南亞科',
    }
    PEER_GROUPS = {
        '2330': ['2454','2303','3711','2379','6669','2337'],
        '2454': ['2330','2303','3711','6669','2337','2379'],
        '2303': ['2330','2454','3711','2337','2379','6669'],
        '2317': ['2382','2357','3231','2354','2353'],
        '2382': ['2317','2357','3231','2354','2353'],
        '2881': ['2882','2891','2892','2884','2886'],
        '2882': ['2881','2891','2892','2884','2886'],
        '2603': ['2615','2609','2610','5880'],
    }
    stock_no = raw.split('.')[0]
    peers = PEER_GROUPS.get(stock_no, [])
    if not peers:
        return jsonify({'peers': [], 'self': stock_no})
    all_tickers = [raw] + [f'{p}.TW' for p in peers]
    results = []
    for t in all_tickers:
        try:
            hist = _hist(yf.Ticker(t), period='1mo')
            if hist is None or len(hist) < 5:
                continue
            close = hist['Close']
            base  = safe_float(close.iloc[0])
            cur   = safe_float(close.iloc[-1])
            ret20 = round((cur / base - 1) * 100, 2) if base else 0
            ret1  = round((cur / safe_float(close.iloc[-2]) - 1) * 100, 2) if len(close) > 1 else 0
            code  = t.split('.')[0]
            cn_name = get_tw_cn_name(t) or TW_CN_NAMES.get(code)
            if cn_name:
                name = cn_name[:8]
            else:
                info = yf.Ticker(t).info
                name = info.get('shortName', code)[:8]
            results.append({'ticker': code, 'name': name, 'price': round(cur,2), 'ret1d': ret1, 'ret20d': ret20, 'isSelf': t == raw})
        except Exception:
            continue
    results.sort(key=lambda x: x['ret20d'], reverse=True)
    result = {'peers': results, 'self': stock_no}
    _cache_set(cache_key, result, ttl=1800)
    return jsonify(result)


@app.route('/api/sector_heatmap')
def get_sector_heatmap():
    cache_key = 'us_sector'
    cached = _cache_get(cache_key)
    if cached: return jsonify(cached)
    SECTORS = [
        {'name': '科技',       'ticker': 'XLK'},
        {'name': '通訊服務',   'ticker': 'XLC'},
        {'name': '金融',       'ticker': 'XLF'},
        {'name': '醫療',       'ticker': 'XLV'},
        {'name': '工業',       'ticker': 'XLI'},
        {'name': '非必需消費', 'ticker': 'XLY'},
        {'name': '必需消費',   'ticker': 'XLP'},
        {'name': '能源',       'ticker': 'XLE'},
        {'name': '材料',       'ticker': 'XLB'},
        {'name': '房地產',     'ticker': 'XLRE'},
        {'name': '公用事業',   'ticker': 'XLU'},
        {'name': 'AI 晶片',    'ticker': 'NVDA'},
        {'name': '電動車',     'ticker': 'TSLA'},
        {'name': '比特幣',     'ticker': 'MSTR'},
    ]
    stocks = []
    for s in SECTORS:
        try:
            info  = yf.Ticker(s['ticker']).info
            price = safe_float(info.get('regularMarketPrice') or info.get('currentPrice', 0))
            prev  = safe_float(info.get('regularMarketPreviousClose') or info.get('previousClose', price))
            chg   = round((price - prev) / prev * 100, 2) if prev else 0
            mktcap = safe_float(info.get('marketCap', 0))
            stocks.append({'name': s['name'], 'ticker': s['ticker'], 'price': round(price, 2), 'chgPct': chg, 'marketCap': mktcap})
        except Exception:
            continue
    result = {'sectors': stocks}
    _cache_set(cache_key, result, ttl=120)
    return jsonify(result)


@app.route('/api/screener')
def get_screener():
    cache_key = 'us_screener_simple'
    cached = _cache_get(cache_key)
    if cached: return jsonify(cached)
    SCAN_LIST = [
        'NVDA','AAPL','MSFT','AMZN','META','GOOGL','TSLA','AMD','AVGO','QCOM',
        'TSM','INTC','ORCL','CRM','SNOW','PLTR','COIN','MSTR','RKLB','CRCL',
        'JPM','BAC','GS','MS','V','MA','PYPL',
        'LLY','JNJ','UNH','ABBV','PFE',
        'NFLX','DIS','SPOT',
        'XOM','CVX',
    ]
    results = []
    for ticker in SCAN_LIST:
        try:
            stock = yf.Ticker(ticker)
            hist  = _hist(stock, period='3mo')
            if hist is None or len(hist) < 20:
                continue
            close  = hist['Close']
            high   = hist['High']
            low    = hist['Low']
            volume = hist['Volume']
            price  = safe_float(close.iloc[-1])
            prev   = safe_float(close.iloc[-2])
            chg_pct = round((price - prev) / prev * 100, 2) if prev else 0
            ma5  = safe_float(close.rolling(5).mean().iloc[-1])
            ma20 = safe_float(close.rolling(20).mean().iloc[-1])
            rsi  = safe_float(calc_rsi(close).iloc[-1])
            k_s, d_s = calc_kd(high, low, close)
            k_val = safe_float(k_s.iloc[-1])
            d_val = safe_float(d_s.iloc[-1])
            avg_vol   = safe_float(volume.rolling(10).mean().iloc[-1])
            cur_vol   = safe_float(volume.iloc[-1])
            vol_ratio = round(cur_vol / avg_vol, 1) if avg_vol else 1
            macd_s, sig_s, _ = calc_macd(close)
            macd_v = safe_float(macd_s.iloc[-1])
            dea_v  = safe_float(sig_s.iloc[-1])
            info = stock.info
            name = (info.get('shortName') or ticker)[:20]
            signals = []
            if k_val > d_val and k_val < 80 and rsi < 65:
                signals.append('KD黃金交叉')
            if rsi < 35:
                signals.append('RSI超賣')
            if price > ma5 > ma20:
                signals.append('多頭排列')
            if vol_ratio >= 2.0:
                signals.append('放量')
            if macd_v > dea_v and macd_v > 0:
                signals.append('MACD強勢')
            if chg_pct >= 3:
                signals.append('強勢上漲')
            results.append({
                'ticker': ticker, 'name': name,
                'price': round(price, 2), 'chgPct': chg_pct,
                'rsi': round(rsi, 1), 'kVal': round(k_val, 1), 'dVal': round(d_val, 1),
                'volRatio': vol_ratio, 'signals': signals,
            })
        except Exception:
            continue
    results.sort(key=lambda x: len(x['signals']), reverse=True)
    result = {'stocks': results, 'scanned': len(SCAN_LIST)}
    _cache_set(cache_key, result, ttl=600)
    return jsonify(result)


@app.route('/api/peers/<ticker>')
def get_peers(ticker):
    ticker = ticker.upper().strip()
    if not _valid_ticker(ticker):
        return jsonify({'error': '無效代碼'}), 400
    cache_key = f'us_peers:{ticker}'
    cached = _cache_get(cache_key)
    if cached: return jsonify(cached)
    PEER_GROUPS = {
        'NVDA': ['AMD','AVGO','QCOM','TSM','INTC'],
        'AMD':  ['NVDA','INTC','AVGO','QCOM','TSM'],
        'AAPL': ['MSFT','GOOGL','META','AMZN','SONY'],
        'MSFT': ['AAPL','GOOGL','AMZN','CRM','ORCL'],
        'GOOGL':['MSFT','META','AMZN','NFLX','SNAP'],
        'META': ['GOOGL','SNAP','PINS','NFLX','DIS'],
        'AMZN': ['MSFT','GOOGL','BABA','WMT','TGT'],
        'TSLA': ['GM','F','RIVN','NIO','LI'],
        'COIN': ['MSTR','HOOD','MARA','RIOT','CRCL'],
        'JPM':  ['BAC','GS','MS','C','WFC'],
        'BAC':  ['JPM','GS','MS','C','WFC'],
        'LLY':  ['JNJ','UNH','ABBV','PFE','MRK'],
        'NFLX': ['DIS','PARA','WBD','SPOT','ROKU'],
        'AVGO': ['NVDA','AMD','QCOM','TSM','MRVL'],
        'CRM':  ['MSFT','ORCL','SAP','NOW','SNOW'],
        'PLTR': ['AI','BBAI','SOUN','SNOW','CRM'],
        'RKLB': ['SPCE','BA','LMT','RTX','NOC'],
        'CRCL': ['COIN','MSTR','MARA','RIOT','HOOD'],
        'MSTR': ['COIN','CRCL','MARA','RIOT','HOOD'],
        'SNOW': ['CRM','ORCL','NOW','DDOG','MDB'],
        'INTC': ['NVDA','AMD','AVGO','QCOM','TSM'],
        'QCOM': ['NVDA','AMD','AVGO','INTC','TSM'],
        'V':    ['MA','PYPL','SQ','AXP','FIS'],
        'MA':   ['V','PYPL','SQ','AXP','FIS'],
        'UNH':  ['LLY','JNJ','ABBV','PFE','MRK'],
    }
    peers = PEER_GROUPS.get(ticker, [])
    if not peers:
        return jsonify({'peers': [], 'self': ticker})
    all_tickers = [ticker] + peers
    results = []
    for t in all_tickers:
        try:
            hist = _hist(yf.Ticker(t), period='1mo')
            if hist is None or len(hist) < 5:
                continue
            close = hist['Close']
            base  = safe_float(close.iloc[0])
            cur   = safe_float(close.iloc[-1])
            ret20 = round((cur / base - 1) * 100, 2) if base else 0
            ret1  = round((cur / safe_float(close.iloc[-2]) - 1) * 100, 2) if len(close) > 1 else 0
            info  = yf.Ticker(t).info
            name  = (info.get('shortName') or t)[:20]
            mktcap = safe_float(info.get('marketCap', 0))
            results.append({'ticker': t, 'name': name, 'price': round(cur, 2),
                            'ret1d': ret1, 'ret20d': ret20,
                            'marketCap': mktcap, 'isSelf': t == ticker})
        except Exception:
            continue
    results.sort(key=lambda x: x['ret20d'], reverse=True)
    result = {'peers': results, 'self': ticker}
    _cache_set(cache_key, result, ttl=1800)
    return jsonify(result)


US_ETF_INFO = {
    'SPY':   {'name':'S&P 500 ETF','index':'S&P 500','provider':'State Street','category':'大型股指數'},
    'QQQ':   {'name':'納斯達克100 ETF','index':'Nasdaq-100','provider':'Invesco','category':'科技/成長'},
    'IWM':   {'name':'羅素2000 ETF','index':'Russell 2000','provider':'iShares','category':'小型股'},
    'GLD':   {'name':'黃金ETF','index':'Gold Spot','provider':'SPDR','category':'大宗商品'},
    'TLT':   {'name':'20年期美債ETF','index':'ICE 20+Y US Treasury','provider':'iShares','category':'長期國債'},
    'XLK':   {'name':'科技類股ETF','index':'Technology Select Sector','provider':'SPDR','category':'科技'},
    'XLF':   {'name':'金融類股ETF','index':'Financial Select Sector','provider':'SPDR','category':'金融'},
    'ARKK':  {'name':'ARK創新ETF','index':'ARK Innovation','provider':'ARK Invest','category':'主動型/科技'},
    'VTI':   {'name':'全美股市ETF','index':'CRSP US Total Market','provider':'Vanguard','category':'全市場'},
    'IEMG':  {'name':'新興市場ETF','index':'MSCI Emerging Markets','provider':'iShares','category':'新興市場'},
    'SOXS':  {'name':'半導體3倍反向ETF','index':'PHLX Semiconductor','provider':'Direxion','category':'槓桿反向'},
    'SOXL':  {'name':'半導體3倍做多ETF','index':'PHLX Semiconductor','provider':'Direxion','category':'槓桿做多'},
    'TQQQ':  {'name':'納斯達克3倍做多ETF','index':'Nasdaq-100','provider':'ProShares','category':'槓桿做多'},
    'NVDL':  {'name':'NVDA 2倍做多ETF','index':'NVDA x2','provider':'GraniteShares','category':'槓桿做多'},
}

@app.route('/api/etf/<ticker>')
def get_us_etf(ticker):
    ticker = ticker.upper().strip()
    if not _valid_ticker(ticker):
        return jsonify({'error': '無效代碼'}), 400
    cache_key = f'us_etf:{ticker}'
    cached = _cache_get(cache_key)
    if cached: return jsonify(cached)
    try:
        stock = yf.Ticker(ticker)
        info  = stock.info
        quoteType = (info.get('quoteType') or '').upper()
        if quoteType not in ('ETF', 'MUTUALFUND') and ticker not in US_ETF_INFO:
            return jsonify({'isETF': False})
        price = safe_float(info.get('regularMarketPrice') or info.get('navPrice') or info.get('currentPrice', 0))
        prev  = safe_float(info.get('regularMarketPreviousClose') or info.get('previousClose', price))
        aum   = safe_float(info.get('totalAssets', 0))
        nav   = safe_float(info.get('navPrice', price))
        expense_ratio = round(safe_float(info.get('annualReportExpenseRatio') or info.get('totalExpenseRatio', 0)) * 100, 3)
        div_yield = round(safe_div_yield_pct(info), 2)
        week52h = safe_float(info.get('fiftyTwoWeekHigh', 0))
        week52l = safe_float(info.get('fiftyTwoWeekLow', 0))
        ytd_return = round(safe_float(info.get('ytdReturn', 0)) * 100, 2)
        three_yr   = round(safe_float(info.get('threeYearAverageReturn', 0)) * 100, 2)
        five_yr    = round(safe_float(info.get('fiveYearAverageReturn', 0)) * 100, 2)
        beta       = round(safe_float(info.get('beta3Year', info.get('beta', 0))), 2)
        holdings = []
        try:
            fh = stock.funds_data
            if fh and hasattr(fh, 'top_holdings') and fh.top_holdings is not None:
                for i, (sym, row) in enumerate(fh.top_holdings.iterrows()):
                    if i >= 10: break
                    pct = safe_float(row.get('Holding Percent', 0)) * 100
                    holdings.append({'symbol': str(sym), 'name': str(row.get('Description', sym))[:30], 'pct': round(pct, 2)})
        except:
            pass
        divs = []
        try:
            div_hist = stock.dividends
            if div_hist is not None and not div_hist.empty:
                recent = div_hist.iloc[-8:]
                for dt, amt in recent.items():
                    divs.append({'date': str(dt)[:10], 'amount': round(float(amt), 4)})
                divs = list(reversed(divs))
        except:
            pass
        static = US_ETF_INFO.get(ticker, {})
        result = {
            'isETF': True,
            'ticker': ticker,
            'name': static.get('name') or info.get('longName', ticker),
            'index': static.get('index', info.get('category', '')),
            'provider': static.get('provider', info.get('fundFamily', '')),
            'category': static.get('category', ''),
            'price': round(price, 2),
            'nav': round(nav, 2),
            'aum': round(aum / 1e9, 2),
            'expenseRatio': expense_ratio,
            'divYield': div_yield,
            'week52High': round(week52h, 2),
            'week52Low':  round(week52l, 2),
            'ytdReturn': ytd_return,
            'threeYrReturn': three_yr,
            'fiveYrReturn': five_yr,
            'beta': beta,
            'holdings': holdings,
            'dividends': divs,
        }
        _cache_set(cache_key, result, ttl=3600)
        return jsonify(result)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/tw/intraday/<ticker>')
def get_tw_intraday(ticker):
    ticker = tw_normalize(ticker)
    cached = _cache_get(f'tw_intra:{ticker}')
    if cached: return jsonify(cached)
    try:
        stock = yf.Ticker(ticker)
        # 休市日（週末、颱風假、國定假日）period='1d' 會是空的，改抓最近 5 天取最後一個交易日
        hist  = stock.history(period='5d', interval='5m')
        if hist.empty:
            return jsonify({'error': '今日無盤中資料', 'ticker': ticker}), 404
        hist = hist.tz_convert('Asia/Taipei')
        last_day = hist.index.date[-1]
        hist = hist[hist.index.date == last_day]

        def clean(lst):
            res = []
            for x in lst:
                try:
                    f = float(x)
                    res.append(None if (np.isnan(f) or np.isinf(f)) else round(f, 4))
                except:
                    res.append(None)
            return res

        dates  = hist.index.strftime('%H:%M').tolist()
        result = {
            'ticker':  ticker,
            'dates':   dates,
            'day':     last_day.strftime('%Y-%m-%d'),
            'isToday': last_day == pd.Timestamp.now(tz='Asia/Taipei').date(),
            'ohlcv': {
                'open':   clean(hist['Open'].tolist()),
                'high':   clean(hist['High'].tolist()),
                'low':    clean(hist['Low'].tolist()),
                'close':  clean(hist['Close'].tolist()),
                'volume': [safe_int(x) for x in hist['Volume'].tolist()],
            },
        }
        _cache_set(f'tw_intra:{ticker}', result, ttl=60)
        return jsonify(result)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ── Smart Monitor ─────────────────────────────────────────────────────
def _quick_signal(stock, ticker, price, name, profile='steady'):
    """Lightweight daily-bar signal for monitor scanning."""
    try:
        hist = _hist(stock, period='3mo', interval='1d')
        if hist.empty or len(hist) < 15:
            return {'action': 'WAIT', 'actionCn': '資料不足', 'confidence': '-',
                    'reason': '歷史資料不足，無法分析', 'stopLoss': 0}
        close = hist['Close']
        n     = len(close)
        ma20  = safe_float(close.rolling(min(20, n)).mean().iloc[-1])
        ma60  = safe_float(close.rolling(min(60, n)).mean().iloc[-1])
        rsi   = safe_float(calc_rsi(close).iloc[-1])
        macd_s, sig_s, hist_s = calc_macd(close)
        macd_v  = safe_float(macd_s.iloc[-1])
        sig_v   = safe_float(sig_s.iloc[-1])
        hist_v  = safe_float(hist_s.iloc[-1])
        hist_pv = safe_float(hist_s.iloc[-2]) if n > 1 else 0
        avg_vol  = safe_float(hist['Volume'].rolling(min(20, n)).mean().iloc[-1])
        curr_vol = last_valid(hist['Volume'])
        vol_ratio = curr_vol / avg_vol if avg_vol > 0 else 1.0
        stop = round(ma20 * 0.97, 2)

        bull = bear = 0
        if price > ma20: bull += 1
        else:            bear += 1
        if price > ma60: bull += 1
        else:            bear += 1
        if macd_v > sig_v and hist_v > hist_pv:   bull += 1
        elif macd_v < sig_v and hist_v < hist_pv: bear += 1
        if rsi < 40:   bull += 1
        elif rsi > 75: bear += 1
        if vol_ratio > 1.5 and price > ma20: bull += 1

        if bull >= 4:   action, cn, conf = 'BUY',  '強烈買進', '高'
        elif bull >= 3: action, cn, conf = 'BUY',  '建議買進', '中'
        elif bear >= 4: action, cn, conf = 'SELL', '建議賣出', '高'
        elif bear >= 3: action, cn, conf = 'SELL', '考慮賣出', '中'
        elif bull >= 2: action, cn, conf = 'WATCH','接近買點', '低'
        else:           action, cn, conf = 'HOLD', '持續觀望', '-'

        parts = []
        parts.append(f'{"站穩" if price > ma20 else "跌破"} MA20(${ma20:.1f})')
        parts.append(f'RSI {rsi:.0f}')
        parts.append(f'MACD {"金叉" if macd_v > sig_v else "死叉"}')
        if vol_ratio >= 1.5: parts.append(f'量比 {vol_ratio:.1f}x')
        return {'action': action, 'actionCn': cn, 'confidence': conf,
                'reason': ' | '.join(parts), 'stopLoss': stop}
    except Exception as e:
        return {'action': 'WAIT', 'actionCn': '分析失敗', 'confidence': '-',
                'reason': str(e)[:60], 'stopLoss': 0}


@app.route('/api/monitor/scan', methods=['POST'])
def monitor_scan():
    data    = request.json or {}
    tickers = [t.upper().strip() for t in data.get('tickers', []) if str(t).strip()][:10]
    profile = data.get('profile', 'steady')
    if not tickers:
        return jsonify([])

    def fetch_one(ticker):
        cache_key = f'mon:{ticker}:{profile}'
        cached = _cache_get(cache_key)
        if cached:
            return cached
        try:
            stock  = yf.Ticker(ticker)
            info   = stock.info
            price  = safe_float(info.get('currentPrice', info.get('regularMarketPrice', 0)))
            if price == 0:
                h2 = _hist(stock, period='2d')
                if not h2.empty: price = safe_float(h2['Close'].iloc[-1])
            prev    = safe_float(info.get('previousClose', info.get('regularMarketPreviousClose', 0)))
            change  = price - prev
            chg_pct = change / prev * 100 if prev else 0
            name    = (info.get('shortName') or info.get('longName') or ticker)[:25]
            sig     = _quick_signal(stock, ticker, price, name, profile)
            entry   = {
                'ticker':    ticker,
                'name':      name,
                'price':     round(price, 2),
                'change':    round(change, 2),
                'changePct': round(chg_pct, 2),
                **sig,
            }
            _cache_set(cache_key, entry, ttl=90)
            return entry
        except Exception as e:
            return {'ticker': ticker, 'name': ticker, 'price': 0, 'change': 0,
                    'changePct': 0, 'action': 'ERR', 'actionCn': '載入失敗',
                    'confidence': '-', 'reason': str(e)[:60], 'stopLoss': 0}

    with ThreadPoolExecutor(max_workers=5) as ex:
        futures = {ex.submit(fetch_one, t): t for t in tickers}
        results_map = {}
        for f in as_completed(futures):
            results_map[futures[f]] = f.result()

    return jsonify([results_map[t] for t in tickers if t in results_map])


# ═══════════════════════════════════════════════════════════════════
# SCREENER MODULE
# ═══════════════════════════════════════════════════════════════════

STRATEGIES_FILE = os.path.join(os.path.dirname(__file__), 'strategies.json')
_strat_lock = threading.Lock()

def _load_strategies():
    return userdata.get(userdata.current(), 'strategies') or {}


def _save_strategies(s):
    userdata.put(userdata.current(), 'strategies', s)


def _load_strategies_file_unused():
    try:
        if os.path.exists(STRATEGIES_FILE):
            with open(STRATEGIES_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
    except Exception:
        pass
    return {}

def _save_strategies_file_unused(s):
    with open(STRATEGIES_FILE, 'w', encoding='utf-8') as f:
        json.dump(s, f, ensure_ascii=False, indent=2)

# ── KD Stochastic (Taiwan standard: K = prev_K*(1-1/m1) + RSV/m1) ──
def calc_kd(high, low, close, n=9, m1=3, m2=3):
    low_n  = low.rolling(n, min_periods=1).min()
    high_n = high.rolling(n, min_periods=1).max()
    denom  = (high_n - low_n).replace(0, np.nan)
    rsv    = ((close - low_n) / denom * 100).fillna(50).clip(0, 100)
    alpha_k = 1.0 / m1
    alpha_d = 1.0 / m2
    k_list, d_list = [], []
    k = d = 50.0
    for r in rsv:
        k = alpha_k * r + (1 - alpha_k) * k
        d = alpha_d * k + (1 - alpha_d) * d
        k_list.append(k)
        d_list.append(d)
    return (pd.Series(k_list, index=close.index),
            pd.Series(d_list, index=close.index))

# ── Stock universe for screener ──
TW_SCREENER_UNIVERSE = {
    '大型指數ETF':  ['0050','006208','00757','0051'],
    '高股息ETF':    ['0056','00878','00713','00919','00929','00930','00918','00900'],
    '科技主題ETF':  ['00662','00646','00770','00881','00830'],
    '半導體':       ['2330','2303','2344','3034','2379','3711','2454','2408','3481','2302'],
    '電子製造':     ['2317','2382','2356','2308','2327','2357','3008','2301','2388'],
    '金融保險':     ['2886','2884','2881','2882','2892','2885','2887','2891','2880','5876','5871'],
    '傳統產業':     ['1301','1303','1326','2002','1101','1216','2912','2207'],
    '電信網路':     ['2412','4904','3045','6803'],
    '能源石化':     ['6505','1590'],
    '航運物流':     ['2603','2609','2615','2610','2618'],
    'IC設計':       ['3034','2379','6547','3443','3023','2454'],
    '生技醫療':     ['4938','4144','6497','1723','4107'],
}

US_SCREENER_UNIVERSE = {
    '科技巨頭':   ['AAPL','MSFT','GOOGL','META','AMZN','NVDA','TSLA'],
    '半導體':     ['NVDA','AMD','INTC','QCOM','MU','AVGO','TSM','AMAT'],
    '雲端AI':     ['MSFT','AMZN','GOOGL','CRM','SNOW','PLTR','AI'],
    '金融':       ['JPM','BAC','GS','MS','V','MA','BRK-B'],
    '醫療生技':   ['JNJ','UNH','PFE','MRNA','ABBV','BMY'],
    '消費零售':   ['AMZN','WMT','COST','NKE','MCD','SBUX'],
    '能源':       ['XOM','CVX','COP','SLB'],
    'ETF':        ['SPY','QQQ','IWM','GLD','TLT','VTI','VOO'],
}

def _eval_condition(hist, info, cond):
    """Evaluate a single condition. Returns (passed:bool, detail:str)."""
    ctype  = cond.get('type', '')
    params = cond.get('params', {})
    close  = hist['Close']
    high   = hist['High']
    low    = hist['Low']
    vol    = hist['Volume']
    n      = len(close)
    price  = last_valid(close)

    def _ma(period):
        return close.rolling(min(int(period), n), min_periods=1).mean()

    try:
        # ── 均線條件 ──────────────────────────────────────
        if ctype == 'price_above_ma':
            period = int(params.get('period', 20))
            ma = safe_float(_ma(period).iloc[-1])
            return price > ma, f'收盤 {price:.2f} > MA{period} {ma:.2f}'

        elif ctype == 'price_below_ma':
            period = int(params.get('period', 20))
            ma = safe_float(_ma(period).iloc[-1])
            return price < ma, f'收盤 {price:.2f} < MA{period} {ma:.2f}'

        elif ctype == 'price_cross_above_ma':
            period    = int(params.get('period', 60))
            within    = int(params.get('within_days', 5))
            ma_series = _ma(period)
            if n < within + 2:
                return False, '資料不足'
            # 最新收盤站上均線，且 within 天前有在均線下
            curr_above = last_valid(close) > last_valid(ma_series)
            was_below  = (close.iloc[-(within+1):-1].values <
                          ma_series.iloc[-(within+1):-1].values).any()
            return (curr_above and was_below,
                    f'近{within}天突破 MA{period} {safe_float(last_valid(ma_series)):.2f}')

        elif ctype == 'price_cross_below_ma':
            period    = int(params.get('period', 20))
            within    = int(params.get('within_days', 3))
            ma_series = _ma(period)
            if n < within + 2:
                return False, '資料不足'
            curr_below = last_valid(close) < last_valid(ma_series)
            was_above  = (close.iloc[-(within+1):-1].values >
                          ma_series.iloc[-(within+1):-1].values).any()
            return (curr_below and was_above,
                    f'近{within}天跌破 MA{period} {safe_float(last_valid(ma_series)):.2f}')

        elif ctype == 'price_below_ma_for_months':
            period = int(params.get('period', 60))
            months = int(params.get('months', 3))
            days   = months * 21
            ma_series = _ma(period)
            if n < days + 5:
                return False, '歷史資料不足'
            window_close = close.iloc[-days:-1]
            window_ma    = ma_series.iloc[-days:-1]
            below_ratio  = (window_close.values < window_ma.values).mean()
            passed = below_ratio >= 0.70 and last_valid(close) >= last_valid(ma_series) * 0.98
            return passed, f'過去{months}月 {below_ratio*100:.0f}% 時間低於 MA{period}'

        elif ctype == 'ma_trending_up':
            period     = int(params.get('period', 60))
            trend_days = int(params.get('trend_days', 5))
            ma_series  = _ma(period)
            if n < trend_days + 2:
                return False, '資料不足'
            return (safe_float(last_valid(ma_series)) > safe_float(ma_series.iloc[-trend_days]),
                    f'MA{period} {trend_days}天持續上揚')

        # ── KD 指標 ───────────────────────────────────────
        elif ctype == 'kd_k_above':
            kn  = int(params.get('kd_n', 9))
            m1  = int(params.get('kd_m1', 3))
            m2  = int(params.get('kd_m2', 3))
            thr = float(params.get('threshold', 50))
            k, _ = calc_kd(high, low, close, kn, m1, m2)
            kv   = safe_float(k.iloc[-1])
            return kv > thr, f'K({kn},{m1},{m2}) = {kv:.1f} > {thr}'

        elif ctype == 'kd_k_below':
            kn  = int(params.get('kd_n', 9))
            m1  = int(params.get('kd_m1', 3))
            m2  = int(params.get('kd_m2', 3))
            thr = float(params.get('threshold', 20))
            k, _ = calc_kd(high, low, close, kn, m1, m2)
            kv   = safe_float(k.iloc[-1])
            return kv < thr, f'K({kn},{m1},{m2}) = {kv:.1f} < {thr}'

        elif ctype == 'kd_golden_cross':
            kn     = int(params.get('kd_n', 9))
            m1     = int(params.get('kd_m1', 3))
            m2     = int(params.get('kd_m2', 3))
            within = int(params.get('within_days', 3))
            k, d   = calc_kd(high, low, close, kn, m1, m2)
            passed = False
            for i in range(-within, 0):
                if (i-1) >= -n and k.iloc[i] > d.iloc[i] and k.iloc[i-1] <= d.iloc[i-1]:
                    passed = True; break
            kv = safe_float(k.iloc[-1])
            return passed, f'KD({kn}) 近{within}天金叉，K={kv:.1f}'

        elif ctype == 'kd_death_cross':
            kn     = int(params.get('kd_n', 9))
            m1     = int(params.get('kd_m1', 3))
            m2     = int(params.get('kd_m2', 3))
            within = int(params.get('within_days', 3))
            k, d   = calc_kd(high, low, close, kn, m1, m2)
            passed = False
            for i in range(-within, 0):
                if (i-1) >= -n and k.iloc[i] < d.iloc[i] and k.iloc[i-1] >= d.iloc[i-1]:
                    passed = True; break
            return passed, f'KD({kn}) 近{within}天死叉'

        # ── MACD 指標 ─────────────────────────────────────
        elif ctype == 'macd_bullish':
            macd_s, sig_s, _ = calc_macd(close)
            mv, sv = safe_float(macd_s.iloc[-1]), safe_float(sig_s.iloc[-1])
            return mv > sv, f'DIF {mv:.4f} > DEA {sv:.4f}'

        elif ctype == 'macd_golden_cross':
            within = int(params.get('within_days', 3))
            macd_s, sig_s, _ = calc_macd(close)
            passed = False
            for i in range(-within, 0):
                if (i-1) >= -n and macd_s.iloc[i] > sig_s.iloc[i] and macd_s.iloc[i-1] <= sig_s.iloc[i-1]:
                    passed = True; break
            return passed, f'MACD 近{within}天金叉'

        elif ctype == 'macd_death_cross':
            within = int(params.get('within_days', 3))
            macd_s, sig_s, _ = calc_macd(close)
            passed = False
            for i in range(-within, 0):
                if (i-1) >= -n and macd_s.iloc[i] < sig_s.iloc[i] and macd_s.iloc[i-1] >= sig_s.iloc[i-1]:
                    passed = True; break
            return passed, f'MACD 近{within}天死叉'

        # ── RSI ────────────────────────────────────────────
        elif ctype == 'rsi_above':
            period = int(params.get('period', 14))
            thr    = float(params.get('threshold', 50))
            rv     = safe_float(calc_rsi(close, period).iloc[-1])
            return rv > thr, f'RSI({period}) = {rv:.1f} > {thr}'

        elif ctype == 'rsi_below':
            period = int(params.get('period', 14))
            thr    = float(params.get('threshold', 30))
            rv     = safe_float(calc_rsi(close, period).iloc[-1])
            return rv < thr, f'RSI({period}) = {rv:.1f} < {thr}'

        # ── 成交量 ─────────────────────────────────────────
        elif ctype == 'volume_ratio_above':
            avg_days = int(params.get('avg_days', 20))
            ratio    = float(params.get('ratio', 1.5))
            avg_vol  = safe_float(vol.rolling(avg_days, min_periods=1).mean().iloc[-1])
            curr_vol = safe_float(vol.iloc[-1])
            vr = curr_vol / avg_vol if avg_vol > 0 else 0
            return vr >= ratio, f'量比 {vr:.2f}x ≥ {ratio}x'

        elif ctype == 'volume_shrinking':
            avg_days    = int(params.get('avg_days', 20))
            recent_days = int(params.get('recent_days', 5))
            older_vol  = safe_float(vol.iloc[-(avg_days):-recent_days].mean())
            recent_vol = safe_float(vol.iloc[-recent_days:].mean())
            ratio      = recent_vol / older_vol if older_vol > 0 else 1
            return ratio < 0.85, f'量縮比 {ratio:.2f}（< 0.85）'

        # ── 布林通道 ───────────────────────────────────────
        elif ctype == 'price_near_bb_lower':
            pct = float(params.get('pct', 5))
            bb_u, bb_m, bb_l = calc_bollinger(close)
            bbl = safe_float(bb_l.iloc[-1])
            dist = (price - bbl) / bbl * 100 if bbl > 0 else 999
            return dist <= pct, f'距布林下軌 {dist:.1f}% ≤ {pct}%'

        elif ctype == 'price_near_bb_upper':
            pct = float(params.get('pct', 3))
            bb_u, bb_m, bb_l = calc_bollinger(close)
            bbu = safe_float(bb_u.iloc[-1])
            dist = (bbu - price) / bbu * 100 if bbu > 0 else 999
            return dist <= pct, f'距布林上軌 {dist:.1f}% ≤ {pct}%'

        # ── 機構籌碼 ───────────────────────────────────────
        elif ctype == 'inst_pct_above':
            thr      = float(params.get('threshold', 40))
            inst_pct = safe_float(info.get('heldPercentInstitutions', 0)) * 100
            return inst_pct >= thr, f'機構持股 {inst_pct:.1f}% ≥ {thr}%'

        elif ctype == 'price_change_above':
            thr = float(params.get('threshold', 3))
            prev = safe_float(close.dropna().iloc[-2]) if len(close.dropna()) > 1 else price
            chg_pct = (price / prev - 1) * 100 if prev else 0
            return chg_pct >= thr, f'今日漲幅 {chg_pct:.2f}% ≥ {thr}%'

        elif ctype == 'price_from_high_below':
            thr = float(params.get('threshold', 20))
            peak = safe_float(hist['High'].rolling(min(252, n)).max().iloc[-1])
            dist = (peak - price) / peak * 100 if peak > 0 else 0
            return dist <= thr, f'距52週高 {dist:.1f}% ≤ {thr}%'

        elif ctype == 'price_range':
            min_p = float(params.get('min', 0))
            max_p = float(params.get('max', 99999))
            return min_p <= price <= max_p, f'股價 {price:.2f} 在 {min_p}~{max_p}'

    except Exception as e:
        return False, f'計算錯誤: {str(e)[:40]}'

    return False, f'未知條件類型: {ctype}'


def _scan_ticker(ticker, conditions, is_tw, period='1y'):
    """Scan a single ticker and return result dict or None."""
    try:
        stock = yf.Ticker(ticker)
        info  = stock.info
        hist  = _hist(stock, period=period)
        if hist.empty or len(hist) < 20:
            return None
        price = last_valid(hist['Close'])
        if price <= 0:
            return None
        prev      = safe_float(hist['Close'].dropna().iloc[-2]) if len(hist['Close'].dropna()) > 1 else price
        chg_pct   = (price / prev - 1) * 100 if prev else 0
        name      = (info.get('shortName') or info.get('longName') or ticker)[:30]

        cond_results = []
        all_passed   = True
        for cond in conditions:
            passed, detail = _eval_condition(hist, info, cond)
            passed = bool(passed)          # 條件常回傳 numpy.bool_，jsonify 不認得
            cond_results.append({'label': cond.get('label', cond['type']),
                                 'passed': passed, 'detail': detail})
            if not passed:
                all_passed = False

        if not all_passed:
            return None

        n      = len(hist['Close'])
        close  = hist['Close']
        ma5    = safe_float(close.rolling(min(5,  n), min_periods=1).mean().iloc[-1])
        ma10   = safe_float(close.rolling(min(10, n), min_periods=1).mean().iloc[-1])
        ma20   = safe_float(close.rolling(min(20, n), min_periods=1).mean().iloc[-1])
        ma60   = safe_float(close.rolling(min(60, n), min_periods=1).mean().iloc[-1])
        rsi    = safe_float(calc_rsi(close).iloc[-1])
        macd_s, sig_s, _ = calc_macd(close)
        avg_vol   = safe_float(hist['Volume'].rolling(min(20,n), min_periods=1).mean().iloc[-1])
        curr_vol  = last_valid(hist['Volume'])
        vol_ratio = curr_vol / avg_vol if avg_vol > 0 else 1.0
        inst_pct  = round(safe_float(info.get('heldPercentInstitutions', 0)) * 100, 1)
        div_yield = round(safe_float(info.get('dividendYield', 0)), 2)
        display = ticker.replace('.TWO','').replace('.TW','') if is_tw else ticker

        return {
            'ticker':    ticker,
            'display':   display,
            'name':      name,
            'price':     round(price, 2),
            'changePct': round(chg_pct, 2),
            'ma5':  round(ma5,  2), 'ma10': round(ma10, 2),
            'ma20': round(ma20, 2), 'ma60': round(ma60, 2),
            'rsi':       round(rsi, 1),
            'macdBull':  safe_float(macd_s.iloc[-1]) > safe_float(sig_s.iloc[-1]),
            'volRatio':  round(vol_ratio, 2),
            'instPct':   inst_pct,
            'divYield':  round(div_yield, 2),
            'isTw':      is_tw,
            'conditions': cond_results,
        }
    except Exception:
        return None


@app.route('/screener')
@login_required
def screener_page():
    return render_template('screener.html')


@app.route('/api/screener/universe')
def screener_universe():
    return jsonify({'tw': TW_SCREENER_UNIVERSE, 'us': US_SCREENER_UNIVERSE})


@app.route('/api/screener/run', methods=['POST'])
def screener_run():
    data       = request.json or {}
    tickers_in = data.get('tickers', [])
    conditions = data.get('conditions', [])
    is_tw      = data.get('isTw', True)
    period     = data.get('period', '1y')

    if not conditions:
        return jsonify({'error': '請至少設定一個篩選條件'}), 400

    # Normalize tickers
    if is_tw:
        tickers = [tw_normalize(t.strip()) for t in tickers_in if t.strip()]
    else:
        tickers = [t.strip().upper() for t in tickers_in if t.strip()]

    tickers = list(dict.fromkeys(tickers))  # deduplicate, preserve order
    if not tickers:
        return jsonify({'error': '請選擇要掃描的股票'}), 400
    if len(tickers) > 150:
        return jsonify({'error': '最多一次掃描 150 檔'}), 400

    results = []
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(_scan_ticker, t, conditions, is_tw, period): t for t in tickers}
        for f in as_completed(futs):
            r = f.result()
            if r:
                results.append(r)

    results.sort(key=lambda x: x['changePct'], reverse=True)
    return jsonify({'results': results, 'total': len(tickers), 'matched': len(results)})


@app.route('/api/screener/strategies', methods=['GET'])
def screener_strategies_get():
    with _strat_lock:
        return jsonify(_load_strategies())


@app.route('/api/screener/strategies', methods=['POST'])
def screener_strategies_save():
    data = request.json or {}
    name = data.get('name', '').strip()
    if not name:
        return jsonify({'error': 'name required'}), 400
    with _strat_lock:
        s = _load_strategies()
        s[name] = {
            'conditions': data.get('conditions', []),
            'tickers':    data.get('tickers', []),
            'isTw':       data.get('isTw', True),
            'period':     data.get('period', '1y'),
            'exitAlerts': data.get('exitAlerts', []),
            'savedAt':    pd.Timestamp.now(tz='Asia/Taipei').strftime('%Y-%m-%d %H:%M'),
        }
        _save_strategies(s)
    return jsonify({'ok': True})


@app.route('/api/screener/strategies/<name>', methods=['DELETE'])
def screener_strategies_delete(name):
    with _strat_lock:
        s = _load_strategies()
        s.pop(name, None)
        _save_strategies(s)
    return jsonify({'ok': True})


@app.route('/api/screener/add_alert', methods=['POST'])
def screener_add_alert():
    """Add a ticker to monitor with custom exit alert conditions."""
    data   = request.json or {}
    ticker_raw    = data.get('ticker', '').strip()
    exit_conds    = data.get('exitConditions', [])
    is_tw         = data.get('isTw', True)

    if not ticker_raw:
        return jsonify({'error': 'ticker required'}), 400

    ticker = tw_normalize(ticker_raw) if is_tw else ticker_raw.upper()
    now_str = pd.Timestamp.now(tz='Asia/Taipei').strftime('%Y-%m-%d %H:%M')

    user = userdata.current()
    with _monitor_lock:
        cfg = _load_monitor_cfg()
        existing = cfg['tickers'].get(_mon_key(user, ticker), {})
        # Preserve existing keys, add/update exit conditions
        cfg['tickers'][_mon_key(user, ticker)] = {
            'owner':          user,
            'ticker':         ticker,
            'profile':        existing.get('profile', 'steady'),
            'last_signal':    existing.get('last_signal'),
            'last_scan':      existing.get('last_scan', ''),
            'last_notify_time': existing.get('last_notify_time', ''),
            'registered_at':  existing.get('registered_at', now_str),
            'exit_conditions': exit_conds,
            'exit_last_alert': existing.get('exit_last_alert', {}),
        }
        _save_monitor_cfg(cfg)
    return jsonify({'ok': True, 'ticker': ticker})


def _check_exit_alerts(stock, ticker, price, entry):
    """Check exit conditions and return list of triggered alerts."""
    exit_conds = entry.get('exit_conditions', [])
    if not exit_conds:
        return []

    triggered = []
    try:
        hist = _hist(stock, period='3mo')
        if hist.empty or len(hist) < 5:
            return []
        info = stock.info
        for cond in exit_conds:
            passed, detail = _eval_condition(hist, info, cond)
            if passed:
                label = cond.get('label', cond.get('type', ''))
                triggered.append(f'【出場警示】{label}：{detail}')
    except Exception as e:
        print(f'[ExitAlert] {ticker}: {e}')
    return triggered


# Extend server scan to check exit alerts
_orig_run_server_scan = _run_server_scan

def _run_server_scan_with_exit():
    outbox = {}
    try:
        _orig_run_server_scan(outbox)
        _check_all_exit_alerts(outbox)
    finally:
        _flush_outbox(outbox)


def _check_all_exit_alerts(outbox):
    # Check exit alerts
    with _monitor_lock:
        cfg = _load_monitor_cfg()
    now_str = pd.Timestamp.now(tz='Asia/Taipei').strftime('%Y-%m-%d %H:%M')
    users = _load_users()
    for mkey, entry in list(cfg.get('tickers', {}).items()):
        ticker = entry.get('ticker') or mkey.split('|')[-1]
        if entry.get('owner') not in users:
            continue
        if not entry.get('exit_conditions') or not notify.ready(entry['owner']):
            continue
        try:
            stock = yf.Ticker(ticker)
            info  = stock.info
            price = safe_float(info.get('currentPrice', info.get('regularMarketPrice', 0)))
            if price <= 0:
                continue
            alerts = _check_exit_alerts(stock, ticker, price, entry)
            if not alerts:
                continue
            # Cooldown: don't spam same exit alert within 4 hours
            last_alerts = entry.get('exit_last_alert', {})
            for alert_text in alerts:
                key = alert_text[:40]
                last_t = last_alerts.get(key, '')
                cooldown_ok = not last_t or (
                    pd.Timestamp.now(tz='Asia/Taipei') -
                    pd.Timestamp(last_t, tz='Asia/Taipei')).total_seconds() > 14400
                if cooldown_ok:
                    name = info.get('shortName', ticker)
                    msg  = f'【{name}】{alert_text}\n現價: {price}\n時間: {now_str}'
                    outbox.setdefault(entry['owner'], []).append(msg)
                    with _monitor_lock:
                        cfg2 = _load_monitor_cfg()
                        if mkey in cfg2['tickers']:
                            cfg2['tickers'][mkey].setdefault('exit_last_alert', {})[key] = now_str
                            _save_monitor_cfg(cfg2)
        except Exception as e:
            print(f'[ExitAlert scan] {ticker}: {e}')

# Replace the scan function used by the loop
import sys
sys.modules[__name__].__dict__['_run_server_scan'] = _run_server_scan_with_exit


tw_board.init(app, login_required)
picks.init(app, login_required)
commodity.init(app, login_required)
financials.init(app, login_required)
fa_scan.init(app, login_required)
portfolio_risk.init(app, login_required)
etf_tw.init(app, login_required)
tdcc.init(app, login_required)
fear.init(app, login_required)
nsf.init(app, login_required)
txf.init(app, login_required)
quant.init(app, login_required)
us_watch.init(app, login_required)
app.register_blueprint(notify.bp)


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5999, debug=False)
