"""SOXL 코어 포지션(ATR) 오늘의 주문 계획 — 반자동 매매용 알림.

계산 규칙은 soxl_core_rules.py 에 있다 (백테스트와 공유).
"""

from datetime import date, datetime
import os
from typing import Any, Dict, Optional

import requests

from soxl_core_rules import (
    FILL_LABELS,
    attach_wilder_atr,
    compute_order_levels,
    fetch_ohlc,
    load_state_and_config,
)


def partial_bar_warning(last_bar_date: date) -> Optional[str]:
    """마지막 봉이 '오늘 장중 미완성 봉'일 수 있으면 경고 문구를 돌려준다.

    카드 기준은 '확정된 종가·ATR' 이므로 장중 실행 시 기준이 달라질 수 있다.
    """
    try:
        from zoneinfo import ZoneInfo

        now_et = datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        return None

    # 미국 정규장 시간대(월~금 09:30~16:00 ET 근방) 중 당일 봉이 잡힌 경우 경고
    if last_bar_date == now_et.date() and now_et.weekday() < 5 and now_et.hour < 16:
        return (
            f"마지막 봉({last_bar_date})이 미국 장중 미완성 봉일 수 있습니다 — "
            "종가·ATR 이 확정되기 전이라 주문가가 달라질 수 있습니다 (장 마감 후 또는 개장 전에 실행 권장)"
        )
    return None


def send_discord_notification(content: str, webhook_url: Optional[str] = None) -> bool:
    """디스코드 웹훅으로 알림 메시지를 전송한다."""
    url = (webhook_url or os.getenv("DISCORD_WEBHOOK") or "").strip()
    if not url:
        print("ℹ️ DISCORD_WEBHOOK 이 설정되지 않아 디스코드 알림을 건너뜁니다.")
        return False

    trimmed = content if len(content) <= 1990 else content[:1987] + "..."

    try:
        resp = requests.post(url, json={"content": trimmed}, timeout=10)
        resp.raise_for_status()
        print("✅ 디스코드 알림 전송 완료")
        return True
    except requests.RequestException as exc:
        print(f"⚠️ 디스코드 알림 전송 실패: {exc}")
        return False


def compute_budgets(plan: Dict[str, Any]) -> tuple[float, float, float]:
    """매수예산, 매도예산, 총예산을 계산한다."""
    buy_budget = float(plan.get("buy_budget", 0.0))

    # plan에 별도 sell_budget 키가 있으면 사용하고, 없으면 매도 지정가 × 매도 수량으로 계산
    if plan.get("sell_budget") is not None:
        sell_budget = float(plan["sell_budget"])
    else:
        sell_budget = float(plan["sell_limit"]) * float(plan["sell_qty"])

    total_budget = buy_budget + sell_budget
    return buy_budget, sell_budget, total_budget


def main() -> None:
    state, cfg = load_state_and_config()
    raw_df = fetch_ohlc(str(cfg["ticker"]), str(cfg["lookback_period"]))
    df_atr = attach_wilder_atr(raw_df, int(cfg["atr_period"]))

    if df_atr.empty:
        msg = (
            f"[{cfg['ticker']}] ATR 계산 결과가 비어 있습니다 "
            f"(조회 행 수: {len(raw_df)}, ATR 기간: {cfg['atr_period']}). "
            "lookback_period 를 늘리거나 데이터 소스를 확인하세요."
        )
        print(f"⚠️ {msg}")
        send_discord_notification(msg)
        return

    last_date = df_atr.index[-1].date()
    ref_close = float(df_atr["Close"].iloc[-1])
    ref_atr = float(df_atr["ATR"].iloc[-1])

    shares_n = int(state["shares_n"]) if float(state["shares_n"]).is_integer() else float(state["shares_n"])

    plan = compute_order_levels(
        baseline_b=state["baseline_b"],
        shares_n=shares_n,
        cash_c=state["operating_cash_c"],
        ref_close=ref_close,
        ref_atr=ref_atr,
        cfg=cfg,
    )

    buy_budget, sell_budget, total_budget = compute_budgets(plan)

    label = FILL_LABELS[cfg["fill_mode"]]
    base_label = "고정 기준선 Constant B" if cfg["use_constant_baseline"] else "기준선 B(상태 파일)"

    lines = [
        f"[{cfg['ticker']}] 실전 {label} 주문 계획 (ATR{cfg['atr_period']} | {base_label})",
        f"기준일: {last_date} | 종가: ${ref_close:,.2f} | ATR{cfg['atr_period']}: ${ref_atr:,.2f}",
    ]

    warning = partial_bar_warning(last_date)
    if warning:
        lines.append(f"⚠️ {warning}")

    shares_fmt = f"{shares_n:,}" if isinstance(shares_n, int) else f"{shares_n:,.2f}"
    buy_qty_fmt = f"{int(plan['buy_qty']):,}" if float(plan["buy_qty"]).is_integer() else f"{float(plan['buy_qty']):,.2f}"
    sell_qty_fmt = f"{int(plan['sell_qty']):,}" if float(plan["sell_qty"]).is_integer() else f"{float(plan['sell_qty']):,.2f}"

    lines.extend([
        (
            f"보유수량: {shares_fmt}주 | 운영현금: ${state['operating_cash_c']:,.2f}"
            f" | B: ${plan['effective_baseline']:,.2f} | 현금건강도 H: {plan['health'] * 100:.1f}%"
            f" | 매수계수 BM: {plan['buy_factor']:.2f}"
        ),
        (
            f"기준가(E): ${plan['e_price']:,.2f} | 거래규모(T): ${plan['tx_size']:,.2f}"
        ),
        (
            f"매수예산: ${buy_budget:,.2f} | 매도예산: ${sell_budget:,.2f} | 총예산: ${total_budget:,.2f}"
        ),
        (
            f"🎯 {label} 매수: ${plan['buy_limit']:,.2f} ({buy_qty_fmt}주) | "
            f"{label} 매도: ${plan['sell_limit']:,.2f} ({sell_qty_fmt}주)"
        ),
    ])

    for note in plan.get("notes", []):
        lines.append(f"※ {note}")

    message = "\n".join(lines)
    print(message)
    send_discord_notification(message)


if __name__ == "__main__":
    main()