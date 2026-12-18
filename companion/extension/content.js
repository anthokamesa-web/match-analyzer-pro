// NDAKUBET content script — runs in Betway tabs.
//
// Purpose: detect human-verification challenges (Cloudflare Turnstile,
// CF managed challenge, Betway OTP / MFA inputs, generic CAPTCHA
// providers) and tell the service worker so Autopilot PAUSES until
// the user clears them manually.  We never click, submit, or interact
// with any challenge element — that would be a bypass, which the
// bridge is explicitly forbidden from doing.
(() => {
  "use strict";

  // Hard guard: if Betway itself somehow sends `window.postMessage`
  // claiming to be us, we ignore it.  Only our own in-extension
  // messages count.
  const CHALLENGE_SELECTORS = [
    'iframe[src*="challenges.cloudflare.com"]',
    'div.cf-turnstile',
    'input[name="cf-turnstile-response"]',
    '#challenge-running',
    '#challenge-form',
    '#cf-challenge-running',
    'iframe[src*="recaptcha"]',
    'iframe[src*="hcaptcha"]',
    // Betway's own OTP / MFA inputs
    'input[name="otp" i]',
    'input[name="mfa" i]',
    'input[autocomplete="one-time-code"]',
  ];
  const TITLE_PATTERNS = [
    /verify/i, /just a moment/i, /attention required/i,
    /one-time/i, /security check/i,
  ];

  let lastReason = null;
  let banner     = null;

  function detect() {
    const title = document.title || "";
    for (const sel of CHALLENGE_SELECTORS) {
      if (document.querySelector(sel)) return `selector:${sel}`;
    }
    for (const pat of TITLE_PATTERNS) {
      if (pat.test(title)) return `title:${title.slice(0, 60)}`;
    }
    return null;
  }

  function showBanner(reason) {
    if (banner) return;
    banner = document.createElement("div");
    banner.setAttribute("data-ndakubet-bridge", "paused");
    banner.style.cssText = [
      "position:fixed","left:50%","top:12px","transform:translateX(-50%)",
      "z-index:2147483647","font:600 13px/1.4 system-ui,sans-serif",
      "background:#0b0b0e","color:#FACC15","border:1px solid #FACC15",
      "border-radius:10px","padding:10px 14px","box-shadow:0 10px 28px -16px rgba(0,0,0,.6)",
      "pointer-events:none","max-width:min(92vw,520px)","text-align:center",
    ].join(";");
    banner.textContent =
      "NDAKUBET bridge paused. Please complete the verification in this tab. " +
      "Automation will resume once it clears — the bridge will not touch it.";
    try { document.documentElement.appendChild(banner); } catch {}
  }

  function hideBanner() {
    if (banner) {
      try { banner.remove(); } catch {}
      banner = null;
    }
  }

  function tick() {
    const reason = detect();
    if (reason && reason !== lastReason) {
      lastReason = reason;
      showBanner(reason);
      chrome.runtime.sendMessage({ type: "verification.detected", reason }).catch(() => {});
    } else if (!reason && lastReason) {
      lastReason = null;
      hideBanner();
      chrome.runtime.sendMessage({ type: "verification.cleared" }).catch(() => {});
    }
  }

  // Immediate check + continuous observation for SPA mutations.
  tick();
  const obs = new MutationObserver(() => tick());
  obs.observe(document.documentElement || document, {
    childList: true, subtree: true, attributes: false, characterData: false,
  });

  // Also react to the background's "resumed" event so the banner
  // disappears the moment the Companion is told to carry on.
  chrome.runtime.onMessage.addListener((msg) => {
    if (msg?.kind === "resumed") {
      lastReason = null;
      hideBanner();
    }
  });
})();
