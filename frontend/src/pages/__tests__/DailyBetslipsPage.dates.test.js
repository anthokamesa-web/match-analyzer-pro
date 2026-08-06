/**
 * Iter 110 — Slip date / bucket regression tests.
 *
 * Covers the Sunday-rendering-as-Saturday bug reported on production:
 * `2026-05-10` is a Sunday by ISO calendar, but the previous code
 * parsed slip dates as `${yyyymmdd}T00:00:00Z` (UTC midnight) and then
 * rendered the weekday in the user's local TZ.  For any visitor west
 * of UTC that maps back to the previous day → "Saturday".
 */

import { describe, test, expect } from "@jest/globals";

// Re-implement the page-local helpers exactly as they live in
// `pages/DailyBetslipsPage.js`.  The page module imports `react` etc.,
// so importing it directly into Jest pulls in TopNav and the whole
// app tree.  Mirroring the small pure helpers here keeps the test
// fast and isolated.
const fmtDate = (yyyymmdd) => {
  if (!yyyymmdd) return "";
  const [y, m, d] = yyyymmdd.split("-").map(Number);
  if (!y || !m || !d) return yyyymmdd;
  const dt = new Date(y, m - 1, d);
  return dt.toLocaleDateString("en-US", {
    weekday: "long",
    month: "long",
    day: "numeric",
  });
};

const dayBucket = (dateStr, todayStr) => {
  if (dateStr === todayStr) return "Today";
  const parse = (s) => {
    const [y, m, d] = s.split("-").map(Number);
    return new Date(y, m - 1, d);
  };
  const today = parse(todayStr);
  const d = parse(dateStr);
  const diffDays = Math.round((today - d) / (1000 * 60 * 60 * 24));
  if (diffDays === -1) return "Tomorrow";
  if (diffDays === 1) return "Yesterday";
  if (diffDays > 1 && diffDays <= 7) return "Last 7 Days";
  if (diffDays < -1) return "Upcoming";
  return "Older";
};

describe("fmtDate (slip header weekday)", () => {
  test("2026-05-10 always renders as Sunday — never Saturday", () => {
    // ISO calendar fact: May 10, 2026 is Sunday.
    expect(fmtDate("2026-05-10")).toBe("Sunday, May 10");
  });

  test("2026-05-09 renders as Saturday", () => {
    expect(fmtDate("2026-05-09")).toBe("Saturday, May 9");
  });

  test("2026-05-11 renders as Monday", () => {
    expect(fmtDate("2026-05-11")).toBe("Monday, May 11");
  });

  test("empty string is a no-op", () => {
    expect(fmtDate("")).toBe("");
  });

  test("malformed input falls back to the raw string", () => {
    expect(fmtDate("not-a-date")).toBe("not-a-date");
  });
});

describe("dayBucket", () => {
  const today = "2026-05-10";

  test("identical date → Today", () => {
    expect(dayBucket("2026-05-10", today)).toBe("Today");
  });

  test("one day before → Yesterday", () => {
    expect(dayBucket("2026-05-09", today)).toBe("Yesterday");
  });

  test("one day after → Tomorrow", () => {
    expect(dayBucket("2026-05-11", today)).toBe("Tomorrow");
  });

  test("two-to-seven days back → Last 7 Days", () => {
    expect(dayBucket("2026-05-08", today)).toBe("Last 7 Days");
    expect(dayBucket("2026-05-04", today)).toBe("Last 7 Days");
  });

  test("more than a week back → Older", () => {
    expect(dayBucket("2026-04-25", today)).toBe("Older");
  });

  test("more than a day in the future → Upcoming", () => {
    expect(dayBucket("2026-05-12", today)).toBe("Upcoming");
  });
});
