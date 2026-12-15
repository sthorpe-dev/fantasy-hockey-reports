import base64
import glob
import io
import json
import os
import shutil
import urllib.parse
from datetime import datetime
from zoneinfo import ZoneInfo
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd
import requests
import warnings

# Suppress minor Matplotlib warnings
warnings.filterwarnings("ignore", module="matplotlib")

# Matplotlib colormap compatibility across environments
if hasattr(matplotlib, "colormaps") and not hasattr(
    matplotlib.colormaps, "get_cmap"
):
    matplotlib.colormaps.get_cmap = lambda name: plt.get_cmap(name)

# ==========================================
# 1. LEAGUE CONFIGURATION & CREDENTIALS
# ==========================================
LEAGUE_ID = "2070769" #Paste from ESPN League URL
SEASON_YEAR = 2027
MIN_GOALIE_STARTS = 3
WEEKLY_ADD_CAP = 7
EXCLUDE_WEEKS = [] #Update to current week+1
INCLUDE_IN_PROGRESS_WEEK = True

ESPN_S2_RAW = os.environ.get("ESPN_S2", "")
SWID = os.environ.get("SWID", "")

if not ESPN_S2_RAW or not SWID:
    raise RuntimeError("Missing ESPN_S2 or SWID environment variables.")

ESPN_S2 = urllib.parse.unquote(ESPN_S2_RAW)
LOWER_IS_BETTER_IDS = []

# Master ESPN Fantasy Hockey Stat Dictionary (covers standard + custom H2H leagues)
EXACT_STAT_MAP = {
    "13": {"name": "Goals", "abbr": "G", "lower_is_better": False, "is_goalie": False},
    "14": {"name": "Assists", "abbr": "A", "lower_is_better": False, "is_goalie": False},
    "15": {"name": "Plus/Minus", "abbr": "+/-", "lower_is_better": False, "is_goalie": False},
    "16": {"name": "Points", "abbr": "PTS", "lower_is_better": False, "is_goalie": False},
    "17": {"name": "Penalty Minutes", "abbr": "PIM", "lower_is_better": False, "is_goalie": False},
    "29": {"name": "Shots on Goal", "abbr": "SOG", "lower_is_better": False, "is_goalie": False},
    "31": {"name": "Hits", "abbr": "HIT", "lower_is_better": False, "is_goalie": False},
    "32": {"name": "Blocked Shots", "abbr": "BLK", "lower_is_better": False, "is_goalie": False},
    "33": {"name": "Defensemen Points", "abbr": "DEF", "lower_is_better": False, "is_goalie": False},
    "38": {"name": "Power Play Points", "abbr": "PPP", "lower_is_better": False, "is_goalie": False},
    "39": {"name": "Shorthanded Points", "abbr": "SHP", "lower_is_better": False, "is_goalie": False},
    "23": {"name": "Faceoffs Won", "abbr": "FOW", "lower_is_better": False, "is_goalie": False},
    "8":  {"name": "Average Time on Ice", "abbr": "ATOI", "lower_is_better": False, "is_goalie": False},
    "1":  {"name": "Wins", "abbr": "W", "lower_is_better": False, "is_goalie": True},
    "6":  {"name": "Saves", "abbr": "SV", "lower_is_better": False, "is_goalie": True},
    "7":  {"name": "Shutouts", "abbr": "SO", "lower_is_better": False, "is_goalie": True},
    "9":  {"name": "Goals Against", "abbr": "GA", "lower_is_better": True, "is_goalie": True},
    "10": {"name": "Goals Against Average", "abbr": "GAA", "lower_is_better": True, "is_goalie": True},
    "11": {"name": "Save Percentage", "abbr": "SV%", "lower_is_better": False, "is_goalie": True},
    "12": {"name": "Win Percentage", "abbr": "W%", "lower_is_better": False, "is_goalie": True},
}

# Preferred display order for categories (auto-detects active ones from ESPN mSettings)
PREFERRED_STAT_ORDER = [
    "13", "14", "16", "15", "38", "39", "33", "29", "31", "32", "17", "23", "8",
    "1", "12", "10", "11", "6", "7", "9"
]

# Bench (7) and IR (8) slot IDs in ESPN Fantasy Hockey
BENCH_IR_SLOTS = {7, 8}

# ==============================================================================
# 2. HELPER FUNCTIONS
# ==============================================================================
def safe_float(val, default=0.0):
    """Safely converts ESPN API stat scores (None, '', '--', or 'MM:SS') to float."""
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if not s or s in ("--", "-", "N/A", "null", "None"):
        return default
    if ":" in s:
        parts = s.split(":")
        try:
            return float(parts[0]) * 60.0 + float(parts[1])
        except ValueError:
            return default
    try:
        return float(s)
    except ValueError:
        return default


