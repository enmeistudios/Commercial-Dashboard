"""
build_membership_dashboard_data.py

Rebuilt approach (replaces the old current-status-report-based version):

Pulls `membership_instances` directly -- this resource has real
`start_date`, `cancellation_datetime`, `freeze_datetime`, and
`freeze_reactivation_datetime` fields per membership, going back to
whenever each one actually happened. This means we can RECONSTRUCT full
historical weekly trends (active/frozen/new/cancelled counts + revenue)
from real dates, rather than accumulating one snapshot per week forever.

Every run of this script recomputes everything from scratch and
OVERWRITES the sheet tabs below -- there's no fragile accumulated data
to lose, since real history is always fully reconstructable from source.

Writes three tabs:
  - Membership_Live_Status   -- current granular status right now
                                 (active/frozen/cancelled/terminated/
                                 payment_failure/ding_failure/done/
                                 pending_customer_activation/
                                 pending_start_date/converted), plus
                                 cancelled-within-window counts using
                                 the real cancellation_datetime.
  - Membership_History       -- full weekly reconstruction from the
                                 earliest real start_date to today.
  - Membership_Customer_Log  -- one row per membership instance, with
                                 customer_id + membership_id (IDs only,
                                 NOT PII) for future individual-level
                                 lifecycle analysis. Same principle to
                                 reuse when building Intro Offers.

Exclusions (confirmed with the business, applied everywhere):
  - "1 Week Unlimited" -- technically an intro offer, not a membership.
    NOTE: Mariana Tek's own `is_intro_offer` flag does NOT reliably mark
    this membership type as an intro offer (confirmed by inspecting real
    data) -- so we exclude it by NAME, not by that flag.
  - "Recovery" (Compression Boots) -- a client perk, not a sold membership.
  - "Summer Strong" -- a fixed 2-week promo (~4 weeks/year availability),
    not a recurring membership commitment. Confirmed with Remy: counting
    it as a normal membership would create a guaranteed "cancellation"
    for every single signup exactly 2 weeks later (100% of the time, by
    design), which would inflate churn rate and pollute cancellation-
    reason stats with an event that has nothing to do with real
    dissatisfaction. It would also produce a temporary spike-then-crash
    in active members/MRR that misrepresents the health of the actual
    recurring membership base. Tracked instead as a third intro-offer
    product (see build_intro_offers_dashboard_data.py's Summer Strong
    section) -- same treatment as 1 Week Unlimited, for the same reason.

Tier classification: keyword-based, confirmed against the real
membership_name values in this table (see classify_tier below).

Currency: all amounts are GBP.

Required environment variables:
    MARIANA_API_KEY
    MARIANA_BASE_URL
    GOOGLE_SERVICE_ACCOUNT_JSON -- full contents of the service account
                                    JSON key file, as a single string
"""

import os
import sys
import json
import time
import requests
import numpy as np
import pandas as pd
from pathlib import Path

import gspread
from google.oauth2.service_account import Credentials

sys.path.insert(0, str(Path(__file__).parent.parent))
from config import DASHBOARD_SHEET_ID, TAB_LIVE_STATUS, TAB_HISTORY, TAB_CUSTOMER_LOG, TAB_AGE_PYRAMID, TAB_MEMBERSHIP_DAILY

BASE_URL = os.environ.get("MARIANA_BASE_URL", "https://enmei.marianatek.com/api")
HEADERS = {"Authorization": f"Bearer {os.environ['MARIANA_API_KEY']}"}
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

# Membership types that are NOT real memberships -- excluded everywhere.
EXCLUDED_NAME_KEYWORDS = ["1 week unlimited", "recovery", "summer strong", "winter strong"]

# Exact-name matches (lowercase) for the short-term/promo Unlimited tier.
# NOTE: "summer strong" deliberately NOT included here -- it's excluded
# entirely above, before classification ever runs, so it never reaches
# this set. Left out rather than left in as dead code, to avoid a future
# reader wondering why it's classified into a tier it's never actually
# retained for.
PROMO_UNLIMITED_NAMES = {
    "2 week unlimited", "one month unlimited", "spring sale - unlimited monthly",
}


def classify_tier(name):
    name_lower = (name or "").lower()

    if name_lower in PROMO_UNLIMITED_NAMES:
        return "Promo/Short-term Unlimited"

    if any(kw in name_lower for kw in ["influencer", "fitness instructor", "student/healthcare/teacher", "neighbours"]):
        return "Reduced Price"

    if "12 monthly" in name_lower or "12 classes" in name_lower:
        return "12 Classes"

    if "8 monthly" in name_lower:
        return "8 Classes"

    if "4 monthly" in name_lower:
        return "4 Classes"

    if any(kw in name_lower for kw in ["unlimited", "founding membership", "all access", "chelsea access", "marylebone access"]):
        return "Unlimited"

    return "Other/Unclassified"


# Cancellation reasons that mean "customer stayed, just changed something"
# -- NOT real churn. Confirmed by inspecting real tight-gap cancel->new
# pairs together with the business (see script history / conversation).
SWITCH_REASONS = {"upgrade", "downgrade", "new_home_studio"}

# How close a cancellation and a new membership start have to be (in days,
# either direction) to be considered "the same customer continuing" rather
# than a real gap/departure.
SWITCH_GAP_DAYS = 3

