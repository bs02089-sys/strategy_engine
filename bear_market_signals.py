# -*- coding: utf-8 -*-
"""
=============================================================
 Bear Market 7 Early Warning Signals
=============================================================

Signals (각 0~2점, 합계 0~14):
  1. Yield Curve Inversion  - T10Y2Y 역전 / 재가팔라짐          [선행]
  2. Market Breadth         - SPY vs ^NYA 괴리, RSP/SPY 상대강도  [확인]
  3. Credit Spread          - HY + IG 스프레드                    [확인]
  4. Fed Policy Cycle       - 마지막 금리 인하 후 경과 개월        [선행]
  5. Valuation Overheat     - Shiller CAPE                        [선행]
  6. Leading Indicators     - USPHCI YoY + Sahm Rule              [확인]
  7. Momentum Strategy      - SPY 200일 수익률 + 섹터 로테이션     [확인]

국면 판정 규칙은 `assess_regime()` docstring 이 단일 출처다.

Data Sources:
  - FRED      : fredgraph.csv 직접 다운로드
  - yfinance  : SPY, RSP, ^NYA, 섹터 ETF
  - CAPE      : requests(multpl.com) → shillerdata.com 엑셀(최신성 검증) → 브라우저 우회(선택) → 캐시
                어느 단계에서 왜 실패했는지가 리포트 detail 에 남는다.

Dependencies:
    pip install yfinance pandas requests xlrd openpyxl
    (선택) pip install "scrapling[fetchers]" && python -m patchright install chromium
    (선택) 환경변수 CAPE_USE_BROWSER=0 으로 브라우저 우회 단계 생략

Usage:
    python bear_market_signals.py            # 요약 리포트
    python bear_market_signals.py --verbose  # 모든 신호의 detail 출력
"""

from __future__ import annotations

import argparse
import datetime
import functools
import json
import math
import os
import re
import sys
import time
import tempfile
import warnings
from dataclasses import dataclass, field
from io import BytesIO, StringIO
from typing import Callable, Literal, Optional, cast

import pandas as pd
import requests

try:
    import yfinance as yf
except ImportError:
    print("yfinance is not installed. Please run: pip install yfinance")
    sys.exit(1)

warnings.filterwarnings("ignore")

Group = Literal["leading", "confirm"]

# ─────────────────────────────────────────────
# Constants & Thresholds
# ─────────────────────────────────────────────

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CAPE_CACHE_PATH = os.path.join(BASE_DIR, "cape_cache.json")
REPORT_PATH = os.path.join(BASE_DIR, "signal_report.json")

FRED_LOOKBACK_2Y = 365 * 2
FRED_LOOKBACK_8Y = 365 * 8
HTTP_HEADERS = {"User-Agent": "Mozilla/5.0"}


@dataclass(frozen=True)
class Thresholds:
    # CAPE
    cape_critical: float = 35.0
    cape_warning: float = 28.0
    cape_sane_range: tuple[float, float] = (5.0, 100.0)
    cape_cache_max_age_days: int = 7
    shiller_max_age_days: int = 100       # 월간 데이터 + 발표 지연
    # Credit spread (%)
    hy_warn: float = 6.0
    hy_caution: float = 4.5
    hy_widen: float = 1.5
    ig_warn: float = 2.0
    ig_widen: float = 0.5
    # Leading indicators
    activity_max_age_days: int = 120      # USPHCI: 월간 + 발표 지연 ~2개월
    sahm_trigger: float = 0.5
    sahm_elevated: float = 0.3
    # Breadth
    breadth_spy_dd: float = -0.05
    breadth_nya_dd: float = -0.10
    breadth_ratio_drop_pct: float = -2.0
    # Fed cycle (months since most recent cut)
    fed_high_risk_months: int = 12
    fed_residual_months: int = 24


TH = Thresholds()


# ─────────────────────────────────────────────
# Shared Utilities
# ─────────────────────────────────────────────

def require_finite(*values: float) -> None:
    """NaN/inf 이면 예외 — NaN 은 모든 비교를 False 로 만들어 '정상(+0)'으로 위장되기 때문."""
    if not all(math.isfinite(v) for v in values):
        raise ValueError("데이터 결측(NaN)으로 판정 불가")


