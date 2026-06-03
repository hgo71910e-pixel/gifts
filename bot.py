import os
import re
import logging
import asyncio
import aiohttp
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, filters, ContextTypes, ConversationHandler
)

logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

WAITING_FOR_GIFT_LINK = 1

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json",
}

# ── Helpers ───────────────────────────────────────────────────────────────────

def escape_md(text: str) -> str:
    """Escape MarkdownV2 special characters."""
    special = r'\_*[]()~`>#+-=|{}.!'
    return re.sub(r'([' + re.escape(special) + r'])', r'\\\1', str(text))


def parse_gift_slug(url: str) -> str | None:
    """Extract gift slug/number from various Telegram gift URL formats."""
    patterns = [
        r't\.me/nft/([A-Za-z0-9_-]+)',
        r'telegram\.org/nft/([A-Za-z0-9_-]+)',
        r't\.me/gifts/([A-Za-z0-9_-]+)',
        r'/nft/([A-Za-z0-9_-]+)',
    ]
    for p in patterns:
        m = re.search(p, url)
        if m:
            return m.group(1)
    if re.match(r'^[A-Za-z0-9_-]+$', url.strip()):
        return url.strip()
    return None


def parse_slug_parts(slug: str) -> tuple[str, str | None]:
    """
    Split 'ViceCream-123' → ('ViceCream', '123')
    or 'ViceCream' → ('ViceCream', None)
    """
    m = re.match(r'^(.+?)-(\d+)$', slug)
    if m:
        return m.group(1), m.group(2)
    return slug, None


def ton_from_nano(nano) -> str:
    """Convert nanoton string/int to TON string."""
    try:
        return f"{int(nano) / 1e9:.2f}"
    except Exception:
        return str(nano)


# ── MRKT API  (mrkt.market) ───────────────────────────────────────────────────
# Public endpoint: https://mrkt.market/api/gifts/{slug}
# History:         https://mrkt.market/api/gifts/{slug}/history

async def fetch_mrkt(slug: str, session: aiohttp.ClientSession) -> dict | None:
    base = f"https://mrkt.market/api/gifts/{slug}"
    try:
        async with session.get(base, headers=HEADERS,
                               timeout=aiohttp.ClientTimeout(total=12)) as r:
            if r.status != 200:
                logger.warning("MRKT gift %s → HTTP %s", slug, r.status)
                return None
            gift_data = await r.json()

        async with session.get(f"{base}/history", headers=HEADERS,
                               timeout=aiohttp.ClientTimeout(total=12)) as r2:
            history_data = await r2.json() if r2.status == 200 else {}

        return {"source": "mrkt", "gift": gift_data, "history": history_data}
    except Exception as e:
        logger.error("MRKT error for %s: %s", slug, e)
        return None


def normalise_mrkt(raw: dict, slug: str) -> dict:
    g = raw.get("gift", {})
    history = raw.get("history", {})

    attrs = {}
    for a in g.get("attributes", []):
        attrs[a.get("trait_type", "").lower()] = a.get("value", "—")

    # price: take floor price from listing if present
    price = "—"
    if g.get("price"):
        price = ton_from_nano(g["price"])
    elif g.get("floor_price"):
        price = ton_from_nano(g["floor_price"])

    owners = []
    for o in history.get("owners", []):
        owners.append({
            "name": o.get("username") or o.get("address", "Unknown"),
            "time": o.get("date") or o.get("time") or "",
        })

    sales = []
    for s in history.get("sales", []):
        p = s.get("price") or s.get("amount") or "?"
        sales.append({
            "price": ton_from_nano(p),
            "time": s.get("date") or s.get("time") or "",
        })

    return {
        "name": g.get("name") or slug,
        "model": attrs.get("model") or g.get("model") or "—",
        "background": attrs.get("background") or attrs.get("backdrop") or g.get("background") or "—",
        "pattern": attrs.get("pattern") or attrs.get("symbol") or g.get("pattern") or "—",
        "price_ton": price,
        "owners": owners,
        "sales": sales,
        "source": "MRKT",
    }


# ── Portal API  (portal.tonnel.io or getportal.app) ──────────────────────────
# Docs hint: https://getportal.app/api/nft/{slug}

