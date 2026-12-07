#!/usr/bin/env python3
"""Нагрузочная проверка WS-звонка (этап 9).

Инструмент, а не доказательство: без живого сервера, ключа Groq и настоящего
микрофона он не запускается. Скрипт открывает N соединений с подписанным
пропуском, ждёт `session`, шлёт heartbeat и считает задержку ответа. Звук не
синтезируется — это проверка транспорта и памяти, а не качества речи.

Запуск (на сервере, где есть доступ к `wss://…/voice/ws`):

    PYTHONPATH=. python3 scripts/voice_load.py \
        --url wss://rag.example.ru/voice/ws \
        --token "$CALL_TOKEN" \
        --sessions 10 --seconds 60

`CALL_TOKEN` — обычная ссылка из бота/сайта (`t=…`) или подписанный пропуск;
скрипт не хранит и не печатает его. Результаты печатаются в консоль и, если
указан `--json`, сохраняются в файл — в репозиторий, а не в /tmp.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from dataclasses import asdict, dataclass, field

try:  # websockets ставится вместе с uvicorn[standard]
    import websockets
except ImportError as exc:  # pragma: no cover - зависит от окружения
    raise SystemExit("нет пакета websockets: установите uvicorn[standard]") from exc


@dataclass
class Sample:
    ok: bool
    hello_ms: float = 0.0
    pong_ms: float = 0.0
    error: str = ""


@dataclass
class Report:
    sessions: int = 0
    seconds: int = 0
    opened: int = 0
    failed: int = 0
    hello_ms: list[float] = field(default_factory=list)
    pong_ms: list[float] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


async def one(url: str, token: str, seconds: int) -> Sample:
    target = f"{url}?t={token}"
    started = time.perf_counter()
    try:
        async with websockets.connect(target, open_timeout=15, ping_interval=None) as ws:
            hello_raw = await asyncio.wait_for(ws.recv(), timeout=15)
            hello_ms = (time.perf_counter() - started) * 1000
            try:
                hello = json.loads(hello_raw if isinstance(hello_raw, str) else hello_raw.decode("utf-8"))
            except Exception:
                hello = {}
            if hello.get("t") != "session":
                return Sample(False, hello_ms=hello_ms, error=f"вместо session: {str(hello)[:120]}")
            pong = 0.0
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                sent = time.perf_counter()
                await ws.send(json.dumps({"t": "ping", "at": int(time.time() * 1000)}))
                reply = await asyncio.wait_for(ws.recv(), timeout=10)
                if isinstance(reply, str) and '"pong"' in reply:
                    pong = (time.perf_counter() - sent) * 1000
                await asyncio.sleep(1.0)
            return Sample(True, hello_ms=hello_ms, pong_ms=pong)
    except Exception as exc:  # сеть, токен, лимит сессий
        return Sample(False, error=f"{type(exc).__name__}: {str(exc)[:160]}")


def pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))
    return round(ordered[index], 1)


async def main() -> None:
    parser = argparse.ArgumentParser(description="Нагрузка WS-звонка MedAP")
    parser.add_argument("--url", required=True, help="wss://…/voice/ws")
    parser.add_argument("--token", required=True, help="подписанный пропуск (не печатается)")
    parser.add_argument("--sessions", type=int, default=1)
    parser.add_argument("--seconds", type=int, default=30)
    parser.add_argument("--json", default="")
    args = parser.parse_args()

    report = Report(sessions=args.sessions, seconds=args.seconds)
    samples = await asyncio.gather(*(one(args.url, args.token, args.seconds) for _ in range(args.sessions)))
    for sample in samples:
        if sample.ok:
            report.opened += 1
            report.hello_ms.append(sample.hello_ms)
            if sample.pong_ms:
                report.pong_ms.append(sample.pong_ms)
        else:
            report.failed += 1
            report.errors.append(sample.error)

    table = {
        "sessions": report.sessions,
        "opened": report.opened,
        "failed": report.failed,
        "hello_p50_ms": pct(report.hello_ms, 0.50),
        "hello_p95_ms": pct(report.hello_ms, 0.95),
        "pong_p50_ms": pct(report.pong_ms, 0.50),
        "pong_p95_ms": pct(report.pong_ms, 0.95),
        "errors": report.errors[:10],
    }
    print(json.dumps(table, ensure_ascii=False, indent=2))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as handle:
            json.dump({**table, "samples": [asdict(s) for s in samples]}, handle, ensure_ascii=False, indent=2)
    if statistics.mean(report.hello_ms or [0]) <= 0:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
