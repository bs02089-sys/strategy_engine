import json
import os
import time
from dataclasses import dataclass
from typing import Any, Optional

import numpy as np
import pandas as pd
import requests
import yfinance as yf
from dotenv import load_dotenv

load_dotenv()

# GitHub Actions / 로컬 캐시 충돌 방지
CACHE_DIR = "/tmp/yfinance_cache"
os.makedirs(CACHE_DIR, exist_ok=True)
try:
    yf.set_tz_cache_location(CACHE_DIR)
except Exception:
    pass

DISCORD_WEBHOOK = os.getenv("DISCORD_WEBHOOK", "").strip()
BOT_USERNAME = "Sean_Bot"
FG_URL = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
}


@dataclass(frozen=True)
class SignalConfig:
    """SOXL 10-Indicator Bottom Signal Configuration."""

    soxl_drop_min_pct: float = 90.0
    soxl_duration_min_days: int = 178
    vix_min: float = 30.0
    vix_3m_ratio: float = 0.98
    fg_max: float = 10.0
    weekly_rsi_max: float = 32.1
    soxx_retrace_min_pct: float = 65.0
    soxx_retrace_max_pct: float = 75.0
    soxx_ema200_max_diff_pct: float = 4.5
    spx_drawdown_min_pct: float = 18.0
    bottom_sync_max_day_gap: int = 5
    bottom_sync_lookback_days: int = 15
    circle_trigger_count: int = 6


CFG = SignalConfig()


def _to_float(val: Any, default: float = 0.0) -> float:
    """Safely converts Series, array, or scalar to float."""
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
    """Safely extracts close price series from single/multi-index DataFrames."""
    if df is None or df.empty:
        return pd.Series(dtype="float64")

    if isinstance(df.columns, pd.MultiIndex):
        level0 = df.columns.get_level_values(0)
        if "Close" in level0:
            close_obj = df["Close"]
        elif "Adj Close" in level0:
            close_obj = df["Adj Close"]
        else:
            return pd.Series(dtype="float64")

        s = close_obj[ticker] if (isinstance(close_obj, pd.DataFrame) and ticker in close_obj.columns) else (
            close_obj.iloc[:, 0] if isinstance(close_obj, pd.DataFrame) else close_obj # type: ignore
        )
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
    """Downloads close price series with retry logic."""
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

    raise RuntimeError(f"[{ticker}] Failed to download close price after {retries} retries: {last_err}")


def fetch_fear_and_greed() -> Optional[float]:
    """Fetches CNN Fear & Greed Index score."""
    try:
        resp = requests.get(FG_URL, headers=HTTP_HEADERS, timeout=10)
        resp.raise_for_status()
        score = resp.json().get("fear_and_greed", {}).get("score")
        if score is None:
            return None
        val = float(score)
        return None if (np.isnan(val) or np.isinf(val)) else round(val, 1)
    except Exception:
        return None


def calc_rsi(series: pd.Series, length: int = 14) -> pd.Series:
    """Calculates Wilder's RSI."""
    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1.0 / length, min_periods=length, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / length, min_periods=length, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    return (100.0 - (100.0 / (1.0 + rs))).fillna(50.0)


def check_daily_rsi_bullish_divergence(close: pd.Series, rsi: pd.Series, lookback: int = 20) -> bool:
    """Checks for Bullish RSI Divergence against recent price lows."""
    recent_prices = close.tail(lookback)
    if len(recent_prices) < 2:
        return False
    price_min_idx = recent_prices.idxmin()
    prev_slice = close.loc[:price_min_idx].tail(lookback)
    if len(prev_slice) < 2:
        return False

    prev_min_idx = prev_slice.idxmin()
    prev_price = _to_float(close.loc[prev_min_idx]) # type: ignore
    curr_price = _to_float(close.loc[price_min_idx]) # type: ignore
    prev_rsi = _to_float(rsi.loc[prev_min_idx]) # type: ignore
    curr_rsi = _to_float(rsi.loc[price_min_idx]) # type: ignore
    return (curr_price <= prev_price) and (curr_rsi > prev_rsi)


