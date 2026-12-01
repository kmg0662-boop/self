"""슬랙 웹훅 알림. 알림이 느리거나 실패해도 매매 로직이 멈추지 않도록 별도 스레드에서 보낸다."""
from __future__ import annotations

import logging
import queue
import threading
import time

import requests

log = logging.getLogger("kisbot.notifier")


class SlackNotifier:
    def __init__(self, webhook_url: str, prefix: str = "", post=requests.post):
        self.webhook_url = webhook_url
        self.prefix = prefix
        self._post = post
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._thread: threading.Thread | None = None
        if webhook_url:
            self._thread = threading.Thread(target=self._worker, name="slack", daemon=True)
            self._thread.start()
        else:
            log.warning("SLACK_WEBHOOK_URL 이 비어 있어 슬랙 알림 없이 로그만 남깁니다.")

    def send(self, text: str) -> None:
        message = f"{self.prefix} {text}".strip()
        log.info("[알림] %s", message)
        if self._thread:
            self._queue.put(message)

    def _worker(self) -> None:
        while True:
            message = self._queue.get()
            if message is None:
                return
            for attempt in range(3):
                try:
                    resp = self._post(self.webhook_url, json={"text": message}, timeout=5)
                    if resp.status_code == 200:
                        break
                    log.warning("슬랙 응답 코드 %s", resp.status_code)
                except requests.RequestException as exc:
                    log.warning("슬랙 전송 실패(%d회차): %s", attempt + 1, type(exc).__name__)
                time.sleep(1 + attempt)

    def close(self, timeout: float = 5.0) -> None:
        """남은 알림을 보내고 종료한다."""
        if self._thread:
            self._queue.put(None)
            self._thread.join(timeout)


class SlackLogHandler(logging.Handler):
    """ERROR 이상의 로그를 슬랙으로 보낸다. 같은 메시지는 throttle_sec 동안 한 번만 보낸다."""

    def __init__(self, notifier: SlackNotifier, throttle_sec: float = 60.0):
        super().__init__(level=logging.ERROR)
        self.notifier = notifier
        self.throttle_sec = throttle_sec
        self._last_sent: dict[str, float] = {}

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == log.name:  # 알림 모듈 자신의 로그는 다시 보내지 않는다(무한 반복 방지)
            return
        try:
            text = record.getMessage()
            now = time.monotonic()
            if now - self._last_sent.get(text, -1e9) < self.throttle_sec:
                return
            self._last_sent[text] = now
            self.notifier.send(f"🚨 에러 [{record.name}] {text}")
        except Exception:  # 로깅 핸들러는 절대 예외를 밖으로 던지지 않는다
            self.handleError(record)
