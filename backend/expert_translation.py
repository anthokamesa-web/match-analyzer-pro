"""
Iter 61 — Multi-language translation for the Expert Analysis narrative.

Uses Claude Sonnet 4.5 through emergentintegrations (Emergent LLM key)
to translate the canonical English Markdown into the user's language.
Results are cached in Mongo keyed by (lang, hash(english_text)) so the
same fixture never pays the translation cost twice.

Supported target codes match the frontend i18n locales:
    en (passthrough), fr, es, ln (Lingala)
"""

from __future__ import annotations

import hashlib
import logging
import os
from typing import Optional

logger = logging.getLogger(__name__)

_LANG_NAMES = {
    "fr": "French (natural, natif, sport journalistique)",
    "es": "Spanish (natural, castellano, tono periodístico deportivo)",
    "ln": "Lingala (a Bantu language spoken in DR Congo & Republic of Congo)",
}
SUPPORTED_LANGS = ("en", "fr", "es", "ln")


def _digest(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _normalise_lang(raw: Optional[str]) -> str:
    if not raw:
        return "en"
    code = raw.strip().lower().split("-")[0].split("_")[0]
    if code not in SUPPORTED_LANGS:
        return "en"
    return code


async def translate_commentary(db, english_text: str, lang: Optional[str]) -> str:
    """Return the analysis in the requested language.

    - `lang == 'en'` or unsupported → returns the input unchanged.
    - Cached hits are served from `db.expert_commentary_translations`.
    - Failures fall back to English (never raise) so the API never
      breaks because of a translation hiccup.
    """
    target = _normalise_lang(lang)
    if target == "en" or not english_text:
        return english_text

    key = f"{target}:{_digest(english_text)}"
    try:
        cached = await db.expert_commentary_translations.find_one({"_id": key}, {"_id": 0, "text": 1})
        if cached and cached.get("text"):
            return cached["text"]
    except Exception as e:
        logger.debug("translation cache read failed: %s", e)

    api_key = os.environ.get("EMERGENT_LLM_KEY")
    if not api_key:
        logger.warning("EMERGENT_LLM_KEY missing — serving English commentary")
        return english_text

    try:
        from emergentintegrations.llm.chat import LlmChat, UserMessage
    except ImportError as e:
        logger.warning("emergentintegrations import failed (%s) — serving English", e)
        return english_text

    lang_desc = _LANG_NAMES.get(target, target)
    system_prompt = (
        f"You are a professional sports translator. Translate the following "
        f"football match analysis from English into {lang_desc}. "
        f"Rules:\n"
        f"1. Preserve Markdown structure EXACTLY — every ## heading, ### heading, "
        f"** bold **, bullet list, and paragraph break must remain in place.\n"
        f"2. Keep team names, competition names, venue names, and numeric values "
        f"(percentages, xG numbers, scorelines) unchanged.\n"
        f"3. Match the tone of a senior sports journalist writing a match preview — "
        f"natural, punchy, native-speaker register (never a literal word-for-word "
        f"translation, never robotic).\n"
        f"4. Return ONLY the translated Markdown. No preamble, no code fence, "
        f"no commentary about the translation itself."
    )

    try:
        chat = LlmChat(
            api_key=api_key,
            session_id=f"expert-narrative-{target}",
            system_message=system_prompt,
        ).with_model("anthropic", "claude-sonnet-4-5-20250929")
        msg = UserMessage(text=english_text)
        response = await chat.send_message(msg)
        translated = (response or "").strip()
        if translated.startswith("```"):
            first_nl = translated.find("\n")
            if first_nl != -1:
                translated = translated[first_nl + 1:]
            if translated.rstrip().endswith("```"):
                translated = translated.rstrip()[:-3]
            translated = translated.strip()

        if not translated:
            return english_text

        # cache write (fire and forget failures)
        try:
            from datetime import datetime, timezone
            await db.expert_commentary_translations.update_one(
                {"_id": key},
                {"$set": {
                    "lang": target,
                    "digest": _digest(english_text),
                    "text": translated,
                    "cached_at": datetime.now(timezone.utc).isoformat(),
                }},
                upsert=True,
            )
        except Exception as e:
            logger.debug("translation cache write failed: %s", e)

        return translated
    except Exception as e:
        logger.warning("Claude translation failed (%s) — serving English", e)
        return english_text
