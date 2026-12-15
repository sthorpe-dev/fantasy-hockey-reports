import base64
import io
import json
import os
import urllib.parse
import warnings
from datetime import datetime
from itertools import combinations
from zoneinfo import ZoneInfo

warnings.filterwarnings("ignore", module="matplotlib")

import matplotlib
matplotlib.use("Agg")
import matplotlib.colors as colors
import matplotlib.pyplot as plt
import pandas as pd
import requests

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

TARGET_CATEGORIES = [
    "Goals",
    "Assists",
    "Points",
    "Shots",
    "Hits",
    "Blocks",
    "Defencemen Points",
    "Special Teams Points",
    "Goalie Wins",
    "Goalie Saves",
    "Goalie Save %",
]

EXACT_STAT_MAP = {
    "13": "Goals",
    "14": "Assists",
    "16": "Points",
    "29": "Shots",
    "31": "Hits",
    "32": "Blocks",
    "33": "Defencemen Points",
    "37": "Special Teams Points",
    "1": "Goalie Wins",
    "6": "Goalie Saves",
    "11": "Goalie Save %",
}

# Lineup slot IDs for Bench / IR (excluded from active skater GP)
BENCH_IR_SLOTS = {7, 8, 9, 12, 13, 16, 17}

# ==========================================
# 2. HELPER FUNCTIONS
# ==========================================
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


def is_goalie_stat(cat_name):
    """Strictly identifies goalie stats to prevent skater-stat contamination."""
    cat = cat_name.lower().strip()
    if "goalie" in cat: return True
    if "gaa" in cat: return True
    if "sv%" in cat or "save" in cat: return True
    if "shutout" in cat or cat in ["so", "sho"]: return True
    if cat in ["wins", "w"]: return True
    if "win %" in cat or "win pct" in cat or "win percentage" in cat: return True
    return False

def is_stat_lower_better(cat_name):
    """Dynamically inverts ranking logic for negative stats across any league."""
    kw = ["gaa", "goals against", "losses"]
    cat_lower = cat_name.lower()
    return any(k in cat_lower for k in kw)

def is_pct_stat(cat_name):
    """Identifies rate/percentage stats that get zeroed out if min starts aren't met."""
    cat_lower = cat_name.lower()
    return "%" in cat_lower or "pct" in cat_lower or "percentage" in cat_lower


def format_atoi(val):
    if pd.isna(val) or val == 0:
        return "00:00"
    total_sec = int(round(val)) if val > 100 else int(round(val * 60))
    mins = total_sec // 60
    secs = total_sec % 60
    return f"{mins}:{secs:02d}"


def format_stat_value(cat_title, val):
    if is_goalie_stat(cat_title):
        if "gaa" in cat_title.lower():
            return f"{val:.2f}"
        elif is_pct_stat(cat_title):
            return f"{val:.3f}"
        else:
            return f"{val:.0f}"
    elif "Ice" in cat_title or "ATOI" in cat_title or "TOI" in cat_title:
        return format_atoi(val)
    else:
        return f"{val:.0f}"


def resolve_team_name(team):
    if team.get("name") and str(team["name"]).strip():
        return str(team["name"]).strip()
    loc = str(team.get("location", "")).strip()
    nick = str(team.get("nickname", "")).strip()
    if f"{loc} {nick}".strip():
        return f"{loc} {nick}".strip()
    if team.get("abbrev") and str(team["abbrev"]).strip():
        return str(team["abbrev"]).strip()
    return f"Team {team.get('id')}"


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
    response = requests.get(url, params=query_params, headers=req_headers, cookies=cookies)
    if response.status_code != 200:
        raise RuntimeError(
            f"Failed to fetch ESPN data (Status: {response.status_code}). Check cookies."
        )
    return response.json()


def get_daily_team_activity(
    target_week, scoring_periods, team_ids, active_skater_stat_ids, player_pos_cache, fetch_player_stats=False
):
    skater_gp = {t_id: 0 for t_id in team_ids}
    goalie_starts = {t_id: 0 for t_id in team_ids}
    player_weekly_stats = {t_id: {} for t_id in team_ids}
    # Live boxscore accumulators for the active week
    live_team_totals = {
        t_id: {
            "skater_sums": {s: 0.0 for s in active_skater_stat_ids},
            "skater_toi_sec": 0.0,
            "g_wins": 0.0, "g_losses": 0.0, "g_otl": 0.0,
            "g_saves": 0.0, "g_sa": 0.0, "g_ga": 0.0, "g_toi_sec": 0.0, "g_so": 0.0
        }
        for t_id in team_ids
    }

    for sp_id in scoring_periods:
        try:
            box_data = fetch_espn_data({"view": ["mBoxscore"], "scoringPeriodId": sp_id})
            schedule = box_data.get("schedule", [])
        except:
            continue

        for matchup in schedule:
            if matchup.get("matchupPeriodId") != target_week:
                continue

            for side in ["home", "away"]:
                if side in matchup:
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

                        if played_today:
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
                                        # Total Skater TOI in seconds (ESPN raw stat ID 27 / 25 / 8)
                                        if "27" in today_s_dict:
                                            lt["skater_toi_sec"] += safe_float(today_s_dict["27"])
                                        elif "8" in today_s_dict:
                                            lt["skater_toi_sec"] += safe_float(today_s_dict["8"])

                            if fetch_player_stats and not is_goalie:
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


def build_standings_df(records_dict, teams_dict):
    df = pd.DataFrame(
        [
            {
                "Team": teams_dict[t_id],
                "Wins": rec["W"],
                "Losses": rec["L"],
                "Ties": rec["T"],
                "Win %": (rec["W"] + 0.5 * rec["T"])
                / (rec["W"] + rec["L"] + rec["T"])
                if (rec["W"] + rec["L"] + rec["T"]) > 0
                else 0.0,
            }
            for t_id, rec in records_dict.items()
        ]
    )

    df["Rank"] = (
        df[["Win %", "Wins"]]
        .apply(tuple, axis=1)
        .rank(method="min", ascending=False)
        .astype(int)
    )
    df = df.sort_values(by=["Rank", "Team"]).reset_index(drop=True)
    return df[["Rank", "Team", "Wins", "Losses", "Ties", "Win %"]]


def style_custom_heatmap(df):
    styles = pd.DataFrame("", index=df.index, columns=df.columns)
    cmap_normal = matplotlib.colormaps.get_cmap("YlGn")
    cmap_reversed = matplotlib.colormaps.get_cmap("YlGn_r")

    for col in df.columns:
        s = df[col]
        is_lower_better = is_stat_lower_better(col)
        cmap = cmap_reversed if is_lower_better else cmap_normal

        if is_goalie_stat(col) and is_pct_stat(col):
            valid = s[s != 0.0]
            mn = valid.min() if len(valid) > 0 else 0.0
            mx = valid.max() if len(valid) > 0 else 1.0
        else:
            mn, mx = s.min(), s.max()

        rng = (mx - mn) if mx != mn else 1.0

        for idx, val in s.items():
            if is_goalie_stat(col) and is_pct_stat(col) and val == 0.0:
                styles.loc[idx, col] = (
                    "background-color: #f1f5f9; color: #64748b; text-align: center; font-weight: 600;"
                )
            else:
                norm_val = (val - mn) / rng if rng != 0 else 0.5
                norm_val = max(0.0, min(1.0, norm_val))
                col_val = 0.12 + norm_val * 0.48
                rgba = cmap(col_val)
                hex_col = colors.to_hex(rgba)
                styles.loc[idx, col] = (
                    f"background-color: {hex_col}; color: #0f172a; text-align: center; font-weight: 600;"
                )

    return styles


