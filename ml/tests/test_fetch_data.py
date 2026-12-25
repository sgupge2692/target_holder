"""
J-Quants V2 取得処理のテスト（実 API は呼ばない。偽のセッションと偽の待機関数を使う）
"""
import os
import sys
from datetime import date

import pytest
from sqlalchemy import create_engine, text

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from pipeline import fetch_data as fd


# ── 偽の HTTP ────────────────────────────────────────────────────────────

class FakeResponse:
    def __init__(self, status=200, body=None, text_body=""):
        self.status_code = status
        self._body = body or {}
        self.text = text_body

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 500:
            raise fd.requests.HTTPError(f"HTTP {self.status_code}")


class FakeSession:
    """呼ばれた URL・パラメータを記録し、用意した応答を順に返す。キーが尽きたら 200 で空の data を返す"""

    def __init__(self, responses=None):
        self.headers = {}
        self.calls = []
        self.responses = list(responses or [])

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        if self.responses:
            r = self.responses.pop(0)
            if callable(r):
                return r(url, params)
            return r
        return FakeResponse(200, {"data": []})


def make_client(responses=None):
    sess = FakeSession(responses)
    waits = []
    client = fd.JQuantsClient("test-key", interval=0, sleep=waits.append, session=sess)
    return client, sess, waits


def sample_bar(code="72030", day="2026-11-10", **overrides):
    item = {
        "Date": day, "Code": code,
        "O": 100.0, "H": 110.0, "L": 99.0, "C": 105.0, "UL": "0", "LL": "0",
        "Vo": 12345.0, "Va": 1.0e9,
        "AdjFactor": 1.0, "AdjO": 100.0, "AdjH": 110.0, "AdjL": 99.0, "AdjC": 105.0, "AdjVo": 12345.0,
    }
    item.update(overrides)
    return item


# ── DB（SQLite で本番と同じ列名を使う）─────────────────────────────────────

@pytest.fixture
def engine():
    e = create_engine("sqlite://")
    with e.begin() as c:
        c.execute(text("""
            CREATE TABLE daily_quotes (
                "Code" TEXT NOT NULL, "Date" TEXT NOT NULL,
                "Open" REAL, "High" REAL, "Low" REAL, "Close" REAL, "Volume" INTEGER,
                "AdjustmentFactor" REAL, "AdjustmentOpen" REAL, "AdjustmentHigh" REAL,
                "AdjustmentLow" REAL, "AdjustmentClose" REAL, "AdjustmentVolume" INTEGER,
                PRIMARY KEY ("Code", "Date"))
        """))
        c.execute(text("""
            CREATE TABLE listed_stocks (
                code TEXT PRIMARY KEY, company_name TEXT, market_code TEXT, sector_code TEXT, updated_at TEXT)
        """))
    return e


def count_rows(engine, table="daily_quotes"):
    with engine.connect() as c:
        return c.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar()


# ── 変換 ─────────────────────────────────────────────────────────────────

def test_to_quote_row_maps_v2_columns_to_db_columns():
    row = fd.to_quote_row(sample_bar())
    assert row["Code"] == "72030" and row["Date"] == "2026-11-10"
    assert row["Open"] == 100.0 and row["High"] == 110.0 and row["Low"] == 99.0 and row["Close"] == 105.0
    assert row["Volume"] == 12345 and isinstance(row["Volume"], int)
    assert row["AdjustmentFactor"] == 1.0
    assert row["AdjustmentOpen"] == 100.0 and row["AdjustmentClose"] == 105.0
    assert row["AdjustmentVolume"] == 12345
    assert set(row) == {"Code", "Date", *fd.COLUMN_MAP.values()}


def test_premium_only_fields_are_absent_and_become_none():
    # Premium 以外では MO/MAdjO などのキーが返らない。エラーにせず None にする
    row = fd.to_quote_row({"Date": "2026-11-10", "Code": "72030", "O": None, "Vo": None})
    assert row["Open"] is None and row["Volume"] is None and row["AdjustmentClose"] is None


def test_to_listed_row_maps_master_fields():
    row = fd.to_listed_row({"Date": "2026-11-10", "Code": "72030", "CoName": "トヨタ自動車",
                            "Mkt": "0111", "S33": "3700"})
    assert row == {"code": "72030", "company_name": "トヨタ自動車", "market_code": "0111", "sector_code": "3700"}


