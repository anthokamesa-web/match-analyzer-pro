# NdakuBet Local Companion

Runs a real, visible Chrome window on **your own computer** with your
own internet connection so NdakuBet's Autopilot can place Betway slips
through the session **you** signed in to — no data-center IPs, no
automated solving of "Verify you are human".

The companion is optional. If you never pair it, the app keeps using
its shared remote browser (where Betway often blocks the Cloudflare
challenge). Once you pair it, Betway tasks only run through your
companion: while it is closed or signed out, Autopilot and Bet Slip
pause and ask you to reconnect instead of using the shared browser.
Click **"Unpair"** on the Account page to go back to the shared browser.

## What it does

1. Opens Chrome locally with a dedicated profile (`.chrome_profile/`
   next to this file).
2. Enables Chrome's remote-debugging WebSocket on `127.0.0.1` ONLY.
3. Connects **OUTBOUND** to NdakuBet over an authenticated `wss://`
   link and tunnels the DevTools Protocol back over that one link.

No inbound port is ever opened on your computer. Betway cookies stay
in the local Chrome profile.

## Install (one-off)

### 1. Python 3.10+ and pip

* **Windows**: install from https://python.org, tick "Add to PATH".
* **Mac**: `brew install python` (or `python3 --version` if 3.10+ is
  already there).

### 2. Dependencies

```
cd /path/to/companion
python3 -m pip install -r requirements.txt
python3 -m playwright install chromium
```

Playwright downloads a Chrome binary just for this companion if you
don't already have Google Chrome installed. **For best compatibility
with Betway's Cloudflare checks and TLS stack, install Google Chrome**
from https://www.google.com/chrome/ before running the companion — on
startup it prefers the user's real Chrome (`channel="chrome"`), then
Chrome Beta, then falls back to Playwright's bundled Chromium with a
clear warning. Your installed Chrome is read-only: nothing is modified
inside its main user data directory.

## Two operating modes

* **Default (legacy)**: `python3 ndakubet_companion.py` launches a
  **separate** Chrome window with its own persistent profile. You sign
  in to Betway inside that window. Good for testing or if you want a
  dedicated automation profile.

* **Bridge (recommended, extension-first)**:
  `python3 ndakubet_companion.py --bridge` **reuses your real,
  already-signed-in Chrome**. No second browser, no duplicate login,
  no second Cloudflare challenge. See
  [`extension/README.md`](extension/README.md) for the full install
  flow (sideload the MV3 extension, register the native messaging
  host, click *Attach this tab*).

## What this does NOT do

The companion is a **transport** between the NdakuBet server and your
own authorised Chrome session. It does not try to look like anything
it isn't:

* No TLS fingerprint spoofing. Chrome's own handshake is used as-is.
* No hiding of `navigator.webdriver`. Chrome announces itself as
  automated, which is accurate.
* No removal of the "Chrome is being controlled by automated test
  software" infobar.
* No injected anti-detection scripts, no user-agent override, no
  timezone / locale override, no proxy.
* No auto-click or auto-solve of Cloudflare Turnstile or any other
  human-verification challenge. If one is showing, the companion
  reports that state so Autopilot pauses and asks YOU to clear it.

## Pair the companion (one-off)

1. Log in at **https://ndakubet.emergent.host**.
2. Open **Account → Betway → Local Companion** and click
   **"Create pairing code"**. Copy the 6-character code.
3. In the same terminal where you installed the deps, run:

   ```
   python3 ndakubet_companion.py
   ```

   Paste the pairing code when prompted.

4. A normal Chrome window opens. **Sign in to Betway** inside it and
   complete the "Verify you are human" check **yourself**. The
   companion is a dumb pipe — it does not touch the challenge.

5. Keep the terminal running while you want Autopilot to use your
   browser. Press `Ctrl-C` to stop.

After the first successful pairing a token is saved to
`.companion_token` next to this file; subsequent launches skip the
code prompt. To revoke, click **"Unpair"** on the Account page.

## Security

* Chrome's remote-debugging port binds to `127.0.0.1` with a random
  port picked by Chrome itself. The outside world cannot reach it.
* The outbound `wss://` connection is authenticated once, in its first
  message, with the pairing-issued token (never in the URL); the
  server never asks your Betway password. Entering a new pairing code
  replaces the saved token.
* Cookies live in `.chrome_profile/` and are never uploaded.
* To wipe everything: close this terminal, delete `.chrome_profile/`
  and `.companion_token`.

## Troubleshooting

* **"Chrome did not expose a remote-debugging port"**: another Chrome
  with the same profile is already open — close it, then retry.
* **"Pairing refused"**: the code expired (5-minute TTL). Create a
  fresh one on the Account page.
* **"Link down"**: the companion reconnects automatically every 5 s.

## Running the mock bookmaker (for development)

A tiny fake-bookmaker site is bundled in `mock/`. From this folder:

```
python3 -m http.server --directory mock 8787
```

Then point the companion at `http://127.0.0.1:8787/login.html` by
loading that URL manually in the companion's Chrome. The server-side
regression tests under `backend/tests/` drive the mock end-to-end
without touching Betway.
