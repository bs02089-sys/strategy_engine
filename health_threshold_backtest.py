"""SOXL 현금건강도(H) 임계치 6년 검증 스크립트 (equity_curve MDD 반영)."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from atr_core_rules import (
    HEALTH_FULL_BUY,
    STATE_FILE_PATH,
    attach_wilder_atr,
    compute_order_levels,
    fetch_ohlc,
    load_state_and_config,
)

DEFAULT_THRESHOLDS = (0.25, 0.30, 0.35, 0.40, 0.45, 0.50)


def calc_mdd_pct(equity_curve: np.ndarray) -> float:
    """일별 총자산(equity_curve) 배열에서 전고점 대비 최대낙폭(%)을 계산한다."""
    if len(equity_curve) == 0:
        return 0.0
    running_peak = np.maximum.accumulate(equity_curve)
    drawdowns = np.where(running_peak > 0, (running_peak - equity_curve) / running_peak, 0.0)
    return float(np.max(drawdowns) * 100.0)


def simulate_threshold(
    df: pd.DataFrame,
    base_state: dict[str, Any],
    base_cfg: dict[str, Any],
    threshold: float,
) -> dict[str, Any]:
    """단일 현금건강도 임계치에 대해 6년 일별 LOC 체결 및 현금건강도 경로를 시뮬레이션한다."""
    cfg = dict(base_cfg)
    cfg["health_threshold"] = float(threshold)

    baseline_b = float(base_state["baseline"])
    shares_n = int(base_state["shares"])
    cash_c = float(base_state["operating_cash"])

    start_close = float(df.iloc[0]["Close"])
    initial_equity = cash_c + shares_n * start_close

    equity_curve = np.zeros(len(df), dtype=float)
    health_curve = np.zeros(len(df), dtype=float)
    throttled_days = 0

    for i, row in enumerate(df.itertuples()):
        close_px = float(row.Close)
        low_px = float(row.Low)
        high_px = float(row.High)
        atr_val = float(row.ATR)

        current_health = (cash_c / baseline_b) if baseline_b > 0 else 1.0
        health_curve[i] = current_health
        if current_health < threshold:
            throttled_days += 1

        if i > 0 and np.isfinite(atr_val) and atr_val > 0:
            plan = compute_order_levels(
                baseline=baseline_b,
                shares=shares_n,
                cash=cash_c,
                ref_close=close_px,
                ref_atr=atr_val,
                cfg=cfg,
            )

            # 임계치(threshold)가 기본 0.35와 다를 경우 매수 예산을 임계치 비율에 맞춰 스케일 조정
            if threshold > 0 and abs(threshold - HEALTH_FULL_BUY) > 1e-9:
                bm_adj = min(1.0, max(0.0, current_health) / threshold)
                adj_buy_budget = round(float(plan["tx_size"]) * bm_adj, 2)
                raw_buy_limit = float(plan.get("buy_limit", 0.0))
                if raw_buy_limit > 0:
                    raw_qty = int(np.floor(adj_buy_budget / raw_buy_limit))
                    affordable = int(np.floor(max(0.0, cash_c) / raw_buy_limit))
                    plan["buy_qty"] = max(0, min(raw_qty, affordable))
                    plan["buy_amount"] = round(plan["buy_qty"] * raw_buy_limit, 2)

            if int(plan.get("day_one_qty", 0)) > 0:
                buy_qty = int(plan["day_one_qty"])
                cost = buy_qty * close_px
                if buy_qty > 0 and cost <= cash_c:
                    cash_c -= cost
                    shares_n += buy_qty
            else:
                buy_qty = int(plan.get("buy_qty", 0))
                buy_limit = float(plan.get("buy_limit", 0.0))
                if buy_qty > 0 and buy_limit > 0 and (close_px <= buy_limit or low_px <= buy_limit):
                    exec_px = min(close_px, buy_limit)
                    actual_qty = min(buy_qty, int(cash_c // exec_px))
                    if actual_qty > 0:
                        cash_c -= actual_qty * exec_px
                        shares_n += actual_qty

                sell_qty = int(plan.get("sell_qty", 0))
                sell_limit = float(plan.get("sell_limit", 0.0))
                if sell_qty > 0 and sell_limit > 0 and (close_px >= sell_limit or high_px >= sell_limit):
                    exec_px = max(close_px, sell_limit)
                    actual_qty = min(sell_qty, shares_n)
                    if actual_qty > 0:
                        cash_c += actual_qty * exec_px
                        shares_n -= actual_qty

        equity_curve[i] = cash_c + shares_n * close_px

    final_equity = float(equity_curve[-1])
    min_health_pct = float(np.min(health_curve) * 100.0)
    final_health_pct = float(health_curve[-1] * 100.0)
    mdd_pct = calc_mdd_pct(equity_curve)
    total_return_pct = ((final_equity - initial_equity) / initial_equity * 100.0) if initial_equity > 0 else 0.0

    return {
        "threshold_pct": round(threshold * 100.0, 1),
        "min_health_pct": round(min_health_pct, 2),
        "throttled_days": int(throttled_days),
        "mdd_pct": round(mdd_pct, 2),
        "total_return_pct": round(total_return_pct, 2),
        "final_health_pct": round(final_health_pct, 2),
        "final_cash": round(cash_c, 2),
        "final_shares": int(shares_n),
    }


def run_backtest(
    state_file: Path,
    thresholds: tuple[float, ...],
    lookback_override: str | None = "6y",
) -> pd.DataFrame:
    state, cfg = load_state_and_config(state_file)
    lookback = lookback_override or cfg.get("lookback_period", "6y")
    raw_df = fetch_ohlc(cfg["ticker"], lookback)
    atr_df = attach_wilder_atr(raw_df, cfg["atr_period"]).dropna(subset=["ATR"])

    results = [simulate_threshold(atr_df, state, cfg, th) for th in thresholds]
    result_df = pd.DataFrame(results)

    sorted_df = result_df.sort_values(
        by=["min_health_pct", "throttled_days", "mdd_pct", "total_return_pct"],
        ascending=[False, True, True, False],
    ).reset_index(drop=True)
    sorted_df.insert(0, "rank", sorted_df.index + 1)
    return sorted_df


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="SOXL 현금건강도 임계치 6년 검증기")
    parser.add_argument(
        "--state-file",
        type=Path,
        default=STATE_FILE_PATH,
        help="포트폴리오 상태 JSON 경로 (기본값: soxl_portfolio_state.json)",
    )
    parser.add_argument(
        "--period",
        type=str,
        default="6y",
        help="OHLC 조회 기간 (기본값: 6y)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    df = run_backtest(args.state_file, DEFAULT_THRESHOLDS, args.period)

    display_df = df.rename(
        columns={
            "rank": "순위",
            "threshold_pct": "임계치(%)",
            "min_health_pct": "1.현금방어(최저H%)",
            "throttled_days": "축소일수",
            "mdd_pct": "2.MDD(%)",
            "total_return_pct": "3.수익률(%)",
            "final_health_pct": "종료H(%)",
            "final_cash": "종료현금($)",
            "final_shares": "종료수량(주)",
        }
    )
    print(display_df.to_string(index=False))


if __name__ == "__main__":
    main()