def get_error_message(e: Exception, source_name: str) -> str:
    """예외를 사람이 읽을 수 있는 메시지로 변환."""
    err = str(e).lower()
    if "timeout" in err:
        return f"{source_name} server response delayed"
    if "connection" in err:
        return f"{source_name} network connection failed"
    if "결측" in err:
        return f"{source_name} 데이터 결측으로 판정 불가 (점수 미부여)"
    return f"{source_name} data sync error ({type(e).__name__}: {e})"


def atomic_write_json(path: str, data: dict) -> None:
    """같은 디렉터리의 임시 파일에 쓴 뒤 os.replace 로 원자적 교체."""
    target_dir = os.path.dirname(os.path.abspath(path)) or "."
    with tempfile.NamedTemporaryFile(
        "w", delete=False, suffix=".json", encoding="utf-8", dir=target_dir
    ) as tmp:
        json.dump(data, tmp, ensure_ascii=False, indent=2)
        tmp_path = tmp.name
    os.replace(tmp_path, path)


def fred_series(series_id: str, lookback_days: int = 365 * 5) -> pd.Series:
    """FRED csv endpoint 에서 시리즈 다운로드."""
    end = datetime.date.today()
    start = end - datetime.timedelta(days=lookback_days)
    url = (
        "https://fred.stlouisfed.org/graph/fredgraph.csv"
        f"?id={series_id}&cosd={start}&coed={end}"
    )
    resp = requests.get(url, timeout=15)
    resp.raise_for_status()
    df = pd.read_csv(StringIO(resp.text), na_values=".")
    df.columns = ["date", series_id]
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    return df.dropna().set_index("date")[series_id].astype(float)


def _close_frame(raw: Optional[pd.DataFrame]) -> pd.DataFrame:
    """yf.download 결과에서 종가 DataFrame 만 추출 (없으면 빈 DataFrame)."""
    if raw is None or raw.empty:
        return pd.DataFrame()
    if isinstance(raw.columns, pd.MultiIndex):
        data = raw["Close"] if "Close" in raw.columns.levels[0] else raw
    else:
        data = raw
    return data.to_frame() if isinstance(data, pd.Series) else data


def _empty_symbols(data: pd.DataFrame, symbols: list[str]) -> list[str]:
    """데이터가 전혀 없는(컬럼 없음 또는 전 행 NaN) 심볼 목록."""
    return [s for s in symbols if s not in data.columns or not bool(data[s].notna().any())]


def download_closes_raw(symbols: list[str], period: str, retries: int = 3) -> pd.DataFrame:
    """yfinance 종가 다운로드 (행 제거 없음). 비어 있는 심볼이 있으면 재시도한다.

    러너(Actions)에서는 특정 심볼(예: ^NYA)만 일시적으로 비어 오는 일이 있어 재시도로 흡수한다.
    """
    data = pd.DataFrame()
    last_exc: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        try:
            data = _close_frame(yf.download(symbols, period=period, progress=False))
        except Exception as exc:
            last_exc = exc
            data = pd.DataFrame()
        if not data.empty and not _empty_symbols(data, symbols):
            return data
        if attempt < retries:
            time.sleep(2 * attempt)
    if data.empty and last_exc is not None:
        raise last_exc
    return data


def complete_rows(data: pd.DataFrame, symbols: list[str]) -> pd.DataFrame:
    """지정 심볼 공통 '완성' 행만 반환한다.

    미확정(NaN) 당일 행이 .iloc[-1] 에 잡혀 '정상(+0)'으로 위장되는 것을 막는다.
    실패하면 *어느 심볼이* 비었는지 사유에 남긴다.
    """
    if data.empty:
        raise ValueError("yfinance returned no data")
    empty = _empty_symbols(data, symbols)
    if empty:
        raise ValueError(f"yfinance 데이터 없음: {', '.join(empty)}")
    cleaned = data[list(symbols)].dropna()
    if cleaned.empty:
        raise ValueError(f"yfinance 공통 거래일 없음: {', '.join(symbols)}")
    return cleaned


def download_closes(symbols: list[str], period: str) -> pd.DataFrame:
    """다운로드 + 공통 완성 행 필터 (모든 심볼이 필요한 신호용)."""
    return complete_rows(download_closes_raw(symbols, period), symbols)


# ─────────────────────────────────────────────
# Signal framework
# ─────────────────────────────────────────────

@dataclass
class SignalResult:
    name: str
    triggered: bool
    score: int                  # 0=Normal, 1=Caution, 2=Warning
    detail: str
    group: Group = "confirm"    # leading=고점 경고 / confirm=하락 진행
    data_ok: bool = True        # False = 결측/실패로 '판정 불가' (점수 0 '정상'과 구분)


