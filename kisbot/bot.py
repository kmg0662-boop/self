"""매매 본체: 신호 준비 -> 실시간 돌파 감시 -> 매수 -> 청산, 그리고 그 위를 덮는 안전장치.

하루 단위로 실행한다(장 시작 전에 켜고, 장이 끝나면 스스로 종료). 매일 스케줄러로 다시 띄운다.
"""
from __future__ import annotations

import asyncio
import logging
import time as _time
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from .config import Settings
from .kis_client import KisError
from .kis_ws import Fill, KisWebSocket, Tick
from .risk import DayState, RiskManager
from .strategy import Signal, build_signal, market_ok

log = logging.getLogger("kisbot.bot")
KST = ZoneInfo("Asia/Seoul")

MARKET_OPEN = time(9, 0, 0)
OPEN_CHECK = time(9, 0, 20)       # 이 시각부터 '오늘 장이 열렸는지' 확인
HOLIDAY_GIVEUP = time(9, 30, 0)   # 이때까지 시세가 없으면 휴장으로 판단
ENTRY_CUTOFF = time(15, 0, 0)     # 이후 신규 매수 금지
CLOSE_EXIT = time(15, 15, 0)      # EXIT_MODE=close 일 때 청산 시각
SESSION_END = time(15, 35, 0)
MARKET_ORDER_MARGIN = 1.31        # 시장가 매수는 상한가(+30%) 기준으로 증거금을 잡는다
MAX_SELL_ATTEMPTS = 5
SELL_RETRY_GAP_SEC = 15           # 매도 실패 시 재시도 간격
STALE_BAR_DAYS = 7


def now_kst() -> datetime:
    return datetime.now(KST)


