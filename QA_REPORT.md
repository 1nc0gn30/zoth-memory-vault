# Chronicle Vault — Visual & Responsive QA Audit Report

- **Target URL:** `http://127.0.0.1:8160`
- **Audit Script:** [qa_audit.mjs](file:///home/zoth/NullAITech/zoth-memory-vault/qa_audit.mjs) (Headless Chrome CDP across Desktop `1440×900` and Mobile `390×844`)
- **Screenshot Artifacts:** `/tmp/chronicle-qa-v2/` (`dark_*.jpg`, `light_*.jpg`, `dark_mobile.jpg`, `light_mobile.jpg`, `light_mobile_conversations.jpg`)
- **Summary Totals:** **22/22 automated DOM checks passed** (`0` console errors, `0` horizontal page overflows, `0` empty views, `0` missing `alt` attributes). Visual inspection of all screenshots uncovered **7 concrete CSS/UX polish items** detailed below.

---

## 1. Pass / Fail Matrix Across All 7 Tabs & Both Themes

> Automated DOM gates (`consoleErrors === 0`, `overflowPx === 0`, `textLength >= 50`) passed across all 22 runs. Visual status reflects human-eye screenshot inspection (`PASS` = clean layout & contrast; `WARN` = usable & legible with polish defects noted in Section 2).

| Tab (`data-view`) | Dark Desktop (`1440×900`) | Light Desktop (`1440×900`) | Mobile (`390×844`, Light & Dark) | `overflowPx` | `textLength` | Console Errors | Visual / UX Notes |
|---|---|---|---|---:|---:|---:|---|
| `01` Overview (`overview`) | **WARN** | **WARN** | **WARN** (Light & Dark) | 0 | 4,436 | 0 | Clean KPI & weekly cards; Light small gold text (`.eyebrow`, `.insight-box h4`) slightly low-contrast; Mobile `.topbar` is `214px` tall; `Hermes & Agent Fleet` category label tight against bar; `#cadence-canvas` `00–04` bar hue (`--warn`) closely resembles `--accent`. |
| `02` Continuity & Recall (`continuity`) | **PASS** | **WARN** | **WARN** | 0 | 20,240 | 0 | Split breakage/innovation lists and recall bar align cleanly; Light `.eyebrow` / `.btn-coffee` / `.tag-watch` bronze text on soft tint needs darker ink (`#855e04`). |
| `03` Pattern Radar (`patterns`) | **WARN** | **WARN** | **WARN** | 0 | 9,969 | 0 | Split pane & evidence excerpts render well; eyebrow still says `02 / PATTERN RADAR` instead of `03`. |
| `04` Watchlist & Phrases (`watchlist`) | **WARN** | **WARN** | **WARN** | 0 | 10,739 | 0 | Eyebrow says `03` instead of `04`; 3-field `.form-row` strands `Intent` select on a 50%-width orphan row. |
| `05` Conversations (`conversations`) | **WARN** | **WARN** | **WARN** | 0 | 14,088 | 0 | Eyebrow says `03` instead of `05`; `.search-bar` wraps `[Most Recent] [Search]` onto a 2nd orphan row & squeezes search input; on Mobile (`390px`), clicking tab `05` leaves the horizontal `.rail` scrolled at `01–03` with `05` off-screen. |
| `06` Rules & Hygiene (`rules`) | **WARN** | **WARN** | **WARN** | 0 | 9,974 | 0 | Eyebrow says `04` instead of `06`; 3-field `.form-row` strands `Scope` select on a 50%-width orphan row; optional field placeholders clip mid-word (`5-step read-on`, `fix and veri`). |
| `07` Sources & Docs (`sources`) | **WARN** | **WARN** | **WARN** | 0 | 32,552 | 0 | Eyebrow says `05` instead of `07`; `.lead` breaks mid-repo name (`zoth-memory-\nvault/...`); Dark `--ink-3` (`#6e6e85`) file paths sit below 4.5:1 contrast. |

---

## 2. Top Concrete CSS & UX Polish Recommendations

### 1. Fix Editorial Ivory Light Mode Small-Text & Bronze Contrast (`public/styles.css`)
- **Observed in:** `light_overview.jpg`, `light_patterns.jpg`, `light_rules.jpg`, `light_continuity.jpg`
- **Problem:** In Light Mode (`#faf9f5` / `#ffffff` / `#f3f1ea`), `--accent` (`#b8860b`) on `#f3f1ea` yields ~2.95:1 contrast for `10px–11px` uppercase labels (`.eyebrow`, `.insight-box h4`) and ~3.1:1 on `.btn-coffee` (`rgba(184,134,11,0.11)` tint). Similarly, `--ink-3` (`#667085`) on `#f3f1ea` weekly pills and metadata is ~4.3:1, and Dark Mode `--ink-3` (`#6e6e85`) on `#1b1b26` (`dark_sources.jpg`, `dark_watchlist.jpg`) is ~3.5:1.
- **Exact CSS Fix (`public/styles.css`):**
  ```css
  :root {
    --ink-3: #8d8da6; /* raises Dark subtle text on #1b1b26 from ~3.5:1 to ~5.4:1 */
    --accent-ink: #d4af37;
  }

  [data-theme="light"] {
    --ink-3: #525c6e; /* raises Light subtle text on #f3f1ea from ~4.3:1 to ~5.8:1 */
    --accent-ink: #855e04; /* dark antique bronze: >5.4:1 on #faf9f5 & #f3f1ea */
  }

  .eyebrow,
  .nav-num,
  .insight-box h4,
  .tag-watch,
  .btn-coffee,
  .footer a,
  .btn-link {
    color: var(--accent-ink);
  }
  ```

### 2. Compact Mobile Topbar & Fix Horizontal `.rail` Scrollbar + Active Tab Auto-Scroll (`public/styles.css`, `public/app.js`)
- **Observed in:** `light_mobile.jpg`, `dark_mobile.jpg`, `light_mobile_conversations.jpg`
- **Problem:**
  1. At `390×844`, `.topbar` expands to **`214px`** tall (consuming ~33% of vertical viewport with `.rail`).
  2. `.rail` displays a thick horizontal scrollbar track directly under tabs `01–02`, and when switching to tab `05 Conversations` (`light_mobile_conversations.jpg`), `.rail` stays scrolled at `01–03` so the active tab is off-screen.
  3. `.input` and `.select` remain `min-height: 38px` on mobile instead of `44px`.
- **Exact CSS Fix (`public/styles.css` inside `@media (max-width: 768px)`):**
  ```css
  @media (max-width: 768px) {
    .topbar {
      position: static;
      padding: 10px 14px;
      gap: 8px;
    }
    .brand-sub { display: none; }
    .topbar-right {
      width: 100%;
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 6px;
    }
    .status-pill {
      grid-column: 1 / -1;
      text-align: center;
      padding: 4px 8px;
      font-size: 11px;
    }
    .rail {
      scrollbar-width: none;
      -ms-overflow-style: none;
      padding: 8px 12px;
    }
    .rail::-webkit-scrollbar { display: none; }
    .btn, .chip, .input, .select { min-height: 44px; }
  }
  ```
- **JS UX Fix (`public/app.js` inside `switchView`):**
  ```js
  document.querySelector(`.nav-item[data-view="${view}"]`)
    ?.scrollIntoView({ behavior: "smooth", inline: "center", block: "nearest" });
  ```

### 3. Fix Orphan 3rd Field in `.form-row` on Watchlist & Rules Cards (`public/styles.css`)
- **Observed in:** `dark_rules.jpg`, `light_rules.jpg`, `dark_watchlist.jpg`, `light_watchlist.jpg`
- **Problem:** Inside two-column `.card` containers (`~640px` inner width), `.form-row { grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); }` only fits 2 items per row, stranding the 3rd field (`Scope` in Rules; `Intent` in Watchlist) alone at 50% width on a new row.
- **Exact CSS Fix (`public/styles.css`):**
  ```css
  .form-row {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(145px, 1fr));
    gap: 10px;
  }
  ```

### 4. Restructure `.search-bar` on Conversations Tab (`public/styles.css`)
- **Observed in:** `dark_conversations.jpg`, `light_conversations.jpg`, `light_mobile_conversations.jpg`
- **Problem:** At `1440px`, `.search-bar` wraps `[Most Recent]` and `[Search]` onto a ragged second line while squeezing `#conv-search` down to `~280px` (clipping its placeholder mid-word). On `390px` mobile, the `<select>` controls wrap into uneven widths.
- **Exact CSS Fix (`public/styles.css`):**
  ```css
  #view-conversations .search-bar {
    display: grid;
    grid-template-columns: repeat(5, minmax(0, 1fr)) auto;
    gap: 8px;
  }
  #view-conversations #conv-search {
    grid-column: 1 / -2;
  }
  #view-conversations #btn-conv-search {
    grid-column: -2 / -1;
  }
  @media (max-width: 1024px) {
    #view-conversations .search-bar {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
    #view-conversations #conv-search,
    #view-conversations #btn-conv-search {
      grid-column: 1 / -1;
    }
  }
  ```

### 5. Synchronize Section Eyebrow Numbers with Sidebar Rail (`public/index.html`)
- **Observed in:** `dark_patterns.jpg`, `dark_watchlist.jpg`, `dark_conversations.jpg`, `dark_rules.jpg`, `dark_sources.jpg`
- **Problem:** Sidebar rail labels are numbered `01`–`07`, while view `.eyebrow` prefixes still reflect older numbering (`02`, `03`, `03`, `04`, `05`).
- **Exact HTML Text Fix (`public/index.html`):**
  - `#view-patterns .eyebrow`: `02 / PATTERN RADAR` → `03 / PATTERN RADAR`
  - `#view-watchlist .eyebrow`: `03 / CUSTOM WATCHLIST` → `04 / CUSTOM WATCHLIST`
  - `#view-conversations .eyebrow`: `03 / UNIFIED ARCHIVE` → `05 / UNIFIED ARCHIVE`
  - `#view-rules .eyebrow`: `04 / WORKFLOW RULES` → `06 / WORKFLOW RULES`
  - `#view-sources .eyebrow`: `05 / CONTAINMENT, SOURCES & CLI` → `07 / CONTAINMENT, SOURCES & CLI`

### 6. Give Domain Category Labels Breathing Room & Differentiate 24h Cadence Late-Night Bars (`public/styles.css`, `public/app.js`)
- **Observed in:** `dark_overview_charts.jpg`, `light_overview_charts.jpg`
- **Problem:**
  1. `.proj-row` caps the left label column at `160px`, crowding `Hermes & Agent Fleet` and `General & Quick Ops` directly against the bar track.
  2. In `#cadence-canvas`, the `00–04` late-night bars (`--warn`) and daytime bars (`--accent`) are nearly the same gold/amber hue in Light Mode, reducing visual distinction for the `00–04` shaded band.
- **Exact CSS Fix (`public/styles.css`):**
  ```css
  .proj-row {
    grid-template-columns: minmax(135px, 188px) 1fr auto;
    gap: 14px;
  }
  ```
- **Canvas Polish (`public/app.js` inside `drawCadenceChart`):** Use `#e11d48` / `var(--danger)` for the friction line overlay (matching the card subtitle `"Red line: friction"`, whereas `drawCadenceChart` currently draws or blends warm tones) and `#d97706` vs `#b8860b` / `#64748b` or slightly muted daytime bars (`globalAlpha = 0.62`) so the `00–04` late-night band pops clearly.

### 7. Prevent Awkward Path Wrapping & Placeholder Truncation (`public/styles.css`, `public/index.html`)
- **Observed in:** `dark_sources.jpg`, `light_sources.jpg`, `dark_rules.jpg`, `light_rules.jpg`
- **Problem:** `#view-sources .lead` wraps `zoth-memory-vault` mid-hyphen across lines, and `#rule-remove` / `#rule-replace` placeholders clip mid-word inside half-width inputs.
- **Exact CSS Fix (`public/styles.css`):**
  ```css
  .lead code {
    white-space: nowrap;
    font-family: var(--font-mono);
    font-size: 0.88em;
    background: var(--bg-subtle);
    padding: 1px 5px;
    border-radius: 4px;
    border: 1px solid var(--border);
  }
  @media (max-width: 768px) {
    .lead code { white-space: normal; overflow-wrap: anywhere; }
  }
  ```