def format_stat_value(stat_id, val):
    v = safe_float(val)
    if stat_id == "8":
        if v <= 0:
            return "0:00"
        mins = int(v // 60)
        secs = int(round(v % 60))
        if secs == 60:
            mins += 1
            secs = 0
        return f"{mins}:{secs:02d}"
    if stat_id in ("11", "12"):
        return f"{v:.3f}"
    if stat_id == "10":
        return f"{v:.2f}"
    if abs(v - round(v)) < 1e-6:
        return f"{int(round(v))}"
    return f"{v:.1f}"


def fetch_espn_data(params, headers=None):
    url = f"https://lm-api-reads.fantasy.espn.com/apis/v3/games/fhl/seasons/{SEASON_YEAR}/segments/0/leagues/{LEAGUE_ID}"
    cookies = {"espn_s2": ESPN_S2, "SWID": SWID}
    req_headers = {
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Pragma": "no-cache",
    }
    if headers:
        req_headers.update(headers)
    query_params = dict(params) if params else {}
    query_params["_cb"] = int(datetime.now().timestamp())
    response = requests.get(url, params=query_params, headers=req_headers, cookies=cookies, timeout=30)
    if response.status_code != 200:
        raise RuntimeError(f"Failed to fetch ESPN data (Status: {response.status_code}). Check cookies/League ID.")
    return response.json()


def get_daily_team_activity(
    target_week, scoring_periods, team_ids, active_skater_stat_ids, player_pos_cache, fetch_player_stats=False
):
    skater_gp = {t_id: 0 for t_id in team_ids}
    goalie_starts = {t_id: 0 for t_id in team_ids}
    player_weekly_stats = {t_id: {} for t_id in team_ids}
    live_team_totals = {
        t_id: {
            "skater_sums": {s: 0.0 for s in active_skater_stat_ids},
            "skater_toi_sec": 0.0,
            "g_wins": 0.0, "g_losses": 0.0, "g_otl": 0.0,
            "g_saves": 0.0, "g_sa": 0.0, "g_ga": 0.0, "g_toi_sec": 0.0, "g_so": 0.0,
        }
        for t_id in team_ids
    }

    for sp_id in scoring_periods:
        try:
            box_data = fetch_espn_data({"view": ["mBoxscore"], "scoringPeriodId": sp_id})
            schedule = box_data.get("schedule", [])
        except Exception:
            continue

        for matchup in schedule:
            if matchup.get("matchupPeriodId") != target_week:
                continue

            for side in ["home", "away"]:
                if side not in matchup:
                    continue
                team_id = matchup[side].get("teamId")
                if team_id not in skater_gp:
                    continue

                roster = (
                    matchup[side].get("rosterForCurrentScoringPeriod")
                    or matchup[side].get("rosterForMatchupPeriod")
                    or {}
                )
                entries = roster.get("entries", [])

                for entry in entries:
                    slot_id = entry.get("lineupSlotId")
                    is_active_slot = slot_id not in BENCH_IR_SLOTS
                    player = entry.get("playerPoolEntry", {}).get("player", {})

                    p_id = player.get("id")
                    if p_id and p_id not in player_pos_cache:
                        player_pos_cache[p_id] = (player.get("defaultPositionId") == 5)

                    is_goalie = (player.get("defaultPositionId") == 5) or (slot_id == 5)
                    p_name = player.get("fullName", "Unknown Player")

                    player_stats = player.get("stats", [])
                    played_today = False
                    today_s_dict = {}

                    for stat_split in player_stats:
                        if (
                            str(stat_split.get("statSourceId")) == "0"
                            and stat_split.get("scoringPeriodId") == sp_id
                        ):
                            s_dict = stat_split.get("stats", {})
                            if s_dict and len(s_dict) > 0:
                                played_today = True
                                today_s_dict = s_dict
                                break

                    if not played_today:
                        continue

                    if is_active_slot:
                        if is_goalie:
                            gs_stat = today_s_dict.get("0")
                            if gs_stat is not None:
                                if safe_float(gs_stat) > 0:
                                    goalie_starts[team_id] += 1
                            else:
                                if safe_float(today_s_dict.get("6", 0.0)) > 0 or safe_float(today_s_dict.get("27", 0.0)) > 0:
                                    goalie_starts[team_id] += 1

                            if fetch_player_stats:
                                lt = live_team_totals[team_id]
                                lt["g_wins"] += safe_float(today_s_dict.get("1", 0.0))
                                lt["g_losses"] += safe_float(today_s_dict.get("2", 0.0))
                                lt["g_otl"] += safe_float(today_s_dict.get("3", 0.0))
                                lt["g_ga"] += safe_float(today_s_dict.get("4", today_s_dict.get("9", 0.0)))
                                lt["g_sa"] += safe_float(today_s_dict.get("5", 0.0))
                                lt["g_saves"] += safe_float(today_s_dict.get("6", 0.0))
                                lt["g_so"] += safe_float(today_s_dict.get("7", 0.0))
                                lt["g_toi_sec"] += safe_float(today_s_dict.get("27", today_s_dict.get("25", 0.0)))
                        else:
                            skater_gp[team_id] += 1
                            if fetch_player_stats:
                                lt = live_team_totals[team_id]
                                for s_id in active_skater_stat_ids:
                                    if s_id != "8" and s_id in today_s_dict:
                                        lt["skater_sums"][s_id] += safe_float(today_s_dict[s_id])
                                if "27" in today_s_dict:
                                    lt["skater_toi_sec"] += safe_float(today_s_dict["27"])
                                elif "8" in today_s_dict:
                                    lt["skater_toi_sec"] += safe_float(today_s_dict["8"])

                    if fetch_player_stats and not is_goalie and is_active_slot:
                        if p_name not in player_weekly_stats[team_id]:
                            player_weekly_stats[team_id][p_name] = {s: 0.0 for s in active_skater_stat_ids}
                            player_weekly_stats[team_id][p_name]["GP"] = 0

                        player_weekly_stats[team_id][p_name]["GP"] += 1
                        for s_id in active_skater_stat_ids:
                            if s_id in today_s_dict:
                                player_weekly_stats[team_id][p_name][s_id] += safe_float(today_s_dict[s_id])

    if fetch_player_stats:
        return skater_gp, goalie_starts, player_weekly_stats, live_team_totals
    return skater_gp, goalie_starts


def get_weekly_transactions(scoring_periods, sp_to_week, team_ids, player_pos_cache):
    skater_adds = {}
    goalie_adds = {}

    for sp_id in scoring_periods:
        wk = sp_to_week.get(sp_id)
        if not wk:
            continue
        skater_adds.setdefault(wk, {t: 0 for t in team_ids})
        goalie_adds.setdefault(wk, {t: 0 for t in team_ids})

        tx_filter = {"transactions": {"filterType": {"value": ["FREEAGENT", "WAIVER"]}}}
        headers = {"x-fantasy-filter": json.dumps(tx_filter)}
        try:
            tx_data = fetch_espn_data({"view": ["mTransactions2"], "scoringPeriodId": sp_id}, headers=headers)
        except Exception:
            continue

        for tx in tx_data.get("transactions", []):
            if tx.get("status") != "EXECUTED":
                continue
            t_id = tx.get("teamId")
            if t_id not in team_ids:
                continue
            for item in tx.get("items", []):
                if item.get("type") == "ADD":
                    p_id = item.get("playerId")
                    is_g = player_pos_cache.get(p_id, False)
                    total_wk_adds = skater_adds[wk][t_id] + goalie_adds[wk][t_id]
                    if total_wk_adds < WEEKLY_ADD_CAP:
                        if is_g:
                            goalie_adds[wk][t_id] += 1
                        else:
                            skater_adds[wk][t_id] += 1

    return skater_adds, goalie_adds


def build_family_tree_html(sweeps, team_names):
    """Builds the hierarchical CSS .family-tree bracket of clean sweeps."""
    if not sweeps:
        return '<div style="font-size: 11.5px; color: #64748b; text-align: center; padding: 8px;">No sweeps recorded yet.</div>'

    children_map = {}
    all_winners = set()
    all_losers = set()
    for w_id, l_id, wk, _ in sweeps:
        children_map.setdefault(w_id, []).append((l_id, wk))
        all_winners.add(w_id)
        all_losers.add(l_id)

    roots = sorted(all_winners - all_losers) or sorted(all_winners)

    def render_node(t_id, is_root=False, visited=None):
        if visited is None:
            visited = set()
        visited.add(t_id)
        short_name = team_names.get(t_id, f"Team {t_id}")
        badge = f"👑 {short_name}" if is_root else short_name
        cls = "tree-node king" if is_root else "tree-node"
        kids = [(c_id, wk) for c_id, wk in children_map.get(t_id, []) if c_id not in visited]
        kids_html = ""
        if kids:
            kids_items = "".join(render_node(c_id, is_root=False, visited=set(visited)) for c_id, _ in kids)
            kids_html = f"<ul>{kids_items}</ul>"
        return f'<li><div class="{cls}">{badge}</div>{kids_html}</li>'

    root_items = "".join(render_node(r_id, is_root=True) for r_id in roots)
    return f'<div class="family-tree"><ul>{root_items}</ul></div>'


# ==============================================================================
# 3. CORE ANALYSIS & HTML REPORT GENERATOR
# ==============================================================================
def run_league_analysis(preloaded_general=None, activity_cache=None, tx_cache=None, max_week_cutoff=None, is_backfill=False):
    general_data = preloaded_general or fetch_espn_data({"view": ["mTeam", "mMatchupScore", "mSettings", "mStandings"]})

    league_name = general_data.get("settings", {}).get("name", f"League {LEAGUE_ID}")
    current_matchup_period = general_data.get("status", {}).get("currentMatchupPeriod", 1)
    current_sp = general_data.get("status", {}).get("latestScoringPeriod", 1)

    teams = general_data.get("teams", [])
    team_names = {}
    actual_standings = {}
    for t in teams:
        t_id = t["id"]
        name = t.get("name") or f"{t.get('location', '')} {t.get('nickname', '')}".strip() or f"Team {t_id}"
        team_names[t_id] = name
        rec = t.get("record", {}).get("overall", {})
        actual_standings[t_id] = {
            "W": rec.get("wins", 0),
            "L": rec.get("losses", 0),
            "T": rec.get("ties", 0),
        }
    team_ids = list(team_names.keys())

    # Detect active scoring categories from ESPN mSettings
    scoring_items = general_data.get("settings", {}).get("scoringSettings", {}).get("scoringItems", [])
    detected_ids = []
    reverse_overrides = {}
    for item in scoring_items:
        s_id = str(item.get("statId"))
        if s_id in EXACT_STAT_MAP:
            detected_ids.append(s_id)
            if "isReverseItem" in item:
                reverse_overrides[s_id] = bool(item["isReverseItem"])

    if detected_ids:
        active_stat_ids = [s for s in PREFERRED_STAT_ORDER if s in detected_ids]
        for s in detected_ids:
            if s not in active_stat_ids:
                active_stat_ids.append(s)
    else:
        active_stat_ids = ["13", "14", "33", "29", "31", "32", "17", "8", "12", "10", "11"]

    active_skater_stat_ids = [s for s in active_stat_ids if not EXACT_STAT_MAP[s]["is_goalie"]]
    active_goalie_stat_ids = [s for s in active_stat_ids if EXACT_STAT_MAP[s]["is_goalie"]]

    # Map Scoring Periods to Matchup Weeks
    matchup_periods_map = general_data.get("settings", {}).get("scheduleSettings", {}).get("matchupPeriods", {})
    week_to_sps = {}
    sp_to_week = {}
    if matchup_periods_map:
        for wk_str, sp_list in matchup_periods_map.items():
            try:
                wk_int = int(wk_str)
                week_to_sps[wk_int] = [int(x) for x in sp_list]
                for sp in week_to_sps[wk_int]:
                    sp_to_week[sp] = wk_int
            except ValueError:
                continue
    if not week_to_sps:
        for w in range(1, 30):
            sps = list(range(1, 7)) if w == 1 else list(range(7 + (w - 2) * 7, 7 + (w - 1) * 7))
            week_to_sps[w] = sps
            for sp in sps:
                sp_to_week[sp] = w

    # Parse schedule & pre-initialize 0.0 per team so the active week always loads cleanly
    schedule = general_data.get("schedule", [])
    weekly_stats = {}
    h2h_matchups_by_week = {}

    for matchup in schedule:
        period = matchup.get("matchupPeriodId")
        if period is None or period in EXCLUDE_WEEKS:
            continue
        if max_week_cutoff is not None:
            if period > max_week_cutoff:
                continue
        else:
            if INCLUDE_IN_PROGRESS_WEEK and period > current_matchup_period:
                continue
            if not INCLUDE_IN_PROGRESS_WEEK and period >= current_matchup_period:
                continue

        weekly_stats.setdefault(period, {})
        h2h_matchups_by_week.setdefault(period, [])

        if "home" in matchup and "away" in matchup:
            h2h_matchups_by_week[period].append((matchup["home"].get("teamId"), matchup["away"].get("teamId")))

        for side in ["home", "away"]:
            if side in matchup:
                t_id = matchup[side].get("teamId")
                if t_id is None:
                    continue
                base_scores = {str(s_id): 0.0 for s_id in active_stat_ids}
                if "cumulativeScore" in matchup[side] and matchup[side]["cumulativeScore"]:
                    score_by_stat = matchup[side]["cumulativeScore"].get("scoreByStat") or {}
                    for stat_id, stat_info in score_by_stat.items():
                        if str(stat_id) in active_stat_ids and isinstance(stat_info, dict):
                            base_scores[str(stat_id)] = safe_float(stat_info.get("score", 0))
                weekly_stats[period][t_id] = base_scores

    candidate_weeks = sorted([p for p, t_data in weekly_stats.items() if len(t_data) == len(team_ids)])
    if not candidate_weeks:
        return current_matchup_period, []

    # Stage 1: Daily Activity & Live Boxscore Totals
    player_pos_cache = {}
    weekly_skater_gp = {}
    weekly_goalie_starts = {}

    for wk in candidate_weeks:
        sps = [sp for sp in week_to_sps.get(wk, []) if sp <= current_sp + 1]
        cache_key = (wk, True)
        if activity_cache is not None and cache_key in activity_cache:
            skaters, goalies, p_stats, live_totals = activity_cache[cache_key]
        else:
            skaters, goalies, p_stats, live_totals = get_daily_team_activity(
                wk, sps, team_ids, active_skater_stat_ids, player_pos_cache, fetch_player_stats=True
            )
            if activity_cache is not None:
                activity_cache[cache_key] = (skaters, goalies, p_stats, live_totals)

        weekly_skater_gp[wk] = skaters
        weekly_goalie_starts[wk] = goalies

        for t_id, lt in live_totals.items():
            weekly_stats[wk].setdefault(t_id, {s: 0.0 for s in active_stat_ids})
            for s_id, live_val in lt["skater_sums"].items():
                if s_id != "8":
                    if s_id == "15":
                        if skaters.get(t_id, 0) > 0 and weekly_stats[wk][t_id].get(s_id, 0.0) == 0.0:
                            weekly_stats[wk][t_id][s_id] = live_val
                        elif abs(live_val) > abs(weekly_stats[wk][t_id].get(s_id, 0.0)):
                            weekly_stats[wk][t_id][s_id] = live_val
                    elif live_val > weekly_stats[wk][t_id].get(s_id, 0.0):
                        weekly_stats[wk][t_id][s_id] = live_val
            if "8" in active_stat_ids and skaters.get(t_id, 0) > 0 and lt["skater_toi_sec"] > 0:
                weekly_stats[wk][t_id]["8"] = lt["skater_toi_sec"] / skaters[t_id]

            if lt["g_saves"] > 0 or lt["g_sa"] > 0 or lt["g_toi_sec"] > 0:
                if "1" in active_stat_ids:
                    weekly_stats[wk][t_id]["1"] = max(lt["g_wins"], weekly_stats[wk][t_id].get("1", 0.0))
                if "6" in active_stat_ids:
                    weekly_stats[wk][t_id]["6"] = max(lt["g_saves"], weekly_stats[wk][t_id].get("6", 0.0))
                if "7" in active_stat_ids:
                    weekly_stats[wk][t_id]["7"] = max(lt["g_so"], weekly_stats[wk][t_id].get("7", 0.0))
                if "9" in active_stat_ids:
                    weekly_stats[wk][t_id]["9"] = max(lt["g_ga"], weekly_stats[wk][t_id].get("9", 0.0))
                if "11" in active_stat_ids and (lt["g_saves"] + lt["g_ga"]) > 0:
                    sa = lt["g_sa"] if lt["g_sa"] >= lt["g_saves"] else (lt["g_saves"] + lt["g_ga"])
                    weekly_stats[wk][t_id]["11"] = lt["g_saves"] / sa
                if "10" in active_stat_ids and lt["g_toi_sec"] > 0:
                    weekly_stats[wk][t_id]["10"] = (lt["g_ga"] * 3600.0) / lt["g_toi_sec"]
                if "12" in active_stat_ids and goalies.get(t_id, 0) > 0:
                    weekly_stats[wk][t_id]["12"] = lt["g_wins"] / goalies[t_id]

    completed_weeks = [
        p for p in candidate_weeks
        if any(safe_float(val) != 0 for s in weekly_stats[p].values() for val in s.values())
        or sum(weekly_skater_gp.get(p, {}).values()) > 0
        or (not is_backfill and INCLUDE_IN_PROGRESS_WEEK and p == current_matchup_period)
    ]

    if not completed_weeks:
        return current_matchup_period, []

    latest_week = max(completed_weeks)
    lw_player_stats = activity_cache[(latest_week, True)][2] if (activity_cache and (latest_week, True) in activity_cache) else {t_id: {} for t_id in team_ids}

    # Transactions for latest week
    lw_sps = [sp for sp in week_to_sps.get(latest_week, []) if sp <= current_sp + 1]
    if tx_cache is not None and latest_week in tx_cache:
        lw_skater_adds, lw_goalie_adds = tx_cache[latest_week]
    else:
        s_adds_all, g_adds_all = get_weekly_transactions(lw_sps, sp_to_week, team_ids, player_pos_cache)
        lw_skater_adds = s_adds_all.get(latest_week, {t: 0 for t in team_ids})
        lw_goalie_adds = g_adds_all.get(latest_week, {t: 0 for t in team_ids})
        if tx_cache is not None:
            tx_cache[latest_week] = (lw_skater_adds, lw_goalie_adds)

    # Stage 2: All-Play Engine, Weekly Trajectory & Sweeps
    all_play_totals = {t_id: {"W": 0, "L": 0, "T": 0} for t_id in team_ids}
    weekly_ap_record = {t_id: {} for t_id in team_ids}
    weekly_ap_pct = {t_id: {} for t_id in team_ids}
    sweeps = []
    num_cats = len(active_stat_ids)

    for wk in sorted(completed_weeks):
        wk_gs = weekly_goalie_starts.get(wk, {})
        wk_ap = {t_id: {"W": 0, "L": 0, "T": 0} for t_id in team_ids}

        for i in range(len(team_ids)):
            for j in range(i + 1, len(team_ids)):
                t1, t2 = team_ids[i], team_ids[j]
                t1_gs, t2_gs = wk_gs.get(t1, 0), wk_gs.get(t2, 0)

                for s_id in active_stat_ids:
                    meta = EXACT_STAT_MAP[s_id]
                    lower_better = reverse_overrides.get(s_id, meta["lower_is_better"])
                    is_g = meta["is_goalie"]

                    v1 = safe_float(weekly_stats[wk][t1].get(s_id, 0.0))
                    v2 = safe_float(weekly_stats[wk][t2].get(s_id, 0.0))

                    if is_g:
                        t1_ok = t1_gs >= MIN_GOALIE_STARTS
                        t2_ok = t2_gs >= MIN_GOALIE_STARTS
                        if not t1_ok and not t2_ok:
                            wk_ap[t1]["T"] += 1
                            wk_ap[t2]["T"] += 1
                            continue
                        elif t1_ok and not t2_ok:
                            wk_ap[t1]["W"] += 1
                            wk_ap[t2]["L"] += 1
                            continue
                        elif not t1_ok and t2_ok:
                            wk_ap[t2]["W"] += 1
                            wk_ap[t1]["L"] += 1
                            continue

                    if abs(v1 - v2) < 1e-7:
                        wk_ap[t1]["T"] += 1
                        wk_ap[t2]["T"] += 1
                    elif (v1 < v2) if lower_better else (v1 > v2):
                        wk_ap[t1]["W"] += 1
                        wk_ap[t2]["L"] += 1
                    else:
                        wk_ap[t2]["W"] += 1
                        wk_ap[t1]["L"] += 1

        for t_id in team_ids:
            w, l, t = wk_ap[t_id]["W"], wk_ap[t_id]["L"], wk_ap[t_id]["T"]
            all_play_totals[t_id]["W"] += w
            all_play_totals[t_id]["L"] += l
            all_play_totals[t_id]["T"] += t
            weekly_ap_record[t_id][wk] = f"{w}-{l}-{t}"
            tot = w + l + t
            weekly_ap_pct[t_id][wk] = ((w + 0.5 * t) / tot * 100.0) if tot > 0 else 50.0

        # Official H2H sweeps (only on completed weeks < current_matchup_period)
        if wk < current_matchup_period or is_backfill:
            for h_id, a_id in h2h_matchups_by_week.get(wk, []):
                if h_id not in team_ids or a_id not in team_ids:
                    continue
                hw, aw, ties = 0, 0, 0
                h_gs, a_gs = wk_gs.get(h_id, 0), wk_gs.get(a_id, 0)
                for s_id in active_stat_ids:
                    meta = EXACT_STAT_MAP[s_id]
                    lower_better = reverse_overrides.get(s_id, meta["lower_is_better"])
                    v_h = safe_float(weekly_stats[wk][h_id].get(s_id, 0.0))
                    v_a = safe_float(weekly_stats[wk][a_id].get(s_id, 0.0))
                    if meta["is_goalie"]:
                        hok, aok = h_gs >= MIN_GOALIE_STARTS, a_gs >= MIN_GOALIE_STARTS
                        if not hok and not aok:
                            ties += 1
                            continue
                        elif hok and not aok:
                            hw += 1
                            continue
                        elif aok and not hok:
                            aw += 1
                            continue
                    if abs(v_h - v_a) < 1e-7:
                        ties += 1
                    elif (v_h < v_a) if lower_better else (v_h > v_a):
                        hw += 1
                    else:
                        aw += 1
                if hw == num_cats and aw == 0:
                    sweeps.append((h_id, a_id, wk, f"{hw}-{aw}-{ties}"))
                elif aw == num_cats and hw == 0:
                    sweeps.append((a_id, h_id, wk, f"{aw}-{hw}-{ties}"))

    # Stage 3: True All-Play Standings Table (Original Clean Format)
    standings_rows = []
    for t_id in team_ids:
        ap = all_play_totals[t_id]
        ap_tot = ap["W"] + ap["L"] + ap["T"]
        ap_pct = ((ap["W"] + 0.5 * ap["T"]) / ap_tot * 100.0) if ap_tot > 0 else 0.0

        act = actual_standings[t_id]
        act_tot = act["W"] + act["L"] + act["T"]
        act_pct = ((act["W"] + 0.5 * act["T"]) / act_tot * 100.0) if act_tot > 0 else 0.0

        standings_rows.append({
            "t_id": t_id,
            "Team": team_names[t_id],
            "All-Play Record": f"{ap['W']}-{ap['L']}-{ap['T']}",
            "All-Play %": ap_pct,
            "ESPN Record": f"{act['W']}-{act['L']}-{act['T']}",
            "ESPN %": act_pct,
            "LW AP Rec": weekly_ap_record[t_id].get(latest_week, "0-0-0"),
            "LW AP %": weekly_ap_pct[t_id].get(latest_week, 0.0),
        })

    standings_rows.sort(key=lambda r: r["All-Play %"], reverse=True)
    for idx, r in enumerate(standings_rows, 1):
        r["AP Rank"] = idx

    standings_table_html = f"""
    <table style="width: 100%; border-collapse: collapse; font-size: 12.5px; text-align: center;">
        <thead>
            <tr style="background: #0f172a; color: #f8fafc; font-size: 11px; text-transform: uppercase;">
                <th style="padding: 8px 6px; text-align: center;">Rank</th>
                <th style="padding: 8px 10px; text-align: left;">Team</th>
                <th style="padding: 8px 6px;">All-Play Record</th>
                <th style="padding: 8px 6px;">All-Play Win %</th>
                <th style="padding: 8px 6px;">ESPN Record</th>
                <th style="padding: 8px 6px;">ESPN Win %</th>
                <th style="padding: 8px 6px;">W{latest_week} All-Play</th>
                <th style="padding: 8px 6px;">W{latest_week} Win %</th>
            </tr>
        </thead>
        <tbody>
    """
    for idx, r in enumerate(standings_rows):
        bg = "#ffffff" if idx % 2 == 0 else "#f8fafc"
        standings_table_html += f"""
            <tr style="background: {bg}; border-bottom: 1px solid #e2e8f0;">
                <td style="padding: 7px 6px; font-weight: 700; color: #1e3a8a;">#{r['AP Rank']}</td>
                <td style="padding: 7px 10px; text-align: left; font-weight: 600; color: #0f172a;">{r['Team']}</td>
                <td style="padding: 7px 6px; color: #334155;">{r['All-Play Record']}</td>
                <td style="padding: 7px 6px; font-weight: 700; color: #0f172a;">{r['All-Play %']:.1f}%</td>
                <td style="padding: 7px 6px; color: #334155;">{r['ESPN Record']}</td>
                <td style="padding: 7px 6px; color: #334155;">{r['ESPN %']:.1f}%</td>
                <td style="padding: 7px 6px; color: #334155;">{r['LW AP Rec']}</td>
                <td style="padding: 7px 6px; font-weight: 600; color: #1d4ed8;">{r['LW AP %']:.1f}%</td>
            </tr>
        """
    standings_table_html += "</tbody></table>"

    # Stage 4: Latest Week Category Heatmap
    lw_gs = weekly_goalie_starts.get(latest_week, {})
    heatmap_rows = []
    for r in standings_rows:
        t_id = r["t_id"]
        row_dict = {"Team": r["Team"], "_t_id": t_id}
        for s_id in active_stat_ids:
            abbr = EXACT_STAT_MAP[s_id]["abbr"]
            val = safe_float(weekly_stats[latest_week][t_id].get(s_id, 0.0))
            if EXACT_STAT_MAP[s_id]["is_goalie"] and lw_gs.get(t_id, 0) < MIN_GOALIE_STARTS:
                row_dict[abbr] = None
            else:
                row_dict[abbr] = val
        heatmap_rows.append(row_dict)

    df_hm = pd.DataFrame(heatmap_rows)
    col_bounds = {}
    for s_id in active_stat_ids:
        abbr = EXACT_STAT_MAP[s_id]["abbr"]
        valid_vals = [v for v in df_hm[abbr].tolist() if v is not None and pd.notna(v)]
        col_bounds[s_id] = (min(valid_vals), max(valid_vals)) if valid_vals else (0.0, 1.0)

    hm_html = """
    <table style="width: 100%; border-collapse: collapse; font-size: 12px; text-align: center;">
        <thead>
            <tr style="background: #1e293b; color: #f8fafc; font-size: 11px;">
                <th style="padding: 7px 10px; text-align: left;">Team</th>
    """
    for s_id in active_stat_ids:
        hm_html += f'<th style="padding: 7px 5px;">{EXACT_STAT_MAP[s_id]["abbr"]}</th>'
    hm_html += "</tr></thead><tbody>"

    for _, row in df_hm.iterrows():
        hm_html += f'<tr style="border-bottom: 1px solid #e2e8f0;"><td style="padding: 6px 10px; text-align: left; font-weight: 600; color: #0f172a; background: #f8fafc;">{row["Team"]}</td>'
        for s_id in active_stat_ids:
            meta = EXACT_STAT_MAP[s_id]
            abbr = meta["abbr"]
            lower_better = reverse_overrides.get(s_id, meta["lower_is_better"])
            raw_v = row[abbr]
            if raw_v is None or pd.isna(raw_v):
                hm_html += '<td style="padding: 6px 5px; background: #fef2f2; color: #991b1b; font-size: 11px;">⚠️ &lt;3 GS</td>'
            else:
                lo, hi = col_bounds[s_id]
                if hi > lo:
                    norm = (hi - raw_v) / (hi - lo) if lower_better else (raw_v - lo) / (hi - lo)
                else:
                    norm = 0.5
                if norm >= 0.5:
                    alpha = (norm - 0.5) * 2.0
                    r_c = int(255 - alpha * (255 - 187))
                    g_c = int(255 - alpha * (255 - 247))
                    b_c = int(255 - alpha * (255 - 208))
                else:
                    alpha = (0.5 - norm) * 2.0
                    r_c = int(255 - alpha * (255 - 254))
                    g_c = int(255 - alpha * (255 - 202))
                    b_c = int(255 - alpha * (255 - 202))
                disp = format_stat_value(s_id, raw_v)
                hm_html += f'<td style="padding: 6px 5px; background: rgb({r_c},{g_c},{b_c}); color: #0f172a; font-weight: 600;">{disp}</td>'
        hm_html += "</tr>"
    hm_html += "</tbody></table>"

    # Stage 5: Trajectory Matplotlib Chart
    fig, ax = plt.subplots(figsize=(11.2, 3.6))
    weeks_sorted = sorted(completed_weeks)
    cmap = plt.get_cmap("tab20")
    for idx, r in enumerate(standings_rows):
        t_id = r["t_id"]
        y_vals = [weekly_ap_pct[t_id].get(w, 50.0) for w in weeks_sorted]
        ax.plot(weeks_sorted, y_vals, marker="o", markersize=4, linewidth=1.8, label=r["Team"], color=cmap(idx % 20))

    ax.axhline(50, color="#94a3b8", linestyle="--", linewidth=1, alpha=0.7)
    ax.set_title("Weekly All-Play Win % Trajectory", fontsize=12, fontweight="bold", color="#0f172a", pad=10)
    ax.set_xlabel("Matchup Week", fontsize=10, color="#334155")
    ax.set_ylabel("All-Play Win %", fontsize=10, color="#334155")
    ax.set_xticks(weeks_sorted)
    ax.set_ylim(0, 102)
    ax.grid(True, linestyle=":", alpha=0.5)
    ax.legend(loc="center left", bbox_to_anchor=(1.01, 0.5), fontsize=8.5, frameon=False)
    plt.tight_layout()

    buf = io.BytesIO()
    fig.savefig(buf, format="webp", bbox_inches="tight", dpi=100)
    plt.close(fig)
    buf.seek(0)
    chart_base64 = base64.b64encode(buf.read()).decode("utf-8")
    chart_html = f'<img src="data:image/webp;base64,{chart_base64}" decoding="async" style="max-width: 100%; height: auto; border-radius: 8px; display: block; margin: 0 auto;">'

    # Stage 6: Exact 3-Column Bottom Grid (Activity Audit | Week Honors | Season Highs & History)
    lw_sk = weekly_skater_gp.get(latest_week, {})

    # Column 1: Activity Audit
    audit_rows_html = ""
    audit_sorted = sorted(team_ids, key=lambda t: lw_sk.get(t, 0), reverse=True)
    for idx, t_id in enumerate(audit_sorted):
        bg = "#ffffff" if idx % 2 == 0 else "#f8fafc"
        sk_gp = lw_sk.get(t_id, 0)
        gs_cnt = lw_gs.get(t_id, 0)
        s_add = lw_skater_adds.get(t_id, 0)
        g_add = lw_goalie_adds.get(t_id, 0)
        gs_warn = '<div style="font-size: 11px; margin-top: 2px;">⚠️</div>' if gs_cnt < MIN_GOALIE_STARTS else ""
        audit_rows_html += f"""
            <tr style="background: {bg}; border-bottom: 1px solid #e2e8f0;">
                <td style="padding: 6px 8px; font-weight: 600; color: #0f172a; text-align: left;">{team_names[t_id]}</td>
                <td style="padding: 6px 6px; text-align: center;"><b>{sk_gp}</b> <span style="color: #94a3b8; font-size: 11px;">(+{s_add} Adds)</span></td>
                <td style="padding: 6px 6px; text-align: center;"><b>{gs_cnt}</b> <span style="color: #94a3b8; font-size: 11px;">(+{g_add} Adds)</span>{gs_warn}</td>
            </tr>
        """

    col_1_html = f"""
        <div style="background: #ffffff; border: 1px solid #e2e8f0; border-radius: 8px; padding: 12px;">
            <h3 style="margin: 0 0 10px 0; font-size: 14px; color: #0f172a; border-bottom: 2px solid #0f172a; padding-bottom: 6px;">📈 Activity Audit</h3>
            <table style="width: 100%; border-collapse: collapse; font-size: 12px;">
                <thead>
                    <tr style="background: #0f172a; color: #ffffff; font-size: 11px;">
                        <th style="padding: 6px 8px; text-align: left;">Team</th>
                        <th style="padding: 6px 6px;">W{latest_week} Skater Games</th>
                        <th style="padding: 6px 6px;">W{latest_week} Goalie Starts</th>
                    </tr>
                </thead>
                <tbody>{audit_rows_html}</tbody>
            </table>
            <p style="font-size: 10.5px; color: #64748b; margin: 8px 0 0 0;">Active lineup counts for Week {latest_week}. Pickups are listed dynamically in brackets (+X), capped at {WEEKLY_ADD_CAP} per week.</p>
        </div>
    """

    # Column 2: Week Honors (Exact 7 Honors + GPR Brick Wall)
    def get_ga_total(t):
        return safe_float(weekly_stats[latest_week][t].get("13", 0)) + safe_float(weekly_stats[latest_week][t].get("14", 0))

    def get_hb_total(t):
        return safe_float(weekly_stats[latest_week][t].get("31", 0)) + safe_float(weekly_stats[latest_week][t].get("32", 0))

    off_winner = max(team_ids, key=get_ga_total)
    bang_winner = max(team_ids, key=get_hb_total)

    active_sk_teams = [t for t in team_ids if lw_sk.get(t, 0) > 0] or team_ids
    eff_winner = max(active_sk_teams, key=lambda t: get_ga_total(t) / max(lw_sk.get(t, 1), 1))
    ineff_winner = min(active_sk_teams, key=lambda t: get_ga_total(t) / max(lw_sk.get(t, 1), 1))
    workhorse_winner = max(team_ids, key=lambda t: lw_sk.get(t, 0))
    g_spam_winner = max(team_ids, key=lambda t: lw_gs.get(t, 0) + lw_goalie_adds.get(t, 0))

    # Brick Wall Award: Lowest average category rank (GPR) across active goalie categories (>= MIN_GOALIE_STARTS)
    valid_goalie_teams = [t for t in team_ids if lw_gs.get(t, 0) >= MIN_GOALIE_STARTS]
    if valid_goalie_teams and active_goalie_stat_ids:
        gpr_scores = {t: 0.0 for t in valid_goalie_teams}
        for g_stat in active_goalie_stat_ids:
            meta = EXACT_STAT_MAP[g_stat]
            lower_better = reverse_overrides.get(g_stat, meta["lower_is_better"])
            sorted_g = sorted(
                valid_goalie_teams,
                key=lambda t: safe_float(weekly_stats[latest_week][t].get(g_stat, 0.0)),
                reverse=not lower_better,
            )
            for rk_idx, t in enumerate(sorted_g, 1):
                gpr_scores[t] += rk_idx
        for t in valid_goalie_teams:
            gpr_scores[t] /= len(active_goalie_stat_ids)
        brick_winner = min(valid_goalie_teams, key=lambda t: gpr_scores[t])
        brick_name = team_names[brick_winner]
        brick_val = f"{gpr_scores[brick_winner]:.1f} GPR"
    else:
        brick_name = "No Qualifier (<3 GS)"
        brick_val = "--"

    def award_card(icon, title, winner_name, badge_text, bg_col, text_col, badge_bg, sub_note=""):
        sub_html = f'<div style="font-size: 9px; color: #94a3b8; margin-top: 2px;">{sub_note}</div>' if sub_note else ""
        return f"""
        <div style="display: flex; justify-content: space-between; align-items: center; background: {bg_col}; border-radius: 6px; padding: 8px 10px; margin-bottom: 8px;">
            <div style="padding-right: 6px;">
                <div style="font-size: 10.5px; font-weight: 800; color: {text_col}; text-transform: uppercase;">{icon} {title}</div>
                <div style="font-size: 12.5px; font-weight: 700; color: #0f172a; margin-top: 2px;">{winner_name}</div>
                {sub_html}
            </div>
            <div style="background: {badge_bg}; color: {text_col}; font-weight: 700; font-size: 11.5px; padding: 4px 8px; border-radius: 4px; text-align: right; white-space: nowrap;">{badge_text}</div>
        </div>
        """

    col_2_html = f"""
        <div style="background: #ffffff; border: 1px solid #e2e8f0; border-radius: 8px; padding: 12px;">
            <h3 style="margin: 0 0 10px 0; font-size: 14px; color: #0f172a; border-bottom: 2px solid #eab308; padding-bottom: 6px;">⭐ Week {latest_week} Honors</h3>
            {award_card("🔥", "Offensive Powerhouse", team_names[off_winner], f"{int(get_ga_total(off_winner))} G+A", "#fff7ed", "#c2410c", "#ffedd5")}
            {award_card("💥", "Bangers Beast", team_names[bang_winner], f"{int(get_hb_total(bang_winner))} H+B", "#fef2f2", "#b91c1c", "#fee2e2")}
            {award_card("🎯", "Efficiency Expert", team_names[eff_winner], f"{get_ga_total(eff_winner)/max(lw_sk.get(eff_winner,1),1):.2f} G+A/GP", "#ecfeff", "#0e7490", "#cffafe")}
            {award_card("💩", "Inefficiency Award", team_names[ineff_winner], f"{get_ga_total(ineff_winner)/max(lw_sk.get(ineff_winner,1),1):.2f} G+A/GP", "#f8fafc", "#64748b", "#e2e8f0")}
            {award_card("🧱", "Brick Wall Award", brick_name, brick_val, "#eff6ff", "#1d4ed8", "#dbeafe", "Avg Goalie Category Rank (Min 3 GS)")}
            {award_card("⚡", "Workhorse Award", team_names[workhorse_winner], f"{lw_sk.get(workhorse_winner, 0)} Active Games", "#f0fdf4", "#15803d", "#dcfce7")}
            {award_card("🤡", "Goalie Spam Award", team_names[g_spam_winner], f"{lw_gs.get(g_spam_winner, 0) + lw_goalie_adds.get(g_spam_winner, 0)} GS+Adds", "#faf5ff", "#7e22ce", "#f3e8ff")}
        </div>
    """

    # Column 3: Season Highs & History (Podiums + Centered Podium Leaders + Hierarchical Family Tree)
    medal_tally = {t_id: {"G": 0, "S": 0, "B": 0} for t_id in team_ids}
    podium_inner_html = ""
    medals_icons = [("🥇", "G"), ("🥈", "S"), ("🥉", "B")]

    for s_id in active_stat_ids:
        meta = EXACT_STAT_MAP[s_id]
        lower_better = reverse_overrides.get(s_id, meta["lower_is_better"])
        entries = []
        for wk in completed_weeks:
            for t_id in team_ids:
                if meta["is_goalie"] and weekly_goalie_starts.get(wk, {}).get(t_id, 0) < MIN_GOALIE_STARTS:
                    continue
                val = safe_float(weekly_stats[wk][t_id].get(s_id, 0.0))
                entries.append((val, t_id, wk))
        if not entries:
            continue
        entries.sort(key=lambda x: x[0], reverse=not lower_better)
        top3 = entries[:3]
        podium_inner_html += f'<div style="margin-bottom: 10px; padding-bottom: 6px; border-bottom: 1px solid #f1f5f9;"><div style="font-size: 11px; font-weight: 800; color: #1e3a8a; text-transform: uppercase; margin-bottom: 4px;">🏆 {meta["name"]}</div>'
        for idx_m, (val, t_id, wk) in enumerate(top3):
            icon, m_key = medals_icons[idx_m]
            medal_tally[t_id][m_key] += 1
            podium_inner_html += f"""
                <div style="display: flex; justify-content: space-between; font-size: 11.5px; padding: 2px 0;">
                    <span style="color: #0f172a; font-weight: 600;">{icon} {team_names[t_id]} <span style="color: #94a3b8; font-weight: 400;">(W{wk})</span></span>
                    <span style="background: #f1f5f9; padding: 1px 6px; border-radius: 4px; font-weight: 700; color: #0f172a;">{format_stat_value(s_id, val)}</span>
                </div>
            """
        podium_inner_html += "</div>"

    podium_leaders = sorted(
        team_ids,
        key=lambda t: (medal_tally[t]["G"] + medal_tally[t]["S"] + medal_tally[t]["B"], medal_tally[t]["G"], medal_tally[t]["S"]),
        reverse=True,
    )[:3]

    leaders_html = ""
    if len(podium_leaders) >= 1:
        t1 = podium_leaders[0]
        m1 = medal_tally[t1]
        tot1 = m1["G"] + m1["S"] + m1["B"]
        leaders_html += f"""
            <div style="text-align: center; margin-bottom: 8px;">
                <div style="font-size: 12px; font-weight: 700; color: #0f172a;">🥇 {team_names[t1]}</div>
                <div style="font-size: 11.5px; font-weight: 700; color: #1d4ed8;">{tot1} ({m1['G']}G {m1['S']}S {m1['B']}B)</div>
            </div>
        """
    if len(podium_leaders) >= 2:
        sub_cols = ""
        for idx_sub, t_sub in enumerate(podium_leaders[1:3], 1):
            ms = medal_tally[t_sub]
            tots = ms["G"] + ms["S"] + ms["B"]
            ic = medals_icons[idx_sub][0]
            sub_cols += f"""
                <div style="text-align: center; flex: 1;">
                    <div style="font-size: 11px; font-weight: 700; color: #0f172a;">{ic} {team_names[t_sub]}</div>
                    <div style="font-size: 10.5px; font-weight: 700; color: #1d4ed8;">{tots} ({ms['G']}G {ms['S']}S {ms['B']}B)</div>
                </div>
            """
        leaders_html += f'<div style="display: flex; justify-content: space-around; gap: 6px;">{sub_cols}</div>'

    tree_inner_html = build_family_tree_html(sweeps, team_names)

    col_3_html = f"""
        <div style="background: #ffffff; border: 1px solid #e2e8f0; border-radius: 8px; padding: 12px;">
            <h3 style="margin: 0 0 10px 0; font-size: 14px; color: #0f172a; border-bottom: 2px solid #2563eb; padding-bottom: 6px;">🏅 Season Highs &amp; History</h3>
            <div style="overflow-y: auto; max-height: 250px; padding-right: 4px; -webkit-overflow-scrolling: touch; overscroll-behavior: contain;">
                {podium_inner_html}
            </div>
            <div style="margin-top: 12px; padding-top: 10px; border-top: 1px solid #e2e8f0;">
                <div style="font-size: 11.5px; font-weight: 800; color: #0f172a; text-transform: uppercase; margin-bottom: 8px; text-align: center;">👑 Overall Podium Leaders</div>
                {leaders_html}
            </div>
            <div style="margin-top: 12px; padding-top: 10px; border-top: 1px solid #e2e8f0;">
                <div style="font-size: 11.5px; font-weight: 800; color: #0f172a; text-transform: uppercase; margin-bottom: 8px; text-align: center;">🌳 {num_cats}-0-0 Family Tree</div>
                {tree_inner_html}
            </div>
        </div>
    """

    # Stage 7: Section 4 - Roster Value Index (RVI) Team Skater MVPs
    all_week_players = []
    for t_id, p_map in lw_player_stats.items():
        for p_name, p_st in p_map.items():
            all_week_players.append((t_id, p_name, p_st))

    rvi_stats = [s for s in active_skater_stat_ids if s != "8"]
    stat_means = {}
    stat_stds = {}
    for s_id in rvi_stats:
        vals = [p[2].get(s_id, 0.0) for p in all_week_players]
        if vals:
            mean_v = sum(vals) / len(vals)
            var_v = sum((x - mean_v) ** 2 for x in vals) / len(vals)
            stat_means[s_id] = mean_v
            stat_stds[s_id] = (var_v ** 0.5) if var_v > 1e-9 else 1.0
        else:
            stat_means[s_id] = 0.0
            stat_stds[s_id] = 1.0

    mvp_cards_html = '<div style="display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px;">'
    for r in standings_rows:
        t_id = r["t_id"]
        p_map = lw_player_stats.get(t_id, {})
        scored_players = []
        for p_name, p_st in p_map.items():
            z_sum = sum((p_st.get(s_id, 0.0) - stat_means[s_id]) / stat_stds[s_id] for s_id in rvi_stats)
            scored_players.append((z_sum, p_name, p_st))
        scored_players.sort(key=lambda x: x[0], reverse=True)
        top_skaters = scored_players[:3]

        rows_p = ""
        for rank_p, (z_val, p_name, p_st) in enumerate(top_skaters, 1):
            g_v = int(p_st.get("13", 0))
            a_v = int(p_st.get("14", 0))
            sog_v = int(p_st.get("29", 0))
            hb_v = int(p_st.get("31", 0) + p_st.get("32", 0))
            rows_p += f"""
                <div style="display: flex; justify-content: space-between; align-items: center; padding: 5px 0; border-bottom: 1px solid #f1f5f9; font-size: 11.5px;">
                    <div>
                        <span style="font-weight: 700; color: #0f172a;">{rank_p}. {p_name}</span>
                        <div style="font-size: 10.5px; color: #64748b;">{g_v}G • {a_v}A • {sog_v}SOG • {hb_v}H+B ({p_st.get('GP', 0)} GP)</div>
                    </div>
                    <span style="background: #eff6ff; color: #1d4ed8; font-weight: 700; padding: 2px 6px; border-radius: 4px;">{z_val:+.2f}</span>
                </div>
            """
        if not rows_p:
            rows_p = '<div style="font-size: 11.5px; color: #94a3b8; padding: 6px 0;">No active skater stats recorded yet.</div>'

        mvp_cards_html += f"""
            <div style="background: #ffffff; border: 1px solid #e2e8f0; border-radius: 8px; padding: 10px 12px;">
                <div style="font-size: 12.5px; font-weight: 800; color: #0f172a; border-bottom: 2px solid #e2e8f0; padding-bottom: 5px; margin-bottom: 6px;">
                    #{r['AP Rank']} {r['Team']}
                </div>
                {rows_p}
            </div>
        """
    mvp_cards_html += "</div>"

    # Stage 8: Assemble Final HTML Report
    min_w, max_w = min(completed_weeks), max(completed_weeks)
    season_str = f"Week {max_w}" if min_w == max_w else f"Weeks {min_w} – {max_w}"
    if not is_backfill and INCLUDE_IN_PROGRESS_WEEK and latest_week == current_matchup_period:
        season_str += " (Live)"

    now_est = datetime.now(ZoneInfo("America/Toronto")).strftime("%b %d, %Y • %I:%M %p %Z")

    handout_html = f"""<!DOCTYPE html>
<html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=1190">
        <meta http-equiv="Cache-Control" content="no-cache, no-store, must-revalidate">
        <title>{league_name} - All-Play Report</title>
        <style>
            *, *::before, *::after {{
                -webkit-text-size-adjust: none !important;
                text-size-adjust: none !important;
            }}
            html, body {{
                margin: 0;
                padding: 0;
                background-color: #f1f5f9;
            }}
            .rvi-section {{
                content-visibility: auto;
                contain-intrinsic-size: 900px;
            }}
            .family-tree ul {{
                padding-top: 14px;
                position: relative;
                display: flex;
                justify-content: center;
                padding-left: 0;
                margin: 0;
                list-style: none;
            }}
            .family-tree > ul {{
                padding-top: 0;
                flex-wrap: wrap;
                gap: 8px;
            }}
            .family-tree li {{
                text-align: center;
                list-style-type: none;
                position: relative;
                padding: 14px 4px 0 4px;
            }}
            .family-tree > ul > li {{
                padding-top: 0;
            }}
            .family-tree li::before, .family-tree li::after {{
                content: '';
                position: absolute;
                top: 0;
                right: 50%;
                border-top: 1.5px solid #94a3b8;
                width: 50%;
                height: 14px;
            }}
            .family-tree li::after {{
                right: auto;
                left: 50%;
                border-left: 1.5px solid #94a3b8;
            }}
            .family-tree li:only-child::after, .family-tree li:only-child::before {{
                display: none;
            }}
            .family-tree li:only-child {{
                padding-top: 0;
            }}
            .family-tree li:first-child::before, .family-tree li:last-child::after {{
                border: 0 none;
            }}
            .family-tree li:last-child::before {{
                border-right: 1.5px solid #94a3b8;
                border-radius: 0 4px 0 0;
            }}
            .family-tree li:first-child::after {{
                border-radius: 4px 0 0 0;
            }}
            .family-tree ul ul::before {{
                content: '';
                position: absolute;
                top: 0;
                left: 50%;
                border-left: 1.5px solid #94a3b8;
                width: 0;
                height: 14px;
            }}
            .family-tree .tree-node {{
                border: 1px solid #cbd5e1;
                padding: 4px 7px;
                color: #0f172a;
                background: #f8fafc;
                font-size: 10.5px;
                font-weight: 700;
                display: inline-block;
                border-radius: 5px;
                line-height: 1.25;
            }}
            .family-tree .tree-node.king {{
                background: #eff6ff;
                border-color: #93c5fd;
                color: #1e3a8a;
            }}
        </style>
    </head>
    <body style="background-color: #f1f5f9; padding: 12px; margin: 0;">
        <div id="scale-wrapper" style="width: 100%; margin: 0 auto;">
        <div id="report-card" style="font-family: 'Segoe UI', Helvetica, Arial, sans-serif; width: 1150px; margin: 0 auto; background: #ffffff; padding: 24px; border: 1px solid #cbd5e1; border-radius: 12px; box-sizing: border-box;">

            <!-- Header Banner -->
            <div style="background: linear-gradient(135deg, #0f172a 0%, #1e3a8a 100%); color: #ffffff; padding: 18px 24px; border-radius: 10px; display: flex; justify-content: space-between; align-items: center; margin-bottom: 20px;">
                <div>
                    <div style="font-size: 11px; text-transform: uppercase; letter-spacing: 1.2px; color: #93c5fd; font-weight: 700;">Fantasy Hockey Analytics Report</div>
                    <h1 style="margin: 4px 0 0 0; font-size: 24px; font-weight: 800; letter-spacing: -0.3px;">{league_name}</h1>
                </div>
                <div style="text-align: right; background: rgba(255,255,255,0.14); padding: 8px 16px; border-radius: 6px;">
                    <span style="display: block; font-size: 11px; text-transform: uppercase; color: #cbd5e1; font-weight: 600;">Evaluation Period</span>
                    <span style="font-size: 16px; font-weight: 700; color: #ffffff;">{season_str}</span>
                    <span style="display: block; font-size: 10px; color: #93c5fd; margin-top: 3px;">Updated: {now_est}</span>
                    <div style="margin-top: 6px;">
                        <select id="week-archive-select" aria-label="Select Report Week"
                            style="background: #0f172a; color: #f8fafc; border: 1px solid #475569; border-radius: 4px; padding: 3px 8px; font-size: 11px; font-weight: 600; cursor: pointer;">
                            <option value="index.html">Loading Weeks...</option>
                        </select>
                    </div>
                </div>
            </div>

            <!-- Section 1: All-Play Standings -->
            <div style="margin-bottom: 22px;">
                <h2 style="margin: 0 0 10px 0; font-size: 16px; color: #0f172a;">📊 Cumulative All-Play Standings</h2>
                {standings_table_html}
            </div>

            <!-- Section 2: Latest Week Category Heatmap & Trajectory Chart -->
            <div style="margin-bottom: 22px;">
                <h2 style="margin: 0 0 10px 0; font-size: 16px; color: #0f172a;">🔥 Week {latest_week} Category Heatmap</h2>
                {hm_html}
            </div>

            <div style="margin-bottom: 22px; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px; padding: 12px;">
                {chart_html}
            </div>

            <!-- Section 3: 3-Column Bottom Grid -->
            <div style="display: grid; grid-template-columns: 1.15fr 0.95fr 1fr; gap: 16px; align-items: start;">
                {col_1_html}
                {col_2_html}
                {col_3_html}
            </div>

            <!-- Section 4: Roster Value Index MVPs ("Second Page") -->
            <div class="rvi-section" style="margin-top: 36px; padding-top: 22px; border-top: 2px dashed #cbd5e1; page-break-before: always; width: 100%;">
                <div style="display: flex; justify-content: space-between; align-items: baseline; margin-bottom: 12px;">
                    <h2 style="margin: 0; font-size: 16px; color: #0f172a;">💎 Week {latest_week} Roster Value Index (RVI) — Team Skater MVPs</h2>
                    <span style="font-size: 11px; color: #64748b;">Z-score sum across active counting skater categories</span>
                </div>
                {mvp_cards_html}
            </div>

        </div>
        </div>
        <script>
            (function() {{
                const CURRENT_BUILD = "__BUILD_TS__";
                const isArchivePage = /week-\\d+\\.html/i.test(window.location.pathname);

                if (!isArchivePage) {{
                    fetch('version.json?_t=' + Date.now(), {{ cache: 'no-store' }})
                        .then(function(r) {{ return r.ok ? r.json() : null; }})
                        .then(function(data) {{
                            if (data && data.v && data.v !== CURRENT_BUILD && CURRENT_BUILD.indexOf('BUILD_TS') === -1) {{
                                const url = new URL(window.location.href);
                                url.searchParams.set('v', data.v);
                                window.location.replace(url.toString());
                            }}
                        }})
                        .catch(function() {{}});
                }}

                fetch('manifest.json?_t=' + Date.now(), {{ cache: 'no-store' }})
                    .then(function(r) {{ return r.ok ? r.json() : null; }})
                    .then(function(manifest) {{
                        const sel = document.getElementById('week-archive-select');
                        if (!sel || !manifest || !manifest.weeks) return;
                        sel.innerHTML = '';
                        const currentFile = window.location.pathname.split('/').pop() || 'index.html';

                        const liveOpt = document.createElement('option');
                        liveOpt.value = 'index.html';
                        liveOpt.textContent = '🟢 Live Current (Week ' + manifest.live_week + ')';
                        if (!isArchivePage) liveOpt.selected = true;
                        sel.appendChild(liveOpt);

                        manifest.weeks.forEach(function(w) {{
                            if (w === manifest.live_week) return;
                            const opt = document.createElement('option');
                            opt.value = 'week-' + w + '.html';
                            opt.textContent = '📁 Week ' + w + ' Final Report';
                            if (currentFile.toLowerCase() === ('week-' + w + '.html')) opt.selected = true;
                            sel.appendChild(opt);
                        }});

                        sel.addEventListener('change', function() {{
                            window.location.href = this.value + '?_t=' + Date.now();
                        }});
                    }})
                    .catch(function() {{}});

                const inIframe = (window.self !== window.top);
                function fitIframeOnce() {{
                    if (!inIframe) return;
                    const card = document.getElementById('report-card');
                    if (!card) return;
                    const frameW = document.documentElement.clientWidth - 16;
                    if (frameW > 0 && frameW < 1150) {{
                        card.style.zoom = (frameW / 1150).toFixed(4);
                    }} else {{
                        card.style.zoom = '1';
                    }}
                }}
                window.addEventListener('load', fitIframeOnce);
                window.addEventListener('orientationchange', function() {{
                    setTimeout(fitIframeOnce, 300);
                }});
            }})();
        </script>
    </body>
</html>
"""

    plt.close("all")
    build_ts = str(int(datetime.now().timestamp()))
    final_html = handout_html.replace("__BUILD_TS__", build_ts)

    os.makedirs("archive", exist_ok=True)
    os.makedirs("public", exist_ok=True)

    archive_week_path = os.path.join("archive", f"week-{latest_week}.html")
    with open(archive_week_path, "w", encoding="utf-8") as f:
        f.write(final_html)

    if is_backfill:
        print(f"Backfilled historical report: {archive_week_path}")
        return current_matchup_period, completed_weeks

    return current_matchup_period, completed_weeks, final_html, latest_week, build_ts, now_est


def build_all_reports_with_backfill():
    preloaded_general = fetch_espn_data({"view": ["mTeam", "mMatchupScore", "mSettings", "mStandings"]})
    shared_activity_cache = {}
    shared_tx_cache = {}

    live_result = run_league_analysis(
        preloaded_general=preloaded_general,
        activity_cache=shared_activity_cache,
        tx_cache=shared_tx_cache,
        max_week_cutoff=None,
        is_backfill=False,
    )
    if len(live_result) != 6:
        print("Live report returned no completed weeks.")
        return

    current_matchup_period, completed_weeks, live_html, live_week, build_ts, now_est = live_result

    # Backfill all finished historical weeks (< current_matchup_period)
    historical_weeks = [w for w in sorted(completed_weeks) if w < live_week]
    for past_w in historical_weeks:
        past_archive_file = os.path.join("archive", f"week-{past_w}.html")
        if not os.path.exists(past_archive_file):
            print(f"Missing archive for Week {past_w} — generating backfill snapshot...")
            run_league_analysis(
                preloaded_general=preloaded_general,
                activity_cache=shared_activity_cache,
                tx_cache=shared_tx_cache,
                max_week_cutoff=past_w,
                is_backfill=True,
            )

    archived_week_nums = []
    for filepath in glob.glob(os.path.join("archive", "week-*.html")):
        filename = os.path.basename(filepath)
        shutil.copy2(filepath, os.path.join("public", filename))
        try:
            w_num = int(filename.replace("week-", "").replace(".html", ""))
            archived_week_nums.append(w_num)
        except ValueError:
            pass

    archived_week_nums = sorted(set(archived_week_nums), reverse=True)

    output_path = os.path.join("public", "index.html")
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(live_html)

    with open(os.path.join("public", "version.json"), "w", encoding="utf-8") as f:
        f.write(f'{{"v": "{build_ts}"}}')

    manifest_data = {"live_week": live_week, "weeks": archived_week_nums}
    with open(os.path.join("public", "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest_data, f)

    print(f"Live report ready at {output_path} (Week {live_week}). Total weeks archived: {len(archived_week_nums)} ({now_est})")


if __name__ == "__main__":
    build_all_reports_with_backfill()
