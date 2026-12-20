"""台指期：逐筆合成分 K、連續月換月調整、圖表 API。"""
import pytest

from conftest import login


@pytest.fixture
def tx(tmp_path, monkeypatch):
    import txf
    monkeypatch.setattr(txf, 'DB', str(tmp_path / 'txf.db'))
    monkeypatch.setattr(txf, 'mis_quote', lambda: None)
    txf._db().close()
    return txf


def test_parse_ticks_builds_minute_bars():
    import txf
    lines = ['成交日期,商品代號,到期月份(週別),成交時間,成交價格,成交數量(B+S),近月價格,遠月價格,開盤集合競價 ',
             '20261218,TX     ,202701     ,084500,100,10,-,-,*',
             '20261218,TX     ,202701     ,084530,105,4,-,-, ',
             '20261218,TX     ,202701     ,084559,98,2,-,-, ',
             '20261218,TX     ,202701     ,134500,99,6,-,-, ',        # 收盤那一刻併入 13:44
             '20261218,TX     ,202612W4   ,090000,50,2,-,-, ',        # 週契約略過
             '20261218,MTX    ,202701     ,090000,50,2,-,-, ',        # 小台略過
             '20261217,TX     ,202701     ,150000,90,2,-,-, ']
    out = txf.parse_ticks('\n'.join(lines).encode('big5'))
    day = out[('day', '202701')]
    assert day['2026-12-18 08:45'] == [100, 105, 98, 98, 8]          # 量除以 2（B+S）
    assert day['2026-12-18 13:44'] == [99, 99, 99, 99, 3]
    assert out[('night', '202701')]['2026-12-17 15:00'][3] == 90
    assert len(out) == 2


def test_continuous_back_adjusts_on_roll(tx):
    rows = [  # date, session, month, o, h, l, c, vol, settle, oi
        ('2026-01-05', 'day', '202601', 100, 110, 95, 105, 1000, None, 0),
        ('2026-01-05', 'day', '202602', 110, 120, 105, 115, 10, None, 0),
        ('2026-01-06', 'day', '202601', 105, 108, 100, 106, 50, None, 0),   # 換月：新契約量較大
        ('2026-01-06', 'day', '202602', 116, 120, 110, 118, 900, None, 0),
        ('2026-01-06', 'night', '202602', 114, 125, 112, 116, 300, None, 0),
    ]
    with tx._db() as con:
        con.executemany('INSERT INTO daily VALUES (?,?,?,?,?,?,?,?,?,?)', rows)
    b = tx.continuous_daily('day')
    assert [x['month'] for x in b] == ['202601', '202602']
    assert b[1]['close'] == 118 and b[0]['close'] == 105 + 12           # 換月當天價差 118 - 106
    assert b[1]['close'] - b[0]['close'] == 1                           # 報酬跟新契約一致
    assert b[0]['on'] is None and b[0]['intra'] == 5
    assert b[1]['on'] == 116 - 115 and b[1]['intra'] == 2                # 隔夜用同一契約（202602）前一天收盤
    a = tx.continuous_daily('all')
    assert a[1]['open'] == 114 and a[1]['high'] == 125 and a[1]['volume'] == 1200
    assert a[1]['on'] == 1 and a[1]['intra'] == 2                        # 全盤的開盤是夜盤，但拆解仍以日盤為準


def test_resample_minutes_keeps_sessions_apart():
    import txf
    rows = [dict(ts=f'2026-12-18 {t}', month='202701', open=1, high=h, low=1, close=c, volume=1, day_session=t >= '08')
            for t, h, c in [('08:45', 2, 1), ('08:49', 5, 3), ('08:50', 4, 2), ('13:44', 1, 1)]]
    rows += [dict(ts=t, month='202701', open=1, high=1, low=1, close=1, volume=1, day_session=False)
             for t in ('2026-12-18 23:59', '2026-12-19 00:00', '2026-12-19 04:59')]
    out = txf._resample_minutes(rows, 5)
    assert [r['ts'][11:] for r in out] == ['08:45', '08:50', '13:40', '23:55', '00:00', '04:55']
    assert out[0]['high'] == 5 and out[0]['close'] == 3 and out[0]['volume'] == 2


def test_chart_api(client, tx):
    with tx._db() as con:
        con.executemany('INSERT INTO daily VALUES (?,?,?,?,?,?,?,?,?,?)',
                        [(f'2026-01-{d:02d}', 'day', '202601', 100 + d, 101 + d, 99 + d, 100 + d, 10, None, 5) for d in range(5, 10)])
    assert client.get('/api/tw/txf/chart').status_code == 401
    login(client, 'amy', 'user12345')
    j = client.get('/api/tw/txf/chart?period=D').get_json()
    assert j['code'] == 'TXF' and len(j['bars']) == 5 and j['bars'][-1]['close'] == 109
    assert client.get('/api/tw/txf/chart?period=W').get_json()['bars'][0]['high'] == 110
    assert client.get('/api/tw/txf/chart?period=X').status_code == 400
    q = client.get('/api/tw/txf/quote').get_json()
    assert q['price'] == 109 and q['chg'] == 1
