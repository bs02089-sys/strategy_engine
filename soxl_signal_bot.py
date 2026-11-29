import os
from pathlib import Path
from typing import Any
import requests
import pandas as pd
import yfinance as yf

try:
    from dotenv import load_dotenv
    load_dotenv(dotenv_path=Path(__file__).resolve().parent / ".env")
except ImportError:
    pass

DISCORD_WEBHOOK = os.getenv("DISCORD_WEBHOOK")
FEAR_GREED_URL = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"


def _to_float(val: Any, default: float = 0.0) -> float:
    """Series / 스칼라 / numpy 값을 안전하게 float으로 변환 (타입 체커 경고 방지)"""
    if isinstance(val, pd.Series):
        if val.empty:
            return default
        val = val.iloc[0]
    try:
        if pd.isna(val):
            return default
    except (TypeError, ValueError):
        pass
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


# ==============================================================================
# 1. 보조 지표 계산 함수
# ==============================================================================
def fetch_fear_and_greed(default: float = 50.0) -> float:
    """CNN Fear & Greed Index 조회 (조회 실패 시 기본값 반환)"""
    try:
        headers = {"User-Agent": "Mozilla/5.0"}
        res = requests.get(FEAR_GREED_URL, headers=headers, timeout=5)
        if res.status_code == 200:
            score = res.json().get("fear_and_greed", {}).get("score")
            if score is not None:
                return _to_float(score, default)
    except Exception:
        pass
    return default


def calculate_rsi(series: pd.Series, period: int = 14) -> pd.Series:
    """지수이동평균(Wilder 방식) 기반 RSI 시리즈 계산"""
    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)

    avg_gain = gain.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()

    rs = avg_gain / avg_loss.replace(0.0, float("nan"))
    rsi = 100.0 - (100.0 / (1.0 + rs))
    return rsi.fillna(100.0)


def check_daily_rsi_divergence(close: pd.Series, lookback: int = 20) -> tuple[bool, str]:
    """⑥ SOXL 일봉 신저가 갱신 시 RSI 상승(강세 다이버전스) 여부"""
    if len(close) < lookback + 2:
        return False, "데이터 부족"

    rsi = calculate_rsi(close, period=14)
    curr_price = _to_float(close.iloc[-1])
    prev_window = close.iloc[-lookback:-1]
    prev_low_idx = prev_window.idxmin()
    prev_low_price = _to_float(prev_window.loc[prev_low_idx]) # type: ignore

    curr_rsi = _to_float(rsi.iloc[-1])
    prev_rsi = _to_float(rsi.loc[prev_low_idx]) # type: ignore

    met = bool((curr_price <= prev_low_price) and (curr_rsi > prev_rsi))
    detail = (
        f"저가 ${curr_price:.2f}(직전 ${prev_low_price:.2f}) / "
        f"RSI {curr_rsi:.1f}(직전 {prev_rsi:.1f})"
    )
    return met, detail


def check_cycle_retracement(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    target_low: float = 0.65,
    target_high: float = 0.75,
) -> tuple[bool, str]:
    """
    ⑦ SOXX 사이클 되돌림률(상승폭의 약 70% 되돌림):
    사이클 고점과 직전 사이클 저점 사이의 상승폭 대비,
    고점으로부터 현재까지 밀린 하락폭 비율이 약 70%(65%~75%) 구간인지 판정
    """
    peak_idx = high.idxmax()
    peak_price = _to_float(high.loc[peak_idx]) # type: ignore

    pre_peak_lows = low.loc[:peak_idx]
    if len(pre_peak_lows) > 10:
        trough_price = _to_float(pre_peak_lows.iloc[:-5].min())
    else:
        trough_price = _to_float(pre_peak_lows.min())

    curr_price = _to_float(close.iloc[-1])
    swing_up = peak_price - trough_price
    pullback = max(0.0, peak_price - curr_price)

    if swing_up <= 0.0:
        return False, "상승폭 계산 불가"

    ratio = pullback / swing_up
    met = bool(target_low <= ratio <= target_high)
    detail = (
        f"{ratio * 100:.1f}% "
        f"(저점 ${trough_price:.2f}→고점 ${peak_price:.2f}, 현재 ${curr_price:.2f})"
    )
    return met, detail


def check_same_day_post_peak_low(
    soxl_low: pd.Series,
    sp500_low: pd.Series,
    soxl_peak_date,
    sp500_peak_date,
) -> tuple[bool, str]:
    """
    ⑨ S&P 일치:
    고점 이후의 장중 최저가를 SOXL과 S&P 500이 같은 날 기록했는지 여부
    """
    soxl_after = soxl_low.loc[soxl_peak_date:].dropna()
    sp500_after = sp500_low.loc[sp500_peak_date:].dropna()

    if soxl_after.empty or sp500_after.empty:
        return False, "고점 이후 데이터 부족"

    soxl_min_idx = soxl_after.idxmin()
    sp500_min_idx = sp500_after.idxmin()

    soxl_min_price = _to_float(soxl_after.loc[soxl_min_idx]) # type: ignore
    sp500_min_price = _to_float(sp500_after.loc[sp500_min_idx]) # type: ignore

    met = bool(soxl_min_idx.date() == sp500_min_idx.date())
    detail = (
        f"SOXL {soxl_min_idx.strftime('%Y-%m-%d')} (${soxl_min_price:.2f}) / "
        f"S&P {sp500_min_idx.strftime('%Y-%m-%d')} ({sp500_min_price:.2f})"
    )
    return met, detail


