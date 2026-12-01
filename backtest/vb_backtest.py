"""변동성 돌파 + 20일 이동평균 상승 추세 필터 백테스트 (코스피/코스닥 일봉).

실행:
    pip install -r backtest/requirements.txt
    python backtest/vb_backtest.py                 # 최근 3년, 기본 설정
    python backtest/vb_backtest.py --end 2026-11-30 --k 0.5 --exit close

전략 규칙 (모든 판단은 '전일까지의 정보'만 사용 -> 미래 참조 없음)
    1) 추세 필터 : 전일 종가 > 전일 MA20  그리고  전일 MA20 > 그 전날 MA20
    2) 진입      : 당일 고가 >= 당일 시가 + k * (전일 고가 - 전일 저가) 이면 돌파가에 매수
    3) 청산      : 다음 날 시가(기본) 또는 당일 종가(--exit close)

비용 (보수적)
    수수료 0.015%/편도, 슬리피지 0.10%/편도, 매도 시 거래세 0.20%(주식만, ETF는 면제)
    -> 주식 왕복 약 0.43%, ETF 왕복 약 0.23%

일봉 백테스트의 한계
    - 장중 순서를 모르므로 장중 손절은 검증하지 않는다(거짓 정밀도 방지).
    - 호가 단위, 상한가, 유동성 부족에 따른 미체결은 슬리피지로 뭉뚱그려 반영한다.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

CACHE_DIR = Path(__file__).parent / ".cache"

# 유니버스: 테스트 구간이 시작되는 2023년 말 기준 시가총액 상위 종목(사후 선택 편향을 줄이기 위함).
# (티커, 이름, 시장지수, ETF 여부)
ETFS = [
    ("069500", "KODEX 200", "KS11", True),
    ("229200", "KODEX 코스닥150", "KQ11", True),
]
STOCKS = [
    ("005930", "삼성전자", "KS11", False),
    ("000660", "SK하이닉스", "KS11", False),
    ("373220", "LG에너지솔루션", "KS11", False),
    ("207940", "삼성바이오로직스", "KS11", False),
    ("005380", "현대차", "KS11", False),
    ("000270", "기아", "KS11", False),
    ("068270", "셀트리온", "KS11", False),
    ("005490", "POSCO홀딩스", "KS11", False),
    ("035420", "NAVER", "KS11", False),
    ("051910", "LG화학", "KS11", False),
    ("006400", "삼성SDI", "KS11", False),
    ("035720", "카카오", "KS11", False),
    ("028260", "삼성물산", "KS11", False),
    ("105560", "KB금융", "KS11", False),
    ("012330", "현대모비스", "KS11", False),
    ("247540", "에코프로비엠", "KQ11", False),
    ("086520", "에코프로", "KQ11", False),
    ("028300", "HLB", "KQ11", False),
    ("196170", "알테오젠", "KQ11", False),
    ("035900", "JYP Ent.", "KQ11", False),
    ("058470", "리노공업", "KQ11", False),
    ("263750", "펄어비스", "KQ11", False),
    ("277810", "레인보우로보틱스", "KQ11", False),
]


@dataclass(frozen=True)
class Config:
    k: float = 0.5               # 돌파 계수 (최적화하지 않고 통상값 고정)
    ma_window: int = 20          # 추세 필터 이동평균
    exit: str = "next_open"      # "next_open" | "close"
    fee: float = 0.00015         # 수수료(편도)
    slippage: float = 0.0010     # 슬리피지(편도)
    tax: float = 0.0020          # 거래세(매도, 주식만)
    # --- MDD를 낮추기 위한 보조 조건 (기본은 모두 꺼짐) ---
    market_ma: int = 0           # >0 이면: 시장지수 전일 종가 > 지수 MA(n) 일 때만 진입
    vol_target: float = 0.0      # >0 이면: 비중 = min(1, vol_target / 전일 ATR20%)
    noise_k: bool = False        # True 이면: k = 최근 20일 평균 노이즈 비율


# ----------------------------------------------------------------------------
# 데이터
# ----------------------------------------------------------------------------
def load_ohlcv(symbol: str, start: str, end: str) -> pd.DataFrame:
    """일봉 OHLCV. 같은 요청은 CSV로 캐시해 재실행 시 결과가 변하지 않게 한다."""
    CACHE_DIR.mkdir(exist_ok=True)
    path = CACHE_DIR / f"{symbol}_{start}_{end}.csv"
    if path.exists():
        return pd.read_csv(path, index_col=0, parse_dates=True)
    import FinanceDataReader as fdr  # 네이버 금융 수정주가

    df = fdr.DataReader(symbol, start, end)
    cols = [c for c in ["Open", "High", "Low", "Close", "Volume"] if c in df.columns]
    df = df[cols].astype(float)
    if {"Open", "High", "Low"} <= set(df.columns):
        # 거래정지일은 시가/고가/저가가 0으로 내려온다 -> 거래 불가일로 제거
        df = df[(df[["Open", "High", "Low", "Close"]] > 0).all(axis=1)]
    df.to_csv(path)
    return df


# ----------------------------------------------------------------------------
# 종목 1개 시뮬레이션
# ----------------------------------------------------------------------------
def simulate(df: pd.DataFrame, index_close: pd.Series, is_etf: bool, cfg: Config):
    """(일별 수익률 Series, 거래내역 DataFrame)을 반환한다.

    일별 수익률은 '이 종목에 배정된 자금 1칸' 기준이며, 보유하지 않은 날은 0이다.
    """
    o, h, l, c = df["Open"], df["High"], df["Low"], df["Close"]
    prev_range = (h - l).shift(1)

    # 돌파 계수 k: 고정값 또는 노이즈 비율(1 - |시가-종가| / (고가-저가))의 20일 평균
    if cfg.noise_k:
        noise = 1 - (c - o).abs() / (h - l).replace(0, np.nan)
        k = noise.rolling(20).mean().shift(1)
    else:
        k = cfg.k
    target = o + k * prev_range

    ma = c.rolling(cfg.ma_window).mean()
    trend = (c.shift(1) > ma.shift(1)) & (ma.shift(1) > ma.shift(2))

    allowed = trend & (prev_range > 0)
    if cfg.market_ma > 0:
        idx = index_close.reindex(df.index).ffill()
        allowed &= (idx > idx.rolling(cfg.market_ma).mean()).shift(1, fill_value=False)

    weight = pd.Series(1.0, index=df.index)
    if cfg.vol_target > 0:
        tr = pd.concat([h - l, (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
        atr_pct = (tr.rolling(20).mean() / c).shift(1)
        weight = (cfg.vol_target / atr_pct).clip(upper=1.0)
        allowed &= weight.notna()
        weight = weight.fillna(0.0)

    entry = allowed & (h >= target)

    tax = 0.0 if is_etf else cfg.tax
    buy_cost = target * (1 + cfg.slippage) * (1 + cfg.fee)            # 매수 1주당 실제 지출
    sell_factor = (1 - cfg.slippage) * (1 - cfg.fee - tax)            # 매도 1원당 실제 수령

    if cfg.exit == "close":
        trade_ret = c * sell_factor / buy_cost - 1
        daily = (weight * trade_ret).where(entry, 0.0)
    else:  # next_open: 당일 종가까지 평가손익 + 다음 날 시가 청산분으로 나눠 일별 평가
        intraday = (c / buy_cost - 1).where(entry, 0.0)
        overnight = (o * sell_factor / c.shift(1) - 1).where(entry.shift(1, fill_value=False), 0.0)
        daily = weight * intraday + weight.shift(1).fillna(0.0) * overnight
        next_open = o.shift(-1).fillna(c)  # 마지막 날 진입분은 종가로 평가
        trade_ret = next_open * sell_factor / buy_cost - 1

    trades = pd.DataFrame({"ret": trade_ret[entry], "weight": weight[entry]})
    return daily, trades


# ----------------------------------------------------------------------------
# 포트폴리오 + 성과 지표
# ----------------------------------------------------------------------------
def run_portfolio(data: dict, indices: dict, universe: list, cfg: Config, start: str, end: str):
    """유니버스 동일비중(종목당 자금 1/N칸) 포트폴리오."""
    dailies, trades = {}, []
    for ticker, name, index_symbol, is_etf in universe:
        daily, tr = simulate(data[ticker], indices[index_symbol], is_etf, cfg)
        dailies[ticker] = daily
        trades.append(tr.assign(ticker=ticker, name=name))
    daily = pd.DataFrame(dailies).loc[start:end]
    port = daily.mean(axis=1, skipna=True).fillna(0.0)   # 상장 전 종목(NaN)은 N에서 제외
    trades = pd.concat(trades).sort_index().loc[start:end]
    return port, trades


def metrics(port: pd.Series, trades: pd.DataFrame) -> dict:
    equity = (1 + port).cumprod()
    years = max((port.index[-1] - port.index[0]).days / 365.25, 1e-9)
    mdd = (equity / equity.cummax() - 1).min()
    wins, losses = trades.ret[trades.ret > 0], trades.ret[trades.ret <= 0]
    payoff = wins.mean() / abs(losses.mean()) if len(wins) and len(losses) else np.nan
    cagr = equity.iloc[-1] ** (1 / years) - 1
    return {
        "누적수익률": equity.iloc[-1] - 1,
        "CAGR": cagr,
        "MDD": mdd,
        "승률": (trades.ret > 0).mean() if len(trades) else np.nan,
        "손익비": payoff,
        "거래수": len(trades),
        "평균거래수익": trades.ret.mean() if len(trades) else np.nan,
        "CAGR/|MDD|": cagr / abs(mdd) if mdd < 0 else np.nan,
    }


def buy_and_hold(data: dict, universe: list, start: str, end: str) -> dict:
    closes = pd.DataFrame({t: data[t]["Close"] for t, *_ in universe})
    port = closes.pct_change(fill_method=None).loc[start:end].mean(axis=1, skipna=True).fillna(0.0)
    m = metrics(port, pd.DataFrame({"ret": []}))
    return {**m, "승률": np.nan, "손익비": np.nan, "거래수": 0, "평균거래수익": np.nan}


PCT_COLS = ["누적수익률", "CAGR", "MDD", "승률", "평균거래수익"]


def show(title: str, rows: dict) -> None:
    table = pd.DataFrame(rows).T
    for col in PCT_COLS:
        table[col] = table[col].map(lambda v: "-" if pd.isna(v) else f"{v * 100:,.2f}%")
    for col in ["손익비", "CAGR/|MDD|"]:
        table[col] = table[col].map(lambda v: "-" if pd.isna(v) else f"{v:.2f}")
    table["거래수"] = table["거래수"].astype(int)
    print(f"\n=== {title} ===")
    print(table.to_string())


# ----------------------------------------------------------------------------
# 실행
# ----------------------------------------------------------------------------
def main() -> None:
    p = argparse.ArgumentParser(description="변동성 돌파 + MA20 상승 추세 필터 백테스트")
    p.add_argument("--end", default=str(date.today() - timedelta(days=1)), help="마지막 일자(장 마감된 날)")
    p.add_argument("--years", type=int, default=3, help="검증 기간(년)")
    p.add_argument("--k", type=float, default=0.5)
    p.add_argument("--exit", choices=["next_open", "close"], default="next_open")
    p.add_argument("--fee", type=float, default=0.00015)
    p.add_argument("--slippage", type=float, default=0.0010)
    p.add_argument("--tax", type=float, default=0.0020)
    args = p.parse_args()

    end = pd.Timestamp(args.end)
    start = end - pd.DateOffset(years=args.years) + pd.DateOffset(days=1)
    pre_start = start - pd.DateOffset(years=5)             # 보조 조건 점검용 과거 구간
    load_from = pre_start - pd.DateOffset(months=9)        # 지표 계산용 여유분
    s, e, ps = (str(d.date()) for d in (start, end, pre_start))
    pe = str((start - pd.DateOffset(days=1)).date())

    universe_all = ETFS + STOCKS
    data = {t: load_ohlcv(t, str(load_from.date()), e) for t, *_ in universe_all}
    indices = {i: load_ohlcv(i, str(load_from.date()), e)["Close"] for i in ("KS11", "KQ11")}

    base = Config(k=args.k, exit=args.exit, fee=args.fee, slippage=args.slippage, tax=args.tax)
    universes = {"ETF 2종": ETFS, "대형주 23종": STOCKS}

    print(f"검증 기간: {s} ~ {e}  |  k={base.k}, 청산={base.exit}")
    print(f"비용: 수수료 {base.fee:.3%}/편도, 슬리피지 {base.slippage:.2%}/편도, 거래세 {base.tax:.2%}(주식 매도)")

    # 1) 기본 전략 성과 (최근 N년)
    rows = {}
    for uname, uni in universes.items():
        rows[f"{uname} | 전략"] = metrics(*run_portfolio(data, indices, uni, base, s, e))
        rows[f"{uname} | 단순보유"] = buy_and_hold(data, uni, s, e)
    show(f"1. 기본 전략 vs 단순보유 (최근 {args.years}년)", rows)

    # 2) 비용 민감도: 이 전략이 비용에 얼마나 취약한지
    rows = {}
    for label, slip, tax in [("비용 0 (환상)", 0.0, 0.0), ("슬리피지 0.05%", 0.0005, base.tax),
                             ("슬리피지 0.10% (기본)", 0.0010, base.tax), ("슬리피지 0.20%", 0.0020, base.tax)]:
        cfg = replace(base, slippage=slip, tax=tax, fee=0.0 if tax == 0 and slip == 0 else base.fee)
        for uname, uni in universes.items():
            rows[f"{uname} | {label}"] = metrics(*run_portfolio(data, indices, uni, cfg, s, e))
    show("2. 비용 민감도", dict(sorted(rows.items(), key=lambda kv: kv[0].split(" | ")[0])))

    # 3) k 강건성: 특정 k에서만 좋으면 과최적화 신호
    rows = {}
    for uname, uni in universes.items():
        for k in (0.3, 0.4, 0.5, 0.6, 0.7):
            rows[f"{uname} | k={k}"] = metrics(*run_portfolio(data, indices, uni, replace(base, k=k), s, e))
    show("3. k 강건성 (고원 형태인지 확인)", rows)

    # 4) MDD를 낮추는 보조 조건: 과거 5년과 최근 구간에서 '둘 다' 개선되는지
    variants = {
        "기본": base,
        "A 시장필터(지수>MA60)": replace(base, market_ma=60),
        "B 변동성조절(목표 2%)": replace(base, vol_target=0.02),
        "C 노이즈 k": replace(base, noise_k=True),
        "A+B": replace(base, market_ma=60, vol_target=0.02),
    }
    for uname, uni in universes.items():
        for period, (a, b) in {f"과거 5년 {ps}~{pe}": (ps, pe), f"최근 {args.years}년 {s}~{e}": (s, e)}.items():
            rows = {name: metrics(*run_portfolio(data, indices, uni, cfg, a, b)) for name, cfg in variants.items()}
            show(f"4. 보조 조건 비교 | {uname} | {period}", rows)

    # 5) 시장필터 기간 강건성
    rows = {}
    for uname, uni in universes.items():
        for n in (20, 60, 120):
            rows[f"{uname} | 지수>MA{n}"] = metrics(*run_portfolio(data, indices, uni, replace(base, market_ma=n), s, e))
    show(f"5. 시장필터 기간 강건성 (최근 {args.years}년)", rows)


if __name__ == "__main__":
    main()
