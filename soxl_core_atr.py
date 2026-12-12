"""SOXL 코어 포지션(ATR) 오늘의 주문 계획 — 반자동 매매용 알림.

계산 규칙은 soxl_core_rules.py 에 있다 (백테스트와 공유).
"""

from datetime import date, datetime
import os
from typing import Optional

import requests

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


def send_discord_notification(content: str, webhook_url: Optional[str] = None) -> bool:
    """디스코드 웹훅으로 알림 메시지를 전송한다.

    DISCORD_WEBHOOK 은 load_state_and_config() 내부의 load_dotenv() 를 통해
    .env 파일 또는 OS/GitHub Actions 환경변수에서 로드된다.
    """
    url = (webhook_url or os.getenv("DISCORD_WEBHOOK") or "").strip()
    if not url:
        print("ℹ️ DISCORD_WEBHOOK 이 설정되지 않아 디스코드 알림을 건너뜁니다.")
        return False

    # 디스코드 메시지 길이 제한(2000자) 방어
    trimmed = content if len(content) <= 1990 else content[:1987] + "..."

    try:
        resp = requests.post(url, json={"content": trimmed}, timeout=10)
        resp.raise_for_status()
        print("✅ 디스코드 알림 전송 완료")
        return True
    except requests.RequestException as exc:
        print(f"⚠️ 디스코드 알림 전송 실패: {exc}")
        return False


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

    lines = [
        f"[{cfg['ticker']}] 실전 {label} 주문 계획 (ATR{cfg['atr_period']} | {base_label})",
        f"기준일: {last_date} | 종가: ${ref_close:,.2f} | ATR{cfg['atr_period']}: ${ref_atr:,.2f}",
    ]

    warning = partial_bar_warning(last_date)
    if warning:
        lines.append(f"⚠️ {warning}")

    lines.extend([
        (
            f"보유수량: {state['shares_n']:,.0f}주 | 운영현금: ${state['operating_cash_c']:,.2f}"
            f" | B: ${plan['effective_baseline']:,.2f} | 현금건강도 H: {plan['health'] * 100:.1f}%"
            f" | 매수계수 BM: {plan['buy_factor']:.2f}"
        ),
        (
            f"기준가(E): ${plan['e_price']:,.2f} | 거래규모(T): ${plan['tx_size']:,.2f}"
            f" | 매수예산: ${plan['buy_budget']:,.2f}"
        ),
        (
            f"{label} 매수: ${plan['buy_limit']:,.2f} ({plan['buy_qty']:,}주) | "
            f"{label} 매도: ${plan['sell_limit']:,.2f} ({plan['sell_qty']:,}주)"
        ),
        f"전량 체결 시 예상 수입(income): ${plan['income_if_sold']:,.2f}",
    ])

    for note in plan["notes"]:
        lines.append(f"※ {note}")

    message = "\n".join(lines)
    print(message)
    send_discord_notification(message)


if __name__ == "__main__":
    main()