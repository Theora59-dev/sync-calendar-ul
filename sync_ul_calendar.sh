#!/usr/bin/env bash
set -euo pipefail

# ---------------------------------------------------------------------------
# sync_ul_calendar.sh
#   Fetch UL (ADE) timetables, filter to your groups/courses, and optionally
#   push the result to Google Calendar.
#
# Usage:
#   ./sync_ul_calendar.sh                 # generate filtered ICS only
#   ./sync_ul_calendar.sh --push-gcal     # also import into Google Calendar (gcalcli)
#   ./sync_ul_calendar.sh --help
#
# Configuration: copy config.env.example to config.env and edit it, or export
# the variables in your environment. CLI flags override env/config.
# ---------------------------------------------------------------------------

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_FILE="${CONFIG_FILE:-$SCRIPT_DIR/config.env}"
if [[ -f "$CONFIG_FILE" ]]; then
  # shellcheck disable=SC1090
  source "$CONFIG_FILE"
fi

# ----------------------------- defaults -------------------------------------
# ADE iCal sources (semester 1 & 2). The __firstDate__/__lastDate__ placeholders
# are replaced with a rolling window (see WINDOW_PAST_DAYS / WINDOW_FUTURE_DAYS).
SOURCE_S1="${SOURCE_S1:-https://planning.univ-lorraine.fr/jsp/custom/modules/plannings/anonymous_cal.jsp?resources=153008&projectId=14&calType=ical&firstDate=__firstDate__&lastDate=__lastDate__}"
SOURCE_S2="${SOURCE_S2:-https://planning.univ-lorraine.fr/jsp/custom/modules/plannings/anonymous_cal.jsp?resources=155970&projectId=14&calType=ical&firstDate=__firstDate__&lastDate=__lastDate__}"
# Copies "miroir" plus récentes des deux semestres : elles complètent S1/S2
SOURCE_S3="${SOURCE_S3:-https://planning.univ-lorraine.fr/jsp/custom/modules/plannings/anonymous_cal.jsp?resources=149176&projectId=14&calType=ical&firstDate=__firstDate__&lastDate=__lastDate__}"
SOURCE_S4="${SOURCE_S4:-https://planning.univ-lorraine.fr/jsp/custom/modules/plannings/anonymous_cal.jsp?resources=149310&projectId=14&calType=ical&firstDate=__firstDate__&lastDate=__lastDate__}"

# Your group
TD_GROUP="${TD_GROUP:-2}"
TP_GROUP="${TP_GROUP:-3}"
# Anglais group letter to keep (A/B/C). Leave empty to keep none of the group-specific anglais slots.
ANGLAIS_GROUPS="${ANGLAIS_GROUPS:-}"

# Exclude events whose SUMMARY/DESCRIPTION contains any of these (comma-separated).
# Default excludes the IVI option you didn't take.
EXCLUDE_PATTERNS="${EXCLUDE_PATTERNS:-Initialisation à la visualisation,IVI,INITIATION VISUALISATION}"

# Optional extra regex filters (Python re, case-insensitive)
EXTRA_INCLUDE="${EXTRA_INCLUDE:-}"
EXTRA_EXCLUDE="${EXTRA_EXCLUDE:-}"

# Rolling window for the ADE query (days relative to today)
WINDOW_PAST_DAYS="${WINDOW_PAST_DAYS:-14}"
WINDOW_FUTURE_DAYS="${WINDOW_FUTURE_DAYS:-120}"

# Output
OUTPUT_DIR="${OUTPUT_DIR:-$SCRIPT_DIR/out}"
CAL_NAME="${CAL_NAME:-UL - Cours}"
CAL_NAME_REST="${CAL_NAME_REST:-UL - Autres groupes}"
OUT_ICS="${OUT_ICS:-$OUTPUT_DIR/ul_cours.ics}"
OUT_ICS_REST="${OUT_ICS_REST:-$OUTPUT_DIR/ul_autres.ics}"

# Google Calendar (gcalcli) targets. Use DEDICATED calendars.
# The push mode imports only new UIDs (state-tracked) to avoid duplicates.
GCAL_CALENDAR="${GCAL_CALENDAR:-UL - Cours}"
GCAL_CALENDAR_REST="${GCAL_CALENDAR_REST:-UL - Autres groupes}"
GCALCLI="${GCALCLI:-gcalcli}"

PUSH_GCAL=0
ICS_ONLY=0
DRY_RUN=0
VERBOSE=0

