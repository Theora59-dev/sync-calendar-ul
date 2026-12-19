#!/usr/bin/env python3
"""
Filter UL (ADE) iCal feeds for a specific student profile.

Reads one or more .ics sources (URLs or local files), keeps only relevant
events, deduplicates them, and writes a cleaned .ics calendar.

Configuration is done via environment variables (see sync_ul_calendar.sh).
"""
from __future__ import annotations

import os
import re
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Tuple

# ------------------------- config (env) -------------------------
TD_GROUP = os.environ.get("TD_GROUP", "2").strip()
TP_GROUP = os.environ.get("TP_GROUP", "3").strip()
# Comma-separated anglais group letters to keep (e.g. "C"). Empty = keep none.
ANGLAIS_GROUPS = [g.strip().upper() for g in os.environ.get("ANGLAIS_GROUPS", "").split(",") if g.strip()]
# Comma-separated keywords; if any appears in SUMMARY+DESCRIPTION, event is excluded.
EXCLUDE_PATTERNS = [p.strip() for p in os.environ.get(
    "EXCLUDE_PATTERNS",
    "Initialisation à la visualisation,IVI"
).split(",") if p.strip()]
# Extra include regex (case-insensitive) - if matches, keep (on top of normal rules).
EXTRA_INCLUDE = os.environ.get("EXTRA_INCLUDE", "").strip()
# Extra exclude regex.
EXTRA_EXCLUDE = os.environ.get("EXTRA_EXCLUDE", "").strip()

CAL_NAME = os.environ.get("CAL_NAME", "UL - Cours")
CAL_NAME_REST = os.environ.get("CAL_NAME_REST", "UL - Autres groupes")
OUTPUT = os.environ.get("OUTPUT", "").strip()
OUTPUT_REST = os.environ.get("OUTPUT_REST", "").strip()
SOURCES = [s for s in os.environ.get("SOURCES", "").split("||") if s.strip()]

# Rolling window used when a source contains __firstDate__/__lastDate__ placeholders.
WINDOW_PAST_DAYS = int(os.environ.get("WINDOW_PAST_DAYS", "14"))
WINDOW_FUTURE_DAYS = int(os.environ.get("WINDOW_FUTURE_DAYS", "120"))


def log(msg: str) -> None:
    print(f"[sync-ul] {msg}", file=sys.stderr)


def unfold(text: str) -> str:
    # RFC5545 line folding: CRLF followed by space/tab continues previous line
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"\n[ \t]", "", text)


def fold(line: str, limit: int = 75) -> str:
    # Fold long lines (simple byte-safe-ish for ascii/utf-8 content)
    if len(line.encode("utf-8")) <= limit:
        return line
    out = []
    cur = ""
    cur_len = 0
    for ch in line:
        b = len(ch.encode("utf-8"))
        if cur and cur_len + b > limit:
            out.append(cur)
            cur = " " + ch
            cur_len = 1 + b
        else:
            cur += ch
            cur_len += b
    out.append(cur)
    return "\r\n".join(out)


def parse_events(ics: str) -> Tuple[List[str], List[Dict[str, str]]]:
    lines = unfold(ics).split("\n")
    # keep top-level headers (everything outside VEVENT)
    header: List[str] = []
    events: List[Dict[str, str]] = []
    in_event = False
    cur: Dict[str, str] = {}
    cur_raw: List[str] = []
    for line in lines:
        if line == "BEGIN:VEVENT":
            in_event = True
            cur = {}
            cur_raw = [line]
            continue
        if line == "END:VEVENT":
            cur_raw.append(line)
            cur["__raw__"] = "\n".join(cur_raw)
            events.append(cur)
            in_event = False
            continue
        if in_event:
            cur_raw.append(line)
            if ":" in line:
                k, v = line.split(":", 1)
                # property name without params (e.g. DTSTART;TZID=...)
                kbase = k.split(";", 1)[0].upper()
                # keep first value; also store full line for reconstruction
                cur.setdefault(kbase, v)
                cur.setdefault(kbase + "__line__", line)
        else:
            if line and not line.startswith("BEGIN:VCALENDAR") and not line.startswith("END:VCALENDAR"):
                header.append(line)
    return header, events


def get_prop(event: Dict[str, str], name: str) -> str:
    return event.get(name.upper(), "")


def normalize(text: str) -> str:
    # unfold artifacts already handled; normalize spaces
    return re.sub(r"\s+", " ", text).strip()


def event_text(event: Dict[str, str]) -> str:
    return normalize(get_prop(event, "SUMMARY") + " " + get_prop(event, "DESCRIPTION"))


def matches_any(patterns: List[str], text: str) -> bool:
    low = text.lower()
    return any(p.lower() in low for p in patterns if p)


