#!/usr/bin/env bash
#
# JobScout launcher — double-click this to search for jobs and review them.
#
# It starts the local dashboard, runs the job search against it (the brain scrapes,
# judges, and publishes matches to the dashboard), then opens the dashboard in your
# browser so you can review. The dashboard keeps running until you press Ctrl-C.
#
# First, run 1-install.command once (it builds the sandbox and sets up your profile).
#
# Just open the dashboard to look at it, WITHOUT running a new search:
#   ./2-search-jobs.command --no-search   (alias: --view)  — this is what 3-open-dashboard.command runs
# Unattended search (what the scheduler runs — see 4-schedule.command):
#   ./2-search-jobs.command --headless   no browser; the dashboard is started only
#                                        for the run (or reused if already up) and
#                                        the script exits when the search is done
# Settings, without searching:
#   ./2-search-jobs.command --setup     re-run the whole interview
#   ./2-search-jobs.command --assist-profile  re-run with optional local-model help
#   ./2-search-jobs.command --add-cv    add or replace just your CV
# Extra search options are forwarded to the brain, e.g.:
#   ./2-search-jobs.command --dry-run   judge but don't publish
#   ./2-search-jobs.command --top 10    cap how many postings are judged
#
# Each search run's output is also saved to logs/search-<date>_<time>.log.
#
# Threat model: runs on the user's own Mac, double-clicked. Inputs are the local
# environment, config.json (user-written), and pass-through flags — all trusted.
# The dashboard binds 127.0.0.1 only; failures exit cleanly with a remedy.

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd -- "$SCRIPT_DIR"

# shellcheck source=common.sh
source ./common.sh

rule
say " JobScout"
rule

# --- settings-only modes: run onboarding and exit (no search) ---------------
case "${1:-}" in
    --setup|--assist-profile|--add-cv)
        if [[ ! -x "$PYBIN" ]]; then
            die "JobScout isn't installed yet." \
                "Double-click 1-install.command first."
        fi
        "$PYBIN" onboarding/interview.py "$1"
        exit 0
        ;;
esac

# --- view-only / headless modes ---------------------------------------------
# Consume the flags so they're never forwarded to the brain.
NO_SEARCH=0
HEADLESS=0
case "${1:-}" in
    --no-search|--view)
        NO_SEARCH=1
        shift
        ;;
    --headless)
        HEADLESS=1
        shift
        ;;
esac

# --- run log ------------------------------------------------------------------
# A search run also writes everything it prints (both stdout and stderr, from
# this script, the dashboard and the brain) to its own file in logs/, so you can
# read a run after the terminal window is gone. View-only runs have nothing worth
# keeping, and headless runs are already captured by launchd in
# logs/schedule.log, so neither gets a file.
#   - tee -i ignores Ctrl-C, so the last lines still reach the file when you stop
#     the dashboard.
#   - The bold escape codes are stripped from the file copy only.
#   - PYTHONUNBUFFERED keeps Python's output in step with the console now that it
#     goes through a pipe instead of straight to the terminal.
RUN_LOG=""
if (( ! NO_SEARCH && ! HEADLESS )); then
    mkdir -p logs
    RUN_LOG="logs/search-$(date '+%Y-%m-%d_%H%M%S').log"
    exec > >(tee -i >(sed $'s/\033\\[[0-9;]*m//g' >> "$RUN_LOG")) 2>&1
    export PYTHONUNBUFFERED=1
    say "Logging this run to ${RUN_LOG}"
fi

check_arch

# Must be installed first (1-install.command builds .venv). A search also needs the
# profile; viewing the dashboard does not, so only require it when we'll search.
if [[ ! -x "$PYBIN" ]]; then
    die "JobScout isn't set up yet." \
        "Double-click 1-install.command first — it builds the sandbox and runs the interview."
fi
if (( ! NO_SEARCH )) && [[ ! -f "$PROFILE" ]]; then
    die "JobScout isn't set up yet." \
        "Double-click 1-install.command first — it builds the sandbox and runs the interview." \
        "Then double-click 2-search-jobs.command to search for jobs."
fi