class TradingBot:
    def __init__(self, settings: Settings, broker, notifier, state: DayState, now=now_kst):
        self.s = settings
        self.broker = broker
        self.notifier = notifier
        self.state = state
        self.risk = RiskManager(state, settings.daily_loss_limit, settings.max_positions)
        self.now = now
        self.signals: dict[str, Signal] = {}
        self.market_filter_ok = True
        self.market_open = False
        self.cash = 0.0
        self._balance_failures = 0
        self._blind = False                      # 잔고 조회가 연속 실패하면 신규 매수를 막는다
        self._sell_attempts: dict[str, int] = {}
        self._logged: set[tuple[str, str]] = set()
        self._close_done = False
        self._last_open_check = -1e9
        self._open_check_done = False
        self._last_exit_try = -1e9

    # ------------------------------------------------------------- 장 시작 전
    async def prepare(self) -> None:
        """당일 상태 초기화, 기준 자산 확정, 어제까지의 일봉으로 신호 계산."""
        today = self.now().date()
        self.state.roll(str(today))

        balance = await asyncio.to_thread(self.broker.balance)
        self.cash = balance.cash
        if self.state.start_equity <= 0:
            self.state.start_equity = balance.equity
            self.state.save()

        async def completed_bars(ticker: str):
            bars = await asyncio.to_thread(self.broker.daily_bars, ticker)
            bars = bars[bars.index.date < today]      # 오늘 봉은 미완성 -> 제외(미래 참조 방지)
            if len(bars) and (today - bars.index[-1].date()).days > STALE_BAR_DAYS:
                log.error("%s 일봉이 오래됨(마지막 %s) -> 오늘 매매 제외", ticker, bars.index[-1].date())
                return bars.iloc[0:0]
            return bars

        if self.s.market_filter_ma > 0:
            self.market_filter_ok = market_ok(await completed_bars(self.s.market_filter_ticker), self.s.market_filter_ma)
        for ticker in self.s.universe:
            try:
                self.signals[ticker] = build_signal(
                    ticker, await completed_bars(ticker), self.s.k, self.s.ma_window, self.s.vol_target)
            except Exception:
                log.exception("%s 신호 계산 실패 -> 오늘 매매 제외", ticker)

        candidates = [t for t, sig in self.signals.items() if sig.tradable]
        self.notifier.send(
            f"📋 준비 완료 | 기준 자산 {self.state.start_equity:,.0f}원 | "
            f"시장필터 {'통과' if self.market_filter_ok else '차단(오늘 신규 매수 없음)'} | "
            f"추세 통과 {len(candidates)}/{len(self.s.universe)}종목 | 이월 보유 {len(self.state.positions)}종목"
            + (f" | ⛔ 중단 상태: {self.state.halt_reason}" if self.state.halted else "")
        )

    # ---------------------------------------------------------------- 주문
    async def _order(self, side: str, ticker: str, qty: int) -> str:
        if self.s.dry_run:
            return "DRY-RUN"
        return await asyncio.to_thread(self.broker.order_market, side, ticker, qty)

    def _log_once(self, ticker: str, reason: str) -> None:
        if (ticker, reason) not in self._logged:
            self._logged.add((ticker, reason))
            log.info("%s 매수 보류: %s", ticker, reason)

    async def on_tick(self, tick: Tick) -> None:
        """실시간 체결가 1건 -> 돌파했으면 매수."""
        now_t = self.now().time()
        if not (MARKET_OPEN <= now_t < ENTRY_CUTOFF) or tick.open <= 0:
            return
        self.market_open = True
        sig = self.signals.get(tick.ticker)
        if sig is None or not sig.tradable or not self.market_filter_ok:
            return
        target = sig.target(tick.open)
        if tick.price < target:
            return

        ticker = tick.ticker
        reason = self.risk.block_reason(ticker)
        if reason is None and self._blind:
            reason = "잔고 조회 실패 중"
        if reason is None and tick.price > target * (1 + self.s.max_chase_pct):
            reason = f"돌파가 {target:,.0f}원을 이미 {self.s.max_chase_pct:.1%} 넘게 지나감(추격 금지)"
        if reason:
            self._log_once(ticker, reason)
            return

        budget = self.state.start_equity * self.s.max_position_pct * sig.weight
        qty = int(min(budget, self.cash / MARKET_ORDER_MARGIN) // tick.price)
        if qty <= 0:
            self._log_once(ticker, "주문 가능 금액 부족")
            return

        # 여기까지 await 가 없으므로 다른 틱이 끼어들 수 없다. 플래그를 먼저 세우고 주문한다.
        self.risk.mark_bought(ticker, qty)
        self.cash -= qty * tick.price
        try:
            order_no = await self._order("buy", ticker, qty)
        except KisError as exc:
            if exc.code == "NETWORK":
                # 주문이 들어갔는지 알 수 없다 -> 보유한 것으로 간주(청산 시 실제 잔고와 대조)
                log.error("%s 매수 주문 응답 없음: 체결 여부를 계좌에서 확인하세요", ticker)
            else:
                # 거절이 확실 -> 보유 목록에서만 빼고, 중복 매수 플래그는 유지(오늘 재시도 안 함)
                self.state.positions.pop(ticker, None)
                self.state.save()
                self.cash += qty * tick.price
                log.error("%s 매수 주문 거절: %s", ticker, exc)
            return
        self.notifier.send(
            f"🟢 매수 주문 접수 {ticker} {qty}주 | 현재가 {tick.price:,.0f}원 (돌파가 {target:,.0f}원) | 주문번호 {order_no}")

    async def _sell(self, ticker: str, sellable: int, reason: str) -> None:
        qty = min(int(self.state.positions.get(ticker, {}).get("qty", 0)), sellable)
        if qty <= 0:
            log.warning("%s 매도할 수량 없음(미체결이었거나 이미 정리됨) -> 목록에서 제거", ticker)
            self.risk.mark_exited(ticker)
            return
        attempts = self._sell_attempts.get(ticker, 0)
        if attempts >= MAX_SELL_ATTEMPTS:
            return
        self._sell_attempts[ticker] = attempts + 1
        try:
            order_no = await self._order("sell", ticker, qty)
        except KisError as exc:
            suffix = " -> 직접 매도가 필요합니다" if attempts + 1 >= MAX_SELL_ATTEMPTS else ""
            log.error("%s 매도 주문 실패(%d회차): %s%s", ticker, attempts + 1, exc, suffix)
            return
        self.risk.mark_exited(ticker)
        self.notifier.send(f"🔴 매도 주문 접수 {ticker} {qty}주 | 사유: {reason} | 주문번호 {order_no}")

    async def exit_positions(self, reason: str, only_before: str | None = None) -> None:
        """봇이 산 물량을 정리한다. only_before 가 있으면 그 날짜 이전에 산 것만."""
        tickers = [
            t for t, p in self.state.positions.items()
            if (only_before is None or p["buy_date"] < only_before)
            and self._sell_attempts.get(t, 0) < MAX_SELL_ATTEMPTS
        ]
        if not tickers or _time.monotonic() - self._last_exit_try < SELL_RETRY_GAP_SEC:
            return
        self._last_exit_try = _time.monotonic()
        try:
            balance = await asyncio.to_thread(self.broker.balance)
        except KisError as exc:
            log.error("청산용 잔고 조회 실패: %s", exc)
            return
        for ticker in tickers:
            holding = balance.holdings.get(ticker)
            await self._sell(ticker, holding.sellable if holding else 0, reason)

    # ------------------------------------------------------------ 안전장치
    async def risk_check(self) -> None:
        """계좌 손익을 확인하고, 당일 손실 한도에 닿으면 전면 중단 + 보유 물량 정리."""
        try:
            balance = await asyncio.to_thread(self.broker.balance)
        except KisError as exc:
            self._balance_failures += 1
            if self._balance_failures >= 3 and not self._blind:
                self._blind = True
                log.error("잔고 조회 3회 연속 실패(%s) -> 손익을 볼 수 없어 신규 매수를 막습니다", exc)
            return
        self._balance_failures, self._blind = 0, False
        self.cash = balance.cash

        if not self.state.halted and self.risk.breached(balance.equity):
            day_return = self.risk.day_return(balance.equity)
            self.risk.halt(f"당일 손실 {day_return:.2%}")
            self.notifier.send(
                f"⛔ 당일 손실 한도 도달 {day_return:.2%} (한도 {self.s.daily_loss_limit:.2%}) | "
                f"{self.state.start_equity:,.0f} -> {balance.equity:,.0f}원 | 오늘 매매를 중단하고 보유 물량을 정리합니다")
        if self.state.halted and self.state.positions:
            await self.exit_positions(f"매매 중단({self.state.halt_reason})")

    async def on_fill(self, fill: Fill) -> None:
        if fill.rejected:
            log.error("주문 거부 통보 %s %s 주문번호 %s", fill.ticker, fill.side, fill.order_no)
            return
        icon, word = ("🟢", "매수") if fill.side == "buy" else ("🔴", "매도")
        self.notifier.send(
            f"{icon} {word} 체결 {fill.ticker} {fill.qty}주 @ {fill.price:,.0f}원 "
            f"({fill.time[:2]}:{fill.time[2:4]}:{fill.time[4:6]}) | 주문번호 {fill.order_no}")

    async def on_ws_status(self, text: str) -> None:
        self.notifier.send(f"📡 {text}")

    # ----------------------------------------------------------- 하루 실행
    async def _confirm_market_open(self) -> None:
        """웹소켓 시세가 안 와도, REST 일봉에 오늘 봉이 생겼으면 장이 열린 것으로 본다."""
        if _time.monotonic() - self._last_open_check < 30:
            return
        self._last_open_check = _time.monotonic()
        bars = await asyncio.to_thread(self.broker.daily_bars, self.s.universe[0])
        self._open_check_done = True
        if len(bars) and bars.index[-1].date() == self.now().date():
            self.market_open = True

    async def _step(self, name: str, coro) -> None:
        """한 단계가 실패해도 감시 루프 전체는 계속 돈다."""
        try:
            await coro
        except Exception:
            log.exception("%s 단계 실패", name)

    async def run(self) -> None:
        start = self.now()
        self.notifier.send(f"▶️ 봇 시작 | 종목 {len(self.s.universe)}개 | k={self.s.k} | 청산 {self.s.exit_mode}")
        if start.weekday() >= 5:
            self.notifier.send("⏹️ 주말이라 종료합니다")
            return
        await self.prepare()

        ws = KisWebSocket(self.s, self.broker.approval_key, self.on_tick, self.on_fill, self.on_ws_status)
        ws_task = asyncio.create_task(ws.run(self.s.universe))
        last_risk = 0.0
        try:
            while True:
                now = self.now()
                t = now.time()
                if t >= SESSION_END or now.date() != start.date():
                    break
                if not self.market_open and t >= OPEN_CHECK:
                    await self._step("개장 확인", self._confirm_market_open())
                    # 장중에 뒤늦게 켠 경우를 휴장으로 오판하지 않도록, 조회에 성공한 뒤에만 휴장으로 본다
                    if not self.market_open and self._open_check_done and t >= HOLIDAY_GIVEUP:
                        self.notifier.send("⏹️ 오늘 일봉이 없어 휴장으로 판단하고 종료합니다")
                        break
                if self.market_open:
                    today = str(now.date())
                    if self.s.exit_mode == "next_open":
                        await self._step("이월 청산", self.exit_positions("다음 날 시가 청산", only_before=today))
                    elif t >= CLOSE_EXIT and not self._close_done:
                        self._close_done = True
                        await self._step("종가 청산", self.exit_positions("종가 청산"))
                    if _time.monotonic() - last_risk >= self.s.risk_poll_sec:
                        last_risk = _time.monotonic()
                        await self._step("손익 점검", self.risk_check())
                await asyncio.sleep(1)
        finally:
            ws_task.cancel()
            await asyncio.gather(ws_task, return_exceptions=True)
            await self._step("일일 요약", self.summary())

    async def summary(self) -> None:
        balance = await asyncio.to_thread(self.broker.balance)
        self.notifier.send(
            f"🏁 종료 | 당일 손익 {self.risk.day_return(balance.equity):+.2%} "
            f"({self.state.start_equity:,.0f} -> {balance.equity:,.0f}원) | 매수 {self.state.trades_today}건 | "
            f"보유 {len(self.state.positions)}종목" + (f" | ⛔ {self.state.halt_reason}" if self.state.halted else ""))
