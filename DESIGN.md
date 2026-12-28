---
name: ScreenPulse
description: Calibrated daylight proofing desk for macOS screen monitoring, Retina region cropping, and Telegram coding-agent control.
colors:
  daylight-paper: "#f5f4f0"
  proof-white: "#ffffff"
  paper-tint: "#faf9f6"
  stone-subtle: "#f1efe9"
  stone-border: "#dfdcd3"
  stone-border-strong: "#cbc6b9"
  ink-primary: "#17191d"
  ink-secondary: "#545a64"
  darkroom-graphite: "#1a1d21"
  frame-charcoal: "#1e2126"
  film-amber: "#b8580e"
  film-amber-hover: "#9d490a"
  film-amber-soft: "#fef4e8"
  film-amber-border: "#efc598"
  film-amber-ink: "#8a3f06"
  signal-emerald-bg: "#e7f6ec"
  signal-emerald-ink: "#146331"
  signal-amber-bg: "#fef4e5"
  signal-amber-ink: "#8f4704"
  signal-crimson-bg: "#fdecec"
  signal-crimson-ink: "#a61d1d"
typography:
  headline:
    fontFamily: "Manrope, -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif"
    fontSize: "1.375rem"
    fontWeight: 800
    lineHeight: 1.25
    letterSpacing: "-0.025em"
  title:
    fontFamily: "Manrope, -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif"
    fontSize: "0.9375rem"
    fontWeight: 700
    lineHeight: 1.35
    letterSpacing: "-0.015em"
  body:
    fontFamily: "Manrope, -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif"
    fontSize: "0.875rem"
    fontWeight: 400
    lineHeight: 1.5
  mono-data:
    fontFamily: "JetBrains Mono, ui-monospace, SF Mono, Menlo, monospace"
    fontSize: "0.75rem"
    fontWeight: 500
    lineHeight: 1.4
    fontFeature: "tnum"
rounded:
  sm: "6px"
  md: "8px"
  lg: "10px"
  pill: "99px"
spacing:
  xs: "6px"
  sm: "10px"
  md: "14px"
  lg: "18px"
  xl: "26px"
components:
  button-primary:
    backgroundColor: "{colors.film-amber}"
    textColor: "{colors.proof-white}"
    rounded: "{rounded.sm}"
    height: "36px"
    padding: "0 14px"
  button-primary-hover:
    backgroundColor: "{colors.film-amber-hover}"
  button-secondary:
    backgroundColor: "{colors.stone-subtle}"
    textColor: "{colors.ink-primary}"
    rounded: "{rounded.sm}"
    height: "36px"
    padding: "0 14px"
  panel:
    backgroundColor: "{colors.proof-white}"
    textColor: "{colors.ink-primary}"
    rounded: "{rounded.lg}"
    padding: "18px 20px"
  rail-nav:
    backgroundColor: "{colors.darkroom-graphite}"
    textColor: "{colors.proof-white}"
    width: "248px"
    padding: "18px 14px 16px"
---

# Design System: ScreenPulse

## Overview

**Creative North Star: "The Daylight Proofing Desk"**

ScreenPulse treats local macOS monitoring like an editorial photographic proofing desk: a darkroom-graphite navigation rail anchors system identity and live bot health on the left, while a calibrated warm daylight paper canvas (`#f5f4f0`) holds pure-white operational panels, numbered contact-sheet proof frames, and tabular monitoring data. Every surface is built for daylight workstation legibility and fast scanning rather than dark-mode hacker theatrics or generic cool-gray SaaS chrome.

All controls remain familiar, standard web components with restrained motion and strict semantic states so ML/AI engineers can crop a Retina log pane, check a schedule, or message Claude Code / `pi` without pausing to decipher invented affordances.

**Key Characteristics:**
- Warm daylight paper canvas paired with a full-height darkroom-graphite sidebar rail split into **Capture Ops** and **Remote Bridge**.
- Single film-amber primary action accent (`#b8580e`) reserved for primary capture actions, active proof selection, and loupe crop overlays.
- Self-hosted `Manrope` + `JetBrains Mono` variable WOFF2 fonts served offline from `/static/fonts/` with tabular numerals across all coordinates, timestamps, and counts.
- Numbered contact-sheet proof frames (`#051`, `#050`, `#049`) that keep visual captures immediately scannable alongside live schedules and agent transcripts.

