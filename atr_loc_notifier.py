"""다중 종목 ATR 코어 포지션 디스코드 알림기."""

from atr_core_rules import annotations

import os
import sys
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import requests

from atr_core_rules import (
    FILL_LABELS,
    STATE_FILE_PATH,
    TickerEntry,
    attach_wilder_atr,
    compute_portfolio_plans,
    fetch_ohlc,
    load_dotenv,
    load_portfolio_entries,
    summarize_portfolio_plans,
)

DISCORD_MAX_CHARS = 1950


def format_ticker_block(item: dict[str, Any], kst_timestamp: str) -> str:
    cfg = item["cfg"]
    state = item["state"]
    plan = item["plan"]

    ticker = item["ticker"]
    atr_period = cfg["atr_period"]
    fill_label = FILL_LABELS.get(cfg["fill_mode"], "LOC")

    lines = [
        f"[{ticker} ATR{atr_period} {fill_label} 주문 계획] ({kst_timestamp})",
        f"- 적용 승수: Buy {cfg['buy_atr_mult']:.2f}x / Sell {cfg['sell_atr_mult']:.2f}x (M={cfg['multiplier_m']:.2f})",
        f"- 전일 종가({item['date']}): ${item['close']:,.2f} | ATR{atr_period}: ${item['atr']:,.2f} ({plan['atr_pct'] * 100:.2f}%)",
        f"- 보유수량(N): {state['shares']:,}주 | 운영현금(C): ${state['operating_cash']:,.2f}",
        f"- 기준선(B): ${plan['effective_baseline']:,.2f} | 균형가(E): ${plan['e_price']:,.2f}",
        f"- 현금건강도(H): {plan['health'] * 100:.1f}% | 매수비율(BM): {plan['buy_factor'] * 100:.1f}% | 목표거래(T): ${plan['tx_size']:,.2f}",
        f"- 매수 {fill_label}: ${plan['buy_limit']:,.2f}({plan['buy_qty']:,}주/${plan['buy_amount']:,.2f})",
        f"- 매도 {fill_label}: ${plan['sell_limit']:,.2f}({plan['sell_qty']:,}주/${plan['sell_amount']:,.2f}) | 예상수입: ${plan['income_if_sold']:,.2f}",
        f"- 총예산: ${plan['total_budget']:,.2f}",
    ]
    for note in plan["notes"]:
        lines.append(f"  * 참고: {note}")

    return "\n".join(lines)


def format_discord_messages(items: list[dict[str, Any]], max_chars: int = DISCORD_MAX_CHARS) -> list[str]:
    now_kst = datetime.now(ZoneInfo("Asia/Seoul"))
    kst_timestamp = now_kst.strftime("%Y-%m-%d %H:%M KST")

    blocks = [format_ticker_block(item, kst_timestamp) for item in items]
    summary = summarize_portfolio_plans(items)
    separator = "\n" + "-" * 50 + "\n"
    footer = f"{separator}📌통합예산: ${summary['combined_budget']:,.2f}"

    chunks: list[str] = []
    current = ""

    for block in blocks:
        candidate = block if not current else f"{current}{separator}{block}"
        if len(candidate) <= max_chars:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = block

    if current:
        if len(f"{current}{footer}") <= max_chars:
            chunks.append(f"{current}{footer}")
        else:
            chunks.append(current)
            chunks.append(footer.lstrip("\n"))
    else:
        chunks.append(footer.lstrip("\n"))

    return chunks


def send_discord_notifications(messages: list[str]) -> None:
    webhook_url = os.getenv("DISCORD_WEBHOOK", "").strip()
    if not webhook_url:
        raise RuntimeError("환경변수 DISCORD_WEBHOOK이 설정되지 않았습니다. (.env 파일을 확인하세요.)")

    for msg in messages:
        resp = requests.post(webhook_url, json={"content": msg}, timeout=15)
        resp.raise_for_status()


def fetch_market_map(entries: list[TickerEntry]) -> dict[str, dict[str, Any]]:
    market_map: dict[str, dict[str, Any]] = {}
    for entry in entries:
        raw_df = fetch_ohlc(entry.cfg["ticker"], entry.cfg["lookback_period"])
        df = attach_wilder_atr(raw_df, entry.cfg["atr_period"])
        if df.empty:
            raise RuntimeError(f"{entry.ticker} ATR{entry.cfg['atr_period']} 계산 결과가 비어 있습니다.")

        latest = df.iloc[-1]
        market_map[entry.ticker] = {
            "date": df.index[-1].strftime("%Y-%m-%d"),
            "close": float(latest["Close"]),
            "atr": float(latest["ATR"]),
        }
    return market_map


def main() -> None:
    load_dotenv()
    entries = load_portfolio_entries(STATE_FILE_PATH)
    market_map = fetch_market_map(entries)
    items = compute_portfolio_plans(entries, market_map)

    messages = format_discord_messages(items)
    full_preview = "\n\n".join(messages)
    print(full_preview)
    send_discord_notifications(messages)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[오류] 알림기 실행 실패: {exc}", file=sys.stderr)
        sys.exit(1)