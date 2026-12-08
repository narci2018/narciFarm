# SITE.md — narciFarm Project Constitution

## 1. Core Identity
- **Project Name**: narciFarm
- **Stitch Project ID**: `[local-stitch-design-system]`
- **Mission**: Precision Android device farm control plane providing real-time multi-device WebCodecs screen mirroring, MASTER group broadcast, visual/DOM scenario automation, MDM device policy management, network throttling, distributed agent federation, and operations matrix workflows.
- **Target Audience**: QA automation engineers, mobile reliability teams, device lab administrators, and operations coordinators managing fleets of physical Android hardware.
- **Voice**: Technical, calm, precise, instrumentation-grade. Zero marketing hype, zero fabricated numbers, zero playful emojis.

## 2. Visual Language
- **Vibe (Adjectives)**: **Obsidian**, **Precision**, **Telemetry-Grade**
- **Primary Aesthetic**: *Obsidian Telemetry Cockpit* — inspired by industrial hardware test benches, Linear, Raycast, and modern observability consoles.
- **Light Mode Counterpart**: *Architectural Porcelain* — bright matte drafting surfaces with deep teal calibration accents.
- **Core Discipline**: High-density clarity without clutter. Hairline structural borders, tabular-nums monospace telemetry, zero pure black (`#000000`), zero purple/blue AI neon glow clichés, single calibrated Telemetry Teal accent (`#18A999`).

## 3. Architecture & File Structure
- **Single Source of Truth**: `.stitch/DESIGN.md` → mapped 1:1 into `static/css/design-tokens.css`
- **WebUI (`static/`)** — zero-build static assets served directly by FastAPI (`narci/main.py`):
  - `static/css/design-tokens.css` — Stitch semantic tokens (Dark + Light themes)
  - `static/css/app.css` — Complete cockpit layout, hardware-bezel device cards, mirror deck, command palette, responsive rules
  - `static/index.html` — Semantic 3-column command cockpit preserving 100% of existing API/JS DOM bindings
  - `static/js/ui-shell.js` — Additive UX shell (Ctrl+K command palette, collapsible nav/fleet rails, segmented sub-tabs, SVG icon enforcer, Electron IPC bridge)
  - `static/mirror-popout.html` — Standalone frameless device mirror window (shared by WebUI popup & Electron OS-level detached windows)
- **Electron Desktop App (`desktop/`)**:
  - `desktop/main.js` — Frameless BrowserWindow host, automatic local FastAPI backend lifecycle manager, native System Tray, detached multi-monitor OS mirror windows, persistent config
  - `desktop/preload.js` — Context-isolated IPC bridge (`window.narciDesktop`)
  - `desktop/renderer/launcher.html|css|js` — Stitch-styled Boot Splash & Local/Remote Server Connection Console
  - `desktop/assets/icon.svg|icon.png` — Geometric hardware-grid application emblem
- **Navigation Strategy**: Categorized collapsible left workspace navigation rail (4 domains, 15 modules) + persistent collapsible Device Fleet drawer + `Ctrl+K` Command Palette + segmented sub-tab pills inside dense workspaces.

## 4. Live Sitemap
- [x] `static/index.html` — Asymmetric Split-Screen Login & 15-Tab Telemetry Cockpit
  - [x] Fleet: Device Overview (`overview`), Broadcast (`broadcast`), Batch / MDM / Netlimit (`batch`), Captures (`captures`)
  - [x] Automation: Scenario Studio (`scenario`), Scheduler (`schedule`), Test Reports (`reports`)
  - [x] Engineering: ADB Console (`console`), App Manager (`apps`), DevTools & Hierarchy Inspector (`devtools`), Health Monitor & Alerts (`monitor`)
  - [x] Operations & Admin: Ops Matrix (`ops`), Usage Analytics (`stats`), Team & Agents (`team`), System Logs (`logs`)
- [x] `static/mirror-popout.html` — Standalone Hardware-Bezel Mirror Deck
- [x] `desktop/renderer/launcher.html` — Electron Desktop Boot Splash & Server Connection Console

## 5. Roadmap (Backlog)
- **High Priority**:
  - Establish Stitch `DESIGN.md` & `design-tokens.css` single source of truth
  - Refactor WebUI into 3-column Obsidian Telemetry Cockpit with zero emojis and 100% DOM contract parity
  - Ship Electron Desktop App with frameless custom titlebar, backend auto-boot, native Tray, and multi-window detached device mirrors
- **Medium Priority**:
  - Add segmented workspace filters for dense Ops, Batch, and DevTools tabs
  - Add `Ctrl+K` Command Palette for instant keyboard navigation across tabs and devices
- **Low Priority**:
  - Windows NSIS / Portable installer build pipeline (`desktop/package.json` `build:win`)
  - Optional future sync with Google Stitch web/MCP via `.stitch/prompts/screens.md`

## 6. Creative Freedom Guidelines
- **Locked**: All backend REST/WS contracts, all 330+ existing DOM IDs referenced by `app.js`/`mirror.js`/`scenario.js`, the single Telemetry Teal accent (`#18A999`), zero-emoji rule, zero-fake-data rule.
- **Flexible**: Micro-motion spring curves, SVG schematic graphics in login/empty states, sub-tab organization within multi-card workspaces, desktop window chrome refinements.
