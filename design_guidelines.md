# NDAKUBET — Design Guidelines (2026-12 Unified)

One look across the whole product.  Professional sportsbook aesthetic —
dark canvas, one brand colour, two typefaces, flat surfaces, zero
gradients.  Nothing here changes product features, data or bet
placement code.

---

## 1 — Colour

Dark canvas + **one** brand accent + two semantic signals.  Nothing
else carries meaning.

| Role               | Token (CSS var)          | HSL               | Hex       | Use                                      |
|--------------------|--------------------------|-------------------|-----------|------------------------------------------|
| Canvas             | `--background`           | `240 4% 5%`       | `#09090b` | Full-page background                     |
| Surface            | `--card`                 | `240 5% 7%`       | `#111113` | Panels, cards                            |
| Raised             | `--muted`                | `240 5% 9%`       | `#17171a` | Nested surfaces, inputs                  |
| Hairline           | `--border`               | `240 6% 13%`      | `#1f1f23` | Dividers, card borders                   |
| Text — primary     | `--foreground`           | `0 0% 98%`        | `#fafafa` | Body copy, headings                      |
| Text — secondary   | `--muted-foreground`     | `240 5% 55%`      | `#71717a` | Labels, timestamps                       |
| **Brand yellow**   | `--primary`, `--accent`  | `48 96% 53%`      | `#FACC15` | THE brand accent — buttons, highlights, logo, selection, focus ring |
| **Win green**      | `--success`              | `142 71% 45%`     | `#22c55e` | Won bets, "placed", positive P/L         |
| **Loss red**       | `--destructive`          | `350 89% 60%`     | `#f43f5e` | Lost bets, errors, negative P/L          |

### Rules
- **One brand colour**: brand yellow (`#FACC15`) is the only accent.
  Everything that used to be purple, indigo, blue, violet, fuchsia or
  pink now renders yellow (strong) or neutral (subtle tints).
- **Green = win only, Red = loss only.**  Don't use green for info,
  don't use red for emphasis.
- **No gradients.**  Every `bg-gradient-to-*` utility is flattened to
  a solid raised surface.
- Text on brand yellow is near-black (`#0b0b0e`), never white.
- Status chips use outlined pills, never filled bright swatches.

---

## 2 — Typography

Exactly **two** typefaces:

| Role                              | Family             | Weights        | Where                                                              |
|-----------------------------------|--------------------|----------------|--------------------------------------------------------------------|
| Sans — all text                   | **Inter**          | 400 · 500 · 600 · 700 · 800 | Body, headings, labels, buttons, nav, forms                        |
| Mono — odds & numbers only        | **IBM Plex Mono**  | 400 · 500 · 600 · 700       | Odds, stakes, payouts, P/L figures, timestamps (`.font-mono`, `.tabular-nums`, `<code>`, `<pre>`, `<kbd>`, `<samp>`) |

Removed (no longer requested or referenced as a live font):
`Barlow Condensed`, `Bricolage Grotesque`, `Geist`, `Geist Mono`,
`IBM Plex Sans`, `Inter Tight`, `JetBrains Mono`.

### Scale
- H1 (hero): `text-4xl sm:text-5xl lg:text-6xl`, weight 600–700, letter-spacing `-0.025em` to `-0.035em`.
- H2: `text-2xl sm:text-3xl`, weight 600.
- H3: `text-xl`, weight 600.
- Body: `text-sm sm:text-base`, weight 400.
- Eyebrow / label: 11px, weight 600, `letter-spacing: 0.14em`, upper-case.
- Odds / stakes / P/L: `font-mono tabular-nums` with slashed zero.

---

## 3 — Spacing & layout

- Border radius: `--radius: 0.625rem` (10px).  Cards / buttons / inputs all share this.
- Card padding: 16px (mobile) · 24px (desktop).
- Vertical rhythm: 8px grid (`gap-2 / gap-3 / gap-4 / gap-6`).
- Content max width: 1280px desktop (`max-w-7xl mx-auto`).
- Mobile: full-bleed with 16px side padding.
- Fixed bottom nav clearance: `pb-bottomnav` utility (safe-area aware).

---

## 4 — Components

### Buttons
- **Primary**: flat brand yellow, near-black label, 10px radius, subtle shadow (`0 8px 24px -14px rgba(250, 204, 21, 0.55)`).  No gradients.
- **Secondary**: transparent background, hairline border, white label.
- **Destructive**: flat red, white label.
- **Ghost**: no background, muted label, brand yellow on hover.

### Cards
- Background: `--card`.
- Border: 1px `--border`.
- Radius: 14px (`.nd-card`).
- Hover: border lifts to `foreground / 0.35` + 1px translate-Y.

### Pills / badges
- Outlined only.  Brand yellow for neutral emphasis, green for won, red for lost.  Never purple, blue, violet or fuchsia.

### Focus
- Ring: brand yellow (`--ring: 48 96% 53%`) at `ring-2`.

---

## 5 — Motion

- Easing: `cubic-bezier(0.22, 1, 0.36, 1)`.
- Durations: 150ms (hover), 260ms (fade-in), 320ms (fade-up).
- `prefers-reduced-motion` honoured globally.
