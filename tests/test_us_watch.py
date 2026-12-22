"""美股持股：事件只看已收盤日 K、狀態規則、清單隔離與損益。"""
import numpy as np
import pandas as pd
import pytest

from conftest import login


@pytest.fixture
def w(tmp_path, monkeypatch):
    import fa_scan
    import picks
    import quant
    import us_watch
    monkeypatch.setattr(fa_scan, 'DB_PATH', str(tmp_path / 'fa.db'))
    fa_scan.init_db()
    monkeypatch.setattr(us_watch, 'DB_PATH', str(tmp_path / 'w.db'))
    monkeypatch.setattr(quant, 'DB_PATH', str(tmp_path / 'q.db'))
    monkeypatch.setattr(picks, 'US_DB_PATH', str(tmp_path / 'us.db'))
    quant._cache.update(t=0, v=None)
    quant.init_db(); picks._init_us_db(); us_watch.init_db()
    return us_watch


def bars(close, end='2026-12-21'):
    idx = pd.bdate_range(end=end, periods=len(close), tz='America/New_York')
    c = np.asarray(close, float)
    return pd.DataFrame({'Open': c, 'High': c * 1.01, 'Low': c * .99, 'Close': c}, index=idx)


class FakeTicker:
    data = {}

    def __init__(self, code):
        self.code = code

    def history(self, **kw):
        return self.data.get(self.code, pd.DataFrame())


@pytest.fixture
def fake(w, monkeypatch):
    FakeTicker.data = {'AAA': bars(np.linspace(100, 200, 260)), 'NEW': bars([10.0] * 12)}
    monkeypatch.setattr(w.yf, 'Ticker', FakeTicker)
    monkeypatch.setattr(w, 'fetch_fund', lambda c: {'name': c, 'type': 'EQUITY'} if c in FakeTicker.data else None)
    return FakeTicker


def test_normalize(w):
    assert w.normalize(' btc ') == 'BTC-USD' and w.normalize('brk.b') == 'BRK-B' and w.normalize('<x>') is None


def test_unfinished_bar_is_ignored(w):
    df = bars([1, 2, 3])
    assert len(w.closed_bars(df, 'A', pd.Timestamp('2026-12-21 15:00', tz='America/New_York').tz_convert('UTC'))) == 2
    assert len(w.closed_bars(df, 'A', pd.Timestamp('2026-12-21 16:30', tz='America/New_York').tz_convert('UTC'))) == 3
    assert len(w.closed_bars(df, 'A', pd.Timestamp('2026-12-22 08:00', tz='America/New_York').tz_convert('UTC'))) == 3


def test_verdict(w):
    up = w.technicals(bars(np.linspace(100, 200, 260)), 'A')
    dn = w.technicals(bars(np.linspace(200, 100, 260)), 'A')
    assert w.verdict(up, {})[0] == 'bull' and w.verdict(dn, {})[0] == 'bear'
    assert w.verdict(dn, {'rev1': .1, 'target': 200, 'analysts': 10})[0] == 'neutral'
    assert '超過 100%' in w.verdict(dn, {'rev1': -1.0})[1][3][1]                    # 截斷值不當成精確數字
    assert w.verdict(w.technicals(bars([10.0] * 12), 'A'), {})[0] == 'na'          # 剛上市


def test_events(w):
    rng = np.random.default_rng(1)
    base = 100 + rng.normal(0, .5, 259)
    keys = {k: t for k, t, _ in w.find_events(bars(list(base) + [80]), 'A', {'earnings': '2026-12-24'})}
    assert keys['move'] == 'down' and keys['lo'] == 'down' and 'earn:2026-12-24' in keys


def test_only_new_events_are_reported_once(w, fake):
    rng = np.random.default_rng(1)
    base = list(100 + rng.normal(0, .5, 259))
    fake.data['AAA'] = bars(base + [100], '2026-12-17')
    assert w.refresh(['AAA']) == []                  # 剛加入，不推播
    fake.data['AAA'] = bars(base + [100, 80], '2026-12-18')
    assert w.refresh(['AAA']) and w.refresh(['AAA']) == []


def test_api(client, w, fake):
    login(client, 'amy', 'user12345')
    post = lambda **b: client.post('/api/us/holdings', json=b)
    assert client.get('/us/holdings').status_code == 200
    assert post(action='add', code='ZZZ').status_code == 404
    assert post(action='add', code='aaa').status_code == 200 and post(action='add', code='AAA').status_code == 400
    assert post(action='add', code='NEW').status_code == 200
    assert post(action='edit', code='AAA', shares=-1, cost=1).status_code == 400
    d = post(action='edit', code='AAA', shares=10, cost=100).get_json()
    assert d['total'] == 2000 and d['pnl'] == 1000 and d['rows'][0]['weight'] == 1 and d['rows'][1]['level'] == 'na'
    client.get('/logout'); login(client, 'boss', 'admin1234')
    assert client.get('/api/us/holdings').get_json()['rows'] == []


