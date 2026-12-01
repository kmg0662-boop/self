"""실행: python -m kisbot   (설정은 .env, 예시는 .env.example)"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from logging.handlers import RotatingFileHandler

from .bot import TradingBot
from .config import ConfigError, load_settings
from .kis_client import KisClient
from .notifier import SlackLogHandler, SlackNotifier
from .risk import DayState


def main() -> int:
    parser = argparse.ArgumentParser(description="변동성 돌파 자동매매 봇 (한국투자증권 Open API)")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--check", action="store_true", help="매매 없이 설정·토큰·잔고·슬랙만 점검하고 종료")
    args = parser.parse_args()

    try:
        settings = load_settings(args.env_file)
    except ConfigError as exc:
        print(f"설정 오류: {exc}", file=sys.stderr)
        return 2

    settings.state_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s | %(message)s")
    handlers = [logging.StreamHandler(), RotatingFileHandler(settings.state_dir / "kisbot.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")]
    notifier = SlackNotifier(settings.slack_webhook_url, prefix=f"[{settings.label}]")
    handlers.append(SlackLogHandler(notifier))
    for handler in handlers:
        handler.setFormatter(fmt)
    logging.basicConfig(level=logging.INFO, handlers=handlers)
    log = logging.getLogger("kisbot")

    broker = KisClient(settings)
    try:
        if args.check:
            balance = broker.balance()
            notifier.send(f"✅ 점검 통과 | 총평가 {balance.equity:,.0f}원 | 예수금 {balance.cash:,.0f}원 | 보유 {len(balance.holdings)}종목")
            return 0
        state = DayState(settings.state_dir / f"state_{settings.env}.json")
        asyncio.run(TradingBot(settings, broker, notifier, state).run())
        return 0
    except KeyboardInterrupt:
        notifier.send("⏸️ 사용자가 중단함 (보유 물량은 그대로입니다)")
        return 130
    except Exception:
        log.exception("봇이 예외로 종료됨 (보유 물량을 직접 확인하세요)")
        return 1
    finally:
        notifier.close()


if __name__ == "__main__":
    sys.exit(main())
