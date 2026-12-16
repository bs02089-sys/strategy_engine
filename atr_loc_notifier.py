"""다중 종목 ATR14 LOC 주문 계획 디스코드 알림기 (최신 거래일 검증 포함)."""

from __future__ import annotations

import argparse
from datetime import date, datetime, time, timedelta
import os
from pathlib import Path
import sys
import time as pytime
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

from atr_core_rules import (
    STATE_FILE_PATH,
    attach_wilder_atr,
    compute_portfolio_plans,
    format_discord_messages,
    load_portfolio_entries,
    send_discord_message,
)

ET_TZ = ZoneInfo("America/New_York")
KST_TZ = ZoneInfo("Asia/Seoul")
DEFAULT_ENV_PATH = Path(".env")
DEFAULT_DISCORD_TIMEOUT = 15.0


def load_env_file(env_path: Path) -> None:
    """지정된 .env 파일에서 KEY=VALUE 환경변수를 읽어 os.environ에 반영한다."""
    if env_path is None or not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def expected_latest_trading_date(now_kst: datetime | None = None) -> date:
    """현재 시각 기준으로 확정되었어야 할 가장 최근 미국 정규장 거래일을 반환한다."""
    now_et = (now_kst or datetime.now(KST_TZ)).astimezone(ET_TZ)
    d = now_et.date()

    while d.weekday() >= 5:
        d -= timedelta(days=1)

    if now_et.time() < time(16, 0):
        d -= timedelta(days=1)
        while d.weekday() >= 5:
            d -= timedelta(days=1)

    return d


def _fetch_raw_ohlc(ticker: str, period: str) -> pd.DataFrame:
    """yfinance로 일봉 OHLC 데이터를 조회한다."""
    df = yf.download(
        tickers=ticker,
        period=period,
        interval="1d",
        auto_adjust=False,
        progress=False,
        threads=False,
    )
    if df is None or df.empty:
        hist = yf.Ticker(ticker).history(period=period, interval="1d", auto_adjust=False)
        return hist if hist is not None else pd.DataFrame()

    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    return df


def _latest_fast_price(ticker: str) -> float | None:
    """일봉 마지막 봉이 지연될 때 fast_info 기준 최근 시세를 보조로 가져온다."""
    try:
        info = yf.Ticker(ticker).fast_info
        for key in ("lastPrice", "regularMarketPrice", "previousClose"):
            val = info.get(key) if hasattr(info, "get") else getattr(info, key, None)
            if val is not None and float(val) > 0:
                return float(val)
    except Exception:
        return None
    return None


def fetch_verified_ohlc(
    ticker: str,
    period: str,
    max_retries: int = 4,
    retry_delay_sec: float = 2.0,
    now_kst: datetime | None = None,
) -> tuple[pd.DataFrame, date, bool]:
    """기대 최신 거래일 반영 여부를 확인하며 OHLC를 조회한다.

    반환값: (df, as_of_date, is_stale)
    """
    expected_date = expected_latest_trading_date(now_kst)
    last_df: pd.DataFrame | None = None

    for attempt in range(max_retries):
        df = _fetch_raw_ohlc(ticker, period)
        if df is not None and not df.empty:
            cleaned = df.copy()
            cleaned.index = pd.to_datetime(cleaned.index).tz_localize(None)
            cleaned = cleaned.dropna(subset=["Close"])
            if not cleaned.empty:
                last_df = cleaned
                last_date = cleaned.index[-1].date()
                if last_date >= expected_date:
                    return cleaned, last_date, False

        if attempt < max_retries - 1:
            pytime.sleep(retry_delay_sec * (attempt + 1))

    if last_df is None or last_df.empty:
        raise RuntimeError(f"{ticker} OHLC 데이터를 불러오지 못했습니다.")

    as_of_date = last_df.index[-1].date()
    fallback_px = _latest_fast_price(ticker)
    if fallback_px is not None and as_of_date < expected_date:
        last_df.iloc[-1, last_df.columns.get_loc("Close")] = fallback_px
        return last_df, as_of_date, True

    return last_df, as_of_date, (as_of_date < expected_date)


