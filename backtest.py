"""
Backtest the site's matchup predictor against real results.

For every completed FBS-vs-FBS game in each season's Schedule.csv, the script
finds the most recent weekly History.csv snapshot taken BEFORE that game, runs
the same projection the Matchup Predictor and team schedules use (index.html:
teamObject, league, expectedRating, expectedDrives, projectMatchup, winProb,
overtimeWinProb), and compares the projection with the final score.

Writes:
    data/Backtest.json        summary used by backtest.html
    data/Backtest Games.csv   one row per game, for your own analysis

Run from the repository root:
    python backtest.py                  # every season that has History + Schedule
    python backtest.py --years 2015-2025

Choosing the pregame snapshot
-----------------------------
Weekly snapshot numbers are not reliable for bowls (postseason weeks are
renumbered), so snapshots are matched by games played instead of by week
number. Before a game, each team has played k completed FBS games. The
snapshot used is the latest one in which both teams show W+L no greater than
their k, so the result being predicted cannot be in the ratings.

One small leak remains possible: a snapshot saved while the game was live
includes its partial score and drives (live games change ratings but not W/L).
"""

import argparse
import glob
import json
import math
import os
import re
from datetime import datetime, timezone

import numpy as np
import pandas as pd

DATA_DIR = "data"

# Constants copied from index.html. If you change them there, change them here.
OFFENSE_WEIGHT = 1
DEFENSE_WEIGHT = 1
MODEL_NET_WEIGHT = 0.50
MODEL_ADJ_WEIGHT = 0.50
TEMPO_WEIGHT = 1
HOME_FIELD_POINTS = 2.5
CONFIDENCE_K = 5
WIN_PROB_MARGIN_SCALE = 6.5
OT_ADJ_RTG_SCALE = 12

CALIBRATION_BINS = [(50, 60), (60, 70), (70, 80), (80, 90), (90, 100.0001)]
SAMPLE_BINS = [(1, 2, "1-2 games"), (3, 4, "3-4 games"), (5, 7, "5-7 games"), (8, 99, "8+ games")]


# ---------- Same model as index.html ----------

def num(v):
    """index.html's n(): blank or non-numeric -> None."""
    if v is None:
        return None
    s = str(v).strip()
    if not s:
        return None
    try:
        x = float(s)
    except ValueError:
        return None
    return x if math.isfinite(x) else None


def first_num(row, *keys):
    for k in keys:
        x = num(row.get(k))
        if x is not None:
            return x
    return None


def team_object(row):
    wins, losses = num(row.get("W")), num(row.get("L"))
    off = first_num(row, "AdjO", "AdjORtg", "ORtg", "Ortg")
    deff = first_num(row, "AdjD", "AdjDRtg", "DRtg")
    od, dd = num(row.get("ODrives")), num(row.get("DDrives"))
    if None in (wins, losses, off, deff, od, dd):
        return None
    games = wins + losses
    sample = max(games, 1)
    return {"games": games, "offense": off, "defense": deff,
            "tempo": ((od / sample) + (dd / sample)) / 2}


def league_averages(rows):
    teams = [t for t in (team_object(r) for r in rows) if t]
    if not teams:
        return None
    avg = lambda key: sum(t[key] for t in teams) / len(teams)
    return {"offense": avg("offense"), "defense": avg("defense"), "tempo": avg("tempo")}


def model_rating(row):
    net, adj = num(row.get("NetRtg")), num(row.get("AdjRtg"))
    if net is not None and adj is not None:
        return MODEL_NET_WEIGHT * net + MODEL_ADJ_WEIGHT * adj
    return adj if adj is not None else net


def expected_rating(off, deff, lg):
    midpoint = (lg["offense"] + lg["defense"]) / 2
    return max(0.0, midpoint + OFFENSE_WEIGHT * (off["offense"] - lg["offense"])
               + DEFENSE_WEIGHT * (deff["defense"] - lg["defense"]))


def expected_drives(a, b, lg):
    return lg["tempo"] + TEMPO_WEIGHT * ((a["tempo"] - lg["tempo"]) + (b["tempo"] - lg["tempo"]))


def confidence(a, b, k=CONFIDENCE_K):
    return 100 * (1 - math.exp(-min(a["games"], b["games"]) / k))


def logistic(x):
    return 1 / (1 + math.exp(-x))