## Colors

A restrained daylight neutral palette anchored by darkroom graphite and a single calibrated film-amber action accent, with semantic state tints used strictly for live status.

### Primary
- **Film Amber** (`#b8580e`): Primary action buttons (`Capture & Send`, `Create Schedule`, `Save Settings`), brand emblem fill, active proof border, and focus rings.
- **Film Amber Deep** (`#9d490a`): Hover and active press state for primary buttons.
- **Film Amber Soft** (`#fef4e8`) & **Film Amber Border** (`#efc598`) & **Film Amber Ink** (`#8a3f06`): Checked toggle chips (`HD PNG`, `Local only`), selected target rows, coordinate badges, and user chat bubbles.

### Neutral
- **Daylight Paper** (`#f5f4f0`): Primary workspace canvas ground.
- **Proof White** (`#ffffff`): Elevated panels, topbar, form inputs, and assistant chat bubbles.
- **Paper Tint** (`#faf9f6`) & **Stone Subtle** (`#f1efe9`): Secondary list rows, schedule cards, chat log wells, and secondary buttons.
- **Stone Border** (`#dfdcd3`) & **Stone Border Strong** (`#cbc6b9`): Panel framing, table dividers, and form control borders.
- **Ink Primary** (`#17191d`) & **Ink Secondary** (`#545a64`): Primary text and high-contrast muted metadata (≥4.5:1 on white and paper grounds).
- **Darkroom Graphite** (`#1a1d21`): Full-height navigation rail shell.
- **Frame Charcoal** (`#1e2126`): Calibrated dark backdrop behind screenshot thumbnails, preview loupe, and lightbox images so both light and dark monitor captures read cleanly.

### Semantic States
- **Signal Emerald** (`#146331` ink on `#e7f6ec`, border `#a7dbba`): Telegram ready, schedules active, captures sent, permissions granted.
- **Signal Amber** (`#8f4704` ink on `#fef4e5`, border `#f0ca91`): Schedules paused, unchanged frames skipped, agent busy.
- **Signal Crimson** (`#a61d1d` ink on `#fdecec`, border `#f2b4b4`): Capture failures, missing macOS Screen Recording permission, destructive actions (`Delete`, `Cancel Run`).

### Named Rules
**The Single-Accent Discipline.** Film amber (`#b8580e`) appears only on primary actions, checked toggles, selected crop targets, and the active proof frame—never as decorative fills on inactive surfaces.

## Typography

**UI Sans:** Self-hosted `Manrope` (variable 400–800) with `-apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif` fallback. Clean geometric-humanist proportions keep dense schedules, forms, and chat transcripts calm and crisp.

**Data & Coordinates Mono:** Self-hosted `JetBrains Mono` (variable 400–600) with `font-variant-numeric: tabular-nums` for pixel/point coordinates, cron schedules, uptime, capture frame numbers (`#051`), CLI flags, and diff scores.

### Hierarchy
- **Headline (`h1.page-title`):** 800 weight, `22px` (`1.375rem`), `-0.025em` tracking — topbar view title.
- **Panel Title (`h2`):** 700 weight, `15px` (`0.9375rem`), `-0.015em` tracking — section headers inside panels.
- **Body & Controls:** 400–600 weight, `14px` (`0.875rem`) body / `13px` controls, `1.5` line height.
- **Data & Labels:** 500–700 weight, `11px–12px` (`JetBrains Mono` for numeric/technical metadata, uppercase `0.07em` tracking strictly for nav group headings and form sub-labels, never eyebrows above page titles).

## Layout

