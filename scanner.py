import asyncio
import json
import logging
import os
import time
from urllib.parse import quote

import aiohttp
import websockets

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
PUMPPORTAL_API_KEY = os.getenv("PUMPPORTAL_API_KEY", "").strip()
SCAN_SECONDS = int(os.getenv("SCAN_SECONDS", "210"))
MAX_ALERTS = int(os.getenv("MAX_ALERTS_PER_RUN", "25"))
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")

logging.basicConfig(level=LOG_LEVEL, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("pumpfun-scanner")

TELEGRAM_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
PUMP_WS = "wss://pumpportal.fun/api/data"


async def telegram_get_chats(session):
    """Find chats that have started the bot. User must send /start first."""
    try:
        async with session.get(f"{TELEGRAM_API}/getUpdates", params={"limit": 100}, timeout=20) as r:
            data = await r.json(content_type=None)
        if not data.get("ok"):
            log.error("Telegram getUpdates failed: %s", data)
            return set()
        chats = set()
        for update in data.get("result", []):
            msg = update.get("message") or update.get("edited_message") or update.get("channel_post") or {}
            chat_id = (msg.get("chat") or {}).get("id")
            if chat_id is not None:
                chats.add(chat_id)
        return chats
    except Exception:
        log.exception("Could not retrieve Telegram chats")
        return set()


async def telegram_send(session, chat_ids, message):
    for chat_id in chat_ids:
        try:
            async with session.post(
                f"{TELEGRAM_API}/sendMessage",
                json={"chat_id": chat_id, "text": message, "disable_web_page_preview": True},
                timeout=20,
            ) as r:
                data = await r.json(content_type=None)
            if not data.get("ok"):
                log.warning("Telegram sendMessage failed for chat %s: %s", chat_id, data)
        except Exception:
            log.exception("Telegram send failed")


def make_alert(event):
    mint = event.get("mint") or event.get("tokenAddress")
    if not mint:
        return None
    name = event.get("name") or "Nume indisponibil"
    symbol = event.get("symbol") or "?"
    cap = event.get("marketCapSol")
    cap_line = f"\nMarket cap raportat: {cap} SOL" if cap is not None else ""
    link = f"https://pump.fun/coin/{quote(str(mint), safe='')}"
    return (
        "🆕 TOKEN NOU DETECTAT PE PUMP.FUN\n\n"
        f"Nume: {name}\n"
        f"Simbol: ${symbol}\n"
        f"Mint: {mint}{cap_line}\n"
        f"Link: {link}\n\n"
        "⚠️ Alertă de lansare, NU recomandare de cumpărare. "
        "Acest scanner nu verifică încă lichiditatea, distribuția holderilor, "
        "contractul sau riscul de rug pull."
    )


async def scan(session, chat_ids):
    uri = PUMP_WS
    if PUMPPORTAL_API_KEY:
        uri += f"?api-key={quote(PUMPPORTAL_API_KEY, safe='')}"
    deadline = time.monotonic() + SCAN_SECONDS
    seen_this_run = set()
    alerts_sent = 0

    while time.monotonic() < deadline and alerts_sent < MAX_ALERTS:
        try:
            log.info("Connecting to PumpPortal new-token stream")
            async with websockets.connect(uri, ping_interval=20, ping_timeout=20, close_timeout=5) as ws:
                await ws.send(json.dumps({"method": "subscribeNewToken"}))
                log.info("Subscribed; scanning for up to %s seconds", SCAN_SECONDS)
                while time.monotonic() < deadline and alerts_sent < MAX_ALERTS:
                    remaining = max(1, deadline - time.monotonic())
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                    except asyncio.TimeoutError:
                        break
                    try:
                        event = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    mint = event.get("mint") or event.get("tokenAddress")
                    if not mint or mint in seen_this_run:
                        continue
                    seen_this_run.add(mint)
                    message = make_alert(event)
                    if message and chat_ids:
                        await telegram_send(session, chat_ids, message)
                        alerts_sent += 1
                        log.info("Alerted token %s", mint)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("PumpPortal connection error; retrying shortly")
            await asyncio.sleep(5)

    log.info("Scan finished. Alerts sent: %s", alerts_sent)


async def main():
    timeout = aiohttp.ClientTimeout(total=25)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        chats = await telegram_get_chats(session)
        if not chats:
            raise RuntimeError(
                "Nu am găsit niciun chat Telegram. Deschide botul și trimite /start, apoi rulează din nou workflow-ul."
            )
        await scan(session, chats)


if __name__ == "__main__":
    asyncio.run(main())