def fetch_market_map(
    entries: list[dict[str, Any]],
    now_kst: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """종목별 시세와 Wilder ATR을 계산해 반환한다."""
    market_map: dict[str, dict[str, Any]] = {}
    for entry in entries:
        ticker = str(entry["ticker"]).upper()
        period = str(entry.get("lookback_period", "2y"))
        atr_period = int(entry.get("atr_period", 14))

        raw_df, as_of_date, is_stale = fetch_verified_ohlc(
            ticker=ticker,
            period=period,
            now_kst=now_kst,
        )
        atr_df = attach_wilder_atr(raw_df, atr_period).dropna(subset=["ATR"])
        latest = atr_df.iloc[-1]
        close_px = float(latest["Close"])
        atr_val = float(latest["ATR"])

        market_map[ticker] = {
            "df": atr_df,
            "as_of_date": as_of_date.isoformat(),
            "is_stale": is_stale,
            "close": close_px,
            "atr": atr_val,
            "atr_pct": (atr_val / close_px) if close_px > 0 else 0.0,
        }
    return market_map


def inject_date_metadata_into_messages(
    messages: list[str],
    plans: list[dict[str, Any]],
    market_map: dict[str, dict[str, Any]],
) -> list[str]:
    """출력 메시지의 전일 종가 날짜를 실제 조회된 as_of_date로 동기화하고 지연 경고를 붙인다."""
    plan_by_ticker = {str(p.get("ticker", "")).upper(): p for p in plans}
    updated_messages: list[str] = []

    for msg in messages:
        new_msg = msg
        for ticker, m_info in market_map.items():
            as_of_date = m_info.get("as_of_date", "")
            is_stale = bool(m_info.get("is_stale", False))
            plan = plan_by_ticker.get(ticker, {})
            orig_date = str(plan.get("prev_close_date", ""))

            if orig_date and as_of_date and f"전일 종가({orig_date}):" in new_msg:
                new_msg = new_msg.replace(
                    f"전일 종가({orig_date}):",
                    f"전일 종가({as_of_date}):",
                )

            if is_stale and f"[{ticker} " in new_msg:
                warn_line = f"  * 주의: 일봉 최신일({as_of_date}) 지연으로 보조 시세 반영됨"
                if warn_line not in new_msg:
                    lines = new_msg.splitlines()
                    for idx, line in enumerate(lines):
                        if line.startswith(f"[{ticker} "):
                            lines.insert(idx + 1, warn_line)
                            break
                    new_msg = "\n".join(lines)

        updated_messages.append(new_msg)

    return updated_messages


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="다중 종목 ATR14 LOC 주문 계획 디스코드 알림기")
    parser.add_argument(
        "--state-file",
        type=Path,
        default=STATE_FILE_PATH,
        help="포트폴리오 상태 JSON 경로",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=DEFAULT_ENV_PATH,
        help=".env 파일 경로",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="디스코드 발송 없이 콘솔에만 출력",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    load_env_file(args.env_file)

    now_kst = datetime.now(KST_TZ)
    entries = load_portfolio_entries(args.state_file)
    market_map = fetch_market_map(entries, now_kst=now_kst)
    plans, combined_budget = compute_portfolio_plans(entries, market_map)
    messages = format_discord_messages(
        plans=plans,
        combined_budget=combined_budget,
        generated_at_kst=now_kst,
    )
    messages = inject_date_metadata_into_messages(messages, plans, market_map)

    for idx, msg in enumerate(messages):
        if idx > 0:
            print()
        print(msg)

    if args.dry_run:
        return 0

    webhook_url = os.getenv("DISCORD_WEBHOOK", "").strip()
    if not webhook_url:
        print("오류: DISCORD_WEBHOOK 환경변수가 설정되지 않았습니다.", file=sys.stderr)
        return 1

    for msg in messages:
        send_discord_message(webhook_url, msg, timeout=DEFAULT_DISCORD_TIMEOUT)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())