def test_business_days_excludes_only_non_business_days():
    cal = [
        {"Date": "2026-11-09", "HolDiv": "1"},
        {"Date": "2026-11-10", "HolDiv": "0"},   # 非営業日（土）
        {"Date": "2026-11-11", "HolDiv": "2"},   # 半日立会も営業日として残す
        {"Date": "2026-11-12", "HolDiv": "1"},
        {"Date": "2026-11-13", "HolDiv": "1"},   # end より後は含めない
    ]
    assert fd.business_days(cal, date(2026, 11, 12)) == ["2026-11-09", "2026-11-11", "2026-11-12"]


def test_calendar_window_is_wide_enough_for_requested_business_days():
    start, end = fd.calendar_window(date(2026, 11, 12), 500)
    calendar_days = (end - start).days
    assert calendar_days >= int(500 * 7 / 5)       # 週末を含めても 500 営業日は入る
    assert end == date(2026, 11, 12)


def test_ymd_formats_for_api():
    assert fd.ymd("2026-11-10") == "20261110"
    assert fd.ymd(date(2026, 11, 10)) == "20261110"


# ── 認証 ─────────────────────────────────────────────────────────────────

def test_client_sends_only_x_api_key_header():
    client, sess, _ = make_client()
    assert sess.headers == {"x-api-key": "test-key"}
    assert "Authorization" not in sess.headers


def test_get_api_key_requires_value(monkeypatch):
    monkeypatch.delenv("JQUANTS_API_KEY", raising=False)
    with pytest.raises(ValueError, match="JQUANTS_API_KEY"):
        fd.get_api_key()


def test_get_api_key_strips_whitespace(monkeypatch):
    monkeypatch.setenv("JQUANTS_API_KEY", "  abc123\n")
    assert fd.get_api_key() == "abc123"


# ── ページング ───────────────────────────────────────────────────────────

def test_pagination_collects_every_page_in_order():
    pages = [
        FakeResponse(200, {"data": [sample_bar("1001")], "pagination_key": "k1"}),
        FakeResponse(200, {"data": [sample_bar("1002")], "pagination_key": "k2"}),
        FakeResponse(200, {"data": [sample_bar("1003")]}),
    ]
    client, sess, _ = make_client(pages)
    items = client.get_all("/v2/equities/bars/daily", {"date": "20261110"})
    assert [i["Code"] for i in items] == ["1001", "1002", "1003"]
    assert "pagination_key" not in sess.calls[0][1]
    assert sess.calls[1][1]["pagination_key"] == "k1"
    assert sess.calls[2][1]["pagination_key"] == "k2"


# ── レート制限 ───────────────────────────────────────────────────────────

def test_429_then_success_retries_with_expected_waits():
    client, _, waits = make_client([FakeResponse(429), FakeResponse(200, {"data": [sample_bar()]})])
    body = client.get_json("/v2/equities/bars/daily", {"date": "20261110"})
    assert body["data"][0]["Code"] == "72030"
    assert waits == [60]


def test_429_gives_up_after_three_retries():
    client, sess, waits = make_client([FakeResponse(429)] * 4)
    with pytest.raises(fd.RateLimited):
        client.get_json("/v2/equities/bars/daily", {"date": "20261110"})
    assert len(sess.calls) == 4                       # 最初の 1 回 + リトライ 3 回
    assert waits == [60, 120, 240]


def test_4xx_is_rejected_without_retry():
    client, sess, waits = make_client([FakeResponse(400, text_body='{"message":"out of range"}')])
    with pytest.raises(fd.Rejected) as e:
        client.get_json("/v2/equities/bars/daily", {"date": "20200101"})
    assert e.value.status == 400
    assert len(sess.calls) == 1 and waits == []


def test_interval_is_applied_between_requests():
    sess = FakeSession([FakeResponse(200, {"data": []}), FakeResponse(200, {"data": []})])
    waits = []
    client = fd.JQuantsClient("k", interval=12, sleep=waits.append, session=sess)
    client.get_json("/a")
    client.get_json("/b")
    assert waits == [12]                              # 最初の 1 回は待たない


# ── 冪等な保存 ───────────────────────────────────────────────────────────