async def fetch_portal(slug: str, session: aiohttp.ClientSession) -> dict | None:
    # Try two known Portal endpoints
    urls = [
        f"https://getportal.app/api/nft/{slug}",
        f"https://api.getportal.app/v1/gifts/{slug}",
    ]
    for url in urls:
        try:
            async with session.get(url, headers=HEADERS,
                                   timeout=aiohttp.ClientTimeout(total=12)) as r:
                if r.status == 200:
                    data = await r.json()
                    return {"source": "portal", "data": data, "url_used": url}
        except Exception as e:
            logger.warning("Portal %s → %s", url, e)
    return None


def normalise_portal(raw: dict, slug: str) -> dict:
    d = raw.get("data", {})

    attrs = {}
    for a in d.get("attributes", []) or d.get("traits", []):
        key = (a.get("trait_type") or a.get("type") or "").lower()
        attrs[key] = a.get("value", "—")

    price = "—"
    for field in ("price", "floor_price", "last_price", "floorPrice"):
        if d.get(field):
            price = ton_from_nano(d[field])
            break

    owners = []
    for o in d.get("ownership_history", []) or d.get("owners", []):
        owners.append({
            "name": o.get("username") or o.get("owner") or o.get("address", "Unknown"),
            "time": o.get("date") or o.get("timestamp") or "",
        })

    sales = []
    for s in d.get("sales_history", []) or d.get("sales", []):
        p = s.get("price") or s.get("amount") or "?"
        sales.append({
            "price": ton_from_nano(p),
            "time": s.get("date") or s.get("timestamp") or "",
        })

    return {
        "name": d.get("name") or slug,
        "model": attrs.get("model") or d.get("model") or "—",
        "background": attrs.get("background") or attrs.get("backdrop") or "—",
        "pattern": attrs.get("pattern") or attrs.get("symbol") or "—",
        "price_ton": price,
        "owners": owners,
        "sales": sales,
        "source": "Portal",
    }


# ── Tonnel API  (tonnel.io) ───────────────────────────────────────────────────
# Known endpoint: https://api.tonnel.io/gifts/{slug}

async def fetch_tonnel(slug: str, session: aiohttp.ClientSession) -> dict | None:
    urls = [
        f"https://api.tonnel.io/gifts/{slug}",
        f"https://tonnel.io/api/gifts/{slug}",
    ]
    for url in urls:
        try:
            async with session.get(url, headers=HEADERS,
                                   timeout=aiohttp.ClientTimeout(total=12)) as r:
                if r.status == 200:
                    data = await r.json()
                    return {"source": "tonnel", "data": data}
        except Exception as e:
            logger.warning("Tonnel %s → %s", url, e)
    return None


def normalise_tonnel(raw: dict, slug: str) -> dict:
    d = raw.get("data", {})
    if isinstance(d, list) and d:
        d = d[0]

    attrs = {}
    for a in d.get("attributes", []) or d.get("traits", []):
        key = (a.get("trait_type") or a.get("type") or "").lower()
        attrs[key] = a.get("value", "—")

    price = "—"
    for field in ("price", "floor_price", "last_sale_price", "floorPrice"):
        if d.get(field):
            price = ton_from_nano(d[field])
            break

    owners = []
    for o in d.get("owners", []) or d.get("ownership_history", []):
        owners.append({
            "name": o.get("username") or o.get("name") or o.get("address", "Unknown"),
            "time": o.get("date") or o.get("time") or "",
        })

    sales = []
    for s in d.get("sales", []) or d.get("sales_history", []):
        p = s.get("price") or s.get("amount") or "?"
        sales.append({
            "price": ton_from_nano(p),
            "time": s.get("date") or s.get("time") or "",
        })

    return {
        "name": d.get("name") or slug,
        "model": attrs.get("model") or d.get("model") or "—",
        "background": attrs.get("background") or attrs.get("backdrop") or "—",
        "pattern": attrs.get("pattern") or attrs.get("symbol") or "—",
        "price_ton": price,
        "owners": owners,
        "sales": sales,
        "source": "Tonnel",
    }


# ── Merge results from multiple sources ───────────────────────────────────────