# ---- What counts as an ONGOING member (owner-approved, Nov 2026) ----------------------------------------------
# Until this change a membership was "ongoing" until `cancellation_datetime` was set, and `status` was ignored.
# Memberships that ENDED as done / terminated / converted can have a blank cancellation date, so they stayed
# "ongoing" forever (the dashboard showed 174 for a studio whose raw count was ~150). The rule is now status-aware.
#
#   * An ACTIVE MEMBER right now has one of these statuses (frozen, payment/ding failure and pending included):
ACTIVE_STATUSES = {"active", "frozen", "payment_failure", "ding_failure",
                   "pending_customer_activation", "pending_start_date"}
#   * These statuses are NOT active members (the membership has ended):
ENDED_STATUSES = {"cancelled", "terminated", "done", "converted"}
#   * Pending memberships often have no start date yet (or one in the future): they count from their purchase date.
PENDING_STATUSES = {"pending_customer_activation", "pending_start_date"}
#   * Any other status (e.g. pending_bank_authorization -- not yet decided with the owner) falls back to the OLD
#     date-based rule and is reported in the log, so nothing changes silently for it.
#   * When an ENDED membership has no cancellation date, its end is the first populated of these fields.
END_DATE_FALLBACK_COLUMNS = ["calculated_end_datetime", "scheduled_end_datetime", "end_date"]

# Reasons that represent genuine, controllable churn (the business could
# potentially act on these) vs uncontrollable churn, for the
# Controllable/Uncontrollable split. "other" (once cleaned of renewal
# artifacts) is treated as controllable-unknown.
CONTROLLABLE_REASONS = {"cost", "other"}
UNCONTROLLABLE_REASONS = {"moving", "injury"}


def detect_switches(df):
    """
    Identify cancel->new pairs that represent the SAME customer continuing
    (an upgrade, downgrade, studio switch, or -- most commonly -- a
    renewal artifact from a period when some memberships didn't
    auto-renew and got manually restarted under the same plan).

    Returns two sets of membership `id`s:
      - switch_old_ids: cancelled memberships that should NOT count as
        real churn
      - switch_new_ids: new memberships that should NOT count as a real
        new signup (since the customer didn't actually leave and come
        back, they never left)
    """
    cancelled = df[df["cancellation_datetime"].notna()][
        ["id", "user_id", "membership_name", "cancellation_datetime", "cancellation_reason"]
    ].copy()
    started = df[["id", "user_id", "membership_name", "start_date"]].copy()

    pairs = cancelled.merge(started, on="user_id", suffixes=("_old", "_new"))
    pairs = pairs[pairs["id_old"] != pairs["id_new"]]
    pairs["gap_days"] = (pairs["start_date"] - pairs["cancellation_datetime"]).dt.total_seconds() / 86400
    close = pairs[pairs["gap_days"].abs() <= SWITCH_GAP_DAYS].copy()

    is_switch_reason = close["cancellation_reason"].isin(SWITCH_REASONS)
    is_renewal_artifact = (
        (close["cancellation_reason"].isna() | (close["cancellation_reason"] == "other"))
        & (close["membership_name_old"] == close["membership_name_new"])
    )
    close["is_switch"] = is_switch_reason | is_renewal_artifact
    close = close[close["is_switch"]]

    # If a cancellation matches multiple candidate new starts (or vice
    # versa), keep only the closest-in-time match per side
    close["abs_gap"] = close["gap_days"].abs()
    best_old = close.sort_values("abs_gap").drop_duplicates("id_old")
    best_new = close.sort_values("abs_gap").drop_duplicates("id_new")

    switch_old_ids = set(best_old["id_old"])
    switch_new_ids = set(best_new["id_new"])
    print(f"Switch/renewal detection: {len(switch_old_ids)} cancellations and "
          f"{len(switch_new_ids)} new starts reclassified as NOT real churn/signups")

    return switch_old_ids, switch_new_ids


def get_all_with_relationships(resource, page_size=100, filters=None, max_retries=4):
    """Pull every page of a resource, keeping relationship IDs (not just attributes).
    Retries transient network errors (connection drops, SSL hiccups) with
    exponential backoff, since these are common on CI runners mid-pull."""
    all_records = []
    page = 1
    while True:
        params = {"page": page, "page_size": page_size}
        if filters:
            params.update(filters)

        payload = None
        for attempt in range(max_retries):
            try:
                resp = requests.get(f"{BASE_URL}/{resource}", headers=HEADERS, params=params, timeout=30)
                resp.raise_for_status()
                payload = resp.json()
                break
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout, OSError) as e:
                wait = 2 ** attempt
                print(f"[{resource}] page {page}: network error ({e}), retrying in {wait}s...")
                time.sleep(wait)

        if payload is None:
            raise RuntimeError(f"Failed to fetch page {page} of {resource} after {max_retries} attempts")

        for record in payload["data"]:
            row = {"id": record["id"], **record["attributes"]}
            rels = record.get("relationships", {})
            for rel_name, rel_data in rels.items():
                data = rel_data.get("data")
                if isinstance(data, list):
                    row[f"{rel_name}_ids"] = [d["id"] for d in data]
                elif isinstance(data, dict):
                    row[f"{rel_name}_id"] = data["id"]
                else:
                    row[f"{rel_name}_id"] = None
            all_records.append(row)

        total_pages = payload["meta"]["pagination"]["pages"]
        print(f"[{resource}] page {page} of {total_pages}")
        if page >= total_pages:
            break
        page += 1

    return pd.DataFrame(all_records)