def win_prob(margin, conf, scale=WIN_PROB_MARGIN_SCALE):
    w = max(0.0, min(1.0, conf / 100))
    return (0.5 + (logistic(margin / scale) - 0.5) * w) * 100


def ot_win_prob(m1, m2, home, conf):
    if m1 is None or m2 is None:
        return 50.0
    w = max(0.0, min(1.0, conf / 100))
    return (0.5 + (logistic((m1 - m2 + home) / OT_ADJ_RTG_SCALE) - 0.5) * w) * 100


def js_round(x):
    """JavaScript Math.round (halves round up), not Python's banker's rounding."""
    return math.floor(x + 0.5)


def project(r1, r2, lg, home):
    a, b = team_object(r1), team_object(r2)
    if not a or not b or not lg:
        return None
    drives = expected_drives(a, b, lg)
    ra, rb = expected_rating(a, b, lg), expected_rating(b, a, lg)
    base1, base2 = drives * ra / 100, drives * rb / 100
    total = max(0.0, base1 + base2)
    m1, m2 = model_rating(r1), model_rating(r2)
    if m1 is not None and m2 is not None:
        margin = drives * (m1 - m2) / 100 + home
        s1, s2 = (total + margin) / 2, (total - margin) / 2
    else:
        s1, s2 = base1 + max(0.0, home), base2 + max(0.0, -home)
    s1, s2 = max(0.0, s1), max(0.0, s2)
    conf = confidence(a, b)
    p1 = win_prob(s1 - s2, conf)
    ot_p1 = ot_win_prob(m1, m2, home, conf)

    # What the site shows: rounded scores, with a rounded tie sent to overtime.
    d1, d2 = js_round(s1), js_round(s2)
    if d1 == d2:
        shown_p1, pick1 = ot_p1, ot_p1 >= 50
    else:
        shown_p1, pick1 = p1, d1 > d2
    return {"s1": s1, "s2": s2, "margin": s1 - s2, "conf": conf, "p1": shown_p1,
            "pick1": pick1, "ot": d1 == d2, "games1": a["games"], "games2": b["games"],
            "model_gap": (m1 - m2) if (m1 is not None and m2 is not None) else None}


# ---------- Data loading ----------

def boolish(v):
    return str(v).strip().lower() in ("true", "1", "yes", "y")


def available_years():
    years = []
    for path in glob.glob(os.path.join(DATA_DIR, "* History.csv")):
        m = re.match(r"(\d{4}) History\.csv$", os.path.basename(path))
        if m and os.path.exists(os.path.join(DATA_DIR, f"{m.group(1)} Schedule.csv")):
            years.append(int(m.group(1)))
    return sorted(years)


def load_snapshots(year):
    hist = pd.read_csv(os.path.join(DATA_DIR, f"{year} History.csv"), dtype=str, keep_default_na=False)
    snaps = []
    for week in sorted({int(w) for w in hist["Week"] if str(w).strip().isdigit()}):
        rows = hist[hist["Week"] == str(week)].to_dict("records")
        by_team = {}
        for r in rows:
            key = str(r.get("Team", "")).strip().lower()
            w, l = num(r.get("W")), num(r.get("L"))
            if key and w is not None and l is not None:
                by_team[key] = (w + l, r)
        if by_team:
            snaps.append({"week": week, "teams": by_team, "league": league_averages(rows)})
    return snaps


def load_games(year):
    """One record per completed game, from the home team's row."""
    sched = pd.read_csv(os.path.join(DATA_DIR, f"{year} Schedule.csv"), dtype=str, keep_default_na=False)
    sched = sched[sched["Completed"].map(boolish)]
    sched = sched[(sched["TeamPoints"] != "") & (sched["OpponentPoints"] != "")]
    sched = sched.assign(_t=pd.to_datetime(sched["StartDate"], utc=True, errors="coerce"))
    sched = sched.dropna(subset=["_t"])

    games = {}
    for r in sched.to_dict("records"):
        gid = r["GameId"] or f'{r["_t"]}|{min(r["Team"], r["Opponent"])}|{max(r["Team"], r["Opponent"])}'
        if gid not in games or r["Location"] == "Home":
            games[gid] = r
    out = sorted(games.values(), key=lambda r: r["_t"])

    # FBS games each team completed before each kickoff. Ties are left out
    # because History W+L does not count them.
    results = {}
    for r in sched.to_dict("records"):
        if float(r["TeamPoints"]) == float(r["OpponentPoints"]):
            continue
        results.setdefault(r["Team"].strip().lower(), []).append(r["_t"])
    for v in results.values():
        v.sort()

    def played_before(team, t):
        return sum(1 for x in results.get(team.strip().lower(), []) if x < t)

    for g in out:
        g["k1"] = played_before(g["Team"], g["_t"])
        g["k2"] = played_before(g["Opponent"], g["_t"])
    return out


