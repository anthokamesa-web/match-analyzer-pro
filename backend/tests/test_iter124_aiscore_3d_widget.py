"""Iter 124 — Verify the priority extractor picks up the
`widgets.thesports01.com/.../3d/football?profile=...&id=...` 3D animation
tracker iframe URL on aiscore match pages.
"""
import re
import sys

sys.path.insert(0, "/app/backend")
from streams import _aiscore_extract_stream  # noqa: E402
import streams  # noqa: E402


# A handful of realistic HTML snippets we expect to see on aiscore /match pages.
HTML_CASES = [
    # 1) Scheme-less (//) — exactly the pattern user mentioned.
    (
        "scheme-less url",
        '<iframe src="//widgets.thesports01.com/fr/3d/football?profile=74rekh26eseunr0&id=1234567" '
        'frameborder="0" allowfullscreen></iframe>',
        "https://widgets.thesports01.com/fr/3d/football?profile=74rekh26eseunr0&id=1234567",
    ),
    # 2) HTML-encoded ampersands (`&amp;`).
    (
        "html-entity ampersand",
        '<iframe src="https://widgets.thesports01.com/en/3d/football?profile=74rekh26eseunr0&amp;id=987654" '
        'allowfullscreen></iframe>',
        "https://widgets.thesports01.com/en/3d/football?profile=74rekh26eseunr0&id=987654",
    ),
    # 3) Picks the 3D widget even when a Google Tag Manager iframe appears FIRST.
    (
        "GTM iframe appears first",
        '<iframe src="https://www.googletagmanager.com/ns.html?id=GTM-XXXX"></iframe>'
        '<iframe src="//widgets.thesports01.com/fr/3d/football?profile=74rekh26eseunr0&id=42" '
        'allowfullscreen></iframe>',
        "https://widgets.thesports01.com/fr/3d/football?profile=74rekh26eseunr0&id=42",
    ),
    # 4) Picks the 3D widget over an ad/analytics iframe even when ordering differs.
    (
        "ad iframe in mix",
        '<iframe src="//ads.example.com/whatever"></iframe>'
        '<iframe src="//widgets.thesports01.com/es/3d/football?profile=74rekh26eseunr0&id=99"></iframe>',
        "https://widgets.thesports01.com/es/3d/football?profile=74rekh26eseunr0&id=99",
    ),
    # 5) No 3D widget present → fallback to first non-analytics iframe.
    (
        "fallback to first non-analytics",
        '<iframe src="https://www.googletagmanager.com/ns.html"></iframe>'
        '<iframe src="https://generic-widget.example.com/embed"></iframe>',
        "https://generic-widget.example.com/embed",
    ),
]


async def _run():
    failures = []
    for label, html, expected_url in HTML_CASES:
        # Monkeypatch the HTML fetcher so we don't hit network/Playwright.
        async def _fake_fetch(_url, _html=html):
            return _html
        streams._aiscore_fetch_html = _fake_fetch
        result = await _aiscore_extract_stream("https://www.aiscore.com/match-xyz/abc123")
        url = (result or {}).get("url")
        ok = url == expected_url
        status = "PASS" if ok else "FAIL"
        print(f"  [{status}] {label}: got={url}")
        if not ok:
            failures.append((label, expected_url, url))
    return failures


if __name__ == "__main__":
    import asyncio
    failures = asyncio.run(_run())
    if failures:
        print(f"\n{len(failures)} failure(s)")
        for label, exp, got in failures:
            print(f"  - {label}: expected {exp!r}, got {got!r}")
        sys.exit(1)
    print("\nAll cases passed.")
