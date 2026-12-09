"""soxl_tqqq_2sigma_alert.py

SOXL/TQQQ 롤링 시그마 기반 매수·매도 목표가 알림
- 매수: 롤링 WINDOW일 MULT σ LOC (센트 내림)
- 매도: 롤링 WINDOW일 2σ 지정가 (반올림)
- 마지막 확정 세션을 기준으로 다음 세션 목표가를 계산하여 디스코드로 전송
"""

import argparse
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
import os
import time
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from soxl_tqqq_2sigma_count import (
    STATS_DAYS,
    download_daily,
    expected_session,
    frequency_stats,
    is_trading_day_today,
    iso,
    load_settings,
    signal_frame,
)

KST = ZoneInfo("Asia/Seoul")
RATE_LIMIT_MAX_WAIT = 30.0
RESEND_NOTE = "\n🔁 전송 재시도 (이전 전송 실패분 — 중복 수신 시 주문 중복 주의)"

SETTINGS = load_settings()
TICKERS = SETTINGS.tickers
WINDOW = SETTINGS.window
MULT = SETTINGS.multiplier
SELL_MULT = 2.0
SIG = f"{MULT:g}σ"
SELL_SIG = f"{SELL_MULT:g}σ"


def load_env_and_webhook() -> str:
    """필요 시 .env를 읽고 DISCORD_WEBHOOK 환경변수를 반환한다."""
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass

    webhook = (os.getenv("DISCORD_WEBHOOK") or "").strip()
    if not webhook:
        raise ValueError("환경변수 DISCORD_WEBHOOK이 설정되지 않았습니다.")
    return webhook


def quantize_cent(value: float, rounding) -> float:
    """달러 금액을 센트(0.01) 단위로 지정된 반올림 규칙에 따라 변환한다."""
    return float(Decimal(repr(value)).quantize(Decimal("0.01"), rounding=rounding))


def _retry_after(response: requests.Response) -> float:
    try:
        return min(float(response.json().get("retry_after", 1.0)), RATE_LIMIT_MAX_WAIT)
    except Exception:
        return 1.0


def send_discord_message(webhook: str, content: str) -> bool:
    """디스코드 웹훅으로 메시지를 전송한다. 429 레이트리밋 시 1회 재시도한다."""
    for attempt in range(2):
        try:
            response = requests.post(webhook, json={"content": content}, timeout=10)
        except Exception as e:
            print(f"❌ 디스코드 전송 중 오류: {type(e).__name__}")
            return False

        if response.status_code == 204:
            print("✅ 디스코드 알림 전송 성공")
            return True

        if response.status_code == 429 and attempt == 0:
            wait = _retry_after(response)
            print(f"⏳ 디스코드 레이트리밋 — {wait:g}초 뒤 1회 재시도")
            time.sleep(wait)
            continue

        print(f"❌ 디스코드 전송 실패: {response.status_code} - {response.text[:200]}")
        return False

    return False


def send_ping(webhook: str) -> None:
    """월간 수신 경로 점검용 핑 메시지를 전송한다."""
    kst = datetime.now(KST)
    ok = send_discord_message(
        webhook,
        "\n".join([
            f"[{SIG}/{SELL_SIG} 알림 웹훅 PING] {kst:%Y-%m-%d} (KST {kst:%H:%M})",
            "수신 경로 점검용 월간 핑입니다 — 이 메시지가 보이면 알림 웹훅이 살아 있습니다.",
            f"이 핑이 안 오면 웹훅이 무효화된 것이고, {SIG} 알림도 함께 오지 않습니다.",
        ]),
    )
    if not ok:
        raise SystemExit(1)


def send_missing_notice(webhook: str, ticker: str, reason: str, known: str, retries: int) -> bool:
    """판정 불가 안내 메시지를 전송한다."""
    tail = f"재시도 {retries}회 후에도 미해결" if retries else "재시도 없음"
    return send_discord_message(
        webhook,
        "\n".join([
            f"[{ticker} {SIG}/{SELL_SIG} 알림 생략 — 판정 불가]",
            f"사유: {reason}",
            f"마지막 확정 세션: {known}",
            f"🎯 다음 세션 목표가: 계산 보류 — 직전 목표가 재사용 금지 ({tail})",
        ]),
    )


def frequency_note(ticker: str, close: pd.Series) -> str:
    """매수 발동 빈도 통계 한 줄을 만든다."""
    try:
        stats = frequency_stats(ticker, WINDOW, MULT, close=close)
    except Exception as e:
        print(f"⚠️ [{ticker}] 발동 빈도 계산 실패(알림은 계속): {type(e).__name__}: {e}")
        return ""
    return (
        f"📊 예상 발동(매수): 연 {stats['median']:g}회(장기 중앙값) · 최근 1년 실제 {stats['recent']}회 "
        f"→ 연간 예산 ÷ {stats['median']:g}"
    )