def test_gates(w):
    r = {'code': 'A', 'type': 'EQUITY', 'price': 100, 'ma50': 95, 'ma200': 80, 'rev1': .05, 'bars': 300, 'rsi': 60, 'atr': 5}
    fa = {'rec': 'buy', 'buy_below': 110, 'conf': 'mid'}
    res = lambda f=fa, s=None, **k: w.gates(dict(r, **k), f, s)
    g = res()
    assert g['result'] == 'buy' and g['stop'] == 90 == g['sell']['sl'] and g['per10k'] == 10
    assert (g['lo'], g['hi']) == (95, 105)                                               # 均線～均線+2ATR，且不高於買進價
    assert res(dict(fa, buy_below=101))['hi'] == 101
    assert res(price=108)['result'] == 'wait' and '105.00' in res(price=108)['next']     # 不追高
    assert res(dict(fa, buy_below=70))['lo'] is None and '目前沒有' in res(dict(fa, buy_below=70))['zone_note']
    below = res(price=85)
    assert below['lo'] == 95 and below['ref'] == 95 and below['stop'] == 90              # 還沒站上，以下限試算
    assert res(days_to_earnings=3, earnings='2026-12-25')['result'] == 'wait'            # 財報前不買
    assert res(ma200=120)['result'] == 'wait' and '200 日均線 120' in res(ma200=120)['next']
    assert res(dict(fa, buy_below=70))['result'] == 'wait' and '70.00' in res(dict(fa, buy_below=70))['next']
    assert res(rev1=-.05)['result'] == 'wait' and res(rev1=-.05, ma200=120)['result'] == 'no'
    assert res(dict(fa, rec='avoid'))['result'] == 'no' and 'stop' not in res(dict(fa, rec='avoid'))
    assert res(None)['result'] == 'wait'                                                 # 算不出合理價不能算過關
    assert res(s={'rec': 'hold'})['result'] == 'wait'                                    # 兩個股別估價矛盾
    assert res(ma200=None, bars=22)['result'] == 'na'
    etf = res(None, type='ETF', rev1=None)
    assert etf['result'] == 'buy' and len(etf['gates']) == 1


def test_scan_ratings_uses_latest(w):
    import fa_scan
    with fa_scan._db() as con:
        for d, rec in (('2026-12-18', 'buy'), ('2026-12-21', 'avoid')):
            con.execute('INSERT INTO snaps(date, market, code, rec, buy_below) VALUES(?,?,?,?,?)', (d, 'us', 'AAA', rec, 9))
    assert w._scan_ratings({'AAA', 'X'})['AAA']['rec'] == 'avoid' and w._scan_ratings(set()) == {}


def test_daily_plan_history_and_push(client, w, fake, monkeypatch):
    fake.data['AAA'] = bars(np.linspace(100, 200, 260), '2026-12-17')
    monkeypatch.setattr(w, 'fetch_fund', lambda c: {'name': c, 'type': 'ETF'})
    login(client, 'amy', 'user12345')
    client.post('/api/us/holdings', json={'action': 'add', 'code': 'AAA'})
    fake.data['AAA'] = bars(np.linspace(100, 201, 261), '2026-12-18')
    w.refresh(['AAA']); w.refresh(['AAA'])
    r = client.get('/api/us/holdings').get_json()['rows'][0]
    assert [p['date'] for p in r['plan']] == ['2026-12-18', '2026-12-17']       # 一天一筆
    assert r['plan'][0]['lo'] == r['buy']['lo'] and r['plan'][0]['lo'] != r['plan'][1]['lo']
    sent = []
    monkeypatch.setattr(w.notify, 'ready', lambda u: True)
    monkeypatch.setattr(w.notify, 'send', lambda u, t, **k: sent.append(t))
    at = lambda h: pd.Timestamp(f'2026-12-19 {h:02d}:00', tz='Asia/Taipei')
    w.send_daily(at(9)); assert sent == []                                       # 沒開推播
    client.post('/api/us/holdings', json={'action': 'notify', 'on': True})
    w.send_daily(at(7)); assert sent == []
    w.send_daily(at(9)); w.send_daily(at(10))
    assert len(sent) == 1 and 'AAA' in sent[0]


def test_crypto_missing_day_is_filled_from_hourly(w, monkeypatch):
    day = pd.date_range('2026-12-10', '2026-12-22', tz='UTC')
    df = pd.DataFrame({k: 100.0 for k in ('Open', 'High', 'Low', 'Close')}, index=day).drop(pd.Timestamp('2026-12-21', tz='UTC'))
    hr = pd.date_range('2026-12-20', '2026-12-22 05:00', freq='h', tz='UTC')
    hourly = pd.DataFrame({k: np.arange(len(hr), dtype=float) for k in ('Open', 'High', 'Low', 'Close')}, index=hr)

    class T:
        def __init__(self, c): pass
        def history(self, **k): return hourly
    monkeypatch.setattr(w.yf, 'Ticker', T)
    out = w._fill_crypto(df, 'BTC-USD')
    assert len(out) == 13 and out.loc['2026-12-21', 'Close'] == 47 and out.loc['2026-12-20', 'Close'] == 100


