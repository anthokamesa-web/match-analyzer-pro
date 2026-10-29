import {
  appDateIso, appTodayIso, appTomorrowIso, addDaysIso, dayLabel, dayStripDates,
  fmtKickoffTime, getAppTimezone, setAppTimezone, weekStartIso,
} from "./appTime";

// Toronto is UTC-4 in October (EDT) and UTC-5 in January (EST).
const TOR_2330_OCT28 = "2026-10-29T03:30:00Z"; // 23:30 on Oct 28 in Toronto
const TOR_0030_OCT29 = "2026-10-29T04:30:00Z"; // 00:30 on Oct 29 in Toronto

beforeEach(() => setAppTimezone("America/Toronto"));

test("default app timezone is America/Toronto", () => {
  expect(getAppTimezone()).toBe("America/Toronto");
});

test("23:30 Toronto is still the 28th (UTC says the 29th)", () => {
  expect(TOR_2330_OCT28.slice(0, 10)).toBe("2026-10-29");
  expect(appDateIso(TOR_2330_OCT28)).toBe("2026-10-28");
  expect(fmtKickoffTime(TOR_2330_OCT28, "en-GB")).toBe("23:30");
});

test("00:30 Toronto is the 29th", () => {
  expect(appDateIso(TOR_0030_OCT29)).toBe("2026-10-29");
  expect(fmtKickoffTime(TOR_0030_OCT29, "en-GB")).toBe("00:30");
});

test("winter offset: 23:30 EST is 04:30 UTC next day", () => {
  expect(appDateIso("2027-01-16T04:30:00Z")).toBe("2027-01-15");
  expect(appDateIso("2027-01-16T05:30:00Z")).toBe("2027-01-16");
});

test("today / tomorrow follow Toronto, not UTC, around the 8pm Toronto rollover", () => {
  const at2330 = new Date(TOR_2330_OCT28);       // UTC date is already the 29th
  expect(appTodayIso(at2330)).toBe("2026-10-28");
  expect(appTomorrowIso(at2330)).toBe("2026-10-29");
  expect(dayLabel("2026-10-28", at2330)).toBe("today");
  expect(dayLabel("2026-10-29", at2330)).toBe("tomorrow");
  expect(dayLabel("2026-10-27", at2330)).toBe("yesterday");
  expect(dayLabel("2026-10-31", at2330)).toBeNull();

  const at0030 = new Date(TOR_0030_OCT29);
  expect(appTodayIso(at0030)).toBe("2026-10-29");
  expect(dayLabel("2026-10-29", at0030)).toBe("today");
  expect(dayLabel("2026-10-30", at0030)).toBe("tomorrow");
});

test("day strip labels Today/Tom by Toronto date", () => {
  const strip = dayStripDates(new Date(TOR_2330_OCT28));
  const byLabel = Object.fromEntries(strip.map((d) => [d.label, d.iso]));
  expect(byLabel.Yest).toBe("2026-10-27");
  expect(byLabel.Today).toBe("2026-10-28");
  expect(byLabel.Tom).toBe("2026-10-29");
  expect(strip).toHaveLength(9);
  expect(dayStripDates(new Date(TOR_0030_OCT29)).find((d) => d.label === "Today").iso)
    .toBe("2026-10-29");
});

test("timezone is configurable and ignores bad names", () => {
  setAppTimezone("UTC");
  expect(appDateIso(TOR_2330_OCT28)).toBe("2026-10-29");
  setAppTimezone("Not/AZone");
  expect(getAppTimezone()).toBe("UTC");
});

test("date-string arithmetic is timezone free", () => {
  expect(addDaysIso("2026-10-31", 1)).toBe("2026-11-01");
  expect(addDaysIso("2026-03-01", -1)).toBe("2026-02-28");
  expect(weekStartIso("2026-10-28")).toBe("2026-10-26");   // Wed -> Mon
  expect(weekStartIso("2026-11-01")).toBe("2026-10-26");   // Sun -> Mon
});
