#%% Imports & connections
import json
import re
import urllib.error
import time
import urllib.request
from zoneinfo import ZoneInfo
import streamlit as st
import pandas as pd
from datetime import datetime, date
from sqlalchemy import text

st.set_page_config(page_title="Baseball Hall of Fame Tracker", layout="centered")
# No result caching: the app has only a few users and should always show the live data.
# pool_pre_ping replaces connections Neon closed while the app sat idle.
neon = st.connection("neon", type="sql", pool_pre_ping=True)

EASTERN = ZoneInfo("America/New_York")


def today_et():
    """Today's date in Eastern time. The Streamlit server runs in UTC, so date.today()
    would roll over to tomorrow at 7-8pm Eastern."""
    return datetime.now(EASTERN).date()


def read_sql(sql, params=None):
    """Run a SELECT straight against the database (no Streamlit cache) and return a DataFrame."""
    with neon.engine.connect() as conn:
        return pd.read_sql(text(sql), conn, params=params)


def fetch_table_data(table_name):
    df = read_sql(f"SELECT * FROM {table_name}")
    if df.empty:
        st.warning(f"No data returned from table '{table_name}'.")
    return df


#%% Password Gate
def check_password():
    def password_entered():
        if st.session_state["password"] == st.secrets["password"]["value"]:
            st.session_state["password_correct"] = True
            del st.session_state["password"]
        else:
            st.session_state["password_correct"] = False

    if st.session_state.get("password_correct", False):
        return True

    st.text_input(
        "Password", type="password", on_change=password_entered, key="password"
    )
    if "password_correct" in st.session_state:
        st.error("Incorrect password")
    return False


if not check_password():
    st.stop()

#%% Get Data

players = fetch_table_data(table_name='players')
voters = fetch_table_data(table_name='voters')
bbwaa_ballots = fetch_table_data(table_name='bbwaa_ballots')
# One row per ballot year: expected number of ballots and the BBWAA's ballot link
ballot_year = read_sql(
    "SELECT year, expected_voters, bbwaa_ballots_link, announcement_date, total_ballots FROM ballot_year"
)

#%% Headers Display
st.title("Admin Panel")

#%% Publish Site page: starts the bbhof-public "Build and deploy site" workflow
DEPLOY_REPO = "dbannon9/bbhof-public"
DEPLOY_WORKFLOW = "deploy.yml"
GITHUB_API = f"https://api.github.com/repos/{DEPLOY_REPO}/actions/workflows/{DEPLOY_WORKFLOW}"


