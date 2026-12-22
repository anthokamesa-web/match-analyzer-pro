import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { legName, legReason } from "./rejectedLegs";
import { RejectedLegs } from "../components/RejectedLegs";

test("legName prefers teams, falls back to pick / market", () => {
  expect(legName({ home_team: "Arsenal", away_team: "Chelsea" })).toBe("Arsenal vs Chelsea");
  expect(legName({ home_team: "Arsenal" })).toBe("Arsenal vs ?");
  expect(legName({ pick: "Over 2.5", market_label: "Total" })).toBe("Over 2.5");
  expect(legName({ market_label: "Total" })).toBe("Total");
  expect(legName(null)).toBe("?");
});

test("legReason returns the reason text or empty", () => {
  expect(legReason({ reason: "outcome_not_found" })).toBe("outcome_not_found");
  expect(legReason({})).toBe("");
  expect(legReason({ reason: null })).toBe("");
});

test("RejectedLegs shows every skipped selection with its reason", () => {
  const html = renderToStaticMarkup(
    <RejectedLegs
      testId="rl"
      items={[
        { home_team: "A", away_team: "B", reason: "outcome_not_found" },
        { home_team: "C", away_team: "D", reason: "no_selector" },
        { home_team: "E", away_team: "F", reason: "navigate_failed:timeout" },
        { home_team: "G", away_team: "H", reason: "slip_count_did_not_increment (expected 1, got 0)" },
        { home_team: "I", away_team: "J" },
      ]}
    />
  );
  expect(html).toContain("Rejected legs:");
  for (const r of ["outcome_not_found", "no_selector", "navigate_failed:timeout",
                   "slip_count_did_not_increment (expected 1, got 0)"]) {
    expect(html).toContain(r);
  }
  expect(html).toContain('data-testid="rl-reason-0"');
  expect(html).not.toContain('data-testid="rl-reason-4"');
  expect(html).toContain("I vs J");
});

test("RejectedLegs renders nothing for empty lists and singular label for one", () => {
  expect(renderToStaticMarkup(<RejectedLegs testId="rl" items={[]} />)).toBe("");
  expect(renderToStaticMarkup(<RejectedLegs testId="rl" items={undefined} />)).toBe("");
  expect(renderToStaticMarkup(<RejectedLegs testId="rl" items={[{ pick: "X" }]} />))
    .toContain("Rejected leg:");
});