def merge_results(results: list[dict]) -> dict:
    """
    Combine data from MRKT + Portal + Tonnel into a single unified dict.
    - Attributes (name/model/bg/pattern): first non-'—' value wins
    - Owners: deduplicated union, sorted by original order
    - Sales: deduplicated union, sorted by price desc
    - Price: lowest available (floor price across markets)
    - Sources: list of which markets responded
    """
    if not results:
        return None

    merged = {
        "name": "—", "model": "—", "background": "—", "pattern": "—",
        "price_ton": "—", "owners": [], "sales": [],
        "sources": [], "prices": {},
    }

    seen_owners = set()
    seen_sales = set()

    for r in results:
        merged["sources"].append(r["source"])

        # Scalar attrs — first non-dash wins
        for field in ("name", "model", "background", "pattern"):
            if merged[field] == "—" and r.get(field, "—") != "—":
                merged[field] = r[field]

        # Per-market price
        if r.get("price_ton", "—") != "—":
            merged["prices"][r["source"]] = r["price_ton"]

        # Owners — deduplicate by (name, time)
        for o in r.get("owners", []):
            key = (o["name"].strip().lower(), o["time"])
            if key not in seen_owners:
                seen_owners.add(key)
                merged["owners"].append(o)

        # Sales — deduplicate by (price, time)
        for s in r.get("sales", []):
            key = (str(s["price"]), s["time"])
            if key not in seen_sales:
                seen_sales.add(key)
                merged["sales"].append(s)

    # Best price = minimum numeric price across markets
    numeric_prices = {}
    for src, p in merged["prices"].items():
        try:
            numeric_prices[src] = float(p)
        except Exception:
            pass

    if numeric_prices:
        best_src = min(numeric_prices, key=numeric_prices.__getitem__)
        merged["price_ton"] = merged["prices"][best_src]
        merged["prices_display"] = merged["prices"]   # keep all for display
    else:
        merged["prices_display"] = {}

    return merged


def build_mock_response(slug: str) -> dict:
    """Shown only when all three APIs fail."""
    return {
        "mock": True,
        "name": slug.replace("-", " ").title(),
        "model": "—",
        "background": "—",
        "pattern": "—",
        "price_ton": "—",
        "owners": [],
        "sales": [],
        "sources": [],
        "prices_display": {},
    }


# ── Fetch from all three markets in parallel ──────────────────────────────────

async def fetch_all_markets(slug: str) -> dict:
    async with aiohttp.ClientSession() as session:
        mrkt_raw, portal_raw, tonnel_raw = await asyncio.gather(
            fetch_mrkt(slug, session),
            fetch_portal(slug, session),
            fetch_tonnel(slug, session),
            return_exceptions=True,
        )

    results = []
    if isinstance(mrkt_raw, dict):
        n = normalise_mrkt(mrkt_raw, slug)
        if n:
            results.append(n)
    if isinstance(portal_raw, dict):
        n = normalise_portal(portal_raw, slug)
        if n:
            results.append(n)
    if isinstance(tonnel_raw, dict):
        n = normalise_tonnel(tonnel_raw, slug)
        if n:
            results.append(n)

    if results:
        return merge_results(results)
    return build_mock_response(slug)


# ── Message formatter ─────────────────────────────────────────────────────────

def format_gift_message(info: dict) -> str:
    name       = escape_md(info["name"])
    model      = escape_md(info["model"])
    background = escape_md(info["background"])
    pattern    = escape_md(info["pattern"])

    # Price block — show per-market prices if available
    prices_display = info.get("prices_display", {})
    if prices_display:
        price_lines = "  ".join(
            f"{escape_md(src)}: *{escape_md(str(p))} TON*"
            for src, p in prices_display.items()
        )
        price_block = f"💎 Цена:\n{price_lines}"
    else:
        price_block = f"💎 Цена: *{escape_md(str(info['price_ton']))} TON*"

    owners = info.get("owners", [])
    sales  = info.get("sales", [])
    sources = info.get("sources", [])

    # Sources line
    if sources:
        src_line = "📊 Данные: " + escape_md(", ".join(sources))
    else:
        src_line = "📊 Данные: недоступны"

    # Owners block (spoiler)
    if owners:
        owners_lines = "\n".join(
            f"• {escape_md(o['name'])}" +
            (f" _\\({escape_md(o['time'])}\\)_" if o['time'] else "")
            for o in owners
        )
        owners_block = (
            f"||🧑‍🤝‍🧑 *История владельцев* \\(всего: {len(owners)}\\)\n"
            f"{owners_lines}||"
        )
    else:
        owners_block = "🧑‍🤝‍🧑 История владельцев: нет данных"

    # Sales block (spoiler)
    if sales:
        sales_lines = "\n".join(
            f"• *{escape_md(str(s['price']))} TON*" +
            (f" _\\({escape_md(s['time'])}\\)_" if s.get('time') else "")
            for s in sales
        )
        sales_block = f"||💰 *История продаж:*\n{sales_lines}||"
    else:
        sales_block = "💰 История продаж: нет данных"

    mock_notice = ""
    if info.get("mock"):
        mock_notice = "\n\n⚠️ _Все три маркетплейса недоступны\\. Попробуй позже\\._"

    return (
        f"🎁 *{name}*\n"
        f"Модель: {model}\n"
        f"Фон: {background}\n"
        f"Узор: {pattern}\n\n"
        f"{price_block}\n\n"
        f"{src_line}\n\n"
        f"{owners_block}\n\n"
        f"{sales_block}"
        f"{mock_notice}"
    )


