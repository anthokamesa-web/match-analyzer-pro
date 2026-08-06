"""
One-shot translation utility — feeds the canonical English locale JSON
to Claude (Sonnet 4.5) via the Emergent universal LLM key and writes
out a target-language JSON with identical key shape.

Used to bootstrap Lingala (`ln.json`) and any future low-resource
languages.  Hand-written FR/ES translations live alongside this output.

Usage:
    cd /app/backend && python translate_locale.py ln \
        --in /app/frontend/src/locales/en.json \
        --out /app/frontend/src/locales/ln.json
"""
import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
load_dotenv(Path(__file__).parent / ".env")

from emergentintegrations.llm.chat import LlmChat, UserMessage

LANG_NAMES = {
    "ln": "Lingala (a Bantu language spoken in DRC and Republic of Congo)",
    "fr": "French",
    "es": "Spanish",
}


async def translate_locale(target_lang: str, source: dict) -> dict:
    api_key = os.environ["EMERGENT_LLM_KEY"]
    chat = LlmChat(
        api_key=api_key,
        session_id=f"locale-translate-{target_lang}",
        system_message=(
            f"You are a professional sports-localisation translator. "
            f"Translate the values of the supplied JSON dictionary from "
            f"English into {LANG_NAMES.get(target_lang, target_lang)}. "
            f"Preserve all keys exactly. Do not translate keys, never add "
            f"or remove keys. Keep punctuation, emojis, ★, and special "
            f"characters intact. Return ONLY a valid JSON object with no "
            f"prose, no markdown fence, no comments. Football betting "
            f"terminology should sound natural to a native speaker — use "
            f"the most common register actual fans use."
        ),
    ).with_model("anthropic", "claude-sonnet-4-5-20250929")

    payload = json.dumps(source, ensure_ascii=False, indent=2)
    msg = UserMessage(text=f"Translate this JSON:\n\n{payload}")
    response = await chat.send_message(msg)

    # Strip markdown fences if the model added any
    text = (response or "").strip()
    if text.startswith("```"):
        first_nl = text.find("\n")
        if first_nl != -1:
            text = text[first_nl + 1 :]
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
    text = text.strip()

    return json.loads(text)


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("lang", help="target lang code (ln, fr, es, …)")
    ap.add_argument("--in", dest="src", required=True)
    ap.add_argument("--out", dest="dst", required=True)
    args = ap.parse_args()

    with open(args.src, "r", encoding="utf-8") as f:
        source = json.load(f)

    print(f"→ translating {args.src} into {args.lang} ({LANG_NAMES.get(args.lang, args.lang)})…", flush=True)
    out = await translate_locale(args.lang, source)

    with open(args.dst, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print(f"✓ wrote {args.dst}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