def has_group_number(text: str, kind: str, group: str) -> bool:
    # Match TP3, TP 3, TP03 etc. but not TP02 when group=3.
    # kind is 'TP' or 'TD'
    g = str(int(group))  # normalize "03" -> "3"
    pat = rf"(?<![A-Za-z]){re.escape(kind)}\s*0*{re.escape(g)}(?!\d)"
    return re.search(pat, text, re.IGNORECASE) is not None


def has_any_group_number(text: str, kind: str) -> bool:
    return re.search(rf"(?<![A-Za-z]){re.escape(kind)}\s*\d+", text, re.IGNORECASE) is not None


def is_anglais_other_group(text: str) -> bool:
    # "TP Groupe A Anglais..." / "Groupe B Anglais"
    m = re.search(r"Groupe\s+([A-Z])\s+Anglais", text, re.IGNORECASE)
    if not m:
        return False
    grp = m.group(1).upper()
    return grp not in ANGLAIS_GROUPS


def is_anglais_event(text: str) -> bool:
    return re.search(r"\bAnglais\b", text, re.IGNORECASE) is not None


def is_eval(text: str) -> bool:
    # Common eval markers in ADE naming
    pats = [
        r"(?<![A-Za-z])CC\d*(?![A-Za-z])",
        r"\bcontr[oô]le\b",
        r"\bexamen?\b",
        r"\bpartiel\b",
        r"\brattrapage\b",
        r"\b2nd\s+chance\b",
        r"\bsoutenance\b",
    ]
    return any(re.search(p, text, re.IGNORECASE) for p in pats)


def is_promo_notice(text: str) -> bool:
    # Promo-wide mandatory notices / meetings (kept by default)
    pats = [
        r"\br[ée]union\s+obligatoire\b",
        r"\bobligatoire\b",
    ]
    return any(re.search(p, text, re.IGNORECASE) for p in pats)


def is_cm(text: str) -> bool:
    return re.search(r"(?<![A-Za-z])CM(?![A-Za-z])", text) is not None


def is_td(text: str) -> bool:
    return re.search(r"(?<![A-Za-z])TD(?![A-Za-z0-9])|(?<![A-Za-z])TD\s*\d+", text, re.IGNORECASE) is not None


def is_tp(text: str) -> bool:
    return re.search(r"(?<![A-Za-z])TP(?![A-Za-z0-9])|(?<![A-Za-z])TP\s*\d+", text, re.IGNORECASE) is not None


def keep_event(event: Dict[str, str]) -> Tuple[bool, str]:
    summary = normalize(get_prop(event, "SUMMARY"))
    text = event_text(event)

    if EXTRA_EXCLUDE and re.search(EXTRA_EXCLUDE, text, re.IGNORECASE):
        return False, "extra_exclude"
    if matches_any(EXCLUDE_PATTERNS, text):
        return False, "excluded_option"
    if EXTRA_INCLUDE and re.search(EXTRA_INCLUDE, text, re.IGNORECASE):
        return True, "extra_include"

    # Evals / controls: keep (promo-wide or otherwise important). 
    if is_eval(text):
        # but drop anglais oral controls for other groups when group is specified
        if is_anglais_event(text) and is_anglais_other_group(text):
            return False, "anglais_other_group"
        return True, "eval"

    # Promo-wide mandatory notices (e.g. réunion obligatoire)
    if is_promo_notice(text):
        return True, "promo_notice"

    # CM: keep unless excluded above
    if is_cm(text):
        return True, "cm"

    # Anglais group-specific events (TP Groupe X Anglais)
    if is_anglais_event(text):
        if is_anglais_other_group(text):
            return False, "anglais_other_group"
        if ANGLAIS_GROUPS:
            # explicitly configured group and it matched
            m = re.search(r"Groupe\s+([A-Z])\s+Anglais", text, re.IGNORECASE)
            if m and m.group(1).upper() in ANGLAIS_GROUPS:
                return True, "anglais_group"
        # no group configured and it's a group-specific anglais event => drop
        if re.search(r"Groupe\s+[A-Z]\s+Anglais", text, re.IGNORECASE):
            return False, "anglais_group_not_selected"
        return True, "anglais"

    # TD events
    if is_td(summary) or is_td(text):
        if has_any_group_number(summary, "TD") or has_any_group_number(text, "TD"):
            if has_group_number(summary, "TD", TD_GROUP) or has_group_number(text, "TD", TD_GROUP):
                return True, "td_my_group"
            return False, "td_other_group"
        # TD with no number (e.g. option TD) => keep
        return True, "td_no_group"

    # TP events
    if is_tp(summary) or is_tp(text):
        if has_any_group_number(summary, "TP") or has_any_group_number(text, "TP"):
            if has_group_number(summary, "TP", TP_GROUP) or has_group_number(text, "TP", TP_GROUP):
                return True, "tp_my_group"
            return False, "tp_other_group"
        return True, "tp_no_group"

    # Non-classified: drop by default (keeps calendar clean)
    return False, "unmatched"