@dataclass
class SignalBuilder:
    """신호 함수가 점수·메모를 누적하는 도구. 예외가 나도 그때까지의 점수는 유지된다."""
    score: int = 0
    notes: list[str] = field(default_factory=list)
    data_ok: bool = True

    def add(self, points: int, note: str) -> None:
        self.score += points
        self.notes.append(f"{note} (+{points})")

    def degrade(self, note: str) -> None:
        """판정 불가로 표시 (점수는 건드리지 않음)."""
        self.data_ok = False
        self.notes.append(note)


def signal(name: str, group: Group, label: str) -> Callable[[Callable[[SignalBuilder], None]], Callable[[], SignalResult]]:
    """신호 함수를 SignalResult 생성기로 감싼다. 예외는 data_ok=False 로 흡수한다."""
    def decorator(fn: Callable[[SignalBuilder], None]) -> Callable[[], SignalResult]:
        @functools.wraps(fn)
        def runner() -> SignalResult:
            b = SignalBuilder()
            try:
                fn(b)
            except Exception as exc:
                b.degrade(get_error_message(exc, label))
            return SignalResult(name, b.score >= 1, b.score, " | ".join(b.notes), group, b.data_ok)
        return runner
    return decorator


# ─────────────────────────────────────────────
# Signals 1-3
# ─────────────────────────────────────────────

@signal("Yield Curve Inversion", "leading", "Yield Curve")
def signal_yield_curve(b: SignalBuilder) -> None:
    s = fred_series("T10Y2Y", FRED_LOOKBACK_2Y)
    current, min_2y = s.iloc[-1], s.min()
    require_finite(current, min_2y)

    if min_2y < 0 and current > 0:
        b.add(2, f"Re-steepening in progress ({current:+.2f}%p)")
    elif current < 0:
        b.add(1, f"Inverted ({current:.2f}%p)")
    else:
        b.add(0, f"Normal ({current:+.2f}%p)")


@signal("Market Breadth", "confirm", "Market Breadth")
def signal_market_breadth(b: SignalBuilder) -> None:
    """① SPY 는 버티는데 ^NYA 가 무너지는 괴리, ② RSP/SPY 상대강도 20일 변화(집중도 리스크).

    두 하위신호는 서로 다른 심볼 쌍을 쓰므로 독립적으로 판정한다 — 한 심볼(^NYA 등)이 비어도
    다른 하위신호는 살리고, 실패한 쪽만 '판정 불가'로 표시한다.
    """
    raw = download_closes_raw(["SPY", "^NYA", "RSP"], "1y")

    try:
        pair = complete_rows(raw, ["SPY", "^NYA"])
        spy, nya = pair["SPY"], pair["^NYA"]
        spy_dd = spy.iloc[-1] / spy.max() - 1
        nya_dd = nya.iloc[-1] / nya.max() - 1
        require_finite(spy_dd, nya_dd)
        if spy_dd > TH.breadth_spy_dd and nya_dd < TH.breadth_nya_dd:
            b.add(1, "Market breadth crack detected")
        else:
            b.add(0, "Market breadth stable")
    except Exception as exc:
        b.degrade(f"SPY/^NYA 괴리 판정 불가 ({exc}) (+0)")

    try:
        pair = complete_rows(raw, ["SPY", "RSP"])
        if len(pair) < 21:
            raise ValueError("Insufficient history for RSP/SPY ratio")
        ratio_now = pair["RSP"].iloc[-1] / pair["SPY"].iloc[-1]
        ratio_before = pair["RSP"].iloc[-20] / pair["SPY"].iloc[-20]
        ratio_chg = (ratio_now / ratio_before - 1) * 100
        require_finite(ratio_chg)
        if ratio_chg < TH.breadth_ratio_drop_pct:
            b.add(1, f"Concentration risk high (RSP/SPY ratio {ratio_chg:.1f}%)")
        else:
            b.add(0, f"Market balance maintained (RSP/SPY ratio {ratio_chg:+.1f}%)")
    except Exception as exc:
        b.degrade(f"RSP/SPY 상대강도 판정 불가 ({exc}) (+0)")


def _spread_points(series: pd.Series, label: str, warn: float, widen_warn: float,
                   caution: float = float("inf")) -> tuple[int, str]:
    """HY/IG 스프레드 평가. warning/caution 모두 +1 (스프레드당 최대 1점)."""
    value = series.iloc[-1]
    widen = value - series.tail(min(63, len(series))).min()
    require_finite(value, widen)
    if value > warn or widen > widen_warn:
        return 1, f"{label} spread warning ({value:.2f}%)"
    if value > caution:
        return 1, f"{label} spread caution ({value:.2f}%)"
    return 0, f"{label} stable ({value:.2f}%)"


