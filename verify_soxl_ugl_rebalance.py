"""SOXL + UGL 50:50 리밸런싱 검증 스크립트 (최근 6년 국면별 MDD·회복기간·거래비용·시작일 민감도)."""

from __future__ import annotations

import argparse
from datetime import date, timedelta
from typing import Any

import numpy as np
import pandas as pd
import yfinance as yf


def fetch_close_series(ticker: str, start_date: date, end_date: date) -> pd.Series:
    """지정 기간의 일간 종가 시리즈를 조회한다."""
    df = yf.download(
        tickers=ticker,
        start=start_date.isoformat(),
        end=(end_date + timedelta(days=1)).isoformat(),
        interval="1d",
        auto_adjust=True,
        progress=False,
        threads=False,
    )
    if df is None or df.empty:
        hist = yf.Ticker(ticker).history(
            start=start_date.isoformat(),
            end=(end_date + timedelta(days=1)).isoformat(),
            interval="1d",
            auto_adjust=True,
        )
        df = hist if hist is not None else pd.DataFrame()

    if df.empty:
        raise RuntimeError(f"{ticker} 데이터를 불러오지 못했습니다.")

    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)

    series = df["Close"].astype(float).dropna().copy()
    series.index = pd.to_datetime(series.index).tz_localize(None)
    series = series[~series.index.duplicated(keep="last")].sort_index()
    return series


def simulate_rebalance(
    px_a: pd.Series,
    px_b: pd.Series,
    initial_capital: float = 100_000.0,
    weight_a: float = 0.5,
    mode: str = "daily",
    fee_bps: float = 0.0,
) -> pd.DataFrame:
    """두 자산의 포트폴리오 시뮬레이션을 수행한다.

    mode:
      - "daily": 매 거래일 종가 기준 목표 비중 리밸런싱
      - "monthly": 월초(첫 거래일) 기준 목표 비중 리밸런싱
      - "none": 초기 1회 매수 후 리밸런싱 없음(Buy & Hold)
    """
    aligned = pd.DataFrame({"A": px_a, "B": px_b}).dropna().sort_index()
    if aligned.empty:
        raise RuntimeError("공통 거래일 데이터가 없습니다.")

    weight_b = 1.0 - weight_a
    fee_rate = max(0.0, fee_bps) / 10_000.0

    dates = aligned.index
    a_vals = aligned["A"].to_numpy(dtype=float)
    b_vals = aligned["B"].to_numpy(dtype=float)

    n = len(dates)
    equity = np.zeros(n, dtype=float)
    w_a_hist = np.zeros(n, dtype=float)
    rebalanced_flags = np.zeros(n, dtype=bool)
    turnover_hist = np.zeros(n, dtype=float)
    cum_fee_hist = np.zeros(n, dtype=float)

    init_fee = initial_capital * fee_rate
    net_init = max(0.0, initial_capital - init_fee)
    shares_a = (net_init * weight_a) / a_vals[0]
    shares_b = (net_init * weight_b) / b_vals[0]
    equity[0] = shares_a * a_vals[0] + shares_b * b_vals[0]
    w_a_hist[0] = (shares_a * a_vals[0]) / equity[0] if equity[0] > 0 else weight_a
    turnover_hist[0] = initial_capital
    cum_fee_hist[0] = init_fee

    for i in range(1, n):
        curr_a = shares_a * a_vals[i]
        curr_b = shares_b * b_vals[i]
        total_before = curr_a + curr_b

        do_rebal = False
        if mode == "daily":
            do_rebal = True
        elif mode == "monthly":
            do_rebal = (dates[i].year, dates[i].month) != (dates[i - 1].year, dates[i - 1].month)
        elif mode == "none":
            do_rebal = False
        else:
            raise ValueError(f"지원하지 않는 mode입니다: {mode}")

        if do_rebal and total_before > 0:
            target_a = total_before * weight_a
            target_b = total_before * weight_b
            traded_notional = abs(target_a - curr_a) + abs(target_b - curr_b)
            fee = traded_notional * fee_rate
            total_after = max(0.0, total_before - fee)

            shares_a = (total_after * weight_a) / a_vals[i]
            shares_b = (total_after * weight_b) / b_vals[i]
            equity[i] = total_after
            rebalanced_flags[i] = True
            turnover_hist[i] = traded_notional
            cum_fee_hist[i] = cum_fee_hist[i - 1] + fee
        else:
            equity[i] = total_before
            cum_fee_hist[i] = cum_fee_hist[i - 1]

        w_a_hist[i] = ((shares_a * a_vals[i]) / equity[i]) if equity[i] > 0 else 0.0

    out = pd.DataFrame(
        {
            "equity": equity,
            "weight_a": w_a_hist,
            "rebalanced": rebalanced_flags,
            "turnover": turnover_hist,
            "cum_fee": cum_fee_hist,
        },
        index=dates,
    )
    out["peak"] = out["equity"].cummax()
    out["drawdown"] = (out["equity"] / out["peak"]) - 1.0
    out["daily_ret"] = out["equity"].pct_change().fillna(0.0)
    return out