# Ollama and keep-awake are only for the search. Viewing the dashboard needs neither.
if (( ! NO_SEARCH )); then
    if (( HEADLESS )); then
        # Nobody is watching a scheduled run, so a stopped Ollama can't be fixed
        # by hand: start a server just for this run (stopped again on exit).
        ensure_ollama_running
    else
        check_ollama
    fi
    # Keep the Mac awake for the whole run (a full search can take several minutes).
    # -i prevents idle sleep only; -w "$$" ties caffeinate's lifetime to THIS script,
    # so it self-reaps when we exit — that's why the cleanup trap below only needs to
    # kill the dashboard, not caffeinate. (If you drop -w "$$", add it to the trap.)
    if command -v caffeinate >/dev/null 2>&1; then
        caffeinate -i -w "$$" &
    fi
fi

PORT="$(read_port)"
DASH_URL="http://127.0.0.1:${PORT}/"

# Pre-flight: refuse to start if the port is already taken (by any program, on
# either loopback family). Without this, a server squatting IPv6 *:PORT coexists
# with our IPv4 bind — the dashboard looks up, but your browser (and the brain's
# publish) can hit the squatter instead. Caught here with a clear remedy.
DASH_PID=""
if port_in_use "$PORT"; then
    # A scheduled run must not fail just because you left the dashboard open:
    # if the squatter IS a JobScout dashboard, publish to it and leave it be.
    if (( HEADLESS )) && wait_for_dashboard "$PORT"; then
        say "Dashboard already running on ${DASH_URL} — reusing it."
    else
        die "Port ${PORT} is already in use by another program." \
            "JobScout's dashboard needs it. Stop that program, or change \"dashboard_port\" in config.json to a free port." \
            "See what's using it:  lsof -nP -iTCP:${PORT} -sTCP:LISTEN"
    fi
fi

# Start the dashboard in the background so the brain can publish to it. It stays
# up afterwards for you to review (headless: only for the run). Always clean it
# up on exit — caffeinate self-reaps via -w "$$" (see above), and stop_ollama is
# a no-op unless ensure_ollama_running started a server for this run.
cleanup() {
    if [[ -n "$DASH_PID" ]]; then kill "$DASH_PID" >/dev/null 2>&1 || true; fi
    stop_ollama
}
trap cleanup EXIT INT TERM

if [[ -z "$DASH_PID" ]] && ! port_in_use "$PORT"; then
    say ""
    say "Starting the dashboard on ${DASH_URL} …"
    "$PYBIN" dashboard/server.py --port "$PORT" --no-open &
    DASH_PID=$!
    if ! wait_for_dashboard "$PORT" "$DASH_PID"; then
        die "The dashboard didn't come up on port ${PORT}." \
            "Another program may be using that port — close it, or change \"dashboard_port\" in config.json." \
            "See what's using it:  lsof -nP -iTCP:${PORT} -sTCP:LISTEN"
    fi
    say "Dashboard ready."
fi

# Search for jobs (unless we're in view-only mode). The brain publishes good
# matches to the running dashboard.
SEARCH_RC=0
if (( ! NO_SEARCH )); then
    header "Searching for jobs (this can take several minutes)…"
    "$PYBIN" brain/run.py "$@" || { SEARCH_RC=$?; warn "The job search ended with an error (see the messages above)."; }
fi

# Headless: no browser, nothing to wait for. The trap stops the dashboard we
# started (a reused one keeps running) and any Ollama we started.
if (( HEADLESS )); then
    say ""
    say "Headless run finished ($(date '+%Y-%m-%d %H:%M'))."
    exit "$SEARCH_RC"
fi

# Open the dashboard, then hand the terminal over to it.
say ""
if (( NO_SEARCH )); then
    say "Opening the dashboard (view only — no new search)."
else
    say "Opening the dashboard — review your matches there."
fi
open "$DASH_URL" >/dev/null 2>&1 || true
say ""
say "Dashboard is running at ${DASH_URL}"
if [[ -n "$RUN_LOG" ]]; then
    say "This run's log: ${SCRIPT_DIR}/${RUN_LOG}"
fi
say "Press Ctrl-C here to stop it when you're done."
wait "$DASH_PID"
