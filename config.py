"""
config.py

Shared constants for the Enmei Commercial Dashboard project.
"""

BASE_URL = "https://enmei.marianatek.com/api"

# Studio locations: name -> Mariana Tek location ID. This is the ONE place
# to add a new studio for the parts of the pipeline that need an explicit
# location ID (currently the class-cancellation pull in
# build_class_performance_dashboard_data.py). Everything else -- Membership
# Health, Intro Offers, the Class Performance report itself, and every
# studio tab/filter on the dashboard -- picks new studios up automatically
# from the data once they have any.
#
# Names must match Mariana Tek's location names exactly.
LOCATIONS = {
    "Chelsea": 48717,
    "Marylebone": 48750,
    "Shoreditch": 48783,
    "Canary Wharf": 48816,
    "London Bridge": 48849,
}
STUDIOS = list(LOCATIONS)

# Google Sheet used as the dashboard's data layer. Shared with the
# commercial-dashboard service account (Editor access) and published to
# web (File -> Share -> Publish to web) so docs/index.html can read it
# live via the gviz endpoint.
DASHBOARD_SHEET_ID = "1x45OvS9nhKMTWQ7VQhsfNOkHkNYm8IEp0oiPYf1GFEE"

# Tab names -- see build_membership_dashboard_data.py for what each contains.
# All three are fully overwritten on every run (not appended to), since
# real history is reconstructed from source data each time, not
# accumulated snapshot-by-snapshot.
TAB_LIVE_STATUS = "Membership_Live_Status"
TAB_HISTORY = "Membership_History"
TAB_CUSTOMER_LOG = "Membership_Customer_Log"
TAB_MEMBERSHIP_DAILY = "Membership_Daily"   # one row per studio per day: powers rolling 7-day windows (Weekly Studio Report)
TAB_AGE_PYRAMID = "Membership_Age_Pyramid"

TAB_INTRO_LIVE = "IntroOffers_Live"
TAB_INTRO_HISTORY = "IntroOffers_History"
TAB_INTRO_FLOW = "IntroOffers_Flow"
TAB_INTRO_ATTENDANCE = "IntroOffers_Attendance"
TAB_INTRO_STARTERS = "IntroOffers_Starters"
TAB_INTRO_EXPIRING = "IntroOffers_Expiring"

TAB_SUMMER_STRONG_PERFORMANCE = "SummerStrong_Performance"
TAB_SUMMER_STRONG_EXPIRING = "SummerStrong_Expiring"
# Per-customer detail, ID-only (no names) -- same treatment as
# Membership_Customer_Log and the At Risk/Term Ending list. Added because
# Summer Strong, unlike 1 Week Unlimited/Welcome 3, has no existing
# outreach automation sending a real client list -- without this, there
# was genuinely no way to know who to reach out to before it expires.
TAB_SUMMER_STRONG_EXPIRING_DETAIL = "SummerStrong_Expiring_Detail"

TAB_WINTER_STRONG_PERFORMANCE = "WinterStrong_Performance"
TAB_WINTER_STRONG_EXPIRING = "WinterStrong_Expiring"
TAB_WINTER_STRONG_EXPIRING_DETAIL = "WinterStrong_Expiring_Detail"
# One row per Winter Strong sale (ID-only): lets the Weekly Studio Report count sales in any 7-day window
TAB_WINTER_STRONG_PURCHASES = "WinterStrong_Purchases"

# Class Performance -- see build_class_performance_dashboard_data.py.
# TAB_CLASS_SESSIONS is the granular ID-only per-class-session log (mirrors
# the IntroOffers_Starters pattern: full rows, all filtering done
# client-side in the dashboard so studio/timeframe/coach toggles all work
# off one table). TAB_CLASS_HISTORY is a weekly rollup for trend charts.
# TAB_COACH_SCORECARD is one row per coach x studio x rolling window.
TAB_CLASS_SESSIONS = "ClassPerformance_Sessions"
TAB_CLASS_HISTORY = "ClassPerformance_History"
TAB_COACH_SCORECARD = "ClassPerformance_CoachScorecard"
TAB_CLASS_CANCELLATIONS = "ClassPerformance_Cancellations"

# --- Class Performance comparison tabs (only written when an optional
# comparison against report 294 is run; see scripts/build_class_performance_raw.py).
TAB_CLASS_CANCELLATIONS_DAILY = "ClassPerformance_CancellationsDaily"   # one row per studio per day: powers rolling 7-day windows (Weekly Studio Report)
TAB_CLASS_COMPARE_SUMMARY = "ClassPerformanceRaw_CompareSummary"
TAB_CLASS_COMPARE_DETAIL = "ClassPerformanceRaw_CompareDetail"

# Raw-data Class Performance takes coach names from each coach's
# "schedule display name" in Mariana Tek (the same field report 294 uses --
# 'Sam', 'Tammy', 'Olivia A.'), so nothing needs to be listed here normally.
# This list is only a FALLBACK for a class that has no schedule-profile link:
# there the script falls back to the coach's first name, and an entry here
# can correct it. Key by full name or first name, e.g. {"Samantha": "Sam"}.
# The comparison summary lists any names that still differ.
INSTRUCTOR_NAME_OVERRIDES = {}

# How far back Class Performance pulls. Chelsea (the first studio) opened in
# October 2024; months before a studio opened just come back empty, so this
# can safely be earlier than any one studio's start.
CLASS_PERFORMANCE_HISTORY_START = "2024-10-01"
