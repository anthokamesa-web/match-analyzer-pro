/**
 * 2026-12-16 unified page header for every member-area page.
 *
 * One heading style, one spacing rule.  Swaps in for every page's
 * bespoke "eyebrow + h1 + subtitle + right-side CTA" block.
 *
 * Usage:
 *   <PageHeader
 *     eyebrow="Autopilot"
 *     title="Today's auto-placed slips"
 *     subtitle="The engine queues, prices and places these for you."
 *     right={<Button>Pause</Button>}
 *   />
 */
import React from "react";

export const PageHeader = ({ eyebrow, title, subtitle, right, children, className = "" }) => (
  <section
    className={`app-page-header max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 pt-8 pb-6 ${className}`}
    data-testid="app-page-header"
  >
    <div className="flex flex-col sm:flex-row sm:items-end sm:justify-between gap-3">
      <div className="min-w-0">
        {eyebrow && (
          <div className="text-sm font-medium text-muted-foreground mb-1.5" data-testid="page-header-eyebrow">
            {eyebrow}
          </div>
        )}
        {title && (
          <h1
            className="font-display text-3xl sm:text-4xl lg:text-5xl font-bold tracking-tight leading-[1.08]"
            data-testid="page-header-title"
          >
            {title}
          </h1>
        )}
        {subtitle && (
          <p className="mt-2 text-sm sm:text-base text-muted-foreground max-w-2xl leading-relaxed">
            {subtitle}
          </p>
        )}
      </div>
      {right && <div className="shrink-0">{right}</div>}
    </div>
    {children}
  </section>
);

export default PageHeader;
