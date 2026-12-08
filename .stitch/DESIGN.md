# Design System: narciFarm — Obsidian Telemetry Cockpit

**Project ID:** `narcifarm-telemetry-cockpit`

## 1. Visual Theme & Atmosphere
An industrial, precision-engineered device farm cockpit modeled after hardware instrumentation benches and modern observability suites.

- **Density:** Cockpit Dense (`8 / 10`) — high information yield with disciplined 1px structural separation and zero visual clutter.
- **Variance:** Offset Asymmetric (`6 / 10`) — asymmetric split-screen sign-in, three-column command workspace (Navigation Rail + Fleet Dock + Fluid Canvas), varied hardware-card grids rather than uniform 3-column marketing blocks.
- **Motion:** Fluid Spring CSS (`6 / 10`) — tactile spring curves (`cubic-bezier(0.22, 1, 0.36, 1)`), subtle perpetual telemetry pulse on live status indicators, hardware-accelerated `transform` and `opacity` transitions only.
- **Light Mode Companion ("Architectural Porcelain"):** Matte alabaster drafting surfaces paired with crisp charcoal ink and deep telemetry teal for high-glare lab environments.

## 2. Color Palette & Roles

### Dark Mode (Default — Obsidian Telemetry)
- **Obsidian Canvas** (`#0B0E11`) — Primary viewport background; deep slate-charcoal, never pure `#000000`.
- **Carbon Shell** (`#11161C`) — Navigation rail, device fleet sidebar, sticky header, frameless Electron titlebar.
- **Graphite Surface** (`#171D25`) — Primary cards, workspace panels, data table surfaces, floating modals.
- **Steel Elevated** (`#1E2630`) — Form inputs, interactive secondary buttons, table hover rows, nested telemetry chips.
- **Alabaster Ink** (`#F1F5F9`) — Primary headings, device serial emphasis, active labels.
- **Slate Steel** (`#8B98A9`) — Secondary labels, table column headers, helper descriptions, navigation categories.
- **Muted Ash** (`#5B6777`) — Input placeholders, disabled states, tertiary timestamps.
- **Hairline Border** (`rgba(148, 163, 184, 0.12)`) — 1px structural borders separating shells, cards, and table rows.
- **Active Hairline** (`rgba(148, 163, 184, 0.24)`) — Hovered borders, control outlines, active panel frames.
- **Telemetry Teal** (`#18A999`) — Single calibrated primary accent (saturation strictly below 80%). Reserved for primary CTAs, active navigation indicator bars, checked controls, progress fills, and keyboard focus rings.
- **Telemetry Teal Hover** (`#1FBCA9`) — Primary CTA hover highlight.
- **Telemetry Teal Soft** (`rgba(24, 169, 153, 0.12)`) — Subtle active pill fill and selected-state background tint.
- **Signal Green** (`#22C55E`) — Functional status only: ADB ready, server ready, device online, test passed.
- **Signal Amber** (`#EAB308`) — Functional status only: warning, offline/unauthorized device, pending/wake notice.
- **Signal Crimson** (`#EF4444`) — Functional status only: destructive buttons, error logs, failed assertions, critical alerts.

### Light Mode (Architectural Porcelain)
- **Porcelain Canvas** (`#F4F6F8`) — Primary viewport background.
- **Pure Surface** (`#FFFFFF`) — Panels, navigation rail, cards, modals.
- **Soft Slate** (`#E9EDF2`) — Input wells, secondary buttons, hover chips.
- **Charcoal Ink** (`#14181F`) — Primary typography and headings.
- **Muted Slate** (`#5A6577`) — Secondary metadata and labels.
- **Deep Telemetry Teal** (`#0F8C7E`) — Single calibrated accent tuned for WCAG AA contrast on white surfaces.
- **Porcelain Hairline** (`rgba(15, 23, 42, 0.10)`) — Subtle crisp dividers.

## 3. Typography Rules
- **Display & Interface Sans:** `'Geist', 'Satoshi', 'PingFang SC', 'Noto Sans SC', 'Microsoft YaHei', sans-serif` — crisp geometric clarity; tight tracking (`-0.02em`) on page and panel headings; hierarchy driven by weight (`500`–`600`) and contrast rather than oversized headlines.
- **Telemetry & Code Mono:** `'JetBrains Mono', 'Cascadia Code', 'Consolas', monospace` — mandatory for device serials, ADB shell output, FPS counters, ports, timestamps, JSON steps, and high-density table metrics.
- **Numeric Precision:** `font-variant-numeric: tabular-nums` enforced on all counters, percentages, durations, coordinates, and live telemetry badges so values never jitter during updates.
- **Micro-Labels:** Uppercase category labels (`11px`, weight `600`, letter-spacing `0.08em`, Slate Steel `#8B98A9`).
- **Banned Fonts:** `Inter` and all serif fonts (`Times New Roman`, `Georgia`, `Garamond`) are strictly forbidden.

