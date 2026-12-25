"""
J-Quants API V2 から銘柄マスタ・取引カレンダー・日足を取得して DB に保存する。

使い方:
  python pipeline/fetch_data.py                 # 日次: 範囲内の未取得の日と直近 5 営業日を取得
  python pipeline/fetch_data.py --full          # 週次・初回: 範囲内の全営業日を取り直す
  python pipeline/fetch_data.py --days 250      # 範囲を営業日数で指定（既定 500 営業日）
  python pipeline/fetch_data.py --test          # 取得可能な最新営業日を 1 日だけ取得して表示（DB には書かない）

認証:
  環境変数 JQUANTS_API_KEY（x-api-key ヘッダー）。V1 のメール/パスワード・リフレッシュトークン認証は廃止済み。

取得可能範囲:
  プランごとに違う。Free は「12 週前〜2 年 12 週前」のみ取得できるため、末端を
  JQUANTS_LAG_DAYS（既定 84 = 12 週）で決める。有料プランは 0 にする。

レート制限:
  Free は 5 回/分。1 リクエストごとに JQUANTS_REQUEST_INTERVAL 秒（既定 12）空ける。
  429 のときは 60 / 120 / 240 秒待って最大 3 回リトライし、それでもダメな日はスキップする。

冪等性:
  日ごとに「同じ日の行を DELETE → INSERT」する（1 トランザクション）。途中で止まっても再実行すれば続きから直る。
  応答が空の日（非営業日・公開前）は既存の行を消さない。

出典（確認日 2026-12-25）:
  V1→V2 の変更点 https://jpx-jquants.com/spec/migration-v1-v2
  株価四本値 https://jpx-jquants.com/en/spec/eq-bars-daily.md
  上場銘柄一覧 https://jpx-jquants.com/spec/eq-master
  取引カレンダー https://jpx-jquants.com/spec/mkt-cal
  レートリミット https://jpx-jquants.com/spec/rate-limits
  プラン別データ期間 https://jpx-jquants.com/ja/spec/data-spec
"""
import argparse
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone

import requests
from dotenv import load_dotenv
from sqlalchemy import create_engine, text

load_dotenv()

BASE_URL = "https://api.jquants.com"
JST = timezone(timedelta(hours=9))

DEFAULT_DAYS = 500            # 営業日数（約 2 年）
DEFAULT_REFRESH_DAYS = 5      # 日次で毎回取り直す直近の営業日数（訂正・公開遅れ対策）
DEFAULT_LAG_DAYS = 84         # Free プランの末端（12 週間前）
DEFAULT_INTERVAL_SEC = 12.0   # Free: 5 回/分
MAX_CONSECUTIVE_REJECTS = 5   # 4xx（範囲外など）が連続したら打ち切る
RETRY_WAITS = (60, 120, 240)  # 429 のときの待機秒数（最大 3 回リトライ）

HOLIDAY_NONBUSINESS = "0"     # 休日区分 0 = 非営業日（1 = 営業日、2 = 半日立会。どちらも取引あり）

# V2 レスポンス → daily_quotes の列（Premium 以外のプランでは一部キーが返らないため None になる）
COLUMN_MAP = {
    "O": "Open", "H": "High", "L": "Low", "C": "Close", "Vo": "Volume",
    "AdjFactor": "AdjustmentFactor",
    "AdjO": "AdjustmentOpen", "AdjH": "AdjustmentHigh", "AdjL": "AdjustmentLow", "AdjC": "AdjustmentClose",
    "AdjVo": "AdjustmentVolume",
}
INT_COLUMNS = {"Volume", "AdjustmentVolume"}

INSERT_QUOTES_SQL = text("""
    INSERT INTO daily_quotes
        ("Code", "Date", "Open", "High", "Low", "Close", "Volume",
         "AdjustmentFactor", "AdjustmentOpen", "AdjustmentHigh", "AdjustmentLow", "AdjustmentClose", "AdjustmentVolume")
    VALUES
        (:Code, :Date, :Open, :High, :Low, :Close, :Volume,
         :AdjustmentFactor, :AdjustmentOpen, :AdjustmentHigh, :AdjustmentLow, :AdjustmentClose, :AdjustmentVolume)
""")

UPSERT_LISTED_SQL = text("""
    INSERT INTO listed_stocks (code, company_name, market_code, sector_code, updated_at)
    VALUES (:code, :company_name, :market_code, :sector_code, CURRENT_TIMESTAMP)
    ON CONFLICT (code) DO UPDATE SET
        company_name = excluded.company_name,
        market_code = excluded.market_code,
        sector_code = excluded.sector_code,
        updated_at = excluded.updated_at
""")


class RateLimited(Exception):
    """429 が続き、リトライを使い切った"""


class Rejected(Exception):
    """429 以外の 4xx（範囲外の日付・不正な指定など）"""

    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body}")
        self.status = status


# ── 設定 ─────────────────────────────────────────────────────────────────