def fetch_source(src: str) -> str:
    # Expand date placeholders
    today = datetime.now().date()
    first = (today - timedelta(days=WINDOW_PAST_DAYS)).isoformat()
    last = (today + timedelta(days=WINDOW_FUTURE_DAYS)).isoformat()
    url = src.replace("__firstDate__", first).replace("__lastDate__", last)
    if re.match(r"^https?://", url, re.IGNORECASE):
        log(f"fetch: {url}")
        req = urllib.request.Request(url, headers={"User-Agent": "sync-ul-calendar/1.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read().decode("utf-8", errors="replace")
    else:
        log(f"read: {url}")
        with open(url, "r", encoding="utf-8", errors="replace") as f:
            return f.read()


def event_key(event: Dict[str, str]) -> str:
    # Prefer UID; fall back to SUMMARY+DTSTART+DTEND
    uid = get_prop(event, "UID").strip()
    if uid:
        return "uid:" + uid
    return "sig:" + "|".join([
        get_prop(event, "SUMMARY").strip(),
        get_prop(event, "DTSTART").strip(),
        get_prop(event, "DTEND").strip(),
    ])


def event_quality(event: Dict[str, str]) -> tuple:
    """Score a duplicate: prefer the most recent, then the most complete version.

    ADE exports the same UID several times (once per group), often with an
    empty LOCATION/DESCRIPTION and once with the full room/teacher details.
    Keeping the highest-scoring copy makes sources complete each other.
    """
    def num(s: str) -> int:
        try:
            return int(s.strip())
        except (ValueError, AttributeError):
            return 0
    loc = get_prop(event, "LOCATION").strip()
    desc = get_prop(event, "DESCRIPTION").strip()
    return (
        num(get_prop(event, "SEQUENCE")),
        get_prop(event, "LAST-MODIFIED").strip(),
        bool(loc),
        len(desc),
        bool(get_prop(event, "SUMMARY").strip()),
    )


def format_dtstamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def build_calendar(events: List[Dict[str, str]], name: str) -> str:
    out: List[str] = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//sync-ul-calendar//FR",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        fold(f"X-WR-CALNAME:{name}"),
        "X-WR-TIMEZONE:Europe/Paris",
    ]
    for ev in events:
        raw = ev.get("__raw__", "")
        if not raw:
            continue
        # Re-emit raw event lines but ensure folded form uses CRLF
        for line in raw.split("\n"):
            if line == "":
                continue
            out.append(fold(line))
    out.append("END:VCALENDAR")
    return "\r\n".join(out) + "\r\n"


def main() -> int:
    if not SOURCES:
        log("ERROR: SOURCES is empty (separate multiple sources with '||')")
        return 2
    if not OUTPUT:
        log("ERROR: OUTPUT is empty")
        return 2

    # Collect every event from every source first. When several sources export
    # the same UID, keep the most recent/complete version so the calendars
    # complement each other instead of overwriting with an empty duplicate.
    unique: Dict[str, Dict[str, str]] = {}
    duplicates = 0
    for src in SOURCES:
        try:
            ics = fetch_source(src)
        except Exception as e:
            log(f"ERROR fetching {src}: {e}")
            return 1
        _, events = parse_events(ics)
        log(f"source events: {len(events)} ({src[:80]}{'...' if len(src)>80 else ''})")
        for ev in events:
            k = event_key(ev)
            if k in unique:
                duplicates += 1
                if event_quality(ev) > event_quality(unique[k]):
                    unique[k] = ev
            else:
                unique[k] = ev

    kept: List[Dict[str, str]] = []
    rest: List[Dict[str, str]] = []
    stats: Dict[str, int] = {"duplicates_merged": duplicates}

    for ev in unique.values():
        ok, reason = keep_event(ev)
        stats[reason] = stats.get(reason, 0) + 1
        if ok:
            kept.append(ev)
        else:
            # "rest" = everything not in your personal calendar (other groups, excluded options, etc.)
            rest.append(ev)

    # Sort by DTSTART for stable output
    def sort_key(ev: Dict[str, str]) -> str:
        return get_prop(ev, "DTSTART") or ""
    kept.sort(key=sort_key)
    rest.sort(key=sort_key)

    cal = build_calendar(kept, CAL_NAME)
    os.makedirs(os.path.dirname(os.path.abspath(OUTPUT)), exist_ok=True)
    with open(OUTPUT, "w", encoding="utf-8", newline="") as f:
        f.write(cal)

    log(f"wrote: {OUTPUT}")
    log(f"kept: {len(kept)} events")

    if OUTPUT_REST:
        cal_rest = build_calendar(rest, CAL_NAME_REST)
        os.makedirs(os.path.dirname(os.path.abspath(OUTPUT_REST)), exist_ok=True)
        with open(OUTPUT_REST, "w", encoding="utf-8", newline="") as f:
            f.write(cal_rest)
        log(f"wrote: {OUTPUT_REST}")
        log(f"rest: {len(rest)} events")

    for k in sorted(stats):
        log(f"  {k}: {stats[k]}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