def pull_and_clean():
    """Pull membership_instances + locations, join, exclude non-memberships, classify tier."""
    print("Pulling membership_instances...")
    instances_df = get_all_with_relationships("membership_instances")
    print(f"membership_instances: {instances_df.shape}")

    print("Pulling locations (for studio names)...")
    locations_df = get_all_with_relationships("locations")
    loc_map = dict(zip(locations_df["id"].astype(str), locations_df["name"]))

    df = instances_df.copy()
    df["studio"] = df["purchase_location_id"].astype(str).map(loc_map)

    # Exclude non-memberships by name (NOT relying on is_intro_offer -- see
    # module docstring for why)
    name_lower = df["membership_name"].str.lower().fillna("")
    excluded_mask = name_lower.apply(lambda n: any(kw in n for kw in EXCLUDED_NAME_KEYWORDS))
    print(f"Excluding {excluded_mask.sum()} rows matching {EXCLUDED_NAME_KEYWORDS}")
    df = df[~excluded_mask].copy()

    df["tier"] = df["membership_name"].apply(classify_tier)

    unclassified = (df["tier"] == "Other/Unclassified").sum()
    if unclassified > 0:
        print(f"WARNING: {unclassified} rows classified as 'Other/Unclassified' -- "
              f"check membership_name values: "
              f"{df[df['tier'] == 'Other/Unclassified']['membership_name'].unique().tolist()}")

    for col in ["start_date", "purchase_date", "cancellation_datetime",
                "freeze_datetime", "freeze_reactivation_datetime"]:
        df[col] = pd.to_datetime(df[col], utc=True, format="ISO8601", errors="coerce")
    df = derive_membership_dates(df)     # effective_start / effective_end / is_active_member: the ONE ongoing rule

    df["renewal_rate"] = pd.to_numeric(df["renewal_rate"], errors="coerce").fillna(0)

    switch_old_ids, switch_new_ids = detect_switches(df)
    df["is_switch_cancellation"] = df["id"].isin(switch_old_ids)
    df["is_switch_new"] = df["id"].isin(switch_new_ids)

    return df


def derive_membership_dates(df, now=None):
    """Adds the three fields every builder uses, so "ongoing" is decided in exactly ONE place:

      effective_start  -- start_date; for PENDING memberships with no start date (or one in the future) the purchase date.
      effective_end    -- when the membership stopped being ongoing (blank = still ongoing):
                            ACTIVE statuses  -> no end (status says they are members; any cancellation date is ignored)
                            ENDED statuses   -> cancellation_datetime if present, otherwise the first populated of
                                                calculated_end_datetime / scheduled_end_datetime / end_date;
                                                with none of those the end is unknown, so the membership is treated as
                                                never ongoing in the history (the live count is status-based and unaffected)
                            other statuses   -> cancellation_datetime (the previous rule)
      is_active_member -- the live definition: status is one of ACTIVE_STATUSES.

    cancellation_datetime stays the basis of churn (cancelled_count) and switch detection: an end date derived here
    never counts as a cancellation. `new_count` also still uses the real start_date."""
    now = now if now is not None else pd.Timestamp.now(tz="utc")
    status = df["status"].fillna("").astype(str)
    for c in END_DATE_FALLBACK_COLUMNS + ["purchase_date"]:
        if c not in df.columns:
            df[c] = pd.NaT
        df[c] = pd.to_datetime(df[c], utc=True, format="ISO8601", errors="coerce")
    is_active = status.isin(ACTIVE_STATUSES)
    is_ended = status.isin(ENDED_STATUSES)

    start = df["start_date"]
    use_purchase = status.isin(PENDING_STATUSES) & df["purchase_date"].notna() & (start.isna() | (start > now))
    df["effective_start"] = start.where(~use_purchase, df["purchase_date"])

    alt_end = df[END_DATE_FALLBACK_COLUMNS[0]]
    for c in END_DATE_FALLBACK_COLUMNS[1:]:
        alt_end = alt_end.fillna(df[c])
    cancel = df["cancellation_datetime"]
    end = cancel.copy()                                        # other statuses: the previous rule
    end = end.where(~is_ended, cancel.fillna(alt_end))         # ended: cancellation date, else the best end date we have
    end = end.where(~is_active, pd.NaT)                        # active statuses: no end
    unknown_end = is_ended & end.isna()                        # ended, but nothing says when
    end = end.where(~unknown_end, df["effective_start"])       # -> never ongoing in the history
    df["effective_end"] = end
    df["is_active_member"] = is_active
    return df


def ongoing_at(df, t):
    """The one history rule: started by t and not ended by t."""
    return (df["effective_start"] <= t) & (df["effective_end"].isna() | (df["effective_end"] > t))


