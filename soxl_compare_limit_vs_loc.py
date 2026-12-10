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
ATR_PERIODS = (14, 20)

ANSI_BOLD = "\033[1m"
ANSI_RESET = "\033[0m"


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

    state = {
        "baseline_b": float(raw["baseline_b"]),
        "shares_n": float(raw["shares_n"]),
        "operating_cash_c": float(raw["operating_cash_c"]),
    }
    strat = raw["strategy_config"]
    opt_target = strat[REVIEW_BLOCK_KEY]
    cfg = {
        "ticker": str(strat["ticker"]),
        "lookback_period": str(strat["lookback_period"]),
        "atr_period": int(strat["atr_period"]),
        "buy_atr_mult": float(opt_target["buy_atr_mult"]),
        "sell_atr_mult": float(opt_target["sell_atr_mult"]),
        "multiplier_m": float(opt_target["multiplier_m"]),
        "use_constant_baseline": bool(opt_target["use_constant_baseline"]),
        "baseline_target": float(opt_target["baseline_target"]),
    }
    return state, cfg


def compute_wilder_atr(df: pd.DataFrame, atr_period: int) -> pd.Series:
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

    return pd.Series(atr_series, index=df.index, name=f"ATR_{atr_period}")


def fetch_soxl_data(
    ticker: str, period: str, atr_periods: tuple[int, ...]
) -> pd.DataFrame:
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

    atr_cols = []
    for p in atr_periods:
        col_name = f"ATR_{p}"
        df[col_name] = compute_wilder_atr(df, int(p))
        atr_cols.append(col_name)

    df = df.dropna(subset=atr_cols).copy()
    return df


def compute_order_levels(
    baseline_b: float,
    shares_n: float,
    cash_c: float,
    ref_close: float,
    ref_atr: float,
    cfg: dict,
) -> dict[str, float | int]:
    use_const = bool(cfg["use_constant_baseline"])
    base_target = float(cfg["baseline_target"])
    buy_mult = float(cfg["buy_atr_mult"])
    sell_mult = float(cfg["sell_atr_mult"])
    mult_m = float(cfg["multiplier_m"])

    effective_baseline = base_target if use_const else baseline_b
    e_price = (effective_baseline / shares_n) if shares_n > 0 else 0.0

    buy_limit = round(max(0.01, e_price - (buy_mult * ref_atr)), 2)
    sell_limit = round(e_price + (sell_mult * ref_atr), 2)

    atr_pct = (ref_atr / ref_close) if ref_close > 0 else 0.0
    tx_size = round(effective_baseline * atr_pct * mult_m, 2)

    raw_buy_qty = int(math.floor(tx_size / buy_limit)) if buy_limit > 0 else 0
    max_affordable_qty = int(math.floor(cash_c / buy_limit)) if buy_limit > 0 else 0
    buy_qty = min(raw_buy_qty, max_affordable_qty)

    sell_qty = (
        min(int(math.floor(shares_n)), int(math.floor(tx_size / sell_limit)))
        if (sell_limit > 0 and shares_n > 0)
        else 0
    )

    return {
        "buy_limit": buy_limit,
        "sell_limit": sell_limit,
        "buy_qty": buy_qty,
        "sell_qty": sell_qty,
    }