# ==========================================
# 3. MAIN ANALYSIS ENGINE
# ==========================================
def run_league_analysis():
    general_data = fetch_espn_data({"view": ["mMatchupScore", "mScoreboard", "mSettings", "mTeam"]})

    league_name = general_data.get("settings", {}).get("name", "Fantasy Hockey League")
    teams = {team["id"]: resolve_team_name(team) for team in general_data["teams"]}

    active_stat_ids = list(EXACT_STAT_MAP.keys())
    cat_names = EXACT_STAT_MAP

    active_goalie_stat_ids = [s for s, name in cat_names.items() if is_goalie_stat(name)]
    active_skater_stat_ids = [s for s in active_stat_ids if s not in active_goalie_stat_ids]

    player_pos_cache = {}
    schedule = general_data.get("schedule", [])
    for matchup in schedule:
        for side in ["home", "away"]:
            if side in matchup:
                for entry in matchup[side].get("rosterForMatchupPeriod", {}).get("entries", []):
                    p = entry.get("playerPoolEntry", {}).get("player", {})
                    if p.get("id"):
                        player_pos_cache[p["id"]] = (p.get("defaultPositionId") == 5)
    for team in general_data.get("teams", []):
        for entry in team.get("roster", {}).get("entries", []):
            p = entry.get("playerPoolEntry", {}).get("player", {})
            if p.get("id"):
                player_pos_cache[p["id"]] = (p.get("defaultPositionId") == 5)

    sp_to_week = {}
    for w in range(1, 30):
        if w == 1:
            sps = list(range(1, 7))
        else:
            start_sp = 7 + (w - 2) * 7
            sps = list(range(start_sp, start_sp + 7))
        for sp in sps:
            sp_to_week[sp] = w

    current_matchup_period = general_data.get("status", {}).get("currentMatchupPeriod", 1)

    weekly_stats = {}
    for matchup in schedule:
        period = matchup["matchupPeriodId"]
        if period in EXCLUDE_WEEKS:
            continue
        if INCLUDE_IN_PROGRESS_WEEK and period > current_matchup_period:
            continue
        if not INCLUDE_IN_PROGRESS_WEEK and period >= current_matchup_period:
            continue
        if period not in weekly_stats:
            weekly_stats[period] = {}

        for side in ["home", "away"]:
            if side in matchup and "cumulativeScore" in matchup[side]:
                team_id = matchup[side]["teamId"]
                score_by_stat = (matchup[side]["cumulativeScore"] or {}).get("scoreByStat", {}) or {}
                team_scores = {
                    str(stat_id): safe_float(stat_info.get("score", 0))
                    for stat_id, stat_info in score_by_stat.items()
                    if str(stat_id) in active_stat_ids and isinstance(stat_info, dict)
                }
                if team_scores:
                    weekly_stats[period][team_id] = team_scores

    total_teams = len(teams)
    completed_weeks = sorted([
        p for p, t_data in weekly_stats.items()
        if len(t_data) == total_teams
        and all(len(s) > 0 for s in t_data.values())
        and any(safe_float(val) > 0 for s in t_data.values() for val in s.values())
    ])

    if not completed_weeks:
        print(f"⚠️ No completed weeks found to evaluate.")
        return

    overall_latest_week = max(completed_weeks)
    latest_scoring_periods = list(range(1, 7)) if overall_latest_week == 1 else list(range(7 + (overall_latest_week - 2) * 7, 7 + (overall_latest_week - 2) * 7 + 7))

    # -------------------------------------------------------------
    # STAGE 1: DAILY ACTIVITY ENGINE (collects player stats for every week so historical RVI works with 0 extra API calls)
    # -------------------------------------------------------------
    weekly_skater_games = {}
    weekly_goalie_starts = {}
    weekly_player_stats = {}

    for week in completed_weeks:
        w = int(week)
        sps = list(range(1, 7)) if w == 1 else list(range(7 + (w - 2) * 7, 7 + (w - 2) * 7 + 7))

        is_latest = (week == overall_latest_week)
        skaters, goalies, p_stats, live_totals = get_daily_team_activity(
            week, sps, teams.keys(), active_skater_stat_ids, player_pos_cache, fetch_player_stats=True
        )

        # Only apply live boxscore override to the active latest week (past weeks use settled cumulativeScore)
        if is_latest:
            for t_id, lt in live_totals.items():
                if t_id not in weekly_stats[week]:
                    weekly_stats[week][t_id] = {}
                for s_id, live_val in lt["skater_sums"].items():
                    if s_id != "8" and live_val > weekly_stats[week][t_id].get(s_id, 0):
                        weekly_stats[week][t_id][s_id] = live_val
                if "8" in active_stat_ids and skaters.get(t_id, 0) > 0 and lt["skater_toi_sec"] > 0:
                    weekly_stats[week][t_id]["8"] = lt["skater_toi_sec"] / skaters[t_id]
                if lt["g_saves"] > 0 or lt["g_sa"] > 0 or lt["g_toi_sec"] > 0:
                    if "1" in active_stat_ids:
                        weekly_stats[week][t_id]["1"] = max(lt["g_wins"], weekly_stats[week][t_id].get("1", 0))
                    if "6" in active_stat_ids:
                        weekly_stats[week][t_id]["6"] = max(lt["g_saves"], weekly_stats[week][t_id].get("6", 0))
                    if "7" in active_stat_ids:
                        weekly_stats[week][t_id]["7"] = max(lt["g_so"], weekly_stats[week][t_id].get("7", 0))
                    if "11" in active_stat_ids and (lt["g_saves"] + lt["g_ga"]) > 0:
                        sa = lt["g_sa"] if lt["g_sa"] >= lt["g_saves"] else (lt["g_saves"] + lt["g_ga"])
                        weekly_stats[week][t_id]["11"] = lt["g_saves"] / sa
                    if "10" in active_stat_ids and lt["g_toi_sec"] > 0:
                        weekly_stats[week][t_id]["10"] = (lt["g_ga"] * 3600.0) / lt["g_toi_sec"]
                    if "12" in active_stat_ids and goalies.get(t_id, 0) > 0:
                        weekly_stats[week][t_id]["12"] = lt["g_wins"] / goalies[t_id]

        weekly_skater_games[week] = skaters
        weekly_goalie_starts[week] = goalies
        weekly_player_stats[week] = p_stats

    # -------------------------------------------------------------
    # STAGE 2: TRANSACTION ENGINE
    # -------------------------------------------------------------
    all_raw_transactions = {}
    all_query_sps = list(range(1, max(latest_scoring_periods) + 3))

    for sp in all_query_sps:
        try:
            res_tx = fetch_espn_data({"view": ["mTransactions2"], "scoringPeriodId": sp})
            for tx in res_tx.get("transactions", []):
                if tx.get("id"):
                    all_raw_transactions[tx["id"]] = tx
        except:
            pass

    sorted_txs = sorted(list(all_raw_transactions.values()), key=lambda x: x.get("proposedDate", 0))
    weekly_adds = {w: {t_id: {"S": 0, "G": 0} for t_id in teams.keys()} for w in range(1, 30)}

    for tx in sorted_txs:
        if tx.get("status") == "EXECUTED" and tx.get("type") in ["FREEAGENT", "WAIVER"]:
            exec_sp = tx.get("executionPeriodId") or tx.get("scoringPeriodId")
            target_week = sp_to_week.get(exec_sp)

            if target_week and target_week in weekly_adds:
                for item in tx.get("items", []):
                    if item.get("type") == "ADD":
                        t_id = item.get("toTeamId")
                        p_id = item.get("playerId")

                        if t_id in weekly_adds[target_week]:
                            current_total = weekly_adds[target_week][t_id]["S"] + weekly_adds[target_week][t_id]["G"]
                            if current_total < 7:
                                is_goalie = player_pos_cache.get(p_id, False)
                                if is_goalie:
                                    weekly_adds[target_week][t_id]["G"] += 1
                                else:
                                    weekly_adds[target_week][t_id]["S"] += 1

    now_est = datetime.now(ZoneInfo("America/Toronto")).strftime("%b %d, %Y • %I:%M %p %Z")
    build_ts = str(int(datetime.now().timestamp()))

    # -------------------------------------------------------------
    # REPORT RENDERER (renders any week using your exact formatting)
    # -------------------------------------------------------------
    def render_report_for_week(target_week):
        eval_weeks = [w for w in completed_weeks if w <= target_week]
        latest_week = target_week
        lw_player_stats = weekly_player_stats[latest_week]

        # MVP RVI Calculation
        team_mvps = {}
        for t_id, roster in lw_player_stats.items():
            team_maxes = {}
            for s_id in active_skater_stat_ids:
                max_val = 0.0
                for p_stats in roster.values():
                    gp = p_stats.get("GP", 0)
                    if gp > 0:
                        val_per_gp = p_stats.get(s_id, 0.0) / gp
                        if val_per_gp > max_val:
                            max_val = val_per_gp
                team_maxes[s_id] = max_val

            player_rvis = []
            for p_name, p_stats in roster.items():
                gp = p_stats.get("GP", 0)
                if gp == 0:
                    continue

                cat_scores = []
                for s_id in active_skater_stat_ids:
                    mx = team_maxes[s_id]
                    val_per_gp = p_stats.get(s_id, 0.0) / gp
                    if mx > 0:
                        cat_scores.append((val_per_gp / mx) * 100)
                    else:
                        cat_scores.append(0)

                rvi = sum(cat_scores) / len(active_skater_stat_ids) if active_skater_stat_ids else 0
                if rvi > 0:
                    player_rvis.append({"name": p_name, "rvi": rvi, "gp": gp})

            player_rvis.sort(key=lambda x: x["rvi"], reverse=True)
            team_mvps[t_id] = player_rvis

        season_podium_records = {cat: [] for cat in TARGET_CATEGORIES}
        season_cumulative_records = {t_id: {"W": 0, "L": 0, "T": 0} for t_id in teams.keys()}
        cumulative_snapshots = {}
        latest_week_records = {t_id: {"W": 0, "L": 0, "T": 0} for t_id in teams.keys()}

        for week in eval_weeks:
            week_data = weekly_stats[week]
            week_gs = weekly_goalie_starts[week]
            team_ids = list(week_data.keys())

            for t_id in team_ids:
                for s_id in active_stat_ids:
                    cat_title = cat_names[s_id]
                    if cat_title not in TARGET_CATEGORIES:
                        continue

                    val = week_data[t_id].get(s_id, 0)

                    # ONLY ZERO OUT % STATS
                    if week_gs.get(t_id, 0) < MIN_GOALIE_STARTS and is_goalie_stat(cat_title) and is_pct_stat(cat_title):
                        val = 0.0

                    season_podium_records[cat_title].append({
                        "team": teams[t_id],
                        "value": val,
                        "week": week
                    })

            for t1, t2 in combinations(team_ids, 2):
                t1_cats, t2_cats = 0, 0
                t1_gs = week_gs.get(t1, 0)
                t2_gs = week_gs.get(t2, 0)

                for s_id in active_stat_ids:
                    cat_title = cat_names[s_id]

                    val1 = week_data[t1].get(s_id, 0)
                    val2 = week_data[t2].get(s_id, 0)
                    is_lower_better = is_stat_lower_better(cat_title)

                    if is_goalie_stat(cat_title) and is_pct_stat(cat_title):
                        if t1_gs < MIN_GOALIE_STARTS: val1 = 0.0
                        if t2_gs < MIN_GOALIE_STARTS: val2 = 0.0

                    if val1 == val2:
                        continue
                    elif val1 < val2 if is_lower_better else val1 > val2:
                        t1_cats += 1
                    else:
                        t2_cats += 1

                if t1_cats > t2_cats:
                    season_cumulative_records[t1]["W"] += 1
                    season_cumulative_records[t2]["L"] += 1
                elif t2_cats > t1_cats:
                    season_cumulative_records[t2]["W"] += 1
                    season_cumulative_records[t1]["L"] += 1
                else:
                    season_cumulative_records[t1]["T"] += 1
                    season_cumulative_records[t2]["T"] += 1

                if week == latest_week:
                    if t1_cats > t2_cats:
                        latest_week_records[t1]["W"] += 1
                        latest_week_records[t2]["L"] += 1
                    elif t2_cats > t1_cats:
                        latest_week_records[t2]["W"] += 1
                        latest_week_records[t1]["L"] += 1
                    else:
                        latest_week_records[t1]["T"] += 1
                        latest_week_records[t2]["T"] += 1

            cumulative_snapshots[week] = {
                t_id: dict(rec) for t_id, rec in season_cumulative_records.items()
            }

        weekly_df = build_standings_df(latest_week_records, teams)
        season_df = build_standings_df(cumulative_snapshots[latest_week], teams)

        if len(eval_weeks) > 1:
            prev_week = eval_weeks[-2]
            prev_season_df = build_standings_df(
                cumulative_snapshots[prev_week], teams
            )
            prev_ranks = dict(zip(prev_season_df["Team"], prev_season_df["Rank"]))

            def apply_rank_trend(row):
                team = row["Team"]
                curr_rank = row["Rank"]
                if team in prev_ranks:
                    p_rank = prev_ranks[team]
                    if curr_rank < p_rank:
                        return f'{curr_rank} <span style="color: #22c55e; font-weight: bold; font-size: 11px; margin-left: 2px;">▲</span>'
                    elif curr_rank > p_rank:
                        return f'{curr_rank} <span style="color: #ef4444; font-weight: bold; font-size: 11px; margin-left: 2px;">▼</span>'
                    else:
                        return f'{curr_rank} <span style="color: #94a3b8; font-weight: bold; font-size: 11px; margin-left: 2px;">━</span>'
                return str(curr_rank)

            season_df["Rank"] = season_df.apply(apply_rank_trend, axis=1)
        else:
            season_df["Rank"] = season_df["Rank"].astype(str)

        weekly_df["Rank"] = weekly_df["Rank"].astype(str)

        lw_stats = weekly_stats[latest_week]
        lw_gs = weekly_goalie_starts[latest_week]
        lw_sk = weekly_skater_games[latest_week]

        goals_id = next((k for k, v in EXACT_STAT_MAP.items() if "Goals" in v), None)
        assists_id = next((k for k, v in EXACT_STAT_MAP.items() if "Assists" in v), None)
        hits_id = next((k for k, v in EXACT_STAT_MAP.items() if "Hits" in v), None)
        blocks_id = next((k for k, v in EXACT_STAT_MAP.items() if "Blocks" in v), None)

        def safe_get(t_id, stat_id, default=0.0):
            return lw_stats[t_id].get(stat_id, default) if stat_id else default

        top_offence_id = max(
            lw_stats,
            key=lambda x: (safe_get(x, goals_id) + safe_get(x, assists_id)),
        )
        top_offence_team = teams[top_offence_id]
        top_offence_val = int(round(safe_get(top_offence_id, goals_id) + safe_get(top_offence_id, assists_id)))

        top_banger_id = max(
            lw_stats,
            key=lambda x: (safe_get(x, hits_id) + safe_get(x, blocks_id)),
        )
        top_banger_team = teams[top_banger_id]
        top_banger_val = int(round(safe_get(top_banger_id, hits_id) + safe_get(top_banger_id, blocks_id)))

        valid_skater_teams = [t for t in lw_stats if lw_sk.get(t, 0) > 0]
        if valid_skater_teams:
            top_efficiency_id = max(
                valid_skater_teams,
                key=lambda x: ((safe_get(x, goals_id) + safe_get(x, assists_id)) / lw_sk[x]),
            )
            top_efficiency_team = teams[top_efficiency_id]
            top_efficiency_eff = ((safe_get(top_efficiency_id, goals_id) + safe_get(top_efficiency_id, assists_id)) / lw_sk[top_efficiency_id])
            top_efficiency_val = f"{top_efficiency_eff:.2f} G+A/GP"

            bottom_efficiency_id = min(
                valid_skater_teams,
                key=lambda x: ((safe_get(x, goals_id) + safe_get(x, assists_id)) / lw_sk[x]),
            )
            bottom_efficiency_team = teams[bottom_efficiency_id]
            bottom_efficiency_eff = ((safe_get(bottom_efficiency_id, goals_id) + safe_get(bottom_efficiency_id, assists_id)) / lw_sk[bottom_efficiency_id])
            bottom_efficiency_val = f"{bottom_efficiency_eff:.2f} G+A/GP"
        else:
            top_efficiency_team = "N/A"
            top_efficiency_val = "N/A"
            bottom_efficiency_team = "N/A"
            bottom_efficiency_val = "N/A"

        # Brick Wall Award
        gpr_stat_ids = [s for s in active_goalie_stat_ids if cat_names[s] in TARGET_CATEGORIES]
        valid_goalie_teams = [t for t in teams.keys() if lw_gs.get(t, 0) >= MIN_GOALIE_STARTS]

        if valid_goalie_teams and gpr_stat_ids:
            avg_ranks = pd.Series(0.0, index=valid_goalie_teams)
            active_goalie_cats = 0

            for g_id in gpr_stat_ids:
                is_lower_better = is_stat_lower_better(cat_names[g_id])
                cat_ranks = pd.Series({t: lw_stats[t].get(g_id, 99.99 if is_lower_better else 0.0) for t in valid_goalie_teams}).rank(ascending=is_lower_better)
                avg_ranks += cat_ranks
                active_goalie_cats += 1

            if active_goalie_cats > 0:
                avg_ranks = avg_ranks / active_goalie_cats
                top_goalie_id = avg_ranks.idxmin()
                top_goalie_team = teams[top_goalie_id]
                top_goalie_val = f"{avg_ranks[top_goalie_id]:.1f} GPR"
            else:
                top_goalie_team = "N/A"
                top_goalie_val = "Missing Stat Maps"
        else:
            top_goalie_team = "N/A"
            top_goalie_val = "No qualifying team"

        top_workhorse_id = max(lw_sk, key=lambda x: lw_sk[x])
        top_workhorse_team = teams[top_workhorse_id]
        top_workhorse_val = f"{lw_sk[top_workhorse_id]} Active Games"

        def goalie_spam_score(t_id):
            starts = lw_gs.get(t_id, 0)
            adds = weekly_adds.get(latest_week, {}).get(t_id, {}).get("G", 0)
            return starts + adds

        top_goalie_spam_id = max(teams.keys(), key=goalie_spam_score)
        top_goalie_spam_team = teams[top_goalie_spam_id]
        top_goalie_spam_val = f"{goalie_spam_score(top_goalie_spam_id)} GS+Adds"

        # -------------------------------------------------------------
        # GENERATE LEAGUE AVERAGES LINE GRAPH
        # -------------------------------------------------------------
        league_averages = []
        for week in eval_weeks:
            week_avg = {"Week": int(week)}
            for s_id in active_stat_ids:
                cat_name = cat_names[s_id]

                # Exclude Save % from main plot to feature in HTML bubble
                if "save %" in cat_name.lower() or "sv%" in cat_name.lower() or "save pct" in cat_name.lower():
                    continue

                vals = []
                for t_id in teams.keys():
                    val = weekly_stats[week][t_id].get(s_id, 0)
                    if is_goalie_stat(cat_name) and is_pct_stat(cat_name):
                        if weekly_goalie_starts[week].get(t_id, 0) >= MIN_GOALIE_STARTS:
                            vals.append(val)
                    else:
                        vals.append(val)

                week_avg[cat_name] = sum(vals) / len(vals) if vals else 0
            league_averages.append(week_avg)

        df_avg = pd.DataFrame(league_averages).set_index("Week")

        fig, ax1 = plt.subplots(figsize=(11, 5), facecolor='#ffffff')

        high_cols = [c for c in df_avg.columns if df_avg[c].max() > 50]
        low_cols = [c for c in df_avg.columns if df_avg[c].max() <= 50]

        ax2 = ax1.twinx() if high_cols and low_cols else None

        cmap = plt.get_cmap('tab20')
        colors_list = [cmap(i) for i in range(20)]

        lines = []
        labels = []
        col_idx = 0

        for col in df_avg.columns:
            c = colors_list[col_idx % 20]
            if col in high_cols:
                plot_ax = ax2 if ax2 else ax1
                l, = plot_ax.plot(df_avg.index, df_avg[col], marker='s', linestyle='--', color=c, linewidth=2, markersize=5)
            else:
                l, = ax1.plot(df_avg.index, df_avg[col], marker='s', linestyle='-', color=c, linewidth=2, markersize=5)

            lines.append(l)
            labels.append(col)

            # Add dynamic data annotations specifically for Goalie Wins
            if "win" in col.lower() and is_goalie_stat(col) and not is_pct_stat(col):
                for x, y in zip(df_avg.index, df_avg[col]):
                    if pd.notna(y):
                        ax1.annotate(f"{y:.1f}", xy=(x, y), xytext=(0, 6),
                                     textcoords='offset points', ha='center', va='bottom',
                                     fontsize=8, fontweight='bold', color=c)
            col_idx += 1

        ax1.set_xlabel('Matchup Week', fontweight='bold', color='#0f172a')
        ax1.set_ylabel('Standard Categories', fontweight='bold', color='#0f172a')
        if ax2:
            ax2.set_ylabel('High-Volume Categories (>50)', fontweight='bold', color='#0f172a')

        ax1.set_xticks(df_avg.index)
        ax1.grid(True, linestyle=':', alpha=0.6)
        ax1.spines['top'].set_visible(False)
        if ax2:
            ax2.spines['top'].set_visible(False)

        ax1.legend(lines, labels, loc='lower left', bbox_to_anchor=(1.12, 0.0), borderaxespad=0., fontsize=9, frameon=False)

        plt.tight_layout()
        buf = io.BytesIO()
        fig.savefig(buf, format='webp', bbox_inches='tight', dpi=100)
        buf.seek(0)
        chart_base64 = base64.b64encode(buf.read()).decode('utf-8')
        plt.close(fig)

        # Calculate Goalie Voodoo Bubble
        all_sv_pcts = []
        sv_pct_id = next((k for k, v in EXACT_STAT_MAP.items() if "save %" in v.lower() or "sv%" in v.lower() or "save pct" in v.lower()), None)
        if sv_pct_id:
            for w in eval_weeks:
                for t in teams.keys():
                    if weekly_goalie_starts[w].get(t, 0) >= MIN_GOALIE_STARTS:
                        v = weekly_stats[w][t].get(sv_pct_id, 0)
                        if v > 0:
                            all_sv_pcts.append(v)
        voodoo_val = sum(all_sv_pcts)/len(all_sv_pcts) if all_sv_pcts else 0.0

        chart_html = f'''
        <div style="display: inline-block; position: relative; width: 100%; text-align: left;">
            <img src="data:image/webp;base64,{chart_base64}" decoding="async" style="max-width: 100%; height: auto; border-radius: 8px;">
            <div style="position: absolute; top: 15px; right: 15px; background: #8b5cf6; color: #ffffff; padding: 8px 12px; border-radius: 8px; text-align: center; box-shadow: 0 2px 4px rgba(0,0,0,0.15);">
                <span style="font-weight: 700; font-size: 11px;">🧙‍♂️ Average Goalie Voodoo</span><br>
                <span style="font-weight: 500; font-size: 9px;">(Save %)</span><br>
                <span style="font-weight: 700; font-size: 13px;">{voodoo_val:.3f}</span>
            </div>
        </div>
        '''

        # -------------------------------------------------------------
        # BUILD COLUMN 3 CONTENT (Podiums -> Medal Bubble -> Family Tree)
        # -------------------------------------------------------------
        medal_tally = {t_id: {"gold": 0, "silver": 0, "bronze": 0, "total": 0, "team": teams[t_id]} for t_id in teams.keys()}
        podium_inner_html = ""

        for cat in TARGET_CATEGORIES:
            is_lower_better = is_stat_lower_better(cat)

            sorted_records = sorted(
                season_podium_records[cat],
                key=lambda x: x["value"],
                reverse=not is_lower_better
            )

            valid_records = [r for r in sorted_records if (not is_lower_better and r["value"] > 0) or (is_lower_better and r["value"] < 90)]

            medaled_records = []
            for i, rec in enumerate(valid_records):
                if i == 0:
                    rec['rank'] = 1
                else:
                    if rec['value'] == valid_records[i-1]['value']:
                        rec['rank'] = valid_records[i-1]['rank']
                    else:
                        rec['rank'] = i + 1

                if rec['rank'] <= 3:
                    medaled_records.append(rec)
                else:
                    break

            if medaled_records:
                podium_inner_html += f"""
                <div style="padding-bottom: 6px; border-bottom: 1px solid #e2e8f0; margin-bottom: 8px;">
                    <span style="font-size: 10px; text-transform: uppercase; font-weight: 700; color: #475569; display: block; margin-bottom: 4px;">🏆 {cat}</span>
                    <div style="font-size: 11px; color: #0f172a; display: flex; flex-direction: column; gap: 3px;">
                """
                for rec in medaled_records:
                    rank = rec['rank']
                    medal = ["🥇", "🥈", "🥉"][rank - 1]

                    t_id = [k for k, v in teams.items() if v == rec["team"]][0]
                    if rank == 1:
                        medal_tally[t_id]["gold"] += 1
                    elif rank == 2:
                        medal_tally[t_id]["silver"] += 1
                    elif rank == 3:
                        medal_tally[t_id]["bronze"] += 1
                    medal_tally[t_id]["total"] += 1

                    val_str = format_stat_value(cat, rec["value"])
                    podium_inner_html += f"""
                        <div style="display: flex; justify-content: space-between; align-items: center;">
                            <span style="font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 70%;">{medal} {rec['team']} <span style="color:#94a3b8; font-size:10px; font-weight:400; margin-left: 2px;">(Wk {rec['week']})</span></span>
                            <span style="font-weight: 700; background: #e2e8f0; padding: 1px 6px; border-radius: 4px;">{val_str}</span>
                        </div>
                    """
                podium_inner_html += "</div></div>"

        sorted_medals = sorted(
            medal_tally.values(),
            key=lambda x: (x["total"], x["gold"], x["silver"], x["bronze"]),
            reverse=True
        )

        valid_medals = [m for m in sorted_medals if m["total"] > 0]
        top_medaled_teams = []

        for i, m in enumerate(valid_medals):
            score = (m["total"], m["gold"], m["silver"], m["bronze"])
            if i == 0:
                m['rank'] = 1
            else:
                prev_score = (valid_medals[i-1]["total"], valid_medals[i-1]["gold"], valid_medals[i-1]["silver"], valid_medals[i-1]["bronze"])
                if score == prev_score:
                    m['rank'] = valid_medals[i-1]['rank']
                else:
                    m['rank'] = i + 1

            if m['rank'] <= 3:
                top_medaled_teams.append(m)
            else:
                break

        medal_bubble_html = ""
        if top_medaled_teams:
            medal_bubble_html = f"""
            <div style="background: #ffffff; border: 1px solid #cbd5e1; border-radius: 6px; padding: 8px; box-shadow: 0 1px 2px rgba(0,0,0,0.05); margin-top: 0; flex-shrink: 0;">
                <span style="font-size: 10px; text-transform: uppercase; font-weight: 800; color: #0f172a; display: block; margin-bottom: 6px; text-align: center;">👑 Overall Podium Leaders</span>
                <div style="display: flex; justify-content: space-around; font-size: 10px; color: #475569; flex-wrap: wrap; gap: 4px;">
            """
            for m in top_medaled_teams:
                rank_medal = ["🥇", "🥈", "🥉"][m['rank'] - 1]
                medal_bubble_html += f"""
                    <div style="text-align: center; padding: 2px;">
                        <span style="font-weight: 700; color: #0f172a; display: block; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 80px;">{rank_medal} {m['team']}</span>
                        <span><b style="color: #3b82f6;">{m['total']}</b> ({m['gold']}G {m['silver']}S {m['bronze']}B)</span>
                    </div>
                """
            medal_bubble_html += "</div></div>"

        sweeps = []
        for matchup in schedule:
            period = matchup.get("matchupPeriodId")
            if period > latest_week or period in EXCLUDE_WEEKS:
                continue

            home = matchup.get("home", {})
            away = matchup.get("away", {})

            if "cumulativeScore" in home and "cumulativeScore" in away:
                home_w = home["cumulativeScore"].get("wins", 0)
                home_l = home["cumulativeScore"].get("losses", 0)
                home_t = home["cumulativeScore"].get("ties", 0)

                away_w = away["cumulativeScore"].get("wins", 0)
                away_l = away["cumulativeScore"].get("losses", 0)
                away_t = away["cumulativeScore"].get("ties", 0)

                if home_l == 0 and home_t == 0 and home_w >= 10:
                    sweeps.append((home.get("teamId"), away.get("teamId"), period))
                elif away_l == 0 and away_t == 0 and away_w >= 10:
                    sweeps.append((away.get("teamId"), home.get("teamId"), period))

        daddies = {}
        all_sons = set()
        for dad, son, wk in sweeps:
            if dad not in daddies:
                daddies[dad] = []
            daddies[dad].append({"son": son, "week": wk})
            all_sons.add(son)

        def render_css_tree(daddy_id, depth=0, seen=None):
            if seen is None: seen = set()
            if daddy_id in seen: return ""
            seen.add(daddy_id)

            team_name = teams.get(daddy_id, f"Team {daddy_id}")
            node_class = "tree-node tree-root" if depth == 0 else "tree-node"
            icon = "👑" if depth == 0 else "🍼"

            html = f"<li><div class='{node_class}'>{icon} {team_name}</div>"

            sons = daddies.get(daddy_id, [])
            if sons:
                html += "<ul>"
                for s in sons:
                    html += render_css_tree(s["son"], depth + 1, seen)
                html += "</ul>"
            html += "</li>"
            return html

        tree_inner_html = ""
        if not sweeps:
            tree_inner_html = """
            <div style="display: flex; align-items: center; justify-content: center; height: 100%; color: #94a3b8; font-size: 11px; font-weight: 600; text-align: center; padding: 10px; position: relative; z-index: 2;">
                No 11-0-0 sweeps yet.<br>Everyone still has their dignity.
            </div>
            """
        else:
            roots = [dad for dad in daddies.keys() if dad not in all_sons]
            if not roots and daddies:
                roots = [list(daddies.keys())[0]]

            tree_inner_html += '<ul style="margin: 0; padding: 0;">'
            for root_id in roots:
                tree_inner_html += render_css_tree(root_id, 0)
            tree_inner_html += '</ul>'

        col_3_html = f"""
        <div style="display: flex; flex-direction: column; flex-grow: 1; gap: 8px;">

            <div style="background: #f8fafc; border: 1px solid #cbd5e1; border-radius: 8px; padding: 8px 12px; display: flex; flex-direction: column; box-shadow: 0 1px 3px rgba(0,0,0,0.05);">
                <div style="overflow-y: auto; max-height: 250px; padding-right: 4px; -webkit-overflow-scrolling: touch; overscroll-behavior: contain;">
                    {podium_inner_html}
                </div>
            </div>

            {medal_bubble_html}

            <div class="family-tree" style="background: #f8fafc; border: 1px solid #cbd5e1; border-radius: 8px; padding: 10px 12px; display: flex; flex-direction: column; flex-grow: 1; position: relative; box-shadow: 0 1px 3px rgba(0,0,0,0.05);">
                <div style="position: absolute; font-size: 70px; opacity: 0.04; top: 50%; left: 50%; transform: translate(-50%, -50%); z-index: 0; pointer-events: none;">🌳</div>
                <h3 style="font-size: 10px; text-transform: uppercase; color: #0f172a; margin: 0 0 6px 0; padding-bottom: 4px; border-bottom: 1px solid #e2e8f0; position: relative; z-index: 2; text-align: center;">🌳 11-0-0 Family Tree</h3>
                <div style="overflow: auto; flex-grow: 1; max-height: 180px; display: flex; justify-content: center; align-items: flex-start; position: relative; z-index: 2; padding-top: 8px;">
                    {tree_inner_html}
                </div>
            </div>

        </div>
        """

        # -------------------------------------------------------------
        # 5. HEATMAP DATA
        # -------------------------------------------------------------
        heatmap_data = []
        for t_id in teams.keys():
            row = {"Team": teams[t_id]}

            for s_id in active_stat_ids:
                cat_title = cat_names[s_id]
                val = lw_stats[t_id].get(s_id, 0)

                if lw_gs.get(t_id, 0) < MIN_GOALIE_STARTS and is_goalie_stat(cat_title) and is_pct_stat(cat_title):
                    val = 0.0

                row[cat_title] = val

            heatmap_data.append(row)

        cat_df = pd.DataFrame(heatmap_data).set_index("Team")
        cat_df = cat_df[[col for col in TARGET_CATEGORIES if col in cat_df.columns]]

        # -------------------------------------------------------------
        # 6. ACTIVITY AUDIT DATA
        # -------------------------------------------------------------
        activity_audit_data = []
        for t_id in teams.keys():
            row = {"Team": teams[t_id]}

            skaters = lw_sk.get(t_id, 0)
            starts = lw_gs.get(t_id, 0)

            adds = weekly_adds.get(latest_week, {}).get(t_id, {"S": 0, "G": 0})
            s_adds = adds["S"]
            g_adds = adds["G"]

            row[f"W{latest_week} Skater Games"] = f'{skaters} <span style="font-size:10px; color:#94a3b8; font-weight:500; margin-left: 3px;">(+{s_adds} Adds)</span>'

            gs_label = f'{starts} <span style="font-size:10px; color:#94a3b8; font-weight:500; margin-left: 3px;">(+{g_adds} Adds)</span>'
            if starts < MIN_GOALIE_STARTS:
                gs_label += ' <span style="color:#ef4444;">⚠️</span>'
            row[f"W{latest_week} Goalie Starts"] = gs_label

            activity_audit_data.append(row)

        activity_df = pd.DataFrame(activity_audit_data).set_index("Team")

        format_rules = {}
        for col in cat_df.columns:
            is_lower_better = is_stat_lower_better(col)

            if is_goalie_stat(col):
                if is_pct_stat(col):
                    format_rules[col] = lambda x: "0.000 ⚠️" if x == 0 else f"{x:.3f}"
                elif is_lower_better:
                    format_rules[col] = lambda x: f"{x:.2f}"
                else:
                    format_rules[col] = lambda x: f"{x:.0f}"
            elif "Ice" in col or "ATOI" in col or "TOI" in col:
                format_rules[col] = format_atoi
            else:
                format_rules[col] = "{:.0f}"

        standings_style_props = [
            {"selector": "table", "props": [("border-collapse", "collapse"), ("width", "100%")]},
            {"selector": "th", "props": [("background-color", "#0f172a"), ("color", "#ffffff"), ("font-weight", "700"), ("padding", "8px 10px"), ("font-size", "12px"), ("text-align", "center"), ("border", "1px solid #0f172a")]},
            {"selector": "td", "props": [("padding", "8px 10px"), ("border", "1px solid #cbd5e1"), ("color", "#0f172a"), ("font-weight", "600"), ("font-size", "12px"), ("text-align", "center")]},
            {"selector": "td:nth-child(2)", "props": [("text-align", "left")]},
            {"selector": "tr:nth-child(even)", "props": [("background-color", "#f8fafc")]},
            {"selector": "tr:nth-child(odd)", "props": [("background-color", "#ffffff")]},
        ]

        table_style_props = [
            {"selector": "table", "props": [("border-collapse", "collapse"), ("width", "100%")]},
            {"selector": "th", "props": [("background-color", "#0f172a"), ("color", "#ffffff"), ("font-weight", "700"), ("padding", "8px 10px"), ("font-size", "12px"), ("text-align", "center"), ("border", "1px solid #0f172a")]},
            {"selector": "th.row_heading", "props": [("background-color", "#ffffff"), ("color", "#0f172a"), ("font-weight", "600"), ("padding", "8px 10px"), ("font-size", "12px"), ("text-align", "left"), ("border", "1px solid #cbd5e1")]},
            {"selector": "td", "props": [("padding", "8px 10px"), ("border", "1px solid #cbd5e1"), ("color", "#0f172a"), ("font-weight", "600"), ("font-size", "12px"), ("text-align", "center")]},
            {"selector": "tr:nth-child(even)", "props": [("background-color", "#f8fafc")]},
            {"selector": "tr:nth-child(odd)", "props": [("background-color", "#ffffff")]},
        ]

        weekly_html = weekly_df.style.hide(axis="index").format({"Win %": "{:.3f}"}).set_table_styles(standings_style_props).to_html()
        season_html = season_df.style.hide(axis="index").format({"Win %": "{:.3f}"}).set_table_styles(standings_style_props).to_html()
        heatmap_html = cat_df.style.apply(style_custom_heatmap, axis=None).format(format_rules).set_table_styles(table_style_props).to_html()

        activity_audit_html = activity_df.style.set_table_styles(table_style_props).to_html(escape=False)

        season_str = f"Week {eval_weeks[0]}" if len(eval_weeks) == 1 else f"Weeks {min(eval_weeks)}–{max(eval_weeks)}"

        # -------------------------------------------------------------
        # 7. GENERATE HTML REPORT
        # -------------------------------------------------------------
        mvp_cards_html = ""
        for idx, row in weekly_df.iterrows():
            t_name = row["Team"]
            t_id = [k for k, v in teams.items() if v == t_name][0]
            roster_rvi = team_mvps.get(t_id, [])

            mvps = roster_rvi[:3]
            vps = roster_rvi[3:6]
            bottom_3 = roster_rvi[-3:] if len(roster_rvi) >= 9 else roster_rvi[6:]

            card_html = f"""
            <div style="background: #f8fafc; border: 1px solid #cbd5e1; border-radius: 8px; padding: 14px; box-shadow: 0 1px 3px rgba(0,0,0,0.05); display: flex; flex-direction: column;">
                <h3 style="font-size: 14px; margin: 0 0 10px 0; color: #0f172a; border-bottom: 1px solid #e2e8f0; padding-bottom: 6px;">{t_name}</h3>

                <span style="font-size: 10px; text-transform: uppercase; font-weight: 700; color: #0d9488; display: block; margin-bottom: 6px;">🔥 Most Valuable Skaters</span>
                <ul style="margin: 0 0 12px 0; padding: 0; list-style: none;">
            """
            for p in mvps:
                card_html += f'<li style="display: flex; justify-content: space-between; align-items: center; font-size: 11px; margin-bottom: 6px; font-weight: 700; color: #1e293b;"><span style="text-overflow: ellipsis; white-space: nowrap; overflow: hidden; margin-right: 8px;">{p["name"]} <span style="color: #94a3b8; font-weight: 500;">({p["gp"]} GP)</span></span> <span style="background: #ccfbf1; color: #0f766e; padding: 2px 8px; border-radius: 12px; font-size: 10px; white-space: nowrap;">{p["rvi"]:.1f} RVI</span></li>'

            card_html += f"""
                </ul>
                <span style="font-size: 10px; text-transform: uppercase; font-weight: 700; color: #64748b; display: block; margin-bottom: 6px;">⭐ Core Contributors</span>
                <ul style="margin: 0 0 12px 0; padding: 0; list-style: none;">
            """
            for p in vps:
                card_html += f'<li style="display: flex; justify-content: space-between; align-items: center; font-size: 11px; margin-bottom: 6px; font-weight: 600; color: #475569;"><span style="text-overflow: ellipsis; white-space: nowrap; overflow: hidden; margin-right: 8px;">{p["name"]} <span style="color: #94a3b8; font-weight: 500;">({p["gp"]} GP)</span></span> <span style="background: #f1f5f9; color: #475569; padding: 2px 8px; border-radius: 12px; font-size: 10px; white-space: nowrap;">{p["rvi"]:.1f} RVI</span></li>'

            card_html += """
                </ul>
                <div style="flex-grow: 1;"></div>
                <span style="font-size: 10px; text-transform: uppercase; font-weight: 700; color: #dc2626; display: block; margin-bottom: 6px; margin-top: 4px;">📉 Lowest RVI</span>
                <ul style="margin: 0; padding: 0; list-style: none;">
            """
            for p in bottom_3:
                card_html += f'<li style="display: flex; justify-content: space-between; align-items: center; font-size: 11px; margin-bottom: 6px; font-weight: 600; color: #991b1b;"><span style="text-overflow: ellipsis; white-space: nowrap; overflow: hidden; margin-right: 8px;">{p["name"]} <span style="color: #fca5a5; font-weight: 500;">({p["gp"]} GP)</span></span> <span style="background: #fee2e2; color: #991b1b; padding: 2px 8px; border-radius: 12px; font-size: 10px; white-space: nowrap;">{p["rvi"]:.1f} RVI</span></li>'

            card_html += """
                </ul>
            </div>
            """
            mvp_cards_html += card_html

        handout_html = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="utf-8">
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
                    padding-top: 10px;
                    position: relative;
                    display: flex;
                    justify-content: center;
                    align-items: flex-start;
                    padding-left: 0;
                    margin: 0;
                    list-style: none;
                }}
                .family-tree li {{
                    text-align: center;
                    position: relative;
                    padding: 10px 4px 0 4px;
                }}
                .family-tree li::before, .family-tree li::after {{
                    content: '';
                    position: absolute;
                    top: 0;
                    right: 50%;
                    border-top: 1px solid #94a3b8;
                    width: 50%;
                    height: 10px;
                    z-index: 1;
                }}
                .family-tree li::after {{
                    right: auto;
                    left: 50%;
                    border-left: 1px solid #94a3b8;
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
                    border-right: 1px solid #94a3b8;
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
                    border-left: 1px solid #94a3b8;
                    width: 0;
                    height: 10px;
                    z-index: 1;
                }}
                .tree-node {{
                    border: 1px solid #cbd5e1;
                    padding: 4px 6px;
                    color: #0f172a;
                    font-size: 10px;
                    display: inline-block;
                    border-radius: 6px;
                    background: #ffffff;
                    position: relative;
                    z-index: 2;
                    font-weight: 600;
                    box-shadow: 0 1px 2px rgba(0,0,0,0.05);
                }}
                .tree-root {{
                    background: #dbeafe;
                    border-color: #3b82f6;
                    color: #1e40af;
                }}
            </style>
        </head>
        <body style="background-color: #f1f5f9; padding: 12px; margin: 0;">
            <div id="scale-wrapper" style="width: 100%; margin: 0 auto;">
            <div id="report-card" style="font-family: 'Segoe UI', Helvetica, Arial, sans-serif; width: 1150px; margin: 0 auto; background: #ffffff; padding: 24px; border: 1px solid #cbd5e1; border-radius: 12px; box-sizing: border-box;">
                <!-- Header Banner -->
                <div style="background: linear-gradient(135deg, #0f172a 0%, #1e3a8a 100%); color: #ffffff; padding: 20px 24px; border-radius: 8px; margin-bottom: 24px; display: flex; justify-content: space-between; align-items: center;">
                    <div>
                        <h1 style="margin: 0; font-size: 24px; font-weight: 700; letter-spacing: 0.5px;">{league_name}</h1>
                        <p style="margin: 4px 0 0 0; color: #93c5fd; font-size: 14px; font-weight: 500;">All-Play Hypothetical Matchup Analysis</p>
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

                <!-- Section 1: Rigid Side-by-Side Standings -->
                <div style="display: flex; gap: 20px; margin-bottom: 28px; flex-wrap: nowrap; width: 100%;">
                    <div style="flex: 1; width: 50%;">
                        <h2 style="font-size: 15px; color: #0f172a; margin: 0 0 12px 0; border-bottom: 2.5px solid #3b82f6; padding-bottom: 6px; display: inline-block; font-weight: 700;">
                            📅 Week {latest_week} Hypothetical Standings
                        </h2>
                        <div>
                            {weekly_html}
                        </div>
                    </div>

                    <div style="flex: 1; width: 50%;">
                        <h2 style="font-size: 15px; color: #0f172a; margin: 0 0 12px 0; border-bottom: 2.5px solid #8b5cf6; padding-bottom: 6px; display: inline-block; font-weight: 700;">
                            🏆 Season Cumulative Standings ({season_str})
                        </h2>
                        <div>
                            {season_html}
                        </div>
                    </div>
                </div>

                <!-- Section 2: Category Heatmap -->
                <div style="margin-bottom: 28px; width: 100%;">
                    <h2 style="font-size: 15px; color: #0f172a; margin: 0 0 12px 0; border-bottom: 2.5px solid #22c55e; padding-bottom: 6px; display: inline-block; font-weight: 700;">🔥 Week {latest_week} Category Performance Matrix</h2>
                    <div style="width: 100%;">
                        {heatmap_html}
                    </div>
                </div>

                <!-- Section 2.5: League Averages Trend -->
                <div style="margin-bottom: 28px; width: 100%;">
                    <h2 style="font-size: 15px; color: #0f172a; margin: 0 0 12px 0; border-bottom: 2.5px solid #6366f1; padding-bottom: 6px; display: inline-block; font-weight: 700;">📈 League Weekly Averages</h2>
                    <div style="background: #ffffff; border: 1px solid #cbd5e1; border-radius: 12px; padding: 16px; box-shadow: 0 1px 3px rgba(0,0,0,0.05); text-align: center;">
                        {chart_html}
                    </div>
                </div>

                <!-- Section 3: Three-Column Layout (Audit | Awards | Podiums + Tree) -->
                <div style="display: flex; gap: 15px; align-items: stretch; width: 100%;">

                    <!-- Column 1: Activity Audit (33%) -->
                    <div style="flex: 1; width: 33%; display: flex; flex-direction: column;">
                        <h2 style="font-size: 15px; color: #0f172a; margin: 0 0 12px 0; border-bottom: 2.5px solid #eab308; padding-bottom: 6px; display: inline-block; font-weight: 700;">🏒 Activity Audit</h2>
                        <div>
                            {activity_audit_html}
                        </div>
                        <p style="font-size: 10px; color: #64748b; margin: 8px 0 0 0; line-height: 1.4;">Active lineup counts for Week {latest_week}. Pickups are listed dynamically in brackets <b>(+X)</b>, capped at 7 per week. ⚠️ (&lt;3 Goalie Starts) forfeit Goalie % categories.</p>
                    </div>

                    <!-- Column 2: Weekly Awards (33%) -->
                    <div style="flex: 1; width: 33%; display: flex; flex-direction: column;">
                        <h2 style="font-size: 15px; color: #0f172a; margin: 0 0 12px 0; border-bottom: 2.5px solid #ec4899; padding-bottom: 6px; display: inline-block; font-weight: 700;">
                            ⭐ Week {latest_week} Honors
                        </h2>
                        <div style="background: #f8fafc; border: 1px solid #cbd5e1; border-radius: 8px; padding: 16px; box-shadow: 0 1px 3px rgba(0,0,0,0.05); box-sizing: border-box; display: flex; flex-direction: column;">

                            <div style="display: flex; align-items: center; justify-content: space-between; padding-bottom: 12px; margin-bottom: 12px; border-bottom: 1px solid #e2e8f0;">
                                <div>
                                    <span style="font-size: 10px; text-transform: uppercase; font-weight: 700; color: #f97316; display: block;">🔥 Offensive Powerhouse</span>
                                    <span style="font-size: 13px; font-weight: 700; color: #0f172a;">{top_offence_team}</span>
                                </div>
                                <span style="background: #ffedd5; color: #9a3412; font-size: 11px; font-weight: 700; padding: 2px 8px; border-radius: 12px;">{top_offence_val} G+A</span>
                            </div>

                            <div style="display: flex; align-items: center; justify-content: space-between; padding-bottom: 12px; margin-bottom: 12px; border-bottom: 1px solid #e2e8f0;">
                                <div>
                                    <span style="font-size: 10px; text-transform: uppercase; font-weight: 700; color: #dc2626; display: block;">💥 Bangers Beast</span>
                                    <span style="font-size: 13px; font-weight: 700; color: #0f172a;">{top_banger_team}</span>
                                </div>
                                <span style="background: #fee2e2; color: #991b1b; font-size: 11px; font-weight: 700; padding: 2px 8px; border-radius: 12px;">{top_banger_val} H+B</span>
                            </div>

                            <div style="display: flex; align-items: center; justify-content: space-between; padding-bottom: 12px; margin-bottom: 12px; border-bottom: 1px solid #e2e8f0;">
                                <div>
                                    <span style="font-size: 10px; text-transform: uppercase; font-weight: 700; color: #06b6d4; display: block;">🎯 Efficiency Expert</span>
                                    <span style="font-size: 13px; font-weight: 700; color: #0f172a;">{top_efficiency_team}</span>
                                </div>
                                <span style="background: #cffaff; color: #0e7490; font-size: 11px; font-weight: 700; padding: 2px 8px; border-radius: 12px;">{top_efficiency_val}</span>
                            </div>

                            <div style="display: flex; align-items: center; justify-content: space-between; padding-bottom: 12px; margin-bottom: 12px; border-bottom: 1px solid #e2e8f0;">
                                <div>
                                    <span style="font-size: 10px; text-transform: uppercase; font-weight: 700; color: #8b5cf6; display: block;">💩 Inefficiency Award</span>
                                    <span style="font-size: 13px; font-weight: 700; color: #0f172a;">{bottom_efficiency_team}</span>
                                </div>
                                <span style="background: #e7e5e4; color: #44403c; font-size: 11px; font-weight: 700; padding: 2px 8px; border-radius: 12px;">{bottom_efficiency_val}</span>
                            </div>

                            <div style="display: flex; align-items: center; justify-content: space-between; padding-bottom: 12px; margin-bottom: 12px; border-bottom: 1px solid #e2e8f0;">
                                <div>
                                    <span style="font-size: 10px; text-transform: uppercase; font-weight: 700; color: #3b82f6; display: block;">🧱 Brick Wall Award</span>
                                    <span style="font-size: 13px; font-weight: 700; color: #0f172a; display: block;">{top_goalie_team}</span>
                                    <span style="font-size: 8.5px; color: #64748b; font-weight: 500; margin-top: 1px; display: block;">*GPR = Goalie Perf. Rank (Avg Category Rank)</span>
                                </div>
                                <span style="background: #dbeafe; color: #1e40af; font-size: 11px; font-weight: 700; padding: 2px 8px; border-radius: 12px;">{top_goalie_val}</span>
                            </div>

                            <div style="display: flex; align-items: center; justify-content: space-between; padding-bottom: 12px; margin-bottom: 12px; border-bottom: 1px solid #e2e8f0;">
                                <div>
                                    <span style="font-size: 10px; text-transform: uppercase; font-weight: 700; color: #10b981; display: block;">⚡ Workhorse Award</span>
                                    <span style="font-size: 13px; font-weight: 700; color: #0f172a;">{top_workhorse_team}</span>
                                </div>
                                <span style="background: #d1fae5; color: #065f46; font-size: 11px; font-weight: 700; padding: 2px 8px; border-radius: 12px;">{top_workhorse_val}</span>
                            </div>

                            <div style="display: flex; align-items: center; justify-content: space-between;">
                                <div>
                                    <span style="font-size: 10px; text-transform: uppercase; font-weight: 700; color: #a855f7; display: block;">🤡 Goalie Spam Award</span>
                                    <span style="font-size: 13px; font-weight: 700; color: #0f172a;">{top_goalie_spam_team}</span>
                                </div>
                                <span style="background: #f3e8ff; color: #6b21a8; font-size: 11px; font-weight: 700; padding: 2px 8px; border-radius: 12px;">{top_goalie_spam_val}</span>
                            </div>
                        </div>
                    </div>

                    <!-- Column 3: Season Podiums & Family Tree (33%) -->
                    <div style="flex: 1; width: 33%; display: flex; flex-direction: column;">
                        <h2 style="font-size: 15px; color: #0f172a; margin: 0 0 12px 0; border-bottom: 2.5px solid #14b8a6; padding-bottom: 6px; display: inline-block; font-weight: 700;">
                            🏅 Season Highs & History
                        </h2>
                        {col_3_html}
                    </div>
                </div>

                <!-- Section 4: Roster Value Index MVPs ("Second Page") -->
                <div class="rvi-section" style="margin-top: 48px; padding-top: 24px; border-top: 2px dashed #cbd5e1; page-break-before: always; width: 100%;">
                    <h2 style="font-size: 15px; color: #0f172a; margin: 0 0 6px 0; border-bottom: 2.5px solid #14b8a6; padding-bottom: 6px; display: inline-block; font-weight: 700;">💎 Skater Roster Value Index (RVI) - Week {latest_week}</h2>
                    <p style="font-size: 11px; color: #64748b; margin: 0 0 16px 0; line-height: 1.4;">The <strong>Roster Value Index (RVI)</strong> evaluates a skater's counting stats relative exclusively to the rest of their own team, <strong>including bench players, normalized on a per-game basis</strong>. An RVI score of 100.0 means the player led their team in per-game production across every single active skater category.</p>
                    <div style="display: grid; grid-template-columns: repeat(4, 1fr); gap: 16px;">
                        {mvp_cards_html}
                    </div>
                </div>

            </div>
            </div>
            <script>
                (function() {{
                    const CURRENT_BUILD = "__BUILD_TS__";
                    const currentFile = (window.location.pathname.split('/').pop() || 'index.html').toLowerCase();
                    const isArchivePage = currentFile.startsWith('week-') && currentFile.endsWith('.html');

                    // 1. Auto-bust stale GitHub Pages / Google Sites iframe cache on live page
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

                    // 2. Populate Historical Week Dropdown from manifest.json
                    fetch('manifest.json?_t=' + Date.now(), {{ cache: 'no-store' }})
                        .then(function(r) {{ return r.ok ? r.json() : null; }})
                        .then(function(manifest) {{
                            const sel = document.getElementById('week-archive-select');
                            if (!sel || !manifest || !manifest.weeks) return;
                            sel.innerHTML = '';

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
                                if (currentFile === ('week-' + w + '.html')) opt.selected = true;
                                sel.appendChild(opt);
                            }});

                            sel.addEventListener('change', function() {{
                                window.location.href = this.value + '?_t=' + Date.now();
                            }});
                        }})
                        .catch(function() {{}});

                    // 3. Zero-GPU-texture scaling ONLY inside Google Sites iframe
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
        return handout_html.replace("__BUILD_TS__", build_ts)

    # -------------------------------------------------------------
    # 8. WRITE LIVE REPORT + ALL HISTORICAL WEEK REPORTS TO public/
    # -------------------------------------------------------------
    os.makedirs("public", exist_ok=True)

    for w in completed_weeks:
        week_html = render_report_for_week(w)
        with open(os.path.join("public", f"week-{w}.html"), "w", encoding="utf-8") as f:
            f.write(week_html)
        if w == overall_latest_week:
            with open(os.path.join("public", "index.html"), "w", encoding="utf-8") as f:
                f.write(week_html)

    with open(os.path.join("public", "version.json"), "w", encoding="utf-8") as f:
        f.write(f'{{"v": "{build_ts}"}}')

    manifest_data = {
        "live_week": overall_latest_week,
        "weeks": sorted(completed_weeks, reverse=True),
    }
    with open(os.path.join("public", "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest_data, f)

    print(f"Generated live report (Week {overall_latest_week}) + {len(completed_weeks)} weekly reports in public/ ({now_est})")

# Run analysis
run_league_analysis()