def report_ongoing_rule(df):
    """Say, in the log, what the status-aware rule changed -- so the effect is visible, not silent."""
    now = pd.Timestamp.now(tz="utc")
    status = df["status"].fillna("").astype(str)
    old = df["start_date"].notna() & (df["start_date"] <= now) & (df["cancellation_datetime"].isna() | (df["cancellation_datetime"] > now))
    new = df["is_active_member"]
    studio = df["studio"].fillna(UNASSIGNED_STUDIO)
    print("\nOngoing members RIGHT NOW, previous rule vs status-aware rule:")
    print(pd.DataFrame({"studio": studio, "previous_rule": old, "status_aware_rule": new}).groupby("studio").sum().astype(int).to_string())
    print("\nBy status: memberships | with a cancellation date | with another end date | no end date at all | counted ongoing by the PREVIOUS rule")
    alt = df[END_DATE_FALLBACK_COLUMNS].notna().any(axis=1)
    t = pd.DataFrame({"status": status, "memberships": 1, "cancel_date": df["cancellation_datetime"].notna(), "other_end_date": alt,
                      "no_end_date": df["cancellation_datetime"].isna() & ~alt, "old_rule_ongoing": old})
    t["class"] = t["status"].map(lambda x: "ACTIVE" if x in ACTIVE_STATUSES else "ended" if x in ENDED_STATUSES else "other (previous rule)")
    print(t.groupby(["class", "status"]).sum(numeric_only=True).astype(int).to_string())
    ended_unknown = (status.isin(ENDED_STATUSES) & df["cancellation_datetime"].isna() & ~alt)
    if ended_unknown.any():
        print(f"  WARNING: {int(ended_unknown.sum())} ended memberships have NO end date in any field "
              f"({END_DATE_FALLBACK_COLUMNS + ['cancellation_datetime']}); they are not counted in the history at all. "
              f"Check which end field Mariana Tek fills for them.")
    other = ~status.isin(ACTIVE_STATUSES | ENDED_STATUSES)
    if other.any():
        print(f"  NOTE: {int(other.sum())} memberships have a status that is neither active nor ended "
              f"({sorted(status[other].unique().tolist())}); they keep the previous date-based rule until the owner decides.")
    no_start = df["is_active_member"] & df["effective_start"].isna()
    if no_start.any():
        print(f"  WARNING: {int(no_start.sum())} active members have no start date and no purchase date, so they are missing from the history.")
    mism = (df["is_active_member"] != ongoing_at(df, now)).sum()
    print(f"  Consistency: live (status) vs history rule at 'now' disagree for {int(mism)} memberships.")


def report_active_bridge(df, weeks_back=0):
    """Reconcile the weekly figures: why can active members change by MORE (or less) than "new minus cancelled"?

    The three numbers are counted on different bases:
      new        = memberships whose START DATE is in the window (plan switches excluded)
      cancelled  = memberships whose CANCELLATION DATE is in the window (plan switches excluded), whatever their status is now
      active     = memberships whose STATUS says they are members at the end of the window
    so active_end = active_start + new - cancelled + (memberships that moved in or out of the active count
    without being counted as new or cancelled). This prints those, by cause, so the gap is explained and never silent.
    Every membership that contributes to the gap is put in exactly one cause (the first that applies), so the
    check column is always 0.  Window = the 7 days ending at the end of yesterday (UTC), like the weekly report."""
    t2 = pd.Timestamp.now(tz="utc").normalize() - pd.Timedelta(weeks=weeks_back)
    t1 = t2 - pd.Timedelta(days=7)
    a1, a2 = ongoing_at(df, t1), ongoing_at(df, t2)
    in_win = lambda col: (df[col] > t1) & (df[col] <= t2)
    new_f = in_win("start_date") & ~df["is_switch_new"]
    canc_f = in_win("cancellation_datetime") & ~df["is_switch_cancellation"]
    switch_f = (in_win("start_date") & df["is_switch_new"]) | (in_win("cancellation_datetime") & df["is_switch_cancellation"])
    adj = (a2.astype(int) - a1.astype(int)) - (new_f.astype(int) - canc_f.astype(int))     # what "new - cancelled" does not explain, per membership
    zero = pd.Timestamp(0, tz="utc")
    moved_start = df["effective_start"].fillna(zero) != df["start_date"].fillna(zero)      # counted from the purchase date (pending, no start date yet)
    nz = adj != 0
    names = ["plan switches", "pending (from purchase)", "cancelled, still active", "ended, no cancellation", "other"]
    cat = np.select([nz & switch_f, nz & moved_start, nz & canc_f & a2, nz & ~a2 & ~canc_f], names[:4], default="other")
    cat = np.where(nz, cat, "")
    studio = df["studio"].fillna(UNASSIGNED_STUDIO)
    base = pd.DataFrame({"studio": studio, "active at start": a1.astype(int), "+ new": new_f.astype(int), "- cancelled": canc_f.astype(int), "active at end": a2.astype(int)})
    tbl = base.groupby("studio").sum()
    detail = pd.DataFrame({"studio": studio, "adj": adj, "cat": cat})
    for nme in names:
        tbl[nme] = detail[detail.cat == nme].groupby("studio")["adj"].sum().reindex(tbl.index).fillna(0).astype(int)
    tbl.loc["ALL STUDIOS"] = tbl.sum()
    tbl["check (0)"] = tbl["active at start"] + tbl["+ new"] - tbl["- cancelled"] + tbl[names].sum(axis=1) - tbl["active at end"]
    tbl = tbl[["active at start", "+ new", "- cancelled"] + names + ["active at end", "check (0)"]].astype(int)
    print(f"\nActive-membership bridge, {t1.date()} to {t2.date()} (UTC): active at start + new - cancelled + the causes below = active at end")
    print("  plan switches = upgrades/downgrades/restarts (new and old side, neither counted as new or cancelled)")
    print("  pending (from purchase) = pending memberships counted active from their purchase date, before they have a start date")
    print("  cancelled, still active = a cancellation date in the window but the status still says active, so they have NOT left the active count")
    print("  ended, no cancellation = left the active count (term ended / terminated / converted) without a cancellation date, or started and dropped")
    print(tbl.to_string())
    return tbl