def simulate_mode(
    df: pd.DataFrame,
    state: dict,
    cfg: dict,
    atr_period: int,
    mode: str,  # "limit" (장중 저가/고가 터치 근사) or "loc" (종가 기준 근사)
) -> dict[str, float | int | str]:
    if mode not in {"limit", "loc"}:
        raise ValueError(f"지원하지 않는 모드입니다: {mode}")

    atr_col = f"ATR_{atr_period}"
    if atr_col not in df.columns:
        raise KeyError(f"데이터프레임에 {atr_col} 컬럼이 없습니다.")

    use_const = bool(cfg["use_constant_baseline"])
    base_target = float(cfg["baseline_target"])

    b = base_target if use_const else float(state["baseline_b"])
    n = float(state["shares_n"])
    c = float(state["operating_cash_c"])

    buy_fills = 0
    sell_fills = 0
    equity_curve = []

    for i in range(1, len(df)):
        prev_close = float(df["Close"].iloc[i - 1])
        prev_atr = float(df[atr_col].iloc[i - 1])
        day_low = float(df["Low"].iloc[i])
        day_high = float(df["High"].iloc[i])
        day_close = float(df["Close"].iloc[i])

        if prev_close <= 0 or prev_atr <= 0:
            continue

        levels = compute_order_levels(
            baseline_b=b,
            shares_n=n,
            cash_c=c,
            ref_close=prev_close,
            ref_atr=prev_atr,
            cfg=cfg,
        )
        buy_limit = float(levels["buy_limit"])
        sell_limit = float(levels["sell_limit"])
        buy_qty = int(levels["buy_qty"])
        sell_qty = int(levels["sell_qty"])

        if mode == "limit":
            buy_cond = (buy_qty > 0) and (n > 0) and (day_low <= buy_limit)
            sell_cond = (sell_qty > 0) and (n > 0) and (day_high >= sell_limit)
            buy_exec_price = buy_limit
            sell_exec_price = sell_limit
        else:  # "loc" 근사: 종가 기준으로 체결 여부 판정, 유리한 마감가 반영
            buy_cond = (buy_qty > 0) and (n > 0) and (day_close <= buy_limit)
            sell_cond = (sell_qty > 0) and (n > 0) and (day_close >= sell_limit)
            buy_exec_price = min(buy_limit, day_close)
            sell_exec_price = max(sell_limit, day_close)

        if buy_cond:
            actual_buy_value = round(buy_qty * buy_exec_price, 2)
            if actual_buy_value <= c:
                if not use_const:
                    b = round(b + (actual_buy_value * 0.10), 2)
                c = round(c - actual_buy_value, 2)
                n = round(n + buy_qty, 4)
                buy_fills += 1
        elif sell_cond:
            actual_sell_value = round(sell_qty * sell_exec_price, 2)
            health_before = min(1.0, max(0.0, c / b)) if b > 0 else 0.0
            income = actual_sell_value * 0.50 * health_before if health_before >= 0.50 else 0.0
            retained = max(0.0, actual_sell_value - income)
            c = round(c + retained, 2)
            n = round(n - sell_qty, 4)
            sell_fills += 1

        total_val = c + (n * day_close)
        equity_curve.append(total_val)

    peak = equity_curve[0] if equity_curve else 0.0
    max_dd_pct = 0.0
    for val in equity_curve:
        if val > peak:
            peak = val
        if peak > 0:
            dd = ((val - peak) / peak) * 100.0
            if dd < max_dd_pct:
                max_dd_pct = dd

    final_close = float(df["Close"].iloc[-1])
    total_asset = round(c + (n * final_close), 2)
    health_pct = round(min(1.0, max(0.0, c / b)) * 100.0, 1) if b > 0 else 0.0

    return {
        "atr_period": atr_period,
        "mode": mode.upper(),
        "buy_mult": cfg["buy_atr_mult"],
        "sell_mult": cfg["sell_atr_mult"],
        "mult_m": cfg["multiplier_m"],
        "buy_fills": buy_fills,
        "sell_fills": sell_fills,
        "final_n": round(n, 4),
        "final_c": round(c, 2),
        "health_pct": health_pct,
        "max_dd_pct": round(max_dd_pct, 2),
        "total_asset": total_asset,
    }


def pick_top_pick_index(results: list[dict[str, float | int | str]]) -> int | None:
    if not results:
        return None
    # 1순위: 최종 총자산(높을수록 유리), 2순위: MDD(0에 가까울수록 유리), 3순위: 현금건강도 H(높을수록 유리)
    best_idx = max(
        range(len(results)),
        key=lambda idx: (
            float(results[idx]["total_asset"]),
            float(results[idx]["max_dd_pct"]),
            float(results[idx]["health_pct"]),
        ),
    )
    return best_idx


def format_result_line(r: dict[str, float | int | str], is_top_pick: bool) -> str:
    badge = " [★ TOP1]" if is_top_pick else ""
    line = (
        f"ATR:{r['atr_period']:2d} | {r['mode']:5s} | "
        f"매수승수:{r['buy_mult']} 매도승수:{r['sell_mult']} | "
        f"매수:{r['buy_fills']}회 매도:{r['sell_fills']}회 | "
        f"MDD:{r['max_dd_pct']}% | 종료N:{r['final_n']} 종료C:${r['final_c']:,.2f} "
        f"H:{r['health_pct']}% | 총자산:${r['total_asset']:,.2f}{badge}"
    )
    if is_top_pick:
        return f"{ANSI_BOLD}{line}{ANSI_RESET}"
    return line


def main() -> None:
    state, cfg = load_state_and_config()
    df = fetch_soxl_data(
        ticker=str(cfg["ticker"]),
        period=str(cfg["lookback_period"]),
        atr_periods=ATR_PERIODS,
    )

    results = []
    for p in ATR_PERIODS:
        results.append(simulate_mode(df, state, cfg, atr_period=p, mode="limit"))
        results.append(simulate_mode(df, state, cfg, atr_period=p, mode="loc"))

    top_idx = pick_top_pick_index(results)

    print(
        f"[{cfg['ticker']}] 기간: {df.index[0].date()} ~ {df.index[-1].date()} "
        f"({len(df)}거래일, {cfg['lookback_period']}, ATR={list(ATR_PERIODS)}, M={cfg['multiplier_m']})"
    )
    print("-" * 112)
    for idx, r in enumerate(results):
        print(format_result_line(r, is_top_pick=(idx == top_idx)))


if __name__ == "__main__":
    main()