def test_sync_big_filters(w, monkeypatch):
    q = lambda s, name=None, cap=3e11, ccy='USD': {'symbol': s, 'longName': name or s, 'marketCap': cap, 'financialCurrency': ccy}
    qs = [q('GOOGL', 'Alphabet'), q('GOOG', 'Alphabet'), q('TSM', ccy='TWD'), q('JPM-PC', cap=None), q('BRK-A', 'Berkshire'), q('BRK-B', 'Berkshire')]
    letters = [q('X' + chr(65 + i)) for i in range(20)]
    monkeypatch.setattr(w.yf, 'screen', lambda *a, **k: {'quotes': qs + letters})
    assert w.sync_big()
    assert {'GOOGL', 'BRK-B', 'TSM'} <= set(w._big()) and not {'GOOG', 'JPM-PC', 'BRK-A'} & set(w._big())
    many = [q(chr(65 + i) + chr(65 + j), cap=1e11 + i * 26 + j) for i in range(5) for j in range(26)]
    monkeypatch.setattr(w.yf, 'screen', lambda *a, **k: {'quotes': many})
    assert w.sync_big() and len(w._big()) == 100 and 'EZ' in w._big() and 'AA' not in w._big()      # 只留最大的 100 家
    monkeypatch.setattr(w.yf, 'screen', lambda *a, **k: {'quotes': qs + letters})
    w.sync_big()
    monkeypatch.setattr(w.yf, 'screen', lambda *a, **k: {'quotes': qs})
    assert not w.sync_big() and len(w._big()) == 23                              # 回傳太少時不清掉舊名單


def test_big_picks(client, w, monkeypatch):
    c = {'date': '2026-12-21', 'price': 100, 'ma50': 95, 'ma200': 80, 'atr': 5, 'rsi': 55, 'bars': 300}
    names = {'OK1': {}, 'LOW': {}, 'NEAR': {'price': 94}, 'BAD': {}}
    with w._db() as con:
        con.executemany('INSERT INTO big VALUES(?,?,?)', [(n, 3e11, 1) for n in names])
    for n, ch in names.items():
        w._save('snap', n, {'price': ch.get('price', 100), 'chg': 0, 'rsi': 55, 'vol': .3, 'closed': dict(c, **ch)})
        w._save('fund', n, {'name': n, 'type': 'EQUITY', 'sector': 'Tech', 'rev1': -.1 if n == 'BAD' else .1,
                            'fa': {'rec': 'buy', 'fair': 130, 'buy_below': 110, 'conf': 'low' if n == 'LOW' else 'mid'}})
    ok, near, n, day = w.big_picks()
    assert [r['code'] for r in ok] == ['OK1'] and [r['code'] for r in near] == ['NEAR'] and n == 4 and day == '2026-12-21'
    login(client, 'amy', 'user12345')
    d = client.get('/api/us/big').get_json()
    assert d['rows'][0]['mine'] is False and d['rows'][0]['stop'] == 90


def test_sell_prices(w):
    r = {'code': 'A', 'type': 'EQUITY', 'price': 100, 'ma20': 98, 'ma50': 95, 'ma200': 80, 'rev1': .05, 'bars': 300, 'rsi': 60, 'atr': 5,
         'low20': 60, 'target': 150, 'analysts': 10}
    fa = {'rec': 'buy', 'buy_below': 110, 'fair': 130, 'conf': 'mid'}
    s = lambda f=fa, **k: w.gates(dict(r, **k), f)['sell']
    assert (s()['tp'], s()['sl'], s()['state']) == (130, 90, 'hold')
    assert s(dict(fa, conf='low'))['tp'] == 150                      # 合理價不可信時改用目標價
    assert s(price=135)['state'] == 'take'
    assert s(price=90)['sl'] == 75                                   # 只剩 200 日均線支撐
    assert s(price=70)['state'] == 'hold' and s(price=70)['sl'] == 60 and s(price=55)['state'] == 'cut'
    weak = s(price=70, rev1=-.1)
    assert weak['state'] == 'weak' and weak['tp'] == 80              # 前景差又跌破均線：反彈就減碼
    half = s(price=85, ma50=82, ma20=88, ma200=95, rev1=-.1)
    assert half['state'] == 'weak' and half['tp'] == 88 and half['sl'] == 77
    assert s(None, type='ETF', target=None, price=85, ma50=82, ma200=95)['state'] == 'hold'
    assert s(ma200=None)['state'] == 'na'
    etf = s(None, type='ETF', target=None)
    assert etf['tp'] is None and etf['sl'] == 90


def test_old_plan_table_is_migrated(w, tmp_path, monkeypatch):
    import sqlite3
    monkeypatch.setattr(w, 'DB_PATH', str(tmp_path / 'old.db'))
    with sqlite3.connect(w.DB_PATH) as con:
        con.execute('CREATE TABLE plan(date TEXT, code TEXT, close REAL, lo REAL, hi REAL, result TEXT, PRIMARY KEY(date, code))')
        con.execute("INSERT INTO plan VALUES('d', 'A', 1, 1, 1, 'buy')")
    w.init_db(); w.init_db()
    with w._db() as con:
        assert con.execute('SELECT close, tp, sell FROM plan').fetchall() == [(1, None, None)]
