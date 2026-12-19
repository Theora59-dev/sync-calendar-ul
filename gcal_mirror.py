#!/usr/bin/env python3
"""
Mirror filtered ADE .ics calendars to Google Calendar (true sync).

- Reads one or more (ics_path -> Google calendar) mappings.
- OAuth2 (installed app) with local token storage (no third-party deps).
- Upserts events by iCalUID and DELETES events that are no longer present
  in the source ICS within the managed time window. This means moves,
  modifications and cancellations in ADE are reflected in Google Calendar.

Usage:
  python3 gcal_mirror.py --auth                # one-time OAuth (opens browser)
  python3 gcal_mirror.py --list-calendars      # show available calendars + IDs
  python3 gcal_mirror.py                       # run mirror (default mapping)

Config (env or config.env loaded by sync_ul_calendar.sh is not read here;
       pass env vars or use defaults below):
  GCAL_CREDENTIALS  path to OAuth client credentials JSON (default: ./credentials.json)
  GCAL_TOKEN        path to stored token JSON (default: ./token.json)
  GCAL_CALENDAR     target calendar name or ID for "my courses" (default: "UL - Cours")
  GCAL_CALENDAR_REST target calendar name or ID for "rest" (default: "UL - Autres groupes")
  OUT_ICS           source ics for my courses (default: ./out/ul_cours.ics)
  OUT_ICS_REST      source ics for rest (default: ./out/ul_autres.ics)
  WINDOW_PAST_DAYS / WINDOW_FUTURE_DAYS  deletion window (defaults: 14/120)

Prereqs (one-time, in Google Cloud Console):
  1. Create a project, enable "Google Calendar API".
  2. Configure OAuth consent screen (External is fine; add yourself as test user).
  3. Create OAuth client ID -> type "Desktop app" -> download JSON as credentials.json.
  4. Run: python3 gcal_mirror.py --auth
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Dict, List, Optional, Tuple

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

def _load_dotenv():
    # Load simple KEY=VALUE lines from config.env (same config as sync_ul_calendar.sh)
    # without overriding already-exported environment variables.
    for name in ("config.env",):
        p = os.path.join(SCRIPT_DIR, name)
        if not os.path.exists(p):
            continue
        for line in open(p, "r", encoding="utf-8", errors="replace"):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v

_load_dotenv()

CREDENTIALS_FILE = os.environ.get("GCAL_CREDENTIALS", os.path.join(SCRIPT_DIR, "credentials.json"))
TOKEN_FILE = os.environ.get("GCAL_TOKEN", os.path.join(SCRIPT_DIR, "token.json"))
CAL_NAME = os.environ.get("GCAL_CALENDAR", "UL - Cours")
CAL_NAME_REST = os.environ.get("GCAL_CALENDAR_REST", "UL - Autres groupes")
ICS_PATH = os.environ.get("OUT_ICS", os.path.join(SCRIPT_DIR, "out", "ul_cours.ics"))
ICS_PATH_REST = os.environ.get("OUT_ICS_REST", os.path.join(SCRIPT_DIR, "out", "ul_autres.ics"))
WINDOW_PAST_DAYS = int(os.environ.get("WINDOW_PAST_DAYS", "14"))
WINDOW_FUTURE_DAYS = int(os.environ.get("WINDOW_FUTURE_DAYS", "120"))

SCOPES = ["https://www.googleapis.com/auth/calendar"]
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API_BASE = "https://www.googleapis.com/calendar/v3"


def log(msg: str) -> None:
    print(f"[gcal-mirror] {msg}", file=sys.stderr)


# -------------------------- ICS parsing --------------------------

def unfold(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"\n[ \t]", "", text)


def parse_ics_events(path: str) -> List[Dict[str, str]]:
    text = open(path, "r", encoding="utf-8", errors="replace").read()
    lines = unfold(text).split("\n")
    events: List[Dict[str, str]] = []
    in_event = False
    cur: Dict[str, str] = {}
    for line in lines:
        if line == "BEGIN:VEVENT":
            in_event = True
            cur = {}
            continue
        if line == "END:VEVENT":
            in_event = False
            events.append(cur)
            continue
        if in_event and ":" in line:
            k, v = line.split(":", 1)
            kbase = k.split(";", 1)[0].upper()
            # keep the raw property line key for DTSTART/DTEND params if needed
            cur.setdefault(kbase, v)
            cur.setdefault(kbase + "__params__", k.split(";", 1)[1] if ";" in k else "")
    return events


def ics_dt_to_google(value: str, params: str = "") -> Dict[str, str]:
    """Convert an ICS DTSTART/DTEND value to Google Calendar start/end object."""
    value = value.strip()
    params = params or ""
    # All-day: VALUE=DATE or YYYYMMDD
    if "VALUE=DATE" in params.upper() or (re.fullmatch(r"\d{8}", value)):
        # YYYYMMDD
        d = value[:8]
        return {"date": f"{d[0:4]}-{d[4:6]}-{d[6:8]}"}
    # Date-time: YYYYMMDDTHHMMSSZ or YYYYMMDDTHHMMSS
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(Z?)", value)
    if not m:
        # Fallback: try to pass through
        return {"dateTime": value}
    y, mo, d, hh, mm, ss, z = m.groups()
    if z == "Z":
        return {"dateTime": f"{y}-{mo}-{d}T{hh}:{mm}:{ss}Z", "timeZone": "UTC"}
    # floating/local time (no Z) - treat as Europe/Paris (ADE source TZ)
    # Look for TZID in params
    tz = "Europe/Paris"
    tz_m = re.search(r"TZID=([^;:]+)", params, re.IGNORECASE)
    if tz_m:
        tz = tz_m.group(1)
    return {"dateTime": f"{y}-{mo}-{d}T{hh}:{mm}:{ss}", "timeZone": tz}


def parse_ics_dt_utc(value: str) -> Optional[datetime]:
    """Parse ICS datetime to aware UTC datetime for comparisons."""
    value = value.strip()
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z?", value)
    if m:
        y, mo, d, hh, mm, ss = (int(x) for x in m.groups())
        return datetime(y, mo, d, hh, mm, ss, tzinfo=timezone.utc)
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", value)
    if m:
        y, mo, d = (int(x) for x in m.groups())
        return datetime(y, mo, d, tzinfo=timezone.utc)
    return None


MANAGED_BY = "sync-ul-calendar"

def event_to_google_body(ev: Dict[str, str]) -> Dict:
    body: Dict = {
        "iCalUID": ev.get("UID", "").strip(),
        "summary": ev.get("SUMMARY", "").strip() or "(sans titre)",
        "extendedProperties": {"private": {"managedBy": MANAGED_BY}},
    }
    loc = ev.get("LOCATION", "").strip()
    if loc:
        body["location"] = loc
    desc = ev.get("DESCRIPTION", "")
    # Unescape basic ICS escapes
    desc = desc.replace("\\n", "\n").replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\")
    desc = desc.strip()
    if desc:
        body["description"] = desc

    dtstart = ev.get("DTSTART", "")
    dtend = ev.get("DTEND", "")
    if dtstart:
        body["start"] = ics_dt_to_google(dtstart, ev.get("DTSTART__params__", ""))
    if dtend:
        body["end"] = ics_dt_to_google(dtend, ev.get("DTEND__params__", ""))
    # Fallback: if no DTEND, set end = start (Google requires end)
    if "start" in body and "end" not in body:
        body["end"] = dict(body["start"])
    return body

# -------------------------- OAuth2 --------------------------

def load_credentials() -> Dict:
    if not os.path.exists(CREDENTIALS_FILE):
        log(f"ERROR: credentials file not found: {CREDENTIALS_FILE}")
        log("Create an OAuth Desktop client in Google Cloud Console and download the JSON there.")
        sys.exit(2)
    data = json.load(open(CREDENTIALS_FILE, "r", encoding="utf-8"))
    # handle "installed" or "web" wrapper
    if "installed" in data:
        return data["installed"]
    if "web" in data:
        return data["web"]
    return data


def load_token() -> Optional[Dict]:
    if not os.path.exists(TOKEN_FILE):
        return None
    try:
        return json.load(open(TOKEN_FILE, "r", encoding="utf-8"))
    except Exception:
        return None


def save_token(token: Dict) -> None:
    with open(TOKEN_FILE, "w", encoding="utf-8") as f:
        json.dump(token, f, indent=2)
    try:
        os.chmod(TOKEN_FILE, 0o600)
    except Exception:
        pass


def refresh_access_token(creds: Dict, token: Dict) -> Dict:
    body = urllib.parse.urlencode({
        "client_id": creds["client_id"],
        "client_secret": creds.get("client_secret", ""),
        "refresh_token": token["refresh_token"],
        "grant_type": "refresh_token",
    }).encode()
    req = urllib.request.Request(TOKEN_URL, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        resp = urllib.request.urlopen(req, timeout=30)
        new = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        raise RuntimeError(f"token refresh failed: {e.code} {detail}")
    token["access_token"] = new["access_token"]
    token["expires_at"] = int(time.time()) + int(new.get("expires_in", 3600)) - 60
    if "refresh_token" in new:
        token["refresh_token"] = new["refresh_token"]
    save_token(token)
    return token


def get_access_token() -> str:
    creds = load_credentials()
    token = load_token()
    if not token or "refresh_token" not in token:
        log("ERROR: no token found. Run: python3 gcal_mirror.py --auth")
        sys.exit(2)
    if not token.get("access_token") or int(token.get("expires_at", 0)) <= int(time.time()) + 30:
        token = refresh_access_token(creds, token)
    return token["access_token"]


def do_auth() -> None:
    creds = load_credentials()
    redirect_uri = "http://127.0.0.1:8765/"
    params = {
        "client_id": creds["client_id"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
    }
    url = AUTH_URL + "?" + urllib.parse.urlencode(params)

    code_holder: Dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if "code" in qs:
                code_holder["code"] = qs["code"][0]
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"<h2>OK - tu peux fermer cet onglet et revenir au terminal.</h2>")
            else:
                err = qs.get("error", ["unknown"])[0]
                code_holder["error"] = err
                self.send_response(400)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(f"Auth error: {err}".encode())
        def log_message(self, fmt, *args):  # silence
            return

    server = HTTPServer(("127.0.0.1", 8765), Handler)
    log("Opening browser for Google OAuth consent...")
    log(f"If it doesn't open, visit this URL manually:\n{url}")
    try:
        import webbrowser
        webbrowser.open(url)
    except Exception:
        pass

    while "code" not in code_holder and "error" not in code_holder:
        server.handle_request()
    server.server_close()

    if "error" in code_holder:
        log(f"ERROR: OAuth failed: {code_holder['error']}")
        sys.exit(1)

    code = code_holder["code"]
    body = urllib.parse.urlencode({
        "client_id": creds["client_id"],
        "client_secret": creds.get("client_secret", ""),
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
    }).encode()
    req = urllib.request.Request(TOKEN_URL, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        resp = urllib.request.urlopen(req, timeout=30)
        token = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        log(f"ERROR: token exchange failed: {e.code} {detail}")
        sys.exit(1)
    if "refresh_token" not in token:
        log("ERROR: no refresh_token received. Re-run with prompt=consent or remove app access and retry.")
        sys.exit(1)
    token["expires_at"] = int(time.time()) + int(token.get("expires_in", 3600)) - 60
    save_token(token)
    log(f"Token saved to {TOKEN_FILE}")

# -------------------------- Google Calendar API --------------------------

def api_request(method: str, path: str, params: Dict = None, body: Dict = None, retry: int = 3) -> Dict:
    token = get_access_token()
    url = API_BASE + path
    if params:
        url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    data = None
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    for attempt in range(retry):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            resp = urllib.request.urlopen(req, timeout=40)
            raw = resp.read()
            if not raw:
                return {}
            return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            # 404 for delete/get on missing is caller-handled
            if e.code == 401 and attempt == 0:
                # refresh and retry once
                creds = load_credentials()
                tok = load_token() or {}
                if "refresh_token" in tok:
                    refresh_access_token(creds, tok)
                    headers["Authorization"] = f"Bearer {get_access_token()}"
                    continue
            if e.code == 429 or e.code >= 500:
                wait = 2 * (attempt + 1)
                log(f"API {e.code}, retrying in {wait}s...")
                time.sleep(wait)
                continue
            raise RuntimeError(f"API {method} {path} failed: {e.code} {detail}")
    raise RuntimeError(f"API {method} {path} failed after retries")


def api_request_allow_404(method: str, path: str, **kwargs) -> Optional[Dict]:
    try:
        return api_request(method, path, **kwargs)
    except RuntimeError as e:
        if " 404 " in str(e):
            return None
        raise


def list_calendars() -> List[Dict]:
    items: List[Dict] = []
    page_token = None
    while True:
        params = {"maxResults": 250}
        if page_token:
            params["pageToken"] = page_token
        res = api_request("GET", "/users/me/calendarList", params=params)
        items.extend(res.get("items", []))
        page_token = res.get("nextPageToken")
        if not page_token:
            break
    return items


def resolve_calendar_id(name_or_id: str) -> str:
    # If it looks like a calendar ID (contains @ or is long), try as-is first
    cals = list_calendars()
    # exact ID match
    for c in cals:
        if c.get("id") == name_or_id:
            return c["id"]
    # exact summary match (case-insensitive)
    lower = name_or_id.lower().strip()
    matches = [c for c in cals if (c.get("summary", "").strip().lower() == lower)]
    if len(matches) == 1:
        return matches[0]["id"]
    if len(matches) > 1:
        ids = ", ".join(m.get("id", "?") for m in matches)
        raise RuntimeError(f"Multiple calendars named '{name_or_id}': {ids}. Use a calendar ID instead.")
    # no match
    available = ", ".join(c.get("summary", "?") for c in cals[:20])
    raise RuntimeError(f"Calendar '{name_or_id}' not found. Available: {available}")


def list_events_in_window(calendar_id: str, time_min: str, time_max: str) -> List[Dict]:
    items: List[Dict] = []
    page_token = None
    while True:
        params = {
            "singleEvents": "true",  # expand recurring instances (we don't use recurring, but safe)
            "showDeleted": "false",
            "timeMin": time_min,
            "timeMax": time_max,
            "maxResults": 2500,
        }
        if page_token:
            params["pageToken"] = page_token
        res = api_request("GET", f"/calendars/{urllib.parse.quote(calendar_id, safe='')}/events", params=params)
        items.extend(res.get("items", []))
        page_token = res.get("nextPageToken")
        if not page_token:
            break
    return items

# -------------------------- Mirror logic --------------------------

def event_signature(body: Dict) -> str:
    """Signature for change detection."""
    start = body.get("start", {})
    end = body.get("end", {})
    return json.dumps({
        "summary": body.get("summary", ""),
        "location": body.get("location", ""),
        "description": body.get("description", ""),
        "start": start.get("dateTime") or start.get("date"),
        "startTz": start.get("timeZone", ""),
        "end": end.get("dateTime") or end.get("date"),
        "endTz": end.get("timeZone", ""),
    }, sort_keys=True, ensure_ascii=False)


def mirror_one(ics_path: str, calendar_name: str) -> Tuple[int, int, int]:
    if not os.path.exists(ics_path):
        raise RuntimeError(f"ICS not found: {ics_path}. Run sync_ul_calendar.sh first.")

    calendar_id = resolve_calendar_id(calendar_name)
    log(f"calendar '{calendar_name}' -> {calendar_id}")

    events = parse_ics_events(ics_path)
    # build desired map by iCalUID
    desired: Dict[str, Dict] = {}
    for ev in events:
        body = event_to_google_body(ev)
        uid = body.get("iCalUID", "").strip()
        if not uid:
            # fallback: synthetic UID from content (shouldn't happen for ADE)
            uid = "synthetic-" + str(abs(hash(event_signature(body))))
            body["iCalUID"] = uid
        desired[uid] = body

    # time window for deletion safety
    now = datetime.now(timezone.utc)
    time_min = (now - timedelta(days=WINDOW_PAST_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    time_max = (now + timedelta(days=WINDOW_FUTURE_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")

    existing = list_events_in_window(calendar_id, time_min, time_max)
    # map iCalUID -> list of event resources (should be 0/1, but be safe)
    existing_by_uid: Dict[str, List[Dict]] = {}
    for ev in existing:
        uid = ev.get("iCalUID")
        if not uid:
            continue
        existing_by_uid.setdefault(uid, []).append(ev)

    created = updated = deleted = 0
    cal_enc = urllib.parse.quote(calendar_id, safe="")

    # upsert desired
    for uid, body in desired.items():
        matches = existing_by_uid.get(uid, [])
        if not matches:
            # create (import endpoint preserves iCalUID nicely)
            try:
                api_request("POST", f"/calendars/{cal_enc}/events/import", body=body)
            except RuntimeError as e:
                # fallback to events.insert if import complains
                if "import" in str(e).lower() or " 400 " in str(e) or " 403 " in str(e):
                    api_request("POST", f"/calendars/{cal_enc}/events", body=body)
                else:
                    raise
            created += 1
            continue

        # use first match, delete duplicates if any
        primary = matches[0]
        for dup in matches[1:]:
            api_request_allow_404("DELETE", f"/calendars/{cal_enc}/events/{urllib.parse.quote(dup['id'], safe='')}")
            deleted += 1

        # update if changed
        # compare against existing relevant fields
        existing_sig = event_signature({
            "summary": primary.get("summary", ""),
            "location": primary.get("location", ""),
            "description": primary.get("description", ""),
            "start": primary.get("start", {}),
            "end": primary.get("end", {}),
        })
        desired_sig = event_signature(body)
        if existing_sig != desired_sig:
            event_id = primary["id"]
            patch_body = {
                "summary": body.get("summary", ""),
                "location": body.get("location", ""),
                "description": body.get("description", ""),
                "start": body.get("start"),
                "end": body.get("end"),
                "extendedProperties": body.get("extendedProperties", {"private": {"managedBy": MANAGED_BY}}),
            }
            api_request("PATCH", f"/calendars/{cal_enc}/events/{urllib.parse.quote(event_id, safe='')}", body=patch_body)
            updated += 1

    # delete events in window that are no longer desired
    for uid, matches in existing_by_uid.items():
        if uid in desired:
            continue
        # Only delete events managed by this script (safety on a dedicated calendar).
        for ev in matches:
            priv = ((ev.get("extendedProperties") or {}).get("private") or {})
            managed = priv.get("managedBy") == MANAGED_BY
            # Also delete legacy events we created earlier without the marker if the calendar
            # is dedicated and the event was created by this same OAuth client (source is us).
            # Heuristic: creator.self == True means created by this authenticated account/app context.
            creator_self = bool((ev.get("creator") or {}).get("self"))
            if managed or creator_self:
                api_request_allow_404("DELETE", f"/calendars/{cal_enc}/events/{urllib.parse.quote(ev['id'], safe='')}")
                deleted += 1
            else:
                log(f"skip delete (not managed): {ev.get('summary','?')} {uid}")

    log(f"'{calendar_name}': created={created} updated={updated} deleted={deleted} desired={len(desired)} existing_in_window={len(existing)}")
    return created, updated, deleted


def main() -> int:
    args = sys.argv[1:]
    if "--help" in args or "-h" in args:
        print(__doc__)
        return 0
    if "--auth" in args:
        do_auth()
        return 0
    if "--list-calendars" in args:
        # ensure token exists (or auth needed)
        get_access_token()
        cals = list_calendars()
        for c in cals:
            print(f"{c.get('summary','(no name)')}\t{c.get('id')}\trole={c.get('accessRole')}")
        return 0

    # default: mirror both calendars
    mappings = [
        (ICS_PATH, CAL_NAME, "mes-cours"),
        (ICS_PATH_REST, CAL_NAME_REST, "autres-groupes"),
    ]

    total_c = total_u = total_d = 0
    errors = 0
    for ics_path, cal_name, label in mappings:
        log(f"--- {label} ---")
        try:
            c, u, d = mirror_one(ics_path, cal_name)
            total_c += c; total_u += u; total_d += d
        except Exception as e:
            log(f"ERROR ({label}): {e}")
            errors += 1

    log(f"TOTAL: created={total_c} updated={total_u} deleted={total_d} errors={errors}")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