def _github(method, url, token, body=None):
    """Call the GitHub REST API; returns (status, parsed JSON or None)."""
    req = urllib.request.Request(
        url,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "bbhof-admin",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, None


def _latest_run(token):
    status, data = _github("GET", f"{GITHUB_API}/runs?per_page=1", token)
    if status != 200:
        return None, f"Couldn't read the latest run (GitHub said {status})."
    runs = (data or {}).get("workflow_runs") or []
    return (runs[0] if runs else None), None


@st.fragment
def publish_panel():
    st.subheader("Publish Site", divider="red")
    # Secrets: [github] section with deploy_token (top-level GITHUB_DEPLOY_TOKEN also works)
    try:
        token = st.secrets.get("github", {}).get("deploy_token") or st.secrets.get("GITHUB_DEPLOY_TOKEN")
    except Exception:
        token = None
    if not token:
        st.info('Add a [github] section with deploy_token = "github_pat_..." to the app\'s secrets to publish from here.')
        return

    c1, c2 = st.columns(2)
    if c1.button("Publish site", type="primary", width="stretch"):
        status, data = _github("POST", f"{GITHUB_API}/dispatches", token, {"ref": "main"})
        if status in (200, 204):
            time.sleep(3)  # give GitHub a moment to list the new run
            st.session_state["publish_flash"] = "Publish started. It takes about 90 seconds."
        else:
            msg = (data or {}).get("message", "")
            st.session_state["publish_flash"] = f"!Publish failed (GitHub said {status}{': ' + msg if msg else ''})."
    c2.button("Refresh status", width="stretch")  # any click reruns just this panel

    flash = st.session_state.pop("publish_flash", None)
    if flash:
        if flash.startswith("!"):
            st.error(flash[1:])
        else:
            st.success(flash)

    run, err = _latest_run(token)
    if err:
        st.warning(err)
        return
    if run is None:
        st.caption("No runs yet.")
        return
    if run["status"] != "completed":
        label = {"queued": "Queued", "in_progress": "Running"}.get(run["status"], run["status"].replace("_", " ").title())
        icon = ":material/hourglass_top:"
    elif run["conclusion"] == "success":
        label, icon = "Done", ":material/check_circle:"
    else:
        label, icon = f"Failed ({run['conclusion']})", ":material/error:"
    started = datetime.fromisoformat(run["created_at"].replace("Z", "+00:00")).astimezone(EASTERN)
    trigger = {"workflow_dispatch": "Publish button / Run workflow", "push": "merge to main",
               "schedule": "schedule"}.get(run["event"], run["event"])
    st.markdown(f"{icon} **Latest run: {label}**  \n"
                f"Started {started:%b %d}, {started.hour % 12 or 12}:{started:%M %p} ET by {trigger}  \n"
                f"[Open on GitHub]({run['html_url']})")


#%% Page Selector
page = st.selectbox(
    "What would you like to do?",
    options=["Manage Ballots", "Manage Voters", "Manage Players", "Manage BBWAA Ballots", "Input Final Counts",
             "Manual Overwrites", "Publish Site"],
    key="admin_page",
)

#%% Shared helpers for the add/edit sections below
NEW = "__new__"  # selectbox sentinel for "Add New ..."


def _clean_text(value):
    """Trim text input; store blanks as NULL."""
    value = (value or "").strip()
    return value or None


def _clean_int(value):
    return int(value) if value is not None else None


def _rev(section):
    """Bumped after each save so form widgets reload fresh values from the DB."""
    return st.session_state.get(f"{section}_rev", 0)


def _saved(section, message, select_key=None, select_value=None):
    """Store a flash message, point the selector at the saved record, and rerun."""
    st.session_state[f"{section}_flash"] = message
    st.session_state[f"{section}_rev"] = _rev(section) + 1
    if select_key is not None:
        # A widget's value can't be changed after it is drawn, so hand it over for the next run
        st.session_state[f"{select_key}_next"] = select_value
    st.rerun()


def _apply_pending_selection(select_key):
    """Call just before drawing a selector, to jump to the record saved on the last run."""
    if f"{select_key}_next" in st.session_state:
        st.session_state[select_key] = st.session_state.pop(f"{select_key}_next")


def _show_flash(section):
    if f"{section}_flash" in st.session_state:
        st.success(st.session_state.pop(f"{section}_flash"))


def _full_name(first, middle, last, suffix):
    """Same rule as the generated voter_name / player_name columns."""
    return " ".join(" ".join(p or "" for p in (first, middle, last, suffix)).split())


# BBWAA eligibility rules used to pre-fill a new year's ballot
ELECTION_PCT = 75.0      # elected, so off the ballot
MIN_PCT_TO_STAY = 5.0    # under 5% drops off the next year
MAX_YEARS = 10           # since 2015
MAX_YEARS_OLD_RULE = 15  # before 2015, and for players grandfathered in 2015


def _max_years(target_year, first_year):
    """Players in years 11-15 in 2015 (first ballot 2005 or earlier) kept the old 15-year limit."""
    if target_year < 2015:
        return MAX_YEARS_OLD_RULE
    if first_year is not None and first_year <= 2005:
        return MAX_YEARS_OLD_RULE
    return MAX_YEARS


def _holdovers(prior_year, target_year):
    """Players from prior_year's ballot who stay on target_year's ballot, plus (name, reason) for those who don't.

    Vote share uses the official BBWAA totals (bbwaa_ballots.total_votes / ballot_year.total_ballots).
    If the official numbers aren't in yet, it falls back to the public ballots
    (selected / ballots listing the player, same as the tracker table).
    """
    with neon.session as session:
        total_ballots = session.execute(
            text("SELECT total_ballots FROM ballot_year WHERE year = :prior"),
            {"prior": prior_year},
        ).scalar()
        rows = session.execute(
            text("""
                SELECT b.player_id, p.player_name, p.first_year_on_ballot, b.total_votes,
                       (SELECT count(DISTINCT z.year) FROM bbwaa_ballots z
                        WHERE z.player_id = b.player_id AND z.year < :target) AS prior_appearances,
                       count(v.vote_id) FILTER (WHERE v.is_player_selected) AS selected,
                       count(v.vote_id) AS on_ballot
                FROM bbwaa_ballots b
                JOIN players p USING (player_id)
                LEFT JOIN votes v ON v.player_id = b.player_id AND v.year = b.year
                WHERE b.year = :prior
                GROUP BY b.player_id, p.player_name, p.first_year_on_ballot, b.total_votes
                ORDER BY p.player_name
            """),
            {"prior": prior_year, "target": target_year},
        ).mappings().all()

    keep, dropped = set(), []
    for r in rows:
        first_year = int(r["first_year_on_ballot"]) if r["first_year_on_ballot"] is not None else None
        years_on = (target_year - first_year + 1) if first_year else (int(r["prior_appearances"]) + 1)
        limit = _max_years(target_year, first_year)

        if total_ballots and r["total_votes"] is not None:
            pct = 100.0 * r["total_votes"] / total_ballots
            share = f"{pct:.1f}% of all ballots in {prior_year}"
        elif r["on_ballot"]:
            pct = 100.0 * r["selected"] / r["on_ballot"]
            share = f"{pct:.1f}% of public ballots in {prior_year} (no official total yet)"
        else:
            pct, share = None, f"no votes recorded in {prior_year}"

        # Every line reads the same way: why they're off, then their share of the vote
        if pct is not None and pct >= ELECTION_PCT:
            dropped.append((r["player_name"], f"elected ({share})"))
        elif pct is not None and pct < MIN_PCT_TO_STAY:
            dropped.append((r["player_name"], f"under {MIN_PCT_TO_STAY:g}% ({share})"))
        elif years_on > limit:
            dropped.append((r["player_name"], f"past the {limit}-year limit, would be year {years_on} ({share})"))
        else:
            keep.add(int(r["player_id"]))
    return keep, dropped


# Player site links. The players table stores only the ID; the form takes a pasted link
# (or a bare ID) and pulls the ID out of it.
PLAYER_LINKS = {
    "bref_id": {
        "label": "Baseball-Reference link",
        "url": lambda pid: f"https://www.baseball-reference.com/players/{pid[0]}/{pid}.shtml",
        "patterns": [r"baseball-reference\.com/players/[a-z]/([a-z0-9.'_-]+?)\.shtml"],
        "bare": r"[a-z0-9.'_-]+\d\d",
    },
    "fangraphs_id": {
        "label": "FanGraphs link",
        "url": lambda pid: f"https://www.fangraphs.com/statss.aspx?playerid={pid}",
        "patterns": [r"fangraphs\.com/.*[?&]playerid=([a-z0-9]+)",
                     r"fangraphs\.com/players/[^/]+/([a-z0-9]+)"],
        "bare": r"(?:sa)?\d+",
    },
    "mlb_id": {
        "label": "MLB.com link",
        "url": lambda pid: f"https://www.mlb.com/player/{pid}",
        "patterns": [r"mlb\.com/(?:[a-z]+/)?player/(?:[a-z0-9-]*-)?(\d+)"],
        "bare": r"\d+",
    },
}


def _link_from_id(column, pid):
    if pid is None or (isinstance(pid, float) and pd.isna(pid)) or str(pid).strip() == "":
        return ""
    return PLAYER_LINKS[column]["url"](str(pid).strip())


def _id_from_link(column, value):
    """Return (id, error). Blank input clears the ID."""
    value = (value or "").strip()
    if not value:
        return None, None
    spec = PLAYER_LINKS[column]
    for pattern in spec["patterns"]:
        m = re.search(pattern, value, re.IGNORECASE)
        if m:
            return m.group(1), None
    if re.fullmatch(spec["bare"], value, re.IGNORECASE):
        return value, None
    return None, f"Couldn't read an ID from the {spec['label']}."


def _grid_col(i, n, ncols=3):
    """Column for item i of n so the grid fills down each column, left to right."""
    return i // -(-n // ncols)


#%% Manage Ballots (full width: add + edit in one)
if page == "Manage Ballots":
    st.subheader("Add Ballot", divider="red")

    # Show a message carried over from the last submit (survives st.rerun)
    if "ballot_flash" in st.session_state:
        st.success(st.session_state.pop("ballot_flash"))

    # --- Year: from bbwaa_ballots, newest first (default) ---
    available_years = sorted(bbwaa_ballots['year'].unique().tolist(), reverse=True)
    selected_year = st.selectbox(
        "Year",
        options=available_years,
        index=0,
    )

    # --- Voter: every voter, active or not ---
    voter_options = voters.set_index('voter_id')['voter_name'].to_dict()
    voter_anon_default = voters.set_index('voter_id')['is_anonymous'].to_dict()

    selected_voter_id = st.selectbox(
        "Voter",
        options=list(voter_options.keys()),
        format_func=lambda vid: voter_options[vid],
    )

    # --- Players on that year's BBWAA ballot ---
    # Sorted by last name, then first name (accents ignored), filled across 3 columns
    year_ballot = (
        bbwaa_ballots[bbwaa_ballots['year'] == selected_year]
        .merge(players[['player_id', 'player_name', 'player_last', 'player_first']],
               on='player_id', how='left')
        .sort_values(
            ['player_last', 'player_first', 'player_name'],
            key=lambda col: (col.fillna('').astype(str).str.normalize('NFKD')
                             .str.encode('ascii', 'ignore').str.decode('ascii').str.lower()),
        )
    )

    # --- Check for an existing ballot for this voter/year ---
    with neon.session as session:
        # One row per voter per year in ballots; one row per player in votes
        existing_ballot = session.execute(
            text("""
                SELECT ballot_id, is_anonymous, link_to_ballot, added_date, is_post_announcement,
                       ballot_number, is_verified, is_private
                FROM ballots
                WHERE voter_id = :voter_id AND year = :year
            """),
            {"voter_id": selected_voter_id, "year": int(selected_year)},
        ).mappings().first()
        existing_rows = session.execute(
            text("""
                SELECT player_id, is_player_selected
                FROM votes
                WHERE voter_id = :voter_id AND year = :year
            """),
            {"voter_id": selected_voter_id, "year": int(selected_year)},
        ).mappings().all()
        # New ballots default to the next number for the year
        next_ballot_number = session.execute(
            text("SELECT coalesce(max(ballot_number), 0) + 1 FROM ballots WHERE year = :year"),
            {"year": int(selected_year)},
        ).scalar_one()

    ballot_exists = existing_ballot is not None or len(existing_rows) > 0
    existing_by_player = {r["player_id"]: r for r in existing_rows}

    if ballot_exists:
        st.warning(
            f"{voter_options[selected_voter_id]} has already voted in {selected_year}. "
            "Submitting will update the existing ballot."
        )
        defaults = {
            "is_anonymous": bool(existing_ballot["is_anonymous"]) if existing_ballot else False,
            "link_to_ballot": (existing_ballot["link_to_ballot"] or "") if existing_ballot else "",
            # Existing ballots show their saved date (blank if none was recorded)
            "added_date": existing_ballot["added_date"] if existing_ballot else today_et(),
            "is_post_announcement": bool(existing_ballot["is_post_announcement"]) if existing_ballot else None,
            "is_verified": bool(existing_ballot["is_verified"]) if existing_ballot else True,
            # Existing ballots keep their saved number (blank if none was recorded)
            "ballot_number": (existing_ballot["ballot_number"] if existing_ballot else None),
        }
    else:
        defaults = {
            "is_anonymous": bool(voter_anon_default.get(selected_voter_id, False)),
            "link_to_ballot": "",
            "added_date": today_et(),
            "is_post_announcement": None,
            "is_verified": True,
            "ballot_number": int(next_ballot_number),
        }

    # Keys include year + voter so defaults refresh whenever either changes
    key_prefix = f"{selected_year}_{selected_voter_id}"

    year_row = ballot_year[ballot_year["year"] == int(selected_year)]
    announcement_date = (
        pd.to_datetime(year_row["announcement_date"].iloc[0]).date()
        if not year_row.empty and pd.notna(year_row["announcement_date"].iloc[0]) else None
    )
    if defaults["is_post_announcement"] is not None:
        # Existing ballot: keep the saved flag
        post_default = defaults["is_post_announcement"]
    else:
        # New ballot: post if today is on or after the announcement date
        post_default = bool(announcement_date and today_et() >= announcement_date)
    if not announcement_date:
        st.caption(f"No announcement date set for {selected_year} (Manage BBWAA Ballots), so Post-Announcement defaults to off.")

    # Private ballot: the voter is on the BBWAA's released list but their votes aren't
    # known. Only year, voter and date added are saved, and no vote rows.
    is_private = st.checkbox(
        "Private ballot? (voter is on the BBWAA list, votes unknown)",
        value=bool(existing_ballot["is_private"]) if existing_ballot else False,
        key=f"private_{key_prefix}",
    )
    n_saved_votes = len(existing_rows)
    if is_private and n_saved_votes:
        st.warning(
            f"This ballot has {n_saved_votes} saved vote rows. Saving it as private deletes them."
        )

    if is_private:
        with st.form("private_ballot", clear_on_submit=True, enter_to_submit=False, border=True):
            st.subheader(f"{selected_year} Private Ballot", divider="red")
            private_added = st.date_input(
                "Date Added", value=defaults["added_date"], format="MM/DD/YYYY",
                key=f"padded_{key_prefix}",
                min_value=date(1900, 1, 1),
                max_value=date(2200, 12, 31),
            )
            private_submit = st.form_submit_button(
                label="Update Ballot" if ballot_exists else "Submit"
            )
        if private_submit:
            params = {"voter_id": selected_voter_id, "year": int(selected_year)}
            with neon.session as session:
                session.execute(
                    text("""
                        INSERT INTO ballots (year, voter_id, is_private, is_anonymous, is_verified,
                                             added_date, is_post_announcement)
                        VALUES (:year, :voter_id, true, false, false, :added_date, false)
                        ON CONFLICT (year, voter_id) DO UPDATE
                        SET is_private = true, is_anonymous = false, is_verified = false,
                            link_to_ballot = NULL, ballot_number = NULL,
                            is_post_announcement = false, added_date = EXCLUDED.added_date
                    """),
                    {**params, "added_date": private_added},
                )
                # A private ballot has no votes
                session.execute(
                    text("DELETE FROM votes WHERE voter_id = :voter_id AND year = :year"), params,
                )
                session.commit()
            st.session_state["ballot_flash"] = (
                f"Private ballot {'updated' if ballot_exists else 'added'} for "
                f"{voter_options[selected_voter_id]} ({selected_year})."
            )
            st.rerun()

    else:
        with st.form("add_ballot", clear_on_submit=True, enter_to_submit=False, border=True):
            st.subheader(f"{selected_year} BBWAA Ballot", divider="red")
            cols = st.columns(3)
            selections = {}
            for i, row in enumerate(year_ballot.itertuples(index=False)):
                prior = existing_by_player.get(row.player_id)
                with cols[_grid_col(i, len(year_ballot))]:
                    selections[row.player_id] = st.checkbox(
                        row.player_name,
                        value=bool(prior["is_player_selected"]) if prior else False,
                        key=f"sel_{key_prefix}_{row.player_id}",
                    )

            st.subheader("Ballot Settings", divider="red")
            # Three columns, each an input with its yes/no flag underneath
            c1, c2, c3 = st.columns(3)
            with c1:
                ballot_number = st.number_input(
                    "Ballot Number", value=defaults["ballot_number"], min_value=1, step=1, format="%d",
                    placeholder="Not set", key=f"num_{key_prefix}",
                )
                is_anonymous = st.checkbox(
                    "Anonymous?", value=defaults["is_anonymous"], key=f"anon_{key_prefix}"
                )
            with c2:
                added_date = st.date_input(
                    "Date Added", value=defaults["added_date"], format="MM/DD/YYYY", key=f"added_{key_prefix}", min_value=date(1900, 1, 1), max_value=date(2200, 12, 31),
                )
                is_post_announcement = st.checkbox(
                    "Post-Announcement?", value=post_default, key=f"post_{key_prefix}"
                )
            with c3:
                link_to_ballot = st.text_input(
                    "Link to Ballot", value=defaults["link_to_ballot"], key=f"link_{key_prefix}"
                )
                is_verified = st.checkbox(
                    "Verified?", value=defaults["is_verified"], key=f"ver_{key_prefix}"
                )

            add_ballot_submit = st.form_submit_button(
                label="Update Ballot" if ballot_exists else "Submit"
            )

        if add_ballot_submit:
            shared = {
                "year": int(selected_year),
                "voter_id": selected_voter_id,
            }

            to_update, to_insert = [], []
            for r in year_ballot.itertuples(index=False):
                row = {
                    **shared,
                    "bbwaa_ballot_id": r.bbwaa_ballot_id,
                    "player_id": r.player_id,
                    "is_player_selected": bool(selections[r.player_id]),
                }
                # Players already on the saved ballot get updated; any new ones get inserted
                (to_update if r.player_id in existing_by_player else to_insert).append(row)

            with neon.session as session:
                # Create or update the ballot (one per voter per year), then link votes to it
                ballot_id = session.execute(
                    text("""
                        INSERT INTO ballots (year, voter_id, is_anonymous, link_to_ballot, added_date,
                                             is_post_announcement, ballot_number, is_verified)
                        VALUES (:year, :voter_id, :is_anonymous, :link_to_ballot, :added_date,
                                :is_post_announcement, :ballot_number, :is_verified)
                        ON CONFLICT (year, voter_id) DO UPDATE
                        SET is_anonymous = EXCLUDED.is_anonymous,
                            is_private = false,
                            is_verified = EXCLUDED.is_verified,
                            ballot_number = EXCLUDED.ballot_number,
                            link_to_ballot = EXCLUDED.link_to_ballot,
                            added_date = EXCLUDED.added_date,
                            is_post_announcement = EXCLUDED.is_post_announcement
                        RETURNING ballot_id
                    """),
                    {
                        "year": int(selected_year),
                        "voter_id": selected_voter_id,
                        "is_anonymous": bool(is_anonymous),
                        "link_to_ballot": link_to_ballot.strip() or None,
                        "added_date": added_date,
                        "is_post_announcement": bool(is_post_announcement),
                        "ballot_number": _clean_int(ballot_number),
                        "is_verified": bool(is_verified),
                    },
                ).scalar_one()
                for row in to_update + to_insert:
                    row["ballot_id"] = ballot_id

                if to_update:
                    session.execute(
                        text("""
                            UPDATE votes
                            SET ballot_id = :ballot_id,
                                is_player_selected = :is_player_selected
                            WHERE voter_id = :voter_id
                            AND year = :year
                            AND player_id = :player_id
                        """),
                        to_update,
                    )
                if to_insert:
                    session.execute(
                        text("""
                            INSERT INTO votes (
                                ballot_id, bbwaa_ballot_id, year, voter_id, player_id,
                                is_player_selected
                            ) VALUES (
                                :ballot_id, :bbwaa_ballot_id, :year, :voter_id, :player_id,
                                :is_player_selected
                            )
                        """),
                        to_insert,
                    )
                session.commit()

            n_selected = sum(r["is_player_selected"] for r in to_update + to_insert)
            st.session_state["ballot_flash"] = (
                f"Ballot {'updated' if ballot_exists else 'added'} with {n_selected} players selected."
            )
            st.rerun()

    # --- Delete this voter's ballot for the year (ballot row + all its votes) ---
    if ballot_exists:
        with st.expander("Delete this ballot"):
            voter_name = voter_options[selected_voter_id]
            st.write(
                f"This removes {voter_name}'s {selected_year} ballot and all {len(existing_rows)} "
                "of its vote rows. It can't be undone."
            )
            confirm_delete = st.checkbox(
                f"Yes, delete {voter_name}'s {selected_year} ballot", key=f"del_ok_{key_prefix}"
            )
            if st.button("Delete Ballot", type="primary", disabled=not confirm_delete,
                         key=f"del_{key_prefix}"):
                with neon.session as session:
                    params = {"voter_id": selected_voter_id, "year": int(selected_year)}
                    # votes has no ON DELETE CASCADE, so remove the votes first, then the ballot
                    n_votes = session.execute(
                        text("""
                            DELETE FROM votes
                            WHERE (voter_id = :voter_id AND year = :year)
                               OR ballot_id IN (SELECT ballot_id FROM ballots
                                                WHERE voter_id = :voter_id AND year = :year)
                        """),
                        params,
                    ).rowcount
                    session.execute(
                        text("DELETE FROM ballots WHERE voter_id = :voter_id AND year = :year"),
                        params,
                    )
                    session.commit()
                st.session_state["ballot_flash"] = (
                    f"Deleted {voter_name}'s {selected_year} ballot ({n_votes} vote rows)."
                )
                st.rerun()

#%% Manage Voters (add new or edit existing)
elif page == "Manage Voters":
    st.subheader("Manage Voters", divider="red")
    _show_flash("voter")
    if "voter_dup_warning" in st.session_state:
        st.warning(st.session_state.pop("voter_dup_warning"))

    voters_sorted = voters.sort_values(["voter_last", "voter_first"], na_position="last")
    voter_labels = {
        int(r.voter_id): f"{r.voter_name} ({r.voter_status})" for r in voters_sorted.itertuples(index=False)
    }
    _apply_pending_selection("voter_pick")
    picked_voter = st.selectbox(
        "Voter",
        options=[NEW] + list(voter_labels.keys()),
        format_func=lambda vid: "Add New Voter" if vid == NEW else voter_labels[vid],
        key="voter_pick",
    )
    is_new_voter = picked_voter == NEW

    if is_new_voter:
        current = {
            "voter_first": "", "voter_middle": "", "voter_last": "", "voter_suffix": "",
            # New voters default to the latest ballot year
            "first_eligible": int(ballot_year["year"].max()) if not ballot_year.empty else None,
            "voter_status": "Active", "is_anonymous": False,
        }
    else:
        current = voters.loc[voters["voter_id"] == picked_voter].iloc[0].to_dict()
        st.warning(
            f"You are editing {current['voter_name']}. Submitting will update this existing voter."
        )

    status_options = sorted(set(voters["voter_status"].dropna()) | {"Active", "Inactive"})
    kp = f"voter_{picked_voter}_{_rev('voter')}"

    with st.form("voter_form", enter_to_submit=False, border=True):
        c1, c2 = st.columns(2)
        with c1:
            v_first = st.text_input("First name", value=current["voter_first"] or "", key=f"first_{kp}")
            v_last = st.text_input("Last name *", value=current["voter_last"] or "", key=f"last_{kp}")
        with c2:
            v_middle = st.text_input("Middle", value=current["voter_middle"] or "", key=f"middle_{kp}")
            v_suffix = st.text_input("Suffix", value=current["voter_suffix"] or "", key=f"suffix_{kp}")

        v_first_eligible = st.number_input(
            "First eligible (year)", value=int(current["first_eligible"]) if pd.notna(current["first_eligible"]) else None,
            min_value=1900, max_value=2100, step=1, format="%d", key=f"elig_{kp}",
        )

        v_status = st.selectbox(
            "Status", options=status_options,
            index=status_options.index(current["voter_status"]) if current["voter_status"] in status_options else 0,
            key=f"status_{kp}",
        )
        v_anon = st.checkbox(
            "Anonymous by default?", value=bool(current["is_anonymous"]), key=f"anon_{kp}",
            help="Pre-fills the Anonymous box when loading this voter's ballots.",
        )

        voter_submit = st.form_submit_button("Submit" if is_new_voter else "Update Voter")

    if voter_submit:
        record = {
            "voter_first": _clean_text(v_first),
            "voter_middle": _clean_text(v_middle),
            "voter_last": _clean_text(v_last),
            "voter_suffix": _clean_text(v_suffix),
            "first_eligible": _clean_int(v_first_eligible),
            "voter_status": v_status,
            "is_anonymous": bool(v_anon),
        }
        new_name = _full_name(record["voter_first"], record["voter_middle"], record["voter_last"], record["voter_suffix"])
        others = voters if is_new_voter else voters[voters["voter_id"] != picked_voter]
        name_changed = is_new_voter or new_name.lower() != str(current["voter_name"]).lower()
        name_taken = name_changed and new_name.lower() in set(others["voter_name"].str.lower())

        if not record["voter_last"]:
            st.error("Last name is required.")
        else:
            if name_taken:
                # Saved anyway; the warning shows after the page reloads
                st.session_state["voter_dup_warning"] = (
                    f"Heads up: another voter named {new_name} already exists."
                )
            with neon.session as session:
                if is_new_voter:
                    saved_id = session.execute(
                        text("""
                            INSERT INTO voters (voter_first, voter_middle, voter_last, voter_suffix,
                                                first_eligible, voter_status, is_anonymous)
                            VALUES (:voter_first, :voter_middle, :voter_last, :voter_suffix,
                                    :first_eligible, :voter_status, :is_anonymous)
                            RETURNING voter_id
                        """),
                        record,
                    ).scalar_one()
                else:
                    session.execute(
                        text("""
                            UPDATE voters
                            SET voter_first = :voter_first, voter_middle = :voter_middle,
                                voter_last = :voter_last, voter_suffix = :voter_suffix,
                                first_eligible = :first_eligible,
                                voter_status = :voter_status, is_anonymous = :is_anonymous
                            WHERE voter_id = :voter_id
                        """),
                        {**record, "voter_id": int(picked_voter)},
                    )
                    saved_id = int(picked_voter)
                session.commit()
            _saved(
                "voter",
                f"Voter {new_name} {'added' if is_new_voter else 'updated'}.",
                select_key="voter_pick", select_value=saved_id,
            )

#%% Manage Players (add new or edit existing)
elif page == "Manage Players":
    st.subheader("Manage Players", divider="red")
    _show_flash("player")
    if "player_dup_warning" in st.session_state:
        st.warning(st.session_state.pop("player_dup_warning"))

    players_sorted = players.sort_values(["player_last", "player_first"], na_position="last")
    player_labels = {
        int(r.player_id): (
            f"{r.player_name} (first ballot {int(r.first_year_on_ballot)})"
            if pd.notna(r.first_year_on_ballot) else r.player_name
        )
        for r in players_sorted.itertuples(index=False)
    }
    _apply_pending_selection("player_pick")
    picked_player = st.selectbox(
        "Player",
        options=[NEW] + list(player_labels.keys()),
        format_func=lambda pid: "Add New Player" if pid == NEW else player_labels[pid],
        key="player_pick",
    )
    is_new_player = picked_player == NEW

    if is_new_player:
        current = {
            "player_first": "", "player_middle": "", "player_last": "", "player_suffix": "",
            # New players default to the next ballot year
            "first_year_on_ballot": (int(bbwaa_ballots["year"].max()) + 1) if not bbwaa_ballots.empty else None,
            "bref_id": None, "fangraphs_id": None, "mlb_id": None,
        }
    else:
        current = players.loc[players["player_id"] == picked_player].iloc[0].to_dict()
        st.warning(
            f"You are editing {current['player_name']}. Submitting will update this existing player."
        )

    def _txt(v):
        return "" if v is None or (isinstance(v, float) and pd.isna(v)) else str(v)

    kp = f"player_{picked_player}_{_rev('player')}"

    with st.form("player_form", enter_to_submit=False, border=True):
        c1, c2 = st.columns(2)
        with c1:
            p_first = st.text_input("First name", value=_txt(current["player_first"]), key=f"first_{kp}")
            p_last = st.text_input("Last name *", value=_txt(current["player_last"]), key=f"last_{kp}")
        with c2:
            p_middle = st.text_input("Middle", value=_txt(current["player_middle"]), key=f"middle_{kp}")
            p_suffix = st.text_input("Suffix", value=_txt(current["player_suffix"]), key=f"suffix_{kp}")

        p_first_year = st.number_input(
            "First year on ballot",
            value=int(current["first_year_on_ballot"]) if pd.notna(current["first_year_on_ballot"]) else None,
            min_value=1936, max_value=2100, step=1, format="%d", key=f"fyear_{kp}",
        )

        link_inputs = {
            col: st.text_input(
                spec["label"], value=_link_from_id(col, current[col]), key=f"{col}_{kp}",
                placeholder="Paste the player's page link",
            )
            for col, spec in PLAYER_LINKS.items()
        }


        player_submit = st.form_submit_button("Submit" if is_new_player else "Update Player")

    if is_new_player:
        st.caption("To put a new player on a year's ballot, add them here, then use Manage BBWAA Ballots.")

    if player_submit:
        record = {
            "player_first": _clean_text(p_first),
            "player_middle": _clean_text(p_middle),
            "player_last": _clean_text(p_last),
            "player_suffix": _clean_text(p_suffix),
            "first_year_on_ballot": _clean_int(p_first_year),
        }
        link_errors = []
        for col in PLAYER_LINKS:
            record[col], err = _id_from_link(col, link_inputs[col])
            if err:
                link_errors.append(err)
        new_name = _full_name(record["player_first"], record["player_middle"], record["player_last"], record["player_suffix"])
        others = players if is_new_player else players[players["player_id"] != picked_player]
        name_changed = is_new_player or new_name.lower() != str(current["player_name"]).lower()
        name_taken = name_changed and new_name.lower() in set(others["player_name"].str.lower())

        if not record["player_last"]:
            st.error("Last name is required.")
        elif link_errors:
            st.error(" ".join(link_errors))
        else:
            if name_taken:
                # Saved anyway; the warning shows after the page reloads
                st.session_state["player_dup_warning"] = (
                    f"Heads up: another player named {new_name} already exists."
                )
            with neon.session as session:
                if is_new_player:
                    saved_id = session.execute(
                        text("""
                            INSERT INTO players (player_first, player_middle, player_last, player_suffix,
                                                 first_year_on_ballot, bref_id, fangraphs_id, mlb_id)
                            VALUES (:player_first, :player_middle, :player_last, :player_suffix,
                                    :first_year_on_ballot, :bref_id, :fangraphs_id, :mlb_id)
                            RETURNING player_id
                        """),
                        record,
                    ).scalar_one()
                else:
                    session.execute(
                        text("""
                            UPDATE players
                            SET player_first = :player_first, player_middle = :player_middle,
                                player_last = :player_last, player_suffix = :player_suffix,
                                first_year_on_ballot = :first_year_on_ballot,
                                bref_id = :bref_id, fangraphs_id = :fangraphs_id, mlb_id = :mlb_id
                            WHERE player_id = :player_id
                        """),
                        {**record, "player_id": int(picked_player)},
                    )
                    saved_id = int(picked_player)
                session.commit()
            _saved(
                "player",
                f"Player {new_name} {'added' if is_new_player else 'updated'}.",
                select_key="player_pick", select_value=saved_id,
            )

#%% Manage BBWAA Ballots (create a new year's ballot or edit an existing year's)
elif page == "Manage BBWAA Ballots":
    st.subheader("Manage BBWAA Ballots", divider="red")
    _show_flash("bbwaa")

    existing_years = sorted((int(y) for y in bbwaa_ballots["year"].unique()), reverse=True)
    _apply_pending_selection("bbwaa_pick")
    picked_year = st.selectbox(
        "Ballot year",
        options=[NEW] + existing_years,
        format_func=lambda y: "Add New BBWAA Ballot" if y == NEW else str(y),
        key="bbwaa_pick",
    )

    if picked_year == NEW:
        target_year = int(st.number_input(
            "Year for the new ballot",
            value=(existing_years[0] + 1) if existing_years else datetime.now(EASTERN).year,
            min_value=1936, max_value=2100, step=1, format="%d", key="bbwaa_new_year",
        ))
    else:
        target_year = int(picked_year)

    year_exists = target_year in existing_years
    current_rows = bbwaa_ballots[bbwaa_ballots["year"] == target_year]
    current_ids = set(int(p) for p in current_rows["player_id"].dropna())

    if year_exists:
        st.warning(
            f"A {target_year} BBWAA ballot already exists ({len(current_ids)} players). "
            "Submitting will update it: players you add are put on the ballot, players you remove are taken off."
        )
        default_ids = current_ids
    else:
        # Start a new year from the holdovers on the most recent earlier ballot,
        # plus players whose first year on the ballot is this year
        first_timers = set(
            int(p) for p in players.loc[players["first_year_on_ballot"] == target_year, "player_id"]
        )
        prior_years = [y for y in existing_years if y < target_year]
        if prior_years:
            prior = prior_years[0]
            holdovers, dropped = _holdovers(prior, target_year)
        else:
            prior, holdovers, dropped = None, set(), []
        default_ids = holdovers | first_timers
        source = f"{len(holdovers)} holdovers from the {prior} ballot and " if prior else ""
        st.info(
            f"Pre-filled with {source}{len(first_timers - holdovers)} first-year players "
            f"(first year on ballot = {target_year}). Check the list before submitting."
        )
        if dropped:
            with st.expander(f"{len(dropped)} players from {prior} left off"):
                st.markdown("\n".join(f"- {name}: {why}" for name, why in dropped))

    name_by_id = {int(k): v for k, v in players.set_index("player_id")["player_name"].items()}
    all_player_ids = sorted(name_by_id, key=lambda pid: (name_by_id[pid] or "").split()[-1:] + [name_by_id[pid] or ""])
    kp = f"bbwaa_{target_year}_{_rev('bbwaa')}"

    year_info = ballot_year[ballot_year["year"] == target_year]
    cur_expected = (
        _clean_int(year_info["expected_voters"].iloc[0])
        if not year_info.empty and pd.notna(year_info["expected_voters"].iloc[0]) else None
    )
    cur_link = (
        year_info["bbwaa_ballots_link"].iloc[0]
        if not year_info.empty and pd.notna(year_info["bbwaa_ballots_link"].iloc[0]) else None
    )
    cur_announce = (
        pd.to_datetime(year_info["announcement_date"].iloc[0]).date()
        if not year_info.empty and pd.notna(year_info["announcement_date"].iloc[0]) else None
    )

    with st.form("bbwaa_form", enter_to_submit=False, border=True):
        st.subheader(f"{target_year} BBWAA Ballot", divider="red")
        chosen_ids = st.multiselect(
            "Players on the ballot",
            options=all_player_ids,
            default=[pid for pid in all_player_ids if pid in default_ids],
            format_func=lambda pid: name_by_id[pid],
            key=f"players_{kp}",
        )
        st.caption("Missing someone? Add them under Manage Players first.")
        st.subheader("Ballot Year Details", divider="red")
        expected_in = st.number_input(
            "Expected number of ballots",
            value=cur_expected, min_value=0, step=1, format="%d",
            placeholder="Not set", key=f"expected_{kp}",
        )
        link_in = st.text_input(
            "BBWAA ballots link", value=cur_link or "", key=f"link_{kp}",
        )
        announce_in = st.date_input(
            "Announcement date", value=cur_announce, format="MM/DD/YYYY", key=f"announce_{kp}", min_value=date(1900, 1, 1), max_value=date(2200, 12, 31),
        )
        bbwaa_submit = st.form_submit_button("Update Ballot" if year_exists else "Submit")

    if bbwaa_submit:
        chosen = set(int(p) for p in chosen_ids)
        to_add = sorted(chosen - current_ids)
        to_remove = sorted(current_ids - chosen)
        new_expected = _clean_int(expected_in)
        new_link = _clean_text(link_in)
        new_announce = announce_in or None
        year_changed = year_info.empty or (new_expected, new_link, new_announce) != (
            cur_expected, cur_link, cur_announce
        )

        if not chosen:
            st.error("Pick at least one player.")
        elif not to_add and not to_remove and not year_changed:
            st.info("No changes to save.")
        else:
            with neon.session as session:
                # Players can't be taken off a ballot once a voter has selected them
                blocked = []
                if to_remove:
                    blocked = session.execute(
                        text("""
                            SELECT DISTINCT p.player_name
                            FROM votes v JOIN players p USING (player_id)
                            WHERE v.year = :year AND v.player_id = ANY(:pids) AND v.is_player_selected
                            ORDER BY p.player_name
                        """),
                        {"year": target_year, "pids": to_remove},
                    ).scalars().all()

                if blocked:
                    st.error(
                        "Nothing was saved. These players have votes on "
                        f"{target_year} ballots, so they can't be removed: {', '.join(blocked)}. "
                        "Unselect them on those voters' ballots first (Manage Ballots)."
                    )
                else:
                    if to_remove:
                        # Unselected placeholder vote rows go with the ballot entry
                        session.execute(
                            text("DELETE FROM votes WHERE year = :year AND player_id = ANY(:pids)"),
                            {"year": target_year, "pids": to_remove},
                        )
                        session.execute(
                            text("DELETE FROM bbwaa_ballots WHERE year = :year AND player_id = ANY(:pids)"),
                            {"year": target_year, "pids": to_remove},
                        )
                    for pid in to_add:
                        bbwaa_id = session.execute(
                            text("""
                                INSERT INTO bbwaa_ballots (year, player_id)
                                VALUES (:year, :player_id)
                                RETURNING bbwaa_ballot_id
                            """),
                            {"year": target_year, "player_id": pid},
                        ).scalar_one()
                        # Voters who already submitted this year get an unselected row for the new player,
                        # carrying over that ballot's settings, so every ballot covers the full player list
                        session.execute(
                            text("""
                                INSERT INTO votes (
                                    ballot_id, bbwaa_ballot_id, year, voter_id, player_id,
                                    is_player_selected
                                )
                                SELECT DISTINCT ON (v.ballot_id)
                                    v.ballot_id, :bbwaa_ballot_id, v.year, v.voter_id, :player_id,
                                    false
                                FROM votes v
                                WHERE v.year = :year
                                AND NOT EXISTS (
                                    SELECT 1 FROM votes w
                                    WHERE w.ballot_id = v.ballot_id AND w.player_id = :player_id
                                )
                                ORDER BY v.ballot_id, v.vote_id
                            """),
                            {"bbwaa_ballot_id": bbwaa_id, "player_id": pid, "year": target_year},
                        )
                        # Fill in a missing first year on ballot
                        session.execute(
                            text("""
                                UPDATE players SET first_year_on_ballot = :year
                                WHERE player_id = :player_id AND first_year_on_ballot IS NULL
                            """),
                            {"year": target_year, "player_id": pid},
                        )
                    # Each ballot year has one ballot_year row; create it or update it
                    session.execute(
                        text("""
                            INSERT INTO ballot_year (year, expected_voters, bbwaa_ballots_link, announcement_date)
                            VALUES (:year, :expected, :link, :announce)
                            ON CONFLICT (year) DO UPDATE
                            SET expected_voters = EXCLUDED.expected_voters,
                                bbwaa_ballots_link = EXCLUDED.bbwaa_ballots_link,
                                announcement_date = EXCLUDED.announcement_date
                        """),
                        {"year": target_year, "expected": new_expected, "link": new_link, "announce": new_announce},
                    )
                    session.commit()

                    parts = []
                    if to_add:
                        parts.append(f"added {len(to_add)} player(s)")
                    if to_remove:
                        parts.append(f"removed {len(to_remove)} player(s)")
                    if year_changed:
                        parts.append("saved ballot year details")
                    _saved(
                        "bbwaa",
                        f"{target_year} BBWAA ballot {'updated' if year_exists else 'created'}: "
                        f"{' and '.join(parts)}; {len(chosen)} players on the ballot.",
                        select_key="bbwaa_pick", select_value=target_year,
                    )


#%% Input Final Counts (official BBWAA results: total ballots + votes per player)
elif page == "Input Final Counts":
    st.subheader("Input Final Counts", divider="red")
    _show_flash("final")

    final_years = sorted((int(y) for y in bbwaa_ballots["year"].unique()), reverse=True)
    _apply_pending_selection("final_pick")
    final_year = st.selectbox("Year", options=final_years, index=0, key="final_pick")

    # Players on that year's BBWAA ballot, sorted like Manage Ballots
    final_ballot = (
        bbwaa_ballots[bbwaa_ballots["year"] == final_year]
        .merge(players[["player_id", "player_name", "player_last", "player_first"]],
               on="player_id", how="left")
        .sort_values(
            ["player_last", "player_first", "player_name"],
            key=lambda col: (col.fillna("").astype(str).str.normalize("NFKD")
                             .str.encode("ascii", "ignore").str.decode("ascii").str.lower()),
        )
    )

    final_info = ballot_year[ballot_year["year"] == final_year]
    cur_total = (
        _clean_int(final_info["total_ballots"].iloc[0])
        if not final_info.empty and pd.notna(final_info["total_ballots"].iloc[0]) else None
    )
    kf = f"final_{final_year}_{_rev('final')}"

    # Blank ballots: BBWAA results say "including N blank ballots". A blank ballot is any
    # public ballot that year with nothing selected, named or anonymous (private ballots
    # don't count). Raising the total adds anonymous ballots with no voter for the
    # difference, so a named blank voter is never counted twice. Kept outside the form
    # so the warning updates as soon as a number is entered.
    blank_rows = read_sql(
        """
        SELECT b.ballot_id, b.voter_id IS NULL AS no_voter
        FROM ballots b
        WHERE b.year = :year AND NOT b.is_private
        AND NOT EXISTS (SELECT 1 FROM votes v WHERE v.ballot_id = b.ballot_id AND v.is_player_selected)
        ORDER BY b.ballot_id DESC
        """,
        {"year": final_year},
    )
    cur_blank = len(blank_rows)
    voterless_blank_ids = [int(x) for x in blank_rows.loc[blank_rows["no_voter"], "ballot_id"]]
    min_blank = cur_blank - len(voterless_blank_ids)

    bcol1, bcol2 = st.columns(2, vertical_alignment="bottom")
    with bcol1:
        blank_in = st.number_input(
            "Total Blank Ballots", value=cur_blank, min_value=0, step=1, format="%d",
            key=f"blank_{kf}",
        )
    with bcol2:
        st.markdown(f"Current Blank Ballot Total: **{cur_blank}**")
    blank_target = _clean_int(blank_in)
    blank_diff = 0 if blank_target is None else blank_target - cur_blank
    blank_ok = blank_target is None or blank_target >= min_blank
    if not blank_ok:
        st.error(
            f"Only {len(voterless_blank_ids)} of the {cur_blank} blank ballots have no voter, so the "
            f"total can't go below {min_blank}. Named blank ballots are never deleted here; "
            "change those in Manage Ballots."
        )
    elif blank_diff > 0:
        st.warning(
            f"You are about to create {blank_diff} blank ballot{'s' if blank_diff != 1 else ''} "
            "for unknown voters."
        )
    elif blank_diff < 0:
        st.warning(
            f"You are about to delete {-blank_diff} blank ballot{'s' if blank_diff != -1 else ''} "
            "for unknown voters."
        )
    st.caption("Blank ballot changes are saved with Save Final Counts below.")

    with st.form("final_form", enter_to_submit=False, border=True):
        st.subheader(f"{final_year} Final Counts", divider="red")
        total_in = st.number_input(
            "Total Ballots", value=cur_total, min_value=0, step=1, format="%d",
            placeholder="Not set", key=f"total_{kf}",
        )
        st.subheader("Votes per Player", divider="red")
        cols = st.columns(3)
        votes_in = {}
        for i, row in enumerate(final_ballot.itertuples(index=False)):
            saved = _clean_int(row.total_votes) if pd.notna(row.total_votes) else None
            with cols[_grid_col(i, len(final_ballot))]:
                votes_in[int(row.bbwaa_ballot_id)] = st.number_input(
                    row.player_name, value=saved, min_value=0, step=1, format="%d",
                    placeholder="Not set", key=f"votes_{kf}_{row.bbwaa_ballot_id}",
                )
        final_submit = st.form_submit_button("Save Final Counts")

    if final_submit and not blank_ok:
        st.error("Nothing was saved. Fix the Total Blank Ballots number above first.")
    elif final_submit:
        new_total = _clean_int(total_in)
        # New blank ballots are dated to the year's announcement date (today if not set)
        blank_date = (
            pd.to_datetime(final_info["announcement_date"].iloc[0]).date()
            if not final_info.empty and pd.notna(final_info["announcement_date"].iloc[0])
            else today_et()
        )
        with neon.session as session:
            for _ in range(max(blank_diff, 0)):
                # Anonymous, unverified, post-announcement ballot with no voter, plus an
                # unselected vote row for every player on that year's ballot
                new_id = session.execute(
                    text("""
                        INSERT INTO ballots (year, voter_id, is_anonymous, is_verified,
                                             is_post_announcement, added_date)
                        VALUES (:year, NULL, true, false, true, :added_date)
                        RETURNING ballot_id
                    """),
                    {"year": final_year, "added_date": blank_date},
                ).scalar_one()
                session.execute(
                    text("""
                        INSERT INTO votes (ballot_id, bbwaa_ballot_id, year, voter_id, player_id,
                                           is_player_selected)
                        SELECT :ballot_id, bbwaa_ballot_id, year, NULL, player_id, false
                        FROM bbwaa_ballots WHERE year = :year
                    """),
                    {"ballot_id": new_id, "year": final_year},
                )
            if blank_diff < 0:
                # Remove only voterless blank ballots, newest first
                drop_ids = voterless_blank_ids[:-blank_diff]
                session.execute(text("DELETE FROM votes WHERE ballot_id = ANY(:ids)"), {"ids": drop_ids})
                session.execute(
                    text("DELETE FROM ballots WHERE ballot_id = ANY(:ids) AND voter_id IS NULL"),
                    {"ids": drop_ids},
                )
            session.execute(
                text("""
                    INSERT INTO ballot_year (year, total_ballots)
                    VALUES (:year, :total)
                    ON CONFLICT (year) DO UPDATE SET total_ballots = EXCLUDED.total_ballots
                """),
                {"year": final_year, "total": new_total},
            )
            for bbwaa_id, v in votes_in.items():
                session.execute(
                    text("UPDATE bbwaa_ballots SET total_votes = :v WHERE bbwaa_ballot_id = :id"),
                    {"v": _clean_int(v), "id": bbwaa_id},
                )
            session.commit()
        filled = sum(v is not None for v in votes_in.values())
        _saved(
            "final",
            f"{final_year} final counts saved: {filled} of {len(votes_in)} players have vote totals"
            + (f", {new_total} total ballots" if new_total is not None else ", total ballots not set")
            + (f", {blank_diff} blank ballots added." if blank_diff > 0
               else f", {-blank_diff} blank ballots removed." if blank_diff < 0 else "."),
            select_key="final_pick", select_value=final_year,
        )


#%% Manual Overwrites (votes.force_change: count a vote as gained/lost by hand)
elif page == "Manual Overwrites":
    st.subheader("Manual Overwrites", divider="red")
    st.caption(
        "Turn a vote's override on to count it as a change on the public site: a ticked vote "
        "counts as Gained, an unticked one as Lost. It only counts where the normal rule can't "
        "compare to last year (this ballot or last year's is anonymous, last year's is private, "
        "or there's no last-year vote for that player), so a vote is never counted twice."
    )
    _show_flash("force")

    force_years = sorted((int(y) for y in bbwaa_ballots["year"].unique()), reverse=True)
    _apply_pending_selection("force_year")
    force_year = st.selectbox("Year", options=force_years, index=0, key="force_year")

    # Voters with a ballot that year, sorted by last name
    year_ballots = read_sql(
        """
        SELECT b.ballot_id, b.voter_id, b.is_anonymous, v.voter_name, v.voter_last, v.voter_first
        FROM ballots b JOIN voters v ON v.voter_id = b.voter_id
        WHERE b.year = :year AND NOT b.is_private
        """,
        {"year": force_year},
    ).sort_values(
        ["voter_last", "voter_first", "voter_name"],
        key=lambda col: (col.fillna("").astype(str).str.normalize("NFKD")
                         .str.encode("ascii", "ignore").str.decode("ascii").str.lower()),
    )
    if year_ballots.empty:
        st.info(f"No ballots entered for {force_year}.")
        st.stop()

    ballot_by_id = {int(r.ballot_id): r for r in year_ballots.itertuples(index=False)}
    _apply_pending_selection("force_ballot")
    if st.session_state.get("force_ballot") not in ballot_by_id:
        st.session_state.pop("force_ballot", None)
    force_ballot_id = st.selectbox(
        "Voter",
        options=list(ballot_by_id),
        format_func=lambda bid: ballot_by_id[bid].voter_name
        + (" (anonymous)" if bool(ballot_by_id[bid].is_anonymous) else ""),
        key="force_ballot",
    )
    fb = ballot_by_id[force_ballot_id]

    # This ballot's votes, plus the same voter's vote for each player last year
    ballot_votes = read_sql(
        """
        SELECT v.vote_id, v.player_id, v.is_player_selected, v.force_change,
               p.player_name, p.player_last, p.player_first, p.first_year_on_ballot,
               pv.is_player_selected AS prev_selected
        FROM votes v
        JOIN players p ON p.player_id = v.player_id
        LEFT JOIN votes pv ON pv.voter_id = v.voter_id AND pv.player_id = v.player_id
                          AND pv.year = v.year - 1
        WHERE v.ballot_id = :ballot_id
        """,
        {"ballot_id": force_ballot_id},
    ).drop_duplicates("vote_id").sort_values(
        ["player_last", "player_first", "player_name"],
        key=lambda col: (col.fillna("").astype(str).str.normalize("NFKD")
                         .str.encode("ascii", "ignore").str.decode("ascii").str.lower()),
    )
    prev_ballot = read_sql(
        "SELECT is_anonymous, is_private FROM ballots WHERE voter_id = :vid AND year = :year",
        {"vid": int(fb.voter_id), "year": force_year - 1},
    )
    this_anon = bool(fb.is_anonymous)
    prev_anon = not prev_ballot.empty and bool(prev_ballot["is_anonymous"].fillna(False).any())
    # Private ballots have no votes, so like anonymous they can't be compared to
    prev_private = not prev_ballot.empty and bool(prev_ballot["is_private"].fillna(False).any())
    if prev_ballot.empty:
        last_year_note = f"no {force_year - 1} ballot, so there's nothing to compare to"
    elif prev_private:
        last_year_note = (f"{force_year - 1} ballot is private (votes unknown), "
                          "so there's nothing to compare to")
    elif prev_anon:
        last_year_note = f"{force_year - 1} ballot is anonymous"
    else:
        last_year_note = f"{force_year - 1} ballot is named"
    st.info(
        f"This ballot is {'anonymous' if this_anon else 'named'}; {last_year_note}. "
        f"{int(ballot_votes['is_player_selected'].fillna(False).sum())} players selected."
    )

    def _normal_rule_applies(r):
        """Same test as the site: both ballots named (not anonymous or private), a vote last year, not a first-year player."""
        first_year = r.first_year_on_ballot
        is_new = pd.notna(first_year) and int(first_year) == force_year
        return (not this_anon and not prev_anon and not prev_private
                and pd.notna(r.prev_selected) and not is_new)

    kf = f"force_{force_ballot_id}_{_rev('force')}"
    with st.form("force_form", enter_to_submit=False, border=True):
        st.subheader(f"{fb.voter_name}, {force_year}", divider="red")
        cols = st.columns(3)
        toggles = {}
        for i, r in enumerate(ballot_votes.itertuples(index=False)):
            sel = bool(r.is_player_selected) if pd.notna(r.is_player_selected) else False
            normal = _normal_rule_applies(r)
            label = f"{'✅' if sel else '⬜'} {r.player_name}"
            with cols[_grid_col(i, len(ballot_votes))]:
                toggles[int(r.vote_id)] = st.toggle(
                    label,
                    value=bool(r.force_change),
                    key=f"{kf}_{r.vote_id}",
                    # Already counted by the normal rule, so an override wouldn't do anything
                    disabled=normal and not bool(r.force_change),
                    help=("Already compared to last year's vote by the normal rule."
                          if normal else
                          f"On: counts as {'Gained' if sel else 'Lost'}."),
                )
        st.caption("✅ selected  ⬜ not selected. Greyed-out toggles are already counted by the normal rule.")
        force_submit = st.form_submit_button("Save Overwrites")

    if force_submit:
        changed = {vid: on for vid, on in toggles.items()
                   if on != bool(ballot_votes.set_index("vote_id").at[vid, "force_change"])}
        if changed:
            with neon.session as session:
                for vid, on in changed.items():
                    session.execute(
                        text("UPDATE votes SET force_change = :on WHERE vote_id = :id"),
                        {"on": on, "id": vid},
                    )
                session.commit()
        n_on = sum(toggles.values())
        st.session_state["force_year_next"] = force_year
        _saved(
            "force",
            f"{fb.voter_name} {force_year}: {len(changed)} change(s) saved; "
            f"{n_on} vote(s) now overridden on this ballot.",
            select_key="force_ballot", select_value=force_ballot_id,
        )

    # Every override in the year, for a quick check
    flagged = read_sql(
        """
        SELECT vo.voter_name AS "Voter", p.player_name AS "Player",
               CASE WHEN v.is_player_selected THEN 'Gained' ELSE 'Lost' END AS "Counts as",
               b.is_anonymous AS "Anonymous"
        FROM votes v
        JOIN voters vo ON vo.voter_id = v.voter_id
        JOIN players p ON p.player_id = v.player_id
        JOIN ballots b ON b.ballot_id = v.ballot_id
        WHERE v.year = :year AND v.force_change
        ORDER BY vo.voter_last, vo.voter_first, p.player_last, p.player_first
        """,
        {"year": force_year},
    )
    st.subheader(f"All {force_year} overrides ({len(flagged)})", divider="red")
    if flagged.empty:
        st.caption("None yet.")
    else:
        st.dataframe(flagged, hide_index=True, width="stretch")


#%% Publish Site
elif page == "Publish Site":
    publish_panel()
