"""五因子評等：同產業排名、缺資料處理、RSS 解析與權限。"""
import numpy as np
import pandas as pd
import pytest

from conftest import login

XML = '''<rss xmlns:sa="https://seekingalpha.com/api/1.0"><channel>
<item><title>Good &amp; cheap</title><link>https://seekingalpha.com/article/1-x</link><pubDate>Mon, 21 Dec 2026 14:18:56 -0500</pubDate><sa:author_name>Bob</sa:author_name></item>
<item><title>bad</title><link>javascript:alert(1)</link></item></channel></rss>'''


@pytest.fixture
def q(tmp_path, monkeypatch):
    import picks
    import quant
    monkeypatch.setattr(quant, 'DB_PATH', str(tmp_path / 'q.db'))
    monkeypatch.setattr(picks, 'US_DB_PATH', str(tmp_path / 'us.db'))
    monkeypatch.setattr(quant, 'PACE', 0)
    monkeypatch.setattr(quant.fa_scan, '_cool_until', 0.0)
    quant._cache.update(t=0, v=None)
    quant._rss.clear()
    quant.init_db()
    picks._init_us_db()
    with picks._us_db() as con:
        con.executemany('INSERT INTO us_stocks VALUES(?,?,?,?,?)', [(c, c, 'Tech', '', '') for c in ('AAA', 'BBB', 'CCC')])
    return quant


def _frame(q, n=20):
    cols = [c for _, _, ms in q.FACTORS for c, _, _ in ms]
    df = pd.DataFrame({c: np.arange(n, dtype=float) for c in cols}, index=[f'S{i}' for i in range(n)])
    df['sector'] = ['X'] * (n // 2) + ['Y'] * (n - n // 2)
    return df


def test_score_is_relative_to_sector(q):
    r = q.score(_frame(q))
    assert r['rating'].between(1, 5).all()
    assert r.loc['S9', 'rating'] == r.loc['S19', 'rating']      # 各自產業的第一名，同分
    assert r.loc['S9', 'rating'] > r.loc['S10', 'rating']       # 絕對值較低但在產業內領先


def test_missing_factors(q):
    df = _frame(q)
    df.loc['S9', ['roe', 'op_margin', 'gross_margin', 'fcf_margin']] = np.nan
    df.loc['S8', ['roe', 'op_margin', 'gross_margin', 'fcf_margin', 'rev0', 'rev1', 'breadth']] = np.nan
    r = q.score(df)
    assert 'S9' in r.index and 'S8' not in r.index               # 缺 1 個面向照算，缺 2 個不評


def test_revision_sign_for_losses(q):
    t = pd.DataFrame({'current': [-1.0], '90daysAgo': [-2.0]}, index=['0y'])
    assert q._revision(t, '0y') == 0.5 and q._revision(t, '+1y') is None and q._revision(None, '0y') is None


def test_scan_stops_on_rate_limit_and_resumes(q, monkeypatch):
    calls = []

    def fetch(c):
        calls.append(c)
        if c == 'BBB' and calls.count('BBB') == 1:
            raise q.RateLimited('x')
        return {'fwd_eps': 1.0}
    monkeypatch.setattr(q, 'fetch', fetch)
    q.scan(force=True)
    assert calls == ['AAA', 'BBB'] and q.fa_scan._cool_until > 0
    q.scan(force=True)
    assert calls == ['AAA', 'BBB', 'BBB', 'CCC']


def test_rss_and_permissions(client, q, monkeypatch):
    items = q.parse_rss(XML)
    assert len(items) == 1 and items[0]['title'] == 'Good & cheap' and items[0]['author'] == 'Bob'

    class R:
        content = XML.encode()
        def raise_for_status(self): pass
    monkeypatch.setattr(q.requests, 'get', lambda *a, **k: R())
    login(client, 'amy', 'user12345')
    assert client.get('/quant').status_code == 200
    assert client.get('/api/quant').status_code == 503           # 還沒有資料
    assert client.get('/api/quant/sa/AAA').status_code == 403    # RSS 只給管理員
    client.get('/logout')
    login(client, 'boss', 'admin1234')
    assert client.get('/api/quant/sa/AAA').get_json()['items'][0]['kind'] == 'article'
    assert client.get('/api/quant/sa/a$b').status_code == 400


def test_parse_scores(q):
    assert q.parse_scores('avgo 4.75\nBRK.B: x\nBRK.B 3.1\nMU 9\nhello') == {'AVGO': 4.75, 'BRK-B': 3.1}
    csv = 'Rank,Symbol,Company,Wall Street,Quant Rating\n1,MU,"Micron, Inc.",4.5,4.99\n2,XYZ,X,4.1,-'
    assert q.parse_scores(csv) == {'MU': 4.99}


def test_imported_scores_are_per_user(client, q):
    login(client, 'amy', 'user12345')
    assert client.post('/api/quant/mine', json={'text': 'zzz', 'date': '2026-12-22'}).status_code == 400
    assert client.post('/api/quant/mine', json={'text': 'TSM 4.86', 'date': '2026-12-22'}).get_json()['added'] == 1
    client.get('/logout')
    login(client, 'boss', 'admin1234')
    assert client.get('/api/quant/mine').get_json()['items'] == {}


def test_no_ranking_until_enough_coverage(q):
    with q._db() as con:
        con.execute("INSERT INTO fund(code, updated, roe) VALUES('AAA', '2026-12-22', 0.1)")
    assert q.ranking() is None