def compute_max_drawdown_info(eq: pd.Series) -> dict[str, Any]:
    """전체 및 회복 기간 기준 최대낙폭(MDD) 통계를 계산한다."""
    peak = eq.cummax()
    dd = (eq / peak) - 1.0
    trough_dt = dd.idxmin()
    max_dd = float(dd.loc[trough_dt])
    peak_dt = eq.loc[:trough_dt].idxmax()

    post_trough = eq.loc[trough_dt:]
    peak_val = float(eq.loc[peak_dt])
    recovered = post_trough[post_trough >= peak_val]

    if not recovered.empty:
        recovery_dt: pd.Timestamp | None = recovered.index[0]
        recovery_days = int((recovery_dt - peak_dt).days)
    else:
        recovery_dt = None
        recovery_days = None

    return {
        "max_dd": max_dd,
        "peak_date": peak_dt.strftime("%Y-%m-%d"),
        "trough_date": trough_dt.strftime("%Y-%m-%d"),
        "recovery_date": recovery_dt.strftime("%Y-%m-%d") if recovery_dt is not None else "미회복",
        "recovery_days_from_peak": recovery_days,
    }


def summarize_metrics(sim: pd.DataFrame, label: str) -> dict[str, Any]:
    """전체 기간 성과 요약을 생성한다."""
    eq = sim["equity"]
    start_val = float(eq.iloc[0])
    end_val = float(eq.iloc[-1])
    total_ret = (end_val / start_val) - 1.0

    days = max(1, (eq.index[-1] - eq.index[0]).days)
    years = days / 365.25
    cagr = ((end_val / start_val) ** (1.0 / years) - 1.0) if end_val > 0 and years > 0 else -1.0

    ann_vol = float(sim["daily_ret"].std(ddof=1) * np.sqrt(252))
    mdd_info = compute_max_drawdown_info(eq)

    return {
        "전략": label,
        "최종자산($)": round(end_val, 2),
        "누적수익률(%)": round(total_ret * 100.0, 2),
        "CAGR(%)": round(cagr * 100.0, 2),
        "연환산변동성(%)": round(ann_vol * 100.0, 2),
        "MDD(%)": round(mdd_info["max_dd"] * 100.0, 2),
        "고점일": mdd_info["peak_date"],
        "저점일": mdd_info["trough_date"],
        "고점회복일": mdd_info["recovery_date"],
        "고점대비회복일수": mdd_info["recovery_days_from_peak"],
        "리밸런싱횟수": int(sim["rebalanced"].sum()),
        "누적비용($)": round(float(sim["cum_fee"].iloc[-1]), 2),
    }