@signal("Credit Spread", "confirm", "Credit Spread")
def signal_credit_spread(b: SignalBuilder) -> None:
    """HY 1점 + IG 1점, 최대 2점."""
    hy = fred_series("BAMLH0A0HYM2", FRED_LOOKBACK_2Y)
    points, note = _spread_points(hy, "HY", TH.hy_warn, TH.hy_widen, TH.hy_caution)
    b.add(points, note)

    ig = fred_series("BAMLC0A0CM", FRED_LOOKBACK_2Y)
    points, note = _spread_points(ig, "IG", TH.ig_warn, TH.ig_widen)
    b.add(points, note)


# ─────────────────────────────────────────────
# Signal 4: Fed cycle
# ─────────────────────────────────────────────

@signal("Fed Policy Cycle", "leading", "Fed Cycle")
def signal_fed_cycle(b: SignalBuilder) -> None:
    """가장 최근 금리 인하(현재 완화 사이클의 시작) 이후 경과 개월로 위험을 판단."""
    s = fred_series("FEDFUNDS", FRED_LOOKBACK_8Y).resample("ME").last().dropna()

    cut_date = next((s.index[i] for i in range(len(s) - 1, 0, -1) if s.iloc[i] < s.iloc[i - 1]), None)
    if cut_date is None:
        b.add(0, "Awaiting rate cut")
        return

    months = (s.index[-1].to_period("M") - cut_date.to_period("M")).n
    when = cut_date.strftime("%Y-%m")
    if months <= TH.fed_high_risk_months:
        b.add(2, f"High risk zone: {months}m since most recent cut ({when})")
    elif months <= TH.fed_residual_months:
        b.add(1, f"Residual risk: {months}m since most recent cut ({when})")
    else:
        b.add(0, f"Safe period ({months}m since most recent cut)")


# ─────────────────────────────────────────────
# Signal 5: CAPE (requests → shillerdata.com → browser → cache)
# ─────────────────────────────────────────────
# multpl.com 은 200 이라고 성공이 아니다 — Cloudflare 챌린지 페이지가 200 으로 오기도 하므로
# 값을 파싱하기 전에 차단 여부를 먼저 판정한다. 폴백 사유는 리포트에 그대로 남긴다.

CAPE_URL = "https://www.multpl.com/shiller-pe/table/by-month"
SHILLER_PAGE_URL = "https://shillerdata.com/"
# 엑셀 링크에는 갱신마다 바뀌는 버전 식별자가 붙어 있어 페이지에서 읽어야 한다
# (Yale 의 ie_data.xls 는 2023-09 에서 멈춘 낡은 사본이라 쓰지 않는다)
SHILLER_FILE_PATTERN = re.compile(r'href="((?:https?:)?//[^"]+/ie_data\.xls[^"]*)"')
WORKBOOK_SIGNATURES = (b"PK\x03\x04", b"\xd0\xcf\x11\xe0")   # .xlsx(zip) / .xls(OLE2)
CAPE_COLUMN_FALLBACK = 12                                       # 'Data' 시트의 CAPE 열 위치
BLOCKED_STATUS_CODES = frozenset({401, 403, 407, 429, 444, 500, 502, 503, 504})
CHALLENGE_MARKERS = (
    "cType: '",
    "challenges.cloudflare.com/turnstile",
    "Just a moment",
)  # ⚠️ '__cf_chl' 은 정상 페이지에도 있어 마커로 쓰지 않는다

CapeFetch = tuple[Optional[float], Optional[str]]   # (값, 실패 사유)


def detect_block(status: int, html: str) -> Optional[str]:
    """차단/챌린지 페이지면 이유를, 아니면 None (순수 함수)."""
    if status in BLOCKED_STATUS_CODES:
        return f"HTTP {status}"
    for marker in CHALLENGE_MARKERS:
        if marker in html:
            return f"Cloudflare 챌린지 페이지 (본문에 {marker!r})"
    return None


def _in_sane_range(value: float) -> bool:
    lo, hi = TH.cape_sane_range
    return lo < value < hi


