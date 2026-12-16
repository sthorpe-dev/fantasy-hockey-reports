# 🏒 ESPN Fantasy Hockey All-Play Analytics Reports

Automated Python analytics pipeline that pulls live and historical data from the ESPN Fantasy Hockey API, computes league-wide All-Play standings, category performance metrics, weekly honors, and skater value indices, and publishes static HTML dashboards to **GitHub Pages** for embedding into a **Google Sites** hub.

---

## 📊 Report Sections

Each generated report is formatted as a fixed-width (`1150px`) print- and embed-ready dashboard structured into five main areas:

### Header Banner & Historical Archive Selector
* Displays the league name, active evaluation period (e.g., `Weeks 1–12`), and the last build timestamp (`America/Toronto`).
* Includes a **Week Selector dropdown** powered by `manifest.json`. By default, `index.html` loads the live current week, while league managers can switch to any finalized historical week (`week-1.html` through the most recent completed week) directly inside the same frame.

### 1. Side-by-Side Hypothetical Standings
* **Week X Hypothetical Standings:** League-wide All-Play record (`W-L-T`) and Win % for the selected week.
* **Season Cumulative Standings:** Cumulative All-Play standings through the selected week, including week-over-week rank trend indicators (`▲` up, `▼` down, `━` unchanged).

### 2. Category Performance Matrix (Heatmap)
* Matrix of every team's output across all active scoring categories for the selected week.
* Cells are dynamically shaded along a `YlGn` green scale (`YlGn_r` inverted for lower-is-better categories such as GAA, GA, or Losses).
* Teams that do not meet the minimum goalie start threshold have goalie percentage categories zeroed out and flagged (`0.000 ⚠️`).

### 2.5. League Weekly Averages & Goalie Voodoo
* Dual-axis Matplotlib trend chart (encoded as WebP for low mobile memory usage) tracking league-wide weekly category averages across the season:
  * **Left Axis (Solid Lines):** Standard-volume categories.
  * **Right Axis (Dashed Lines):** High-volume categories (`max > 50`), such as Shots, Hits, or Saves.
  * **Goalie Wins Annotations:** Direct data labels plotted above the weekly Goalie Wins trend line.
* **🧙‍♂️ Average Goalie Voodoo Badge:** Floating summary card showing the season-to-date league average Save % across all qualifying (`>= 3` goalie starts) team-weeks.

### 3. Three-Column Deep Dive
* **🏒 Activity Audit:** Active skater games played and goalie starts for the selected week, alongside executed Free Agent/Waiver pickup counts split by skaters and goalies `(+X Adds)`, capped at 7 pickups per week. Flags teams below the goalie start minimum (`⚠️`).
* **⭐ Weekly Honors:** Seven automated weekly awards:
  * **🔥 Offensive Powerhouse:** Highest combined `Goals + Assists` (`G+A`).
  * **💥 Bangers Beast:** Highest combined `Hits + Blocks` (`H+B`).
  * **🎯 Efficiency Expert:** Highest `(G+A) / Active Skater GP`.
  * **💩 Inefficiency Award:** Lowest `(G+A) / Active Skater GP`.
  * **🧱 Brick Wall Award:** Lowest **GPR (Goalie Performance Rank)** — average category rank across active goalie categories among teams meeting the minimum start threshold.
  * **⚡ Workhorse Award:** Most active skater games played.
  * **🤡 Goalie Spam Award:** Highest combined `Goalie Starts + Goalie Adds`.
* **🏅 Season Highs & History:**
  * **Category Podiums:** Scrollable list of the top 3 single-week performances (`🥇`, `🥈`, `🥉`, ties supported) in each category through the selected week.
  * **👑 Overall Podium Leaders:** Medal tally ranking top teams by total medals, broken by Gold, Silver, and Bronze counts.
  * **🌳 11-0-0 Family Tree:** Hierarchical CSS lineage bracket tracking official matchup sweeps (`>= 10` wins, `0` losses, `0` ties).

### 4. Skater Roster Value Index (RVI) — "Second Page"
* 4-column grid of team cards highlighting each roster's **🔥 Most Valuable Skaters** (Top 3), **⭐ Core Contributors** (#4–#6), and **📉 Lowest RVI** skaters for the selected week, paired with Games Played (`GP`) and RVI score.

---

## 🧮 Methodology

### All-Play Engine
Rather than relying solely on head-to-head schedule luck, the script evaluates every unique pair of teams (`itertools.combinations`) in the league each week across all active categories:
* For each pair, the team winning more categories earns an All-Play **Win**, the opponent earns a **Loss**, and equal category wins result in a **Tie**.
* **Win Percentage:** `(Wins + 0.5 × Ties) / (Wins + Losses + Ties)`.
* Rankings sort by `(Win %, Wins)` descending.

### Minimum Goalie Starts Rule
* Default threshold: `MIN_GOALIE_STARTS = 3`.
* Goalie starts are verified daily from active lineup slots in ESPN's `mBoxscore` feed (excluding Bench/IR slot IDs `{7, 8, 9, 12, 13, 16, 17}`).
* If a team finishes below the minimum start threshold, **only goalie rate/percentage categories** (e.g., Save %, Win %) are zeroed out (`0.0`) for standings, heatmaps, and podiums; counting stats (Wins, Saves) remain intact.

