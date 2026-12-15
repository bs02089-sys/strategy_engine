"""SOXL/TQQQ ATR14 LOC 주문 계획 계산 및 디스코드 알림 스크립트."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib import error, request
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

from soxl_core_rules import (
    DEFAULT_ATR_PERIOD,
    DEFAULT_B_RAISE_PCT,
    DEFAULT_HYBRID_KEEP_RAISED_B,
    DEFAULT_HYBRID_MAX_RAISES,
    DEFAULT_HYBRID_MIN_HEALTH,
    ENV_FILE_PATH,
    FILL_LABELS,
    STATE_FILE_PATH,
    attach_wilder_atr,
    compute_order_levels,
    fetch_ohlc,
    load_dotenv,
    parse_fill_mode,
)

WEBHOOK_ENV_KEYS = (
    "DISCORD_WEBHOOK",
    "DISCORD_WEBHOOK_URL",
    "SOXL_DISCORD_WEBHOOK_URL",
)

DISCORD_MAX_CHARS = 1950

DEFAULT_STRATEGY_CONFIG: dict[str, Any] = {
    "lookback_period": "2y",
    "atr_period": DEFAULT_ATR_PERIOD,
    "buy_atr_mult": 3.0,
    "sell_atr_mult": 1.5,
    "multiplier_m": 0.5,
    "use_constant_baseline": True,
    "baseline_target": 0.0,
    "b_raise_pct": DEFAULT_B_RAISE_PCT,
    "hybrid_keep_raised_b": DEFAULT_HYBRID_KEEP_RAISED_B,
    "hybrid_min_health": DEFAULT_HYBRID_MIN_HEALTH,
    "hybrid_max_raises": DEFAULT_HYBRID_MAX_RAISES,
    "fill_mode": "loc",
}


def _read_env_key_from_file(env_path: Path, target_key: str) -> str:
    """지정된 .env 파일에서 target_key 값을 직접 읽는다."""
    if not env_path.exists():
        return ""

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        if key.strip() == target_key:
            return val.strip().strip('"').strip("'")
    return ""


def resolve_webhook_url(state_file: Path = STATE_FILE_PATH) -> str:
    """환경변수 또는 .env / 로컬 설정 파일에서 디스코드 웹훅 URL을 찾는다."""
    candidate_env_files = [
        ENV_FILE_PATH,
        Path(__file__).resolve().parent / ".env",
        state_file.resolve().parent / ".env",
    ]

    for env_key in WEBHOOK_ENV_KEYS:
        for env_path in candidate_env_files:
            file_val = _read_env_key_from_file(env_path, env_key)
            if file_val:
                return file_val

        env_val = os.environ.get(env_key, "").strip()
        if env_val:
            return env_val

    script_dir = Path(__file__).resolve().parent
    candidate_files = [
        Path("discord_webhook.txt"),
        script_dir / "discord_webhook.txt",
        Path("webhook.json"),
        script_dir / "webhook.json",
    ]

    for file_path in candidate_files:
        if not file_path.exists():
            continue
        raw_text = file_path.read_text(encoding="utf-8").strip()
        if not raw_text:
            continue
        if file_path.suffix == ".json":
            data = json.loads(raw_text)
            if isinstance(data, dict):
                for k in ("discord_webhook", "discord_webhook_url", "webhook_url", "url"):
                    if isinstance(data.get(k), str) and data[k].strip():
                        return data[k].strip()
        else:
            first_line = raw_text.splitlines()[0].strip()
            if first_line:
                return first_line

    return ""


def _build_cfg(ticker: str, raw_cfg: dict[str, Any] | None) -> dict[str, Any]:
    merged = dict(DEFAULT_STRATEGY_CONFIG)
    if isinstance(raw_cfg, dict):
        merged.update(raw_cfg)

    atr_period = int(merged.get("atr_period", DEFAULT_ATR_PERIOD))
    if atr_period <= 0:
        raise ValueError(f"atr_period 는 1 이상의 정수여야 합니다: {atr_period}")

    use_constant = bool(merged.get("use_constant_baseline", True))
    cfg: dict[str, Any] = {
        "ticker": ticker.strip().upper(),
        "lookback_period": str(merged.get("lookback_period", "2y")),
        "atr_period": atr_period,
        "buy_atr_mult": float(merged["buy_atr_mult"]),
        "sell_atr_mult": float(merged["sell_atr_mult"]),
        "multiplier_m": float(merged["multiplier_m"]),
        "use_constant_baseline": use_constant,
        "baseline_target": float(merged.get("baseline_target", 0.0)),
        "b_raise_pct": float(merged.get("b_raise_pct", DEFAULT_B_RAISE_PCT)),
        "hybrid_keep_raised_b": bool(
            merged.get("hybrid_keep_raised_b", DEFAULT_HYBRID_KEEP_RAISED_B)
        ),
        "hybrid_min_health": float(merged.get("hybrid_min_health", DEFAULT_HYBRID_MIN_HEALTH)),
        "hybrid_max_raises": int(merged.get("hybrid_max_raises", DEFAULT_HYBRID_MAX_RAISES)),
        "fill_mode": parse_fill_mode(merged.get("execution_mode", merged.get("fill_mode", "loc"))),
    }
    cfg["baseline_mode"] = "constant" if cfg["use_constant_baseline"] else "card"
    return cfg


def extract_ticker_entries(state_path: Path) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    """다중 종목 JSON에서 (ticker, pos_state, cfg) 목록을 추출한다."""
    if not state_path.exists():
        raise FileNotFoundError(f"상태 파일을 찾을 수 없습니다: {state_path}")

    load_dotenv(ENV_FILE_PATH)
    raw = json.loads(state_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("상태 JSON 최상위는 객체(dict)여야 합니다.")

    entries: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    for ticker_key, pos_data in raw.items():
        if not isinstance(pos_data, dict):
            continue
        ticker = str(ticker_key).upper()
        pos_state = {
            "ticker": ticker,
            "baseline": float(pos_data["baseline"]),
            "shares": float(pos_data["shares"]),
            "operating_cash": float(pos_data["operating_cash"]),
        }
        raw_cfg = pos_data.get("strategy_config")
        if not isinstance(raw_cfg, dict) and isinstance(raw.get("strategy_config"), dict):
            raw_cfg = raw["strategy_config"]
        cfg = _build_cfg(ticker, raw_cfg)
        entries.append((ticker, pos_state, cfg))

    if not entries:
        raise ValueError("상태 JSON에서 유효한 종목 데이터를 찾지 못했습니다.")
    return entries


def _expected_us_close_date(now_kst: datetime | None = None) -> date:
    """KST 기준 직전 미국 증시 마감일(월~금)을 반환한다."""
    kst_now = now_kst or datetime.now(ZoneInfo("Asia/Seoul"))
    us_now = kst_now.astimezone(ZoneInfo("America/New_York"))
    target_date = us_now.date()

    if us_now.hour < 16:
        target_date -= timedelta(days=1)

    while target_date.weekday() >= 5:
        target_date -= timedelta(days=1)

    return target_date


def _fetch_ticker_history_fallback(ticker: str) -> pd.DataFrame:
    """Ticker.history로 최근 10일 일봉을 조회해 누락된 최신 봉을 보완한다."""
    hist = yf.Ticker(ticker).history(period="10d", interval="1d", auto_adjust=True)
    if hist is None or hist.empty:
        return pd.DataFrame()

    required_cols = ["Open", "High", "Low", "Close"]
    if any(col not in hist.columns for col in required_cols):
        return pd.DataFrame()

    df = hist[required_cols].dropna().copy()
    if getattr(df.index, "tz", None) is not None:
        df.index = df.index.tz_localize(None)
    df.index = pd.to_datetime(df.index).normalize()
    df = df[df["Close"].astype(float) > 0].copy()
    return df.sort_index()


def _normalize_ohlc_index(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    if getattr(out.index, "tz", None) is not None:
        out.index = out.index.tz_localize(None)
    out.index = pd.to_datetime(out.index).normalize()
    return out.sort_index()


def _load_atr_with_fresh_check(ticker: str, cfg: dict[str, Any]) -> tuple[pd.DataFrame, date]:
    """일봉을 불러와 ATR을 계산하고, 예상 마감일과 실제 봉 날짜를 반환한다."""
    raw_df = _normalize_ohlc_index(fetch_ohlc(ticker, cfg["lookback_period"]))
    expected_date = _expected_us_close_date()

    last_dt = raw_df.index[-1].date() if not raw_df.empty else None
    if last_dt is None or last_dt < expected_date:
        fallback_df = _fetch_ticker_history_fallback(ticker)
        if not fallback_df.empty:
            combined = pd.concat([raw_df, fallback_df])
            combined = combined[~combined.index.duplicated(keep="last")].sort_index()
            raw_df = combined

    atr_df = attach_wilder_atr(raw_df, cfg["atr_period"])
    return atr_df, expected_date


def _is_first_monday_of_month(target_date: date) -> bool:
    """매월 첫째 주 월요일(1~7일 사이의 월요일)인지 확인한다."""
    return target_date.weekday() == 0 and 1 <= target_date.day <= 7


def _ping_state_path(state_file: Path) -> Path:
    return state_file.resolve().parent / "soxl_ping_state.json"


def _load_last_ping_date(ping_file: Path) -> date | None:
    if not ping_file.exists():
        return None
    try:
        data = json.loads(ping_file.read_text(encoding="utf-8"))
        raw_dt = data.get("last_ping_date", "")
        return date.fromisoformat(str(raw_dt)[:10]) if raw_dt else None
    except Exception:
        return None


def _save_last_ping_date(ping_file: Path, ping_date: date) -> None:
    ping_file.write_text(
        json.dumps({"last_ping_date": ping_date.isoformat()}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def should_send_monthly_ping(
    today: date,
    state_file: Path,
    force_ping: bool = False,
) -> tuple[bool, Path]:
    """매월 첫째 주 월요일에 한 번만 ping을 보낼지 결정한다."""
    ping_file = _ping_state_path(state_file)
    if force_ping:
        return True, ping_file

    if not _is_first_monday_of_month(today):
        return False, ping_file

    last_ping = _load_last_ping_date(ping_file)
    if last_ping is not None and last_ping.year == today.year and last_ping.month == today.month:
        return False, ping_file

    return True, ping_file


def build_message(
    state: dict[str, Any],
    cfg: dict[str, Any],
    plan_date: str,
    ref_date: str,
    expected_date_str: str,
    ref_close: float,
    ref_atr: float,
    plan: dict[str, Any],
) -> tuple[str, float]:
    """종목별 알림 메시지와 종목 총예산을 반환한다."""
    ticker = cfg["ticker"]
    fill_label = FILL_LABELS.get(cfg["fill_mode"], str(cfg["fill_mode"]).upper())
    health_pct = plan["health"] * 100.0
    bm_pct = plan["buy_factor"] * 100.0
    atr_pct = (ref_atr / ref_close * 100.0) if ref_close > 0 else 0.0

    buy_qty = int(plan["buy_qty"])
    buy_limit = float(plan["buy_limit"])
    buy_actual_amount = round(buy_qty * buy_limit, 2)

    sell_qty = int(plan["sell_qty"])
    sell_limit = float(plan["sell_limit"])
    sell_actual_amount = round(sell_qty * sell_limit, 2)
    income_if_sold = float(plan.get("income_if_sold", 0.0))

    lines = [
        f"[{ticker} ATR{cfg['atr_period']} {fill_label} 주문 계획] ({plan_date})",
        f"- 전일 종가({ref_date}): ${ref_close:,.2f} | ATR{cfg['atr_period']}: ${ref_atr:,.2f} ({atr_pct:.2f}%)",
        f"- 보유수량(N): {int(state['shares']):,}주 | 운영현금(C): ${state['operating_cash']:,.2f}",
        f"- 기준선(B=실제 매입금액): ${plan['effective_baseline']:,.2f} | 평균가격(E): ${plan['e_price']:,.2f}",
        f"- 현금건강도(H): {health_pct:.1f}% | 매수비율(BM): {bm_pct:.1f}%",
    ]

    if plan["day_one_qty"] > 0:
        day_one_qty = int(plan["day_one_qty"])
        total_budget = round(day_one_qty * ref_close, 2)
        lines.append(
            f"- Day One 매수 제안: 시장가 ${ref_close:,.2f}({day_one_qty:,}주/${total_budget:,.2f})"
        )
    else:
        total_budget = round(buy_actual_amount + sell_actual_amount, 2)
        lines.append(
            f"- 매수 {fill_label}: ${buy_limit:,.2f}({buy_qty:,}주/${buy_actual_amount:,.2f})"
        )
        lines.append(
            f"- 매도 {fill_label}: ${sell_limit:,.2f}({sell_qty:,}주/${sell_actual_amount:,.2f}) | 예상수입: ${income_if_sold:,.2f}"
        )

    lines.append(f"- 총예산: ${total_budget:,.2f}")

    if ref_date < expected_date_str:
        lines.append(
            f"  * 참고: 기대 마감일({expected_date_str}) 봉이 아직 미반영되어 {ref_date} 종가 기준으로 계산됨"
        )

    for note in plan.get("notes", []):
        lines.append(f"  * 참고: {note}")

    return "\n".join(lines), total_budget


def send_discord_webhook(webhook_url: str, content: str, timeout: float = 10.0) -> None:
    payload = json.dumps({"content": content}, ensure_ascii=False).encode("utf-8")
    req = request.Request(
        webhook_url,
        data=payload,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "SOXL-ATR-Notifier/1.0",
        },
        method="POST",
    )
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            if resp.status not in (200, 204):
                raise RuntimeError(f"디스코드 웹훅 응답 이상: HTTP {resp.status}")
    except error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"디스코드 전송 실패 (HTTP {exc.code}): {body}") from exc
    except error.URLError as exc:
        raise RuntimeError(f"디스코드 네트워크 오류: {exc.reason}") from exc


def send_discord_messages(webhook_url: str, messages: list[str], timeout: float = 10.0) -> None:
    """여러 종목 메시지를 디스코드 2,000자 제한에 맞춰 순차 전송한다."""
    chunks: list[str] = []
    current = ""

    for msg in messages:
        candidate = msg if not current else f"{current}\n\n{msg}"
        if len(candidate) <= DISCORD_MAX_CHARS:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = msg

    if current:
        chunks.append(current)

    for chunk in chunks:
        send_discord_webhook(webhook_url, chunk, timeout=timeout)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="SOXL/TQQQ ATR14 LOC 주문 계획 알림기")
    parser.add_argument(
        "--state-file",
        type=Path,
        default=STATE_FILE_PATH,
        help="포트폴리오 상태 JSON 경로 (기본값: soxl_portfolio_state.json)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="디스코드로 발송하지 않고 콘솔에만 출력",
    )
    parser.add_argument(
        "--force-ping",
        action="store_true",
        help="날짜 조건과 무관하게 ping 메시지를 1회 테스트 발송",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    entries = extract_ticker_entries(args.state_file)
    today_kst = datetime.now(ZoneInfo("Asia/Seoul")).date()
    plan_date = today_kst.isoformat()
    messages: list[str] = []
    combined_budget = 0.0

    for ticker, state, cfg in entries:
        atr_df, expected_date = _load_atr_with_fresh_check(ticker, cfg)
        if atr_df.empty:
            raise RuntimeError(f"{ticker} ATR{cfg['atr_period']} 계산 결과가 비어 있습니다.")

        latest = atr_df.iloc[-1]
        ref_date = (
            str(atr_df.index[-1].date())
            if hasattr(atr_df.index[-1], "date")
            else str(atr_df.index[-1])[:10]
        )
        ref_close = float(latest["Close"])
        ref_atr = float(latest["ATR"])

        plan = compute_order_levels(
            baseline=state["baseline"],
            shares=state["shares"],
            cash=state["operating_cash"],
            ref_close=ref_close,
            ref_atr=ref_atr,
            cfg=cfg,
        )

        msg, total_budget = build_message(
            state,
            cfg,
            plan_date,
            ref_date,
            expected_date.isoformat(),
            ref_close,
            ref_atr,
            plan,
        )
        combined_budget = round(combined_budget + total_budget, 2)
        messages.append(msg)
        print(msg)
        print("-" * 50)

    if len(entries) > 1:
        summary_line = f"📌통합예산: ${combined_budget:,.2f}"
        messages[-1] = f"{messages[-1]}\n{summary_line}"
        print(summary_line)

    send_ping, ping_file = should_send_monthly_ping(
        today=today_kst,
        state_file=args.state_file,
        force_ping=args.force_ping,
    )
    ping_msg = f"🏓 ping ({plan_date} - 매월 첫째 주 월요일 서버 활성 유지)"

    if send_ping:
        messages.append(ping_msg)
        print(ping_msg)

    if args.dry_run:
        print("\n[--dry-run] 디스코드 발송을 건너뛰었습니다.")
        return

    webhook_url = resolve_webhook_url(args.state_file)
    if not webhook_url:
        print(
            "\n[안내] 디스코드 웹훅 URL을 찾지 못했습니다. "
            ".env에 DISCORD_WEBHOOK 값을 확인해 주세요."
        )
        return

    send_discord_messages(webhook_url, messages)
    if send_ping:
        _save_last_ping_date(ping_file, today_kst)
    print("\n디스코드 알림을 전송했습니다.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[오류] {exc}", file=sys.stderr)
        sys.exit(1)