def build_live_status(df):
    """Current granular status right now. Cancelled-within-range is now
    computed dynamically on the dashboard side from Membership_History,
    matching whatever timeframe the user has selected -- so no fixed
    7/30/90-day windows are precomputed here anymore."""
    status_counts = (
        df.groupby(["studio", "tier", "membership_name", "status"])
        .size()
        .reset_index(name="count")
        .pivot(index=["studio", "tier", "membership_name"], columns="status", values="count")
        .fillna(0)
        .astype(int)
        .reset_index()
    )

    active_revenue = (
        df[df["status"] == "active"]
        .groupby(["studio", "tier", "membership_name"])["renewal_rate"]
        .sum()
        .reset_index()
        .rename(columns={"renewal_rate": "active_revenue"})
    )

    result = status_counts.merge(active_revenue, on=["studio", "tier", "membership_name"], how="left")
    result["active_revenue"] = result["active_revenue"].fillna(0)
    # "Ongoing right now" = active + frozen + payment/ding failure + pending (ACTIVE_STATUSES): the same rule as the history.
    result["ongoing"] = result[[c for c in sorted(ACTIVE_STATUSES) if c in result.columns]].sum(axis=1).astype(int)

    result.insert(0, "as_of_date", pd.Timestamp.now(tz="utc").date().isoformat())
    return result


