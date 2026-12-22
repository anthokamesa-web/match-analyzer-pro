import React from "react";
import { legName, legReason } from "../lib/rejectedLegs";

// Lists each skipped selection with the reason the bookmaker step gave.
export const RejectedLegs = ({ items, testId, className = "mt-0.5 text-[10px]" }) => {
  if (!Array.isArray(items) || items.length === 0) return null;
  return (
    <div className={className} data-testid={testId}>
      Rejected leg{items.length === 1 ? "" : "s"}:
      <ul className="mt-0.5 space-y-0.5">
        {items.map((x, i) => {
          const reason = legReason(x);
          return (
            <li key={i} data-testid={`${testId}-item-${i}`}>
              {legName(x)}
              {reason && (
                <span className="font-mono opacity-80" data-testid={`${testId}-reason-${i}`}>
                  {" — "}{reason}
                </span>
              )}
            </li>
          );
        })}
      </ul>
    </div>
  );
};