def regime_breakdown(sims: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """연도/국면별 수익률과 구간 내 MDD를 비교한다."""
    regimes: list[tuple[str, str, str]] = [
        ("2021 (상승/과열)", "2021-01-01", "2021-12-31"),
        ("2022 (하락장)", "2022-01-01", "2022-12-31"),
        ("2023 (반등장)", "2023-01-01", "2023-12-31"),
        ("2024 (조정/금강세)", "2024-01-01", "2024-12-31"),
        ("2025 (반등/금강세)", "2025-01-01", "2025-12-31"),
        ("2026 (변동성/조정)", "2026-01-01", "2026-12-31"),
    ]

    rows: list[dict[str, Any]] = []
    for r_name, s_str, e_str in regimes:
        row: dict[str, Any] = {"국면": r_name}
        for label, df in sims.items():
            sub = df.loc[s_str:e_str, "equity"]
            if len(sub) < 2:
                row[f"{label} 수익률(%)"] = None
                row[f"{label} 구간MDD(%)"] = None
                continue
            ret = (float(sub.iloc[-1]) / float(sub.iloc[0]) - 1.0) * 100.0
            sub_dd = ((sub / sub.cummax()) - 1.0).min() * 100.0
            row[f"{label} 수익률(%)"] = round(ret, 2)
            row[f"{label} 구간MDD(%)"] = round(float(sub_dd), 2)
        rows.append(row)

    return pd.DataFrame(rows)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="SOXL + UGL 50:50 리밸런싱 검증기")
    parser.add_argument("--ticker-a", default="SOXL", help="자산 A 티커 (기본: SOXL)")
    parser.add_argument("--ticker-b", default="UGL", help="자산 B 티커 (기본: UGL)")
    parser.add_argument("--weight-a", type=float, default=0.50, help="자산 A 목표 비중 (기본: 0.50)")
    parser.add_argument("--years", type=int, default=6, help="검증 연수 (기본: 6)")
    parser.add_argument("--start-date", default="", help="직접 시작일 지정 YYYY-MM-DD (선택)")
    parser.add_argument("--capital", type=float, default=100_000.0, help="초기 자본금 (기본: 100000)")
    parser.add_argument("--fee-bps", type=float, default=5.0, help="거래비용 bps (기본: 5 = 0.05 pct)")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    end_dt = date.today()
    if args.start_date:
        start_dt = date.fromisoformat(args.start_date)
    else:
        start_dt = end_dt - timedelta(days=int(round(args.years * 365.25)))

    px_a = fetch_close_series(args.ticker_a.upper(), start_dt, end_dt)
    px_b = fetch_close_series(args.ticker_b.upper(), start_dt, end_dt)

    sim_daily = simulate_rebalance(
        px_a, px_b, initial_capital=args.capital, weight_a=args.weight_a, mode="daily", fee_bps=args.fee_bps
    )
    sim_monthly = simulate_rebalance(
        px_a, px_b, initial_capital=args.capital, weight_a=args.weight_a, mode="monthly", fee_bps=args.fee_bps
    )
    sim_bh = simulate_rebalance(
        px_a, px_b, initial_capital=args.capital, weight_a=args.weight_a, mode="none", fee_bps=args.fee_bps
    )

    sims = {
        f"일간 {int(args.weight_a*100)}/{int((1-args.weight_a)*100)}": sim_daily,
        f"월간 {int(args.weight_a*100)}/{int((1-args.weight_a)*100)}": sim_monthly,
        f"무리밸런싱 {int(args.weight_a*100)}/{int((1-args.weight_a)*100)}": sim_bh,
    }

    summary_df = pd.DataFrame([summarize_metrics(df, lbl) for lbl, df in sims.items()])
    regime_df = regime_breakdown(sims)

    actual_start = sims[next(iter(sims))].index[0].strftime("%Y-%m-%d")
    actual_end = sims[next(iter(sims))].index[-1].strftime("%Y-%m-%d")

    print(f"=== {args.ticker_a.upper()} + {args.ticker_b.upper()} 검증 기간: {actual_start} ~ {actual_end} (비용: {args.fee_bps} bps) ===")
    print("\n[전체 기간 요약]")
    print(summary_df.to_string(index=False))
    print("\n[연도/국면별 수익률 및 구간 MDD]")
    print(regime_df.to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
