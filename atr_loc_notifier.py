"""다중 종목 ATR14 LOC 주문 계획 디스코드 알림기 (최신 거래일 검증 포함)."""

from __future__ import annotations

import argparse
from datetime import date, datetime, time, timedelta
import functools
import json
import os
from pathlib import Path
import sys
import time as pytime
from typing import Any
from urllib import request
from zoneinfo import ZoneInfo

import pandas as pd
import pandas_market_calendars as mcal
import yfinance as yf

from atr_core_rules import (
    ENV_FILE_PATH,
    FILL_LABELS,
    STATE_FILE_PATH,
    TickerEntry,
    attach_wilder_atr,
    compute_portfolio_plans,
    download_daily_raw,
    load_dotenv,
    load_portfolio_entries,
    rolling_high_series,
    summarize_portfolio_plans,
)

ET_TZ = ZoneInfo("America/New_York")
KST_TZ = ZoneInfo("Asia/Seoul")
DEFAULT_DISCORD_TIMEOUT = 15.0
DISCORD_CONTENT_LIMIT = 2000
_NYSE_CALENDAR = mcal.get_calendar("NYSE")


@functools.lru_cache(maxsize=32)
def _last_market_day(on_or_before: date) -> date:
    """NYSE 기준 on_or_before 이하의 마지막 거래일 (주말·미국 휴장일 제외)."""
    days = _NYSE_CALENDAR.valid_days(
        start_date=(on_or_before - timedelta(days=20)).isoformat(),
        end_date=on_or_before.isoformat(),
    )
    if len(days) == 0:
        raise RuntimeError(f"NYSE 거래일을 찾지 못했습니다: {on_or_before}")
    return date.fromisoformat(str(days[-1])[:10])


def expected_latest_trading_date(now_kst: datetime | None = None) -> date:
    """현재 시각 기준으로 확정되었어야 할 가장 최근 미국 정규장 거래일을 반환한다."""
    now_et = (now_kst or datetime.now(KST_TZ)).astimezone(ET_TZ)
    d = now_et.date()
    if now_et.time() < time(16, 0):
        d -= timedelta(days=1)
    return _last_market_day(d)


def _latest_fast_price(ticker: str, expected_date: date | None = None) -> float | None:
    """일봉 마지막 봉이 지연될 때 최근 시세를 보조로 가져온다.

    history_metadata 의 regularMarketTime 이 기대 거래일과 같을 때만 쓴다 —
    프리마켓·애프터마켓 등 다른 날짜의 가격을 기대일 종가로 붙이지 않는다.
    """
    try:
        tk = yf.Ticker(ticker)
        meta = tk.history_metadata or {}
        px = meta.get("regularMarketPrice")
        ts = meta.get("regularMarketTime")
        if px is not None and float(px) > 0:
            if expected_date is None or ts is None:
                return float(px)
            ts_dt = pd.Timestamp(ts)
            if ts_dt.tzinfo is not None:
                ts_dt = ts_dt.tz_convert(ET_TZ)
            if ts_dt.date() == expected_date:
                return float(px)
            return None
    except Exception:
        pass
    try:
        info = yf.Ticker(ticker).fast_info
        for key in ("lastPrice", "regularMarketPrice"):
            val = info.get(key) if hasattr(info, "get") else getattr(info, key, None)
            if val is not None and float(val) > 0:
                return float(val)
    except Exception:
        return None
    return None


def _official_daily_bar(
    ticker: str,
    expected_date: date,
    prev_close: float | None = None,
) -> dict[str, float] | None:
    """기대 거래일 일봉의 Close가 야후에서 비었을 때 확정 시세로 그 봉을 복원한다.

    history_metadata 의 regularMarketTime 이 기대 거래일과 같고, previousClose 가
    직전 확정 봉 종가와 이어질 때만 fast_info 의 open/dayHigh/dayLow/lastPrice 를 쓴다.
    """
    try:
        tk = yf.Ticker(ticker)
        meta = tk.history_metadata or {}
        ts = meta.get("regularMarketTime")
        close = meta.get("regularMarketPrice")
        if ts is None or close is None or float(close) <= 0:
            return None
        ts_dt = pd.Timestamp(ts)
        if ts_dt.tzinfo is not None:
            ts_dt = ts_dt.tz_convert(ET_TZ)
        if ts_dt.date() != expected_date:
            return None
        meta_prev = meta.get("previousClose")
        if (
            prev_close is not None
            and meta_prev is not None
            and abs(float(meta_prev) - float(prev_close))
            > max(0.01, float(prev_close) * 0.001)
        ):
            return None
        info = tk.fast_info
        get = info.get if hasattr(info, "get") else lambda k: getattr(info, k, None)
        o, h, l = get("open"), get("dayHigh"), get("dayLow")
        if o is None or h is None or l is None:
            return None
        o, h, l, c = float(o), float(h), float(l), float(close)
        if min(o, h, l) <= 0 or h < l or not (l <= c <= h):
            return None
        return {"Open": o, "High": h, "Low": l, "Close": c}
    except Exception:
        return None


