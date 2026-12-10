import json
import math
import os
from pathlib import Path
import pandas as pd
import yfinance as yf

try:
    from dotenv import load_dotenv as _external_load_dotenv
except ImportError:
    _external_load_dotenv = None

STATE_FILE_PATH = Path("soxl_portfolio_state.json")
ENV_FILE_PATH = Path(".env")
REVIEW_BLOCK_KEY = ">>>_REVIEW_AFTER_1Y_OPTIMIZATION_<<<"
DEFAULT_ATR_PERIOD = 14
EXECUTION_MODE = "LOC"


def load_dotenv(env_path: Path = ENV_FILE_PATH) -> None:
    if _external_load_dotenv is not None:
        _external_load_dotenv(dotenv_path=env_path, override=False)
        return

    if not env_path.exists():
        return

    with env_path.open("r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val


def load_state_and_config(path: Path = STATE_FILE_PATH) -> tuple[dict, dict]:
    if not path.exists():
        raise FileNotFoundError(f"설정 파일이 없습니다: {path}")

    load_dotenv(ENV_FILE_PATH)

    with path.open("r", encoding="utf-8") as f:
        raw = json.load(f)

    raw_baseline = raw.get("baseline", raw.get("baseline_b"))
    raw_shares = raw.get("shares", raw.get("shares_n"))
    raw_cash = raw.get("operating_cash", raw.get("operating_cash_c"))

    state = {
        "baseline_b": float(raw_baseline),
        "shares_n": int(float(raw_shares)),
        "operating_cash_c": float(raw_cash),
    }

    strat = raw["strategy_config"]
    opt_target = strat[REVIEW_BLOCK_KEY]

    cfg = {
        "ticker": str(strat["ticker"]),
        "lookback_period": str(strat["lookback_period"]),
        "atr_period": DEFAULT_ATR_PERIOD,
        "execution_mode": EXECUTION_MODE,
        "buy_atr_mult": float(opt_target["buy_atr_mult"]),
        "sell_atr_mult": float(opt_target["sell_atr_mult"]),
        "multiplier_m": float(opt_target["multiplier_m"]),
        "baseline_target": float(opt_target["baseline_target"]),
    }
    return state, cfg


def fetch_raw_ohlc(ticker: str, period: str) -> pd.DataFrame:
    df = yf.download(
        ticker,
        period=period,
        interval="1d",
        auto_adjust=True,
        progress=False,
        threads=False,
    )
    if df is None or df.empty:
        raise RuntimeError(f"{ticker} 일봉 데이터를 불러오지 못했습니다.")

    if hasattr(df.columns, "nlevels") and df.columns.nlevels > 1:
        df.columns = df.columns.get_level_values(0)

    df = df[["Open", "High", "Low", "Close"]].dropna().copy()
    df = df.sort_index()
    df = df[~df.index.duplicated(keep="last")]
    return df


def attach_wilder_atr(raw_df: pd.DataFrame, atr_period: int) -> pd.DataFrame:
    df = raw_df.copy()
    highs = df["High"].astype(float).tolist()
    lows = df["Low"].astype(float).tolist()
    closes = df["Close"].astype(float).tolist()

    trs = [float("nan")]
    for i in range(1, len(closes)):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        trs.append(tr)

    atr_series = [float("nan")] * len(closes)
    if len(closes) > atr_period:
        first_atr = sum(trs[1 : atr_period + 1]) / float(atr_period)
        atr_series[atr_period] = first_atr
        curr_atr = first_atr
        for i in range(atr_period + 1, len(closes)):
            curr_atr = (curr_atr * (atr_period - 1) + trs[i]) / float(atr_period)
            atr_series[i] = curr_atr

    df["ATR"] = atr_series
    df = df.dropna(subset=["ATR"]).copy()
    return df


def compute_order_plan(
    baseline_b: float,
    shares_n: int,
    cash_c: float,
    ref_close: float,
    ref_atr: float,
    cfg: dict,
) -> dict[str, float | int]:
    buy_mult = float(cfg["buy_atr_mult"])
    sell_mult = float(cfg["sell_atr_mult"])
    mult_m = float(cfg["multiplier_m"])

    # 고정 기준선(Constant B): 설정된 baseline_target을 일정하게 유지
    effective_baseline = float(cfg["baseline_target"]) if cfg["baseline_target"] > 0 else float(baseline_b)
    e_price = (effective_baseline / shares_n) if shares_n > 0 else 0.0

    buy_limit = round(max(0.01, e_price - (buy_mult * ref_atr)), 2)
    sell_limit = round(e_price + (sell_mult * ref_atr), 2)

    atr_pct = (ref_atr / ref_close) if ref_close > 0 else 0.0
    tx_size = round(effective_baseline * atr_pct * mult_m, 2)

    raw_buy_qty = int(math.floor(tx_size / buy_limit)) if buy_limit > 0 else 0
    max_affordable_qty = int(math.floor(cash_c / buy_limit)) if buy_limit > 0 else 0
    buy_qty = min(raw_buy_qty, max_affordable_qty)

    sell_qty = (
        min(int(shares_n), int(math.floor(tx_size / sell_limit)))
        if (sell_limit > 0 and shares_n > 0)
        else 0
    )

    return {
        "effective_baseline": round(effective_baseline, 2),
        "e_price": round(e_price, 2),
        "tx_size": tx_size,
        "buy_limit": buy_limit,
        "sell_limit": sell_limit,
        "buy_qty": buy_qty,
        "sell_qty": sell_qty,
    }


def main() -> None:
    state, cfg = load_state_and_config()
    raw_df = fetch_raw_ohlc(
        ticker=str(cfg["ticker"]),
        period=str(cfg["lookback_period"]),
    )
    df_atr = attach_wilder_atr(raw_df, atr_period=int(cfg["atr_period"]))

    last_date = df_atr.index[-1].date()
    ref_close = float(df_atr["Close"].iloc[-1])
    ref_atr = float(df_atr["ATR"].iloc[-1])

    plan = compute_order_plan(
        baseline_b=state["baseline_b"],
        shares_n=state["shares_n"],
        cash_c=state["operating_cash_c"],
        ref_close=ref_close,
        ref_atr=ref_atr,
        cfg=cfg,
    )

    health_pct = (
        round(min(1.0, max(0.0, state["operating_cash_c"] / plan["effective_baseline"])) * 100.0, 1)
        if plan["effective_baseline"] > 0
        else 0.0
    )

    print(f"[{cfg['ticker']}] 실전 LOC 주문 계획 (ATR{cfg['atr_period']} | 고정 기준선 Constant B)")
    print(f"기준일: {last_date} | 종가: ${ref_close:,.2f} | ATR{cfg['atr_period']}: ${ref_atr:,.2f}")
    print(
        f"보유수량: {state['shares_n']:,}주 | 운영현금: ${state['operating_cash_c']:,.2f}"
        f" | 고정B: ${plan['effective_baseline']:,.2f} | 현금건강도: {health_pct}%"
    )
    print(
        f"기준가(E): ${plan['e_price']:,.2f} | 거래규모(Tx): ${plan['tx_size']:,.2f}"
    )
    print(
        f"LOC 매수: ${plan['buy_limit']:,.2f} ({plan['buy_qty']:,}주) | "
        f"LOC 매도: ${plan['sell_limit']:,.2f} ({plan['sell_qty']:,}주)"
    )


if __name__ == "__main__":
    main()