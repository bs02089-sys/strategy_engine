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
DEFAULT_ATR_PERIOD = 20
COMPARE_ATR_PERIODS = (20, 14)
EXECUTION_MODE = "LOC"
DEFAULT_B_RAISE_PCT = 0.10

# 하이브리드 디테일 기본값
DEFAULT_HYBRID_KEEP_RAISED_B = True   # True: 상향된 B 유지, False: 매도 체결 시 고정 기준선(baseline_target)으로 복귀
DEFAULT_HYBRID_MIN_HEALTH = 0.50      # 현금건강도(C/B) 50% 미만이면 B 상향 보류 (0.0이면 미적용)
DEFAULT_HYBRID_MAX_RAISES = 5         # 0이면 무제한, 양수면 최대 상향 횟수 제한

# 가중균등 점수 배점 (4개 항목 각 25점씩 총 100점)
WEIGHT_MDD_DEFENSE = 25.0
WEIGHT_FINAL_ASSET = 25.0
WEIGHT_CASH_HEALTH = 25.0
WEIGHT_MIN_CASH = 25.0


def _clamp(val: float, low: float, high: float) -> float:
    return max(low, min(high, val))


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

    atr_period = int(strat.get("atr_period", DEFAULT_ATR_PERIOD))
    if atr_period == 14 and DEFAULT_ATR_PERIOD == 20:
        atr_period = DEFAULT_ATR_PERIOD

    cfg = {
        "ticker": str(strat["ticker"]),
        "lookback_period": str(strat["lookback_period"]),
        "atr_period": atr_period,
        "execution_mode": EXECUTION_MODE,
        "buy_atr_mult": float(opt_target["buy_atr_mult"]),
        "sell_atr_mult": float(opt_target["sell_atr_mult"]),
        "multiplier_m": float(opt_target["multiplier_m"]),
        "baseline_target": float(opt_target["baseline_target"]),
        "b_raise_pct": float(opt_target.get("b_raise_pct", DEFAULT_B_RAISE_PCT)),
        "hybrid_keep_raised_b": bool(
            opt_target.get("hybrid_keep_raised_b", DEFAULT_HYBRID_KEEP_RAISED_B)
        ),
        "hybrid_min_health": float(
            opt_target.get("hybrid_min_health", DEFAULT_HYBRID_MIN_HEALTH)
        ),
        "hybrid_max_raises": int(
            opt_target.get("hybrid_max_raises", DEFAULT_HYBRID_MAX_RAISES)
        ),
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
    mode: str,
) -> dict[str, float | int]:
    buy_mult = float(cfg["buy_atr_mult"])
    sell_mult = float(cfg["sell_atr_mult"])
    mult_m = float(cfg["multiplier_m"])

    effective_baseline = float(cfg["baseline_target"]) if mode == "constant" else baseline_b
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


def apply_baseline_update_after_fill(
    mode: str,
    b: float,
    c: float,
    base_target_b: float,
    consecutive_buys: int,
    b_raises: int,
    event: str,
    cfg: dict,
) -> tuple[float, int, int, int]:
    raise_pct = float(cfg.get("b_raise_pct", DEFAULT_B_RAISE_PCT))
    keep_raised = bool(cfg.get("hybrid_keep_raised_b", DEFAULT_HYBRID_KEEP_RAISED_B))
    min_health = float(cfg.get("hybrid_min_health", DEFAULT_HYBRID_MIN_HEALTH))
    max_raises = int(cfg.get("hybrid_max_raises", DEFAULT_HYBRID_MAX_RAISES))
    signal_count = 0

    if event == "buy":
        consecutive_buys += 1
        if mode == "every_buy":
            b = round(b * (1.0 + raise_pct), 2)
            consecutive_buys = 0
            b_raises += 1
            signal_count = 1
        elif mode in ("streak_3_buy", "hybrid_3buy") and consecutive_buys >= 3:
            curr_health = (c / b) if b > 0 else 0.0
            can_raise_by_count = (max_raises <= 0) or (b_raises < max_raises)
            can_raise_by_health = (mode != "hybrid_3buy") or (curr_health >= min_health)

            if can_raise_by_count and can_raise_by_health:
                b = round(b * (1.0 + raise_pct), 2)
                b_raises += 1
                signal_count = 1
            consecutive_buys = 0

    elif event == "sell":
        consecutive_buys = 0
        if mode == "hybrid_3buy" and not keep_raised:
            b = round(base_target_b, 2)

    return b, consecutive_buys, b_raises, signal_count