def pregame_snapshot(snaps, g):
    t1, t2 = g["Team"].strip().lower(), g["Opponent"].strip().lower()
    for snap in reversed(snaps):
        a, b = snap["teams"].get(t1), snap["teams"].get(t2)
        if a and b and a[0] <= g["k1"] and b[0] <= g["k2"]:
            return snap, a[1], b[1]
    return None, None, None


# ---------- Scoring ----------

def summarize(df):
    if df.empty:
        return None
    y = df["team1_won"].astype(float)
    p = (df["p1"] / 100).clip(1e-6, 1 - 1e-6)
    err = df["actual_margin"] - df["pred_margin"]
    fav_p = np.where(df["p1"] >= 50, df["p1"], 100 - df["p1"])
    fav_won = np.where(df["p1"] >= 50, y, 1 - y)
    return {
        "games": int(len(df)),
        "pickAccuracy": float(df["pick_correct"].mean()),
        "marginMAE": float(err.abs().mean()),
        "marginRMSE": float(math.sqrt((err ** 2).mean())),
        "marginBias": float(err.mean()),
        "totalMAE": float((df["actual_total"] - df["pred_total"]).abs().mean()),
        "brier": float(((p - y) ** 2).mean()),
        "logLoss": float(-(y * np.log(p) + (1 - y) * np.log(1 - p)).mean()),
        "calibrationError": _calibration_error(fav_p, fav_won),
        "homeWinRate": float(y.mean()),
        "betterAdjRtgWinRate": _better_rating_rate(df),
    }


def _calibration_error(fav_p, fav_won):
    """Average gap between predicted and actual favorite win rate, weighted by bin size."""
    total, gap = len(fav_p), 0.0
    for lo, hi in CALIBRATION_BINS:
        m = (fav_p >= lo) & (fav_p < hi)
        if m.sum():
            gap += m.sum() * abs(fav_p[m].mean() / 100 - fav_won[m].mean())
    return gap / total if total else None


def _better_rating_rate(df):
    m = df["adj_gap"].notna() & (df["adj_gap"] != 0)
    if not m.any():
        return None
    better_won = np.where(df.loc[m, "adj_gap"] > 0, df.loc[m, "team1_won"], ~df.loc[m, "team1_won"])
    return float(better_won.mean())


def calibration_table(df):
    fav_p = np.where(df["p1"] >= 50, df["p1"], 100 - df["p1"])
    fav_won = np.where(df["p1"] >= 50, df["team1_won"], ~df["team1_won"]).astype(float)
    rows = []
    for lo, hi in CALIBRATION_BINS:
        m = (fav_p >= lo) & (fav_p < hi)
        if m.sum():
            rows.append({"bin": f"{lo}-{min(hi, 100):.0f}%", "games": int(m.sum()),
                         "predicted": float(fav_p[m].mean() / 100), "actual": float(fav_won[m].mean())})
    return rows


def sample_table(df):
    rows = []
    fewest = df[["games1", "games2"]].min(axis=1)
    for lo, hi, label in SAMPLE_BINS:
        part = df[(fewest >= lo) & (fewest <= hi)]
        s = summarize(part)
        if s:
            rows.append({"label": label, "games": s["games"], "pickAccuracy": s["pickAccuracy"],
                         "marginMAE": s["marginMAE"], "brier": s["brier"]})
    return rows


# ---------- Tuning (leave-one-season-out) ----------

def probs_for(df, scale, k):
    conf = 100 * (1 - np.exp(-np.minimum(df["games1"], df["games2"]) / k))
    w = np.clip(conf / 100, 0, 1)
    base = 1 / (1 + np.exp(-df["pred_margin_raw"] / scale))
    return (0.5 + (base - 0.5) * w).clip(1e-6, 1 - 1e-6)


def log_loss(y, p):
    return float(-(y * np.log(p) + (1 - y) * np.log(1 - p)).mean())


