/**
 * Iter 244 — Unit tests for the live-minute formatter.
 *
 * Run with: yarn test src/lib/liveMinute.test.js
 *
 * Covers every status code we feed it and verifies stoppage-time
 * rendering across both halves (45+x AND 90+x).
 */
import { formatLiveMinute } from "./liveMinute";

describe("formatLiveMinute", () => {
  test("normal 1st-half minute", () => {
    expect(formatLiveMinute(23, null, "1H")).toBe("23'");
  });

  test("normal 2nd-half minute", () => {
    expect(formatLiveMinute(67, null, "2H")).toBe("67'");
  });

  test("1st-half stoppage (45+2)", () => {
    expect(formatLiveMinute(45, 2, "1H")).toBe("45+2'");
  });

  test("2nd-half stoppage (90+5)", () => {
    expect(formatLiveMinute(90, 5, "2H")).toBe("90+5'");
  });

  test("longer 2nd-half stoppage (90+10) — World-Cup style", () => {
    expect(formatLiveMinute(90, 10, "2H")).toBe("90+10'");
  });

  test("extra time stoppage (105+2)", () => {
    expect(formatLiveMinute(105, 2, "ET")).toBe("ET 105+2'");
  });

  test("extra time, no stoppage tick yet (96')", () => {
    expect(formatLiveMinute(96, null, "ET")).toBe("ET 96'");
  });

  test("extra time 2nd half (109')", () => {
    expect(formatLiveMinute(109, null, "ET")).toBe("ET 109'");
  });

  test("extra time 2nd half + stoppage (120+3)", () => {
    expect(formatLiveMinute(120, 3, "ET")).toBe("ET 120+3'");
  });

  test("ET with elapsed at exactly 90 stays as plain — not yet in extra", () => {
    expect(formatLiveMinute(90, null, "ET")).toBe("90'");
  });

  test("halftime — status wins over the minute", () => {
    expect(formatLiveMinute(45, 0, "HT")).toBe("HT");
    expect(formatLiveMinute(45, null, "HT")).toBe("HT");
  });

  test("full time / extras done", () => {
    expect(formatLiveMinute(90, null, "FT")).toBe("FT");
    expect(formatLiveMinute(120, null, "AET")).toBe("AET");
    expect(formatLiveMinute(120, null, "PEN")).toBe("PEN");
  });

  test("not-started / future returns empty string", () => {
    expect(formatLiveMinute(null, null, "NS")).toBe("");
    expect(formatLiveMinute(null, null, "TBD")).toBe("");
    expect(formatLiveMinute(null, null, "PST")).toBe("");
  });

  test("extra=0 is treated the same as no stoppage", () => {
    expect(formatLiveMinute(45, 0, "1H")).toBe("45'");
  });

  test("negative or non-numeric extra is ignored", () => {
    expect(formatLiveMinute(45, -1, "1H")).toBe("45'");
    expect(formatLiveMinute(45, "abc", "1H")).toBe("45'");
  });

  test("missing minute with stoppage data returns empty", () => {
    expect(formatLiveMinute(null, 2, "1H")).toBe("");
  });
});
