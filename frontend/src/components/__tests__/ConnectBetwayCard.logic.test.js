/**
 * 2026-12-VII — ConnectBetwayCard.js pure-helper tests.
 *
 * The component itself is bulky (iframe, polling, Playwright
 * session state) and the repo doesn't ship @testing-library.
 * So we keep rendering out of scope and unit-test the two
 * helpers that drive the new behaviour:
 *
 *   • MOBILE_BREAKPOINT_QUERY — the exact string the live-view
 *     breakpoint uses.  If someone accidentally bumps it off
 *     767px the full-screen rail stops triggering on real
 *     phones.
 *   • openLiveInNewTab(liveUrl) — the "Open in new tab" button
 *     handler.  Must call window.open with the safe rel flags,
 *     and must no-op (not crash) when given an empty URL.
 */

/**
 * @jest-environment jsdom
 */

import { describe, test, expect, jest } from "@jest/globals";

// Import under test.  jsdom gives us ``window`` + ``window.open``;
// we spy on ``window.open`` in each test so the browser never
// actually opens anything.
const {
  MOBILE_BREAKPOINT_QUERY,
  openLiveInNewTab,
  isMobileViewport,
} = require("../connectBetwayHelpers.js");

describe("MOBILE_BREAKPOINT_QUERY", () => {
  test("is exactly (max-width: 767px) so < 768px → mobile rail", () => {
    expect(MOBILE_BREAKPOINT_QUERY).toBe("(max-width: 767px)");
  });
});

describe("isMobileViewport", () => {
  const origMatchMedia = window.matchMedia;
  afterEach(() => { window.matchMedia = origMatchMedia; });

  test("true when (max-width: 767px) matches", () => {
    window.matchMedia = jest.fn().mockImplementation((q) => ({
      matches: q === MOBILE_BREAKPOINT_QUERY,
      media: q, onchange: null,
      addEventListener: () => {}, removeEventListener: () => {},
      addListener: () => {}, removeListener: () => {},
      dispatchEvent: () => false,
    }));
    expect(isMobileViewport()).toBe(true);
  });

  test("false when the query does not match", () => {
    window.matchMedia = jest.fn().mockImplementation(() => ({
      matches: false,
      media: "", onchange: null,
      addEventListener: () => {}, removeEventListener: () => {},
      addListener: () => {}, removeListener: () => {},
      dispatchEvent: () => false,
    }));
    expect(isMobileViewport()).toBe(false);
  });
});

describe("openLiveInNewTab", () => {
  test("calls window.open with the live URL and safe rel flags", () => {
    const spy = jest.spyOn(window, "open")
      .mockImplementation(() => null);
    try {
      const url = "https://production-sfo.browserless.io/e/x/live/index.html";
      const ok = openLiveInNewTab(url);
      expect(ok).toBe(true);
      expect(spy).toHaveBeenCalledTimes(1);
      const [called, target, features] = spy.mock.calls[0];
      expect(called).toBe(url);
      expect(target).toBe("_blank");
      expect(features).toContain("noopener");
      expect(features).toContain("noreferrer");
    } finally {
      spy.mockRestore();
    }
  });

  test("no-ops when URL is missing or falsy — never crashes", () => {
    const spy = jest.spyOn(window, "open")
      .mockImplementation(() => null);
    try {
      expect(openLiveInNewTab(undefined)).toBe(false);
      expect(openLiveInNewTab(null)).toBe(false);
      expect(openLiveInNewTab("")).toBe(false);
      expect(spy).not.toHaveBeenCalled();
    } finally {
      spy.mockRestore();
    }
  });

  test("works with the real Browserless-style URL our backend returns", () => {
    const spy = jest.spyOn(window, "open")
      .mockImplementation(() => null);
    try {
      // Shape returned by /api/betway/connect/start.
      const url =
        "https://production-sfo.browserless.io/e/" +
        "53616c7465645f5fefa0815382dcb787f72028224fffff6781e93405c2ca618f" +
        "9f548acf0c28d2d5078782febd3335cc/live/index.html";
      expect(openLiveInNewTab(url)).toBe(true);
      expect(spy).toHaveBeenCalledWith(url, "_blank", "noopener,noreferrer");
    } finally {
      spy.mockRestore();
    }
  });
});
