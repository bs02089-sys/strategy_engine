"""
SOXL 롤링 σ 윈도우별 지정가 체결 빈도 안정성 백테스트 + 코어 포지션 수익률 시뮬레이션

[1] 체결 빈도 백테스트
- 매 거래일 종가 C_t 에서 지정가를 건다고 가정하고, 다음 HORIZON 거래일 동안
  고가/저가가 지정가에 닿았는지(체결 여부)를 본다.
    z_sell = ln(최고가 / C_t) / σ_t      (매도가 = C_t * exp(+k σ_t) 에 닿으려면 z_sell >= k)
    z_buy  = -ln(최저가 / C_t) / σ_t     (매수가 = C_t * exp(-k σ_t) 에 닿으려면 z_buy  >= k)
- 목표 체결 빈도가 p 이면, 필요한 배수 k 는 z 분포의 (1-p) 분위수이다.
- 윈도우별로 그 k 를 썼을 때 체결률이 시기·변동성 구간에 따라 얼마나 일정한지 비교한다.

[2] 코어 포지션 시뮬레이션 (SIM_WINDOW 윈도우 기준, 게시자 설명을 단순화한 해석)
- 시작: 자본의 STOCK_FRACTION 을 SOXL 에 투입, 나머지는 현금. 그 금액이 '목표 금액'.
- 매일 종가에 σ 기반 지정가를 갱신하고, 다음 거래일 시가/고가/저가로 체결을 판정한다.
- 매도: 체결되면 평가액 중 목표 금액 초과분을 판다. (목표 이하면 매도 없음)
- 매수: 체결되면 목표 대비 부족분의 BUY_FRAC 만큼 현금으로 산다. (현금 한도 내)
- 목표 금액 방식 비교
    · 고정 목표: 목표 금액을 처음 값으로 계속 유지
    · 재설정 N일: N거래일마다 목표 금액을 '그 시점 총자산 x STOCK_FRACTION' 으로 갱신
- 각 전략 옆에 '동일 평균 비중 리밸런싱' 벤치마크 두 가지를 둔다.
    전략의 평균 주식 비중을 목표 비중으로 삼아 SOXL/현금 비중을 유지하는 단순 규칙이다.
    · 임계값 방식: 비중이 목표 ±BAND(절대 %p)를 벗어나는 날 목표 비중으로 되돌림
    · 월간 방식: BENCH_CAL_DAYS 거래일마다 목표 비중으로 되돌림
    전략 수익이 '노출을 낮게 유지한 효과'인지 '지정가 매매 효과'인지 가르는 용도이다.
- k 를 전체 표본에서 구한 결과(표본내)와 전반부로 구해 후반부에 적용한 결과(표본외)를 모두 낸다.

사용법
    pip install yfinance pandas numpy
    python soxl_window_backtest.py
"""

import numpy as np
import pandas as pd
import yfinance as yf

# ====================== 설정 ======================
TICKER = "SOXL"
WINDOWS = (10, 20, 60)      # 체결 빈도 안정성을 비교할 σ 윈도우 (거래일)
HORIZON = 1                 # 체결 빈도 분석용 주문 유효 기간 (거래일). 매일 갱신이면 1

# (매도 평균 N거래일에 1회, 매수 평균 M거래일에 1회) 목표 체결 빈도
# 주문이 매일 갱신되므로 체결률 p ≈ 1/N 으로 근사한다.
TARGETS = [(5, 60), (10, 120)]

