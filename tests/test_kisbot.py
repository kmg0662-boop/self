"""안전장치 테스트. 실제 증권사 대신 가짜(FakeBroker)를 꽂아 네트워크 없이 돈다.

실행: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from base64 import b64encode
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backtest"))

from kisbot import bot as bot_module  # noqa: E402
from kisbot.bot import KST, TradingBot  # noqa: E402
from kisbot.config import ConfigError, Settings, load_settings  # noqa: E402
from kisbot.kis_client import Balance, Holding, KisClient, KisError  # noqa: E402
from kisbot.kis_ws import Fill, KisWebSocket, Tick, parse_ticks  # noqa: E402
from kisbot.notifier import SlackLogHandler  # noqa: E402
from kisbot.rate_limiter import RateLimiter  # noqa: E402
from kisbot.risk import DayState  # noqa: E402
from kisbot.strategy import build_signal, market_ok  # noqa: E402

TODAY = datetime(2026, 12, 1, 10, 0, 0, tzinfo=KST)   # 화요일 장중


def rising_bars(end="2026-11-30", n=80, last_range=1000.0) -> pd.DataFrame:
    """꾸준히 오르는 일봉(추세 필터 통과). 마지막 날의 고가-저가 = last_range."""
    idx = pd.bdate_range(end=end, periods=n)
    close = np.linspace(40_000, 50_000, n)
    df = pd.DataFrame({"Open": close - 100, "High": close + 300, "Low": close - 300, "Close": close}, index=idx)
    df.iloc[-1, df.columns.get_loc("High")] = close[-1] + last_range / 2
    df.iloc[-1, df.columns.get_loc("Low")] = close[-1] - last_range / 2
    return df


class FakeBroker:
    def __init__(self, equity=10_000_000.0, bars=None):
        self.equity = equity
        self.cash = equity
        self.holdings: dict[str, Holding] = {}
        self.orders: list[tuple[str, str, int]] = []
        self.bars = bars if bars is not None else rising_bars()
        self.fail_orders: KisError | None = None

    def balance(self) -> Balance:
        return Balance(equity=self.equity, cash=self.cash, holdings=dict(self.holdings))

    def daily_bars(self, ticker):
        return self.bars

    def order_market(self, side, ticker, qty):
        if self.fail_orders:
            raise self.fail_orders
        self.orders.append((side, ticker, qty))
        if side == "buy":
            self.holdings[ticker] = Holding(ticker, ticker, qty, qty, 0.0, 0.0)
        else:
            self.holdings.pop(ticker, None)
        return f"ORD{len(self.orders)}"

    def approval_key(self):
        return "key"


class FakeNotifier:
    def __init__(self):
        self.messages: list[str] = []

    def send(self, text):
        self.messages.append(text)


def make_settings(tmp: str, **overrides) -> Settings:
    base = Settings(
        env="paper", app_key="k" * 36, app_secret="s" * 180, account_no="12345678", account_prod="01",
        hts_id="", slack_webhook_url="", universe=("069500",), vol_target=0.0, market_filter_ma=0,
        state_dir=Path(tmp),
    )
    return replace(base, **overrides)


def make_bot(tmp: str, broker=None, now=TODAY, **overrides):
    settings = make_settings(tmp, **overrides)
    broker = broker or FakeBroker()
    notifier = FakeNotifier()
    state = DayState(Path(tmp) / "state.json")
    return TradingBot(settings, broker, notifier, state, now=lambda: now), broker, notifier


def run(coro):
    return asyncio.run(coro)


# 시가 50,000 / 전일 변동폭 1,000 / k 0.5 -> 돌파가 50,500
BREAKOUT = Tick("069500", "100000", 50_500.0, 50_000.0)
BELOW = Tick("069500", "100000", 50_400.0, 50_000.0)


class BuyLogicTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_buys_once_at_breakout_and_never_twice(self):
        bot, broker, notifier = make_bot(self.tmp)

        async def scenario():
            await bot.prepare()
            await bot.on_tick(BELOW)
            self.assertEqual(broker.orders, [])
            # 같은 순간에 돌파 틱이 여러 개 몰려도 주문은 1번
            await asyncio.gather(*(bot.on_tick(BREAKOUT) for _ in range(5)))
            await bot.on_tick(BREAKOUT)

        run(scenario())
        # 종목당 10% = 1,000,000원 / 50,500원 = 19주
        self.assertEqual(broker.orders, [("buy", "069500", 19)])
        self.assertEqual(bot.state.bought_today, ["069500"])
        self.assertTrue(any("매수 주문 접수" in m for m in notifier.messages))

    def test_duplicate_flag_survives_restart(self):
        bot, broker, _ = make_bot(self.tmp)
        run(bot.prepare())
        run(bot.on_tick(BREAKOUT))
        broker.holdings.clear()   # 그 사이 수동으로 팔았다고 가정
        bot.state.positions.clear()
        bot.state.save()

        bot2, broker2, _ = make_bot(self.tmp)   # 재시작: 같은 상태 파일을 읽는다
        run(bot2.prepare())
        run(bot2.on_tick(BREAKOUT))
        self.assertEqual(broker2.orders, [])

    def test_no_buy_when_trend_filter_fails(self):
        falling = rising_bars().iloc[::-1].set_axis(rising_bars().index)
        bot, broker, _ = make_bot(self.tmp, broker=FakeBroker(bars=falling))
        run(bot.prepare())
        run(bot.on_tick(Tick("069500", "100000", 99_999.0, 50_000.0)))
        self.assertEqual(broker.orders, [])

    def test_no_chasing_far_above_target(self):
        bot, broker, _ = make_bot(self.tmp)
        run(bot.prepare())
        run(bot.on_tick(Tick("069500", "100000", 51_000.0, 50_000.0)))   # 돌파가보다 약 1% 위
        self.assertEqual(broker.orders, [])

    def test_no_buy_outside_entry_window(self):
        late = TODAY.replace(hour=15, minute=5)
        bot, broker, _ = make_bot(self.tmp, now=late)
        run(bot.prepare())
        run(bot.on_tick(BREAKOUT))
        self.assertEqual(broker.orders, [])

    def test_rejected_buy_is_not_retried_and_not_held(self):
        broker = FakeBroker()
        broker.fail_orders = KisError("APBK0952", "주문가능금액을 초과")
        bot, _, _ = make_bot(self.tmp, broker=broker)
        run(bot.prepare())
        run(bot.on_tick(BREAKOUT))
        broker.fail_orders = None
        run(bot.on_tick(BREAKOUT))
        self.assertEqual(broker.orders, [])
        self.assertEqual(bot.state.positions, {})

    def test_dry_run_sends_no_orders(self):
        bot, broker, notifier = make_bot(self.tmp, dry_run=True)
        run(bot.prepare())
        run(bot.on_tick(BREAKOUT))
        self.assertEqual(broker.orders, [])
        self.assertTrue(any("DRY-RUN" in m for m in notifier.messages))

    def test_market_order_margin_caps_quantity(self):
        broker = FakeBroker()
        broker.cash = 200_000.0   # 시장가는 상한가 기준 증거금 -> 200,000 / 1.31 / 50,500 = 3주
        bot, _, _ = make_bot(self.tmp, broker=broker)
        run(bot.prepare())
        run(bot.on_tick(BREAKOUT))
        self.assertEqual(broker.orders, [("buy", "069500", 3)])


class DailyLossLimitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_halts_liquidates_and_blocks_new_buys(self):
        bot, broker, notifier = make_bot(self.tmp, universe=("069500", "229200"))

        async def scenario():
            await bot.prepare()
            await bot.on_tick(BREAKOUT)
            broker.equity = 10_000_000 * 0.981      # -1.9% : 아직 한도 전
            await bot.risk_check()
            self.assertFalse(bot.state.halted)
            broker.equity = 10_000_000 * 0.98       # -2.0% : 한도 도달
            await bot.risk_check()
            await bot.on_tick(Tick("229200", "100500", 50_500.0, 50_000.0))   # 다른 종목 돌파

        run(scenario())
        self.assertTrue(bot.state.halted)
        self.assertEqual(broker.orders, [("buy", "069500", 19), ("sell", "069500", 19)])
        self.assertEqual(bot.state.positions, {})
        self.assertTrue(any("손실 한도 도달" in m for m in notifier.messages))

    def test_halt_survives_restart_same_day_and_clears_next_day(self):
        bot, broker, _ = make_bot(self.tmp)
        run(bot.prepare())
        broker.equity = 9_700_000
        run(bot.risk_check())
        self.assertTrue(bot.state.halted)

        bot2, broker2, _ = make_bot(self.tmp)                  # 같은 날 재시작
        run(bot2.prepare())
        run(bot2.on_tick(BREAKOUT))
        self.assertEqual(broker2.orders, [])
        self.assertEqual(bot2.state.start_equity, 10_000_000)  # 기준 자산도 유지

        tomorrow = TODAY.replace(day=2)
        bot3, broker3, _ = make_bot(self.tmp, broker=FakeBroker(bars=rising_bars(end="2026-12-01")), now=tomorrow)
        run(bot3.prepare())
        self.assertFalse(bot3.state.halted)
        run(bot3.on_tick(BREAKOUT))
        self.assertEqual(len(broker3.orders), 1)

    def test_failed_liquidation_is_retried_with_cap(self):
        bot, broker, _ = make_bot(self.tmp)
        bot_module.SELL_RETRY_GAP_SEC = 0
        run(bot.prepare())
        run(bot.on_tick(BREAKOUT))
        broker.equity = 9_000_000
        broker.fail_orders = KisError("X", "매도 실패")
        with self.assertLogs("kisbot.bot", level="ERROR") as logs:
            for _ in range(8):
                run(bot.risk_check())
        self.assertEqual(sum("매도 주문 실패" in line for line in logs.output), bot_module.MAX_SELL_ATTEMPTS)
        self.assertIn("069500", bot.state.positions)
        self.assertIn("직접 매도가 필요", logs.output[-1])

    def test_blind_account_blocks_buys(self):
        bot, broker, _ = make_bot(self.tmp)
        run(bot.prepare())
        real_balance = broker.balance
        broker.balance = lambda: (_ for _ in ()).throw(KisError("NETWORK", "timeout"))
        with self.assertLogs("kisbot.bot", level="ERROR"):
            for _ in range(3):
                run(bot.risk_check())
        run(bot.on_tick(BREAKOUT))
        self.assertEqual(broker.orders, [])
        broker.balance = real_balance
        run(bot.risk_check())
        run(bot.on_tick(BREAKOUT))
        self.assertEqual(len(broker.orders), 1)


class ExitTest(unittest.TestCase):
    def test_carryover_sold_next_day_only_bot_positions(self):
        tmp = tempfile.mkdtemp()
        bot, broker, _ = make_bot(tmp)
        bot_module.SELL_RETRY_GAP_SEC = 0
        run(bot.prepare())
        run(bot.on_tick(BREAKOUT))
        run(bot.exit_positions("다음 날 시가 청산", only_before=str(TODAY.date())))
        self.assertEqual(len(broker.orders), 1)   # 오늘 산 것은 오늘 팔지 않는다

        broker.holdings["005930"] = Holding("005930", "삼성전자", 7, 7, 0.0, 0.0)   # 사용자가 직접 산 주식
        tomorrow = TODAY.replace(day=2)
        bot2, _, _ = make_bot(tmp, broker=broker, now=tomorrow)
        run(bot2.prepare())
        run(bot2.exit_positions("다음 날 시가 청산", only_before=str(tomorrow.date())))
        self.assertEqual(broker.orders[-1], ("sell", "069500", 19))
        self.assertIn("005930", broker.holdings)   # 봇이 사지 않은 주식은 건드리지 않는다


class MarketOpenTest(unittest.TestCase):
    def test_open_is_confirmed_by_todays_bar_not_by_clock(self):
        """장중에 뒤늦게 켜도, 오늘 일봉이 있으면 개장으로 본다(휴장 오판 방지)."""
        tmp = tempfile.mkdtemp()
        bot, _, _ = make_bot(tmp, broker=FakeBroker(bars=rising_bars(end="2026-12-01")))
        run(bot._confirm_market_open())
        self.assertTrue(bot.market_open and bot._open_check_done)

        holiday, _, _ = make_bot(tempfile.mkdtemp())   # 마지막 봉이 어제 -> 오늘은 휴장
        run(holiday._confirm_market_open())
        self.assertTrue(holiday._open_check_done)
        self.assertFalse(holiday.market_open)


class StrategyTest(unittest.TestCase):
    def test_signal_values(self):
        sig = build_signal("069500", rising_bars(), k=0.5)
        self.assertTrue(sig.trend_ok)
        self.assertAlmostEqual(sig.prev_range, 1000.0)
        self.assertAlmostEqual(sig.target(50_000), 50_500.0)
        self.assertFalse(build_signal("069500", rising_bars(n=10), k=0.5).tradable)
        self.assertTrue(market_ok(rising_bars(), 60))
        self.assertFalse(market_ok(rising_bars().iloc[::-1].set_axis(rising_bars().index), 60))

    def test_bot_signals_match_backtest_entries(self):
        """봇의 신호 식이 백테스트와 같은 날, 같은 비중으로 진입하는지(무작위 일봉 400일)."""
        import vb_backtest as bt

        rng = np.random.default_rng(7)
        n = 400
        close = 50_000 * np.exp(np.cumsum(rng.normal(0.0005, 0.02, n)))
        open_ = close * (1 + rng.normal(0, 0.005, n))
        high = np.maximum(open_, close) * (1 + rng.uniform(0, 0.02, n))
        low = np.minimum(open_, close) * (1 - rng.uniform(0, 0.02, n))
        df = pd.DataFrame({"Open": open_, "High": high, "Low": low, "Close": close}, index=pd.bdate_range("2024-01-01", periods=n))
        cfg = bt.Config(k=0.5, vol_target=0.02)
        _, trades = bt.simulate(df, df["Close"], is_etf=True, cfg=cfg)

        entries = {}
        for i in range(1, n):
            sig = build_signal("X", df.iloc[:i], k=0.5, vol_target=0.02)
            if sig.tradable and df["High"].iloc[i] >= sig.target(df["Open"].iloc[i]):
                entries[df.index[i]] = sig.weight
        self.assertGreater(len(trades), 30)
        self.assertEqual(list(trades.index), list(entries))
        np.testing.assert_allclose(trades["weight"].to_numpy(), list(entries.values()))


class InfraTest(unittest.TestCase):
    def test_rate_limiter_spaces_calls(self):
        clock = [0.0]
        slept = []

        def sleep(sec):
            slept.append(sec)
            clock[0] += sec

        limiter = RateLimiter(0.5, clock=lambda: clock[0], sleep=sleep)
        for _ in range(4):
            limiter.wait()
        self.assertAlmostEqual(clock[0], 1.5)      # 4번 호출 = 간격 3번
        self.assertEqual(len(slept), 3)

    def test_live_requires_explicit_confirmation(self):
        env = {"KIS_ENV": "live", "KIS_LIVE_APP_KEY": "a", "KIS_LIVE_APP_SECRET": "b", "KIS_LIVE_ACCOUNT": "12345678-01"}
        with self.assertRaises(ConfigError):
            load_settings(environ=env)
        live = load_settings(environ={**env, "KIS_LIVE_CONFIRM": "YES_REAL_MONEY"})
        self.assertEqual((live.env, live.account_no, live.account_prod), ("live", "12345678", "01"))
        self.assertIn("9443", live.rest_url)

    def test_paper_uses_paper_keys_only(self):
        env = {"KIS_PAPER_APP_KEY": "pk", "KIS_PAPER_APP_SECRET": "ps", "KIS_PAPER_ACCOUNT": "5012345601",
               "KIS_LIVE_APP_KEY": "LIVE", "KIS_LIVE_APP_SECRET": "LIVE", "KIS_LIVE_ACCOUNT": "99999999-01"}
        s = load_settings(environ=env)
        self.assertEqual((s.env, s.app_key, s.account_no), ("paper", "pk", "50123456"))
        self.assertIn("openapivts", s.rest_url)
        with self.assertRaises(ConfigError):
            load_settings(environ={"KIS_ENV": "paper"})

    def test_client_order_request_shape_and_rate_limit_retry(self):
        tmp = tempfile.mkdtemp()
        calls = []

        class Resp:
            def __init__(self, status, payload):
                self.status_code, self._payload, self.headers = status, payload, {}

            def json(self):
                return self._payload

        class Session:
            def post(self, url, **kw):
                calls.append(("TOKEN", url, None, None))
                return Resp(200, {"access_token": "tok", "access_token_token_expired": "2099-01-01 00:00:00"})

            def request(self, method, url, headers=None, params=None, data=None, timeout=None):
                calls.append((method, url, headers, data))
                if sum(c[0] == "POST" for c in calls) == 1:
                    return Resp(500, {"rt_cd": "1", "msg_cd": "EGW00201", "msg1": "초당 거래건수를 초과하였습니다."})
                return Resp(200, {"rt_cd": "0", "output": {"ODNO": "0000123"}})

        waits = []

        class Limiter:
            def wait(self):
                waits.append(1)

        import kisbot.kis_client as kc
        kc.time.sleep = lambda s: None
        client = KisClient(make_settings(tmp), limiter=Limiter(), session=Session())
        self.assertEqual(client.order_market("buy", "069500", 3), "0000123")
        posts = [c for c in calls if c[0] == "POST"]
        self.assertEqual(len(posts), 2)                       # 한도 초과 응답 -> 1번 재시도
        self.assertEqual(len(waits), 3)                       # 토큰 1 + 주문 2: 모든 호출이 제한기를 거친다
        self.assertTrue(posts[0][1].startswith("https://openapivts.koreainvestment.com:29443/"))
        self.assertEqual(posts[0][2]["tr_id"], "VTTC0012U")   # 모의투자 매수 TR
        body = json.loads(posts[0][3])
        self.assertEqual((body["PDNO"], body["ORD_DVSN"], body["ORD_QTY"], body["ORD_UNPR"]), ("069500", "01", "3", "0"))
        self.assertEqual(sum(c[0] == "TOKEN" for c in calls), 1)
        with self.assertRaises(KisError):                     # 실전 TR 을 모의 환경에서 보내려 하면 막는다
            client._call("POST", "/x", "TTTC0012U", body={})

    def test_ws_parses_ticks_and_encrypted_fill(self):
        from Crypto.Cipher import AES
        from Crypto.Util.Padding import pad

        rec = ["069500", "093001", "50500", "2", "500", "1.00", "50400", "50000"] + ["0"] * 38
        self.assertEqual(parse_ticks(2, "^".join(rec + rec))[1], Tick("069500", "093001", 50500.0, 50000.0))

        ticks, fills = [], []

        async def on_tick(t):
            ticks.append(t)

        async def on_fill(f):
            fills.append(f)

        ws = KisWebSocket(make_settings(tempfile.mkdtemp(), hts_id="myid"), lambda: "k", on_tick, on_fill)
        key, iv = "k" * 32, "i" * 16
        fields = ["myid", "1234567801", "0000123", "", "02", "0", "00", "0", "069500", "19", "50500", "093002", "0", "2", "1", "", "19", "홍길동"]
        cipher = b64encode(AES.new(key.encode(), AES.MODE_CBC, iv.encode()).encrypt(pad("^".join(fields).encode(), 16))).decode()

        async def scenario():
            await ws.handle(json.dumps({"header": {"tr_id": "H0STCNI9", "tr_key": "myid", "encrypt": "Y"},
                                        "body": {"rt_cd": "0", "msg1": "SUBSCRIBE SUCCESS", "output": {"iv": iv, "key": key}}}))
            await ws.handle("0|H0STCNT0|001|" + "^".join(rec))
            await ws.handle("1|H0STCNI9|001|" + cipher)

        run(scenario())
        self.assertEqual(len(ticks), 1)
        self.assertEqual(fills, [Fill("0000123", "buy", "069500", 19, 50500.0, "093002", False)])

    def test_error_logs_go_to_slack_once(self):
        import logging

        notifier = FakeNotifier()
        logger = logging.getLogger("kisbot.test")
        handler = SlackLogHandler(notifier)
        logger.addHandler(handler)
        logger.propagate = False
        try:
            logger.info("정보 로그는 안 감")
            logger.error("주문 실패")
            logger.error("주문 실패")
        finally:
            logger.removeHandler(handler)
        self.assertEqual(len(notifier.messages), 1)
        self.assertIn("주문 실패", notifier.messages[0])


if __name__ == "__main__":
    unittest.main()