def _parse_cape(html: str) -> Optional[float]:
    m = re.search(r"Current Shiller PE Ratio is ([\d.]+)", html)
    if not m:
        return None
    value = float(m.group(1))
    return value if _in_sane_range(value) else None


def _parse_page(status: int, html: str) -> CapeFetch:
    blocked = detect_block(status, html)
    if blocked:
        return None, f"차단 ({blocked})"
    value = _parse_cape(html)
    if value is None:
        return None, "값 파싱 실패 (페이지 개편 의심)"
    return value, None


def fetch_cape_via_requests() -> CapeFetch:
    try:
        resp = requests.get(CAPE_URL, headers=HTTP_HEADERS, timeout=10)
    except Exception as exc:
        return None, f"요청 실패 ({type(exc).__name__})"
    if not resp.ok and resp.status_code not in BLOCKED_STATUS_CODES:
        return None, f"HTTP {resp.status_code}"
    return _parse_page(resp.status_code, resp.text)


def _read_workbook(content: bytes) -> pd.DataFrame:
    """엑셀 바이트를 'Data' 시트 DataFrame 으로 읽는다. 에러 페이지(HTML)를 파일로 오인하지 않는다."""
    if not content.startswith(WORKBOOK_SIGNATURES):
        raise ValueError("엑셀 파일이 아님 (에러 페이지 의심)")
    try:
        return pd.read_excel(BytesIO(content), sheet_name="Data", header=None)
    except ImportError:   # xlrd/openpyxl 없으면 calamine(financetoolkit 설치 시 함께 깔림)으로 재시도
        return pd.read_excel(BytesIO(content), sheet_name="Data", header=None, engine="calamine")


def _latest_cape_from_sheet(raw: pd.DataFrame) -> tuple[float, datetime.date, str]:
    """시트에서 가장 최근 (CAPE 값, 관측월 1일, 읽은 열 설명)을 뽑는다.

    표준 레이아웃('Date' 헤더가 8번째 행)이면 CAPE_COLUMN_FALLBACK 열을 우선 쓴다 —
    헤더 이름 'CAPE' 검색은 새 파일에서 다른 지표 열(수익률 등)에 먼저 걸려 오독한 적이 있다.
    레이아웃이 다를 때만 헤더 검색으로 내려간다.
    """
    standard = (
        len(raw) > 8
        and raw.shape[1] > CAPE_COLUMN_FALLBACK
        and str(raw.iat[7, 0]).strip() == "Date"
    )
    if standard:
        hdr_row, hdr_col = 7, CAPE_COLUMN_FALLBACK
    else:
        located = next(
            ((r, c) for r in range(min(15, len(raw))) for c in range(raw.shape[1])
             if str(raw.iat[r, c]).strip() == "CAPE"),
            None,
        )
        if located is None:
            raise ValueError("CAPE 컬럼 못 찾음 (파일 구조 변경 의심)")
        hdr_row, hdr_col = located

    body = raw.iloc[hdr_row + 1:]
    cape_s = cast(pd.Series, pd.to_numeric(body.iloc[:, hdr_col], errors="coerce"))
    date_s = cast(pd.Series, pd.to_numeric(body.iloc[:, 0], errors="coerce"))   # 2023.1 = 2023년 10월
    valid = cape_s.notna() & date_s.notna()
    if not valid.any():
        raise ValueError("CAPE 값 없음")

    d = float(date_s[valid].iloc[-1])
    year, month = int(d), max(1, min(12, round((d - int(d)) * 100)))
    label = f"열{hdr_col} 헤더 {str(raw.iat[hdr_row, hdr_col]).strip()[:20]!r}"
    return float(cape_s[valid].iloc[-1]), datetime.date(year, month, 1), label


def fetch_cape_via_shillerdata() -> CapeFetch:
    """shillerdata.com 페이지에서 ie_data.xls 링크를 찾아 최신 CAPE 를 읽는다. 낡은 파일은 실패 처리."""
    try:
        page = requests.get(SHILLER_PAGE_URL, headers=HTTP_HEADERS, timeout=30)
        page.raise_for_status()
    except Exception as exc:
        return None, f"shillerdata.com 조회 실패 ({type(exc).__name__})"

    link = SHILLER_FILE_PATTERN.search(page.text)
    if link is None:
        return None, "shillerdata.com 에서 ie_data.xls 링크 못 찾음 (사이트 개편 의심)"
    url = link.group(1)
    if not url.startswith("http"):
        url = f"https:{url}"

    try:
        resp = requests.get(url, headers=HTTP_HEADERS, timeout=120)
        resp.raise_for_status()
        value, observed, column = _latest_cape_from_sheet(_read_workbook(resp.content))
    except Exception as exc:
        return None, f"Shiller 엑셀 처리 실패 ({type(exc).__name__}: {str(exc)[:80]})"

    age_days = (datetime.date.today() - observed).days
    if age_days > TH.shiller_max_age_days:
        return None, f"Shiller 파일이 낡음 (최신 관측 {observed:%Y-%m}, {age_days}일 전)"
    if not _in_sane_range(value):
        return None, f"Shiller CAPE 값 이상 ({value:.4g}, {column})"
    return value, None


