"""안전장치의 '기억': 당일 손실 한도, 중복 매수 방지 플래그, 봇이 산 물량.

파일(JSON)에 저장하므로 봇이 중간에 죽었다 살아나도 플래그가 유지된다.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

log = logging.getLogger("kisbot.risk")


class DayState:
    def __init__(self, path: Path):
        self.path = path
        self.date = ""                        # YYYY-MM-DD (KST)
        self.start_equity = 0.0               # 당일 기준 자산(손실 한도 계산의 분모)
        self.halted = False                   # True 면 당일 신규 매매 전면 중단
        self.halt_reason = ""
        self.bought_today: list[str] = []     # 중복 매수 방지 플래그
        self.positions: dict[str, dict] = {}  # 봇이 산 물량 {종목: {"qty": n, "buy_date": d}}
        self.exited_today: list[str] = []     # 중복 매도 방지 플래그
        self.trades_today = 0
        if path.exists():
            self.__dict__.update({k: v for k, v in json.loads(path.read_text()).items() if k in self.__dict__})

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({k: v for k, v in self.__dict__.items() if k != "path"}, ensure_ascii=False, indent=1))
        os.replace(tmp, self.path)   # 쓰다가 죽어도 파일이 깨지지 않게 통째로 교체

    def roll(self, today: str) -> bool:
        """날짜가 바뀌었으면 당일 플래그를 초기화한다(보유 물량은 유지). 바뀌었으면 True."""
        if self.date == today:
            return False
        self.date = today
        self.start_equity = 0.0
        self.halted, self.halt_reason = False, ""
        self.bought_today, self.exited_today, self.trades_today = [], [], 0
        self.save()
        return True


class RiskManager:
    def __init__(self, state: DayState, daily_loss_limit: float, max_positions: int):
        self.state = state
        self.daily_loss_limit = daily_loss_limit
        self.max_positions = max_positions

    def day_return(self, equity: float) -> float:
        if self.state.start_equity <= 0:
            return 0.0
        return equity / self.state.start_equity - 1

    def breached(self, equity: float) -> bool:
        """당일 손실 한도에 닿았는가."""
        return self.state.start_equity > 0 and self.day_return(equity) <= self.daily_loss_limit

    def halt(self, reason: str) -> None:
        self.state.halted, self.state.halt_reason = True, reason
        self.state.save()

    def block_reason(self, ticker: str) -> str | None:
        """매수하면 안 되는 이유. 사도 되면 None."""
        s = self.state
        if s.halted:
            return f"매매 중단 상태({s.halt_reason})"
        if s.start_equity <= 0:
            return "기준 자산 미확정"
        if ticker in s.bought_today:
            return "오늘 이미 매수한 종목"
        if ticker in s.positions:
            return "이미 보유 중인 종목"
        if len(s.positions) >= self.max_positions:
            return "최대 보유 종목 수 도달"
        return None

    def mark_bought(self, ticker: str, qty: int) -> None:
        """주문을 보내기 '전에' 불러서 플래그를 먼저 세운다."""
        s = self.state
        s.bought_today.append(ticker)
        s.positions[ticker] = {"qty": qty, "buy_date": s.date}
        s.trades_today += 1
        s.save()

    def mark_exited(self, ticker: str) -> None:
        s = self.state
        s.positions.pop(ticker, None)
        if ticker not in s.exited_today:
            s.exited_today.append(ticker)
        s.save()
