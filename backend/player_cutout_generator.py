"""Iter 145p — AI-generated transparent player cutouts for the Shock Games carousel.

Uses Gemini Nano Banana (gemini-3.1-flash-image-preview) via the Emergent
universal LLM key to render a hyper-realistic, ¾-body, transparent-PNG
cutout of the team's star player wearing the team kit.

- Inputs: player_id, player_name, team_name + (optional) the API-Sports
  headshot URL as a reference image so the generated cutout resembles
  the real player.
- Output: PNG file on disk + a stable URL the frontend can render.
- Cache: file path + metadata in `db.player_cutouts`.  We keep the
  PNG forever (no TTL) — kits rarely change mid-season and AI gen is
  expensive (≈1.5s each, ~$0.04 in EMERGENT_LLM credits).

Concurrency: a per-player asyncio.Lock prevents duplicate generation
when multiple compile jobs race for the same player.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

import httpx
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

CUTOUT_DIR = Path("/app/backend/data/player_cutouts")
CUTOUT_DIR.mkdir(parents=True, exist_ok=True)

MODEL_ID = "gemini-3.1-flash-image-preview"

# Public URL the frontend hits to load the PNG.
URL_PREFIX = "/api/shock-games/player-cutout"

# In-memory per-player generation locks so concurrent compilers don't
# burn the LLM key generating the same image twice.
_LOCKS: Dict[int, asyncio.Lock] = {}


def _safe_filename(player_id: int) -> str:
    return f"{int(player_id)}.png"


def _path_for(player_id: int) -> Path:
    return CUTOUT_DIR / _safe_filename(player_id)


def _public_url(player_id: int) -> str:
    return f"{URL_PREFIX}/{int(player_id)}.png"


def _prompt_for(player_name: str, team_name: str) -> str:
    safe_name = re.sub(r"[^A-Za-zÀ-ÿ' .-]", "", (player_name or "Star Player"))[:60]
    safe_team = re.sub(r"[^A-Za-z0-9À-ÿ' &.-]", "", (team_name or "the team"))[:60]
    return (
        f"Hyper-realistic, full-color, three-quarter body portrait of "
        f"the football player {safe_name}, wearing the current home "
        f"match kit of {safe_team}. Confident posture facing the camera, "
        f"sharp cinematic studio lighting, ultra-detailed face and hair, "
        f"photorealistic skin texture, "
        f"absolutely transparent background (PNG alpha, no scenery, "
        f"no shadows on the floor), framed from mid-thigh upward, head "
        f"and shoulders fully visible, centered composition, 4K quality, "
        f"clean edges, isolated subject. "
        f"IMPORTANT: render the subject facing the camera as a normal, "
        f"non-mirrored image — do NOT horizontally flip or mirror the "
        f"output. All text, logos, sponsor names and crests on the "
        f"jersey must read LEFT-TO-RIGHT and be legible (never "
        f"reversed, never backwards, never mirrored). The kit must be "
        f"the official current {safe_team} home jersey with correct "
        f"crest placement and correct sponsor wordmarks readable in "
        f"natural English orientation."
    )


async def _fetch_reference_image_b64(url: Optional[str]) -> Optional[str]:
    """Download the API-Sports headshot so Gemini can match the player's face."""
    if not url:
        return None
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.get(url)
            if r.status_code != 200 or not r.content:
                return None
            return base64.b64encode(r.content).decode("utf-8")
    except Exception as e:
        logger.debug("ref image fetch failed (%s): %s", url, e)
        return None


async def _generate_via_gemini(
    prompt: str,
    reference_b64: Optional[str],
) -> Optional[bytes]:
    """Call Gemini Nano Banana via emergentintegrations.  Returns PNG bytes."""
    api_key = os.environ.get("EMERGENT_LLM_KEY")
    if not api_key:
        logger.warning("EMERGENT_LLM_KEY missing — skipping player cutout generation")
        return None

    try:
        from emergentintegrations.llm.chat import LlmChat, UserMessage, ImageContent
    except ImportError as e:
        logger.error("emergentintegrations import failed: %s", e)
        return None

    session_id = f"player-cutout-{datetime.now(timezone.utc).timestamp()}"
    chat = LlmChat(
        api_key=api_key,
        session_id=session_id,
        system_message=(
            "You are an image generator producing transparent-background PNG "
            "cutouts of football players for a sports prediction banner."
        ),
    )
    chat.with_model("gemini", MODEL_ID).with_params(modalities=["image", "text"])

    file_contents = [ImageContent(reference_b64)] if reference_b64 else None
    msg = UserMessage(text=prompt, file_contents=file_contents) if file_contents else UserMessage(text=prompt)

    try:
        text, images = await chat.send_message_multimodal_response(msg)
    except Exception as e:
        logger.warning("gemini cutout call failed: %s", e)
        return None

    if not images:
        logger.info("gemini returned no images for prompt (text='%s')", (text or "")[:80])
        return None

    try:
        return base64.b64decode(images[0]["data"])
    except Exception as e:
        logger.warning("gemini cutout decode failed: %s", e)
        return None