# --- 시뮬레이션 설정 ---
SIM_WINDOW = 60             # 시뮬레이션에 쓸 σ 윈도우 (WINDOWS 안에 있어야 함)
RESET_DAYS_LIST = (21, 63, 252)   # 목표 금액 재설정 주기 (거래일): 월/분기/연
INITIAL_CAPITAL = 10_000.0  # 초기 자본($)
STOCK_FRACTION = 0.5        # 초기 SOXL 비중 = 목표 금액 비율 (게시자 예시: 5천/1만)
SELL_FRAC = 1.0             # 목표 초과분 중 매도 비율
BUY_FRAC = 0.4              # 목표 대비 부족분 중 매수 비율 (게시자 예시에서 약 40% 로 추정)
FEE_BPS = 5.0               # 편도 거래비용(bp)
CASH_YIELD = 0.0            # 현금 연 이자율 (0 이면 무이자)
BAND = 0.05                # 벤치마크 임계값: 목표 비중 ± 5%p (절대값)
BENCH_CAL_DAYS = 21         # 벤치마크 달력 방식 주기 (거래일, 약 1개월)

OUT_CSV = "soxl_window_backtest_results.csv"
SIM_CSV = "soxl_simulation_results.csv"
# ==================================================


def load_prices() -> pd.DataFrame:
    df = yf.download(
        TICKER, period="max", interval="1d", auto_adjust=False, progress=False
    )
    if df.empty:
        raise ValueError("데이터 조회 실패")
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df = df[["Open", "High", "Low", "Close"]].dropna().astype(float)
    df.index = pd.DatetimeIndex(df.index).tz_localize(None)
    return df


def rolling_sigma(df: pd.DataFrame, window: int) -> pd.Series:
    log_close = pd.Series(np.log(df["Close"].to_numpy()), index=df.index)
    return log_close.diff().rolling(window).std()


def build_z(df: pd.DataFrame, window: int, horizon: int) -> pd.DataFrame:
    """윈도우별 z_sell, z_buy, σ 를 계산한다 (미래 정보 미사용: σ 는 t일 종가까지)."""
    close = df["Close"]
    sigma = rolling_sigma(df, window)

    # t+1 ~ t+horizon 거래일 동안의 최고가/최저가
    hi = pd.concat(
        [df["High"].shift(-i) for i in range(1, horizon + 1)], axis=1
    ).max(axis=1, skipna=False)
    lo = pd.concat(
        [df["Low"].shift(-i) for i in range(1, horizon + 1)], axis=1
    ).min(axis=1, skipna=False)

    return pd.DataFrame(
        {
            "z_sell": np.log(hi / close) / sigma,
            "z_buy": -np.log(lo / close) / sigma,
            "sigma": sigma,
        }
    )


def fit_k(zs: pd.Series, zb: pd.Series, p_sell: float, p_buy: float):
    """목표 체결률에 해당하는 배수 k (z 분포의 (1-p) 분위수)."""
    return float(zs.quantile(1 - p_sell)), float(zb.quantile(1 - p_buy))