# ── Telegram handlers ─────────────────────────────────────────────────────────

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = update.effective_user
    username = f"@{user.username}" if user.username else user.first_name

    keyboard = [[InlineKeyboardButton("📜 История подарка", callback_data="history")]]
    reply_markup = InlineKeyboardMarkup(keyboard)

    text = (
        f"Привет, {username}! 👋\n\n"
        "Этот бот поможет тебе посмотреть всю нужную информацию по NFT подаркам 🎁\n\n"
        "Выбери действие ниже 👇"
    )
    if update.message:
        await update.message.reply_text(text, reply_markup=reply_markup)
    else:
        await update.callback_query.edit_message_text(text, reply_markup=reply_markup)
    return ConversationHandler.END


async def history_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    keyboard = [[InlineKeyboardButton("🏠 Главное меню", callback_data="main_menu")]]
    reply_markup = InlineKeyboardMarkup(keyboard)

    await query.edit_message_text(
        "🔍 Тут ты можешь посмотреть историю подарка\\.\n\n"
        "Скинь ссылку на NFT подарок 👇\n\n"
        "_Пример: `t\\.me/nft/ViceCream\\-123`_",
        parse_mode="MarkdownV2",
        reply_markup=reply_markup,
    )
    return WAITING_FOR_GIFT_LINK


async def handle_gift_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    slug = parse_gift_slug(text)

    if not slug:
        await update.message.reply_text(
            "❌ Не удалось распознать ссылку на подарок\\.\n"
            "Отправь ссылку вида: `t\\.me/nft/ViceCream\\-123`",
            parse_mode="MarkdownV2",
        )
        return WAITING_FOR_GIFT_LINK

    wait_msg = await update.message.reply_text(
        "⏳ Запрашиваю данные с MRKT, Portal и Tonnel…"
    )

    info = await fetch_all_markets(slug)
    msg  = format_gift_message(info)

    keyboard = [
        [InlineKeyboardButton("🔍 Ещё один подарок", callback_data="history")],
        [InlineKeyboardButton("🏠 Главное меню",      callback_data="main_menu")],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    await wait_msg.delete()
    await update.message.reply_text(
        msg,
        parse_mode="MarkdownV2",
        reply_markup=reply_markup,
    )
    return ConversationHandler.END


async def main_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    return await start(update, context)


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text("Отменено. Напиши /start чтобы начать заново.")
    return ConversationHandler.END


# ── Entry point ───────────────────────────────────────────────────────────────

def main() -> None:
    token = os.environ.get("BOT_TOKEN")
    if not token:
        raise RuntimeError("BOT_TOKEN environment variable is not set!")

    app = Application.builder().token(token).build()

    conv = ConversationHandler(
        entry_points=[
            CommandHandler("start", start),
            CallbackQueryHandler(history_button, pattern="^history$"),
        ],
        states={
            WAITING_FOR_GIFT_LINK: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_gift_link),
                CallbackQueryHandler(history_button,  pattern="^history$"),
                CallbackQueryHandler(main_menu,        pattern="^main_menu$"),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cancel),
            CallbackQueryHandler(main_menu, pattern="^main_menu$"),
        ],
    )

    app.add_handler(conv)
    app.add_handler(CallbackQueryHandler(main_menu, pattern="^main_menu$"))

    logger.info("Bot started. Markets: MRKT + Portal + Tonnel")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