usage() {
  cat <<'EOF'
Usage: sync_ul_calendar.sh [options]

Options:
  --push-gcal            Import the filtered calendar into Google Calendar via gcalcli.
                         IMPORTANT: use a dedicated calendar (see GCAL_CALENDAR). The
                         script imports events; to avoid duplicates it tracks UIDs it
                         imported (state file) and skips already-imported ones.
  --ics-only             Only generate the .ics file (default behavior).
  --output FILE          Output .ics path (default: ./out/ul_cours.ics)
  --calendar NAME        Google Calendar name for --push-gcal (default: "UL - Cours")
  --dry-run              Show what would be done, don't write/import.
  --verbose              Verbose output.
  -h, --help             Show this help.

Environment / config.env variables (see config.env.example):
  SOURCE_S1..SOURCE_S4  ADE iCal URLs (__firstDate__/__lastDate__ placeholders supported).
                         S1/S2 = semestres 1/2, S3/S4 = copies plus récentes qui complètent.
  TD_GROUP, TP_GROUP     Your TD/TP group numbers (default: 2 / 3)
  ANGLAIS_GROUPS         Anglais group letter(s) to keep, comma-separated (default: empty)
  EXCLUDE_PATTERNS       Comma-separated exclude keywords (default excludes IVI)
  WINDOW_PAST_DAYS       Days in the past to fetch (default: 14)
  WINDOW_FUTURE_DAYS     Days in the future to fetch (default: 120)
  GCAL_CALENDAR          Target Google Calendar name
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --push-gcal) PUSH_GCAL=1; shift ;;
    --ics-only) ICS_ONLY=1; shift ;;
    --output) OUT_ICS="$2"; shift 2 ;;
    --calendar) GCAL_CALENDAR="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --verbose) VERBOSE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 2 ;;
  esac
done

log() { echo "[sync-ul] $*"; }
vlog() { if [[ "$VERBOSE" -eq 1 ]]; then echo "[sync-ul] $*" >&2; fi }

need_cmd() {
  command -v "$1" >/dev/null 2>&1 || { echo "[sync-ul] ERROR: required command not found: $1" >&2; exit 1; }
}

need_cmd python3

mkdir -p "$OUTPUT_DIR"

# ------------------------- build filtered ICS --------------------------------
export TD_GROUP TP_GROUP ANGLAIS_GROUPS EXCLUDE_PATTERNS EXTRA_INCLUDE EXTRA_EXCLUDE
export CAL_NAME CAL_NAME_REST OUTPUT="$OUT_ICS" OUTPUT_REST="$OUT_ICS_REST" WINDOW_PAST_DAYS WINDOW_FUTURE_DAYS
# Join sources with '||'
export SOURCES="${SOURCE_S1}||${SOURCE_S2}||${SOURCE_S3}||${SOURCE_S4}"

if [[ "$DRY_RUN" -eq 1 ]]; then
  log "DRY RUN: would generate $OUT_ICS from sources:"
  log "  S1: $SOURCE_S1"
  log "  S2: $SOURCE_S2"
  log "  S3: $SOURCE_S3"
  log "  S4: $SOURCE_S4"
  log "  TD_GROUP=$TD_GROUP TP_GROUP=$TP_GROUP ANGLAIS_GROUPS=${ANGLAIS_GROUPS:-<none>}"
  log "  EXCLUDE_PATTERNS=$EXCLUDE_PATTERNS"
  exit 0
fi

log "Generating filtered calendars -> $OUT_ICS (+ $OUT_ICS_REST)"
python3 "$SCRIPT_DIR/filter_ics.py"
log "ICS ready: $OUT_ICS"
log "ICS ready: $OUT_ICS_REST"

