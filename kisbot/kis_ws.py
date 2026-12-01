"""한국투자증권 실시간 웹소켓: 체결가(H0STCNT0) + 내 주문 체결통보(H0STCNI0/H0STCNI9)."""
from __future__ import annotations

import asyncio
import json
import logging
from base64 import b64decode
from dataclasses import dataclass

from .config import Settings

log = logging.getLogger("kisbot.ws")

PRICE_TR = "H0STCNT0"
# 체결가 레코드에서 쓰는 필드 위치: 종목코드, 체결시각, 현재가, 시가
P_TICKER, P_TIME, P_PRICE, P_OPEN = 0, 1, 2, 7
# 체결통보 레코드 필드 위치
F_ORDER_NO, F_SIDE, F_TICKER, F_QTY, F_PRICE, F_TIME, F_REJECTED, F_FILLED = 2, 4, 8, 9, 10, 11, 12, 13


@dataclass(frozen=True)
class Tick:
    ticker: str
    time: str      # HHMMSS
    price: float
    open: float


@dataclass(frozen=True)
class Fill:
    order_no: str
    side: str      # "buy" | "sell"
    ticker: str
    qty: int
    price: float
    time: str
    rejected: bool


def decrypt(key: str, iv: str, cipher_text: str) -> str:
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import unpad

    cipher = AES.new(key.encode("utf-8"), AES.MODE_CBC, iv.encode("utf-8"))
    return unpad(cipher.decrypt(b64decode(cipher_text)), AES.block_size).decode("utf-8")


def parse_ticks(count: int, payload: str) -> list[Tick]:
    fields = payload.split("^")
    size = len(fields) // max(count, 1)
    ticks = []
    for i in range(count):
        rec = fields[i * size:(i + 1) * size]
        ticks.append(Tick(rec[P_TICKER], rec[P_TIME], float(rec[P_PRICE]), float(rec[P_OPEN])))
    return ticks


def parse_fill(payload: str) -> Fill | None:
    """체결통보 1건. 접수 통보(체결여부 != 2)는 거부일 때만 돌려준다."""
    rec = payload.split("^")
    rejected = rec[F_REJECTED] == "1"
    if rec[F_FILLED] != "2" and not rejected:
        return None
    return Fill(
        order_no=rec[F_ORDER_NO],
        side="sell" if rec[F_SIDE] == "01" else "buy",
        ticker=rec[F_TICKER],
        qty=int(rec[F_QTY] or 0),
        price=float(rec[F_PRICE] or 0),
        time=rec[F_TIME],
        rejected=rejected,
    )


class KisWebSocket:
    """끊기면 자동으로 다시 붙는다. 콜백은 코루틴 함수(on_tick(Tick), on_fill(Fill))."""

    def __init__(self, settings: Settings, get_approval_key, on_tick, on_fill, on_status=None,
                 idle_timeout: float = 120.0):
        self.s = settings
        self._get_approval_key = get_approval_key
        self._on_tick = on_tick
        self._on_fill = on_fill
        self._on_status = on_status
        self.idle_timeout = idle_timeout
        self.fill_tr = "H0STCNI9" if settings.is_paper else "H0STCNI0"
        self._crypto: dict[str, tuple[str, str]] = {}   # tr_id -> (key, iv)
        self.connected = False

    def _subscribe_message(self, approval_key: str, tr_id: str, tr_key: str) -> str:
        return json.dumps({
            "header": {"approval_key": approval_key, "custtype": "P", "tr_type": "1", "content-type": "utf-8"},
            "body": {"input": {"tr_id": tr_id, "tr_key": tr_key}},
        })

    async def run(self, tickers) -> None:
        import websockets

        backoff = 1.0
        failures = 0
        while True:
            try:
                approval_key = await asyncio.to_thread(self._get_approval_key)
                async with websockets.connect(f"{self.s.ws_url}/tryitout") as ws:
                    for ticker in tickers:
                        await ws.send(self._subscribe_message(approval_key, PRICE_TR, ticker))
                        await asyncio.sleep(0.1)   # 구독 요청도 간격을 둔다
                    if self.s.hts_id:
                        await ws.send(self._subscribe_message(approval_key, self.fill_tr, self.s.hts_id))
                    self.connected = True
                    backoff = 1.0
                    await self._status("실시간 시세 연결됨")
                    while True:
                        raw = await asyncio.wait_for(ws.recv(), timeout=self.idle_timeout)
                        await self.handle(raw, ws)
            except asyncio.CancelledError:
                raise
            except Exception as exc:   # 연결 문제는 종류가 다양하다 -> 기록하고 재접속
                log.warning("웹소켓 끊김(%s) -> %.0f초 후 재접속", type(exc).__name__, backoff)
                if self.connected:
                    failures = 0
                    await self._status(f"실시간 시세 끊김({type(exc).__name__}), 재접속 시도")
                self.connected = False
                failures += 1
                if failures == 5:   # 시세가 없으면 매수가 일어나지 않는다 -> 조용히 넘어가지 않고 알린다
                    log.error("실시간 시세에 5회 연속 접속 실패(%s): 돌파 감시가 멈춰 있습니다", type(exc).__name__)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    async def _status(self, text: str) -> None:
        if self._on_status:
            await self._on_status(text)

    async def handle(self, raw: str, ws=None) -> None:
        """수신 메시지 1건 처리. 콜백 예외가 수신 루프를 죽이지 않게 여기서 막는다."""
        try:
            if raw and raw[0] in "01":
                encrypted, tr_id, count, payload = raw.split("|", 3)
                if tr_id == PRICE_TR:
                    for tick in parse_ticks(int(count), payload):
                        await self._on_tick(tick)
                elif tr_id == self.fill_tr:
                    if encrypted == "1":
                        key, iv = self._crypto[tr_id]
                        payload = decrypt(key, iv, payload)
                    fill = parse_fill(payload)
                    if fill:
                        await self._on_fill(fill)
                return
            msg = json.loads(raw)
            tr_id = msg.get("header", {}).get("tr_id", "")
            if tr_id == "PINGPONG":
                if ws is not None:
                    await ws.pong(raw)
                return
            body = msg.get("body") or {}
            if body.get("rt_cd") not in (None, "0"):
                log.error("웹소켓 구독 실패 %s: %s", tr_id, body.get("msg1", ""))
            output = body.get("output") or {}
            if "key" in output and "iv" in output:
                self._crypto[tr_id] = (output["key"], output["iv"])
        except Exception:
            log.exception("웹소켓 메시지 처리 실패")