### Live Boxscore Aggregation & Data Normalization
* Because ESPN's `cumulativeScore` field typically settles during overnight batch processing, the script scans daily `mBoxscore` splits (`statSourceId == "0"` matching each `scoringPeriodId`) for the active week and merges fresher live counting totals and derived goalie rate stats (SV%, GAA, W%) directly into the current week's data.
* Historical completed weeks use settled `cumulativeScore` values while still drawing daily lineup/player splits for Activity Audits and historical RVI cards.
* All API requests send no-cache headers plus a timestamp query parameter (`_cb`) to bypass edge caching, and numeric parsing runs through `safe_float()` to handle null, blank, `--`, or `MM:SS` API values safely.

### Roster Value Index (RVI)
RVI measures how much per-game value a skater provided relative **exclusively to their own roster** during the evaluated week (including bench players):
1. For every skater with `GP > 0`, compute per-game production in each active skater category: `rate = stat_total / GP`.
2. Find the team maximum per-game rate (`team_max`) in each active skater category.
3. Score each category as `(rate / team_max) × 100` (or `0` if `team_max == 0`).
4. Average those category scores across all active skater categories. An RVI of **100.0** indicates the skater led their team in per-game production across every active skater category.

---

## ⚙️ Automated Workflow & Architecture

### GitHub Actions Pipeline (`.github/workflows/deploy.yml`)
* **Triggers:**
  * Scheduled runs via cron (`0 3,9,15,21 * * *` UTC — roughly 4x daily, subject to standard GitHub Actions schedule queue variance).
  * Manual runs via **Actions → Refresh Fantasy Hockey Report → Run workflow** (`workflow_dispatch`).
  * Automatic builds on pushes to `main`.
* **Two-Job Pages Deployment:**
  1. **`build` job:** Checks out the repo, sets up Python `3.13`, installs `requirements.txt`, executes `generate_report.py` using encrypted repository secrets, and uploads `./public` via `actions/upload-pages-artifact@v4`.
  2. **`deploy` job:** Waits 30 seconds for artifact indexing and publishes the site via `actions/deploy-pages@v5`.

### Generated Output (`./public/`)
Every workflow run builds the entire live and historical site in a single pass with no extra Git commits to `main`:
* `index.html` — Default entry point displaying the live current week.
* `week-1.html` ... `week-N.html` — Complete, self-contained historical snapshots for every completed week, rendered using the exact same layout and cumulative data up through each respective week.
* `manifest.json` — Index of `live_week` and all available archived weeks read by the header dropdown.
* `version.json` — Build timestamp polled by `index.html` on load to bust stale GitHub Pages or browser iframe caches automatically.

### Google Sites & Mobile Optimization
* Designed to be embedded in Google Sites using **Pages → `+` → Full page embed** pointing to the repository's live GitHub Pages URL.
* Uses `-webkit-text-size-adjust: none`, WebP chart compression, `content-visibility: auto` on the Page 2 RVI grid, and iframe-only CSS `zoom` scaling (avoiding GPU-heavy `transform: scale()` layers and `backdrop-filter`) to preserve desktop table proportions and prevent iOS WebKit memory crashes during pinch-zooming.

---

## 📁 Repository Structure

```text
.
├── .github/
│   └── workflows/
│       └── deploy.yml       # Scheduled build & GitHub Pages deployment workflow
├── generate_report.py       # ESPN API ingestion, All-Play/RVI engine, HTML generator
├── requirements.txt         # Python package dependencies
└── README.md                # Project documentation
```

*(The `public/` folder is generated ephemerally during GitHub Actions runs and deployed directly to GitHub Pages rather than committed to the repository.)*

---

## 🚀 Setup & Configuration

### 1. Dependencies (`requirements.txt`)
```text
Jinja2==3.1.6
matplotlib==3.10.0
pandas==2.2.3
Pillow==11.1.0
requests==2.32.4
```

### 2. GitHub Repository Secrets
For private ESPN leagues, add your ESPN authentication cookies under **Settings → Secrets and variables → Actions → New repository secret**:
* `ESPN_S2` — Your ESPN `espn_s2` session cookie (URL-decoded automatically by the script).
* `SWID` — Your ESPN `SWID` cookie (curly braces `{...}` normalized automatically if omitted).

### 3. GitHub Pages Settings
Under **Settings → Pages → Build and deployment**, set **Source** to **GitHub Actions**.

### 4. League Configuration (`generate_report.py`)
Adjust the configuration block at the top of `generate_report.py` when adapting the repository for another league:
* `LEAGUE_ID` — ESPN league ID from your league URL.
* `SEASON_YEAR` — ESPN ending season year (e.g., `2027` for the 2026–27 NHL season).
* `MIN_GOALIE_STARTS` — Weekly minimum goalie starts required to qualify for goalie rate categories (default: `3`).
* `INCLUDE_IN_PROGRESS_WEEK` — Set to `True` to show live current-week stats or `False` to wait until a week concludes.
* `EXCLUDE_WEEKS` — Optional list of matchup period IDs to omit from evaluation.
* `TARGET_CATEGORIES` & `EXACT_STAT_MAP` — Category names and ESPN stat ID mappings for your league's scoring settings.
