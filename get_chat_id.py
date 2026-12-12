#!/usr/bin/env python3
"""
Find Reza's Telegram chat id.
1) Reza opens the bot in Telegram and presses Start (or sends any message).
2) Run:  TELEGRAM_BOT_TOKEN=xxxx python get_chat_id.py
"""
import os
import sys

try:
    from curl_cffi import requests as http
except ImportError:
    import requests as http

token = os.environ.get("TELEGRAM_BOT_TOKEN") or (sys.argv[1] if len(sys.argv) > 1 else None)
if not token:
    sys.exit("Set TELEGRAM_BOT_TOKEN or pass the token as an argument.")

data = http.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=20).json()
seen = set()
for upd in data.get("result", []):
    msg = upd.get("message") or upd.get("edited_message") or {}
    chat = msg.get("chat", {})
    if chat.get("id") and chat["id"] not in seen:
        seen.add(chat["id"])
        name = " ".join(filter(None, [chat.get("first_name"), chat.get("last_name")]))
        print(f"chat_id = {chat['id']}   ({name} @{chat.get('username', '-')})")
if not seen:
    print("No messages yet. Ask Reza to press Start in the bot, then run again.")