# ------------------------- push to Google Calendar ---------------------------
push_ics_to_gcal() {
  local ics_file="$1"
  local cal_name="$2"
  local label="$3"

  if [[ ! -f "$ics_file" ]]; then
    log "ERROR: ICS file not found for $label: $ics_file"
    return 1
  fi

  if ! grep -Fq "$cal_name" /tmp/sync_ul_gcal_calendars.txt; then
    log "ERROR: Google calendar '$cal_name' not found (needed for $label)."
    log "Create a dedicated calendar named '$cal_name' in Google Calendar, then re-run."
    return 1
  fi

  local STATE_DIR="${STATE_DIR:-$SCRIPT_DIR/.state}"
  mkdir -p "$STATE_DIR"
  local safe_name
  safe_name=$(echo "$cal_name" | tr -cs 'A-Za-z0-9._-' '_')
  local STATE_FILE="$STATE_DIR/imported_${safe_name}.uids"
  touch "$STATE_FILE"

  local NEW_UIDS_FILE="$STATE_DIR/current_${safe_name}.uids"
  local TO_IMPORT="$STATE_DIR/to_import_${safe_name}.ics"

  python3 - "$ics_file" "$NEW_UIDS_FILE" <<'PY2'
import re, sys
ics_path, out_path = sys.argv[1], sys.argv[2]
text = open(ics_path, 'r', encoding='utf-8', errors='replace').read()
text = text.replace('\r\n','\n').replace('\r','\n')
text = re.sub(r'\n[ \t]', '', text)
uids = re.findall(r'^UID:(.*)$', text, re.MULTILINE)
open(out_path, 'w').write('\n'.join(u.strip() for u in uids if u.strip()) + '\n')
PY2

  local NEW_COUNT
  NEW_COUNT=$(python3 - "$ics_file" "$STATE_FILE" "$TO_IMPORT" <<'PY2'
import re, sys
ics_path, state_path, out_path = sys.argv[1], sys.argv[2], sys.argv[3]
seen = set(l.strip() for l in open(state_path) if l.strip())
text = open(ics_path, 'r', encoding='utf-8', errors='replace').read()
text = text.replace('\r\n','\n').replace('\r','\n')
text = re.sub(r'\n[ \t]', '', text)
lines = text.split('\n')
header = ["BEGIN:VCALENDAR","VERSION:2.0","PRODID:-//sync-ul-calendar//FR","CALSCALE:GREGORIAN","METHOD:PUBLISH"]
out = header[:]
for l in lines:
    if l.startswith('X-WR-'):
        out.append(l)

def fold(line, limit=75):
    b = line.encode('utf-8')
    if len(b) <= limit:
        return line
    res=[]; cur=''; cur_len=0
    for ch in line:
        bl=len(ch.encode('utf-8'))
        if cur and cur_len+bl>limit:
            res.append(cur); cur=' '+ch; cur_len=1+bl
        else:
            cur+=ch; cur_len+=bl
    res.append(cur)
    return '\r\n'.join(res)

in_ev=False; cur=[]; uid=None; kept=0
for l in lines:
    if l == 'BEGIN:VEVENT':
        in_ev=True; cur=[l]; uid=None; continue
    if l == 'END:VEVENT':
        cur.append(l)
        if uid and uid not in seen:
            for x in cur:
                out.append(fold(x))
            kept+=1
        in_ev=False; cur=[]; uid=None; continue
    if in_ev:
        cur.append(l)
        if l.startswith('UID:'):
            uid=l.split(':',1)[1].strip()
open(out_path,'w',encoding='utf-8',newline='').write('\r\n'.join(out+['END:VCALENDAR'])+'\r\n')
print(kept)
PY2
)

  if [[ "${NEW_COUNT:-0}" -eq 0 ]]; then
    log "[$label] No new events to import into '$cal_name' (all UIDs already imported)."
    log "[$label] Note: modified events with same UID are NOT updated. To force a full reimport,"
    log "[$label]       clear the target Google calendar and delete: $STATE_FILE"
  else
    log "[$label] Importing $NEW_COUNT new event(s) into Google calendar '$cal_name'..."
    if "$GCALCLI" --calendar "$cal_name" import "$TO_IMPORT"; then
      cat "$NEW_UIDS_FILE" >> "$STATE_FILE"
      sort -u "$STATE_FILE" -o "$STATE_FILE"
      log "[$label] Import done. State updated: $STATE_FILE"
    else
      log "[$label] ERROR: gcalcli import failed. State NOT updated." >&2
      return 1
    fi
  fi
}

if [[ "$PUSH_GCAL" -eq 1 ]]; then
  need_cmd "$GCALCLI"

  if ! "$GCALCLI" list calendars --nocolor >/tmp/sync_ul_gcal_calendars.txt 2>&1; then
    log "ERROR: gcalcli cannot list calendars. Run '$GCALCLI init' to authenticate first."
    log "gcalcli output:"
    sed -n '1,40p' /tmp/sync_ul_gcal_calendars.txt >&2 || true
    exit 1
  fi

  push_ics_to_gcal "$OUT_ICS" "$GCAL_CALENDAR" "mes-cours"
  push_ics_to_gcal "$OUT_ICS_REST" "$GCAL_CALENDAR_REST" "autres-groupes"

  log "Tip: for true automatic sync (including moves/deletions), the most reliable option is to"
  log "host '$OUT_ICS' and '$OUT_ICS_REST' over HTTPS and add them to Google Calendar as 'From URL' (subscribed calendars)."
fi

log "Done."