def evaluate_market_data() -> dict[str, pd.Series]:
    """Fetches required market data series."""
    return {
        "soxl": download_close_with_retry("SOXL", period="2y", interval="1d"),
        "soxx": download_close_with_retry("SOXX", period="2y", interval="1d"),
        "spx": download_close_with_retry("^GSPC", period="2y", interval="1d"),
        "vix": download_close_with_retry("^VIX", period="6mo", interval="1d"),
    }


def evaluate_signals() -> dict[str, Any]:
    """Evaluates 10-indicator SOXL bottom signals."""
    market = evaluate_market_data()
    soxl = market["soxl"]
    soxx = market["soxx"]
    spx = market["spx"]
    vix = market["vix"]

    soxl_curr = _to_float(soxl.iloc[-1])
    soxl_high_1y = _to_float(soxl.tail(252).max(), default=soxl_curr)
    soxl_drop_pct = ((soxl_high_1y - soxl_curr) / soxl_high_1y * 100.0) if soxl_high_1y > 0 else 0.0

    # ① SOXL >= 90% Drop from 1Y High
    ind_1 = soxl_drop_pct >= CFG.soxl_drop_min_pct

    # ② 8.5-month Duration
    soxl_200d_max = _to_float(soxl.tail(200).max(), default=soxl_curr)
    ind_2 = (soxl_curr < soxl_200d_max) and (len(soxl) >= CFG.soxl_duration_min_days)

    # ③ VIX > 30 & Near 3M High
    vix_curr = _to_float(vix.iloc[-1])
    vix_3m_max = _to_float(vix.tail(63).max(), default=vix_curr)
    ind_3 = (vix_curr > CFG.vix_min) and (vix_curr >= vix_3m_max * CFG.vix_3m_ratio)

    # ④ Fear & Greed < 10
    fg_val = fetch_fear_and_greed()
    ind_4 = (fg_val is not None) and (fg_val < CFG.fg_max)

    # ⑤ Weekly RSI <= 32.1
    soxl_weekly = soxl.resample("W-FRI").last().dropna()
    weekly_rsi_curr = _to_float(calc_rsi(soxl_weekly, length=14).iloc[-1], default=50.0)
    ind_5 = weekly_rsi_curr <= CFG.weekly_rsi_max

    # ⑥ Daily RSI Divergence
    daily_rsi = calc_rsi(soxl, length=14)
    ind_6 = check_daily_rsi_bullish_divergence(soxl, daily_rsi, lookback=20)

    # ⑦ SOXX 65-75% Retracement
    soxx_curr = _to_float(soxx.iloc[-1])
    soxx_high = _to_float(soxx.tail(252).max(), default=soxx_curr)
    soxx_drop_pct = ((soxx_high - soxx_curr) / soxx_high * 100.0) if soxx_high > 0 else 0.0
    ind_7 = CFG.soxx_retrace_min_pct <= soxx_drop_pct <= CFG.soxx_retrace_max_pct

    # ⑧ SOXX EMA200 Proximity (<= 4.5%)
    soxx_ema200 = _to_float(soxx.ewm(span=200, adjust=False).mean().iloc[-1], default=soxx_curr)
    ema200_diff_pct = (abs(soxx_curr - soxx_ema200) / soxx_ema200 * 100.0) if soxx_ema200 > 0 else 999.0
    ind_8 = ema200_diff_pct <= CFG.soxx_ema200_max_diff_pct

    # ⑨ S&P 500 / SOXL Sync (1-Day Drop)
    soxl_ret_1d = _to_float(soxl.pct_change().iloc[-1], default=0.0)
    spx_ret_1d = _to_float(spx.pct_change().iloc[-1], default=0.0)
    ind_9 = (soxl_ret_1d < 0) and (spx_ret_1d < 0)

    # ⑩ S&P 500 Co-Bottom (SPX Drawdown & Synchronized Bottom Window)
    spx_curr = _to_float(spx.iloc[-1])
    spx_high_1y = _to_float(spx.tail(252).max(), default=spx_curr)
    spx_drop_pct = ((spx_high_1y - spx_curr) / spx_high_1y * 100.0) if spx_high_1y > 0 else 0.0

    soxl_win = soxl.tail(CFG.bottom_sync_lookback_days)
    spx_win = spx.tail(CFG.bottom_sync_lookback_days)
    soxl_min_pos = int(soxl.index.get_indexer([soxl_win.idxmin()])[0])
    spx_min_pos = int(spx.index.get_indexer([spx_win.idxmin()])[0])
    low_day_gap = abs(soxl_min_pos - spx_min_pos)

    ind_10 = (spx_drop_pct >= CFG.spx_drawdown_min_pct) and (low_day_gap <= CFG.bottom_sync_max_day_gap)

    flags = [ind_1, ind_2, ind_3, ind_4, ind_5, ind_6, ind_7, ind_8, ind_9, ind_10]
    circle_count = sum(1 for f in flags if f)

    # Core ★ Indicators: ① SOXL Drop >= 90%, ⑤ Weekly RSI <= 32.1, ⑩ S&P 500 Co-Bottom
    star_flags = [ind_1, ind_5, ind_10]
    star_count = sum(1 for f in star_flags if f)

    status = (
        "Bottom Signal Detected"
        if (circle_count >= CFG.circle_trigger_count or star_count == 3)
        else "Wait & Watch (Downtrend)"
    )
    fg_text = f"{fg_val:.1f}" if fg_val is not None else "N/A"

    details = [
        f"{'○' if ind_1 else '×'} ① SOXL Drop >= 90% (Current Drop: {soxl_drop_pct:.1f}%)",
        f"{'○' if ind_2 else '×'} ② 8.5m Duration",
        f"{'○' if ind_3 else '×'} ③ VIX > 30 & 3M Max (VIX: {vix_curr:.2f}, 3M Max: {vix_3m_max:.2f})",
        f"{'○' if ind_4 else '×'} ④ Fear & Greed < 10 (Current: {fg_text})",
        f"{'○' if ind_5 else '×'} ⑤ Weekly RSI <= 32.1 (Current: {weekly_rsi_curr:.1f})",
        f"{'○' if ind_6 else '×'} ⑥ Daily RSI Divergence",
        f"{'○' if ind_7 else '×'} ⑦ SOXX 65-75% Retracement (Current Drop: {soxx_drop_pct:.1f}%)",
        f"{'○' if ind_8 else '×'} ⑧ SOXX EMA200 Proximity <= 4.5% (Gap: {ema200_diff_pct:.1f}%)",
        f"{'○' if ind_9 else '×'} ⑨ S&P / SOXL Sync",
        f"{'○' if ind_10 else '×'} ⑩ S&P 500 Co-Bottom (SPX Drop: {spx_drop_pct:.1f}%, Low Gap: {low_day_gap} days)",
    ]

    return {
        "status": status,
        "circle_count": circle_count,
        "total_count": len(flags),
        "star_count": star_count,
        "soxl_curr": soxl_curr,
        "vix_curr": vix_curr,
        "details": details,
    }


