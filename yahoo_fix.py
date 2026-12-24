"""Yahoo 日線補洞。

美股盤中，Yahoo 常把前一個交易日的日線整根留空（yfinance 會直接拿掉那天），
漲跌會變成跨兩天、均線也少一天。這裡用小時線把空的那天補回來，補不到才拿掉。
"""
import yfinance as yf


def fill_missing(df, code, auto_adjust=True):
    """df 要用 keepna=True 抓，留空的那天才看得出來。最近 5 根以外的空值不補，直接拿掉。"""
    recent = df.tail(5)
    bad = recent.index[recent['Close'].isna()]
    if len(bad):
        h = None
        try:
            h = yf.Ticker(code).history(period='5d', interval='1h', auto_adjust=auto_adjust)
        except Exception as e:
            if 'Too Many Requests' in str(e) or 'Rate limit' in str(e):
                raise
        if h is not None and not h.empty and h.index.tz is not None:
            h = h.dropna(subset=['Close'])
            how = {'Open': 'first', 'High': 'max', 'Low': 'min', 'Close': 'last', 'Volume': 'sum'}
            d = h.groupby(h.index.tz_convert(df.index.tz).normalize()).agg({k: f for k, f in how.items() if k in df and k in h})
            df = df.copy()
            for t in bad.intersection(d.index):
                for k in d.columns:
                    df.loc[t, k] = d.loc[t, k]
            extra = [k for k in ('Dividends', 'Stock Splits') if k in df]
            df[extra] = df[extra].fillna(0)
    return df.dropna(subset=['Close'])


def daily(code, auto_adjust=True, **kw):
    """yf.Ticker(code).history 的日線版本，最近留空的交易日會補上。"""
    df = yf.Ticker(code).history(interval='1d', auto_adjust=auto_adjust, keepna=True, **kw)
    if df is None or df.empty:
        return df
    try:
        return fill_missing(df, code, auto_adjust)
    except Exception as e:                       # 補不到就照舊，只拿掉空的那天
        print(f'[yahoo] fill {code}: {e}')
        return df.dropna(subset=['Close'])
