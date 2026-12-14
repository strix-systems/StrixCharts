"""
server/local_live.py — Live mode for local-file symbols.

Watches today's CSV for a local symbol, streams new trades to the browser via WebSocket.
Independent from Binance's live.py (which handles aggTrades + request-weight budgeting).

Message shapes:
  → server sends:
      {"type": "hello",  "symbol": str, "day": "YYYY-MM-DD", "tick": float, "point_value": float}
      {"type": "trades", "trades": [{"t": ms, "p": price, "q": size, "s": sell_bool}, ...]}
      {"type": "roll",   "day": "YYYY-MM-DD"}  (UTC day rolled over)
      {"type": "error",  "message": str}
  ← browser sends: (nothing yet — one-way stream)
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path

from fastapi import WebSocket, WebSocketDisconnect

from . import local


POLL_INTERVAL_S = 0.3
HELLO_READ_BYTES = 4096


def _parse_line(line: str) -> dict | None:
    """Parse one CSV line → trade dict, or None if unparseable."""
    try:
        parts = line.strip().split(",")
        if len(parts) < 4:
            return None
        dt_s = parts[0].rstrip("Z").rstrip()
        # Accept both '2026-12-14T07:00:00' and '2026-12-14T07:00:00.000'
        dt = datetime.fromisoformat(dt_s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ms = int(dt.timestamp() * 1000)
        return {
            "t": ms,
            "p": float(parts[1]),
            "q": float(parts[2]),
            "s": parts[3].strip().lower() == "sell",
        }
    except (ValueError, IndexError):
        return None


def _utc_today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _day_file(folder: Path, symbol: str, day: str) -> Path:
    return folder / f"{symbol}_{day}.csv"


def _skip_header(fh) -> int:
    """Read + discard header line; return byte offset after header."""
    fh.seek(0)
    fh.readline()
    return fh.tell()


async def stream_local_live(ws: WebSocket, symbol: str, since_ms: int = 0) -> None:
    """Keep-alive WebSocket loop that tails the local CSV for `symbol`."""
    info = local.SYMBOLS.get(symbol)
    if not info or info.get("source") != "local":
        await ws.send_json({"type": "error", "message": f"not a local symbol: {symbol}"})
        await ws.close()
        return

    folder = Path(info["folder"])
    if not folder.exists():
        await ws.send_json({"type": "error", "message": f"folder missing: {folder}"})
        await ws.close()
        return

    current_day = _utc_today()
    f = _day_file(folder, symbol, current_day)

    # Wait up to 60s for today's file to appear (daemon may be starting)
    waited = 0
    while not f.exists() and waited < 60:
        await asyncio.sleep(1)
        waited += 1
    if not f.exists():
        await ws.send_json({"type": "error", "message": f"no file yet: {f.name}"})
        await ws.close()
        return

    await ws.send_json({
        "type": "hello",
        "symbol": symbol,
        "day": current_day,
        "tick": info.get("tick"),
        "point_value": info.get("point_value"),
    })

    # Starting position
    #   since_ms <= 0 (default): seek to EOF, only stream new trades
    #   since_ms > 0:            scan forward to the first trade with t > since_ms,
    #                            backfill it and newer, then tail
    with f.open("rb") as fh:
        _skip_header(fh)
        if since_ms <= 0:
            fh.seek(0, 2)
            last_pos = fh.tell()
        else:
            # scan file for trades with t > since_ms and send them in chunks
            header_end = fh.tell()
            raw = fh.read()
            text = raw.decode("utf-8", errors="replace")
            backfill = []
            for line in text.split("\n"):
                if not line.strip():
                    continue
                trade = _parse_line(line)
                if trade is not None and trade["t"] > since_ms:
                    backfill.append(trade)
            if backfill:
                CHUNK = 5000
                for i in range(0, len(backfill), CHUNK):
                    await ws.send_json({"type": "trades", "trades": backfill[i : i + CHUNK]})
            last_pos = header_end + len(raw)

    try:
        while True:
            # Day rollover?
            new_day = _utc_today()
            if new_day != current_day:
                current_day = new_day
                f = _day_file(folder, symbol, current_day)
                # Wait for new file
                waited = 0
                while not f.exists() and waited < 120:
                    await asyncio.sleep(1)
                    waited += 1
                if not f.exists():
                    await ws.send_json({"type": "error", "message": f"no file for new day: {f.name}"})
                    return
                await ws.send_json({"type": "roll", "day": current_day})
                last_pos = 0
                with f.open("rb") as fh:
                    last_pos = _skip_header(fh)

            # Tail
            try:
                size = f.stat().st_size
            except FileNotFoundError:
                await asyncio.sleep(POLL_INTERVAL_S)
                continue

            if size > last_pos:
                with f.open("rb") as fh:
                    fh.seek(last_pos)
                    raw = fh.read(size - last_pos)
                last_pos = size
                text = raw.decode("utf-8", errors="replace")
                # keep trailing partial line for next read if present
                if not text.endswith("\n"):
                    cut = text.rfind("\n")
                    if cut >= 0:
                        tail = text[cut + 1:]
                        text = text[: cut + 1]
                        # push back the partial
                        last_pos -= len(tail.encode("utf-8"))
                trades = []
                for line in text.split("\n"):
                    if not line.strip():
                        continue
                    trade = _parse_line(line)
                    if trade is not None:
                        trades.append(trade)
                if trades:
                    await ws.send_json({"type": "trades", "trades": trades})

            await asyncio.sleep(POLL_INTERVAL_S)

    except WebSocketDisconnect:
        return
    except RuntimeError:
        # ws closed mid-send
        return