def evaluate(z: dict, sigma_ref: pd.Series, p_sell: float, p_buy: float) -> pd.DataFrame:
    """윈도우별 배수와 안정성 지표를 계산한다. 모든 윈도우가 같은 표본을 쓴다."""
    idx = sigma_ref.index
    half = idx[len(idx) // 2]
    regime = pd.qcut(sigma_ref, 3, labels=["저변동", "중변동", "고변동"])
    rows = []

    for w, d in z.items():
        zs, zb = d["z_sell"], d["z_buy"]

        ks, kb = fit_k(zs, zb, p_sell, p_buy)
        hit_s, hit_b = zs >= ks, zb >= kb

        ys = hit_s.groupby(hit_s.index.year).mean()
        yb = hit_b.groupby(hit_b.index.year).mean()

        rs = hit_s.groupby(regime, observed=True).mean()
        rb = hit_b.groupby(regime, observed=True).mean()

        first, second = zs.index < half, zs.index >= half
        ks_in, kb_in = fit_k(zs[first], zb[first], p_sell, p_buy)
        oos_s = float((zs[second] >= ks_in).mean())
        oos_b = float((zb[second] >= kb_in).mean())

        score = np.mean(
            [
                ys.std() / p_sell,
                yb.std() / p_buy,
                (rs.max() - rs.min()) / p_sell,
                (rb.max() - rb.min()) / p_buy,
                abs(oos_s - p_sell) / p_sell,
                abs(oos_b - p_buy) / p_buy,
            ]
        )

        rows.append(
            {
                "윈도우": w,
                "매도 k(σ)": round(ks, 2),
                "매수 k(σ)": round(kb, 2),
                "연도별 매도율 표준편차(%)": round(ys.std() * 100, 2),
                "연도별 매수율 표준편차(%)": round(yb.std() * 100, 2),
                "구간별 매도율 차(%p)": round((rs.max() - rs.min()) * 100, 2),
                "구간별 매수율 차(%p)": round((rb.max() - rb.min()) * 100, 2),
                "표본외 매도율(%)": round(oos_s * 100, 2),
                "표본외 매수율(%)": round(oos_b * 100, 2),
                "불안정 점수(낮을수록 좋음)": round(float(score), 3),
            }
        )

    return pd.DataFrame(rows).set_index("윈도우")


# ---------------------- 시뮬레이션 ----------------------

def _equity_stats(eq: pd.Series) -> dict:
    years = (len(eq) - 1) / 252
    final = float(eq.iloc[-1])
    cagr = (final / INITIAL_CAPITAL) ** (1 / years) - 1 if years > 0 and final > 0 else np.nan
    mdd = float((eq / eq.cummax() - 1).min())
    return {"최종자산($)": round(final, 0), "연환산(%)": round(cagr * 100, 1), "MDD(%)": round(mdd * 100, 1)}


def simulate(
    px: pd.DataFrame, sigma: np.ndarray, ks: float, kb: float, reset_days: int | None = None
) -> tuple[dict, float]:
    """
    코어 포지션 시뮬레이션. t일 종가에 주문을 내고 t+1일 시가/고가/저가로 체결을 판정한다.
    reset_days 가 있으면 그 주기마다 목표 금액을 (총자산 x STOCK_FRACTION)으로 갱신한다.
    반환: (성과 지표, 평균 주식 비중)
    """
    o, h, l, c = (px[x].to_numpy() for x in ("Open", "High", "Low", "Close"))
    n = len(c)
    fee = FEE_BPS / 10_000
    daily_yield = (1 + CASH_YIELD) ** (1 / 252) - 1

    target = INITIAL_CAPITAL * STOCK_FRACTION
    cash = INITIAL_CAPITAL - target
    shares = target / (c[0] * (1 + fee))

    equity = np.empty(n)
    cash_w = np.empty(n)
    equity[0] = cash + shares * c[0]
    cash_w[0] = cash / equity[0]
    n_sell = n_buy = both = 0

    for t in range(n - 1):
        if reset_days and t > 0 and t % reset_days == 0:
            target = STOCK_FRACTION * equity[t]

        s = sigma[t]
        sell_lim = c[t] * np.exp(ks * s)
        buy_lim = c[t] * np.exp(-kb * s)
        sell_hit = h[t + 1] >= sell_lim
        buy_hit = l[t + 1] <= buy_lim

        events = []
        if sell_hit:
            events.append(("S", max(sell_lim, o[t + 1])))   # 갭 상승이면 시가 체결
        if buy_hit:
            events.append(("B", min(buy_lim, o[t + 1])))    # 갭 하락이면 시가 체결
        if sell_hit and buy_hit:
            both += 1
            events.sort(key=lambda e: abs(e[1] - o[t + 1]))  # 시가에 가까운 체결가부터

        for side, p in events:
            if side == "S":
                excess = shares * p - target
                if excess > 0:
                    qty = min(shares, excess * SELL_FRAC / p)
                    shares -= qty
                    cash += qty * p * (1 - fee)
                    n_sell += 1
            else:
                short = target - shares * p
                if short > 0 and cash > 1e-9:
                    amt = min(short * BUY_FRAC, cash)
                    shares += amt / (p * (1 + fee))
                    cash -= amt
                    n_buy += 1

        cash *= 1 + daily_yield
        equity[t + 1] = cash + shares * c[t + 1]
        cash_w[t + 1] = cash / equity[t + 1]

    eq = pd.Series(equity, index=px.index)
    avg_stock_w = 1.0 - float(cash_w.mean())
    res = _equity_stats(eq)
    res.update(
        {
            "매도횟수": n_sell,
            "매수횟수": n_buy,
            "동일일 양방향": both,
            "평균주식비중(%)": round(avg_stock_w * 100, 1),
            "현금소진일(%)": round(float((cash_w < 0.02).mean()) * 100, 1),
        }
    )
    return res, avg_stock_w


def buy_and_hold(px: pd.DataFrame, stock_frac: float) -> dict:
    """처음에 stock_frac 만큼 SOXL 을 사서 끝까지 보유 (나머지는 무이자 현금)."""
    c = px["Close"].to_numpy()
    fee = FEE_BPS / 10_000
    shares = INITIAL_CAPITAL * stock_frac / (c[0] * (1 + fee))
    cash = INITIAL_CAPITAL * (1 - stock_frac)
    eq = pd.Series(cash + shares * c, index=px.index)
    return _equity_stats(eq)


def rebalanced_benchmark(px: pd.DataFrame, target_w: float, mode: str) -> tuple[dict, int]:
    """
    SOXL 목표 비중 target_w 를 유지하는 단순 벤치마크 (종가 기준 리밸런싱).
    mode="band": |현재 비중 - 목표| > BAND 인 날 목표 비중으로 되돌림
    mode="calendar": BENCH_CAL_DAYS 거래일마다 목표 비중으로 되돌림
    반환: (성과 지표, 리밸런싱 횟수)
    """
    c = px["Close"].to_numpy()
    n = len(c)
    fee = FEE_BPS / 10_000
    daily_yield = (1 + CASH_YIELD) ** (1 / 252) - 1

    cash = INITIAL_CAPITAL * (1 - target_w)
    shares = INITIAL_CAPITAL * target_w / (c[0] * (1 + fee))
    equity = np.empty(n)
    equity[0] = cash + shares * c[0]
    n_reb = 0

    for t in range(1, n):
        cash *= 1 + daily_yield
        stock_val = shares * c[t]
        eq = cash + stock_val
        w = stock_val / eq
        if mode == "band":
            trigger = abs(w - target_w) > BAND
        else:
            trigger = t % BENCH_CAL_DAYS == 0

        if trigger:
            diff = target_w * eq - stock_val
            if diff > 1e-9:
                diff = min(diff, cash)
                shares += diff / (c[t] * (1 + fee))
                cash -= diff
                n_reb += 1
            elif diff < -1e-9:
                shares -= -diff / c[t]
                cash += -diff * (1 - fee)
                n_reb += 1
            eq = cash + shares * c[t]
        equity[t] = eq

    return _equity_stats(pd.Series(equity, index=px.index)), n_reb


def run_simulation(df: pd.DataFrame, z: dict, common: pd.Index, p_sell: float, p_buy: float) -> pd.DataFrame:
    if SIM_WINDOW not in z:
        raise ValueError("SIM_WINDOW 는 WINDOWS 안에 있어야 합니다.")
    half = common[len(common) // 2]
    slices = {
        "전체(표본내 k)": (common[0], None),
        "후반부(표본외 k)": (half, common[common < half]),
    }
    sigma_all = rolling_sigma(df, SIM_WINDOW)
    variants: list[tuple[str, int | None]] = [("고정목표", None)]
    variants += [(f"재설정{d}일", d) for d in RESET_DAYS_LIST]

    rows = []
    for label, (start, fit_idx) in slices.items():
        px = df.loc[start:]
        zw = z[SIM_WINDOW]
        fit = zw if fit_idx is None else zw.loc[fit_idx]
        ks, kb = fit_k(fit["z_sell"], fit["z_buy"], p_sell, p_buy)
        sigma = sigma_all.loc[start:].to_numpy()

        for name, d in variants:
            r, avg_w = simulate(px, sigma, ks, kb, d)
            b_band, n_band = rebalanced_benchmark(px, avg_w, "band")
            b_cal, n_cal = rebalanced_benchmark(px, avg_w, "calendar")
            rows.append(
                {
                    "구간": label,
                    "전략": f"코어σ{SIM_WINDOW} {name}",
                    "매도k": round(ks, 2),
                    "매수k": round(kb, 2),
                    **r,
                    "임계±5%p 연환산(%)": b_band["연환산(%)"],
                    "임계±5%p MDD(%)": b_band["MDD(%)"],
                    "임계 리밸런싱횟수": n_band,
                    "월간 연환산(%)": b_cal["연환산(%)"],
                    "월간 MDD(%)": b_cal["MDD(%)"],
                    "월간 리밸런싱횟수": n_cal,
                    "초과수익_임계(%p)": round(r["연환산(%)"] - b_band["연환산(%)"], 1),
                    "초과수익_월간(%p)": round(r["연환산(%)"] - b_cal["연환산(%)"], 1),
                }
            )
        for name, frac in (("B&H SOXL 100%", 1.0), (f"B&H SOXL {STOCK_FRACTION:.0%}+현금", STOCK_FRACTION)):
            rows.append({"구간": label, "전략": name, **buy_and_hold(px, frac)})
    return pd.DataFrame(rows)


def run(df: pd.DataFrame):
    z_all = {w: build_z(df, w, HORIZON) for w in WINDOWS}

    common = z_all[WINDOWS[0]].dropna().index
    for w in WINDOWS[1:]:
        common = common.intersection(z_all[w].dropna().index)
    z = {w: d.loc[common] for w, d in z_all.items()}
    sigma_ref = z[max(WINDOWS)]["sigma"]

    print(f"{TICKER} 표본: {common[0].date()} ~ {common[-1].date()} ({len(common)}거래일)")
    print(f"주문 유효 기간(체결 빈도 분석): {HORIZON}거래일\n")

    freq_results: list[pd.DataFrame] = []
    sim_results: list[pd.DataFrame] = []
    for n_sell, n_buy in TARGETS:
        p_sell, p_buy = 1 / n_sell, 1 / n_buy
        tag = f"{n_sell}일,{n_buy}일"
        print("=" * 78)
        print(f"목표: 매도 평균 {n_sell}거래일에 1회 ({p_sell:.1%}), "
              f"매수 평균 {n_buy}거래일에 1회 ({p_buy:.1%})")
        print("=" * 78)

        res = evaluate(z, sigma_ref, p_sell, p_buy)
        print("[1] 체결 빈도 안정성")
        print(res.T.to_string())
        best = res["불안정 점수(낮을수록 좋음)"].idxmin()
        print(f"→ 체결 빈도가 가장 안정적인 윈도우: {best}일\n")
        res = res.reset_index()
        res.insert(0, "목표(매도,매수)", tag)
        freq_results.append(res)

        print(f"[2] 코어 포지션 시뮬레이션 (σ {SIM_WINDOW}일, 초기 ${INITIAL_CAPITAL:,.0f}, "
              f"SOXL {STOCK_FRACTION:.0%}, 매수비율 {BUY_FRAC:.0%}, 비용 {FEE_BPS:g}bp)")
        sim = run_simulation(df, z, common, p_sell, p_buy)
        print(sim.to_string(index=False))
        print()
        sim.insert(0, "목표(매도,매수)", tag)
        sim_results.append(sim)

    return pd.concat(freq_results, ignore_index=True), pd.concat(sim_results, ignore_index=True)


def main():
    df = load_prices()
    freq, sim = run(df)
    freq.to_csv(OUT_CSV, index=False, encoding="utf-8-sig")
    sim.to_csv(SIM_CSV, index=False, encoding="utf-8-sig")
    print(f"결과 저장: {OUT_CSV}, {SIM_CSV}")
    print("※ 과거 데이터 기반 통계이며 미래를 보장하지 않습니다. 세금·배당·슬리피지 미반영. 투자 자문이 아닙니다.")


if __name__ == "__main__":
    main()