def build_history(df):
    """Full weekly reconstruction: active/frozen/new/cancelled counts + revenue, by studio/tier/type.

    Upgrades, downgrades, studio switches, and renewal artifacts (see
    detect_switches) are excluded from new_count and cancelled_count --
    they're the same customer continuing, not a real departure or a real
    new signup. cancelled_reason_* columns only ever reflect genuine
    departures (cost, moving, unresolved other).

    cancelled_tenure_month1..month6plus: for genuine departures, how many
    days into their membership they were when they cancelled, bucketed
    by month of tenure -- powers the dropoff/intervention-point analysis.

    Two revenue fields are produced per week:
      - revenue: sum of renewal_rate for all ongoing (not cancelled)
        memberships that week, INCLUDING frozen ones.
      - active_only_revenue: revenue minus frozen_revenue -- matches the
        live MRR definition (strictly "active" status only), for a
        historical MRR trend that's comparable to the "right now" MRR
        figure. Does NOT exclude payment_failure periods historically
        (no clean "resolved" date exists for that), so this is a close
        match to live MRR, not a perfect one, during payment-failure weeks."""
    valid_start = df["effective_start"].notna()
    start = df.loc[valid_start, "effective_start"].min().normalize()
    end = pd.Timestamp.now(tz="utc").normalize()
    weeks = pd.date_range(start, end, freq="W-MON")

    all_combos = df[["studio", "tier", "membership_name"]].drop_duplicates().reset_index(drop=True)
    real_churn_df = df[~df["is_switch_cancellation"]]

    results = []
    for week in weeks:
        active_mask = ongoing_at(df, week)
        frozen_mask = active_mask & df["freeze_datetime"].notna() & (df["freeze_datetime"] <= week) & (
            df["freeze_reactivation_datetime"].isna() | (df["freeze_reactivation_datetime"] > week)
        )
        # New signups: exclude anyone whose "new" membership was actually a switch/renewal
        new_mask = (df["start_date"] > week - pd.Timedelta(days=7)) & (df["start_date"] <= week) & (~df["is_switch_new"])
        # Cancellations: exclude switch/renewal artifacts entirely
        cancelled_mask = (real_churn_df["cancellation_datetime"] > week - pd.Timedelta(days=7)) & (real_churn_df["cancellation_datetime"] <= week)

        active_grp = df[active_mask].groupby(["studio", "tier", "membership_name"]).agg(
            active_count=("id", "size"), revenue=("renewal_rate", "sum")
        ).reset_index()
        frozen_grp = df[frozen_mask].groupby(["studio", "tier", "membership_name"]).agg(
            frozen_count=("id", "size"), frozen_revenue=("renewal_rate", "sum")
        ).reset_index()
        new_grp = df[new_mask].groupby(["studio", "tier", "membership_name"]).size().reset_index(name="new_count")
        cancelled_grp = real_churn_df[cancelled_mask].groupby(["studio", "tier", "membership_name"]).size().reset_index(name="cancelled_count")

        # Cancellation reason breakdown -- genuine churn only
        week_cancelled = real_churn_df[cancelled_mask]
        reason_cols = {}
        for reason_group, reasons in [("cost", {"cost"}), ("moving", {"moving"}), ("injury", {"injury"})]:
            mask = week_cancelled["cancellation_reason"].isin(reasons)
            reason_cols[f"cancelled_reason_{reason_group}"] = (
                week_cancelled[mask].groupby(["studio", "tier", "membership_name"]).size().reset_index(name=f"cancelled_reason_{reason_group}")
            )
        # "other" or blank reason, not already resolved as a switch
        # "Other" catches EVERYTHING not explicitly cost/moving/injury --
        # including blank/"other" reasons, but also upgrade/downgrade/
        # new_home_studio cancellations that were NOT matched to a real
        # completed switch (is_switch_cancellation=False for them, so
        # they correctly count as real churn above, but we still need a
        # bucket for them here so this breakdown always sums to the same
        # total as cancelled_count -- no cancellation silently disappears).
        other_mask = ~week_cancelled["cancellation_reason"].isin({"cost", "moving", "injury"})
        reason_cols["cancelled_reason_other"] = (
            week_cancelled[other_mask].groupby(["studio", "tier", "membership_name"]).size().reset_index(name="cancelled_reason_other")
        )

        # Dropoff / intervention point analysis: how many days into their
        # membership were people when they cancelled? Bucketed by month of
        # tenure (Month 1 = 0-30 days in, ... Month 6+ = 151+ days in),
        # since memberships are 6-month commitments -- this shows whether
        # cancellations cluster around a specific point in the commitment.
        tenure_days = (week_cancelled["cancellation_datetime"] - week_cancelled["start_date"]).dt.days
        tenure_bucket_bounds = [(0, 30, "month1"), (31, 60, "month2"), (61, 90, "month3"),
                                 (91, 120, "month4"), (121, 150, "month5"), (151, 10_000, "month6plus")]
        for lo, hi, bucket_name in tenure_bucket_bounds:
            mask = (tenure_days >= lo) & (tenure_days <= hi)
            reason_cols[f"cancelled_tenure_{bucket_name}"] = (
                week_cancelled[mask].groupby(["studio", "tier", "membership_name"]).size().reset_index(name=f"cancelled_tenure_{bucket_name}")
            )

        merged = (all_combos
                  .merge(active_grp, on=["studio", "tier", "membership_name"], how="left")
                  .merge(frozen_grp, on=["studio", "tier", "membership_name"], how="left")
                  .merge(new_grp, on=["studio", "tier", "membership_name"], how="left")
                  .merge(cancelled_grp, on=["studio", "tier", "membership_name"], how="left"))
        for key, reason_df in reason_cols.items():
            merged = merged.merge(reason_df, on=["studio", "tier", "membership_name"], how="left")

        count_cols = ["active_count", "frozen_count", "new_count", "cancelled_count",
                      "cancelled_reason_cost", "cancelled_reason_moving", "cancelled_reason_injury", "cancelled_reason_other",
                      "cancelled_tenure_month1", "cancelled_tenure_month2", "cancelled_tenure_month3",
                      "cancelled_tenure_month4", "cancelled_tenure_month5", "cancelled_tenure_month6plus"]
        for col in count_cols:
            merged[col] = merged[col].fillna(0).astype(int)
        merged["revenue"] = pd.to_numeric(merged["revenue"], errors="coerce").fillna(0)
        merged["frozen_revenue"] = pd.to_numeric(merged["frozen_revenue"], errors="coerce").fillna(0)
        # active_only_revenue matches the live MRR definition (excludes frozen).
        # NOTE: does NOT exclude payment_failure periods historically, since we
        # don't have a clear "payment failure resolved" date to reconstruct
        # that timing -- unlike frozen_datetime/freeze_reactivation_datetime,
        # which give us clean start/end boundaries. This is an approximation,
        # not a perfect match to live MRR, for weeks with active payment failures.
        merged["active_only_revenue"] = merged["revenue"] - merged["frozen_revenue"]
        merged.insert(0, "week", week.date().isoformat())
        results.append(merged)

    return pd.concat(results, ignore_index=True)


UNASSIGNED_STUDIO = "(no purchase location)"


def report_attribution(df):
    """Memberships are attributed to the studio where they were PURCHASED
    (purchase_location). Some have none recorded (e.g. created by an admin):
    they belong to no studio, so they are left out of every studio's numbers.
    Say how many, so that gap is visible instead of silent."""
    no_loc = df["studio"].isna()
    ongoing = df["is_active_member"]
    print("\nAttribution (studio = where the membership was purchased):")
    print(df.assign(_studio=df["studio"].fillna(UNASSIGNED_STUDIO)).groupby("_studio").agg(
        memberships=("id", "size"), ongoing=("id", lambda x: int(ongoing[x.index].sum()))).to_string())
    if no_loc.any():
        print(f"  NOTE: {int(no_loc.sum())} of {len(df)} memberships ({100 * no_loc.mean():.1f}%) have no purchase location "
              f"({int((no_loc & ongoing).sum())} currently ongoing). They are not counted in any studio's numbers; "
              f"the daily tab lists them under '{UNASSIGNED_STUDIO}'.")


