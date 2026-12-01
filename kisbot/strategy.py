"""매매 신호 계산. backtest/vb_backtest.py 의 규칙과 같은 식을 '어제까지의 일봉'에 적용한다."""
from __future__ import annotations

from dataclasses import dataclass

import pandas as pd


@dataclass(frozen=True)
class Signal:
    ticker: str
    k: float
    prev_range: float     # 전일 고가 - 전일 저가
    trend_ok: bool        # 전일 종가 > MA20 이고 MA20 상승 중
    weight: float         # 변동성 조절 비중 (0~1)
    note: str = ""

    def target(self, open_price: float) -> float:
        """돌파 기준가 = 당일 시가 + k * 전일 변동폭."""
        return open_price + self.k * self.prev_range

    @property
    def tradable(self) -> bool:
        return self.trend_ok and self.prev_range > 0 and self.weight > 0


def build_signal(ticker: str, bars: pd.DataFrame, k: float, ma_window: int = 20, vol_target: float = 0.0) -> Signal:
    """bars: 완료된 일봉만(오늘 봉 제외), 날짜 오름차순, 열 Open/High/Low/Close."""
    if len(bars) < ma_window + 1:
        return Signal(ticker, k, 0.0, False, 0.0, f"일봉 부족({len(bars)}개)")
    h, l, c = bars["High"], bars["Low"], bars["Close"]
    prev_range = float(h.iloc[-1] - l.iloc[-1])
    ma = c.rolling(ma_window).mean()
    trend_ok = bool(c.iloc[-1] > ma.iloc[-1] and ma.iloc[-1] > ma.iloc[-2])

    weight = 1.0
    if vol_target > 0:
        tr = pd.concat([h - l, (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
        atr_pct = tr.rolling(20).mean().iloc[-1] / c.iloc[-1]
        weight = 0.0 if pd.isna(atr_pct) or atr_pct <= 0 else float(min(1.0, vol_target / atr_pct))
    return Signal(ticker, k, prev_range, trend_ok, weight)


def market_ok(bars: pd.DataFrame, ma_window: int) -> bool:
    """시장 필터: 대표 지수(ETF)의 전일 종가가 MA(n) 위에 있을 때만 신규 진입."""
    if ma_window <= 0:
        return True
    if len(bars) < ma_window:
        return False
    close = bars["Close"]
    return bool(close.iloc[-1] > close.rolling(ma_window).mean().iloc[-1])
