"""Probe Betway CA Soccer menu for Lebanon and the Lebanese Premier League URL.

Usage:
    python /app/backend/tests/probe_lebanon_league.py

Prints the exact URL path if found, or 'not_found'.
"""
import asyncio
import json
import logging
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s: %(message)s",
    stream=sys.stdout,
    force=True,
)
logging.getLogger("playwright").setLevel(logging.WARNING)

from betway_automation import _launch, _scrub_overlays


async def main() -> None:
    pw, browser, page = await _launch(True, 30)
    try:
        for hub in (
            "https://betway.com/g/en-ca/sports/cat/soccer/all",
            "https://betway.com/g/en-ca/sports/cat/soccer",
        ):
            print(f"\n=== Loading {hub}")
            try:
                await page.goto(hub, wait_until="domcontentloaded", timeout=35000)
            except Exception as e:
                print(f"  goto failed: {e}")
                continue
            await asyncio.sleep(2.0)
            await _scrub_overlays(page)
            for _ in range(20):
                try:
                    await page.evaluate("window.scrollBy(0, 1200)")
                except Exception:
                    pass
                await asyncio.sleep(0.2)
            try:
                await page.evaluate("window.scrollTo(0, 0)")
            except Exception:
                pass
            await asyncio.sleep(0.6)

            # Dump every country-like link / button containing "lebanon".
            found = await page.evaluate(
                r"""() => {
                    const out = { candidates: [], links: [] };
                    const all = Array.from(document.querySelectorAll('*'));
                    for (const el of all) {
                        const t = (el.textContent || '').trim();
                        if (!t) continue;
                        if (/\blebanon\b/i.test(t) && t.length < 200) {
                            out.candidates.push({
                                tag: el.tagName,
                                text: t.slice(0, 160),
                                role: el.getAttribute('role'),
                                aria: el.getAttribute('aria-expanded'),
                                href: el.getAttribute('href'),
                            });
                        }
                    }
                    for (const a of document.querySelectorAll("a[href*='/grp/soccer/']")) {
                        const h = a.getAttribute('href') || '';
                        if (/lebanon/i.test(h)) {
                            out.links.push({ href: h, text: (a.innerText || '').trim().slice(0, 100) });
                        }
                    }
                    return out;
                }"""
            )
            print(f"  lebanon candidates: {len(found['candidates'])}")
            for c in found["candidates"][:8]:
                print(f"    - {c}")
            print(f"  lebanon /grp links: {len(found['links'])}")
            for lk in found["links"][:10]:
                print(f"    - {lk}")

            # Try clicking the Lebanon row to expand sub-leagues.
            try:
                clicked = await page.evaluate(
                    r"""() => {
                        const all = Array.from(document.querySelectorAll('button, [role="button"], a, div, span'));
                        for (const el of all) {
                            const t = (el.textContent || '').trim();
                            if (/^lebanon$/i.test(t) || /^lebanon\b.{0,40}$/i.test(t)) {
                                try { el.scrollIntoView({block:'center'}); } catch(e){}
                                try { el.click(); return t.slice(0, 80); } catch (e) {}
                            }
                        }
                        return null;
                    }"""
                )
                print(f"  clicked lebanon row: {clicked!r}")
            except Exception as e:
                print(f"  click lebanon failed: {e}")
            await asyncio.sleep(1.8)
            # After expand, re-scrape /grp/soccer/lebanon/... links.
            links = await page.evaluate(
                r"""() => {
                    const out = [];
                    for (const a of document.querySelectorAll("a[href*='/grp/soccer/lebanon']")) {
                        out.push({
                            href: a.getAttribute('href'),
                            text: (a.innerText || '').trim().slice(0, 100),
                        });
                    }
                    return out;
                }"""
            )
            print(f"  lebanon leagues after expand: {len(links)}")
            for lk in links:
                print(f"    - {lk}")

            # Also look at the sidebar/A-Z nav for countries starting with "L"
            # (sometimes under a Country A-Z toggle)
            try:
                az = await page.evaluate(
                    r"""() => {
                        const toggle = Array.from(document.querySelectorAll('button, [role="button"], a, span, div'))
                            .find(e => /^countries\b|^by country\b|^a-z\b/i.test((e.textContent||'').trim()));
                        if (toggle) {
                            try { toggle.click(); } catch (e) {}
                            return 'clicked-' + (toggle.textContent||'').trim().slice(0, 50);
                        }
                        return 'no-az-toggle';
                    }"""
                )
                print(f"  AZ toggle: {az}")
            except Exception:
                pass

            if links:
                return
        print("\n=== Lebanon not found on either hub")
    finally:
        try:
            await browser.close()
        except Exception:
            pass
        try:
            await pw.stop()
        except Exception:
            pass


if __name__ == "__main__":
    asyncio.run(main())