def format_discord_message(summary: dict[str, Any]) -> str:
    """Formats the Discord notification content in English."""
    header = (
        f"**Status:** {summary['status']} | "
        f"**○ {summary['circle_count']}/{summary['total_count']}** | "
        f"**★ {summary['star_count']}/3**\n"
        f"• SOXL Close: `${summary['soxl_curr']:.2f}` | VIX: `{summary['vix_curr']:.2f}`\n"
    )
    body = "\n".join(summary["details"])
    return (header + body)[:1950]


def send_discord_alert(summary: dict[str, Any]) -> None:
    """Sends the signal evaluation result to Discord webhook."""
    if not DISCORD_WEBHOOK:
        print("[Warn] DISCORD_WEBHOOK environment variable is empty. Skipping notification.")
        return

    payload = {
        "username": BOT_USERNAME,
        "content": format_discord_message(summary),
    }
    resp = requests.post(
        DISCORD_WEBHOOK,
        data=json.dumps(payload),
        headers={"Content-Type": "application/json"},
        timeout=15,
    )
    resp.raise_for_status()
    print("[Success] Discord alert sent successfully!")


def main() -> None:
    print(">>> Starting SOXL 10-indicator bottom signal evaluation...")
    data = evaluate_signals()
    print(
        f">>> Status: {data['status']} | "
        f"○ {data['circle_count']}/{data['total_count']} | ★ {data['star_count']}/3"
    )
    send_discord_alert(data)


if __name__ == "__main__":
    main()