async def _ensure_indexes(db) -> None:
    try:
        await db.player_cutouts.create_index("player_id", unique=True)
    except Exception:
        pass


async def get_or_generate_cutout(
    db,
    player_id: Optional[int],
    player_name: Optional[str],
    team_name: Optional[str],
    reference_photo_url: Optional[str],
    *,
    force: bool = False,
) -> Optional[str]:
    """Return a public URL for the player's transparent cutout, generating it on miss.

    Returns None if:
     - player_id is missing
     - EMERGENT_LLM_KEY missing AND no cached file
     - Gemini call fails and no cached file
    """
    if not player_id:
        return None
    pid = int(player_id)

    # Quick disk hit.
    path = _path_for(pid)
    if path.exists() and not force:
        return _public_url(pid)

    # Mongo cache check (also captures "we already failed for this player").
    await _ensure_indexes(db)
    cached = await db.player_cutouts.find_one({"player_id": pid}, {"_id": 0})
    if cached and cached.get("file_exists") and not force:
        # Self-heal: re-download if disk file was lost.
        if path.exists():
            return _public_url(pid)

    # Generate under a per-player lock.
    lock = _LOCKS.setdefault(pid, asyncio.Lock())
    async with lock:
        if path.exists() and not force:
            return _public_url(pid)

        prompt = _prompt_for(player_name or "", team_name or "")
        reference_b64 = await _fetch_reference_image_b64(reference_photo_url)
        png_bytes = await _generate_via_gemini(prompt, reference_b64)

        if not png_bytes:
            # Record the failed attempt so we don't retry every minute.
            await db.player_cutouts.update_one(
                {"player_id": pid},
                {"$set": {
                    "player_id": pid,
                    "player_name": player_name,
                    "team_name": team_name,
                    "file_exists": False,
                    "last_attempt_at": datetime.now(timezone.utc).isoformat(),
                    "last_error": "gemini returned no image",
                }},
                upsert=True,
            )
            return None

        # Iter 145p — Gemini Nano Banana ignores transparent-background
        # prompts and ships an RGB JPEG on a neutral grey backdrop.  Post-
        # process with rembg (U²-Net) so the carousel actually gets the
        # transparent PNG we promised.
        png_bytes = await asyncio.to_thread(_strip_background, png_bytes)

        try:
            path.write_bytes(png_bytes)
        except Exception as e:
            logger.error("failed to write cutout for player=%s: %s", pid, e)
            return None

        await db.player_cutouts.update_one(
            {"player_id": pid},
            {"$set": {
                "player_id": pid,
                "player_name": player_name,
                "team_name": team_name,
                "file_exists": True,
                "file_size": len(png_bytes),
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "reference_used": bool(reference_b64),
            }},
            upsert=True,
        )
        logger.info(
            "generated player cutout: id=%s name=%s team=%s size=%d",
            pid, (player_name or "")[:40], (team_name or "")[:40], len(png_bytes),
        )
        return _public_url(pid)


def cutout_file_path(player_id: int) -> Optional[Path]:
    """Used by the FastAPI route to serve the file."""
    p = _path_for(player_id)
    return p if p.exists() else None


def _strip_background(png_bytes: bytes) -> bytes:
    """Run rembg (U²-Net) to convert Gemini's grey-bg JPEG-style output
    into a true transparent PNG, then tight-crop to the subject's alpha
    bounding box so the carousel renders both players at consistent
    visual size regardless of how much empty space the AI left around
    each subject.  Falls back to the original bytes when rembg isn't
    available so we never lose the image entirely."""
    try:
        from rembg import remove
        from PIL import Image
        import io
        out = remove(png_bytes)
        if isinstance(out, (bytes, bytearray)):
            img = Image.open(io.BytesIO(bytes(out))).convert("RGBA")
        else:
            img = out.convert("RGBA")
        # Iter 145af — Tight-crop to the alpha bounding box so both
        # left/right cutouts render at the same visual scale inside
        # the equally-sized banner containers.  Add a 4% breathing
        # margin so heads and feet aren't kissing the edges.
        bbox = img.getbbox()
        if bbox:
            margin_w = int(0.04 * (bbox[2] - bbox[0]))
            margin_h = int(0.04 * (bbox[3] - bbox[1]))
            tight = (
                max(0, bbox[0] - margin_w),
                max(0, bbox[1] - margin_h),
                min(img.width, bbox[2] + margin_w),
                min(img.height, bbox[3] + margin_h),
            )
            img = img.crop(tight)
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        return buf.getvalue()
    except Exception as e:
        logger.warning("rembg background removal failed: %s — using raw image", e)
        return png_bytes


def _list_existing_cutouts() -> Dict[str, Any]:
    """Diagnostic helper."""
    files = sorted(CUTOUT_DIR.glob("*.png"))
    return {
        "count": len(files),
        "total_bytes": sum(f.stat().st_size for f in files),
        "files": [f.name for f in files[:50]],
    }
