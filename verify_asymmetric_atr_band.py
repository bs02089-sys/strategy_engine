import argparse
import numpy as np
import pandas as pd
import yfinance as yf


def calc_atr14(df: pd.DataFrame) -> pd.Series:
    high = df["High"]
    low = df["Low"]
    prev_close = df["Close"].shift(1)
    tr = pd.concat(
        [high - low, (high - prev_close).abs(), (low - prev_close).abs()],
        axis=1,
    ).max(axis=1)
    return tr.rolling(14).mean()


def load_price_df(ticker: str, start: str, end: str) -> pd.DataFrame:
    df = yf.download(
        ticker,
        start=start,
        end=end,
        progress=False,
        auto_adjust=True,
    )
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df["ATR14"] = calc_atr14(df)
    return df.dropna().copy()


def run_backtest(
    df: pd.DataFrame,
    mode: str,
    initial_capital: float = 100_000.0,
    target_cash_ratio: float = 0.5,
    base_m: float = 0.50,
    buy_frac: float = 0.10,
    sell_frac: float = 0.10,
    fee_bps: float = 5.0,
    slippage_bps: float = 10.0,
    tax_rate: float = 0.22,
    clamp_low: float = 0.5,
    clamp_high: float = 1.8,
    ocr_target_mode: str = "atr_ratio",
    normal_atr_window: int = 252,
) -> tuple[dict, pd.DataFrame]:
    fee_rate = fee_bps / 10_000.0
    slip_rate = slippage_bps / 10_000.0

    # 초기 50:50 시작 (운영현금 + 주식)
    first_close = float(df["Close"].iloc[0])
    base_target_cash = initial_capital * target_cash_ratio
    cash = base_target_cash
    shares = int((initial_capital - base_target_cash) // first_close)
    cash += (initial_capital - base_target_cash) - (shares * first_close)

    # 기준선(B): 실투자 기준금액(초기 주식 매입액 기준)
    basis = shares * first_close
    total_withdrawn = 0.0
    total_fees = 0.0
    total_slippage = 0.0
    total_tax = 0.0
    buy_fills = 0
    sell_fills = 0
    buy_prices = []
    sell_prices = []
    min_health = 999.0

    normal_atr_series = df["ATR14"].rolling(normal_atr_window, min_periods=20).median()
    normal_atr_arr = normal_atr_series.to_numpy(dtype=float)

    equity_curve = []
    account_curve = []
    shadow_rows = []

    for i, (dt, row) in enumerate(df.iterrows()):
        close = float(row["Close"])
        atr = float(row["ATR14"])
        if np.isnan(atr) or atr <= 0:
            acct_now = cash + shares * close
            eq_now = acct_now + total_withdrawn
            equity_curve.append(eq_now)
            account_curve.append(acct_now)
            shadow_rows.append(
                {
                    "date": dt.strftime("%Y-%m-%d"),
                    "close": close,
                    "center": np.nan,
                    "health_pct": np.nan,
                    "h_buy_mult": np.nan,
                    "h_sell_mult": np.nan,
                    "buy_limit": np.nan,
                    "sell_limit": np.nan,
                    "action": "SKIP",
                    "acct_equity": acct_now,
                    "withdrawn_cum": total_withdrawn,
                }
            )
            continue

        # 균형가 E = B / N (보유수량 0이면 현재 종가 사용)
        center = (basis / shares) if shares > 0 else close

        # EB 방식의 ATR 연동 목표 현금(OCR target) 및 건강도 계산
        normal_val = normal_atr_arr[i]
        normal_atr = float(normal_val) if not np.isnan(normal_val) else atr
        atr_ratio = atr / normal_atr if normal_atr > 0 else 1.0

        if ocr_target_mode == "atr_ratio":
            target_cash = base_target_cash * atr_ratio
        elif ocr_target_mode == "fixed":
            target_cash = base_target_cash
        else:
            raise ValueError(f"Unknown ocr_target_mode: {ocr_target_mode}")

        health_raw = cash / target_cash if target_cash > 0 else 1.0
        health_raw = max(health_raw, 1e-4)
        min_health = min(min_health, health_raw)

        base_band = atr * base_m

        if mode == "symmetric":
            h_buy = 1.0
            h_sell = 1.0
        elif mode == "asymmetric_raw":
            h_buy = 1.0 / health_raw
            h_sell = health_raw
        elif mode == "asymmetric_clamped":
            h_buy = float(np.clip(1.0 / health_raw, clamp_low, clamp_high))
            h_sell = float(np.clip(health_raw, clamp_low, clamp_high))
        else:
            raise ValueError(f"Unknown mode: {mode}")

        buy_band = base_band * h_buy
        sell_band = base_band * h_sell
        buy_limit = center - buy_band
        sell_limit = center + sell_band

        action = "HOLD"

        # LOC 체결 가정: 종가 + 슬리피지 기준
        # 1) 매수
        if close <= buy_limit and cash > close:
            eff_buy_frac = buy_frac * (0.5 if health_raw < 0.35 else 1.0)
            exec_price = close * (1.0 + slip_rate)
            budget = cash * eff_buy_frac
            qty = int(budget // exec_price)
            if qty > 0:
                notional = qty * exec_price
                slip_cost = qty * (exec_price - close)
                fee = notional * fee_rate
                if cash >= notional + fee:
                    cash -= notional + fee
                    basis += notional
                    shares += qty
                    total_fees += fee
                    total_slippage += slip_cost
                    buy_fills += 1
                    buy_prices.append(exec_price)
                    action = "BUY"

        # 2) 매도
        elif close >= sell_limit and shares > 0:
            qty = max(1, int(shares * sell_frac))
            qty = min(qty, shares)
            exec_price = close * (1.0 - slip_rate)
            proceeds = qty * exec_price
            slip_cost = qty * (close - exec_price)
            fee = proceeds * fee_rate
            avg_cost = basis / shares if shares > 0 else exec_price

            realized_profit = (exec_price - avg_cost) * qty
            tax = max(0.0, realized_profit) * tax_rate
            net = proceeds - fee - tax

            # 인출 규칙 고정: H >= 50%일 때만 실현이익의 30% 인출
            if health_raw >= 0.50:
                withdraw = min(max(0.0, realized_profit) * 0.30, max(0.0, net))
                total_withdrawn += withdraw
                cash += net - withdraw
            else:
                cash += net

            basis = max(0.0, basis - avg_cost * qty)
            shares -= qty
            total_fees += fee
            total_slippage += slip_cost
            total_tax += tax
            sell_fills += 1
            sell_prices.append(exec_price)
            action = "SELL"

        acct_now = cash + shares * close
        eq_now = acct_now + total_withdrawn
        equity_curve.append(eq_now)
        account_curve.append(acct_now)

        shadow_rows.append(
            {
                "date": dt.strftime("%Y-%m-%d"),
                "close": round(close, 4),
                "center": round(center, 4),
                "health_pct": round(health_raw * 100.0, 2),
                "h_buy_mult": round(h_buy, 4),
                "h_sell_mult": round(h_sell, 4),
                "buy_limit": round(buy_limit, 4),
                "sell_limit": round(sell_limit, 4),
                "action": action,
                "acct_equity": round(acct_now, 2),
                "withdrawn_cum": round(total_withdrawn, 2),
            }
        )

    eq = pd.Series(equity_curve, index=df.index)
    acct_eq = pd.Series(account_curve, index=df.index)

    total_mdd = float(((eq / eq.cummax()) - 1.0).min()) * 100.0
    acct_mdd = float(((acct_eq / acct_eq.cummax()) - 1.0).min()) * 100.0

    final_eq = float(eq.iloc[-1])
    final_acct = float(acct_eq.iloc[-1])
    total_ret = (final_eq / initial_capital - 1.0) * 100.0

    summary = {
        "모드": mode,
        "총자산(인출포함)": round(final_eq, 2),
        "계좌잔고($)": round(final_acct, 2),
        "총수익률(%)": round(total_ret, 2),
        "체감MDD(%)": round(acct_mdd, 2),
        "총MDD(%)": round(total_mdd, 2),
        "누적인출($)": round(total_withdrawn, 2),
        "매수/매도": f"{buy_fills}/{sell_fills}",
        "최저건강도(%)": round(min_health * 100.0, 2),
        "수수료($)": round(total_fees, 2),
        "슬리피지($)": round(total_slippage, 2),
        "세금($)": round(total_tax, 2),
    }
    return summary, pd.DataFrame(shadow_rows)


def build_shadow_comparison(
    sym_df: pd.DataFrame,
    asym_df: pd.DataFrame,
    clamp_low: float,
    clamp_high: float,
) -> pd.DataFrame:
    merged = sym_df.merge(
        asym_df,
        on="date",
        suffixes=("_sym", "_asym"),
        how="inner",
    )
    merged["buy_limit_diff"] = (merged["buy_limit_asym"] - merged["buy_limit_sym"]).round(4)
    merged["sell_limit_diff"] = (merged["sell_limit_asym"] - merged["sell_limit_sym"]).round(4)
    merged["health_diff_pct"] = (merged["health_pct_asym"] - merged["health_pct_sym"]).round(2)
    merged["acct_equity_diff"] = (merged["acct_equity_asym"] - merged["acct_equity_sym"]).round(2)
    merged["action_mismatch"] = merged["action_sym"] != merged["action_asym"]
    merged["clamp_hit_buy"] = np.isclose(merged["h_buy_mult_asym"], clamp_low) | np.isclose(
        merged["h_buy_mult_asym"], clamp_high
    )
    merged["clamp_hit_sell"] = np.isclose(merged["h_sell_mult_asym"], clamp_low) | np.isclose(
        merged["h_sell_mult_asym"], clamp_high
    )
    return merged


def evaluate_slice(
    df: pd.DataFrame,
    args: argparse.Namespace,
    label: str,
    save_shadow_path: str | None = None,
) -> tuple[pd.DataFrame, dict]:
    modes = ["symmetric", "asymmetric_raw", "asymmetric_clamped"]
    summaries = []
    shadow_logs = {}

    for m in modes:
        summary, log_df = run_backtest(
            df,
            mode=m,
            base_m=args.m,
            fee_bps=args.fee_bps,
            slippage_bps=args.slippage_bps,
            tax_rate=args.tax_rate,
            clamp_low=args.clamp_low,
            clamp_high=args.clamp_high,
            ocr_target_mode=args.ocr_mode,
            normal_atr_window=args.normal_atr_window,
        )
        summary["구간"] = label
        summaries.append(summary)
        shadow_logs[m] = log_df

    res_df = pd.DataFrame(summaries)
    cols = ["구간"] + [c for c in res_df.columns if c != "구간"]
    res_df = res_df[cols]

    comp_df = build_shadow_comparison(
        shadow_logs["symmetric"],
        shadow_logs["asymmetric_clamped"],
        clamp_low=args.clamp_low,
        clamp_high=args.clamp_high,
    )
    if save_shadow_path:
        comp_df.to_csv(save_shadow_path, index=False)

    sym_row = res_df[res_df["모드"] == "symmetric"].iloc[0]
    clamp_row = res_df[res_df["모드"] == "asymmetric_clamped"].iloc[0]

    buy_low_days = int(np.isclose(comp_df["h_buy_mult_asym"], args.clamp_low).sum())
    buy_high_days = int(np.isclose(comp_df["h_buy_mult_asym"], args.clamp_high).sum())
    sell_low_days = int(np.isclose(comp_df["h_sell_mult_asym"], args.clamp_low).sum())
    sell_high_days = int(np.isclose(comp_df["h_sell_mult_asym"], args.clamp_high).sum())

    meta = {
        "구간": label,
        "총자산차(clamp-sym)": round(float(clamp_row["총자산(인출포함)"] - sym_row["총자산(인출포함)"]), 2),
        "인출차(clamp-sym)": round(float(clamp_row["누적인출($)"] - sym_row["누적인출($)"]), 2),
        "체감MDD차(pt)": round(float(clamp_row["체감MDD(%)"] - sym_row["체감MDD(%)"]), 2),
        "불일치율(%)": round(float(comp_df["action_mismatch"].mean() * 100.0), 2),
        "매수클램프(L/H)": f"{buy_low_days}/{buy_high_days}",
        "매도클램프(L/H)": f"{sell_low_days}/{sell_high_days}",
    }
    return res_df, meta


def main():
    parser = argparse.ArgumentParser(description="ATR14 대칭 vs 비대칭 밴드 OOS/Walk-Forward 검증")
    parser.add_argument("--ticker", type=str, default="SOXL")
    parser.add_argument("--tickers", type=str, default="SOXL,TQQQ", help="쉼표 구분 교차 종목 목록")
    parser.add_argument("--start", type=str, default="2020-12-16")
    parser.add_argument("--end", type=str, default="2026-12-16")
    parser.add_argument("--m", type=float, default=0.50)
    parser.add_argument("--fee-bps", type=float, default=5.0)
    parser.add_argument("--slippage-bps", type=float, default=10.0)
    parser.add_argument("--tax-rate", type=float, default=0.22)
    parser.add_argument("--clamp-low", type=float, default=0.5)
    parser.add_argument("--clamp-high", type=float, default=1.8)
    parser.add_argument("--ocr-mode", type=str, default="atr_ratio", choices=["fixed", "atr_ratio"])
    parser.add_argument("--normal-atr-window", type=int, default=252)
    parser.add_argument("--shadow-out", type=str, default="shadow_compare.csv")
    parser.add_argument(
        "--walk-forward",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="전반기/후반기 분할 검증 (기본 활성, --no-walk-forward로 비활성)",
    )
    args = parser.parse_args()

    tickers = [t.strip().upper() for t in args.tickers.split(",") if t.strip()]
    if not tickers:
        tickers = [args.ticker.strip().upper()]

    oos_rows = []

    for idx, ticker in enumerate(tickers):
        df = load_price_df(ticker, args.start, args.end)
        if df.empty:
            print(f"\n[{ticker}] 데이터 없음 -> 건너뜀")
            continue

        shadow_path = args.shadow_out if idx == 0 else None
        res_df, meta = evaluate_slice(df, args, label=f"{ticker}:FULL", save_shadow_path=shadow_path)

        print(
            f"\n[{ticker} | {args.start} ~ {args.end} | m={args.m} | "
            f"fee={args.fee_bps}bps | slip={args.slippage_bps}bps | tax={args.tax_rate*100:.0f}% | "
            f"clamp={args.clamp_low}~{args.clamp_high} | ocr={args.ocr_mode}({args.normal_atr_window}d)]"
        )
        print(res_df.to_string(index=False))
        oos_rows.append({"종목": ticker, **meta})

        if args.walk_forward and len(df) >= 40:
            mid = len(df) // 2
            for part_label, part_df in [("H1", df.iloc[:mid]), ("H2", df.iloc[mid:])]:
                _, part_meta = evaluate_slice(part_df, args, label=f"{ticker}:{part_label}")
                oos_rows.append({"종목": ticker, **part_meta})

    if oos_rows:
        print("\n[과적합 점검 요약: symmetric 대비 asymmetric_clamped]")
        print(pd.DataFrame(oos_rows).to_string(index=False))


if __name__ == "__main__":
    main()
