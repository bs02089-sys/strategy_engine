import json
import os
import time
from typing import Any, Optional

import numpy as np
import pandas as pd
import requests
import yfinance as yf
from dotenv import load_dotenv

load_dotenv()

# GitHub Actions / 로컬 캐시 충돌 방지를 위해 임시 디렉터리 사용
os.makedirs("/tmp/yfinance_cache", exist_ok=True)
try:
    yf.set_tz_cache_location("/tmp/yfinance_cache")
except Exception:
    pass

DISCORD_WEBHOOK = os.getenv("DISCORD_WEBHOOK", "").strip()
BOT_USERNAME = "Sean_Bot"


def _to_float(val: Any, default: float = 0.0) -> float:
    """Series, 0d/1d 배열, 스칼라 값을 안전하게 float으로 변환합니다."""
    if val is None:
        return default
    if isinstance(val, (pd.Series, pd.Index)):
        if val.empty:
            return default
        val = val.iloc[-1]
    elif isinstance(val, np.ndarray):
        if val.size == 0:
            return default
        val = val.flat[-1]
    elif isinstance(val, (list, tuple)):
        if len(val) == 0:
            return default
        val = val[-1]

    try:
        out = float(val)
        return default if (np.isnan(out) or np.isinf(out)) else out
    except (TypeError, ValueError):
        return default


def _extract_close_series(df: pd.DataFrame, ticker: str) -> pd.Series:
    """단일/멀티인덱스 DataFrame에서 종가 Series를 안전하게 추출합니다."""
    if df is None or df.empty:
        return pd.Series(dtype="float64")

    if isinstance(df.columns, pd.MultiIndex):
        if "Close" in df.columns.get_level_values(0):
            close_obj = df["Close"]
        elif "Adj Close" in df.columns.get_level_values(0):
            close_obj = df["Adj Close"]
        else:
            return pd.Series(dtype="float64")

        if isinstance(close_obj, pd.DataFrame):
            if ticker in close_obj.columns:
                s = close_obj[ticker]
            else:
                s = close_obj.iloc[:, 0] # type: ignore
        else:
            s = close_obj
    else:
        col = "Close" if "Close" in df.columns else ("Adj Close" if "Adj Close" in df.columns else None)
        if col is None:
            return pd.Series(dtype="float64")
        s = df[col]

    return pd.to_numeric(s, errors="coerce").dropna()


def download_close_with_retry(
    ticker: str,
    period: str = "2y",
    interval: str = "1d",
    retries: int = 4,
    base_delay: float = 2.0,
) -> pd.Series:
    """재시도 로직을 포함해 종가 Series를 다운로드합니다."""
    last_err: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        try:
            df = yf.download(
                tickers=ticker,
                period=period,
                interval=interval,
                auto_adjust=True,
                progress=False,
                threads=False,
            )
            series = _extract_close_series(df, ticker)
            if not series.empty:
                return series
        except Exception as exc:
            last_err = exc

        if attempt < retries:
            time.sleep(base_delay * attempt)

    raise RuntimeError(f"[{ticker}] 종가 데이터 다운로드 실패 (재시도 {retries}회): {last_err}")


def fetch_fear_and_greed() -> Optional[float]:
    """CNN Fear & Greed Index 조회(실패 시 None 반환, 소수점 1자리 반올림)."""
    url = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        )
    }
    try:
        resp = requests.get(url, headers=headers, timeout=10)
        resp.raise_for_status()
        payload = resp.json()
        score = payload.get("fear_and_greed", {}).get("score")
        if score is None:
            return None
        val = float(score)
        return None if (np.isnan(val) or np.isinf(val)) else round(val, 1)
    except Exception:
        return None


def calc_rsi(series: pd.Series, length: int = 14) -> pd.Series:
    """Wilder RSI 계산."""
    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1.0 / length, min_periods=length, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / length, min_periods=length, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    return rsi.fillna(50.0)