def build_daily(df):
    """Daily membership snapshots, one row per studio per day -- the same
    rules as build_history, but at daily instead of weekly resolution, so
    any rolling window (e.g. "the 7 days ending yesterday") can be reported
    exactly. Powers the Weekly Studio Report.

    For calendar day D the snapshot instant is T = the start of D+1 (i.e.
    the end of D), using EXACTLY the same masks as build_history uses at
    its Monday instants:
      active_count    = ongoing at T (started, and not cancelled by T;
                        includes frozen and payment-failure)
      frozen_count    = of those, under an active freeze at T
      new_count       = started in (T - 1 day, T], excluding switch/renewal
                        artifacts (same exclusion as the weekly history)
      cancelled_count = genuine cancellations in (T - 1 day, T]
    So the seven daily new_counts for a Monday-Sunday week add up to the
    weekly history's new_count for the following Monday, and the daily
    active_count for the Sunday equals that Monday's weekly active_count.
    Covers every day up to and including yesterday.

    Memberships with no purchase location are listed under the studio label
    "(no purchase location)" so the gap is visible; the report ignores that
    label in the studio blocks and mentions the count in its status line.
    """
    df = df.assign(studio=df["studio"].fillna(UNASSIGNED_STUDIO)) if df["studio"].isna().any() else df
    valid_start = df["effective_start"].notna()
    first = df.loc[valid_start, "effective_start"].min().normalize()
    last = pd.Timestamp.now(tz="utc").normalize() - pd.Timedelta(days=1)
    days = pd.date_range(first, last, freq="D")
    studios = sorted(df["studio"].dropna().unique())
    real_churn_df = df[~df["is_switch_cancellation"]]
    one_day = pd.Timedelta(days=1)

    rows = []
    for day in days:
        t = day + one_day
        active_mask = ongoing_at(df, t)
        frozen_mask = active_mask & df["freeze_datetime"].notna() & (df["freeze_datetime"] <= t) & (
            df["freeze_reactivation_datetime"].isna() | (df["freeze_reactivation_datetime"] > t)
        )
        new_mask = (df["start_date"] > t - one_day) & (df["start_date"] <= t) & (~df["is_switch_new"])
        cancelled_mask = (real_churn_df["cancellation_datetime"] > t - one_day) & (real_churn_df["cancellation_datetime"] <= t)

        active = df[active_mask].groupby("studio").size()
        frozen = df[frozen_mask].groupby("studio").size()
        new = df[new_mask].groupby("studio").size()
        cancelled = real_churn_df[cancelled_mask].groupby("studio").size()
        for studio in studios:
            rows.append({
                "date": day.date().isoformat(), "studio": studio,
                "active_count": int(active.get(studio, 0)), "frozen_count": int(frozen.get(studio, 0)),
                "new_count": int(new.get(studio, 0)), "cancelled_count": int(cancelled.get(studio, 0)),
            })
    return pd.DataFrame(rows)


AGE_BUCKET_BINS = [0, 30, 60, 90, 180, 365, 730, float("inf")]
AGE_BUCKET_LABELS = ["0-30 days", "30-60 days", "60-90 days", "3-6 months",
                      "6-12 months", "12-24 months", "24+ months"]


def build_age_pyramid(df):
    """
    How long have currently-ongoing members (an active member: status active, frozen, payment/ding failure or
    pending -- same definition used everywhere else) been with us, bucketed
    by tenure. Uses real start_date. Note: memberships are 6-month
    commitments with an option to renew -- the 3-6 / 6-12 month buckets
    straddle that natural renewal decision point, worth keeping in mind
    when interpreting any drop-off there (may be normal non-renewal, not
    necessarily dissatisfaction).
    """
    today = pd.Timestamp.now(tz="utc")
    ongoing = df[df["is_active_member"]].copy()
    ongoing["age_days"] = (today - ongoing["effective_start"]).dt.days
    ongoing["age_bucket"] = pd.cut(ongoing["age_days"], bins=AGE_BUCKET_BINS, labels=AGE_BUCKET_LABELS, right=False)

    result = (
        ongoing.groupby(["studio", "tier", "membership_name", "age_bucket"])
        .size()
        .reset_index(name="count")
    )
    result["age_bucket"] = result["age_bucket"].astype(str)
    result.insert(0, "as_of_date", today.date().isoformat())
    return result


def build_customer_log(df):
    """One row per membership instance -- IDs only, no PII.

    Includes an estimated term_end_date (start_date + commitment_length
    months) so the dashboard can flag members nearing the end of their
    6-month commitment term, without exposing any names/emails -- staff
    look up the customer_id directly in Mariana Tek for outreach. A
    separate private (non-published) sheet with real names is a planned
    follow-up, not yet built.

    Includes is_switch_cancellation (True if this "cancellation" was
    actually an upgrade/downgrade/studio switch/renewal artifact -- see
    detect_switches) so dashboard-side dropoff/retention analysis can
    correctly exclude plan changes from real churn, same as History does."""
    log_df = df[[
        "id", "user_id", "membership_id", "membership_name", "tier", "studio",
        "status", "start_date", "cancellation_datetime", "freeze_datetime",
        "freeze_reactivation_datetime", "renewal_rate", "commitment_length",
        "is_switch_cancellation", "is_active_member", "effective_end",
    ]].copy()
    log_df.columns = [
        "membership_instance_id", "customer_id", "membership_id", "membership_name",
        "tier", "studio", "status", "start_date", "cancellation_datetime",
        "freeze_datetime", "freeze_reactivation_datetime", "renewal_rate", "commitment_length",
        "is_switch_cancellation", "is_active_member", "effective_end",
    ]

    def compute_term_end(row):
        if pd.isna(row["start_date"]) or pd.isna(row["commitment_length"]):
            return None
        return row["start_date"] + pd.DateOffset(months=int(row["commitment_length"]))

    log_df["term_end_date"] = log_df.apply(compute_term_end, axis=1)
    return log_df


