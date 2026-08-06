/**
 * @jest-environment jsdom
 *
 * Iter 110 — Bundle-healer detection-logic unit tests.
 *
 * The full reload behaviour is hard to test in JSDOM because
 * `window.location.replace` cannot be mocked safely without polluting
 * other tests, so we cover the pure-string predicate `looksLikeStaleBundle`
 * here.  That's the only branch that decides whether a reload happens.
 */

import { __test } from "../bundleHealer";

const { looksLikeStaleBundle } = __test;

describe("looksLikeStaleBundle", () => {
  test("matches Webpack ChunkLoadError verbatim", () => {
    expect(looksLikeStaleBundle("ChunkLoadError: Loading chunk 5 failed.")).toBe(true);
  });

  test("matches Loading chunk * failed", () => {
    expect(looksLikeStaleBundle("Loading chunk 12 failed.")).toBe(true);
  });

  test("matches Loading CSS chunk * failed", () => {
    expect(looksLikeStaleBundle("Loading CSS chunk 3 failed")).toBe(true);
  });

  test("matches dynamic-import failure (Vite/ESM phrasing)", () => {
    expect(
      looksLikeStaleBundle(
        "Failed to fetch dynamically imported module: https://x/foo.js",
      ),
    ).toBe(true);
  });

  test("ignores generic network errors", () => {
    expect(looksLikeStaleBundle("Network Error")).toBe(false);
    expect(looksLikeStaleBundle("Request failed with status code 502")).toBe(false);
    expect(looksLikeStaleBundle("AxiosError: timeout")).toBe(false);
  });

  test("ignores empty or non-string input", () => {
    expect(looksLikeStaleBundle("")).toBe(false);
    expect(looksLikeStaleBundle(null)).toBe(false);
    expect(looksLikeStaleBundle(undefined)).toBe(false);
    expect(looksLikeStaleBundle(123)).toBe(false);
  });
});