def fetch_verified_ohlc(
    ticker: str,
    period: str,
    max_retries: int = 4,
    retry_delay_sec: float = 2.0,
    now_kst: datetime | None = None,
) -> tuple[pd.DataFrame, date, bool, float | None]:
    """기대 최신 거래일 반영 여부를 확인하며 OHLC를 조회한다."""
    expected_date = expected_latest_trading_date(now_kst)
    last_df: pd.DataFrame | None = None
    last_df_date: date | None = None

    for attempt in range(max_retries):
        df = download_daily_raw(ticker, period)
        if df is not None and not df.empty:
            cleaned = df.copy()
            cleaned.index = pd.to_datetime(cleaned.index).tz_localize(None)
            required = [c for c in ("Open", "High", "Low", "Close") if c in cleaned.columns]
            if required:
                cleaned = cleaned.dropna(subset=required)
            cleaned = cleaned[cleaned.index.date <= expected_date]
            if not cleaned.empty:
                cand_date = cleaned.index[-1].date()
                # 재시도마다 더 나은 결과만 남긴다 (최신 날짜 우선, 같으면 행 수가 많은 쪽)
                if (
                    last_df is None
                    or last_df_date is None
                    or cand_date > last_df_date
                    or (cand_date == last_df_date and len(cleaned) >= len(last_df))
                ):
                    last_df = cleaned
                    last_df_date = cand_date
                if cand_date >= expected_date:
                    return cleaned, cand_date, False, None

        if attempt < max_retries - 1:
            pytime.sleep(retry_delay_sec * (attempt + 1))

    if last_df is None or last_df.empty:
        raise RuntimeError(f"{ticker} OHLC 데이터를 불러오지 못했습니다.")

    last_date = last_df.index[-1].date()
    if last_date < expected_date:
        bar = _official_daily_bar(ticker, expected_date, float(last_df["Close"].iloc[-1]))
        if bar is not None:
            # ponytail: 야후 일봉 Close 누락을 확정 시세 1봉으로 복원 — 기다리지 않고 ATR에 반영
            row = pd.DataFrame([bar], index=pd.DatetimeIndex([pd.Timestamp(expected_date)]))
            last_df = pd.concat([last_df, row])
            return last_df, expected_date, False, None
    fallback_px = _latest_fast_price(ticker, expected_date)
    if fallback_px is not None and last_date < expected_date:
        return last_df, expected_date, True, float(fallback_px)

    return last_df, last_date, (last_date < expected_date), None