def simulate_combo(
    df: pd.DataFrame,
    state: dict,
    cfg: dict,
    atr_period: int,
    mode: str,
    mode_label: str,
) -> dict[str, object]:
    base_target_b = float(cfg["baseline_target"])
    if mode in ("constant", "hybrid_3buy"):
        b = base_target_b
    else:
        b = float(state["baseline_b"])

    n = int(state["shares_n"])
    init_c = float(state["operating_cash_c"])
    c = init_c

    buy_fills = 0
    sell_fills = 0
    consecutive_buys = 0
    b_raises = 0
    streak_signals = 0

    init_asset = c + (n * float(df["Close"].iloc[0]))
    peak_asset = init_asset
    max_asset = init_asset
    min_asset = init_asset
    min_cash = c
    max_dd_pct = 0.0

    for i in range(1, len(df)):
        prev_close = float(df["Close"].iloc[i - 1])
        prev_atr = float(df["ATR"].iloc[i - 1])
        day_close = float(df["Close"].iloc[i])

        if n > 0 and prev_close > 0 and prev_atr > 0:
            plan = compute_order_plan(
                baseline_b=b,
                shares_n=n,
                cash_c=c,
                ref_close=prev_close,
                ref_atr=prev_atr,
                cfg=cfg,
                mode=mode,
            )
            buy_limit = float(plan["buy_limit"])
            sell_limit = float(plan["sell_limit"])
            buy_qty = int(plan["buy_qty"])
            sell_qty = int(plan["sell_qty"])

            if buy_qty > 0 and day_close <= buy_limit:
                buy_exec_price = min(buy_limit, day_close)
                actual_buy_value = round(buy_qty * buy_exec_price, 2)
                if actual_buy_value <= c:
                    c = round(c - actual_buy_value, 2)
                    n = int(n + buy_qty)
                    buy_fills += 1
                    b, consecutive_buys, b_raises, sig = apply_baseline_update_after_fill(
                        mode=mode,
                        b=b,
                        c=c,
                        base_target_b=base_target_b,
                        consecutive_buys=consecutive_buys,
                        b_raises=b_raises,
                        event="buy",
                        cfg=cfg,
                    )
                    streak_signals += sig

            elif sell_qty > 0 and day_close >= sell_limit:
                sell_exec_price = max(sell_limit, day_close)
                actual_sell_value = round(sell_qty * sell_exec_price, 2)
                health_before = min(1.0, max(0.0, c / b)) if b > 0 else 0.0
                income = actual_sell_value * 0.50 * health_before if health_before >= 0.50 else 0.0
                retained = max(0.0, actual_sell_value - income)
                c = round(c + retained, 2)
                n = int(n - sell_qty)
                sell_fills += 1
                b, consecutive_buys, b_raises, sig = apply_baseline_update_after_fill(
                    mode=mode,
                    b=b,
                    c=c,
                    base_target_b=base_target_b,
                    consecutive_buys=consecutive_buys,
                    b_raises=b_raises,
                    event="sell",
                    cfg=cfg,
                )
                streak_signals += sig

        min_cash = min(min_cash, c)
        curr_asset = c + (n * day_close)
        max_asset = max(max_asset, curr_asset)
        min_asset = min(min_asset, curr_asset)
        if curr_asset > peak_asset:
            peak_asset = curr_asset
        if peak_asset > 0:
            dd_pct = ((peak_asset - curr_asset) / peak_asset) * 100.0
            if dd_pct > max_dd_pct:
                max_dd_pct = dd_pct

    final_close = float(df["Close"].iloc[-1])
    total_asset = round(c + (n * final_close), 2)
    health_ratio = _clamp(c / b, 0.0, 1.0) if b > 0 else 0.0
    health_pct = round(health_ratio * 100.0, 1)

    # 100점 만점 가중균등 점수 계산 (4개 항목 각 25점):
    # - MDD 방어력 (25점)
    # - 최종 자산 성과 (25점)
    # - 현금건강도 H (25점)
    # - 최저현금 방어력 (25점)
    dd_pts = (1.0 - _clamp(max_dd_pct / 100.0, 0.0, 1.0)) * WEIGHT_MDD_DEFENSE
    asset_ratio = total_asset / max(1.0, init_asset)
    asset_pts = _clamp((asset_ratio - 0.5) / 1.5, 0.0, 1.0) * WEIGHT_FINAL_ASSET
    health_pts = health_ratio * WEIGHT_CASH_HEALTH
    cash_pts = _clamp(min_cash / max(1.0, init_c), 0.0, 1.0) * WEIGHT_MIN_CASH

    philosophy_score = round(_clamp(dd_pts + asset_pts + health_pts + cash_pts, 0.0, 100.0), 2)

    latest_atr = float(df["ATR"].iloc[-1])
    next_plan = compute_order_plan(
        baseline_b=b,
        shares_n=n,
        cash_c=c,
        ref_close=final_close,
        ref_atr=latest_atr,
        cfg=cfg,
        mode=mode,
    )

    return {
        "combo_title": f"ATR{atr_period} | {mode_label}",
        "atr_period": atr_period,
        "mode": mode,
        "buy_fills": buy_fills,
        "sell_fills": sell_fills,
        "b_raises": b_raises,
        "streak_signals": streak_signals,
        "final_b": round(b, 2),
        "final_n": int(n),
        "final_c": round(c, 2),
        "health_pct": health_pct,
        "total_asset": total_asset,
        "min_cash": round(min_cash, 2),
        "min_asset": round(min_asset, 2),
        "max_asset": round(max_asset, 2),
        "max_dd_pct": round(max_dd_pct, 2),
        "philosophy_score": philosophy_score,
        "next_e": next_plan["e_price"],
        "next_buy_limit": next_plan["buy_limit"],
        "next_sell_limit": next_plan["sell_limit"],
    }


