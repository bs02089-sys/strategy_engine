import os
import json
import requests
import yfinance as yf
import pandas as pd
from dotenv import load_dotenv

load_dotenv()

DISCORD_WEBHOOK = os.environ.get("DISCORD_WEBHOOK", "").strip()

TICKERS = {
    "soxl": "SOXL",
    "sox": "^SOX",
    "spx": "^GSPC",
}


def fetch_close_series(ticker: str, period: str = "2y") -> pd.Series:
    df = yf.download(ticker, period=period, interval="1d", auto_adjust=True, progress=False)
    if df.empty:
        raise RuntimeError(f"데이터 조회 실패: {ticker}")
    close = df["Close"]
    if isinstance(close, pd.DataFrame):
        close = close.iloc[:, 0]
    return close.dropna()


def evaluate_signals() -> dict:
    soxl = fetch_close_series(TICKERS["soxl"], period="2y")
    sox = fetch_close_series(TICKERS["sox"], period="2y")
    spx = fetch_close_series(TICKERS["spx"], period="2y")

    common_idx = soxl.index.intersection(sox.index).intersection(spx.index)
    soxl = soxl.loc[common_idx]
    sox = sox.loc[common_idx]
    spx = spx.loc[common_idx]

    if len(common_idx) < 205:
        raise RuntimeError("200일 이동평균 계산을 위한 데이터가 부족합니다.")

    sox_ma200 = sox.rolling(200).mean().iloc[-1]
    spx_ma200 = spx.rolling(200).mean().iloc[-1]

    sox_last = float(sox.iloc[-1])
    spx_last = float(spx.iloc[-1])
    soxl_last = float(soxl.iloc[-1])

    sox_above_200 = sox_last > float(sox_ma200)
    sox_disparity = (sox_last - float(sox_ma200)) / float(sox_ma200)
    spx_disparity = (spx_last - float(spx_ma200)) / float(spx_ma200)
    sox_stronger_than_spx = sox_disparity > spx_disparity

    soxl_daily_ret = soxl.pct_change().dropna()
    avg_abs_move_20d = float(soxl_daily_ret.tail(20).abs().mean()) * 100.0

    soxl_low_vol_buy = avg_abs_move_20d < 5.0
    soxl_high_vol_sell = avg_abs_move_20d > 10.0

    soxl_5d_ret = float((soxl.iloc[-1] / soxl.iloc[-6] - 1.0) * 100.0)
    soxl_1d_ret = float(soxl_daily_ret.iloc[-1] * 100.0)
    crash_sell = (soxl_5d_ret <= -30.0) or (soxl_1d_ret <= -15.0)

    buy_conds = {
        "SOX > 200MA": sox_above_200,
        "SOX 이격도 > SPX 이격도": sox_stronger_than_spx,
        "SOXL 20일 평균등락폭 < 5%": soxl_low_vol_buy,
    }
    sell_conds = {
        "SOX < 200MA": not sox_above_200,
        "SOXL 20일 평균등락폭 > 10%": soxl_high_vol_sell,
        "SOXL 급락충격(5일 -30% / 1일 -15%)": crash_sell,
    }

    is_sell = any(sell_conds.values())
    is_buy = (not is_sell) and all(buy_conds.values())

    if is_sell:
        action = "🔴 매도 신호 (현금화)"
    elif is_buy:
        action = "🟢 매수 신호 (진입)"
    else:
        action = "⚪ 관망 / 홀딩 유지"

    return {
        "date": common_idx[-1].strftime("%Y-%m-%d"),
        "action": action,
        "soxl_price": soxl_last,
        "sox_price": sox_last,
        "sox_ma200": float(sox_ma200),
        "sox_disp_pct": sox_disparity * 100.0,
        "spx_disp_pct": spx_disparity * 100.0,
        "avg_abs_move_20d": avg_abs_move_20d,
        "soxl_1d_ret": soxl_1d_ret,
        "soxl_5d_ret": soxl_5d_ret,
        "buy_conds": buy_conds,
        "sell_conds": sell_conds,
    }


def send_discord_notification(res: dict) -> None:
    if not DISCORD_WEBHOOK:
        print("DISCORD_WEBHOOK이 설정되지 않아 콘솔 출력만 수행합니다.")
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return

    buy_lines = "\n".join(
        [f"{'✅' if v else '❌'} {k}" for k, v in res["buy_conds"].items()]
    )
    sell_lines = "\n".join(
        [f"{'🚨' if v else '➖'} {k}" for k, v in res["sell_conds"].items()]
    )

    color = (
        0x2ECC71
        if "매수" in res["action"]
        else (0xE74C3C if "매도" in res["action"] else 0x95A5A6)
    )

    payload = {
        "embeds": [
            {
                "title": f"SOXL 일별 신호 리포트 ({res['date']})",
                "description": f"**최종 판정: {res['action']}**",
                "color": color,
                "fields": [
                    {
                        "name": "핵심 지표",
                        "value": (
                            f"• SOXL 종가: `${res['soxl_price']:.2f}` "
                            f"(1일: `{res['soxl_1d_ret']:+.2f}%`, 5일: `{res['soxl_5d_ret']:+.2f}%`)\n"
                            f"• SOX 종가 / 200MA: `{res['sox_price']:.2f}` / `{res['sox_ma200']:.2f}`\n"
                            f"• 200MA 이격도: SOX `{res['sox_disp_pct']:+.2f}%` vs SPX `{res['spx_disp_pct']:+.2f}%`\n"
                            f"• SOXL 20일 일평균 등락폭: `{res['avg_abs_move_20d']:.2f}%`"
                        ),
                        "inline": False,
                    },
                    {
                        "name": "매수 조건 (3개 모두 충족 시 매수)",
                        "value": buy_lines,
                        "inline": True,
                    },
                    {
                        "name": "매도 조건 (1개 충족 시 매도)",
                        "value": sell_lines,
                        "inline": True,
                    },
                ],
            }
        ]
    }

    resp = requests.post(DISCORD_WEBHOOK, json=payload, timeout=15)
    resp.raise_for_status()


def main():
    result = evaluate_signals()
    send_discord_notification(result)


if __name__ == "__main__":
    main()