def fit_params(df):
    """Best home edge, margin scale and confidence K on this data (grid search)."""
    hfa = float((df["actual_margin"] - (df["pred_margin_raw"] - HOME_FIELD_POINTS)).mean())
    shifted = df.assign(pred_margin_raw=df["pred_margin_raw"] - HOME_FIELD_POINTS + hfa)
    y = shifted["team1_won"].astype(float)
    best = None
    for scale in np.arange(3.0, 25.01, 0.5):
        for k in (0.5, 1, 2, 3, 4, 5, 6, 8, 10):
            ll = log_loss(y, probs_for(shifted, scale, k))
            if best is None or ll < best[0]:
                best = (ll, float(scale), float(k))
    x, yy = shifted["pred_margin_raw"], shifted["actual_margin"]
    slope = float((x * yy).sum() / (x * x).sum()) if (x * x).sum() else None
    return {"homeField": hfa, "marginScale": best[1], "confidenceK": best[2], "marginSlope": slope}


def tuning_report(df):
    seasons = sorted(df["season"].unique())
    y_all, cur_ll, fit_ll, folds = [], [], [], []
    for s in seasons:
        train, test = df[df["season"] != s], df[df["season"] == s]
        if train.empty or test.empty:
            continue
        p = fit_params(train)
        shifted = test.assign(pred_margin_raw=test["pred_margin_raw"] - HOME_FIELD_POINTS + p["homeField"])
        y = test["team1_won"].astype(float)
        cur_ll.append(log_loss(y, probs_for(test, WIN_PROB_MARGIN_SCALE, CONFIDENCE_K)) * len(test))
        fit_ll.append(log_loss(y, probs_for(shifted, p["marginScale"], p["confidenceK"])) * len(test))
        y_all.append(len(test))
        folds.append({"season": int(s), **p})
    n = sum(y_all)
    full = fit_params(df)
    return {
        "current": {"homeField": HOME_FIELD_POINTS, "marginScale": WIN_PROB_MARGIN_SCALE,
                    "confidenceK": CONFIDENCE_K},
        "suggested": full,
        "outOfSample": {
            "method": "Leave one season out: fit on every other season, test on the held-out one.",
            "currentLogLoss": sum(cur_ll) / n if n else None,
            "tunedLogLoss": sum(fit_ll) / n if n else None,
            "folds": folds,
        },
    }


# ---------- Main ----------

def run_season(year):
    snaps = load_snapshots(year)
    games = load_games(year)
    rows, skipped = [], 0
    for g in games:
        snap, r1, r2 = pregame_snapshot(snaps, g)
        if snap is None:
            skipped += 1
            continue
        home = HOME_FIELD_POINTS if g["Location"] == "Home" else -HOME_FIELD_POINTS
        p = project(r1, r2, snap["league"], home)
        if p is None:
            skipped += 1
            continue
        pts1, pts2 = float(g["TeamPoints"]), float(g["OpponentPoints"])
        if pts1 == pts2:
            skipped += 1
            continue
        team1_won = pts1 > pts2
        adj1, adj2 = num(r1.get("AdjRtg")), num(r2.get("AdjRtg"))
        rows.append({
            "season": year, "week": g["Week"], "gameId": g["GameId"], "date": g["_t"].strftime("%Y-%m-%d"),
            "team1": g["Team"], "team2": g["Opponent"], "location1": g["Location"],
            "snapshotWeek": snap["week"],
            "staleGames": int((g["k1"] - p["games1"]) + (g["k2"] - p["games2"])),
            "games1": p["games1"], "games2": p["games2"],
            "pred1": round(p["s1"], 2), "pred2": round(p["s2"], 2),
            "pred_margin": p["margin"], "pred_margin_raw": p["margin"], "pred_total": p["s1"] + p["s2"],
            "p1": p["p1"], "overtimePick": p["ot"],
            "actual1": pts1, "actual2": pts2,
            "actual_margin": pts1 - pts2, "actual_total": pts1 + pts2,
            "team1_won": team1_won, "pick_correct": p["pick1"] == team1_won,
            "adj_gap": (adj1 - adj2) if (adj1 is not None and adj2 is not None) else None,
        })
    df = pd.DataFrame(rows)
    print(f"{year}: {len(df)} games scored, {skipped} skipped (no pregame snapshot, e.g. opening games)")
    return df