def get_api_key() -> str:
    key = os.getenv("JQUANTS_API_KEY", "").strip()
    if not key:
        raise ValueError(
            "JQUANTS_API_KEY が設定されていません。\n"
            ".env に JQUANTS_API_KEY を設定してください（J-Quants ダッシュボードの「設定 » APIキー」で発行）。"
        )
    return key


def database_url() -> str:
    url = os.getenv("DATABASE_URL", "").replace("postgresql+asyncpg://", "postgresql://")
    if not url:
        raise ValueError("DATABASE_URL が設定されていません。")
    return url


def today_jst() -> date:
    return datetime.now(JST).date()


# ── API クライアント ─────────────────────────────────────────────────────

class JQuantsClient:
    def __init__(self, api_key: str, *, interval: float = DEFAULT_INTERVAL_SEC,
                 sleep=time.sleep, session=None, base_url: str = BASE_URL):
        self.session = session or requests.Session()
        # V2 は x-api-key のみ。Authorization ヘッダーと同時に送らないこと
        self.session.headers.update({"x-api-key": api_key})
        self.interval = interval
        self.sleep = sleep
        self.base_url = base_url
        self._sent = 0

    def get_json(self, path: str, params: dict | None = None) -> dict:
        attempts = 0
        while True:
            if self.interval > 0 and self._sent > 0:
                self.sleep(self.interval)
            resp = self.session.get(self.base_url + path, params=params, timeout=30)
            self._sent += 1
            if resp.status_code == 429:
                if attempts >= len(RETRY_WAITS):
                    raise RateLimited(path)
                wait = RETRY_WAITS[attempts]
                attempts += 1
                print(f"    429 レート制限。{wait} 秒待って再試行（{attempts}/{len(RETRY_WAITS)}）", flush=True)
                self.sleep(wait)
                continue
            if 400 <= resp.status_code < 500:
                raise Rejected(resp.status_code, resp.text[:200])
            resp.raise_for_status()
            return resp.json()

    def get_all(self, path: str, params: dict) -> list[dict]:
        """pagination_key が無くなるまで全ページ取得し、data 配列を連結して返す"""
        items: list[dict] = []
        key = None
        while True:
            p = dict(params)
            if key:
                p["pagination_key"] = key
            body = self.get_json(path, p)
            items.extend(body.get("data") or [])
            key = body.get("pagination_key")
            if not key:
                return items


# ── 変換 ─────────────────────────────────────────────────────────────────

def to_quote_row(item: dict) -> dict:
    row = {"Code": str(item["Code"]), "Date": str(item["Date"])[:10]}
    for src, dst in COLUMN_MAP.items():
        val = item.get(src)
        if val is None:
            row[dst] = None
        elif dst in INT_COLUMNS:
            row[dst] = int(round(float(val)))
        else:
            row[dst] = float(val)
    return row


def to_listed_row(item: dict) -> dict:
    return {
        "code": str(item["Code"]),
        "company_name": item.get("CoName"),
        "market_code": item.get("Mkt"),
        "sector_code": item.get("S33"),
    }


def ymd(d: str | date) -> str:
    """YYYY-MM-DD / date → YYYYMMDD（API の日付指定形式）"""
    if isinstance(d, date):
        return d.strftime("%Y%m%d")
    return d.replace("-", "")


def calendar_window(end: date, days: int) -> tuple[date, date]:
    """営業日を `days` 件含むように、カレンダーの取得範囲を広めに取る（週末と祝日の分を余裕として足す）"""
    return end - timedelta(days=int(days * 7 / 5) + 30), end


def business_days(calendar_items: list[dict], end: date) -> list[str]:
    """カレンダーから営業日（休日区分が 0 でない日）を昇順で返す。end より後の日は含めない"""
    end_s = end.isoformat()
    days = {
        str(i["Date"])[:10]
        for i in calendar_items
        if str(i.get("HolDiv")) != HOLIDAY_NONBUSINESS and str(i["Date"])[:10] <= end_s
    }
    return sorted(days)


# ── DB 操作 ──────────────────────────────────────────────────────────────

def fetch_master(engine, client: JQuantsClient) -> int:
    items = client.get_all("/v2/equities/master", {})
    rows = [to_listed_row(i) for i in items]
    if rows:
        with engine.begin() as conn:
            conn.execute(UPSERT_LISTED_SQL, rows)
    return len(rows)


def existing_dates(engine, start: str, end: str) -> set[str]:
    with engine.connect() as conn:
        rows = conn.execute(
            text('SELECT DISTINCT "Date" FROM daily_quotes WHERE "Date" BETWEEN :s AND :e'),
            {"s": start, "e": end},
        )
        return {str(r[0])[:10] for r in rows}


def fetch_one_date(engine, client: JQuantsClient, day: str) -> int:
    """1 営業日分を取得して置き換える。戻り値は保存した行数（応答が空なら 0 で、既存の行は消さない）"""
    items = client.get_all("/v2/equities/bars/daily", {"date": ymd(day)})
    rows = [to_quote_row(i) for i in items]
    if not rows:
        return 0
    with engine.begin() as conn:
        conn.execute(text('DELETE FROM daily_quotes WHERE "Date" = :d'), {"d": day})
        conn.execute(INSERT_QUOTES_SQL, rows)
    return len(rows)


