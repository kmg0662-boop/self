"""환경변수(.env) -> 설정 객체. 모의투자와 실전 계좌/키를 완전히 분리한다."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

LIVE_CONFIRM_PHRASE = "YES_REAL_MONEY"

REST_URLS = {
    "paper": "https://openapivts.koreainvestment.com:29443",
    "live": "https://openapi.koreainvestment.com:9443",
}
WS_URLS = {
    "paper": "ws://ops.koreainvestment.com:31000",
    "live": "ws://ops.koreainvestment.com:21000",
}
# REST 호출 사이 최소 간격(초). 한도는 실전 초당 20건, 모의 초당 2건 -> 여유를 두고 잡는다.
MIN_CALL_INTERVAL = {"paper": 0.55, "live": 0.07}
MAX_WS_SUBSCRIPTIONS = 40


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    env: str                      # "paper" | "live"
    app_key: str
    app_secret: str
    account_no: str               # 계좌번호 앞 8자리
    account_prod: str             # 계좌번호 뒤 2자리
    hts_id: str                   # 체결통보 구독용 (없으면 체결 알림 대신 주문 접수 알림만)
    slack_webhook_url: str
    universe: tuple[str, ...]
    k: float = 0.5
    ma_window: int = 20
    exit_mode: str = "next_open"  # "next_open" | "close"
    daily_loss_limit: float = -0.02
    max_position_pct: float = 0.10
    max_positions: int = 5
    vol_target: float = 0.02      # 0 이면 끔
    market_filter_ticker: str = "069500"
    market_filter_ma: int = 60    # 0 이면 끔
    max_chase_pct: float = 0.005  # 돌파가보다 이만큼 넘게 올라가 있으면 추격 매수하지 않음
    risk_poll_sec: float = 10.0
    dry_run: bool = False         # True 면 주문을 실제로 보내지 않음
    state_dir: Path = Path(".kisbot")

    @property
    def is_paper(self) -> bool:
        return self.env == "paper"

    @property
    def rest_url(self) -> str:
        return REST_URLS[self.env]

    @property
    def ws_url(self) -> str:
        return WS_URLS[self.env]

    @property
    def min_call_interval(self) -> float:
        return MIN_CALL_INTERVAL[self.env]

    @property
    def label(self) -> str:
        name = "모의투자" if self.is_paper else "실전"
        return f"{name}{' DRY-RUN' if self.dry_run else ''}"


def _flag(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def load_settings(env_file: str | None = ".env", environ: dict | None = None) -> Settings:
    """`.env`를 읽어 Settings를 만든다. 실전은 확인 문구가 없으면 시작을 거부한다."""
    if environ is None:
        if env_file:
            from dotenv import load_dotenv

            load_dotenv(env_file)
        environ = dict(os.environ)

    def get(name: str, default: str = "") -> str:
        return str(environ.get(name, default)).strip()

    env = get("KIS_ENV", "paper").lower()
    if env not in REST_URLS:
        raise ConfigError("KIS_ENV 는 'paper'(모의투자) 또는 'live'(실전) 여야 합니다.")
    if env == "live" and get("KIS_LIVE_CONFIRM") != LIVE_CONFIRM_PHRASE:
        raise ConfigError(
            f"실전 매매는 .env 에 KIS_LIVE_CONFIRM={LIVE_CONFIRM_PHRASE} 를 직접 적어야 시작됩니다. "
            "모의투자에서 충분히 검증했는지 먼저 확인하세요."
        )

    prefix = f"KIS_{env.upper()}_"
    app_key, app_secret, account = get(prefix + "APP_KEY"), get(prefix + "APP_SECRET"), get(prefix + "ACCOUNT")
    missing = [prefix + n for n, v in (("APP_KEY", app_key), ("APP_SECRET", app_secret), ("ACCOUNT", account)) if not v]
    if missing:
        raise ConfigError(f".env 에 값이 없습니다: {', '.join(missing)}")
    digits = account.replace("-", "")
    if len(digits) != 10 or not digits.isdigit():
        raise ConfigError(f"{prefix}ACCOUNT 는 12345678-01 형식(숫자 10자리)이어야 합니다.")

    universe = tuple(t.strip() for t in get("UNIVERSE", "069500,229200").split(",") if t.strip())
    if not universe:
        raise ConfigError("UNIVERSE 에 종목코드를 1개 이상 넣으세요.")
    if len(universe) > MAX_WS_SUBSCRIPTIONS:
        raise ConfigError(f"UNIVERSE 는 실시간 구독 한도 때문에 {MAX_WS_SUBSCRIPTIONS}종목 이하여야 합니다.")

    exit_mode = get("EXIT_MODE", "next_open")
    if exit_mode not in {"next_open", "close"}:
        raise ConfigError("EXIT_MODE 는 'next_open' 또는 'close' 여야 합니다.")
    daily_loss_limit = float(get("DAILY_LOSS_LIMIT", "-0.02"))
    if not -1 < daily_loss_limit < 0:
        raise ConfigError("DAILY_LOSS_LIMIT 는 -0.02 처럼 음수 비율이어야 합니다.")
    max_position_pct = float(get("MAX_POSITION_PCT", "0.10"))
    if not 0 < max_position_pct <= 1:
        raise ConfigError("MAX_POSITION_PCT 는 0 초과 1 이하여야 합니다.")

    return Settings(
        env=env,
        app_key=app_key,
        app_secret=app_secret,
        account_no=digits[:8],
        account_prod=digits[8:],
        hts_id=get("KIS_HTS_ID"),
        slack_webhook_url=get("SLACK_WEBHOOK_URL"),
        universe=universe,
        k=float(get("K", "0.5")),
        ma_window=int(get("MA_WINDOW", "20")),
        exit_mode=exit_mode,
        daily_loss_limit=daily_loss_limit,
        max_position_pct=max_position_pct,
        max_positions=int(get("MAX_POSITIONS", "5")),
        vol_target=float(get("VOL_TARGET", "0.02")),
        market_filter_ticker=get("MARKET_FILTER_TICKER", "069500"),
        market_filter_ma=int(get("MARKET_FILTER_MA", "60")),
        max_chase_pct=float(get("MAX_CHASE_PCT", "0.005")),
        risk_poll_sec=float(get("RISK_POLL_SEC", "10")),
        dry_run=_flag(get("DRY_RUN", "false")),
        state_dir=Path(get("STATE_DIR", ".kisbot")),
    )