def evaluate_signals() -> dict[str, Any]:
    """SOXL 9항목 바닥 시그널 평가."""
    soxl_close = download_close_with_retry("SOXL", period="2y", interval="1d")
    soxx_close = download_close_with_retry("SOXX", period="2y", interval="1d")
    spx_close = download_close_with_retry("^GSPC", period="2y", interval="1d")
    vix_close = download_close_with_retry("^VIX", period="6mo", interval="1d")

    soxl_curr = _to_float(soxl_close.iloc[-1])
    soxl_high_1y = _to_float(soxl_close.tail(252).max(), default=soxl_curr)
    drop_pct = ((soxl_high_1y - soxl_curr) / soxl_high_1y * 100.0) if soxl_high_1y > 0 else 0.0

    # ① 90% 이상 하락
    ind_1 = drop_pct >= 90.0

    # ② 8.5m duration (약 178 거래일 이상 하락 국면 지속 여부 근사)
    soxl_200d_max = _to_float(soxl_close.tail(200).max(), default=soxl_curr)
    ind_2 = (soxl_curr < soxl_200d_max) and (len(soxl_close) >= 178)

    # ③ VIX > 30 & 3M max (최근 약 63거래일 최고치 부근)
    vix_curr = _to_float(vix_close.iloc[-1])
    vix_3m_max = _to_float(vix_close.tail(63).max(), default=vix_curr)
    ind_3 = (vix_curr > 30.0) and (vix_curr >= vix_3m_max * 0.98)

    # ④ F&G < 10
    fg_val = fetch_fear_and_greed()
    ind_4 = (fg_val is not None) and (fg_val < 10.0)

    # ⑤ Weekly RSI <= 32.1
    soxl_weekly = soxl_close.resample("W-FRI").last().dropna()
    weekly_rsi_series = calc_rsi(soxl_weekly, length=14)
    weekly_rsi_curr = _to_float(weekly_rsi_series.iloc[-1], default=50.0)
    ind_5 = weekly_rsi_curr <= 32.1

    # ⑥ Daily RSI divergence (최근 20일 가격 신저점 대비 일간 RSI 저점 상승)
    daily_rsi = calc_rsi(soxl_close, length=14)
    recent_prices = soxl_close.tail(20)
    price_min_idx = recent_prices.idxmin()
    prev_slice = soxl_close.loc[:price_min_idx].tail(20)
    if len(prev_slice) >= 2:
        prev_min_idx = prev_slice.idxmin()
        prev_price = _to_float(soxl_close.loc[prev_min_idx]) # type: ignore
        curr_price = _to_float(soxl_close.loc[price_min_idx]) # type: ignore
        prev_rsi = _to_float(daily_rsi.loc[prev_min_idx]) # type: ignore
        curr_rsi = _to_float(daily_rsi.loc[price_min_idx]) # type: ignore
        ind_6 = (curr_price <= prev_price) and (curr_rsi > prev_rsi)
    else:
        ind_6 = False

    # ⑦ 65-75% SOXX retracement (고점 대비 하락률 65% ~ 75% 구간)
    soxx_curr = _to_float(soxx_close.iloc[-1])
    soxx_high = _to_float(soxx_close.tail(252).max(), default=soxx_curr)
    soxx_drop_pct = ((soxx_high - soxx_curr) / soxx_high * 100.0) if soxx_high > 0 else 0.0
    ind_7 = 65.0 <= soxx_drop_pct <= 75.0

    # ⑧ SOXX EMA200 4.5% proximity
    soxx_ema200 = _to_float(soxx_close.ewm(span=200, adjust=False).mean().iloc[-1], default=soxx_curr)
    ema200_diff_pct = (abs(soxx_curr - soxx_ema200) / soxx_ema200 * 100.0) if soxx_ema200 > 0 else 999.0
    ind_8 = ema200_diff_pct <= 4.5

    # ⑨ S&P/SOXL sync (당일 또는 최근 저점 동시 확인)
    soxl_ret_1d = _to_float(soxl_close.pct_change().iloc[-1], default=0.0)
    spx_ret_1d = _to_float(spx_close.pct_change().iloc[-1], default=0.0)
    ind_9 = (soxl_ret_1d < 0) and (spx_ret_1d < 0)

    flags = [ind_1, ind_2, ind_3, ind_4, ind_5, ind_6, ind_7, ind_8, ind_9]
    circle_count = sum(1 for f in flags if f)

    # 핵심 ★ 3개 지표(예: ① 90% 이상 하락, ⑤ Weekly RSI <= 32.1, ⑧ SOXX EMA200 4.5% 근접)
    star_flags = [ind_1, ind_5, ind_8]
    star_count = sum(1 for f in star_flags if f)

    status = "바닥 시그널 포착" if (circle_count >= 5 or star_count == 3) else "관망 · 하락 진행 중"

    fg_text = f"{fg_val:.1f}" if fg_val is not None else "N/A"

    details = [
        f"{'○' if ind_1 else '×'} ① 90% 이상 하락 (현재 낙폭: {drop_pct:.1f}%)",
        f"{'○' if ind_2 else '×'} ② 8.5m duration",
        f"{'○' if ind_3 else '×'} ③ VIX >30 & 3M max (VIX: {vix_curr:.2f}, 3M최고: {vix_3m_max:.2f})",
        f"{'○' if ind_4 else '×'} ④ F&G <10 (현재: {fg_text})",
        f"{'○' if ind_5 else '×'} ⑤ Weekly RSI <=32.1 (현재: {weekly_rsi_curr:.1f})",
        f"{'○' if ind_6 else '×'} ⑥ Daily RSI divergence",
        f"{'○' if ind_7 else '×'} ⑦ 65-75% SOXX retracement (낙폭: {soxx_drop_pct:.1f}%)",
        f"{'○' if ind_8 else '×'} ⑧ SOXX EMA200 4.5% proximity (괴리: {ema200_diff_pct:.1f}%)",
        f"{'○' if ind_9 else '×'} ⑨ S&P/SOXL sync",
    ]

    return {
        "status": status,
        "circle_count": circle_count,
        "star_count": star_count,
        "soxl_curr": soxl_curr,
        "vix_curr": vix_curr,
        "details": details,
    }


def send_discord_alert(summary: dict[str, Any]) -> None:
    """디스코드 웹훅으로 시그널 결과를 전송합니다."""
    if not DISCORD_WEBHOOK:
        print("[Warn] DISCORD_WEBHOOK 환경변수가 비어 있어 전송을 건너뜁니다.")
        return

    content = (
        f"**판정:** {summary['status']} | "
        f"**○ {summary['circle_count']}/9** | "
        f"**★ {summary['star_count']}/3**\n"
        f"- SOXL 종가: `${summary['soxl_curr']:.2f}` | VIX: `{summary['vix_curr']:.2f}`\n"
        + "\n".join(summary["details"])
    )

    payload = {
        "username": BOT_USERNAME,
        "content": content[:1950],
    }

    resp = requests.post(
        DISCORD_WEBHOOK,
        data=json.dumps(payload),
        headers={"Content-Type": "application/json"},
        timeout=15,
    )
    resp.raise_for_status()
    print("[Success] Discord 알림 전송 완료!")


def main() -> None:
    print(">>> SOXL 9항목 카운트 시그널 계산 시작...")
    data = evaluate_signals()
    print(f">>> 판정: {data['status']} | ○ {data['circle_count']}/9 | ★ {data['star_count']}/3")
    send_discord_alert(data)


if __name__ == "__main__":
    main()