def fetch_cape_via_browser() -> CapeFetch:
    """StealthyFetcher 로 Cloudflare 우회. scrapling 은 선택 의존성이라 지연 임포트한다."""
    try:
        from scrapling.fetchers import StealthyFetcher  # type: ignore[import-not-found]
    except ImportError:
        return None, "scrapling 미설치 (우회 생략)"
    try:
        page = StealthyFetcher.fetch(
            CAPE_URL, headless=True, network_idle=True,
            solve_cloudflare=True, timeout=90_000,
        )
    except Exception as exc:
        return None, f"브라우저 실패 ({type(exc).__name__})"
    return _parse_page(page.status, page.html_content)


def cape_sources() -> list[tuple[str, Callable[[], CapeFetch]]]:
    """조회 순서. 빠른 경로 먼저, 느린 브라우저는 마지막 (CAPE_USE_BROWSER=0 이면 제외)."""
    sources: list[tuple[str, Callable[[], CapeFetch]]] = [
        ("requests", fetch_cape_via_requests),
        ("Shiller", fetch_cape_via_shillerdata),
    ]
    if os.getenv("CAPE_USE_BROWSER", "1") != "0":
        sources.append(("브라우저", fetch_cape_via_browser))
    return sources


def save_cape_cache(cape: float, source: str) -> None:
    try:
        atomic_write_json(CAPE_CACHE_PATH, {
            "cape": cape,
            "date": datetime.date.today().isoformat(),
            "source": source,
        })
    except Exception:
        pass   # 캐시 저장 실패는 치명적이지 않음


