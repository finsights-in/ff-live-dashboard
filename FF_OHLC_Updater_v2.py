"""
FF — OHLC updater v2, corporate-action aware
============================================================================
Replaces FF_Yahoo_OHLC_Updater.py.

WHAT WAS WRONG WITH v1
----------------------
v1 called yf.download(..., auto_adjust=False) and appended the resulting
UNADJUSTED rows onto an ADJUSTED price history, and never re-adjusted the
history. At every split or bonus the series therefore acquired a cliff: the
running maximum stayed at the pre-split level while the price halved, so the
stock instantly looked "40% below its high" and the scanner manufactured a
signal. This is the root cause of the corrupted OHLC data.

WHAT v2 DOES INSTEAD
--------------------
The stored series stays on ONE adjustment convention end to end. When a
corporate action lands inside the update window, the ENTIRE stored history is
rescaled by the factor before the new rows are appended, so the join is
continuous and no artificial drop is ever created.

THE GUARD THAT MATTERS MOST
---------------------------
A claimed factor is never trusted on its own. The v3 audit found three events
booked as equity splits that were nothing of the kind — ZEEL's 21:1 bonus
PREFERENCE shares, Dr Reddy's 6:1 bonus DEBENTURES, TVS Motor's 4:1 NCRPS.
None of them changes the equity share count, so none should touch the equity
price; dividing the history by them left a 21.9x cliff and one trade booked a
fictional +245.8%.

So v2 requires a claimed corporate action to AGREE WITH THE PRICE. It compares
the factor the feed reports against the price ratio actually observed across
the ex-date. If a 5:1 split is claimed and the price did not move like a 5:1
split, the action is REFUSED, the symbol is quarantined, and a human is told.
That is the "read the kind, never the factor alone" rule enforced empirically,
which also catches events no feed bothered to label.

AN UNSETTLED BAR IS NOT DATA
----------------------------
Yahoo's live quote and its historical daily bar are two different products.
The website's ticker streams; the daily candle this script reads is assembled
from a vendor feed and is finalised some time after the close. Inside that
window the row for the day EXISTS but one of its fields is still null — which
is not a data fault, just a bar that has not settled yet.

On 21 and 28 September 2026, and again on the first run of 29 September, that
produced "1 NaN prices" on 751 of 751 symbols: one empty cell, the same one
everywhere, because a single exchange-wide field had not been filled in. The
run was failed, correctly, but for the wrong reason — the structural gate is
there to catch corrupted history, not to notice that the market's paperwork is
an hour late. A later run the same day passed on identical code and identical
packages, and the 28 September bar arrived complete.

So an incoming row missing any of Open/High/Low/Close is DROPPED before the
merge rather than merged and then caught. It is not data, so it does not enter.
Tomorrow's run fetches it again, settled, through the ten-day overlap window.
This also stops an unsettled row from overwriting a good stored one, since the
merge lets new rows win on a shared date.

AN UNFINISHED DAY IS NOT DATA EITHER (the 1 December 2026 incident)
------------------------------------------------------------------
The 30 November run was started by GitHub about 14 hours late, at 09:37 IST on 1
December - after the market had opened. Yahoo served a row dated 1 December for a
session in progress: complete in all four prices, so the null-field check let it
through, but carrying 15% of a normal day's volume. 641 of 741 files stored it as
if the day had closed.

That alone was harmless. What broke the pipeline was the next run, which compares
the stored history with the freshly fetched rows on the days they share and
quarantines a symbol whose overlap is not on one scale (spread above 2%). The
stored 1 December close and the settled 1 December close differ by more than 2%
for roughly a third of the market, so far more than the tolerance of 15 symbols
were refused and the run failed. A failed run leaves the files untouched, so the
unfinished bar stayed on disk and every later run failed the same way: 2, 3 and 4
December. A failure that keeps its own cause in place does not clear itself.

Two rules now stop it. (1) A bar dated after the last SETTLED day is never merged;
a corporate action dated after it is held back with it. (2) The newest stored bar
is the one row that could ever have been captured unfinished, so it is not used
as evidence of scale - the settled row simply replaces it. Every older shared day
is still compared, and the seam check still catches a real break.

FAILURE POLICY
--------------
A symbol that fails any gate is left EXACTLY as it was on disk and reported.
Bad data never reaches the file, and a partial write can never happen: every
file is written to a temporary path and moved into place atomically. Publishing
nothing is always better than publishing something wrong.

RUN
---
    python FF_OHLC_Updater_v2.py                  # normal daily update
    python FF_OHLC_Updater_v2.py --selftest       # no network; proves the fix
    python FF_OHLC_Updater_v2.py --symbols A,B    # a subset
    python FF_OHLC_Updater_v2.py --dry-run        # report only, write nothing

Exit code is non-zero if any symbol is quarantined, so CI fails loudly instead
of publishing quietly.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import tempfile
from datetime import date, datetime, timedelta, timezone
from datetime import time as dtime

import numpy as np
import pandas as pd

OHLC_DIR   = "ohlc_data"
REPORT     = "ohlc_update_report.json"
QUARANTINE = "ohlc_quarantine.txt"
CA_LEDGER  = "corporate_actions.csv"   # symbol,ex_date,factor,applied - see record_actions()

REQUEST_DELAY   = 0.3     # polite pacing between symbols
OVERLAP_DAYS    = 10      # re-fetch this much already-stored history to check the join
FACTOR_TOL      = 0.12    # claimed factor must match the observed price ratio within 12%
MAX_DAILY_MOVE  = 0.35    # an unexplained day beyond +/-35% quarantines the symbol
MIN_FACTOR      = 1.05    # a factor this close to 1, either way, is noise, not an event

# A daily bar is trusted only once its day is over and the vendor has had time to
# finish it. NSE closes at 15:30 IST; the bar is accepted from 17:00 IST onward.
# Before that, the row Yahoo serves for "today" is a snapshot of a session still
# in progress - the right shape, the wrong numbers.
IST          = timezone(timedelta(hours=5, minutes=30))
SETTLE_AFTER = dtime(17, 0)

# Structural gates apply from here onward, not to the whole series.
# 61 of the 751 stored files carry rows where Open/High/Low are 0 while Close is
# valid — a source artifact of the 1990s and early 2000s. The integrity audit
# located every one of them before 12 September 2003 and confirmed no trade's
# entry or exit day is affected. Gating on the full history would quarantine
# those 61 symbols every single day over data that is two decades old and
# already assessed, which would train everyone to ignore the alarm. A gate that
# cries wolf is worse than no gate.
HISTORY_OK_FROM = pd.Timestamp("2004-01-01")

COLS = ["Date", "Close", "High", "Low", "Open", "Volume"]   # the repo's existing order
FLOAT_FMT = "%.6g"   # matches the seed; keeps daily diffs to the rows that changed


# --------------------------------------------------------------------------
# pure logic — no network, so all of it is testable offline
# --------------------------------------------------------------------------

def observed_ratio(new: pd.DataFrame, ex_date: pd.Timestamp):
    """Price ratio actually seen across an ex-date: the last close before it
    divided by the first close on or after it. A genuine 5:1 split gives ~5.0;
    an event that does not touch the equity gives ~1.0.

    Measured INSIDE the fetched block, never against the stored history. The
    two are not necessarily on the same scale: when a split has already been
    applied to our history but the unadjusted feed still serves pre-split prices
    for the overlap days, comparing across them reports the scale difference
    rather than the price move, and a real split gets read as a non-event. The
    fetched block is internally consistent, so the jump inside it is the true
    effect on the equity."""
    before = new[new.Date < ex_date]
    after  = new[new.Date >= ex_date]
    if before.empty or after.empty:
        return None
    b = float(before.Close.iloc[-1])
    a = float(after.Close.iloc[0])
    if not np.isfinite(b) or not np.isfinite(a) or a <= 0 or b <= 0:
        return None
    return b / a


def last_settled_date(now_ist: datetime) -> date:
    """The latest trading date whose daily bar may be trusted at this moment.

    From 17:00 IST the day's own bar counts; before that, only the previous
    calendar day's. Weekends and holidays need no special case: no bar exists for
    them, so nothing is held back that was ever there."""
    d = now_ist.date()
    return d if now_ist.time() >= SETTLE_AFTER else d - timedelta(days=1)


def is_event(factor) -> bool:
    """A corporate-action factor big enough to mean something, in either
    direction. A split or bonus divides the price (factor above 1); a share
    consolidation - a reverse split - multiplies it (factor below 1, e.g. 0.1
    for ten old shares into one). The first version tested only `factor >= 1.05`,
    so every consolidation was read as noise: CCAVENUE's 10:1 consolidation of
    13 October 2026 was ignored and the symbol quarantined every day after."""
    return factor is not None and factor > 0 and max(factor, 1 / factor) >= MIN_FACTOR


def vet_action(claimed: float, observed: float | None):
    """Decide whether a claimed corporate action may be applied.

    Returns (verdict, note) where verdict is 'apply', 'ignore' or 'quarantine'.
    """
    if not is_event(claimed):
        return "ignore", "factor below the noise floor"
    if observed is None:
        return "quarantine", "no overlap around the ex-date, so the factor cannot be verified"
    rel = abs(observed - claimed) / claimed
    if rel <= FACTOR_TOL:
        return "apply", f"claimed {claimed:.4g}, observed {observed:.4g} — agree"
    if abs(observed - 1.0) <= FACTOR_TOL:
        # the classic non-equity bonus: a factor is claimed, the price ignored it
        return "ignore", (f"claimed {claimed:.4g} but the price moved {observed:.4g} — "
                          f"this does not touch the equity (bonus preference shares, "
                          f"debentures or NCRPS). NOT applied.")
    return "quarantine", (f"claimed {claimed:.4g}, observed {observed:.4g} — "
                          f"neither agrees nor is a non-event")


def rescale_before(df: pd.DataFrame, ex_date, factor: float) -> pd.DataFrame:
    """Put everything dated before an ex-date onto the post-action scale.
    Prices divide; volume multiplies, because the share count moved the other way.

    This has to hit the freshly fetched rows too, not only the stored history.
    An unadjusted feed serves pre-ex-date days on the OLD scale and post-ex-date
    days on the NEW one, so the fetched block carries the cliff inside itself.
    Rescaling the history alone leaves that cliff in the overlap — which the
    first version of this function did, and the self-test caught."""
    out = df.copy()
    m = out.Date < pd.Timestamp(ex_date)
    if not m.any():
        return out
    for c in ("Open", "High", "Low", "Close"):
        out.loc[m, c] = out.loc[m, c] / factor
    if "Volume" in out.columns:
        out.loc[m, "Volume"] = out.loc[m, "Volume"] * factor
    return out


def check_frame(full: pd.DataFrame):
    """Structural gates. Returns a list of problems.

    Date ordering is checked across the whole series; price sanity only from
    HISTORY_OK_FROM, for the reason recorded beside that constant."""
    bad = []
    if full.empty:
        return ["empty series"]
    if full.Date.duplicated().any():
        bad.append(f"{int(full.Date.duplicated().sum())} duplicate dates")
    if not full.Date.is_monotonic_increasing:
        bad.append("dates not increasing")
    df = full[full.Date >= HISTORY_OK_FROM]
    if df.empty:
        return bad
    px = df[["Open", "High", "Low", "Close"]]
    if px.isna().any().any():
        # Name the date and the column. "1 NaN prices" is a true statement that
        # tells nobody anything: when it fired on all 751 symbols it cost a day
        # of guessing which cell, on which date, in a thirty-year series. A gate
        # that refuses to publish must also say what it saw.
        spots = []
        for c in ("Open", "High", "Low", "Close"):
            for d in df.loc[df[c].isna(), "Date"].head(3):
                spots.append(f"{pd.Timestamp(d).date()} {c}")
        bad.append(f"{int(px.isna().sum().sum())} NaN prices"
                   + (f" (first: {', '.join(spots[:4])})" if spots else ""))
    if (px <= 0).any().any():
        bad.append(f"{int((px <= 0).sum().sum())} non-positive prices")
    hi_ok = (df.High >= df[["Open", "Close", "Low"]].max(axis=1) - 1e-6)
    lo_ok = (df.Low  <= df[["Open", "Close", "High"]].min(axis=1) + 1e-6)
    if not hi_ok.all(): bad.append(f"{int((~hi_ok).sum())} rows where High is not the high")
    if not lo_ok.all(): bad.append(f"{int((~lo_ok).sum())} rows where Low is not the low")
    return bad


def check_join(joined: pd.DataFrame, from_date: pd.Timestamp, applied: list):
    """Look for a cliff at the seam. Any unexplained jump beyond MAX_DAILY_MOVE
    in the newly-touched region is exactly the v1 failure, so it quarantines."""
    w = joined[joined.Date >= from_date - pd.Timedelta(days=OVERLAP_DAYS + 5)]
    if len(w) < 2:
        return []
    r = w.Close.pct_change().abs()
    hits = w.loc[r > MAX_DAILY_MOVE, "Date"]
    excused = {pd.Timestamp(d).normalize() for d, _ in applied}
    hits = [d for d in hits if pd.Timestamp(d).normalize() not in excused]
    if hits:
        return [f"unexplained move beyond {MAX_DAILY_MOVE:.0%} on "
                + ", ".join(str(pd.Timestamp(d).date()) for d in hits[:5])]
    return []


def rescale_all(df: pd.DataFrame, factor: float) -> pd.DataFrame:
    """Put an entire series onto a new scale."""
    out = df.copy()
    for c in ("Open", "High", "Low", "Close"):
        out[c] = out[c] / factor
    if "Volume" in out.columns:
        out["Volume"] = out["Volume"] * factor
    return out


def overlap_ratio(hist: pd.DataFrame, new: pd.DataFrame, skip_newest: bool = True):
    """How the stored history compares with the fetched block on the days they
    share. Returns (median ratio, spread, n) or None when they do not meet.

    The newest stored bar is left out of the comparison (when at least three
    other shared days remain). It is the only row that could ever have been
    written before its day finished, and it is about to be replaced by the
    settled one in merge(), so it says nothing reliable about SCALE. Using it
    turned one early snapshot into a permanent quarantine - see the module
    docstring. A real scale break is still caught: every older shared day is
    compared, and check_join() looks for a cliff at the seam afterwards."""
    j = hist.merge(new, on="Date", suffixes=("_h", "_n"))
    if j.empty:
        return None
    if skip_newest:
        older = j[j.Date < hist.Date.max()]
        if len(older) >= 3:
            j = older
    r = (pd.to_numeric(j.Close_h, errors="coerce") /
         pd.to_numeric(j.Close_n, errors="coerce")).replace([np.inf, -np.inf], np.nan).dropna()
    if r.empty:
        return None
    med = float(r.median())
    spread = float((r.max() - r.min()) / abs(med)) if med else float("inf")
    return med, spread, len(r)


def check_overlap(hist: pd.DataFrame, new: pd.DataFrame):
    """The fetched block is deliberately started before the stored end date, so
    the two must agree on the days they share. If they do not, the incoming
    prices are on a different scale from the stored ones — which is precisely
    the v1 failure — and appending them would splice two scales together.

    No overlap at all is also a refusal, not a pass: a join that cannot be
    verified is exactly the join that must not be made silently."""
    j = hist.merge(new, on="Date", suffixes=("_h", "_n"))
    if j.empty:
        return ["fetched rows do not overlap the stored history, so the join "
                "cannot be verified"]
    r = (pd.to_numeric(j.Close_h, errors="coerce") /
         pd.to_numeric(j.Close_n, errors="coerce")).replace([np.inf, -np.inf], np.nan).dropna()
    if r.empty:
        return ["the overlap carries no usable closes"]
    off = (r - 1).abs() > 0.02
    if off.any():
        return [f"the overlap disagrees with the stored history on {int(off.sum())} of "
                f"{len(r)} shared days (median ratio {r.median():.4f}) — the incoming "
                f"prices are on a different scale"]
    return []


def merge(hist: pd.DataFrame, new: pd.DataFrame) -> pd.DataFrame:
    """New rows win on a shared date — Yahoo restates, our file should follow."""
    out = (pd.concat([hist, new], ignore_index=True)
             .drop_duplicates(subset="Date", keep="last")
             .sort_values("Date")
             .reset_index(drop=True))
    return out[COLS]


def record_actions(symbol, actions, path=None):
    """Append corporate actions that moved a symbol's stored prices to the ledger.

    This is the file HANDOVER 9.1 asked for. It has two readers:
      * FF_fundamentals_ingest_v3.py restates EPS for the split (column `applied`
        there means "applied to EPS"; this function always writes False);
      * FF_Signal_Engine_v2.py --verify, which divides the frozen reference's
        pre-ex-date prices by the factor, so the acceptance test compares like
        with like instead of failing on every split or bonus (HANDOVER 6.3).
    An action is recorded once: symbol + ex_date is the key, so re-runs are
    idempotent. Called BEFORE the prices are written, so a crash in between
    leaves a ledger line and unadjusted prices - which the next run repairs
    (it sees the split again) and which fails loudly, never quietly, until then.
    """
    path = path or CA_LEDGER
    cols = ["symbol", "ex_date", "factor", "applied"]
    old = pd.read_csv(path) if os.path.exists(path) else pd.DataFrame(columns=cols)
    have = set(zip(old.symbol, pd.to_datetime(old.ex_date).dt.strftime("%Y-%m-%d")))
    rows = []
    for d, f in actions:
        key = (symbol, pd.Timestamp(d).strftime("%Y-%m-%d"))
        if key in have:
            continue
        have.add(key)
        rows.append(dict(symbol=symbol, ex_date=key[1], factor=float(f), applied=False))
    if rows:
        out = pd.concat([old, pd.DataFrame(rows)], ignore_index=True)[cols]
        tmp = path + ".tmp"
        out.to_csv(tmp, index=False)
        os.replace(tmp, path)
    return len(rows)


def atomic_write(df: pd.DataFrame, path: str):
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
    os.close(fd)
    try:
        out = df.copy()
        if "Volume" in out.columns:      # keep volume an integer, not 1.77746e+06
            out["Volume"] = pd.array(np.round(pd.to_numeric(out.Volume, errors="coerce")),
                                     dtype="Int64")
        out.to_csv(tmp, index=False, float_format=FLOAT_FMT)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def update_one(symbol, hist, new, splits, from_date, settled_through=None,
               actions_out=None):
    """The whole decision for one symbol, as a pure function.

    hist   — what is on disk
    new    — freshly fetched rows, overlapping hist by OVERLAP_DAYS
    splits — [(ex_date, claimed_factor)] reported by the feed inside the window
    settled_through — the last date whose bar is final (see last_settled_date);
             rows after it, and corporate actions dated after it, are held back.
             None means no restriction (the offline tests).
    actions_out — optional list. Every corporate action that actually MOVED the
             stored history is appended to it as (ex_date, declared_factor). An
             action the history already reflected (it was applied by an earlier
             run and is only visible again through the ten-day overlap) is NOT
             appended: the ledger must say "this changed the stored prices",
             because the acceptance test uses it to undo exactly that change.

    Returns (frame_or_None, status, notes)
    """
    notes, applied = [], []
    moved = False          # did an action change the STORED history this run?
    if new is None or new.empty:
        return None, "no_new_data", ["feed returned nothing"]

    # 0. Drop rows the feed has not finished writing. A bar missing any of its
    #    four prices is not a price series with a hole in it — it is a bar that
    #    does not exist yet, and the only correct thing to do with it is wait.
    #    Dropping it here, before anything else looks at the block, also keeps
    #    an unsettled row from reaching merge(), where new rows win on a shared
    #    date and would overwrite a good stored one with a blank.
    price_cols = ["Open", "High", "Low", "Close"]
    complete = new[price_cols].notna().all(axis=1)
    if not complete.all():
        dropped = [str(pd.Timestamp(d).date()) for d in new.loc[~complete, "Date"]]
        notes.append(f"{len(dropped)} incomplete bar(s) dropped, not merged: "
                     + ", ".join(dropped[:5])
                     + (" …" if len(dropped) > 5 else ""))
        new = new[complete].reset_index(drop=True)
    if new.empty:
        return None, "no_new_data", notes + [
            "every fetched bar was incomplete; nothing to merge"]

    # 0b. Hold back a day that has not finished. A row dated after the last
    #     settled day is a snapshot of a session in progress: complete in all
    #     four prices, so step 0 cannot see it, and wrong. A corporate action
    #     dated after that day goes with it - its ex-date row is exactly the
    #     one being held, so it could not be verified yet and must not be
    #     quarantined for that. Both are picked up by the first run after the
    #     day settles, through the ten-day overlap.
    if settled_through is not None:
        cutoff = pd.Timestamp(settled_through).normalize()
        early = new.Date > cutoff
        if early.any():
            held = [str(pd.Timestamp(d).date()) for d in new.loc[early, "Date"]]
            notes.append(f"{len(held)} bar(s) for a day not yet settled held back, "
                         f"not merged: " + ", ".join(held[:3]))
            new = new[~early].reset_index(drop=True)
        late = [(d, f) for d, f in splits if pd.Timestamp(d).normalize() > cutoff]
        if late:
            splits = [(d, f) for d, f in splits if pd.Timestamp(d).normalize() <= cutoff]
            notes.append("corporate action dated after the last settled day held "
                         "back: " + ", ".join(f"{pd.Timestamp(d).date()} ({f:.4g})"
                                              for d, f in late))
        if new.empty:
            return None, "no_new_data", notes + ["nothing settled to merge"]

    # 1. Normalise the fetched block onto one scale — its own latest one.
    factor_product = 1.0
    unseen = []     # real-sized actions the fetched block shows no jump for
    for ex_date, claimed in sorted(splits, key=lambda z: z[0]):
        ex_date = pd.Timestamp(ex_date).normalize()
        observed = observed_ratio(new, ex_date)
        verdict, why = vet_action(claimed, observed)
        notes.append(f"{ex_date.date()}: {verdict} — {why}")
        if verdict == "quarantine":
            return None, "quarantined", notes
        if verdict == "apply":
            new = rescale_before(new, ex_date, claimed)
            applied.append((ex_date, claimed))
            factor_product *= claimed
        elif is_event(claimed) and observed is not None \
                and abs(observed - 1.0) <= FACTOR_TOL:
            # No jump inside the fetched block. Either the action never touched
            # the equity (the ZEEL class) or the feed has ALREADY put its whole
            # history on the new scale. Step 2 tells them apart.
            unseen.append((ex_date, claimed))

    # 2. Ask the overlap where the stored history sits relative to that scale.
    #    A ratio of 1 means the history is already current — which is the case
    #    when an action was applied to it before this run. A ratio equal to the
    #    actions just applied means the history predates them and must move.
    #    Anything else is a scale change nobody declared, and is not guessed at.
    ov = overlap_ratio(hist, new)
    if ov is None:
        return None, "quarantined", notes + [
            "fetched rows do not overlap the stored history, so the join cannot "
            "be verified"]
    med, spread, n = ov
    if spread > 0.02:
        return None, "quarantined", notes + [
            f"the overlap is not on one consistent scale across its {n} shared days "
            f"(spread {spread:.1%}, median ratio {med:.4f})"]
    unseen_product = float(np.prod([f for _, f in unseen])) if unseen else 1.0
    if abs(med - 1.0) <= FACTOR_TOL:
        pass                                    # history already current
    elif abs(med - factor_product) / factor_product <= FACTOR_TOL:
        hist = rescale_all(hist, med)           # history predates the action
        moved = True
        notes.append(f"history rescaled by {med:.4g} to meet the new rows")
    elif unseen and abs(med - factor_product * unseen_product) \
            / (factor_product * unseen_product) <= FACTOR_TOL:
        # The feed had already adjusted its own history for an action it
        # declares, so the block shows no jump - but the stored history sits
        # off by exactly that declared factor. Two independent measures agree:
        # the feed's claim and the gap between the feed and us. That is a real
        # equity action, so the stored history moves onto the new scale.
        #
        # The non-equity case cannot pass here. ZEEL's 21:1 bonus preference
        # shares never moved the price, so its overlap ratio stays 1 and the
        # first branch above takes it, unchanged. And a gap the claim does not
        # explain still quarantines below.
        hist = rescale_all(hist, med)
        moved = True
        for d, f in unseen:
            applied.append((d, f))
        notes.append(f"feed had already adjusted for "
                     + ", ".join(f"{d.date()} (factor {f:.4g})" for d, f in unseen)
                     + f"; history rescaled by {med:.4g} to meet it")
    else:
        return None, "quarantined", notes + [
            f"the overlap says the stored history is {med:.4f}x the incoming prices, "
            f"which no declared action explains (actions applied: {factor_product:.4g})"]

    joined = merge(hist, new)
    problems = check_frame(joined) + check_join(joined, pd.Timestamp(from_date), applied)
    if problems:
        return None, "quarantined", notes + problems

    if moved and actions_out is not None:
        actions_out.extend(applied)
    gained = len(joined) - len(hist)
    notes.append(f"{gained} new rows"
                 + (f", {len(applied)} corporate action(s) accepted" if applied else ""))
    return joined, "ok", notes


# --------------------------------------------------------------------------
# network side — isolated so the logic above stays testable
# --------------------------------------------------------------------------

def yahoo_fetch(symbol, start, end):
    import yfinance as yf
    t = yf.Ticker(f"{symbol}.NS")
    df = t.history(start=start.isoformat(), end=(end + timedelta(days=1)).isoformat(),
                   auto_adjust=False, actions=True)
    if df is None or df.empty:
        return pd.DataFrame(columns=COLS), []
    df = df.reset_index()
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = [c[0] for c in df.columns]
    df["Date"] = pd.to_datetime(df["Date"]).dt.tz_localize(None).dt.normalize()
    out = df[["Date", "Open", "High", "Low", "Close", "Volume"]].copy()

    splits = []
    if "Stock Splits" in df.columns:
        s = df[df["Stock Splits"].fillna(0) != 0]
        for _, r in s.iterrows():
            f = float(r["Stock Splits"])
            if f > 0:
                # yfinance reports 5.0 for a 1->5 split, i.e. the price divides by 5
                splits.append((r["Date"], f))
    return out, splits


# --------------------------------------------------------------------------

def run(symbols=None, dry_run=False):
    now_ist = datetime.now(IST)
    today = now_ist.date()
    settled_through = last_settled_date(now_ist)
    print(f"clock {now_ist:%Y-%m-%d %H:%M} IST; bars are trusted through "
          f"{settled_through}")
    files = sorted(f for f in os.listdir(OHLC_DIR) if f.endswith(".csv"))
    if symbols:
        want = set(symbols)
        files = [f for f in files if f[:-4] in want]

    report, quarantined = {}, []
    for i, fname in enumerate(files, 1):
        sym = fname[:-4]
        path = os.path.join(OHLC_DIR, fname)
        hist = pd.read_csv(path, parse_dates=["Date"])
        for c in COLS:
            if c not in hist.columns: hist[c] = np.nan
        hist = hist[COLS].sort_values("Date").reset_index(drop=True)
        if hist.empty:
            report[sym] = dict(status="empty_file", notes=[])
            continue

        # No "already up to date" shortcut. The newest stored bar must always be
        # re-fetched: if it was ever captured unfinished, this is the run that
        # replaces it with the settled one. A re-run is idempotent.
        last = hist.Date.max().date()
        from_date = last - timedelta(days=OVERLAP_DAYS)

        try:
            new, splits = yahoo_fetch(sym, from_date, today)
        except Exception as e:
            report[sym] = dict(status="fetch_failed", notes=[f"{type(e).__name__}: {e}"])
            time.sleep(REQUEST_DELAY)
            continue

        acts = []
        frame, status, notes = update_one(sym, hist, new, splits, last, settled_through,
                                          actions_out=acts)
        report[sym] = dict(status=status, notes=notes)
        if status == "quarantined":
            quarantined.append(sym)
            print(f"[{i}/{len(files)}] {sym}: QUARANTINED — {'; '.join(notes)}")
        elif status == "ok":
            if not dry_run:
                if acts:
                    record_actions(sym, acts)
                    print(f"    corporate action recorded in {CA_LEDGER}: "
                          + ", ".join(f"{pd.Timestamp(d).date()} x{f:g}" for d, f in acts))
                atomic_write(frame, path)
            print(f"[{i}/{len(files)}] {sym}: {notes[-1]}")
        time.sleep(REQUEST_DELAY)

    counts = {}
    for v in report.values():
        counts[v["status"]] = counts.get(v["status"], 0) + 1
    print("\n" + "=" * 60)
    for k, v in sorted(counts.items()):
        print(f"  {k:15} {v}")
    if not dry_run:
        json.dump(report, open(REPORT, "w"), indent=1, default=str)
        open(QUARANTINE, "w").write("\n".join(quarantined))
    if quarantined:
        print(f"\n{len(quarantined)} symbol(s) quarantined and left untouched on disk:")
        print("  " + ", ".join(quarantined[:30]))
        print("Their stored prices are unchanged, so nothing wrong was written; they "
              "are simply a day behind until the cause is understood.")
    # A single odd symbol must not stop the other 750 from updating: its own
    # prices were left alone, so nothing bad is published either way. A large
    # number of them is different — that is the feed or this script misbehaving,
    # and the run should stop rather than quietly freeze half the universe.
    limit = max(5, int(0.02 * max(len(files), 1)))
    if len(quarantined) > limit:
        print(f"\nFAILING THE RUN: {len(quarantined)} quarantined, above the "
              f"tolerance of {limit}. This is not a handful of corporate actions.")
        return 1
    return 0


# --------------------------------------------------------------------------
# self-test — no network. Proves the acceptance criterion for this phase:
# "a simulated split produces no signal".
# --------------------------------------------------------------------------

def selftest():
    rng = pd.bdate_range("2026-01-01", periods=120)
    base = pd.DataFrame({
        "Date": rng,
        "Open": 100.0, "High": 101.0, "Low": 99.0, "Close": 100.0,
        "Volume": 1000.0,
    })
    hist = base.iloc[:100].copy()
    ok = True

    def report(name, passed, detail=""):
        nonlocal ok
        ok &= passed
        print(f"  {'PASS' if passed else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""))

    # 1. a genuine 1->5 split: feed says 5.0 and the price actually divides by 5
    new = base.iloc[95:].copy()
    ex = rng[100]
    for c in ("Open", "High", "Low", "Close"):
        new.loc[new.Date >= ex, c] = new.loc[new.Date >= ex, c] / 5.0
    new.loc[new.Date < ex, :] = new.loc[new.Date < ex, :]
    frame, status, notes = update_one("T", hist, new, [(ex, 5.0)], hist.Date.max())
    passed = status == "ok"
    if passed:
        r = frame.set_index("Date").Close
        drop = 1 - r.min() / r.cummax().max()
        passed = drop < 0.05          # the whole series is flat at 20 after rescaling
        report("genuine split: history rescaled, no artificial drop",
               passed, f"max drawdown {drop:.2%}")
    else:
        report("genuine split: history rescaled, no artificial drop", False, status)

    # 1b. the v1 behaviour, for contrast: append without rescaling
    naive = merge(hist, new)
    naive_drop = 1 - naive.Close.min() / naive.Close.cummax().max()
    report("v1 behaviour reproduces the bug (control)", naive_drop > 0.60,
           f"drawdown {naive_drop:.2%} — this is the false 40%-below-high signal")

    # 2. the ZEEL case: a factor is claimed but the price ignored it
    flat = base.iloc[95:].copy()
    frame2, status2, notes2 = update_one("Z", hist, flat, [(ex, 22.0)], hist.Date.max())
    passed = status2 == "ok" and "NOT applied" in " ".join(notes2)
    report("non-equity bonus refused (ZEEL / DRREDDY / TVSMOTOR class)", passed,
           notes2[0] if notes2 else "")
    if frame2 is not None:
        d = 1 - frame2.Close.min() / frame2.Close.cummax().max()
        report("  ... and the series stays continuous", d < 0.05, f"drawdown {d:.2%}")

    # 3. a cliff nobody declared at all
    silent = base.iloc[95:].copy()
    for c in ("Open", "High", "Low", "Close"):
        silent.loc[silent.Date >= ex, c] = silent.loc[silent.Date >= ex, c] / 3.0
    _, status3, notes3 = update_one("S", hist, silent, [], hist.Date.max())
    report("undeclared cliff is quarantined, not published", status3 == "quarantined",
           notes3[-1] if notes3 else "")

    # 4. a claimed factor that matches neither the price nor 1.0
    _, status4, _ = update_one("M", hist, silent, [(ex, 5.0)], hist.Date.max())
    report("factor disagreeing with the price is quarantined", status4 == "quarantined")

    # 5. structural gates
    broken = base.iloc[95:].copy(); broken.loc[broken.index[-1], "Close"] = -1
    _, status5, _ = update_one("B", hist, broken, [], hist.Date.max())
    report("negative price is quarantined", status5 == "quarantined")

    # 6. an ordinary quiet day changes nothing
    quiet = base.iloc[95:].copy()
    frame6, status6, _ = update_one("Q", hist, quiet, [], hist.Date.max())
    report("ordinary update appends cleanly", status6 == "ok" and len(frame6) == 120)

    # 6b. the split is already applied to our history but the unadjusted feed
    #     still serves pre-split prices for the overlap days. This is the real
    #     KIRLPNU / TDPOWERSYS case, and the first version of this file failed
    #     it — it compared across hist and new, read the true 2:1 split as a
    #     non-event, and then quarantined on the scale difference it had just
    #     created.
    done = rescale_all(base.iloc[:100].copy(), 5.0)      # history already post-split
    feed = base.iloc[95:].copy()                          # feed still pre-split
    for c in ("Open", "High", "Low", "Close"):
        feed.loc[feed.Date >= ex, c] = feed.loc[feed.Date >= ex, c] / 5.0
    frame6b, status6b, notes6b = update_one("K", done, feed, [(ex, 5.0)], done.Date.max())
    passed = status6b == "ok"
    if passed:
        d = 1 - frame6b.Close.min() / frame6b.Close.cummax().max()
        passed = d < 0.05
        report("split already in our history, feed still pre-split", passed,
               f"drawdown {d:.2%}")
    else:
        report("split already in our history, feed still pre-split", False,
               notes6b[-1] if notes6b else status6b)

    # 7. the feed silently restates the whole series onto another scale
    shifted = base.iloc[95:].copy()
    for c in ("Open", "High", "Low", "Close"):
        shifted[c] = shifted[c] / 1.5
    _, status7, notes7 = update_one("R", hist, shifted, [], hist.Date.max())
    report("a scale shift with no declared action is quarantined",
           status7 == "quarantined", notes7[-1] if notes7 else "")

    # 8. a gap so long the fetch does not reach back to the stored history
    gap = base.iloc[110:].copy()
    _, status8, notes8 = update_one("G", hist, gap, [], hist.Date.max())
    report("an unverifiable join (no overlap) is quarantined",
           status8 == "quarantined", notes8[-1] if notes8 else "")

    # 9. the 28 September 2026 case: the newest bar has not settled yet, so one
    #    of its four prices is still null. It must be dropped and the rest of
    #    the block applied normally — not merged and then caught by the gate,
    #    which took the whole pipeline down over a bar that was simply early.
    unsettled = base.iloc[95:].copy()
    unsettled.loc[unsettled.index[-1], "Open"] = np.nan
    frame9, status9, notes9 = update_one("U", hist, unsettled, [], hist.Date.max())
    passed = (status9 == "ok" and frame9 is not None and len(frame9) == 119
              and not frame9[["Open", "High", "Low", "Close"]].isna().any().any())
    report("an unsettled newest bar is dropped, the rest still applies",
           passed, (notes9[0] if notes9 else status9))

    # 9b. the same row on a date we already hold. merge() lets new rows win, so
    #     an unsettled bar would otherwise blank out a good stored price.
    stale = base.iloc[95:].copy()
    stale.loc[stale.index[2], "Close"] = np.nan          # a date inside hist
    frame9b, status9b, _ = update_one("V", hist, stale, [], hist.Date.max())
    passed = (status9b == "ok" and frame9b is not None and len(frame9b) == 120
              and not frame9b[["Open", "High", "Low", "Close"]].isna().any().any())
    report("an incomplete row never overwrites a good stored one", passed,
           status9b if not passed else "")

    # 10. if the feed hands back nothing but incomplete bars, that is an absence
    #     of data, not corruption: report it and leave the file alone.
    allbad = base.iloc[95:].copy()
    allbad["Low"] = np.nan
    frame10, status10, notes10 = update_one("N", hist, allbad, [], hist.Date.max())
    report("a block of only incomplete bars is no_new_data, not quarantine",
           status10 == "no_new_data" and frame10 is None,
           notes10[-1] if notes10 else status10)

    # 11. the gate is still the backstop — and now it says what it saw.
    holed = base.copy()
    holed.loc[holed.index[50], "High"] = np.nan
    msg = " ".join(check_frame(holed))
    passed = ("1 NaN prices" in msg and "High" in msg
              and str(holed.Date.iloc[50].date()) in msg)
    report("the NaN gate names the date and the column", passed, msg)

    # 12. the CCAVENUE case, 13 October 2026: a 10:1 consolidation the feed
    #     reports as 0.1 and has ALREADY applied to its whole history, so the
    #     fetched block shows no jump while our stored rows sit at 0.1x.
    def flat_dd(f):
        return 1 - f.Close.min() / f.Close.cummax().max()

    pre_c = base.iloc[95:].copy()
    for c in ("Open", "High", "Low", "Close"):
        pre_c[c] = pre_c[c] * 10.0
    frame12, status12, notes12 = update_one("C", hist, pre_c, [(ex, 0.1)], hist.Date.max())
    passed = (status12 == "ok" and frame12 is not None and flat_dd(frame12) < 0.05
              and abs(frame12.Close.iloc[0] - 1000.0) < 1e-6
              and abs(frame12.Volume.iloc[0] - 100.0) < 1e-6)
    report("consolidation already in the feed: history moves x10, no cliff", passed,
           notes12[-2] if status12 == "ok" and len(notes12) > 1
           else (notes12[-1] if notes12 else status12))

    # 13. the same, the other way: a 1->5 split the feed has already applied.
    pre_s = rescale_all(base.iloc[95:].copy(), 5.0)
    frame13, status13, notes13 = update_one("P", hist, pre_s, [(ex, 5.0)], hist.Date.max())
    passed = (status13 == "ok" and frame13 is not None and flat_dd(frame13) < 0.05
              and abs(frame13.Close.iloc[0] - 20.0) < 1e-6)
    report("split already in the feed: history moves /5, no cliff", passed,
           notes13[-1] if notes13 else status13)

    # 14. a consolidation the feed has NOT pre-adjusted: the x10 jump sits
    #     inside the fetched block and is applied the ordinary way.
    raw_c = base.iloc[95:].copy()
    for c in ("Open", "High", "Low", "Close"):
        raw_c.loc[raw_c.Date >= ex, c] = raw_c.loc[raw_c.Date >= ex, c] * 10.0
    frame14, status14, notes14 = update_one("D", hist, raw_c, [(ex, 0.1)], hist.Date.max())
    passed = (status14 == "ok" and frame14 is not None and flat_dd(frame14) < 0.05
              and abs(frame14.Close.iloc[0] - 1000.0) < 1e-6)
    report("unadjusted consolidation: jump applied, no false 90% drop", passed,
           notes14[-1] if notes14 else status14)

    # 15. a consolidation already applied to OUR history on an earlier run, the
    #     feed still repeating the claim inside the window: leave it alone.
    done_c = rescale_all(base.iloc[:100].copy(), 0.1)
    frame15, status15, notes15 = update_one("E", done_c, pre_c, [(ex, 0.1)],
                                            done_c.Date.max())
    passed = (status15 == "ok" and frame15 is not None and flat_dd(frame15) < 0.05
              and abs(frame15.Close.iloc[0] - 1000.0) < 1e-6)
    report("consolidation already in our history is not applied twice", passed,
           notes15[-1] if notes15 else status15)

    # 16. a declared action the overlap does NOT bear out still quarantines:
    #     the feed claims 0.1 but our history sits at 0.5x, not 0.1x.
    odd = base.iloc[95:].copy()
    for c in ("Open", "High", "Low", "Close"):
        odd[c] = odd[c] * 2.0
    _, status16, notes16 = update_one("F", hist, odd, [(ex, 0.1)], hist.Date.max())
    report("a gap the declared action does not explain is quarantined",
           status16 == "quarantined", notes16[-1] if notes16 else status16)

    # 17. the ZEEL guard survives the new branch: a large claimed factor, no
    #     price move anywhere, history already current -> ignored, not applied.
    frame17, status17, notes17 = update_one("Z2", hist, base.iloc[95:].copy(),
                                            [(ex, 22.0)], hist.Date.max())
    passed = (status17 == "ok" and frame17 is not None
              and abs(frame17.Close.iloc[0] - 100.0) < 1e-6
              and "corporate action" not in notes17[-1])
    report("non-equity bonus still not applied after the change", passed,
           notes17[-1] if notes17 else status17)

    # 18. THE 1 DECEMBER 2026 INCIDENT. The newest stored bar was written before
    #     its day finished, so it sits 3% off the settled one. The next run must
    #     replace it, not quarantine the symbol on it - and must not leave it
    #     behind for every later run to trip over.
    early_hist = base.iloc[:100].copy()
    for c in ("Open", "High", "Low", "Close"):
        early_hist.loc[early_hist.index[-1], c] = early_hist.loc[early_hist.index[-1], c] * 0.97
    nxt_day = base.iloc[95:101].copy()                    # settled bars + one new day
    ctl = overlap_ratio(early_hist, nxt_day, skip_newest=False)
    report("control: counting the newest stored bar reproduces the old refusal",
           ctl is not None and ctl[1] > 0.02, f"spread {ctl[1]:.1%}" if ctl else "")
    frame18, status18, notes18 = update_one("I", early_hist, nxt_day, [], early_hist.Date.max())
    passed = (status18 == "ok" and frame18 is not None and len(frame18) == 101
              and abs(float(frame18.loc[frame18.Date == early_hist.Date.max(), "Close"].iloc[0])
                      - 100.0) < 1e-9)
    report("an unfinished newest stored bar is replaced by the settled one", passed,
           notes18[-1] if notes18 else status18)

    # 19. ...but the allowance is for that one row only. An OLDER shared day that
    #     disagrees is still a scale problem and still quarantines.
    older_off = base.iloc[:100].copy()
    for c in ("Open", "High", "Low", "Close"):
        older_off.loc[older_off.index[-3], c] = older_off.loc[older_off.index[-3], c] * 0.97
    _, status19, notes19 = update_one("O", older_off, nxt_day, [], older_off.Date.max())
    report("an older shared day that disagrees is still quarantined",
           status19 == "quarantined", notes19[-1] if notes19 else status19)

    # 20. a day that has not finished is held back, not merged.
    session = base.iloc[95:].copy()                        # last row = "today"
    cutoff = rng[118]
    frame20, status20, notes20 = update_one("H", hist, session, [], hist.Date.max(), cutoff)
    passed = (status20 == "ok" and frame20 is not None and len(frame20) == 119
              and frame20.Date.max() == cutoff and "not yet settled" in " ".join(notes20))
    report("a bar for a day still in progress is held back, not merged", passed,
           notes20[0] if notes20 else status20)

    # 21. a corporate action dated on that unfinished day goes with it: held,
    #     not quarantined for want of a post-ex-date row to verify against.
    split_day = base.iloc[95:].copy()
    for c in ("Open", "High", "Low", "Close"):
        split_day.loc[split_day.Date == rng[119], c] = split_day.loc[split_day.Date == rng[119], c] / 5.0
    frame21, status21, notes21 = update_one("X", hist, split_day, [(rng[119], 5.0)],
                                            hist.Date.max(), cutoff)
    passed = (status21 == "ok" and frame21 is not None and len(frame21) == 119
              and flat_dd(frame21) < 0.05 and "held back" in " ".join(notes21))
    report("an action dated on the unfinished day is held back with it", passed,
           " | ".join(notes21)[:110] if notes21 else status21)

    # 22. everything fetched is beyond the settled day -> nothing to do, no error.
    only_today = base.iloc[119:120].copy()
    frame22, status22, _ = update_one("W", hist, only_today, [], hist.Date.max(), cutoff)
    report("a block holding only unfinished days is no_new_data, not quarantine",
           status22 == "no_new_data" and frame22 is None, status22)

    # 23. the clock rule, in IST: before 17:00 yesterday's bar is the last one
    #     that counts; from 17:00 the day's own bar does.
    ist = lambda y, mo, d, h, mi: datetime(y, mo, d, h, mi, tzinfo=IST)
    checks = [
        (ist(2026, 12, 1, 9, 37),  date(2026, 11, 30)),    # the incident: market open
        (ist(2026, 12, 1, 16, 59), date(2026, 11, 30)),
        (ist(2026, 12, 1, 17, 0),  date(2026, 12, 1)),
        (ist(2026, 12, 1, 19, 0),  date(2026, 12, 1)),     # the scheduled time
        (ist(2026, 12, 2, 3, 30),  date(2026, 12, 1)),     # a delayed overnight run
    ]
    passed = all(last_settled_date(t) == want for t, want in checks)
    report("the settle clock: 09:37 holds the day back, 19:00 and 03:30 next day do not",
           passed, ", ".join(f"{t:%d %H:%M}->{last_settled_date(t)}" for t, _ in checks[:3]))

    # 24-27. The corporate-action ledger (HANDOVER 9.1). The acceptance test
    #        undoes whatever is written here, so what is written must be exactly
    #        "an action that moved the stored prices" - no more, no less.
    ex = rng[100]
    gsplit = base.iloc[95:].copy()
    for c in ("Open", "High", "Low", "Close"):
        gsplit.loc[gsplit.Date >= ex, c] = gsplit.loc[gsplit.Date >= ex, c] / 5.0
    acts = []
    _, st24, _ = update_one("T", hist, gsplit, [(ex, 5.0)], hist.Date.max(), actions_out=acts)
    report("a genuine split that rescaled the history is reported for the ledger",
           st24 == "ok" and len(acts) == 1 and acts[0][1] == 5.0, str(acts))

    acts = []
    done = rescale_all(base.iloc[:100].copy(), 5.0)
    _, st25, _ = update_one("K", done, gsplit, [(ex, 5.0)], done.Date.max(), actions_out=acts)
    report("a split the history ALREADY reflects is NOT reported (it changed nothing)",
           st25 == "ok" and acts == [], str(acts))

    acts = []
    flat = base.iloc[95:].copy()                       # ZEEL: factor claimed, price ignored
    update_one("Z", hist, flat, [(ex, 22.0)], hist.Date.max(), actions_out=acts)
    report("a refused non-equity action is never reported", acts == [], str(acts))

    import tempfile as _tf
    with _tf.TemporaryDirectory() as td:
        ledger = os.path.join(td, "corporate_actions.csv")
        n1 = record_actions("TECHM", [(pd.Timestamp("2026-11-30"), 2.0)], ledger)
        n2 = record_actions("TECHM", [(pd.Timestamp("2026-11-30"), 2.0)], ledger)   # re-run
        n3 = record_actions("XYZ", [(pd.Timestamp("2026-12-02"), 0.1)], ledger)      # consolidation
        led = pd.read_csv(ledger)
        passed = (n1 == 1 and n2 == 0 and n3 == 1 and len(led) == 2
                  and list(led.columns) == ["symbol", "ex_date", "factor", "applied"]
                  and not led.applied.any() and led.ex_date.iloc[0] == "2026-11-30")
        report("ledger: one line per symbol+ex-date, idempotent, format the ingest reads",
               passed, f"{n1},{n2},{n3} rows={len(led)}")

    print("\n" +("ALL CHECKS PASSED" if ok else "SOME CHECKS FAILED"))
    return 0 if ok else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--symbols", default=None, help="comma-separated subset")
    a = ap.parse_args()
    if a.selftest:
        sys.exit(selftest())
    syms = [s.strip() for s in a.symbols.split(",")] if a.symbols else None
    sys.exit(run(symbols=syms, dry_run=a.dry_run))
