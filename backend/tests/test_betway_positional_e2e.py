"""
E2E verification of Betway positional-fallback click logic.

Goal: prove that the three cascading fallbacks in betway_automation.py
(text-match → positional-index → generic odds-button) can successfully
click the "Away Win" button inside the "1X2 Match Result" market on a
real Betway match page, even when Betway renders the row with only
odds decimals (e.g. "1.80 / 3.40 / 4.20") as visible text.

This test logs in NO credentials and places NO bet — it stops right
before the click is confirmed and reports:
  • Whether Betway was reachable
  • Whether a real soccer match could be opened
  • Whether the expected market section was expanded
  • Which fallback layer succeeded (text, positional, generic)
  • The visible odds decimals found in that market row
  • Full-page screenshot (JPEG b64, saved to /tmp)

Run: python -m backend.tests.test_betway_positional_e2e
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Reuse the exact helpers and selectors shipped in production
from betway_automation import (  # type: ignore  # noqa: E402
    SELECTORS,
    BETWAY_MARKET_LABELS,
    _betway_market_labels,
    _pick_variants,
    _positional_index,
    _safe_click,
    _find_first,
    _dom_probe,
)

BETWAY_URL = "https://betway.com/g/en-ca/sports"
MARKET = "1X2 Match Result"
PICK = "Away Win"
# These get filled in from the actual match page title once we open it
HOME_TEAM = ""
AWAY_TEAM = ""

OUT_DIR = Path("/tmp/betway_e2e")
OUT_DIR.mkdir(parents=True, exist_ok=True)


async def _snap(page, name: str) -> str:
    try:
        buf = await page.screenshot(full_page=False, type="jpeg", quality=55)
    except Exception as e:
        print(f"[snap:{name}] FAILED: {e}")
        return ""
    p = OUT_DIR / f"{name}.jpg"
    p.write_bytes(buf)
    print(f"[snap:{name}] -> {p} ({len(buf)//1024} KB)")
    return str(p)


async def _launch():
    from playwright.async_api import async_playwright
    pw = await async_playwright().start()
    launch_kwargs = dict(
        headless=True,
        slow_mo=150,
        args=[
            "--disable-blink-features=AutomationControlled",
            "--disable-dev-shm-usage",
            "--no-sandbox",
        ],
    )
    try:
        browser = await pw.chromium.launch(channel="chromium", **launch_kwargs)
    except Exception:
        browser = await pw.chromium.launch(**launch_kwargs)
    ctx = await browser.new_context(
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
        ),
        viewport={"width": 1366, "height": 900},
        locale="en-CA",
    )
    await ctx.add_init_script(
        "Object.defineProperty(navigator, 'webdriver', { get: () => undefined });"
    )
    page = await ctx.new_page()
    return pw, browser, page


async def _find_soccer_match_link(page) -> str | None:
    """Find the href of the first upcoming Soccer/Football match on Betway."""
    # Betway Canada puts Soccer in its A-Z list.
    candidate_href_patterns = [
        re.compile(r"/(event|match)/[^?#]+", re.I),
    ]
    links = await page.evaluate(
        """() => Array.from(document.querySelectorAll('a[href]'))
          .map(a => ({href: a.getAttribute('href') || '', text: (a.innerText || '').trim().slice(0, 80)}))
          .filter(x => x.href)
        """
    )
    soccer = [l for l in links if "/soccer" in l["href"].lower() or "/football" in l["href"].lower()]
    print(f"  - found {len(soccer)} soccer-related links on main sports page (of {len(links)} total)")

    for l in soccer[:8]:
        print(f"    · {l['href']}  :: {l['text'][:60]}")

    for link in soccer:
        for pat in candidate_href_patterns:
            if pat.search(link["href"]):
                return link["href"]
    # No direct event link — try the Soccer hub URL first
    for link in soccer:
        if "/soccer" in link["href"].lower() and "event" not in link["href"].lower():
            return link["href"]
    return None


async def _click_first_event_card(page) -> bool:
    """On a Soccer hub page, click the first event/match card."""
    selectors = [
        "a[href*='/event/']",
        "a[href*='/match/']",
        "[data-testid*='event-card'] a",
        "a[data-testid*='event']",
        "a[data-testid*='fixture']",
    ]
    for sel in selectors:
        try:
            count = await page.locator(sel).count()
            if count > 0:
                await page.locator(sel).first.click(timeout=6000)
                return True
        except Exception:
            continue
    return False


async def _probe_1x2_row(page, home: str = "", away: str = "") -> dict:
    """Inspect the 1X2 / Result market section on the current match page.
    Returns { section_found, header_label, odds_decimals, buttons_found, method_that_would_click }.
    """
    out = {
        "section_found": False,
        "header_label": None,
        "odds_decimals": [],
        "buttons_found": 0,
        "method_that_would_click": None,
        "positional_index": _positional_index(PICK, MARKET),
        "expected_odd": None,   # what decimal SHOULD be clicked
        "actual_target_text": None,  # visible text of button we'd click
    }

    market_labels = _betway_market_labels(MARKET)
    print(f"  - trying market labels in order: {market_labels}")

    # Try to find & expand the market section first. We search using the
    # same CSS that the production code now uses.
    chosen_label = None
    chosen_section = None
    for label in market_labels:
        try:
            sec = page.locator(
                f"section[data-testid='market-table-section']:has-text('{label}')"
            ).first
            if await sec.count() > 0:
                out["section_found"] = True
                out["header_label"] = label
                chosen_label = label
                chosen_section = sec
                try:
                    await sec.scroll_into_view_if_needed(timeout=2000)
                    await asyncio.sleep(1.5)  # let lazy hydration run
                except Exception:
                    pass
                # Click "Full Time" tab inside the section — Betway hides
                # outcome buttons behind a tablist by default.
                try:
                    tab = sec.locator(
                        "button:has-text('Full Time'), [role='tab']:has-text('Full Time')"
                    ).first
                    if await tab.count() > 0:
                        await tab.click(timeout=1500)
                        await asyncio.sleep(1.2)
                except Exception:
                    pass
                break
            # Fallback: any section with :has-text
            sec2 = page.locator(f"section:has-text('{label}')").first
            if await sec2.count() > 0:
                out["section_found"] = True
                out["header_label"] = label
                chosen_label = label
                chosen_section = sec2
                break
        except Exception:
            continue

    if not out["section_found"]:
        print("  - no market section matched; skipping text-match check")

    # --- DIAGNOSTIC: raw DOM counts ----------------------------------------
    try:
        diag = await page.evaluate(r"""
            (label) => {
              const r = { outcome_button: 0, outcome_any_tag: 0, all_sections: 0, sections_with_label: [] };
              r.outcome_button = document.querySelectorAll("button[data-testid='outcome']").length;
              r.outcome_any_tag = document.querySelectorAll("[data-testid='outcome']").length;
              const sections = Array.from(document.querySelectorAll("section[data-testid='market-table-section']"));
              r.all_sections = sections.length;
              for (const s of sections) {
                const txt = (s.innerText || "").slice(0, 160);
                const has = txt.includes(label);
                const outcomes = Array.from(s.querySelectorAll("[data-testid='outcome']"));
                const clickables = s.querySelectorAll("[role='button'], button, a, [onclick], [class*='outcome' i], [class*='odds' i]");
                const outSample = outcomes.slice(0, 6).map(e => ({
                  tag: e.tagName,
                  role: e.getAttribute('role'),
                  testid: e.getAttribute('data-testid'),
                  cls: (e.className || '').toString().slice(0, 60),
                  text: (e.innerText || '').trim().slice(0, 40)
                }));
                r.sections_with_label.push({
                  has,
                  outcome_count: outcomes.length,
                  clickable_count: clickables.length,
                  outcome_samples: outSample,
                  snippet: txt.replace(/\s+/g, ' ')
                });
              }
              return r;
            }
        """, chosen_label or "Win/Draw/Win")
        filt = [s for s in diag.get('sections_with_label', []) if s.get('has')]
        diag_short = {
            'outcome_as_button':  diag.get('outcome_button'),
            'outcome_any_tag':    diag.get('outcome_any_tag'),
            'total_sections':     diag.get('all_sections'),
            'labelled_sections':  filt[:3],
        }
        print(f"  - DOM diag (post-hydration):\n{json.dumps(diag_short, indent=2)[:2400]}")
    except Exception as e:
        print(f"  - DOM diag failed: {e}")

    # ---------- (1) Text-match fallback check -----------
    variants = _pick_variants(PICK, home, away, MARKET)
    print(f"  - pick variants tried (text-match): {variants}")
    for v in variants:
        # Only consider matches INSIDE the chosen section — otherwise a
        # generic '2' hits every odds decimal containing '2' on the page.
        if chosen_label:
            loc = page.locator(
                f"section[data-testid='market-table-section']:has-text('{chosen_label}') "
                f":is(button, a, [role='button']):has-text('{v}')"
            )
        else:
            loc = page.locator(
                f"button:has-text('{v}'), [role='button']:has-text('{v}'), a:has-text('{v}')"
            )
        cnt = await loc.count()
        if cnt >= 1:
            try:
                out["actual_target_text"] = (await loc.first.text_content()) or ""
            except Exception:
                pass
            out["method_that_would_click"] = (
                f"text-match: '{v}' ({cnt} matches in {'section' if chosen_label else 'page'})"
            )
            break

    # ---------- (2) Positional-index fallback check -----------
    if not out["method_that_would_click"] and out["positional_index"] is not None:
        label = chosen_label or (market_labels[0] if market_labels else "Result")
        # Primary: production selector using market-table-section + outcome
        # testid (tag-agnostic — Betway uses <div role="button">).
        loc = page.locator(
            f"section[data-testid='market-table-section']:has-text('{label}') "
            f"[data-testid='outcome']"
        )
        cnt = await loc.count()
        out["buttons_found"] = cnt
        for i in range(min(cnt, 6)):
            try:
                txt = (await loc.nth(i).text_content()) or ""
                out["odds_decimals"].append(txt.strip())
            except Exception:
                pass
        if cnt >= out["positional_index"] + 1:
            try:
                out["actual_target_text"] = (
                    await loc.nth(out["positional_index"]).text_content()
                ) or ""
            except Exception:
                pass
            out["method_that_would_click"] = (
                f"positional-index: idx={out['positional_index']} in "
                f"section('{label}') row of {cnt} outcomes → "
                f"text={out['actual_target_text']!r}"
            )

    # ---------- (3) Generic odds-button fallback check --------
    if not out["method_that_would_click"]:
        gen = page.locator(
            "[data-testid='outcome'], "
            "button[data-testid*='odds'], "
            "button.odds-button, a.odds-button"
        )
        gen_cnt = await gen.count()
        if gen_cnt > 0:
            out["method_that_would_click"] = (
                f"generic-odds-button: {gen_cnt} total candidates on page"
            )

    return out


async def main() -> int:
    print("=" * 78)
    print("NDAKUBET — Betway positional-fallback E2E verification")
    print(f"Target URL: {BETWAY_URL}")
    print(f"Market:     {MARKET}")
    print(f"Pick:       {PICK}")
    print("=" * 78)

    report = {
        "target_url": BETWAY_URL,
        "final_url": None,
        "reachable": False,
        "soccer_hub_found": False,
        "match_opened": False,
        "market_probe": None,
        "screenshots": [],
        "error": None,
    }

    pw = browser = page = None
    try:
        pw, browser, page = await _launch()

        # 1) Open Betway
        print("\n[1/4] Opening Betway …")
        try:
            await page.goto(BETWAY_URL, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            report["error"] = f"navigation failed: {e}"
            report["screenshots"].append(await _snap(page, "01_navigate_error"))
            print(json.dumps(report, indent=2))
            return 1
        await asyncio.sleep(4)
        report["reachable"] = True
        report["final_url"] = page.url
        print(f"  - final URL after redirects: {page.url}")
        print(f"  - page title: {await page.title()}")
        report["screenshots"].append(await _snap(page, "01_landing"))

        # Cookie banners
        for _ in range(2):
            await _safe_click(page, SELECTORS["cookie_accept"], timeout=2000)
            await asyncio.sleep(1)

        # Captcha check
        if await _find_first(page, SELECTORS["captcha_iframe"], timeout=1500):
            report["error"] = "Cloudflare / CAPTCHA challenge served on landing page"
            report["screenshots"].append(await _snap(page, "02_captcha"))
            print(f"  - BLOCKED: {report['error']}")
            print(json.dumps(report, indent=2))
            return 2

        # 2) Navigate to Soccer section
        print("\n[2/4] Locating Soccer / Football section …")
        soccer_href = await _find_soccer_match_link(page)
        if soccer_href:
            if soccer_href.startswith("/"):
                soccer_href = f"https://betway.com{soccer_href}"
            print(f"  - soccer URL: {soccer_href}")
            try:
                await page.goto(soccer_href, wait_until="domcontentloaded", timeout=45000)
                await asyncio.sleep(4)
                report["soccer_hub_found"] = True
                report["screenshots"].append(await _snap(page, "03_soccer_hub"))
            except Exception as e:
                print(f"  - failed to open soccer URL: {e}")
        else:
            # Try A-Z Soccer link by text
            try:
                link = page.get_by_role("link", name=re.compile(r"^\s*soccer\s*$", re.I)).first
                if await link.count() > 0:
                    await link.click(timeout=6000)
                    await asyncio.sleep(5)
                    report["soccer_hub_found"] = True
                    report["screenshots"].append(await _snap(page, "03_soccer_hub_by_text"))
            except Exception as e:
                print(f"  - text-based soccer click failed: {e}")

        # 3) Open first match
        print("\n[3/4] Opening first soccer match …")
        opened = await _click_first_event_card(page)
        if not opened:
            report["error"] = "Could not click any soccer match card"
            report["screenshots"].append(await _snap(page, "04_no_match_card"))
            probe = await _dom_probe(page)
            print(f"  - page title: {probe.get('title')}")
            print(f"  - first 20 button texts: "
                  f"{[b.get('text') for b in (probe.get('buttons') or [])[:20]]}")
            print(json.dumps(report, indent=2))
            return 3
        await asyncio.sleep(6)
        report["match_opened"] = True
        report["final_url"] = page.url
        print(f"  - match page URL: {page.url}")
        print(f"  - match page title: {await page.title()}")
        report["screenshots"].append(await _snap(page, "04_match_page"))

        # 4) Probe 1X2 market and positional fallback
        print("\n[4/4] Probing '1X2 Match Result' market and fallback chain …")
        # parse the team names from the page title: "Arsenal - Atletico Madrid Betting Odds, ..."
        title = await page.title()
        home, away = "", ""
        m = re.search(r"^(.+?)\s*(?:-|–|vs\.?)\s*(.+?)\s+Betting", title, re.I)
        if m:
            home, away = m.group(1).strip(), m.group(2).strip()
        print(f"  - parsed home/away from title: home={home!r}, away={away!r}")
        probe = await _probe_1x2_row(page, home=home, away=away)
        report["teams"] = {"home": home, "away": away}
        report["market_probe"] = probe
        report["screenshots"].append(await _snap(page, "05_market_probe"))

        print("\nPROBE RESULT:")
        print(json.dumps(probe, indent=2))

        # Strict verdict — text-match on ambiguous '2' is NOT accepted as PASS
        m2c = probe.get("method_that_would_click") or ""
        is_ambiguous_text = (
            m2c.startswith("text-match: '2'")
            and not probe.get("header_label")
        )
        passed = bool(m2c) and not is_ambiguous_text

        print("\n" + "=" * 78)
        if passed:
            print(
                f"PASS — fallback chain can locate the '{PICK}' button via "
                f"{probe['method_that_would_click']}"
            )
        else:
            reason = (
                "ambiguous '2' text-match (would hit many odds buttons in strict mode)"
                if is_ambiguous_text else
                f"no fallback layer found a click target for '{PICK}' in '{MARKET}'"
            )
            print(f"FAIL — {reason}")
        print("=" * 78)
        print(f"Screenshots saved to: {OUT_DIR}")
        return 0 if passed else 4

    except Exception as e:
        report["error"] = f"crashed: {e}"
        if page is not None:
            report["screenshots"].append(await _snap(page, "99_crash"))
        print(json.dumps(report, indent=2))
        import traceback
        traceback.print_exc()
        return 99
    finally:
        try:
            if browser is not None:
                await browser.close()
        except Exception:
            pass
        try:
            if pw is not None:
                await pw.stop()
        except Exception:
            pass


if __name__ == "__main__":
    t0 = time.time()
    rc = asyncio.run(main())
    print(f"\nTotal: {time.time()-t0:.1f}s  rc={rc}")
    sys.exit(rc)