# ==============================================================================
# 2. 9개 항목 평가 및 판정 로직
# ==============================================================================
def build_verdict(circle_count: int, star_count: int) -> tuple[str, int]:
    """충족 개수(○/9)와 핵심 신호 개수(★/3) 기반 최종 판정 및 색상 반환"""
    if star_count >= 2:
        return "강한 바닥 시그널 (★ 2개 이상)", 0xE74C3C
    if circle_count >= 6 or star_count == 1:
        return "바닥권 접근 · 주시 구간", 0xF39C12
    if circle_count >= 3:
        return "바닥 탐색 · 준비 구간", 0x2ECC71
    return "관망 · 하락 진행 중", 0x7F8C8D


def evaluate_signals() -> dict:
    """원저자 9개 항목 기준 시그널 평가 (10번 S&P -20% 제외)"""
    df = yf.download(
        ["SOXL", "SOXX", "^VIX", "^GSPC"],
        period="3y",
        interval="1d",
        auto_adjust=False,
        progress=False,
    )

    soxl_close = df["Close"]["SOXL"].dropna()
    soxl_high = df["High"]["SOXL"].dropna()
    soxl_low = df["Low"]["SOXL"].dropna()

    soxx_close = df["Close"]["SOXX"].dropna()
    soxx_high = df["High"]["SOXX"].dropna()
    soxx_low = df["Low"]["SOXX"].dropna()

    vix_close = df["Close"]["^VIX"].dropna()
    sp500_close = df["Close"]["^GSPC"].dropna()
    sp500_low = df["Low"]["^GSPC"].dropna()

    curr_date = soxl_close.index[-1]

    # ① SOXL 하락률: 고점 대비 90% 이상 하락 (drop_rate >= 0.90)
    soxl_peak_idx = soxl_high.idxmax()
    soxl_peak_val = _to_float(soxl_high.loc[soxl_peak_idx])
    soxl_curr_val = _to_float(soxl_close.iloc[-1])
    soxl_drop_pct = ((soxl_peak_val - soxl_curr_val) / soxl_peak_val) * 100.0
    c1_met = bool(soxl_drop_pct >= 90.0)

    # ② 하락 기간: 고점 이후 8.5개월 이상 경과
    elapsed_days = int((curr_date - soxl_peak_idx).days)
    elapsed_months = elapsed_days / 30.4375
    c2_met = bool(elapsed_months >= 8.5)

    # ③ VIX: 30 초과 + 최근 3개월(90일) 최고치
    vix_curr = _to_float(vix_close.iloc[-1])
    vix_3m_slice = vix_close.loc[vix_close.index >= (curr_date - pd.Timedelta(days=90))]
    vix_3m_max = _to_float(vix_3m_slice.max(), vix_curr) if not vix_3m_slice.empty else vix_curr
    c3_met = bool((vix_curr > 30.0) and (vix_curr >= vix_3m_max - 1e-9))

    # ④ Fear & Greed: 한 자릿수 (< 10)
    fng_val = fetch_fear_and_greed()
    c4_met = bool(fng_val < 10.0)

    # ★ ⑤ SOXL 주봉 RSI: 32.1 이하 (31.0 이하면 ★ 핵심 충족)
    soxl_weekly = soxl_close.resample("W-FRI").last().dropna()
    soxl_w_rsi = _to_float(calculate_rsi(soxl_weekly, period=14).iloc[-1])
    c5_met = bool(soxl_w_rsi <= 32.1)
    c5_star = bool(soxl_w_rsi <= 31.0)

    # ⑥ SOXL 일봉 RSI: 신저가 갱신 시 RSI 상승
    c6_met, c6_detail = check_daily_rsi_divergence(soxl_close, lookback=20)

    # ★ ⑦ SOXX 되돌림률: 사이클 상승폭의 약 70% 되돌림(65%~75%)
    c7_met, c7_detail = check_cycle_retracement(soxx_high, soxx_low, soxx_close)

    # ⑧ SOXX 주봉 200EMA: +4.5% 이내까지 접근
    soxx_weekly = soxx_close.resample("W-FRI").last().dropna()
    soxx_w_ema200 = _to_float(soxx_weekly.ewm(span=200, adjust=False).mean().iloc[-1])
    soxx_w_curr = _to_float(soxx_weekly.iloc[-1])
    ema_gap_pct = ((soxx_w_curr - soxx_w_ema200) / soxx_w_ema200) * 100.0
    c8_met = bool(ema_gap_pct <= 4.5)

    # ★ ⑨ S&P 일치: 고점 이후 최저가를 SOXL과 S&P 500이 같은 날 기록
    sp500_peak_idx = sp500_close.idxmax()
    c9_met, c9_detail = check_same_day_post_peak_low(
        soxl_low=soxl_low,
        sp500_low=sp500_low,
        soxl_peak_date=soxl_peak_idx,
        sp500_peak_date=sp500_peak_idx,
    )

    items = [
        {
            "label": "① SOXL 하락폭(90% 이상 하락)",
            "met": c1_met,
            "star": False,
            "value": f"{soxl_drop_pct:.1f}% 하락 (고점 ${soxl_peak_val:.2f})",
        },
        {
            "label": "② 하락 기간(8.5개월 이상)",
            "met": c2_met,
            "star": False,
            "value": f"{elapsed_months:.1f}개월 ({elapsed_days}일)",
        },
        {
            "label": "③ VIX(30 초과 & 3M 최고)",
            "met": c3_met,
            "star": False,
            "value": f"{vix_curr:.2f} (3M 최고 {vix_3m_max:.2f})",
        },
        {
            "label": "④ F&G(한 자릿수 <10)",
            "met": c4_met,
            "star": False,
            "value": f"{fng_val:.1f}",
        },
        {
            "label": "⑤ SOXL 주봉 RSI(≤32.1 / ★≤31)",
            "met": c5_met,
            "star": c5_star,
            "value": f"{soxl_w_rsi:.1f}" + (" [★핵심]" if c5_star else ""),
        },
        {
            "label": "⑥ SOXL 일봉 RSI 다이버전스",
            "met": c6_met,
            "star": False,
            "value": c6_detail,
        },
        {
            "label": "⑦ SOXX 되돌림률(약 70%)",
            "met": c7_met,
            "star": c7_met,
            "value": c7_detail,
        },
        {
            "label": "⑧ SOXX 주봉 200EMA(+4.5% 이내)",
            "met": c8_met,
            "star": False,
            "value": f"{ema_gap_pct:+.1f}% (EMA ${soxx_w_ema200:.2f})",
        },
        {
            "label": "⑨ SOXL·S&P 동시 저점일",
            "met": c9_met,
            "star": c9_met,
            "value": c9_detail,
        },
    ]

    circle_count = sum(1 for item in items if item["met"])
    star_count = sum(1 for item in items if item["star"])
    verdict, color = build_verdict(circle_count, star_count)

    return {
        "as_of": curr_date.strftime("%Y-%m-%d"),
        "circle_count": circle_count,
        "total_count": len(items),
        "star_count": star_count,
        "star_total": 3,
        "verdict": verdict,
        "color": color,
        "items": items,
    }


