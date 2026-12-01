"""
GOLDMINEBOT: daily class as an MP3.

Runs on GitHub Actions each morning. It asks your GOLDMINEBOT app for today's class text
(written by Claude from your real numbers), turns it into natural speech with a free
Microsoft Edge neural voice (edge-tts), and sends the MP3 back to the app, which emails it to you.
Uses the same SHEET_WEBHOOK_URL and SHEET_TOKEN secrets as the trading bot.
"""
import asyncio
import base64
import os
import sys

import requests
import edge_tts

URL = os.environ.get("SHEET_WEBHOOK_URL", "").strip()
TOKEN = os.environ.get("SHEET_TOKEN", "").strip()
VOICE = os.environ.get("CLASS_VOICE", "").strip() or "en-US-AndrewNeural"   # calm male voice; e.g. en-US-AvaNeural for female
RATE = os.environ.get("CLASS_RATE", "").strip() or "-4%"                       # a touch slower than normal


def main():
    if not URL or not TOKEN:
        sys.exit("Missing SHEET_WEBHOOK_URL or SHEET_TOKEN secret")
    r = requests.get(URL, params={"token": TOKEN, "want": "class"}, timeout=330)
    try:
        d = r.json()
    except ValueError:
        sys.exit("The app didn't answer with data: " + r.text[:200])
    if d.get("error") or not d.get("text"):
        sys.exit("The app said: " + str(d.get("error") or "no class text"))
    print(f"Got '{d['title']}' ({len(d['text'].split())} words)")

    asyncio.run(edge_tts.Communicate(d["text"], VOICE, rate=RATE).save("class.mp3"))
    size = os.path.getsize("class.mp3")
    print(f"Audio made: {size / 1e6:.1f} MB")

    b64 = base64.b64encode(open("class.mp3", "rb").read()).decode()
    r = requests.post(URL, json={"token": TOKEN, "kind": "CLASS_AUDIO", "id": d["id"], "title": d["title"], "mp3": b64}, timeout=180)
    print("App:", r.text[:200])
    try:
        if r.json().get("error"):
            sys.exit(1)
    except ValueError:
        pass


if __name__ == "__main__":
    main()