## 4. Component Stylings
- **Buttons:** Flat, subtly rounded corners (`7px`), zero neon outer glow. Tactile `translateY(1px)` press feedback on `:active`. Primary CTA uses Telemetry Teal (`#18A999`) with deep obsidian ink (`#061A18`) for razor-sharp contrast; secondary uses Steel Elevated (`#1E2630`) with hairline border; danger uses crimson hairline outline or solid Signal Crimson for destructive confirmation.
- **Cards & Containers:** Gently rounded corners (`12px`), Graphite Surface (`#171D25`), 1px Hairline Border, whisper-subtle obsidian-tinted drop shadow (`0 1px 2px rgba(5, 8, 12, 0.4)`). Inside dense tables and lists, rely on crisp 1px horizontal dividers rather than nested boxes.
- **Device Overview Cards:** Machined hardware bezel framing a `9:19` viewport over deep charcoal (`#0F141A`), elevating smoothly (`translateY(-2px)`) with a Telemetry Teal hairline ring on hover.
- **Inputs & Forms:** Crisp Steel Elevated (`#1E2630`) wells with `7px` corners, 1px Hairline Border, and clean Telemetry Teal focus ring (`0 0 0 2px rgba(24, 169, 153, 0.28)`). Labels placed clearly above or inline-left with consistent 8px spacing; no floating label gimmicks.
- **Navigation Rail:** Categorized vertical rail (`216px` expanded, `64px` collapsed icon-only mode) with 16px 1.5px-stroke geometric SVG icons and a sharp 2px left Telemetry Teal indicator bar on active selection.
- **Loaders & Status Indicators:** Shimmer skeleton wave for loading states; perpetual subtle radial pulse (`2.4s ease-in-out infinite`) on live online indicators (`.stat-dot.on`, `.dstate.device`).
- **Floating Mirror Deck:** Precision frameless bezel window with dedicated top control strip, tactile hardware side/bottom key bar, live telemetry pills (FPS / mode / resolution), and clean resize handle.
- **Command Palette (`Ctrl+K`):** Centered floating search deck (`540px` max-width) with backdrop blur, instant keyboard navigation (`↑`/`↓`/`Enter`/`Esc`) across tabs, devices, and workspace actions.

## 5. Layout Principles
- **Three-Column Command Architecture:**
  1. Left Categorized Workspace Rail (`216px` / `64px` collapsed)
  2. Collapsible Device Fleet Panel (`268px`) with search, bulk target selection, and group management
  3. Fluid Main Content Workspace (`min-width: 0`, generous `20px–24px` padding)
- **Asymmetric Split-Screen Entry:** Both WebUI Login and Electron Desktop Launcher use a 2-column asymmetric split (atmospheric hardware schematic / live boot telemetry alongside crisp authentication or connection form) with `min-height: 100dvh`.
- **Dense Workspace Segmentation:** Multi-domain tabs (Ops Matrix, Batch Operations, DevTools) include clean horizontal segmented sub-navigation bars so engineers can focus on one subsystem without losing DOM state.
- **Responsive Collapse:** Below `1080px` the fleet panel can collapse into a slide/compact dock; below `768px` multi-column layouts collapse cleanly into a single column with zero horizontal scroll overflow.

## 6. Motion & Interaction
- **Timing Curve:** Spring-weighted ease-out (`cubic-bezier(0.22, 1, 0.36, 1)`), `180ms` for micro-interactions, `240ms` for panels and modals.
- **Perpetual Micro-Interactions:** Subtle status pulse on live online device dots and ADB/Server health indicators; subtle shimmer sweep on connecting overlays.
- **Staggered Entrance:** Tab content cards and modal panels reveal cleanly via GPU-accelerated `transform` + `opacity` transitions (never animating `top`, `left`, `width`, or `height` in hot loops).

## 7. Anti-Patterns (Strictly Banned)
- No emojis anywhere in WebUI or Electron Desktop UI (use crisp 1.5px-stroke inline SVGs exclusively).
- No `Inter` font or serif fonts.
- No pure black (`#000000`).
- No AI purple/blue neon gradients or outer glow shadows.
- No oversaturated accents (keep saturation below 80%).
- No fabricated metrics, fake uptime numbers (`99.99%`), fake response times, or AI copy clichés ("Elevate", "Seamless", "Unleash", "Next-Gen").
- No overlapping text/images or cluttered 2-row wrapping browser tab bars.
