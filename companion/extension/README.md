# NDAKUBET Local Session Bridge — Chrome Extension

Extension-first architecture for the NDAKUBET Local Companion.  Lets
Autopilot act **inside the Betway tab you are already signed in to**
in your own Chrome, instead of launching a second browser with a
copied profile.

## Why this exists

The Companion's original design launched its own Chrome via Playwright
with a persistent profile.  That worked, but it is still a *second
browser*: cookies and TLS session tickets live there, not in the user's
main Chrome, so the user often has to log in a second time and solve
Cloudflare again.

The bridge flips the architecture.  The user's real, already-signed-in
Chrome stays the **authentication authority**.  The extension executes
authorised actions in that tab; the Companion only relays commands
and reports verification events.

## Data flow

```
   [Betway tab in user's real Chrome]
         ▲
         │  chrome.scripting / chrome.tabs (isolated world)
   [NDAKUBET Chrome Extension — this folder]
         ▲
         │  chrome.runtime.connectNative  (stdio, length-prefixed JSON)
         ▼
   [Native Messaging Host, ../native-host/ndakubet_native_host.py]
         ▲
         │  loopback TCP + one-shot pre-shared token  (127.0.0.1)
         ▼
   [NDAKUBET Local Companion, ../ndakubet_companion.py --bridge]
         ▲
         │  outbound wss://  (authenticated pairing token)
         ▼
   [NDAKUBET Server]
```

## Security posture (all enforced, not aspirational)

* **Cookies stay in Chrome.**  The extension does not request the
  `cookies` permission at all — it physically cannot export them.
* **One tab, user-attached.**  The extension only drives the tab the
  user explicitly attaches via the popup.  `host_permissions` restrict
  it to `*.betway.com` / `*.betway.co.*` only.
* **Least privilege.**  Permissions requested: `nativeMessaging`,
  `scripting`, `tabs`, `storage`.  No `webRequest`, no `cookies`, no
  `<all_urls>` host permissions.
* **Isolated world only.**  `chrome.scripting.executeScript` runs in
  the extension's isolated world — code cannot reach `document.cookie`
  from a page's main world, and never does so.
* **No TLS / UA / fingerprint spoofing.**  Chrome speaks for itself.
* **Cloudflare / CAPTCHA / MFA / OTP** are detected by the content
  script.  Automation pauses; the user clears the challenge in their
  own tab; the content script reports `verification.cleared` and
  automation resumes.  The extension never clicks or submits a
  challenge element.
* **Local IPC is loopback + token-gated.**  The Companion binds the
  bridge socket to `127.0.0.1`, chooses a random high port, and writes
  the port plus a 128-bit one-shot token to `.bridge-endpoint`.  The
  native host reads that file to connect; its first frame must be
  `{"type":"bridge.hello","token":"<same>"}` or the Companion closes
  the connection.  Chrome additionally enforces `allowed_origins` on
  the native host manifest so only the one extension ID the user
  installed can speak to the host.
* **Everything is logged.**  Open / close / command type goes to the
  service-worker console (`chrome://extensions → NDAKUBET bridge →
  service worker`) and to `../.bridge-host.log` next to the Companion.

## Install (development / sideload)

1. Download or clone this repo.  The extension lives in
   `companion/extension/`.
2. Open `chrome://extensions`, enable **Developer mode**, click
   **Load unpacked**, pick `companion/extension/`.
3. Copy the 32-character **extension ID** shown under the extension
   name — looks like `abcdefghijklmnopqrstuvwxyzabcdef`.
4. Register the native messaging host with that ID:

   ```bash
   cd companion/native-host
   python3 install_native_host.py <EXTENSION_ID>
   ```

   This writes a per-user manifest to Chrome's native-messaging-hosts
   directory (macOS / Linux) or `HKCU` (Windows).  `allowed_origins`
   in the manifest is locked to your one extension ID.

5. Start the Companion in bridge mode:

   ```bash
   cd companion
   python3 ndakubet_companion.py --bridge
   ```

   On first run, paste the pairing code from your NDAKUBET Account
   page.  The Companion writes `.bridge-endpoint` and waits.

6. Open your Betway tab (signing in once, with Cloudflare cleared, as
   you normally would).  Click the **NDAKUBET bridge** icon in the
   Chrome toolbar and press **Attach this tab**.  The popup should
   show *Status: ready*.

That's it.  The server will start routing bridge commands to this tab.

## Uninstall

* Remove the extension from `chrome://extensions`.
* Delete the native host manifest file printed by
  `install_native_host.py`.
* Stop the Companion with `Ctrl-C`.  It removes `.bridge-endpoint`
  automatically.
