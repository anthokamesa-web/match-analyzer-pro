"""Static validation of the NDAKUBET Local Session Bridge extension.

Chrome MV3 rejects match patterns that use a wildcard TLD such as
``*.betway.co.*``.  This test locks the manifest to the explicit
regional Betway hosts and keeps the ``background.js`` origin regex
in sync so the only tab the extension can ever drive is a real
Betway page.  See companion/extension/.
"""
from __future__ import annotations

import json
import pathlib
import re

HERE = pathlib.Path(__file__).resolve().parent
EXT  = HERE.parent.parent / "companion" / "extension"
MANIFEST = EXT / "manifest.json"
BACKGROUND_JS = EXT / "background.js"
CONTENT_JS    = EXT / "content.js"

EXPECTED_HOSTS = {
    "https://*.betway.com/*",
    "https://*.betway.co.za/*",
    "https://*.betway.com.gh/*",
    "https://*.betway.ca/*",
}

# Chrome MV3 match-pattern grammar for the host component:
#   host     := "*" | *.<dnsname> | <dnsname>
# A path pattern ending in a wildcard ``*`` is allowed, but a wildcard
# TLD label (``*.betway.co.*``) is NOT valid MV3 syntax.
_CHROME_MATCH_RE = re.compile(
    r"""^
    https?://
    (?:
        \*                        # bare wildcard host
      | (?:\*\.)?                 # optional leading "*."
        (?:[a-z0-9\-]+\.)+        # one or more labels, each may include hyphens
        [a-z]{2,}                 # final TLD label — no wildcards allowed here
    )
    (?::\d+)?
    /.*
    $""",
    re.VERBOSE | re.IGNORECASE,
)


def _assert_valid_chrome_match(pattern: str) -> None:
    assert _CHROME_MATCH_RE.match(pattern), (
        f"{pattern!r} is not a valid Chrome MV3 match pattern "
        f"(wildcard TLDs are rejected by Chrome)"
    )


def test_manifest_is_valid_mv3_json():
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert data["manifest_version"] == 3
    assert data["name"].startswith("NDAKUBET")
    # Least-privilege: cookies / webRequest stay OUT.  <all_urls> is a
    # host permission only (needed by tabs.captureVisibleTab).
    for forbidden in ("cookies", "webRequest", "webRequestBlocking", "<all_urls>"):
        assert forbidden not in data.get("permissions", []), forbidden
    for forbidden in ("cookies", "webRequest"):
        assert forbidden not in data.get("host_permissions", []), forbidden


def test_screenshot_permissions_present_and_existing_kept():
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    perms = data["permissions"]
    for p in ("nativeMessaging", "scripting", "tabs", "storage", "activeTab"):
        assert perms.count(p) == 1, p
    assert data["host_permissions"].count("<all_urls>") == 1
    assert "captureVisibleTab" in BACKGROUND_JS.read_text(encoding="utf-8")


def test_host_permissions_are_the_explicit_betway_regions():
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert set(data["host_permissions"]) == EXPECTED_HOSTS | {"<all_urls>"}
    for p in data["host_permissions"]:
        if p != "<all_urls>":
            _assert_valid_chrome_match(p)


def test_content_script_matches_match_host_permissions():
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert len(data["content_scripts"]) == 1
    matches = set(data["content_scripts"][0]["matches"])
    # The content script must be registered on EXACTLY the same hosts
    # the extension is permitted to touch — no broader, no narrower.
    assert matches == EXPECTED_HOSTS
    for p in matches:
        _assert_valid_chrome_match(p)


def test_no_wildcard_tld_patterns_anywhere():
    """Guard against the specific bug the user flagged: wildcard TLDs.

    ``*.betway.co.*`` would be a hard reject from Chrome and would
    silently drop permissions on install.  We flunk the test if any
    host listed in the manifest contains such a pattern.
    """
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    for pool_key in ("host_permissions",):
        for p in data.get(pool_key, []):
            assert not p.rstrip("/").endswith(".*"), p
            # Reject any "wildcard-in-TLD" form like .co.*  .com.*
            assert ".*/" not in p, p
    for p in data["content_scripts"][0]["matches"]:
        assert not p.rstrip("/").endswith(".*"), p
        assert ".*/" not in p, p


def test_background_js_origin_regex_in_sync_with_manifest():
    """The ``BETWAY_HOST_RE`` in background.js must admit every host
    permission and reject any non-Betway origin."""
    bg = BACKGROUND_JS.read_text(encoding="utf-8")
    m = re.search(
        r"BETWAY_HOST_RE\s*=\s*/(?P<body>.+?)/i\s*;",
        bg,
        flags=re.DOTALL,
    )
    assert m, "BETWAY_HOST_RE not found in background.js"
    # JS escapes forward slashes as ``\/`` inside a literal regex;
    # Python's re engine doesn't need that escape, so strip it.
    pattern = m.group("body").replace("\\/", "/")
    rx = re.compile(pattern, re.IGNORECASE)
    # Every allowed Betway region URL must pass.
    good_urls = [
        "https://www.betway.com/sports",
        "https://sports.betway.com/en",
        "https://www.betway.co.za/soccer",
        "https://www.betway.com.gh/sport",
        "https://www.betway.ca/en",
    ]
    for u in good_urls:
        assert rx.match(u), f"background regex should accept {u!r}"
    # Lookalike origins must NOT pass.  These are the typical bypass
    # tricks: subdomain confusion, prefix suffix matching, http.
    bad_urls = [
        "https://betway.com.attacker.example/",      # domain suffix
        "http://www.betway.com/",                    # not https
        "https://www.betway.co.uk/",                 # region we did not enumerate
        "https://notbetway.com/",                    # prefix spoof
        "https://www.betway.co/",                    # bare .co, not enumerated
        "https://google.com/betway.com",             # path spoof
    ]
    for u in bad_urls:
        assert not rx.match(u), f"background regex must reject {u!r}"


def test_content_script_banner_is_display_only_and_non_interactive():
    """The verification banner must not intercept clicks — it must never
    be an element a user accidentally interacts with, let alone an
    auto-clicked challenge."""
    cs = CONTENT_JS.read_text(encoding="utf-8")
    assert "pointer-events:none" in cs
    # And the content script must not try to click any challenge.
    for forbidden in (".click()", "turnstile.execute", "submit()"):
        assert forbidden not in cs, f"content.js must not contain {forbidden!r}"