def fetch_market_map(
    entries: list[TickerEntry],
    now_kst: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """종목별 시세와 Wilder ATR을 계산해 반환한다."""
    market_map: dict[str, dict[str, Any]] = {}
    for entry in entries:
        ticker = entry.ticker.upper()
        period = str(entry.cfg.get("lookback_period", "2y"))
        atr_period = int(entry.cfg.get("atr_period", 14))

        raw_df, as_of_date, is_stale, fallback_px = fetch_verified_ohlc(
            ticker=ticker,
            period=period,
            now_kst=now_kst,
        )
        atr_df = attach_wilder_atr(raw_df, atr_period).dropna(subset=["ATR"])
        if atr_df.empty:
            raise RuntimeError(f"{ticker} ATR 계산에 필요한 일봉 데이터가 부족합니다.")
        latest = atr_df.iloc[-1]
        close_px = float(fallback_px) if fallback_px is not None else float(latest["Close"])
        atr_val = float(latest["ATR"])
        date_str = as_of_date.isoformat()
        last_bar_date = f"{atr_df.index[-1]:%Y-%m-%d}"

        # 고점 되돌림 신호 입력: 확정 일봉 종가 기준 최근 고점. 오늘(close_px)은 마지막 확정 봉 다음 날이다.
        high_lookback = int(entry.cfg.get("high_lookback_days", 252))
        highs = rolling_high_series(atr_df["Close"].astype(float), high_lookback)
        rolling_high = float(highs.iloc[-1]) if len(highs) >= 1 else None
        prev_rolling_high = float(highs.iloc[-2]) if len(highs) >= 2 else None
        prev_close = float(atr_df["Close"].iloc[-1]) if len(atr_df) >= 1 else None

        market_map[ticker] = {
            "df": atr_df,
            "date": date_str,
            "last_bar_date": last_bar_date,
            "rolling_high": rolling_high,
            "prev_rolling_high": prev_rolling_high,
            "prev_close": prev_close,
            "is_stale": is_stale,
            "used_fallback": fallback_px is not None,
            "close": close_px,
            "atr": atr_val,
            "atr_pct": (atr_val / close_px) if close_px > 0 else 0.0,
        }
    return market_map


def _format_single_item(item: dict[str, Any], generated_str: str) -> str:
    """compute_portfolio_plans 반환 항목 1개를 알림 텍스트로 포맷한다."""
    ticker = str(item.get("ticker", "")).upper()
    state = item.get("state") or {}
    cfg = item.get("cfg") or {}
    plan = item.get("plan") or {}

    buy_mult = float(cfg.get("buy_atr_mult", 0.0))
    sell_mult = float(cfg.get("sell_atr_mult", 0.0))
    m_val = float(cfg.get("multiplier_m", 0.25))
    atr_period = int(cfg.get("atr_period", 14))
    fill_label = FILL_LABELS.get(str(cfg.get("fill_mode", "loc")).lower(), "LOC")
    band_mode = str(plan.get("band_mode") or cfg.get("band_mode") or "symmetric")
    band_h_buy = float(plan.get("band_h_buy", 1.0))
    band_h_sell = float(plan.get("band_h_sell", 1.0))

    close_date = str(item.get("date", ""))
    close_px = float(item.get("close", 0.0))
    atr_val = float(item.get("atr", 0.0))
    atr_pct = float(plan.get("atr_pct", 0.0)) * 100.0

    shares = int(state.get("shares", 0))
    cash = float(state.get("operating_cash", 0.0))
    baseline = float(plan.get("effective_baseline", state.get("baseline", 0.0)))
    eq_price = float(plan.get("e_price", 0.0))

    health_pct = float(plan.get("health", 0.0)) * 100.0
    bm_pct = float(plan.get("buy_factor", 0.0)) * 100.0

    buy_limit = float(plan.get("buy_limit", 0.0))
    buy_qty = int(plan.get("buy_qty", 0))
    buy_amt = float(plan.get("buy_amount", 0.0))

    sell_limit = float(plan.get("sell_limit", 0.0))
    sell_qty = int(plan.get("sell_qty", 0))
    sell_amt = float(plan.get("sell_amount", 0.0))
    total_budget = float(plan.get("total_budget", 0.0))

    lines = [
        f"[{ticker} ATR{atr_period} {fill_label} 주문 계획] ({generated_str})",
        f"- 적용 승수: Buy {buy_mult:.2f}x / Sell {sell_mult:.2f}x (M={m_val:.2f})",
        f"- 밴드: {band_mode} | 매수 배율×{band_h_buy:.2f} / 매도 배율×{band_h_sell:.2f}",
        f"- 전일 종가({close_date}): ${close_px:,.2f} | ATR{atr_period}: ${atr_val:,.2f} ({atr_pct:.2f}%)",
        f"- 보유수량(N): {shares:,}주 | 운영현금(C): ${cash:,.2f}",
        f"- 기준선(B): ${baseline:,.2f} | 균형가(E): ${eq_price:,.2f}",
        f"- 현금건강도(H): {health_pct:.1f}% | 매수비율(BM): {bm_pct:.1f}%",
        f"- 매수 {fill_label}: ${buy_limit:,.2f}({buy_qty:,}주/${buy_amt:,.2f})",
        f"- 매도 {fill_label}: ${sell_limit:,.2f}({sell_qty:,}주/${sell_amt:,.2f})",
        f"- 총예산: ${total_budget:,.2f}",
    ]

    if bool(item.get("is_stale", False)):
        last_bar_date = str(item.get("last_bar_date", close_date))
        if bool(item.get("used_fallback", False)):
            lines.insert(
                1,
                f"  * 주의: 일봉 확정일({last_bar_date}) 기준 — {close_date} 일봉 미확정, 보조 시세 반영됨"
                f" (ATR{atr_period}는 {last_bar_date} 기준)",
            )
        else:
            lines.insert(
                1,
                f"  * 주의: 일봉 확정일({last_bar_date}) 기준 — {close_date} 일봉 지연, 보조 시세 없음",
            )

    for note in plan.get("notes") or []:
        lines.append(f"  * 참고: {note}")

    if bool(plan.get("milestone_triggered", False)):
        position_value = float(plan.get("position_value", shares * close_px))
        milestone_threshold = float(plan.get("milestone_threshold", 0.0))
        milestone_mult = float(cfg.get("milestone_multiple", 2.0))
        lines.append(
            f"  * [{milestone_mult:g}배 인출 신호] 주식 평가액(${position_value:,.2f})이"
            f" 기준선 {milestone_mult:g}배(${milestone_threshold:,.2f}) 도달 — 현금 인출 검토"
        )

    if bool(plan.get("high_withdraw_triggered", False)):
        high_dd = float(cfg.get("high_withdraw_drawdown_pct", 0.0))
        high_lookback = int(cfg.get("high_lookback_days", 252))
        high_threshold = float(plan.get("high_withdraw_threshold", 0.0))
        lines.append(
            f"  * [고점 되돌림 인출 신호] 종가(${close_px:,.2f})가 {high_lookback}일 고점 대비"
            f" {high_dd * 100:.1f}% 아래(${high_threshold:,.2f})로 처음 내려옴 — 현금 인출 검토"
        )

    return "\n".join(lines)


def _split_block(block: str, limit: int = DISCORD_CONTENT_LIMIT) -> list[str]:
    """단일 블록이 길이 제한을 넘으면 줄 단위로 나눈다."""
    if len(block) <= limit:
        return [block]
    parts: list[str] = []
    current = ""
    for line in block.split("\n"):
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit and current:
            parts.append(current)
            current = line
        else:
            current = candidate
    if current:
        parts.append(current)
    return parts


def format_discord_messages(
    items: list[dict[str, Any]],
    summary_stats: dict[str, float],
    market_map: dict[str, dict[str, Any]],
    generated_at_kst: datetime,
    limit: int = DISCORD_CONTENT_LIMIT,
) -> list[str]:
    """종목별 주문 계획과 통합예산 메시지를 생성한다 (Discord 2000자 제한 분할)."""
    generated_str = generated_at_kst.strftime("%Y-%m-%d %H:%M KST")
    enriched_items: list[dict[str, Any]] = []

    for item in items:
        copied = dict(item)
        ticker = str(copied.get("ticker", "")).upper()
        m_info = market_map.get(ticker, {})
        if m_info.get("date"):
            copied["date"] = m_info["date"]
        copied["last_bar_date"] = str(m_info.get("last_bar_date", copied.get("date", "")))
        copied["is_stale"] = bool(m_info.get("is_stale", False))
        copied["used_fallback"] = bool(m_info.get("used_fallback", False))
        enriched_items.append(copied)

    combined_budget = float(summary_stats.get("combined_budget", 0.0))
    sep = "-" * 50
    blocks: list[str] = []
    for item in enriched_items:
        blocks.extend(_split_block(_format_single_item(item, generated_str), limit))

    messages: list[str] = []
    current = ""
    for block in blocks:
        candidate = f"{current}\n{sep}\n{block}" if current else block
        if len(candidate) > limit and current:
            messages.append(current)
            current = block
        else:
            current = candidate
    if current:
        messages.append(current)

    summary_line = f"📌통합예산: ${combined_budget:,.2f}"
    if messages and len(messages[-1]) + 1 + len(summary_line) <= limit:
        messages[-1] = f"{messages[-1]}\n{summary_line}"
    else:
        messages.append(summary_line)
    return messages


def send_discord_message(
    webhook_url: str,
    content: str,
    timeout: float = DEFAULT_DISCORD_TIMEOUT,
) -> None:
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
        default=ENV_FILE_PATH,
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
    load_dotenv(args.env_file)

    now_kst = datetime.now(KST_TZ)
    entries = load_portfolio_entries(args.state_file)
    market_map = fetch_market_map(entries, now_kst=now_kst)
    items = compute_portfolio_plans(entries, market_map)
    summary_stats = summarize_portfolio_plans(items)
    messages = format_discord_messages(
        items=items,
        summary_stats=summary_stats,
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

    print(f"디스코드 전송 완료 ({len(messages)}건)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())