def _reset_tab_view(sh, worksheet):
    """A basic filter or hidden rows left on a tab silently hide rows from
    Google's data feed (the one the dashboard reads), even though every row
    is in the Sheet -- this once made the dashboard show only 897 of
    Chelsea's 7,307 classes. Clearing the filter and unhiding all rows
    before every write means a stray filter can never do that again.
    Each step is tried separately; a failure never blocks the write."""
    steps = [
        {"clearBasicFilter": {"sheetId": worksheet.id}},
        {"updateDimensionProperties": {
            "range": {"sheetId": worksheet.id, "dimension": "ROWS", "startIndex": 0, "endIndex": worksheet.row_count},
            "properties": {"hiddenByUser": False}, "fields": "hiddenByUser"}},
    ]
    for step in steps:
        try:
            sh.batch_update({"requests": [step]})
        except gspread.exceptions.APIError as e:
            print(f"  (tab-view reset step skipped for '{worksheet.title}': {str(e)[:80]})")


def write_to_sheet(df, tab_name, max_retries=4):
    """Authenticate and OVERWRITE the given tab (full recompute each run, not append).
    Retries the whole sequence on transient Google API errors (e.g. 503
    service unavailable) -- safe to retry since clear+rewrite is idempotent."""
    creds_json = os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"]
    creds_dict = json.loads(creds_json)
    creds = Credentials.from_service_account_info(creds_dict, scopes=SCOPES)
    client = gspread.authorize(creds)

    # Convert any datetime columns to strings before writing (Sheets API needs plain values)
    df_out = df.copy()
    for col in df_out.columns:
        if pd.api.types.is_datetime64_any_dtype(df_out[col]):
            df_out[col] = df_out[col].astype(str).replace("NaT", "")
    values = [df_out.columns.tolist()] + df_out.astype(object).where(df_out.notna(), "").values.tolist()

    for attempt in range(max_retries):
        try:
            sh = client.open_by_key(DASHBOARD_SHEET_ID)
            try:
                worksheet = sh.worksheet(tab_name)
            except gspread.exceptions.WorksheetNotFound:
                worksheet = sh.add_worksheet(title=tab_name, rows=max(len(df) + 10, 100), cols=len(df.columns) + 2)

            _reset_tab_view(sh, worksheet)
            worksheet.clear()
            worksheet.update(values, "A1")
            print(f"Wrote {len(df_out)} rows to '{tab_name}' tab (full overwrite).")
            return
        except gspread.exceptions.APIError as e:
            wait = 2 ** attempt
            print(f"'{tab_name}': Google Sheets API error ({e}), retrying in {wait}s...")
            time.sleep(wait)

    raise RuntimeError(f"Failed to write '{tab_name}' after {max_retries} attempts")


def main():
    df = pull_and_clean()
    report_attribution(df)
    report_ongoing_rule(df)
    report_active_bridge(df)                    # this week
    report_active_bridge(df, weeks_back=1)      # the week before, for comparison

    print("\nBuilding live status view...")
    live_status_df = build_live_status(df)
    print(f"Live status: {live_status_df.shape[0]} rows")

    print("\nBuilding full historical weekly reconstruction...")
    history_df = build_history(df)
    print(f"History: {history_df.shape[0]} rows")

    print("\nBuilding daily membership snapshots (for the Weekly Studio Report)...")
    daily_df = build_daily(df)
    print(f"Daily: {daily_df.shape[0]} rows")

    print("\nBuilding membership age pyramid...")
    age_pyramid_df = build_age_pyramid(df)
    print(f"Age pyramid: {age_pyramid_df.shape[0]} rows")

    print("\nBuilding customer log (IDs only, no PII)...")
    customer_log_df = build_customer_log(df)
    print(f"Customer log: {customer_log_df.shape[0]} rows")

    if os.environ.get("DEBUG_ONLY_SKIP_SHEET_WRITE") == "true":
        print("\nDEBUG_ONLY_SKIP_SHEET_WRITE is set -- skipping the actual write.")
        print("\n--- Live status (head) ---")
        print(live_status_df.head(10).to_string())
        print("\n--- History (tail) ---")
        print(history_df.tail(10).to_string())
        print("\n--- Daily (tail) ---")
        print(daily_df.tail(10).to_string())
        print("\n--- Age pyramid ---")
        print(age_pyramid_df.to_string())
        print("\n--- Customer log (head) ---")
        print(customer_log_df.head(10).to_string())
        return

    write_to_sheet(live_status_df, TAB_LIVE_STATUS)
    write_to_sheet(history_df, TAB_HISTORY)
    write_to_sheet(daily_df, TAB_MEMBERSHIP_DAILY)
    write_to_sheet(age_pyramid_df, TAB_AGE_PYRAMID)
    write_to_sheet(customer_log_df, TAB_CUSTOMER_LOG)


if __name__ == "__main__":
    main()
