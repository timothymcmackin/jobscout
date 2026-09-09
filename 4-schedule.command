#!/usr/bin/env bash
#
# JobScout scheduler — run the search automatically every few hours.
#
# Double-click to install a macOS launchd agent that runs
#   2-search-jobs.command --headless
# on a fixed interval (default: every 3 hours; set "schedule_hours" in
# config.json to change it). Each run scrapes, judges, publishes to the
# dashboard and sends your phone/desktop notification — with no browser
# opened and nothing left running afterwards. Output goes to logs/schedule.log.
#
#   ./4-schedule.command             install (or reinstall with the current interval)
#   ./4-schedule.command --status    is it installed, and when did it last run?
#   ./4-schedule.command --uninstall remove the agent
#   ./4-schedule.command --run-now   kick off one scheduled run immediately
#
# Threat model: runs on the user's own Mac. The plist is written from fixed
# text plus this repo's absolute path; nothing from the network is involved.
# launchd runs the job as your user, only while you are logged in.

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd -- "$SCRIPT_DIR"

# shellcheck source=common.sh
source ./common.sh

LABEL="com.jobscout.search"
PLIST="$HOME/Library/LaunchAgents/${LABEL}.plist"
LOG_DIR="$SCRIPT_DIR/logs"
LOG="$LOG_DIR/schedule.log"
DEFAULT_HOURS=3

if [[ "$(uname -s)" != "Darwin" ]]; then
    die "The scheduler uses macOS launchd." \
        "On another OS, run './2-search-jobs.command --headless' from cron instead."
fi
if [[ ! -x "$PYBIN" ]]; then
    die "JobScout isn't installed yet." "Double-click 1-install.command first."
fi

# Interval from config.json ("schedule_hours"), clamped to 1..24; default 3.
read_hours() {
    local h
    h="$("$PYBIN" - <<'PY' 2>/dev/null || true
import json
try:
    print(int(json.load(open("config.json")).get("schedule_hours", 3)))
except Exception:
    print(3)
PY
)"
    if ! [[ "$h" =~ ^[0-9]+$ ]] || (( h < 1 || h > 24 )); then
        h=$DEFAULT_HOURS
    fi
    printf '%s' "$h"
}

installed() { [[ -f "$PLIST" ]]; }

unload() {
    launchctl bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1 \
        || launchctl unload "$PLIST" >/dev/null 2>&1 || true
}

load() {
    launchctl bootstrap "gui/$(id -u)" "$PLIST" >/dev/null 2>&1 \
        || launchctl load "$PLIST"
}

status() {
    rule; say " JobScout scheduler"; rule
    if ! installed; then
        say "Not installed. Run ./4-schedule.command to install it."
        return
    fi
    say "Installed: $PLIST"
    say "Interval:  every $(read_hours) hour(s)"
    if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
        say "State:     loaded (launchd will run it)"
    else
        say "State:     NOT loaded — run ./4-schedule.command to reinstall"
    fi
    if [[ -f "$LOG" ]]; then
        say "Last log lines ($LOG):"
        tail -n 5 "$LOG" | sed 's/^/   /'
    else
        say "No runs logged yet ($LOG)."
    fi
}

write_plist() {
    local hours="$1" seconds
    seconds=$(( hours * 3600 ))
    mkdir -p "$(dirname "$PLIST")" "$LOG_DIR"
    # PATH: launchd jobs don't get your shell's PATH, and Ollama/Python live
    # under Homebrew. Fixed text + absolute paths only; no user input here.
    cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>${LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>${SCRIPT_DIR}/2-search-jobs.command</string>
        <string>--headless</string>
    </array>
    <key>WorkingDirectory</key><string>${SCRIPT_DIR}</string>
    <key>StartInterval</key><integer>${seconds}</integer>
    <key>RunAtLoad</key><false/>
    <key>StandardOutPath</key><string>${LOG}</string>
    <key>StandardErrorPath</key><string>${LOG}</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
        <key>HOME</key><string>${HOME}</string>
    </dict>
    <key>ProcessType</key><string>Background</string>
    <key>LowPriorityIO</key><false/>
</dict>
</plist>
PLIST
}

case "${1:-}" in
    --status)
        status
        ;;
    --uninstall)
        if installed; then
            unload
            rm -f "$PLIST"
            say "Scheduler removed. (Logs kept in $LOG_DIR.)"
        else
            say "Scheduler wasn't installed — nothing to do."
        fi
        ;;
    --run-now)
        if ! installed; then
            die "Scheduler isn't installed." "Run ./4-schedule.command first."
        fi
        launchctl kickstart "gui/$(id -u)/$LABEL" \
            || launchctl start "$LABEL"
        say "Started a run — follow it with:  tail -f $LOG"
        ;;
    "")
        HOURS="$(read_hours)"
        rule; say " JobScout scheduler"; rule
        if installed; then
            say "Reinstalling with the current settings…"
            unload
        fi
        write_plist "$HOURS"
        load
        say "Installed: JobScout will search every ${HOURS} hour(s) while you're logged in."
        say "  Runs are headless (no browser). Turn on notifications to hear about matches:"
        say "    ./2-search-jobs.command --setup"
        say "  Log:      $LOG"
        say "  Status:   ./4-schedule.command --status"
        say "  Remove:   ./4-schedule.command --uninstall"
        say "  Change the interval with \"schedule_hours\" in config.json, then re-run this."
        ;;
    *)
        die "Unknown option: $1" "Use --status, --uninstall, --run-now, or no option to install."
        ;;
esac
