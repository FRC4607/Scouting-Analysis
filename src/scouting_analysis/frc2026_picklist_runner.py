"""The 2026 FRC Picklist Analysis Runner"""

import base64
import json
import math
from argparse import ArgumentParser
from datetime import datetime, timezone
from os import environ

import pandas as pd
import requests
import yaml
from dotenv import load_dotenv  # type: ignore

from .frc2026_picklist_analysis import FRC2026PicklistAnalysis
from .sb import SB
from .sdb import SDB
from .tba import TBA


def _sanitize(obj):
    """Recursively replace float NaN with None so json.dumps produces valid JSON."""
    if isinstance(obj, float) and math.isnan(obj):
        return None
    if isinstance(obj, dict):
        return {k: _sanitize(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize(v) for v in obj]
    return obj


def save_locally(data: dict, base_filename: str) -> None:
    """Save JSON data to webapp/ directory locally.

    Args:
        data (dict): Data to save.
        base_filename (str): Base filename for the JSON file.
    """
    try:
        filename = f"webapp/{base_filename}.json"
        with open(filename, "w") as f:
            json.dump(_sanitize(data), f, indent=2)
        print(f"Saved {filename} locally.")
    except Exception as e:
        print(f"Error saving {base_filename}: {e}")
        raise


def push_to_github(data: dict, base_filename: str) -> None:
    """Push match planner JSON to GitHub repo.

    Args:
        data (dict): Match planner or picklist data to push.
        base_filename (str): Base filename for the JSON file.
    """
    token = environ["GITHUB_TOKEN"]
    repo = "FRC4607/Scouting-Analysis"
    filename = f"webapp/{base_filename}.json"
    api_url = f"https://api.github.com/repos/{repo}/contents/{filename}"

    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json",
    }

    # Check if file already exists to get its SHA (required for updates)
    resp = requests.get(api_url, headers=headers)
    sha = resp.json().get("sha") if resp.status_code == 200 else None

    content = base64.b64encode(json.dumps(_sanitize(data), indent=2).encode()).decode()

    payload = {
        "message": f"Update {filename} data",
        "content": content,
    }
    if sha:
        payload["sha"] = sha

    resp = requests.put(api_url, headers=headers, json=payload)
    if resp.status_code in (200, 201):
        print(f"Pushed {filename} to GitHub.")
    else:
        print(f"Failed to push to GitHub: {resp.text}")