def evaluate(ticker: str) -> tuple[str | None, str, str]:
    """종목 1회 판정 → (알림 메시지, 판정 불가 사유, 마지막 확정 세션)."""
    print(f"\n📡 [{ticker}] 데이터 불러오는 중...")
    try:
        df = download_daily(ticker, datetime.now() - timedelta(days=STATS_DAYS))
    except RuntimeError as e:
        print(f"❌ {e}")
        return (None, str(e), "없음")

    raw_close = df["Close"]
    close = raw_close.dropna()
    session = iso(df.index[-1])
    known = f"${float(close.iloc[-1]):.2f} (세션 {iso(close.index[-1])})" if len(close) else "없음"
    frame = signal_frame(close, WINDOW, MULT)
    expected = expected_session()

    if pd.isna(raw_close.iloc[-1]):
        reason = f"{session} 세션 종가 미제공 (yfinance 결측)"
    elif expected and session < expected:
        reason = f"{expected} 세션 봉 미수신 (최신 봉 {session})"
    elif len(frame) < WINDOW + 2 or frame["sigma"].iloc[-2:].isna().any():
        reason = f"{session} 세션 σ 계산 불가 (최근 {WINDOW + 1}거래일 연속 종가 필요)"
    else:
        reason = None

    if reason:
        print(f"⚠️ [{ticker}] 판정 불가 — {reason}")
        return (None, reason, known)

    last = frame.iloc[-1]
    prev_close = float(frame["close"].iloc[-2])
    latest_close = float(last["close"])
    latest_return = float(last["ret"])

    fill_threshold = float(frame["sigma"].iloc[-2]) * MULT
    next_threshold_buy = float(last["sigma"]) * MULT
    next_threshold_sell = float(last["sigma"]) * SELL_MULT
    is_buy_signal = bool(last["fill_hit"])

    target_buy = quantize_cent(latest_close * (1.0 - next_threshold_buy), ROUND_DOWN)
    target_sell = quantize_cent(latest_close * (1.0 + next_threshold_sell), ROUND_HALF_UP)

    print("=" * 55)
    print(f"체크 시간      : {datetime.now(KST):%Y-%m-%d %H:%M:%S} KST")
    print(f"종목           : {ticker}")
    print(f"직전 세션 종가 : ${prev_close:.2f}")
    print(f"기준 세션 종가 : ${latest_close:.2f}")
    print(f"기준 세션 수익률: {latest_return * 100:.2f}%")
    print(f"매수 신호 임계({SIG}): −{fill_threshold * 100:.2f}%")
    print(f"다음 매수 {SIG}  : {next_threshold_buy * 100:.2f}% → LOC ${target_buy:.2f}")
    print(f"다음 매도 {SELL_SIG}: {next_threshold_sell * 100:.2f}% → Limit ${target_sell:.2f}")
    print(f"매수 신호      : {'✅ 발생!' if is_buy_signal else '❌ 없음'}")
    print("=" * 55)

    message = "\n".join(filter(None, [
        f"[{ticker} {SIG} 매수 신호 발생]" if is_buy_signal else f"[{ticker} 장마감 및 목표가 안내]",
        f"기준 세션: {session} 마감",
        f"전일 종가: ${latest_close:.2f} ({latest_return * 100:+.2f}%)",
        f"매수 {SIG} 임계: −{fill_threshold * 100:.2f}% (전일까지)",
        f"🎯 다음 세션 매수 LOC ({SIG}): ${target_buy:.2f}",
        f"🎯 다음 세션 매도 Limit ({SELL_SIG}): ${target_sell:.2f}",
        frequency_note(ticker, close),
        "상태: 매수 조건 충족!" if is_buy_signal else "상태: 일반 장세 (참고용)",
    ]))
    return (message, "", "")


def process_ticker(webhook: str, ticker: str, retry_wait: float, retry_attempts: int) -> bool:
    """단일 종목의 판정 및 전송을 처리하고 최종 전달 성공 여부를 반환한다."""
    wait_label = f"{retry_wait / 60:.0f}분" if retry_wait >= 60 else f"{retry_wait:g}초"
    message: str | None = None
    reason = ""
    known = "없음"

    for attempt in range(retry_attempts + 1):
        is_last = attempt == retry_attempts

        if message is None:
            message, reason, known = evaluate(ticker)
            if message is None:
                if not is_last:
                    print(f"⏳ [{ticker}] {reason} — {wait_label} 뒤 재시도 ({attempt + 1}/{retry_attempts})")
                    time.sleep(retry_wait)
                    continue
                return send_missing_notice(webhook, ticker, reason, known, attempt)

        payload = message + RESEND_NOTE if attempt > 0 else message
        if send_discord_message(webhook, payload):
            return True

        if not is_last:
            print(f"⏳ [{ticker}] 전송 실패 — {wait_label} 뒤 재전송 ({attempt + 1}/{retry_attempts})")
            time.sleep(retry_wait)
        else:
            print(f"❌ [{ticker}] 알림 전송 {attempt + 1}회 실패 — 전달되지 않았다")

    return False


def check_signals(webhook: str, retry_wait: float = 0.0, retry_attempts: int = 0) -> None:
    """전체 종목을 순회하며 알림을 전송하고, 하나라도 실패하면 종료한다."""
    undelivered = [
        ticker
        for ticker in TICKERS
        if not process_ticker(webhook, ticker, retry_wait, retry_attempts)
    ]
    if undelivered:
        raise SystemExit(f"❌ 전송 실패: {', '.join(undelivered)} — 웹훅이 무효화됐을 수 있습니다")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=f"SOXL/TQQQ 롤링 {SIG}/{SELL_SIG} 목표가 알림")
    parser.add_argument("--retry-wait", type=float, default=0.0, help="결측·전송 실패 시 재시도 간격(초)")
    parser.add_argument("--retry-attempts", type=int, default=0, help="재시도 횟수")
    parser.add_argument("--ping", action="store_true", help="수신 경로 점검용 핑 메시지만 전송")
    parser.add_argument("--skip-non-trading-day", action="store_true", help="미국 증시 휴장일이면 알림 없이 종료")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.skip_non_trading_day and is_trading_day_today() is False:
        print("ℹ️ 오늘은 미국 증시 휴장일 — 알림 없이 종료")
        return

    webhook = load_env_and_webhook()
    if args.ping:
        send_ping(webhook)
        return

    check_signals(webhook, args.retry_wait, args.retry_attempts)


if __name__ == "__main__":
    main()