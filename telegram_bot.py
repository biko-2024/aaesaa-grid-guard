"""Optional 9101 Citizen Outage Dispatch Telegram Bot (polling mode).

Plugs directly into AAESAA Smart Pole Grid Guard's REST API (`POST /api/reports`)
so citizens can report streetlight or EV-charger faults in 3 quick taps:
  1. /start -> Pick corridor (Piassa | Bole-Estifanos | 4-Kilo | Mexico)
  2. Pick pole ID -> Pick fault type (Dark Pole, Flickering, Exposed Wire, EV Issue)
  3. Optional GPS location / photo (or Skip & Submit)

Setup (Windows PowerShell):
    pip install python-telegram-bot
    $env:TELEGRAM_BOT_TOKEN = "<your-token-from-@BotFather>"
    $env:GRID_GUARD_API_URL = "http://127.0.0.1:8050"   # or your Render URL
    python telegram_bot.py
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Dict, List

CORRIDOR_POLES: Dict[str, List[str]] = {
    "Piassa": ["AA-PIA-01", "AA-PIA-02", "AA-PIA-03"],
    "Bole-Estifanos": ["AA-BOL-01", "AA-BOL-02", "AA-BOL-03"],
    "4-Kilo": ["AA-4KL-01", "AA-4KL-02", "AA-4KL-03"],
    "Mexico": ["AA-MEX-01", "AA-MEX-02", "AA-MEX-03"],
}

FAULT_TYPES = [
    "Dark Pole",
    "Flickering / Dim",
    "Exposed / Cut Wire",
    "EV Charger Issue",
]

API_URL = os.getenv("GRID_GUARD_API_URL", "http://127.0.0.1:8050").rstrip("/")


def submit_report_to_api(payload: Dict[str, object]) -> Dict[str, object]:
    """POST a 9101 citizen report to the running Grid Guard server."""
    url = f"{API_URL}/api/reports"
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=8.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("GRID_GUARD_TELEGRAM_BOT_TOKEN")
    if not token:
        print("Error: set TELEGRAM_BOT_TOKEN from @BotFather before running telegram_bot.py")
        sys.exit(1)

    try:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
        from telegram.ext import (
            Application,
            CallbackQueryHandler,
            CommandHandler,
            ContextTypes,
            MessageHandler,
            filters,
        )
    except ImportError:
        print("Missing dependency: run `pip install python-telegram-bot` first.")
        sys.exit(1)

    async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        context.user_data.clear()
        buttons = [
            [InlineKeyboardButton(corr, callback_data=f"corr|{corr}")]
            for corr in CORRIDOR_POLES
        ]
        text = (
            "Welcome to **AAESAA 9101 Smart Pole Dispatch**.\n"
            "Step 1/3 — Select the corridor:"
        )
        if update.message:
            await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="Markdown")

    async def finalize_report(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        data = context.user_data
        payload = {
            "telegram_user_id": str(update.effective_user.id),
            "corridor": data["corridor"],
            "pole_id": data["pole_id"],
            "fault_type": data["fault_type"],
            "latitude": data.get("latitude"),
            "longitude": data.get("longitude"),
            "photo_file_id": data.get("photo_file_id"),
            "notes": data.get("notes", ""),
        }
        try:
            res = submit_report_to_api(payload)
            if res.get("linked_incident_id"):
                status_line = (
                    f"AAESAA already detected this outage automatically "
                    f"(linked to **{res['linked_incident_id']}**)."
                )
            else:
                status_line = "Logged as **PENDING_VERIFICATION** for dispatcher review."

            reply = (
                f"Report received! Ticket: **{res['ticket']}**\n"
                f"Pole: `{res['pole_id']}` ({res['corridor']})\n"
                f"Fault: {res['fault_type']}\n"
                f"{status_line}\n\n"
                "Send /start to submit another report."
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reply = f"Could not reach Grid Guard API at {API_URL}: {exc}"

        context.user_data.clear()
        target = update.effective_message
        if target:
            await target.reply_text(reply, parse_mode="Markdown")

    async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None:
            return
        await query.answer()
        data = query.data or ""

        if data.startswith("corr|"):
            corridor = data.split("|", 1)[1]
            context.user_data["corridor"] = corridor
            poles = CORRIDOR_POLES.get(corridor, [])
            buttons = [[InlineKeyboardButton(p, callback_data=f"pole|{p}")] for p in poles]
            await query.edit_message_text(
                f"Corridor: *{corridor}*\nStep 2/3 — Select the pole ID:",
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode="Markdown",
            )
        elif data.startswith("pole|"):
            pole_id = data.split("|", 1)[1]
            context.user_data["pole_id"] = pole_id
            buttons = [[InlineKeyboardButton(ft, callback_data=f"fault|{ft}")] for ft in FAULT_TYPES]
            await query.edit_message_text(
                f"Pole: `{pole_id}`\nSelect the fault type:",
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode="Markdown",
            )
        elif data.startswith("fault|"):
            fault = data.split("|", 1)[1]
            context.user_data["fault_type"] = fault
            buttons = [[InlineKeyboardButton("Skip & Submit Now", callback_data="submit|now")]]
            await query.edit_message_text(
                f"Pole: `{context.user_data.get('pole_id')}` — *{fault}*\n"
                "Step 3/3 — Send an optional **photo** or **location pin**, or tap below to submit immediately:",
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode="Markdown",
            )
        elif data == "submit|now":
            if "pole_id" not in context.user_data:
                await query.edit_message_text("Session expired. Send /start to begin again.")
                return
            await finalize_report(update, context)

    async def on_location_or_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if "pole_id" not in context.user_data or "fault_type" not in context.user_data:
            return
        msg = update.message
        if msg and msg.location:
            context.user_data["latitude"] = msg.location.latitude
            context.user_data["longitude"] = msg.location.longitude
        if msg and msg.photo:
            context.user_data["photo_file_id"] = msg.photo[-1].file_id
            if msg.caption:
                context.user_data["notes"] = msg.caption
        await finalize_report(update, context)

    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.LOCATION | filters.PHOTO, on_location_or_photo))

    print(f"9101 Telegram bot polling started -> posting reports to {API_URL}/api/reports")
    app.run_polling()


if __name__ == "__main__":
    main()
