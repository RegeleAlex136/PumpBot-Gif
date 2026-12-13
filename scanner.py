import asyncio
import aiohttp
import json
import os
import logging
import base64
import struct
import time

from urllib.parse import quote

# ==============================
# CONFIGURATION
# ==============================

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")

RPC_URL = os.getenv(
    "SOLANA_RPC_URL",
    "https://api.mainnet-beta.solana.com"
)

PUMP_WS = "wss://pumpportal.fun/api/data"

SCAN_SECONDS = int(os.getenv("SCAN_SECONDS", "240"))
MAX_ALERTS = int(os.getenv("MAX_ALERTS_PER_RUN", "15"))

MIN_LIQUIDITY = 3000

SEEN_TOKENS = set()
CHAT_IDS = set()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)

log = logging.getLogger("PumpBot")


# ==============================
# TELEGRAM
# ==============================

async def telegram_request(session, method, data=None):

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"

    async with session.post(
        url,
        json=data or {},
        timeout=20
    ) as response:

        return await response.json()


async def get_telegram_chats(session):

    result = await telegram_request(
        session,
        "getUpdates"
    )

    if not result.get("ok"):
        log.error("Telegram getUpdates failed")
        return

    for update in result.get("result", []):

        message = update.get("message", {})

        chat = message.get("chat", {})

        chat_id = chat.get("id")

        if chat_id:
            CHAT_IDS.add(chat_id)

    log.info("Telegram chats found: %s", len(CHAT_IDS))


async def send_telegram(session, message):

    if not CHAT_IDS:
        log.warning("No Telegram chat available")
        return

    for chat_id in list(CHAT_IDS):

        try:

            await telegram_request(
                session,
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": message,
                    "disable_web_page_preview": True
                }
            )

        except Exception as error:

            log.error("Telegram error: %s", error)


# ==============================
# SOLANA RPC
# ==============================

async def rpc_call(session, method, params):

    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": method,
        "params": params
    }

    try:

        async with session.post(
            RPC_URL,
            json=payload,
            timeout=15
        ) as response:

            data = await response.json()

            if "error" in data:
                log.warning("RPC error: %s", data["error"])
                return None

            return data.get("result")

    except Exception as error:

        log.warning("RPC request failed: %s", error)
        return None


# ==============================
# MINT SECURITY
# ==============================

async def check_mint(session, mint):

    result = await rpc_call(
        session,
        "getAccountInfo",
        [
            mint,
            {
                "encoding": "jsonParsed",
                "commitment": "confirmed"
            }
        ]
    )

    if not result or not result.get("value"):

        return {
            "mint": "UNKNOWN",
            "freeze": "UNKNOWN",
            "decimals": None
        }

    account = result["value"]

    parsed = (
        account.get("data", {})
        .get("parsed", {})
        .get("info", {})
    )

    if not parsed:

        return {
            "mint": "UNKNOWN",
            "freeze": "UNKNOWN",
            "decimals": None
        }

    mint_authority = parsed.get("mintAuthority")
    freeze_authority = parsed.get("freezeAuthority")

    return {
        "mint": "PASS" if mint_authority is None else "RISK",
        "freeze": "PASS" if freeze_authority is None else "RISK",
        "decimals": parsed.get("decimals"),
        "supply": parsed.get("supply")
    }


# ==============================
# HOLDER ANALYSIS
# ==============================

async def check_holders(session, mint):

    supply_data = await rpc_call(
        session,
        "getTokenSupply",
        [mint]
    )

    largest_data = await rpc_call(
        session,
        "getTokenLargestAccounts",
        [mint]
    )

    if not supply_data or not largest_data:

        return {
            "concentration": None,
            "status": "UNKNOWN"
        }

    try:

        supply = float(
            supply_data["value"]["uiAmountString"]
        )

        accounts = largest_data["value"]

        if supply <= 0:
            raise ValueError("Invalid supply")

        largest_sum = sum(
            float(account["uiAmountString"])
            for account in accounts[:10]
        )

        concentration = (
            largest_sum / supply
        ) * 100

        return {
            "concentration": concentration,
            "status": "HIGH" if concentration > 50 else "OK"
        }

    except Exception as error:

        log.warning("Holder analysis error: %s", error)

        return {
            "concentration": None,
            "status": "UNKNOWN"
        }