def test_fetch_one_date_is_idempotent(engine):
    client, _, _ = make_client([
        FakeResponse(200, {"data": [sample_bar("1001"), sample_bar("1002")]}),
        FakeResponse(200, {"data": [sample_bar("1001"), sample_bar("1002")]}),
    ])
    assert fd.fetch_one_date(engine, client, "2026-11-10") == 2
    assert fd.fetch_one_date(engine, client, "2026-11-10") == 2
    assert count_rows(engine) == 2                    # 2 回流しても増えない


def test_fetch_one_date_replaces_changed_values(engine):
    client, _, _ = make_client([
        FakeResponse(200, {"data": [sample_bar("1001", C=105.0)]}),
        FakeResponse(200, {"data": [sample_bar("1001", C=999.0)]}),
    ])
    fd.fetch_one_date(engine, client, "2026-11-10")
    fd.fetch_one_date(engine, client, "2026-11-10")
    with engine.connect() as c:
        close = c.execute(text('SELECT "Close" FROM daily_quotes WHERE "Code"=\'1001\'')).scalar()
    assert close == 999.0


def test_empty_response_keeps_existing_rows(engine):
    client, _, _ = make_client([
        FakeResponse(200, {"data": [sample_bar("1001")]}),
        FakeResponse(200, {"data": []}),
    ])
    fd.fetch_one_date(engine, client, "2026-11-10")
    assert fd.fetch_one_date(engine, client, "2026-11-10") == 0
    assert count_rows(engine) == 1


def test_existing_dates_reports_stored_days(engine):
    client, _, _ = make_client([FakeResponse(200, {"data": [sample_bar("1001", day="2026-11-09")]}),
                                FakeResponse(200, {"data": [sample_bar("1001", day="2026-11-10")]})])
    fd.fetch_one_date(engine, client, "2026-11-09")
    fd.fetch_one_date(engine, client, "2026-11-10")
    assert fd.existing_dates(engine, "2026-11-09", "2026-11-09") == {"2026-11-09"}
    assert fd.existing_dates(engine, "2026-11-01", "2026-11-30") == {"2026-11-09", "2026-11-10"}


def test_master_upsert_is_idempotent(engine):
    first = [{"Code": "72030", "CoName": "トヨタ自動車", "Mkt": "0111", "S33": "3700"}]
    second = [{"Code": "72030", "CoName": "トヨタ自動車（改称）", "Mkt": "0111", "S33": "3700"}]
    client, _, _ = make_client([FakeResponse(200, {"data": first}), FakeResponse(200, {"data": second})])
    fd.fetch_master(engine, client)
    fd.fetch_master(engine, client)
    assert count_rows(engine, "listed_stocks") == 1
    with engine.connect() as c:
        assert c.execute(text("SELECT company_name FROM listed_stocks")).scalar() == "トヨタ自動車（改称）"


# ── 実行の打ち切り・記録 ─────────────────────────────────────────────────

def test_run_fetch_stops_after_consecutive_rejects(engine):
    targets = [f"2026-11-{d:02d}" for d in range(12, 0, -1)]   # 新しい順に 12 日分
    client, _, _ = make_client([FakeResponse(400, text_body="out of range")] * 20)
    stats = fd.run_fetch(engine, client, targets)
    assert len(stats["rejected"]) == fd.MAX_CONSECUTIVE_REJECTS
    assert stats["not_run"] == targets[fd.MAX_CONSECUTIVE_REJECTS:]
    assert stats["ok"] == 0 and count_rows(engine) == 0


def test_run_fetch_records_empty_and_continues(engine):
    targets = ["2026-11-11", "2026-11-10"]
    client, _, _ = make_client([
        FakeResponse(200, {"data": []}),                    # 11 日: 公開前・データなし
        FakeResponse(200, {"data": [sample_bar("1001", day="2026-11-10")]}),
    ])
    stats = fd.run_fetch(engine, client, targets)
    assert stats["empty"] == ["2026-11-11"]
    assert stats["ok"] == 1 and stats["rows"] == 1


def test_run_fetch_skips_rate_limited_day_and_keeps_going(engine):
    targets = ["2026-11-11", "2026-11-10"]
    client, _, _ = make_client([
        FakeResponse(429), FakeResponse(429), FakeResponse(429), FakeResponse(429),  # 11 日は諦める
        FakeResponse(200, {"data": [sample_bar("1001", day="2026-11-10")]}),
    ])
    stats = fd.run_fetch(engine, client, targets)
    assert stats["rate_limited"] == ["2026-11-11"]
    assert stats["ok"] == 1
