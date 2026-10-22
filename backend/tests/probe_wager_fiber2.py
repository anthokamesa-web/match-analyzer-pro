"""Probe Betway's wager-field AFTER clicking it, then try onKeyDown via fiber."""
import asyncio
import json
import logging
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parents[1] / ".env")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stdout, force=True)
logging.getLogger("playwright").setLevel(logging.WARNING)

from betway_automation import _launch, _scrub_overlays, _dismiss_promo_dialogs  # noqa: E402
import betway_session  # noqa: E402


async def main():
    username = os.environ["BETWAY_USERNAME"]
    state = betway_session.load_state(username)
    pw, browser, page = await _launch(True, 50, storage_state=state)
    try:
        await page.goto("https://betway.com/g/en-ca/sports/event/17358813", wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(3)
        await _scrub_overlays(page)
        await _dismiss_promo_dialogs(page)
        await page.locator("[data-testid='outcome']").first.click(timeout=5000)
        print("[probe] clicked outcome, slip should hydrate")
        await asyncio.sleep(3)
        await _scrub_overlays(page)

        # Click wager field
        try:
            await page.locator("[data-testid='wager-field']").click(timeout=4000)
            print("[probe] clicked wager-field")
        except Exception as e:
            print(f"[probe] wager click failed: {e}")
        await asyncio.sleep(1)

        # Probe focused state + handler
        probe1 = await page.evaluate("""() => {
            const outer = document.querySelector('[data-testid="wager-field"]');
            const propsKey = Object.keys(outer).find(k => k.startsWith('__reactProps$'));
            const props = outer[propsKey];
            // Deeper: find the child component which has focused prop
            const children = props.children || [];
            const valueChild = Array.isArray(children) ? children.find(c => c && c.props && 'focused' in c.props) : null;
            return {
                hasOnKeyDown: typeof props.onKeyDown === 'function',
                tabIndex: props.tabIndex,
                activeElementId: document.activeElement && document.activeElement.getAttribute('data-testid'),
                childFocused: valueChild && valueChild.props.focused,
                childValue: valueChild && valueChild.props.value,
            };
        }""")
        print("[probe1 after click]", json.dumps(probe1, indent=2))

        # Call onKeyDown with full synthetic shape
        res = await page.evaluate("""(val) => {
            const outer = document.querySelector('[data-testid="wager-field"]');
            if (!outer) return 'no outer';
            outer.focus();
            const propsKey = Object.keys(outer).find(k => k.startsWith('__reactProps$'));
            const props = outer[propsKey];
            if (typeof props.onKeyDown !== 'function') return 'no onKeyDown';
            const log = [];
            const makeEv = (key, keyCode) => {
                let prevented = false;
                return {
                    key, keyCode, which: keyCode, code: key, charCode: keyCode,
                    altKey: false, ctrlKey: false, shiftKey: false, metaKey: false,
                    repeat: false, bubbles: true, cancelable: true,
                    target: outer, currentTarget: outer,
                    preventDefault() { prevented = true; },
                    stopPropagation() {},
                    isDefaultPrevented() { return prevented; },
                    isPropagationStopped() { return false; },
                    nativeEvent: { key, keyCode, which: keyCode },
                    type: 'keydown',
                };
            };
            for (const ch of val) {
                const kc = ch === '.' ? 190 : ch.charCodeAt(0);
                try {
                    props.onKeyDown(makeEv(ch, kc));
                    log.push(`ok:${ch}`);
                } catch (e) {
                    log.push(`err:${ch}:${e.message}`);
                }
            }
            return log.join(',');
        }""", "1.00")
        print("[dispatch result]", res)

        await asyncio.sleep(1)
        after = await page.evaluate("""() => {
            const outer = document.querySelector('[data-testid="wager-field"]');
            const propsKey = Object.keys(outer).find(k => k.startsWith('__reactProps$'));
            const props = outer[propsKey];
            const children = props.children || [];
            const valueChild = Array.isArray(children) ? children.find(c => c && c.props && 'focused' in c.props) : null;
            const spanVal = outer.querySelector('.input__Value-sc-d9c8d142-3');
            return {
                reactValueProp: valueChild && valueChild.props.value,
                focused: valueChild && valueChild.props.focused,
                domSpanText: spanVal ? spanVal.textContent : null,
            };
        }""")
        print("[after dispatch]", json.dumps(after, indent=2))

        # Try harder: dispatch native keydown with isTrusted-ish shape
        res2 = await page.evaluate("""(val) => {
            const outer = document.querySelector('[data-testid="wager-field"]');
            outer.focus();
            const log = [];
            for (const ch of val) {
                const kc = ch === '.' ? 190 : ch.charCodeAt(0);
                const ev = new KeyboardEvent('keydown', {
                    key: ch, code: ch === '.' ? 'Period' : `Digit${ch}`,
                    keyCode: kc, which: kc, bubbles: true, cancelable: true,
                });
                const dispatched = outer.dispatchEvent(ev);
                log.push(`${ch}:${dispatched}`);
            }
            return log.join(',');
        }""", "500")
        print("[native dispatch]", res2)

        await asyncio.sleep(1)
        final = await page.evaluate("""() => {
            const outer = document.querySelector('[data-testid="wager-field"]');
            const propsKey = Object.keys(outer).find(k => k.startsWith('__reactProps$'));
            const props = outer[propsKey];
            const valueChild = props.children.find(c => c && c.props && 'focused' in c.props);
            const spanVal = outer.querySelector('.input__Value-sc-d9c8d142-3');
            return {
                reactValueProp: valueChild && valueChild.props.value,
                focused: valueChild && valueChild.props.focused,
                domSpanText: spanVal ? spanVal.textContent : null,
            };
        }""")
        print("[final]", json.dumps(final, indent=2))

        # TEST: real Playwright page.keyboard.press
        print("[probe] testing real page.keyboard.press after wager-field focus")
        # Re-focus to be sure
        await page.locator("[data-testid='wager-field']").click(timeout=2000)
        await asyncio.sleep(0.5)
        for ch in "1.00":
            await page.keyboard.press(ch)
            await asyncio.sleep(0.15)
        await asyncio.sleep(1)
        kb_after = await page.evaluate("""() => {
            const outer = document.querySelector('[data-testid="wager-field"]');
            const propsKey = Object.keys(outer).find(k => k.startsWith('__reactProps$'));
            const props = outer[propsKey];
            const valueChild = props.children.find(c => c && c.props && 'focused' in c.props);
            const spanVal = outer.querySelector('.input__Value-sc-d9c8d142-3');
            return {
                reactValueProp: valueChild && valueChild.props.value,
                focused: valueChild && valueChild.props.focused,
                domSpanText: spanVal ? spanVal.textContent : null,
                activeElementTestId: document.activeElement && document.activeElement.getAttribute('data-testid'),
            };
        }""")
        print("[real keyboard.press after]", json.dumps(kb_after, indent=2))

        await page.screenshot(path="/app/test_reports/probe_after.png")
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