# ==============================
# DEXSCREENER
# ==============================

async def get_market_data(session, mint):

    url = (
        "https://api.dexscreener.com"
        f"/token-pairs/v1/solana/{quote(mint, safe='')}"
    )

    try:

        async with session.get(
            url,
            timeout=15
        ) as response:

            if response.status != 200:
                return None

            data = await response.json()

            if not isinstance(data, list) or not data:
                return None

            pairs = [
                pair for pair in data
                if pair.get("chainId") == "solana"
            ]

            if not pairs:
                return None

            return max(
                pairs,
                key=lambda pair: float(
                    (pair.get("liquidity") or {}).get("usd") or 0
                )
            )

    except Exception as error:

        log.warning("DexScreener error: %s", error)
        return None


# ==============================
# MARKET ANALYSIS
# ==============================

def analyze_market(pair):

    if not pair:

        return {
            "liquidity": None,
            "volume": None,
            "buys": None,
            "sells": None,
            "ratio": None
        }

    liquidity = float(
        (pair.get("liquidity") or {}).get("usd") or 0
    )

    volume = float(
        (pair.get("volume") or {}).get("h1") or 0
    )

    transactions = (
        pair.get("txns", {}).get("h1", {})
    )

    buys = int(transactions.get("buys", 0))
    sells = int(transactions.get("sells", 0))

    ratio = (
        buys / sells if sells > 0 else None
    )

    return {
        "liquidity": liquidity,
        "volume": volume,
        "buys": buys,
        "sells": sells,
        "ratio": ratio
    }


# ==============================
# RISK SCORING
# ==============================

def calculate_score(mint, holders, market):

    score = 100
    warnings = []

    # Mint authority

    if mint["mint"] == "RISK":

        score -= 20
        warnings.append("Mint authority active")

    elif mint["mint"] == "UNKNOWN":

        score -= 10
        warnings.append("Mint authority unknown")

    # Freeze authority

    if mint["freeze"] == "RISK":

        score -= 20
        warnings.append("Freeze authority active")

    elif mint["freeze"] == "UNKNOWN":

        score -= 10
        warnings.append("Freeze authority unknown")

    # Holder concentration

    concentration = holders["concentration"]

    if concentration is None:

        score -= 10
        warnings.append("Holder data unavailable")

    elif concentration > 70:

        score -= 25
        warnings.append("High top-10 account concentration")

    elif concentration > 50:

        score -= 15
        warnings.append("Elevated top-10 account concentration")

    # Liquidity

    liquidity = market["liquidity"]

    if liquidity is None:

        score -= 10
        warnings.append("No DEX liquidity data")

    elif liquidity < MIN_LIQUIDITY:

        score -= 20
        warnings.append("Low liquidity")

    # Market activity

    ratio = market["ratio"]

    if ratio is not None:

        if ratio < 0.5:

            score -= 15
            warnings.append("Strong selling pressure")

        elif ratio < 1:

            score -= 5
            warnings.append("More sells than buys")

    else:

        warnings.append("Buy/sell data unavailable")

    score = max(0, min(100, score))

    return score, warnings


# ==============================
# TOKEN REPORT
# ==============================