def biggest_misses(df, n=15):
    d = df.assign(miss=(df["actual_margin"] - df["pred_margin"]).abs())
    upsets = d[~d["pick_correct"]].copy()
    upsets["fav_p"] = np.where(upsets["p1"] >= 50, upsets["p1"], 100 - upsets["p1"])
    upsets = upsets.sort_values("fav_p", ascending=False).head(n)
    def week_label(r):
        # Bowls are numbered as postseason Week 1 in Schedule.csv.
        month = int(str(r.date)[5:7])
        return "Bowl" if month in (12, 1) and str(r.week).isdigit() and int(r.week) <= 5 else r.week

    return [{
        "season": int(r.season), "week": week_label(r), "date": r.date,
        "favorite": r.team1 if r.p1 >= 50 else r.team2,
        "underdog": r.team2 if r.p1 >= 50 else r.team1,
        "favoriteProb": float(r.fav_p) / 100,
        "projected": f"{js_round(r.pred1)}-{js_round(r.pred2)}" if r.p1 >= 50 else f"{js_round(r.pred2)}-{js_round(r.pred1)}",
        "final": f"{int(r.actual1)}-{int(r.actual2)}" if r.p1 >= 50 else f"{int(r.actual2)}-{int(r.actual1)}",
    } for r in upsets.itertuples()]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--years", help="e.g. 2015-2025 or 2023,2024 (default: all available)")
    args = ap.parse_args()

    years = available_years()
    if args.years:
        wanted = set()
        for part in args.years.split(","):
            a, _, b = part.partition("-")
            wanted.update(range(int(a), int(b or a) + 1))
        years = [y for y in years if y in wanted]
    if not years:
        raise SystemExit("No seasons with both History.csv and Schedule.csv were found in data/.")

    frames = [f for f in (run_season(y) for y in years) if not f.empty]
    if not frames:
        raise SystemExit("No games could be backtested.")
    df = pd.concat(frames, ignore_index=True)

    payload = {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "note": ("Each game is predicted from the latest weekly snapshot taken before it, using the "
                 "same projection as the Matchup Predictor. Schedule.csv has no neutral-site flag, so "
                 "bowls and other neutral games get the home edge like the site's team pages do."),
        "constants": {"HOME_FIELD_POINTS": HOME_FIELD_POINTS, "WIN_PROB_MARGIN_SCALE": WIN_PROB_MARGIN_SCALE,
                      "CONFIDENCE_K": CONFIDENCE_K, "MODEL_NET_WEIGHT": MODEL_NET_WEIGHT,
                      "MODEL_ADJ_WEIGHT": MODEL_ADJ_WEIGHT},
        "seasons": [int(y) for y in sorted(df["season"].unique())],
        "overall": {"summary": summarize(df), "calibration": calibration_table(df),
                    "bySample": sample_table(df), "biggestMisses": biggest_misses(df, 20)},
        "bySeason": {},
        "tuning": tuning_report(df) if df["season"].nunique() > 1 else None,
    }
    for y, part in df.groupby("season"):
        payload["bySeason"][str(int(y))] = {
            "summary": summarize(part), "calibration": calibration_table(part),
            "bySample": sample_table(part), "biggestMisses": biggest_misses(part),
        }

    with open(os.path.join(DATA_DIR, "Backtest.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=1)

    out = df.drop(columns=["pred_margin_raw"]).rename(columns={
        "pred_margin": "PredMargin", "pred_total": "PredTotal", "p1": "Team1WinProb",
        "actual_margin": "ActualMargin", "actual_total": "ActualTotal",
        "team1_won": "Team1Won", "pick_correct": "PickCorrect", "adj_gap": "AdjRtgGap"})
    out.to_csv(os.path.join(DATA_DIR, "Backtest Games.csv"), index=False, float_format="%.3f")

    s = payload["overall"]["summary"]
    print(f"\nAll seasons: {s['games']} games | picks {s['pickAccuracy']:.1%} | "
          f"margin MAE {s['marginMAE']:.2f} | Brier {s['brier']:.4f} | log loss {s['logLoss']:.4f}")
    if payload["tuning"]:
        t = payload["tuning"]
        print(f"Suggested: home {t['suggested']['homeField']:.2f}, scale {t['suggested']['marginScale']}, "
              f"K {t['suggested']['confidenceK']} | out-of-sample log loss "
              f"{t['outOfSample']['currentLogLoss']:.4f} -> {t['outOfSample']['tunedLogLoss']:.4f}")
    print("Wrote data/Backtest.json and data/Backtest Games.csv")


if __name__ == "__main__":
    main()
