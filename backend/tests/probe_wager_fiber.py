"""Probe Betway's wager-field React fiber internals to find the state setter."""
import asyncio
import logging
import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parents[1] / ".env")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stdout, force=True)
logging.getLogger("playwright").setLevel(logging.WARNING)

from playwright.async_api import async_playwright
from betway_automation import (
    _launch, _safe_click, _scrub_overlays, _dismiss_promo_dialogs,
    BETWAY_URL, SELECTORS,
)
import betway_session


async def main():
    username = os.environ["BETWAY_USERNAME"]
    password = os.environ["BETWAY_PASSWORD"]
    betway_url = os.environ.get("BETWAY_LOGIN_URL") or "https://betway.com/g/en-ca/"

    state = betway_session.load_state(username)
    print(f"loaded state: cookies={len(state.get('cookies', []))}" if state else "no state")

    pw, browser, page = await _launch(True, 50, storage_state=state)
    try:
        # Go straight to the event page
        event_url = "https://betway.com/g/en-ca/sports/event/17358813"
        print(f"nav -> {event_url}")
        await page.goto(event_url, wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(3)
        await _scrub_overlays(page)
        await _dismiss_promo_dialogs(page)

        # Click the first 1X2 outcome to add to slip
        try:
            await page.locator("[data-testid='outcome']").first.click(timeout=5000)
            print("[probe] clicked first outcome")
            await asyncio.sleep(3)
        except Exception as e:
            print(f"[probe] outcome click failed: {e}")

        await _scrub_overlays(page)
        # Wait for slip to hydrate
        await asyncio.sleep(2)

        # DEEP probe: find wager-field, dump props keys, fiber state, parent fiber
        probe = await page.evaluate("""() => {
            const outer = document.querySelector('[data-testid="wager-field"]');
            if (!outer) return { error: 'no wager-field found' };
            const propsKey = Object.keys(outer).find(k => k.startsWith('__reactProps$'));
            const fiberKey = Object.keys(outer).find(k => k.startsWith('__reactFiber$'));
            const props = propsKey ? outer[propsKey] : null;
            const fiber = fiberKey ? outer[fiberKey] : null;
            const propKeys = props ? Object.keys(props) : [];
            // Walk up fiber chain looking for stateNode / memoizedState (hooks)
            const walk = [];
            let node = fiber;
            for (let i = 0; i < 15 && node; i++) {
                const info = {
                    type: typeof node.type === 'string' ? node.type : (node.type && node.type.displayName) || (node.type && node.type.name) || null,
                    memoKeys: node.memoizedState ? [] : null,
                };
                // Walk the memoized hook chain
                if (node.memoizedState) {
                    let hook = node.memoizedState;
                    let idx = 0;
                    while (hook && idx < 20) {
                        info.memoKeys.push({
                            hookIdx: idx,
                            baseState: (typeof hook.baseState === 'object' && hook.baseState !== null) ? JSON.stringify(hook.baseState).slice(0, 200) : String(hook.baseState).slice(0, 200),
                        });
                        hook = hook.next;
                        idx++;
                    }
                }
                walk.push(info);
                node = node.return;
            }
            // Also attempt to find keydown listeners on body / document
            return {
                propKeys,
                propsSample: props ? JSON.stringify(props, (k, v) => typeof v === 'function' ? `fn:${v.name||'anon'}` : v).slice(0, 1000) : null,
                fiberWalk: walk,
            };
        }""")
        print("=== PROBE ===")
        import json
        print(json.dumps(probe, indent=2))

        # Also take a screenshot
        await page.screenshot(path="/app/test_reports/probe_wager.png")
        print("screenshot -> /app/test_reports/probe_wager.png")
    finally:
        try:
            await browser.close()
        except Exception:
            pass
        try:
            await pw.stop()
        except Exception:
            pass


asyncio.run(main())