async def analyze_token(session, token):

    mint_address = token.get("mint")

    if not mint_address:
        return

    if mint_address in SEEN_TOKENS:
        return

    SEEN_TOKENS.add(mint_address)

    name = token.get("name", "Unknown")
    symbol = token.get("symbol", "???")

    creator = token.get("traderPublicKey", "Unknown")

    log.info("Analyzing %s (%s)", name, symbol)

    mint_data = await check_mint(
        session,
        mint_address
    )

    holders = await check_holders(
        session,
        mint_address
    )

    pair = await get_market_data(
        session,
        mint_address
    )

    market = analyze_market(pair)

    score, warnings = calculate_score(
        mint_data,
        holders,
        market
    )

    if score >= 80:
        rating = "PROMISING"
        emoji = "🟢"

    elif score >= 60:
        rating = "MODERATE RISK"
        emoji = "🟡"

    elif score >= 40:
        rating = "HIGH RISK"
        emoji = "🟠"

    else:
        rating = "DANGEROUS"
        emoji = "🔴"

    concentration = holders["concentration"]

    liquidity = market["liquidity"]

    volume = market["volume"]

    ratio = market["ratio"]

    message = f"""
🚀 NEW PUMPFUN TOKEN

Name: {name}
Symbol: {symbol}

📍 SECURITY ANALYSIS

Mint Authority: {mint_data['mint']}
Freeze Authority: {mint_data['freeze']}

Top 10 Token Accounts:
{f"{concentration:.2f}%" if concentration is not None else "UNKNOWN"}

💰 MARKET ANALYSIS

Liquidity: {f"${liquidity:,.0f}" if liquidity is not None else "UNKNOWN"}
1H Volume: {f"${volume:,.0f}" if volume is not None else "UNKNOWN"}

Buys: {market['buys'] if market['buys'] is not None else "UNKNOWN"}
Sells: {market['sells'] if market['sells'] is not None else "UNKNOWN"}

Buy/Sell Ratio:
{f"{ratio:.2f}" if ratio is not None else "UNKNOWN"}

🧠 RISK SCORE: {score}/100

{emoji} {rating}

⚠️ WARNINGS:
{chr(10).join(warnings) if warnings else "No detected warnings"}

👨‍💻 Creator:
{creator}

🔗 Pump.fun:
https://pump.fun/coin/{mint_address}

🔗 DexScreener:
https://dexscreener.com/solana/{mint_address}

⚠️ Informational analysis only.
Not a buy recommendation.
"""

    log.info(
        "Token %s analyzed: %s/100",
        symbol,
        score
    )

    await send_telegram(
        session,
        message
    )


# ==============================
# WEBSOCKET SCANNER
# ==============================

async def scanner():

    if not BOT_TOKEN:

        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN is missing"
        )

    import aiohttp

    async with aiohttp.ClientSession() as session:

        await get_telegram_chats(session)

        if not CHAT_IDS:

            raise RuntimeError(
                "Nu am gasit niciun chat Telegram. "
                "Trimite /start botului si ruleaza din nou."
            )

        await send_telegram(
            session,
            "🤖 PumpBot-Gif started!\n"
            "PumpFun scanner is online."
        )

        import aiohttp

        ws_url = PUMP_WS

        if os.getenv("PUMPPORTAL_API_KEY"):
            ws_url += "?api-key=" + quote(
                os.getenv("PUMPPORTAL_API_KEY")
            )

        alerts = 0

        start_time = time.time()

        while (
            time.time() - start_time < SCAN_SECONDS
            and alerts < MAX_ALERTS
        ):

            try:

                async with session.ws_connect(
                    ws_url,
                    heartbeat=30
                ) as ws:

                    await ws.send_json({
                        "method": "subscribeNewToken"
                    })

                    log.info("Connected to PumpPortal")

                    async for msg in ws:

                        if msg.type != aiohttp.WSMsgType.TEXT:
                            continue

                        try:

                            token = json.loads(msg.data)

                            if not isinstance(token, dict):
                                continue

                            if token.get("txType") != "create":
                                continue

                            if token.get("mint") in SEEN_TOKENS:
                                continue

                            await analyze_token(
                                session,
                                token
                            )

                            alerts += 1

                        except Exception as error:

                            log.error(
                                "Token processing error: %s",
                                error
                            )

                        if (
                            time.time() - start_time >= SCAN_SECONDS
                            or alerts >= MAX_ALERTS
                        ):
                            break

                    break

            except Exception as error:

                log.error("WebSocket error: %s", error)

                await asyncio.sleep(5)

        log.info(
            "Scanner finished. Alerts: %s",
            alerts
        )


# ==============================
# MAIN
# ==============================

if __name__ == "__main__":

    asyncio.run(scanner())