def main():
    load_dotenv()

    parser = ArgumentParser(description="Run the 2026 FRC picklist analysis.")
    parser.add_argument("--event_key", required=True, type=str, help="The FIRST FRC event key")
    parser.add_argument("--metric", required=False, type=str, default="mean", help="Ranking metric: 'mean' or 'median'")
    parser.add_argument("--save", required=False, action="store_true", help="Save picklist to Google Drive")
    parser.add_argument(
        "--post",
        required=False,
        action="store_true",
        help="Push latest JSON files to GitHub",
    )
    parser.add_argument("--teams", required=False, type=int, nargs="+", help="List of specific teams to analyze")
    args = parser.parse_args()

    tba = TBA(environ["X-TBA-Auth-Key"])
    sdb = SDB()
    sb = SB()

    # ------------------------------------------------------------------ #
    # Scouting data                                                        #
    # ------------------------------------------------------------------ #
    if args.teams:
        scouting_df = sdb.get_teams_scouting_data(args.teams, force=True)
        pits_df = sdb.get_teams_pits_data(args.teams, force=True)
    else:
        sdb_event_df = sdb.get_event_scouting_data(args.event_key, force=True)
        pits_df = sdb.get_event_pits_data(args.event_key, force=True)
        teams_df = tba.get_event_team_list(args.event_key, force=True)
        scouting_df = pd.merge(teams_df["team_number"], sdb_event_df, on="team_number", how="left")

        # If scouting DB returned no columns (empty DB), add required columns
        for col in ["auto_cycles", "teleop_cycles", "driver_rank", "defense_rank", "breakdown", "comments"]:
            if col not in scouting_df.columns:
                scouting_df[col] = pd.NA

    # ------------------------------------------------------------------ #
    # TBA match breakdowns, COPRs, and OPRs                              #
    # ------------------------------------------------------------------ #
    match_breakdowns_df = tba.get_event_match_breakdowns(args.event_key, force=True)
    coprs_df = tba.get_event_coprs(args.event_key, force=True)
    oprs_df = tba.get_event_oprs(args.event_key, force=True)

    # ------------------------------------------------------------------ #
    # Statbotics EPA data                                                  #
    # ------------------------------------------------------------------ #
    epa_df = sb.get_event_team_stats(args.event_key, force=True)

    # ------------------------------------------------------------------ #
    # Prior event COPR                                                     #
    # ------------------------------------------------------------------ #
    year = int(args.event_key[:4])
    prior_coprs_df, teams_with_prior = tba.get_prior_event_coprs(args.event_key, year)
    prior_oprs_df = tba.get_prior_event_oprs(args.event_key, year)

    # ------------------------------------------------------------------ #
    # Picklist analysis                                                    #
    # ------------------------------------------------------------------ #
    rpa = FRC2026PicklistAnalysis(
        scouting_df, args.metric, match_breakdowns_df, pits_df, coprs_df, epa_df, prior_coprs_df, oprs_df, prior_oprs_df
    )
    picklist_df = rpa.get_picklist_summary()

    # ------------------------------------------------------------------ #
    # Match planner                                                        #
    # ------------------------------------------------------------------ #
    matches_df = tba.get_event_matches(args.event_key, force=True)

    # Determine which qual matches have already been played
    played_match_nums: set[int] = set()
    if (
        not match_breakdowns_df.empty
        and "comp_level" in match_breakdowns_df.columns
        and "match_number" in match_breakdowns_df.columns
    ):
        played_rows = match_breakdowns_df[
            (match_breakdowns_df["comp_level"] == "qm") & match_breakdowns_df["score_breakdown"].notna()
        ]
        played_match_nums = set(played_rows["match_number"].astype(int))

    matches = {}
    for _, row in matches_df.iterrows():
        if row["comp_level"] != "qm":
            continue
        alliances = row["alliances"] if isinstance(row["alliances"], dict) else yaml.safe_load(row["alliances"])
        matches[int(row["match_number"])] = {
            "blue": [int(t[3:]) for t in alliances["blue"]["team_keys"]],
            "red": [int(t[3:]) for t in alliances["red"]["team_keys"]],
            "blue_score": alliances["blue"].get("score", -1),
            "red_score": alliances["red"].get("score", -1),
        }

    # Build a lookup from picklist
    picklist_lookup = picklist_df.set_index("team")

    def get_stat(team, col):
        for source in [picklist_lookup, coprs_df, oprs_df]:
            try:
                val = source.loc[team if source is picklist_lookup else f"frc{team}", col]
                if pd.notna(val) and float(val) != 0.0:
                    return round(float(val), 1)
            except (KeyError, TypeError):
                pass
        for prior in [prior_oprs_df, prior_coprs_df]:
            try:
                val = prior.loc[f"frc{team}", col]
                if pd.notna(val):
                    return round(float(val), 1)
            except (KeyError, TypeError):
                pass
        return ""

    rows = []
    for match_num, alliances in sorted(matches.items()):
        blue = alliances["blue"]
        red = alliances["red"]
        teams = blue + red

        blue_total = sum(get_stat(t, "score") or 0 for t in blue)
        red_total = sum(get_stat(t, "score") or 0 for t in red)

        # Match header row
        alliance_4607 = "BLUE" if 4607 in blue else "RED"
        rows.append(
            [f"Match {match_num} — {alliance_4607}", "", "", round(blue_total, 1), "", "", "", round(red_total, 1), ""]
        )

        # Column header row
        rows.append(["", "blue1", "blue2", "blue3", "", "red1", "red2", "red3", ""])

        # Data rows
        for metric, col in [
            ("team", None),
            ("auto", "auto"),
            ("teleop", "teleop"),
            ("endgame", "endgame"),
            ("total", "score"),
            ("fouls", "foulPoints"),
            ("dpr", "dprs"),
            ("drive", "drive_rank"),
            ("defense", "defense_rank"),
        ]:
            values = [int(t) for t in teams] if col is None else [get_stat(t, col) for t in teams]
            rows.append([metric] + list(values[:3]) + [""] + list(values[3:]) + [""])

        if match_num != sorted(matches.keys())[-1]:
            rows.append([""] * 9)

        # Blank separator row
        rows.append([""] * 9)

    planner_df = pd.DataFrame(rows, columns=["metric", "blue1", "blue2", "blue3", "sep", "red1", "red2", "red3", "end"])

    # ------------------------------------------------------------------ #
    # Build outputs (always)                                             #
    # ------------------------------------------------------------------ #
    picklist_df.to_csv("picklist_summary.csv", index=False)

    # Build match planner JSON
    match_data = {}
    current_match = None
    for _, row in planner_df.iterrows():
        first = str(row.iloc[0]).strip()
        if first.startswith("Match "):
            parts = first.split(" — ")
            num = int(parts[0].replace("Match ", ""))
            alliance = parts[1].strip() if len(parts) > 1 else ""
            current_match = str(num)
            blue_score = matches.get(num, {}).get("blue_score", -1)
            red_score = matches.get(num, {}).get("red_score", -1)
            match_data[current_match] = {
                "num": num,
                "alliance": alliance,
                "played": num in played_match_nums,
                "blueTotal": float(row.iloc[3]) if row.iloc[3] != "" else 0,
                "redTotal": float(row.iloc[7]) if row.iloc[7] != "" else 0,
                "blueActual": blue_score if isinstance(blue_score, int) and blue_score >= 0 else None,
                "redActual": red_score if isinstance(red_score, int) and red_score >= 0 else None,
                "rows": [],
            }
        elif current_match and first not in ("", "blue1"):
            match_data[current_match]["rows"].append(
                {
                    "metric": first,
                    "blue": [str(row.iloc[1]), str(row.iloc[2]), str(row.iloc[3])],
                    "red": [str(row.iloc[5]), str(row.iloc[6]), str(row.iloc[7])],
                }
            )

    # Build distribution percentiles
    distribution = {}
    for metric, col in [
        ("auto", "auto"),
        ("teleop", "teleop"),
        ("endgame", "endgame"),
        ("total", "score"),
        ("fouls", "foulPoints"),
        ("dpr", "dprs"),
        ("drive", "drive_rank"),
        ("defense", "defense_rank"),
    ]:
        if col in picklist_df.columns:
            vals = pd.to_numeric(picklist_df[col], errors="coerce").dropna()
        elif col in coprs_df.columns:
            vals = pd.to_numeric(coprs_df[col], errors="coerce").dropna()
        elif col in oprs_df.columns:
            vals = pd.to_numeric(oprs_df[col], errors="coerce").dropna()
        else:
            continue
        if vals.empty:
            continue
        distribution[metric] = {
            "p25": round(float(vals.quantile(0.25)), 1),
            "p75": round(float(vals.quantile(0.75)), 1),
        }

    # Teams whose prior_coprs_df has no entry are at their first event
    all_team_nums = set(picklist_df["team"].astype(int))
    teams_with_prior_nums = {int(k.replace("frc", "")) for k in teams_with_prior}
    first_event_teams = sorted(all_team_nums - teams_with_prior_nums)

    last_updated = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    blend = {
        "played_quals": rpa.played_quals,
        "total_quals": rpa.total_quals,
        "epa_pct": round(rpa.epa_weight * 100),
        "copr_pct": round(rpa.current_copr_weight * 100),
        "prior_copr_pct": round(rpa.prior_copr_weight * 100),
    }

    match_data["distribution"] = distribution
    match_data["event_key"] = args.event_key
    match_data["last_updated"] = last_updated
    match_data["blend"] = blend
    match_data["first_event_teams"] = first_event_teams

    # Build picklist JSON
    picklist_data = {"distribution": distribution, "teams": []}
    for _, row in picklist_df.iterrows():
        picklist_data["teams"].append(
            {
                "team": int(row["team"]),
                "score": round(float(row["score"]), 1),
                "auto": round(float(row["auto"]), 1),
                "teleop": round(float(row["teleop"]), 1),
                "endgame": round(float(row["endgame"]), 1) if pd.notna(row["endgame"]) else 0,
                "drive_rank": round(float(row["drive_rank"]), 1) if pd.notna(row["drive_rank"]) else "",
                "defense_rank": round(float(row["defense_rank"]), 1) if pd.notna(row["defense_rank"]) else "",
                "breakdown": int(row["breakdown"]) if pd.notna(row["breakdown"]) else 0,
                "comments": str(row["comments"]) if pd.notna(row["comments"]) else "",
            }
        )

    picklist_data["event_key"] = args.event_key
    picklist_data["last_updated"] = last_updated
    picklist_data["blend"] = blend

    # ------------------------------------------------------------------ #
    # Save outputs locally (always)                                      #
    # ------------------------------------------------------------------ #
    print("Saving JSON files locally...")
    save_locally(match_data, f"{args.event_key}_planner")
    save_locally(picklist_data, f"{args.event_key}_picklist")
    save_locally(match_data, "latest_planner")
    save_locally(picklist_data, "latest_picklist")

    # ------------------------------------------------------------------ #
    # Push to GitHub (conditional on --save flag)                        #
    # ------------------------------------------------------------------ #
    if args.save:
        print("Pushing to GitHub...")
        push_to_github(match_data, f"{args.event_key}_planner")
        push_to_github(picklist_data, f"{args.event_key}_picklist")

        # Push latest JSON — only when --post is specified
        if args.post:
            push_to_github(match_data, "latest_planner")
            push_to_github(picklist_data, "latest_picklist")


if __name__ == "__main__":
    main()