# ==============================================================================
# 3. Discord 알림 전송
# ==============================================================================
def send_discord_notification(data: dict) -> None:
    """최종 판정 및 9개 지표 현황을 Discord 웹훅으로 전송"""
    if not DISCORD_WEBHOOK:
        print("[Warn] DISCORD_WEBHOOK이 설정되지 않아 알림을 건너뜁니다.")
        return

    indicator_lines = []
    for item in data["items"]:
        icon = "🟢" if item["met"] else "⚪"
        star_badge = " ⭐" if item["star"] else ""
        indicator_lines.append(f"{icon} **{item['label']}**{star_badge}: {item['value']}")

    verdict_summary = (
        f"• **충족 개수(○):** **{data['circle_count']} / {data['total_count']}**\n"
        f"• **핵심 신호(★):** **{data['star_count']} / {data['star_total']}**\n"
        f"• **최종 판정:** **{data['verdict']}**"
    )

    payload = {
        "embeds": [
            {
                "title": f"🐋 SOXL 바닥 시그널 ({data['as_of']})",
                "color": data["color"],
                "fields": [
                    {"name": "📌 판정 요약", "value": verdict_summary, "inline": False},
                    {"name": "📊 9개 지표 현황", "value": "\n".join(indicator_lines), "inline": False},
                ],
                "footer": {"text": "원저자 9항목 카운트 기준 (S&P -20% 제외)"},
            }
        ]
    }

    res = requests.post(DISCORD_WEBHOOK, json=payload, timeout=10)
    res.raise_for_status()
    print("[Success] Discord 알림 전송 완료!")


# ==============================================================================
# 4. 실행 진입점
# ==============================================================================
def main() -> None:
    print(">>> SOXL 9항목 카운트 시그널 계산 시작...")
    data = evaluate_signals()
    print(
        f">>> 판정: {data['verdict']} | "
        f"○ {data['circle_count']}/{data['total_count']} | "
        f"★ {data['star_count']}/{data['star_total']}"
    )
    send_discord_notification(data)


if __name__ == "__main__":
    main()