# ── 実行 ─────────────────────────────────────────────────────────────────

def run_fetch(engine, client: JQuantsClient, targets: list[str]) -> dict:
    """targets を先頭から順に取得する（呼び出し側で新しい日から並べておく）"""
    stats = {"ok": 0, "rows": 0, "empty": [], "rejected": [], "rate_limited": [], "failed": [], "not_run": []}
    consecutive_rejects = 0
    for i, day in enumerate(targets, 1):
        if consecutive_rejects >= MAX_CONSECUTIVE_REJECTS:
            stats["not_run"] = targets[i - 1:]
            print(f"  {MAX_CONSECUTIVE_REJECTS} 日連続で拒否されたため打ち切ります（取得可能範囲の外の可能性）", flush=True)
            break
        print(f"  [{i}/{len(targets)}] {day}", flush=True)
        try:
            n = fetch_one_date(engine, client, day)
        except RateLimited:
            stats["rate_limited"].append(day)
            consecutive_rejects = 0
            continue
        except Rejected as e:
            stats["rejected"].append(day)
            consecutive_rejects += 1
            print(f"    拒否: {e}", flush=True)
            continue
        except requests.RequestException as e:
            stats["failed"].append(day)
            consecutive_rejects = 0
            print(f"    通信エラー: {e}", flush=True)
            continue
        consecutive_rejects = 0
        if n == 0:
            stats["empty"].append(day)
        else:
            stats["ok"] += 1
            stats["rows"] += n
    return stats


def print_summary(stats: dict, master_count: int | None, targets: list[str]) -> None:
    print("\n── 終了サマリー ──")
    if master_count is not None:
        print(f"銘柄マスタ: {master_count} 銘柄")
    print(f"対象営業日: {len(targets)} 日 / 取得成功: {stats['ok']} 日 / 保存行数: {stats['rows']}")
    for key, label in (
        ("empty", "応答が空（公開前・データなし）"),
        ("rejected", "拒否（取得可能範囲の外など）"),
        ("rate_limited", "レート制限で未取得（再実行で続きから）"),
        ("failed", "通信エラーで未取得"),
        ("not_run", "打ち切りのため未処理"),
    ):
        if stats[key]:
            print(f"{label}: {len(stats[key])} 日 {sorted(stats[key])}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="J-Quants V2 から株価データを取得する")
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS, help="対象の営業日数（既定 500）")
    parser.add_argument("--full", action="store_true", help="範囲内の全営業日を取り直す（既定は未取得の日と直近の日だけ）")
    parser.add_argument("--refresh-days", type=int, default=DEFAULT_REFRESH_DAYS,
                        help="既定モードで毎回取り直す直近の営業日数（既定 5）")
    parser.add_argument("--test", action="store_true", help="取得可能な最新営業日を 1 日だけ取得して表示（DB には書かない）")
    args = parser.parse_args(argv)
    if args.days < 1:
        parser.error("--days は 1 以上で指定してください")

    interval = float(os.getenv("JQUANTS_REQUEST_INTERVAL", str(DEFAULT_INTERVAL_SEC)))
    lag_days = int(os.getenv("JQUANTS_LAG_DAYS", str(DEFAULT_LAG_DAYS)))
    try:
        client = JQuantsClient(get_api_key(), interval=interval)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2

    end = today_jst() - timedelta(days=lag_days)
    cal_start, cal_end = calendar_window(end, args.days)
    all_bdays = business_days(client.get_all("/v2/markets/calendar", {"from": ymd(cal_start), "to": ymd(cal_end)}), end)
    if not all_bdays:
        print("取引カレンダーから営業日を取得できませんでした。")
        return 1

    if args.test:
        day = all_bdays[-1]
        items = client.get_all("/v2/equities/bars/daily", {"date": ymd(day)})
        print(f"テスト: {day} の株価 {len(items)} 件（DB には書きません）")
        for item in items[:2]:
            print("  ", to_quote_row(item))
        return 0 if items else 1

    engine = create_engine(database_url())
    print(f"取得範囲: 末端 {end}（Free は 12 週遅延。JQUANTS_LAG_DAYS={lag_days}）・{args.days} 営業日")
    master_count = fetch_master(engine, client)
    print(f"銘柄マスタ: {master_count} 銘柄を更新")

    window = all_bdays[-args.days:]
    have = set() if args.full else existing_dates(engine, window[0], window[-1])
    refresh = set(window[-args.refresh_days:]) if args.refresh_days > 0 else set()
    targets = [d for d in window if args.full or d not in have or d in refresh]
    targets.reverse()  # 新しい日から取得する（日次で直近のデータを先に保存するため）
    print(f"対象: {len(targets)} 営業日（範囲 {len(window)} 営業日のうち）")

    stats = run_fetch(engine, client, targets)
    print_summary(stats, master_count, targets)
    nothing_saved = stats["ok"] == 0 and bool(targets)
    return 1 if nothing_saved and (stats["rate_limited"] or stats["failed"] or stats["rejected"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