def main() -> None:
    state, cfg = load_state_and_config()
    raw_df = fetch_raw_ohlc(
        ticker=str(cfg["ticker"]),
        period=str(cfg["lookback_period"]),
    )

    modes = [
        ("고정 기준선 (Constant B)", "constant"),
        ("매수마다 +10% 상향 (Every Buy)", "every_buy"),
        ("3연속 매수 시 +10% 상향 (3-Buy Streak)", "streak_3_buy"),
        ("고정B + 3연속매수(+10%) (Hybrid)", "hybrid_3buy"),
    ]

    results: list[dict[str, object]] = []
    for atr_period in COMPARE_ATR_PERIODS:
        df_atr = attach_wilder_atr(raw_df, atr_period=atr_period)
        for mode_label, mode_key in modes:
            res = simulate_combo(
                df=df_atr,
                state=state,
                cfg=cfg,
                atr_period=atr_period,
                mode=mode_key,
                mode_label=mode_label,
            )
            res["start_date"] = df_atr.index[0].date()
            res["end_date"] = df_atr.index[-1].date()
            res["bars"] = len(df_atr)
            results.append(res)

    best_score = max(float(r["philosophy_score"]) for r in results)
    best_asset = max(float(r["total_asset"]) for r in results)

    print(
        f"[{cfg['ticker']}] 가중균등(각 25점) 반영 ATR(20 vs 14) × 기준선 4종 비교 ({cfg['execution_mode']}, 기간: {cfg['lookback_period']})"
    )
    print(
        f"균등점수(100점 만점): MDD방어({WEIGHT_MDD_DEFENSE:.0f}점) + 최종자산({WEIGHT_FINAL_ASSET:.0f}점) + 현금건강도({WEIGHT_CASH_HEALTH:.0f}점) + 최저현금({WEIGHT_MIN_CASH:.0f}점)"
    )
    print(
        f"하이브리드 설정: 상향유지={cfg['hybrid_keep_raised_b']} | 최소현금건강도={cfg['hybrid_min_health']*100:.0f}% | 최대상향={cfg['hybrid_max_raises'] or '무제한'}"
    )
    print("=" * 112)

    for r in results:
        is_best_score = float(r["philosophy_score"]) == best_score
        is_best_asset = float(r["total_asset"]) == best_asset

        badges: list[str] = []
        if is_best_score:
            badges.append("★ TOP PICK (균등점수/100)")
        if is_best_asset:
            badges.append("◆ 최고최종자산")
        badge_str = f"  [{' / '.join(badges)}]" if badges else ""

        print(
            f"▶ {r['combo_title']} ({r['start_date']} ~ {r['end_date']}, {r['bars']}거래일)"
            f" | 점수: {r['philosophy_score']:.2f}/100{badge_str}"
        )
        print(
            f"  체결: 매수 {r['buy_fills']}회 | 매도 {r['sell_fills']}회 | B상향 {r['b_raises']}회 (시그널 {r['streak_signals']}회)"
            f" | 최종 B: ${r['final_b']:,.2f}"
        )
        print(
            f"  마감: 수량 {r['final_n']:,}주 | 운영현금 ${r['final_c']:,.2f}"
            f" | 현금건강도 {r['health_pct']}% | 최종자산 ${r['total_asset']:,.2f}"
        )
        print(
            f"  리스크: 최대낙폭(MDD) {r['max_dd_pct']:.2f}% | 최저현금 ${r['min_cash']:,.2f}"
            f" | 총자산 ${r['min_asset']:,.2f} ~ ${r['max_asset']:,.2f}"
        )
        print(
            f"  직후 기준가: E=${r['next_e']:,.2f} | 매수 ${r['next_buy_limit']:,.2f} / 매도 ${r['next_sell_limit']:,.2f}"
        )
        print("-" * 112)


if __name__ == "__main__":
    main()