def load_cape_cache() -> Optional[tuple[float, int]]:
    """(CAPE 값, 캐시 나이[일]) 또는 None."""
    try:
        with open(CAPE_CACHE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        cached = datetime.datetime.strptime(data["date"], "%Y-%m-%d").date()
        return float(data["cape"]), (datetime.date.today() - cached).days
    except Exception:
        return None


@signal("Valuation Overheat", "leading", "Valuation")
def signal_valuation(b: SignalBuilder) -> None:
    cape: Optional[float] = None
    cache_age: Optional[int] = None
    failures: list[tuple[str, str]] = []

    for label, fetcher in cape_sources():
        value, reason = fetcher()
        if value is not None:
            cape = value
            if failures:
                why = " / ".join(f"{l}: {r}" for l, r in failures)
                b.notes.append(f"🚫 앞선 조회 실패 ({why}) → {label} 경로로 조회 성공")
            save_cape_cache(cape, label)
            break
        failures.append((label, reason or "알 수 없음"))

    if cape is None:
        reasons = " / ".join(f"{l}: {r}" for l, r in failures)
        cached = load_cape_cache()
        if cached is None:
            b.degrade(f"🚫 실시간 CAPE 조회 실패 ({reasons}) — 캐시도 없음")
            return
        cape, cache_age = cached
        b.notes.append(f"🚫 실시간 CAPE 조회 실패 ({reasons}) → {cache_age}일 전 캐시로 대체")

    if not math.isfinite(cape):
        b.degrade("CAPE 값 결측 — 판정 불가")
        return
    cape = round(cape, 2)   # 리포트 가독성 (임계값 비교에는 영향 없음)

    tag = " (cached)" if cache_age is not None else ""
    if cape >= TH.cape_critical:
        b.add(2, f"CAPE {cape} (Critical){tag}")
    elif cape >= TH.cape_warning:
        b.add(1, f"CAPE {cape} (Warning){tag}")
    else:
        b.add(0, f"CAPE {cape} (Normal){tag}")

    if cache_age is not None and cache_age > TH.cape_cache_max_age_days:
        b.degrade(
            f"⚠️ 캐시 신선도 초과 ({cache_age}일 > 기준 {TH.cape_cache_max_age_days}일) "
            f"— 값이 낡아 판정 근거로 쓸 수 없음 (판정 불가로 집계)"
        )


# ─────────────────────────────────────────────
# Signals 6-7
# ─────────────────────────────────────────────

@signal("Leading Indicators", "confirm", "Activity/Sahm")
def signal_leading_indicators(b: SignalBuilder) -> None:
    """동행지수(USPHCI) YoY + Sahm Rule. (USSLIND 는 2020-02 중단되어 교체됨)"""
    phci = fred_series("USPHCI", FRED_LOOKBACK_2Y)
    if len(phci) < 13:
        raise ValueError("동행지수 이력 부족 (13개월 미만)")
    yoy = (phci.iloc[-1] / phci.iloc[-13] - 1) * 100
    require_finite(phci.iloc[-1], yoy)

    age_days = (datetime.date.today() - phci.index[-1].date()).days
    if age_days > TH.activity_max_age_days:
        raise ValueError(f"동행지수 최신 관측이 {age_days}일 전 — 시리즈 중단/지연 의심")

    if yoy < 0:
        b.add(1, f"경제활동 위축 (동행지수 YoY {yoy:+.1f}%)")
    else:
        b.add(0, f"경제활동 확장 (동행지수 YoY {yoy:+.1f}%)")

    sahm = fred_series("SAHMREALTIME", FRED_LOOKBACK_2Y).iloc[-1]
    require_finite(sahm)
    if sahm >= TH.sahm_trigger:
        b.add(1, f"Sahm Rule triggered ({sahm:.2f}%p)")
    elif sahm >= TH.sahm_elevated:
        b.add(0, f"Sahm Rule elevated ({sahm:.2f}%p)")
    else:
        b.add(0, f"Sahm Rule normal ({sahm:.2f}%p)")


@signal("Momentum Strategy", "confirm", "Momentum")
def signal_momentum_breakdown(b: SignalBuilder) -> None:
    """SPY 200일 수익률 + 방어주 vs 성장주 1개월 수익률."""
    defensive = ["XLU", "XLP", "XLV"]
    growth = ["XLK", "XLY"]
    tickers = ["SPY", "XLI", *defensive, *growth]
    data = download_closes(tickers, "2y")

    spy = data["SPY"]
    if len(spy) < 201:
        raise ValueError("Insufficient SPY history")
    ret_200d = (spy.iloc[-1] / spy.iloc[-201] - 1) * 100
    require_finite(ret_200d)

    if ret_200d < 0:
        b.add(1, f"SPX 200D momentum negative ({ret_200d:.1f}%)")
    else:
        b.add(0, f"SPX momentum healthy ({ret_200d:.1f}%)")

    def month_return(cols: list[str]) -> float:
        return float((data[cols].iloc[-1] / data[cols].iloc[-22] - 1).mean() * 100)

    def_ret, grw_ret = month_return(defensive), month_return(growth)
    if not (math.isfinite(def_ret) and math.isfinite(grw_ret)):
        b.degrade("섹터 수익률 데이터 결측 — 이 하위신호 판정 불가 (+0)")
    elif def_ret > grw_ret:
        b.add(1, f"Defensive sectors outperform growth ({def_ret - grw_ret:+.1f}% gap)")
    else:
        b.add(0, f"Growth sectors lead ({grw_ret - def_ret:+.1f}% gap)")


SIGNALS: list[Callable[[], SignalResult]] = [
    signal_yield_curve,
    signal_market_breadth,
    signal_credit_spread,
    signal_fed_cycle,
    signal_valuation,
    signal_leading_indicators,
    signal_momentum_breakdown,
]


# ─────────────────────────────────────────────
# Regime assessment & reporting
# ─────────────────────────────────────────────

@dataclass(frozen=True)
class Regime:
    leading: int
    confirm: int
    regime: str
    note: str
    degraded: list[str]


def assess_regime(results: list[SignalResult]) -> Regime:
    """시장 국면 판정 — 이 docstring 이 판정 규칙의 단일 출처다.

    - 선행 그룹 (고점 경고, 0~6): Yield Curve / Fed Policy / Valuation(CAPE)
    - 확인 그룹 (하락 진행, 0~8): Breadth / Credit Spread / Leading Ind. / Momentum

    규칙:
      - 확인 0 + 선행 ≥4 → '고점 + 강세장 지속' (LOC 즉시 투입 유리, 전환 모니터링)
      - 확인 0 + 선행 <4 → '안정적 강세장'      (LOC 즉시 투입 유리)
      - 확인 1           → '고점 + 약세 조짐 관찰' (관찰, 전환 아님)
      - 확인 2~4         → '고점 + 하락 전환'    (LOC 주의)
      - 확인 ≥5          → '하락 진행'          (LOC 주의, 2021-08 유형)

    data_ok=False 신호는 점수 0 이라 '정상'과 구분되지 않으므로, 결측 개수를 note 에 덧붙인다.
    """
    leading = sum(r.score for r in results if r.group == "leading")
    confirm = sum(r.score for r in results if r.group == "confirm")
    degraded = [r.name for r in results if not r.data_ok]

    if confirm == 0 and leading >= 4:
        regime = "고점 + 강세장 지속"
        note = ("고점 경고(선행)가 최고치에 가깝고 하락 진행은 아직 없음 — LOC 즉시 투입이 유리하나, "
                "2017-06 → 2021-08 전환 직전일 수 있어 확인 그룹(모멘텀·breadth·스프레드·경제활동) 매일 모니터링 필요")
    elif confirm == 0:
        regime = "안정적 강세장"
        note = "고점 경고·하락 진행 모두 없음 — LOC 즉시 투입이 유리"
    elif confirm == 1:
        regime = "고점 + 약세 조짐 관찰"
        note = ("확인 그룹에서 미세 약세 신호 1개 발동 — 전환 근거로는 불충분, "
                "추가 발동 시 하락 진행 여부 판단")
    elif confirm <= 4:
        regime = "고점 + 하락 전환"
        note = "하락 진행 신호 발동 — LOC는 고점 부근에서 분할을 소진할 위험, 투입 속도를 점검"
    else:
        regime = "하락 진행"
        note = "하락 진행 신호 다수 — LOC 분할 소진 위험 (2021-08 유형)"

    if degraded:
        note += (f" ⚠️ 데이터 결측/실패로 판정 불가인 신호 {len(degraded)}개"
                 f"({', '.join(degraded)}) — 점수가 과소집계됐을 수 있다.")
    return Regime(leading, confirm, regime, note, degraded)


def print_report(results: list[SignalResult], verbose: bool = False) -> None:
    line = "===="   # 모바일 Discord 에서 줄바꿈되지 않도록 짧은 구분선
    now = datetime.datetime.now()
    print(f"\n{line}\n Summary Report: Bear Market Early Warning System\n Generated: {now:%Y-%m-%d %H:%M:%S}\n{line}")

    for r in results:
        status = "Data Error" if not r.data_ok else ("Triggered" if r.triggered else "Stable")
        print(f"{r.name:<30} | {r.score}/2 | {status}")
        if verbose or not r.data_ok:
            print(f"    ↳ {r.detail}")

    total = sum(r.score for r in results)
    print(f"\nTotal Risk Score: {total} / 14")
    degraded = [r.name for r in results if not r.data_ok]
    if degraded:
        print(f"⚠️ Data Error {len(degraded)}개: {', '.join(degraded)}"
              f" — 점수 0(=정상)으로 잡히므로 실제보다 낮게 평가됐을 수 있음")
    print(line)

    reg = assess_regime(results)
    print(f"\n [국면 판정] {reg.regime}")
    print(f"  선행(고점 경고) {reg.leading}/6 : Yield Curve · Fed Policy · Valuation(CAPE)")
    print(f"  확인(하락 진행) {reg.confirm}/8 : Breadth · Credit Spread · Leading Ind. · Momentum")
    print(f"  → {reg.note}")
    print(line)


def save_report_to_json(results: list[SignalResult], path: str = REPORT_PATH) -> None:
    """리포트만으로 국면 판정을 재현할 수 있도록 group·data_ok 를 포함해 저장."""
    atomic_write_json(path, {
        "timestamp": datetime.datetime.now().isoformat(),
        "total_score": sum(r.score for r in results),
        "degraded_signals": [r.name for r in results if not r.data_ok],
        "signals": [
            {"name": r.name, "score": r.score, "detail": r.detail,
             "group": r.group, "data_ok": r.data_ok}
            for r in results
        ],
    })


def main() -> None:
    parser = argparse.ArgumentParser(description="Bear Market Early Warning System")
    parser.add_argument("--verbose", action="store_true", help="모든 신호의 detail 출력")
    args = parser.parse_args()

    results = [run() for run in SIGNALS]
    print_report(results, verbose=args.verbose)
    save_report_to_json(results)


if __name__ == "__main__":
    main()