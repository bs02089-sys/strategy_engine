"""SOXL 코어 포지션(ATR) 오늘의 주문 계획 — 반자동 매매용 알림.

계산 규칙은 soxl_core_rules.py 에 있다 (백테스트와 공유).
"""

from datetime import date, datetime
from typing import Optional

from soxl_core_rules import (
    FILL_LABELS,
    attach_wilder_atr,
    compute_order_levels,
    fetch_ohlc,
    load_state_and_config,
)


def partial_bar_warning(last_bar_date: date) -> Optional[str]:
    """마지막 봉이 '오늘 장중 미완성 봉'이면 경고 문구를 돌려준다.

    카드 기준은 '어제 종가·어제까지의 ATR' 이므로 장중에 실행하면 기준이 흔들린다.
    """
    try:
        from zoneinfo import ZoneInfo
        now_et = datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        return None
    if last_bar_date == now_et.date() and now_et.hour < 16:
        return (
            f"마지막 봉({last_bar_date})이 미국 장중 미완성 봉일 수 있습니다 — "
            "종가·ATR 이 확정되기 전이라 주문가가 달라질 수 있습니다 (장 마감 후 또는 개장 전에 실행 권장)"
        )
    return None


def main() -> None:
    state, cfg = load_state_and_config()
    raw_df = fetch_ohlc(str(cfg["ticker"]), str(cfg["lookback_period"]))
    df_atr = attach_wilder_atr(raw_df, int(cfg["atr_period"]))

    last_date = df_atr.index[-1].date()
    ref_close = float(df_atr["Close"].iloc[-1])
    ref_atr = float(df_atr["ATR"].iloc[-1])

    plan = compute_order_levels(
        baseline_b=state["baseline_b"],
        shares_n=state["shares_n"],
        cash_c=state["operating_cash_c"],
        ref_close=ref_close,
        ref_atr=ref_atr,
        cfg=cfg,
    )

    label = FILL_LABELS[cfg["fill_mode"]]
    base_label = "고정 기준선 Constant B" if cfg["use_constant_baseline"] else "기준선 B(상태 파일)"
    print(f"[{cfg['ticker']}] 실전 {label} 주문 계획 (ATR{cfg['atr_period']} | {base_label})")
    print(f"기준일: {last_date} | 종가: ${ref_close:,.2f} | ATR{cfg['atr_period']}: ${ref_atr:,.2f}")
    warning = partial_bar_warning(last_date)
    if warning:
        print(f"⚠️ {warning}")
    print(
        f"보유수량: {state['shares_n']:,.0f}주 | 운영현금: ${state['operating_cash_c']:,.2f}"
        f" | B: ${plan['effective_baseline']:,.2f} | 현금건강도 H: {plan['health'] * 100:.1f}%"
        f" | 매수계수 BM: {plan['buy_factor']:.2f}"
    )
    print(
        f"기준가(E): ${plan['e_price']:,.2f} | 거래규모(T): ${plan['tx_size']:,.2f}"
        f" | 매수예산: ${plan['buy_budget']:,.2f}"
    )
    print(
        f"{label} 매수: ${plan['buy_limit']:,.2f} ({plan['buy_qty']:,}주) | "
        f"{label} 매도: ${plan['sell_limit']:,.2f} ({plan['sell_qty']:,}주)"
    )
    print(f"전량 체결 시 예상 수입(income): ${plan['income_if_sold']:,.2f}")
    for note in plan["notes"]:
        print(f"※ {note}")


if __name__ == "__main__":
    main()