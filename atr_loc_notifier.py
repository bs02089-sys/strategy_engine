"""다중 종목 ATR14 LOC 주문 계획 디스코드 알림기 (최신 거래일 검증 포함)."""

from __future__ import annotations

import argparse
from datetime import date, datetime, time, timedelta
import json
import os
from pathlib import Path
import sys
import time as pytime
from typing import Any
from urllib import request
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

from atr_core_rules import (
    STATE_FILE_PATH,
    attach_wilder_atr,
    compute_portfolio_plans,
    load_portfolio_entries,
)

ET_TZ = ZoneInfo("America/New_York")
KST_TZ = ZoneInfo("Asia/Seoul")
DEFAULT_ENV_PATH = Path(".env")
DEFAULT_DISCORD_TIMEOUT = 15.0


def _get_val(obj: Any, key: str, default: Any = None) -> Any:
    """dict 또는 객체(예: TickerEntry)에서 값을 안전하게 가져온다."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _extract_combined_budget(combined_budget: Any, enriched_plans: list[dict[str, Any]]) -> float:
    """combined_budget이 float/int 또는 dict로 반환될 때 통합예산 금액을 안전하게 추출한다."""
    if isinstance(combined_budget, (int, float)):
        return float(combined_budget)

    if isinstance(combined_budget, dict):
        for key in (
            "combined_budget",
            "total_budget",
            "budget",
            "total",
            "amount",
            "sum",
        ):
            val = combined_budget.get(key)
            if isinstance(val, (int, float)):
                return float(val)

        numeric_vals = [
            float(v)
            for v in combined_budget.values()
            if isinstance(v, (int, float))
        ]
        if numeric_vals:
            return sum(numeric_vals)

    return sum(float(_get_val(p, "total_budget", 0.0)) for p in enriched_plans)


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
        updated_df = last_df.copy()
        updated_df["Close"] = updated_df["Close"].astype(float)
        updated_df.loc[updated_df.index[-1], "Close"] = float(fallback_px)
        return updated_df, as_of_date, True

    return last_df, as_of_date, (as_of_date < expected_date)


def fetch_market_map(
    entries: list[Any],
    now_kst: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """종목별 시세와 Wilder ATR을 계산해 반환한다."""
    market_map: dict[str, dict[str, Any]] = {}
    for entry in entries:
        ticker = str(_get_val(entry, "ticker", "")).upper()
        if not ticker:
            continue

        cfg = _get_val(entry, "cfg") or _get_val(entry, "config") or {}
        period = str(
            _get_val(entry, "lookback_period")
            or _get_val(cfg, "lookback_period", "2y")
        )
        atr_period = int(
            _get_val(entry, "atr_period")
            or _get_val(cfg, "atr_period", 14)
        )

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


def _format_single_plan(plan: Any, generated_str: str) -> str:
    """단일 종목 주문 계획(dict 또는 객체)을 알림 텍스트로 포맷한다."""
    ticker = str(_get_val(plan, "ticker", "")).upper()
    buy_mult = float(_get_val(plan, "buy_atr_mult", _get_val(plan, "buy_mult", 0.0)))
    sell_mult = float(_get_val(plan, "sell_atr_mult", _get_val(plan, "sell_mult", 0.0)))
    m_val = float(_get_val(plan, "m_factor", _get_val(plan, "m", 0.5)))

    close_date = str(
        _get_val(plan, "as_of_date")
        or _get_val(plan, "prev_close_date", "")
    )
    close_px = float(_get_val(plan, "prev_close", _get_val(plan, "close", 0.0)))
    atr_val = float(_get_val(plan, "atr", 0.0))
    atr_pct = float(_get_val(plan, "atr_pct", 0.0)) * 100.0

    shares = int(_get_val(plan, "shares", 0))
    cash = float(_get_val(plan, "operating_cash", _get_val(plan, "cash", 0.0)))
    baseline = float(_get_val(plan, "baseline", 0.0))
    eq_price = float(_get_val(plan, "equilibrium_price", _get_val(plan, "eq_price", 0.0)))

    health_pct = float(_get_val(plan, "health_pct", 0.0))
    bm_pct = float(_get_val(plan, "buy_factor_pct", _get_val(plan, "bm_pct", 0.0)))
    tx_size = float(_get_val(plan, "tx_size", _get_val(plan, "target_tx", 0.0)))

    buy_limit = float(_get_val(plan, "buy_limit", 0.0))
    buy_qty = int(_get_val(plan, "buy_qty", 0))
    buy_amt = float(_get_val(plan, "buy_amount", buy_qty * buy_limit))

    sell_limit = float(_get_val(plan, "sell_limit", 0.0))
    sell_qty = int(_get_val(plan, "sell_qty", 0))
    sell_amt = float(_get_val(plan, "sell_amount", sell_qty * sell_limit))
    est_income = float(_get_val(plan, "expected_income", 0.0))
    total_budget = float(_get_val(plan, "total_budget", buy_amt + sell_amt))

    lines = [
        f"[{ticker} ATR14 LOC 주문 계획] ({generated_str})",
        f"- 적용 승수: Buy {buy_mult:.2f}x / Sell {sell_mult:.2f}x (M={m_val:.2f})",
        f"- 전일 종가({close_date}): ${close_px:,.2f} | ATR14: ${atr_val:,.2f} ({atr_pct:.2f}%)",
        f"- 보유수량(N): {shares:,}주 | 운영현금(C): ${cash:,.2f}",
        f"- 기준선(B): ${baseline:,.2f} | 균형가(E): ${eq_price:,.2f}",
        f"- 현금건강도(H): {health_pct:.1f}% | 매수비율(BM): {bm_pct:.1f}% | 목표거래(T): ${tx_size:,.2f}",
        f"- 매수 LOC: ${buy_limit:,.2f}({buy_qty:,}주/${buy_amt:,.2f})",
        f"- 매도 LOC: ${sell_limit:,.2f}({sell_qty:,}주/${sell_amt:,.2f}) | 예상수입: ${est_income:,.2f}",
        f"- 총예산: ${total_budget:,.2f}",
    ]

    if bool(_get_val(plan, "is_stale", False)):
        lines.insert(1, f"  * 주의: 일봉 최신일({close_date}) 지연으로 보조 시세 반영됨")

    if health_pct < 50.0:
        lines.append("  * 참고: 건강도 50% 미만 — 매도 대금 현금 복구 우선 (수입 인출 $0.00)")

    return "\n".join(lines)


def format_discord_messages(
    plans: list[Any],
    combined_budget: Any,
    market_map: dict[str, dict[str, Any]],
    generated_at_kst: datetime,
) -> list[str]:
    """종목별 주문 계획과 통합예산 메시지를 생성한다."""
    generated_str = generated_at_kst.strftime("%Y-%m-%d %H:%M KST")
    enriched_plans: list[dict[str, Any]] = []

    for plan in plans:
        if isinstance(plan, dict):
            item = dict(plan)
        elif hasattr(plan, "__dict__"):
            item = dict(vars(plan))
        else:
            item = {"ticker": _get_val(plan, "ticker", "")}

        ticker = str(_get_val(item, "ticker", "")).upper()
        m_info = market_map.get(ticker, {})
        if m_info.get("as_of_date"):
            item["as_of_date"] = m_info["as_of_date"]
        item["is_stale"] = bool(m_info.get("is_stale", False))
        enriched_plans.append(item)

    budget_val = _extract_combined_budget(combined_budget, enriched_plans)
    sep = "-" * 50
    blocks = [_format_single_plan(p, generated_str) for p in enriched_plans]
    body = f"\n{sep}\n".join(blocks)
    summary = f"{body}\n📌통합예산: ${budget_val:,.2f}"
    return [summary]


def send_discord_message(webhook_url: str, content: str, timeout: float = DEFAULT_DISCORD_TIMEOUT) -> None:
    """디스코드 웹훅으로 메시지를 전송한다."""
    payload = json.dumps({"content": content}).encode("utf-8")
    req = request.Request(
        url=webhook_url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0",
        },
        method="POST",
    )
    with request.urlopen(req, timeout=timeout) as resp:
        if resp.status not in (200, 204):
            raise RuntimeError(f"디스코드 웹훅 응답 오류: HTTP {resp.status}")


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
        market_map=market_map,
        generated_at_kst=now_kst,
    )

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