- **Shell:** CSS Grid `248px minmax(0, 1fr)` with a sticky `100vh` navigation rail inside a full-height `.rail-track` column so the graphite rail extends cleanly to the bottom of tall scrolling pages.
- **Topbar:** Sticky `60px` white bar (`padding: 10px 26px`) holding the view title, live status pills, Keep Awake duration + toggle, Pause Schedules toggle, and an off-overview `Snap Now` shortcut.
- **Workspace:** `max-width: 1360px`, `padding: 20px 26px 40px`, `18px` vertical gap between sections.
- **Grids:** 5-column horizontal `.snap-bar` on desktop, 4-up `.proof-strip` for Recent Contact Sheet, `1.3fr / 1fr` `.overview-split`, `350px / 1fr` `.targets-layout`, `1.2fr / 1fr` `.settings-split`.
- **Breakpoints:** `1180px` (2-up proof strip, single-column split layouts), `900px` (rail collapses to slide-out drawer with backdrop and topbar menu button), `600px` (single-column snap bar and proof cards).

## Elevation & Depth

ScreenPulse relies primarily on tonal layering (`#f5f4f0` paper → `#ffffff` panels → `#faf9f6` inset rows) and crisp `1px` borders rather than heavy drop shadows.

**Shadow Vocabulary:**
- `--shadow-sm`: `0 1px 2px rgba(23, 25, 29, 0.05)` — subtle lift on white workspace panels.
- `--shadow-md`: `0 10px 28px rgba(23, 25, 29, 0.12)` — elevated Lightbox modal and floating toast notifications.

## Shapes

- **Panels:** `10px` radius (`--radius`), `1px solid #dfdcd3`.
- **Inner Cards & Proof Frames:** `8px` radius.
- **Inputs, Selects, Buttons, Toggle Chips:** `6px` radius (`--radius-sm`), uniform `36px` standard height (`32px` compact height `.btn-sm`).
- **Status Pills & Nav Badges:** `99px` full pill radius.

## Components

### Primary & Secondary Buttons
Uniform `36px` (`32px` compact) pill-free rectangles (`6px` radius), 600 weight, `150ms` ease transitions, explicit `:disabled` (`opacity: 0.45`) and `:focus-visible` (`2px solid #b8580e`, `2px` offset) states.

### Contact Sheet Proof Card (Signature Component)
A `1px` bordered frame (`8px` radius) pairing a `152px` `#1e2126` thumbnail viewport (with overlaid `#051` frame number chip and `HD PNG`/`PHOTO`/`REGION` format stamp) with a white caption bar showing title, tabular resolution/relative time, and semantic delivery pill. The newest frame highlights with a `1px` film-amber border (`#b8580e`).

### Proofing Loupe & Region Cropper
Live preview image seated on a `#23262c` stage with `crosshair` cursor, amber drag-selection box (`2px solid #f59e0b`, translucent `16%` fill), and real-time macOS point coordinate readout (`x,y · w×h pt`).

### Navigation Rail
`248px` `#1a1d21` rail with 1.8px-stroke inline SVG icons, translucent active highlight (`rgba(255,255,255,0.11)`), tabular count badges, and a bottom live bot/display telemetry card.

### Form Controls & Toggle Chips
`36px` white inputs and selects (`1px solid #cbc6b9`) with amber focus ring (`0 0 0 3px rgba(184, 88, 14, 0.14)`). Compact `.toggle-chip` controls (`HD PNG`, `Local only`) shift to `#fef4e8` fill and `#b8580e` border when checked.

## Do's and Don'ts

### Do:
- **Do** use self-hosted `Manrope` and `JetBrains Mono` from `/static/fonts/` so the local app remains 100% offline-capable.
- **Do** render every capture number, resolution, coordinate, diff score, and countdown with `font-variant-numeric: tabular-nums`.
- **Do** keep one unmistakable primary film-amber CTA (`#b8580e`) per viewport.
- **Do** draw all UI icons as consistent 1.8px–2.1px inline SVGs rather than Unicode emoji.
- **Do** display human-readable delivery statuses (`Sent`, `Unchanged`, `Locked`, `Local`, `Failed`) instead of raw database slugs.

### Don't:
- **Don't** add dark-mode hacker neons, cool-gray generic SaaS overrides, gradient text, or one-sided accent bars on rounded boxes.
- **Don't** nest bordered cards inside bordered cards; use flat tinted sections (`#faf9f6`) or `1px` horizontal rules instead.
- **Don't** place kickers or eyebrows above view titles or section headings.
- **Don't** add external CDN scripts or fonts that break offline `127.0.0.1` execution.
