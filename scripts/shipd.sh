#!/usr/bin/env bash
# Run the Shipd agent

set -euo pipefail

# macOS libmalloc otherwise prints "MallocStackLogging: can't turn off malloc
# stack logging because it was not enabled" from every child process (python,
# git, docker, bash, chromium) that inherits these debug vars. Drop them so the
# run log stays clean; harmless no-op when they are already unset or on Linux.
unset MallocStackLogging MallocStackLoggingNoCompact MallocStackLoggingDirectory

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
AGENT_DIR="${ROOT_DIR}/shipd-agent"
TUI_DIR="${ROOT_DIR}/tui"
VENV_DIR="${ROOT_DIR}/.venv"
ENV_FILE="${ROOT_DIR}/.env"
LOG_DIR="${ROOT_DIR}/logs"
DEFAULT_LOG_FILE="${LOG_DIR}/run.log"
DEFAULT_INTERVAL=0
DEFAULT_COOLDOWN_EVERY=5
DEFAULT_COOLDOWN_SEC=3600

QUEST="olympus"
SEPARATE_STEPS=0
ONCE=0
SKIP_PROMPT=0
MAX_RUNS_EXPLICIT=0
INTERVAL=""
COOLDOWN_EVERY=""
COOLDOWN_SEC=""
MAX_RUNS=""
HEADED=0
NO_CLONE=0
NO_CLEANUP=0
REVIEW=1
SUBMIT=0
SUBMIT_EXPLICIT=0
FOREGROUND=0
CLONE_DIR=""
LOG_FILE=""
EXTRA_ARGS=()
SHUTDOWN=0
FRESH=0
RESUME_BATCH=0
# Review LLM overrides from --provider / --model / --explore-model /
# --auto-review-model / --no-auto-review.
CLI_PROVIDER=""
CLI_MODEL=""
CLI_EXPLORE_MODEL=""
CLI_AUTO_REVIEW_MODEL=""
CLI_AUTO_REVIEW=""
# reviewer | contributor (asked on a bare interactive ./run.sh).
MODE=""
CONTRIB_ARGS=()

# Terminal UX state (colors/spinners when stdout is a TTY; plain otherwise).
USE_TTY_UI=0
C_RESET="" C_BOLD="" C_DIM="" C_RED="" C_GREEN="" C_YELLOW="" C_BLUE="" C_CYAN="" C_MAGENTA=""

usage() {
    cat <<'EOF'
Shipd Agent — autonomous Olympus/Mars review automation for Shipd.ai

Usage:
  ./run.sh [options]

Mode:
  --mode reviewer      Review queue automation (default for any other flag)
  --mode contributor [command] [options]
                       Build Olympus submissions and drive them through Shipd:
                       the challenge page in a headless browser (default) or
                       the Shipd CLI, asked once on the first run and saved as
                       SHIPD_BACKEND in .env (--backend browser|cli overrides).
                       Everything after it goes to the contributor CLI (try:
                       --mode contributor --help). With no command it sets up
                       the LLM if needed, asks how many submissions to make,
                       then builds, drives and submits them unattended (auto
                       mode). A bare ./run.sh on a terminal asks which mode to
                       use.

Setup & diagnostics:
  --setup              Create venv, install deps, install Playwright Chromium
  --check              Validate environment without running a review
  --status             Show session stats and saved batch progress
  --version            Print installed version

Review LLM (any provider):
  --configure-llm      Choose provider + models and save the API key securely
                       (OS keychain; hidden input; never written to .env)
  --forget-llm-key     Remove the stored API key for the current provider
  --provider NAME      anthropic (default), openai, google, deepseek, moonshot,
                       xai, openai-compatible (aliases: claude, gpt, gemini,
                       kimi, grok). Without --model/--explore-model, switching
                       provider uses that provider's default models.
  --model ID           Finalize model (overrides REVIEW_MODEL)
  --explore-model ID   Explore model (overrides REVIEW_EXPLORE_MODEL)

Auto Review prediction (last stage; a concrete MAJOR blocks approve):
  --configure-auto-review  Turn it on/off, pick its model, and edit the
                       expected Vega/Orion/Nova model names; saves to .env
  --auto-review-model ID   Model for this run (default: the finalize model)
  --no-auto-review     Skip the stage for this run
  --auto-review        Run the stage for this run even if .env turns it off

Run modes:
  --once               Run exactly one review (no count prompt)
  --reviews N          Run N reviews in batch mode
  --max-runs N         Alias for --reviews N
  --no-prompt          Require --once or --reviews (no interactive prompt)

Review pipeline:
  --quest NAME         olympus or mars (default: olympus)
  --review             Run autonomous review agent (default: on)
  --no-review          Reserve/clone only; skip LLM review
  --submit             Submit feedback on Shipd (default: off; opt in explicitly)
  --no-submit          Run review but do not submit on Shipd
  --no-clone           Reserve without Quick Setup clone
  --no-cleanup         Keep cloned repos and Docker artifacts after review
  --clone-dir PATH     Where to clone submissions (default: ./submissions)
  --separate-steps     Run each phase as a separate Python process

Batch / overnight:
  --interval SEC       Seconds between reviews (default: 0, or WATCH_INTERVAL_SEC)
  --fresh              Clear saved batch resume state and session stats
  --foreground-priority  Do not lower CPU nice level in background mode

Browser / logging:
  --headed             Show browser window (default: headless)
  --log-file PATH      Append run output to this file (default: logs/run.log)

Environment:
  Copy .env.example to .env and set AUTH_EMAIL and AUTH_PASSWORD. The first
  review run asks for the LLM provider, models and API key, then starts; later
  runs reuse them (change with ./run.sh --configure-llm, or set REVIEW_PROVIDER
  and the provider's key env var, e.g. ANTHROPIC_API_KEY or OPENAI_API_KEY;
  env vars win over stored keys).
  SHIPD_NO_COLOR=1 or SHIPD_PLAIN=1 disables terminal colors.
  Contributor mode draws its board with the TypeScript UI in tui/ (built on
  first use when Node is installed); SHIPD_TUI=python keeps the Python board.

Examples:
  ./run.sh --setup
  ./run.sh --configure-llm             # Pick provider/models, store API key
  ./run.sh --configure-auto-review     # Auto Review on/off, model, agent names
  ./run.sh --once --no-submit --auto-review-model claude-sonnet-5-5
  ./run.sh --check
  ./run.sh --once --no-submit --provider openai   # One run on GPT (provider defaults)
  ./run.sh --once --no-submit          # Live review; feedback is not submitted
  ./run.sh --once --submit             # Full cycle including Shipd submit
  ./run.sh --reviews 10 --submit       # Batch with auto-submit each review
  ./run.sh --fresh --reviews 5         # New batch, ignore saved resume state

More: https://github.com/vaishcodescape/shipd-agent
EOF
}

init_ui() {
    if [[ -t 1 ]] && [[ "${SHIPD_NO_COLOR:-0}" != "1" ]] && [[ "${SHIPD_PLAIN:-0}" != "1" ]]; then
        USE_TTY_UI=1
        C_RESET=$'\033[0m'
        C_BOLD=$'\033[1m'
        C_DIM=$'\033[2m'
        C_RED=$'\033[31m'
        C_GREEN=$'\033[32m'
        C_YELLOW=$'\033[33m'
        C_BLUE=$'\033[34m'
        C_CYAN=$'\033[36m'
        C_MAGENTA=$'\033[35m'
    fi
}

load_env_file() {
    local env_path="$1"
    [[ -f "${env_path}" ]] || return 0

    local py=python3
    if [[ -x "${VENV_DIR}/bin/python3" ]]; then
        py="${VENV_DIR}/bin/python3"
    fi

    local exports
    exports="$(
        SHIPD_ENV_FILE="${env_path}" "${py}" - <<'PY' 2>/dev/null || true
import os
import shlex

try:
    from dotenv import dotenv_values
except ImportError:
    raise SystemExit(0)

path = os.environ["SHIPD_ENV_FILE"]
for key, value in dotenv_values(path).items():
    if value is not None:
        print(f"export {key}={shlex.quote(value)}")
PY
    )"
    if [[ -n "${exports}" ]]; then
        # shellcheck disable=SC1090
        set -a
        eval "${exports}"
        set +a
    fi
}

_log_to_file() {
    if [[ -n "${LOG_FILE}" ]]; then
        printf '%s\n' "$1" >> "${LOG_FILE}"
    fi
}

_emit_terminal() {
    printf '%b\n' "$1"
}

log() {
    local line
    line="[$(date -u '+%Y-%m-%d %H:%M:%S UTC')] $*"
    _log_to_file "$line"
    if [[ "${USE_TTY_UI}" -eq 1 ]]; then
        _emit_terminal "${C_DIM}${line}${C_RESET}"
    else
        printf '%s\n' "$line"
    fi
}

log_msg() {
    local line="$1"
    _log_to_file "$line"
    ui_format_log_line "$line"
}

die() {
    if [[ "${USE_TTY_UI}" -eq 1 ]]; then
        _emit_terminal "${C_RED}${C_BOLD}ERROR:${C_RESET} ${C_RED}$*${C_RESET}"
    else
        printf 'ERROR: %s\n' "$*"
    fi
    log "ERROR: $*"
    exit 1
}

ui_header() {
    local title="$1"
    local width=52
    local line
    line="$(printf '─%.0s' $(seq 1 "$width"))"
    if [[ "${USE_TTY_UI}" -eq 0 ]]; then
        log "========================================"
        log "${title}"
        log "========================================"
        return
    fi
    _emit_terminal ""
    _emit_terminal "${C_CYAN}${C_BOLD}┌${line}┐${C_RESET}"
    _emit_terminal "${C_CYAN}${C_BOLD}│${C_RESET} ${C_BOLD}${title}${C_RESET}"
    _emit_terminal "${C_CYAN}${C_BOLD}└${line}┘${C_RESET}"
}

ui_review_banner() {
    local current="$1"
    local total="$2"
    ui_reset_phases

    if [[ "${USE_TTY_UI}" -eq 0 ]]; then
        log "----------------------------------------"
        log "Review ${current}/${total} starting"
        log "----------------------------------------"
        return
    fi

    local bar
    bar="$(ui_progress_bar "${current}" "${total}" 24)"
    _emit_terminal ""
    _emit_terminal "${C_MAGENTA}${C_BOLD}╭─ Review ${current} of ${total} ${bar}${C_RESET}"
    _emit_terminal "${C_DIM}  browser → auth → clock-in → reserve → clone → review → submit → cleanup → stats → clock-out${C_RESET}"
}

ui_progress_bar() {
    local current="$1"
    local total="$2"
    local width="${3:-20}"
    if [[ "${total}" -le 0 ]]; then
        printf ''
        return
    fi
    local filled=$((current * width / total))
    local empty=$((width - filled))
    local i
    local bar=""
    for ((i = 0; i < filled; i++)); do bar+="█"; done
    for ((i = 0; i < empty; i++)); do bar+="░"; done
    local pct=$((current * 100 / total))
    printf '[%s] %d%%' "$bar" "$pct"
}

ui_phase_label() {
    case "$1" in
        browser) printf 'Browser session' ;;
        auth) printf 'Sign in' ;;
        clock_in) printf 'Clock in' ;;
        clock_out) printf 'Clock out' ;;
        reserve) printf 'Reserve submission' ;;
        clone) printf 'Clone repo' ;;
        review) printf 'Review agent' ;;
        submit) printf 'Submit on Shipd' ;;
        cleanup) printf 'Cleanup artifacts' ;;
        stats) printf 'Session stats' ;;
        *) printf '%s' "$1" ;;
    esac
}

ui_reset_phases() {
    :
}

ui_phase_update() {
    local phase="$1"
    local status="$2"

    local base="${status%%:*}"
    local detail=""
    if [[ "${status}" == *:* ]]; then
        detail="${status#*:}"
    fi

    local label
    label="$(ui_phase_label "${phase}")"
    local suffix=""

    if [[ "${USE_TTY_UI}" -eq 0 ]]; then
        log "PHASE ${phase}: ${status}"
        return
    fi

    case "${base}" in
        start)
            ui_spinner_start "${label}"
            ;;
        done)
            ui_spinner_kill
            [[ -n "${detail}" ]] && suffix=" ${C_DIM}(${detail})${C_RESET}"
            _emit_terminal "  ${C_GREEN}✓${C_RESET} ${label}${suffix}"
            ;;
        skip)
            ui_spinner_kill
            [[ -n "${detail}" ]] && suffix=" ${C_DIM}(${detail})${C_RESET}"
            _emit_terminal "  ${C_DIM}−${C_RESET} ${label}${suffix} ${C_DIM}(skipped)${C_RESET}"
            ;;
        fail)
            ui_spinner_kill
            [[ -n "${detail}" ]] && suffix=" ${C_RED}— ${detail}${C_RESET}"
            _emit_terminal "  ${C_RED}✗${C_RESET} ${label}${suffix}"
            ;;
        *)
            _emit_terminal "  ${C_DIM}○${C_RESET} ${label}"
            ;;
    esac
}

ui_format_log_line() {
    local line="$1"
    local body="${line#\[*\] }"
    if [[ "${line}" == "${body}" ]]; then
        body="${line}"
    fi

    if [[ "${USE_TTY_UI}" -eq 0 ]]; then
        printf '%s\n' "$line"
        return
    fi

    ui_clear_spinner_line
    if [[ "${body}" == ERROR:* ]] || [[ "${body}" == *" failed:"* ]] || [[ "${body}" == *"Failed"* ]]; then
        _emit_terminal "${C_DIM}${line%${body}}${C_RESET}${C_RED}${body}${C_RESET}"
    elif [[ "${body}" == WARNING:* ]] || [[ "${body}" == Warning:* ]]; then
        _emit_terminal "${C_DIM}${line%${body}}${C_RESET}${C_YELLOW}${body}${C_RESET}"
    elif [[ "${body}" == submit:* ]]; then
        _emit_terminal "${C_DIM}${line%${body}}${C_RESET}${C_CYAN}${body}${C_RESET}"
    elif [[ "${body}" == *"Session stats:"* ]]; then
        _emit_terminal "${C_DIM}${line%${body}}${C_RESET}${C_BLUE}${body}${C_RESET}"
    elif [[ "${body}" == *"Review decision:"* ]]; then
        _emit_terminal "${C_DIM}${line%${body}}${C_RESET}${C_GREEN}${body}${C_RESET}"
    elif [[ "${body}" == *"Cloned submission"* ]] || [[ "${body}" == *"finished."* ]]; then
        _emit_terminal "${C_DIM}${line%${body}}${C_RESET}${C_GREEN}${body}${C_RESET}"
    else
        _emit_terminal "${C_DIM}${line}${C_RESET}"
    fi
}

ui_clear_spinner_line() {
    # Keep streamed lines from colliding with an active phase spinner.
    if [[ "${USE_TTY_UI}" -eq 1 ]] && [[ -n "${SPINNER_PID:-}" ]]; then
        printf '\r\033[K'
    fi
}

ui_activity_line() {
    # Agent activity: "[HH:MM:SS] [review|phase0|agent] message"
    local timestamp="$1"
    local category="$2"
    local body="$3"

    if [[ "${USE_TTY_UI}" -eq 0 ]]; then
        printf '%s\n' "[${timestamp}] [${category}] ${body}"
        return
    fi

    ui_clear_spinner_line
    local color="${C_CYAN}"
    case "${body}" in
        *FAILED*|*"CRITICAL FAIL"*) color="${C_RED}" ;;
        WARNING*|*"did not register"*) color="${C_YELLOW}" ;;
        "→ "*|"← "*) color="${C_DIM}" ;;
    esac
    _emit_terminal "    ${C_DIM}${timestamp} ${category}${C_RESET} ${color}${body}${C_RESET}"
}

ui_handle_structured_line() {
    local body="$1"
    local marker="${body#SHIPD:}"

    if [[ "${marker}" == REVIEW:* ]]; then
        local rest="${marker#REVIEW:}"
        local current="${rest%%:*}"
        rest="${rest#*:}"
        local total="${rest%%:*}"
        rest="${rest#*:}"
        local status="${rest%%:*}"
        if [[ "${total}" -eq 0 ]] && [[ -n "${MAX_RUNS}" ]]; then
            total="${MAX_RUNS}"
        fi
        case "${status}" in
            start) ui_review_banner "${current}" "${total}" ;;
            done)
                if [[ "${USE_TTY_UI}" -eq 1 ]]; then
                    _emit_terminal "${C_GREEN}${C_BOLD}  ✓ Review ${current}/${total} completed${C_RESET}"
                fi
                ;;
            fail)
                if [[ "${USE_TTY_UI}" -eq 1 ]]; then
                    _emit_terminal "${C_RED}${C_BOLD}  ✗ Review ${current}/${total} failed${C_RESET}"
                fi
                ;;
        esac
        return 0
    fi

    if [[ "${marker}" == PHASE:* ]]; then
        local rest="${marker#PHASE:}"
        local phase="${rest%%:*}"
        local status="${rest#*:}"
        ui_phase_update "${phase}" "${status}"
        return 0
    fi

    if [[ "${marker}" == COOLDOWN:* ]]; then
        local rest="${marker#COOLDOWN:}"
        local elapsed="${rest%%:*}"
        local total="${rest#*:}"
        if [[ "${elapsed}" =~ ^[0-9]+$ ]] && [[ "${total}" =~ ^[0-9]+$ ]] && [[ "${total}" -gt 0 ]]; then
            ui_cooldown_tick "${elapsed}" "${total}"
        fi
        return 0
    fi

    return 1
}

ui_process_stream_line() {
    local line="$1"
    _log_to_file "$line"

    # Agent activity lines: "[HH:MM:SS] [review|phase0|agent] message"
    if [[ "${line}" =~ ^\[([0-9]{2}:[0-9]{2}:[0-9]{2})\]\ \[([a-z0-9_-]+)\]\ (.*)$ ]]; then
        ui_activity_line "${BASH_REMATCH[1]}" "${BASH_REMATCH[2]}" "${BASH_REMATCH[3]}"
        return
    fi

    local body="${line}"
    if [[ "${line}" =~ ^\[([0-9]{4}-[0-9]{2}-[0-9]{2}\ [0-9]{2}:[0-9]{2}:[0-9]{2}\ UTC)\]\ (.*)$ ]]; then
        body="${BASH_REMATCH[2]}"
    fi

    if ui_handle_structured_line "${body}"; then
        return
    fi

    ui_format_log_line "$line"
}

ui_session_panel() {
    local panel
    panel="$(cd "${AGENT_DIR}" && PYTHONPATH="${AGENT_DIR}" "${PYTHON}" -c "
from stats.session_stats import get_summary
s = get_summary()
lines = [
    ('Approved', s['approved']),
    ('Request changes', s['request_changes']),
    ('Rejected', s['rejected']),
    ('Failed', s['failed']),
    ('Completed', s['total_completed']),
]
w = max(len(k) for k, _ in lines)
for label, val in lines:
    print(f'  {label + \":\":<{w}}  {val}')
")"

    if [[ "${USE_TTY_UI}" -eq 0 ]]; then
        log_session_summary_plain
        return
    fi

    _emit_terminal ""
    _emit_terminal "${C_BLUE}${C_BOLD}┌─ Session summary ─────────────────────┐${C_RESET}"
    while IFS= read -r row; do
        _emit_terminal "${C_BLUE}│${C_RESET}${row}${C_BLUE}│${C_RESET}"
    done <<< "${panel}"
    _emit_terminal "${C_BLUE}${C_BOLD}└───────────────────────────────────────┘${C_RESET}"
}

log_session_summary_plain() {
    local summary
    summary="$(cd "${AGENT_DIR}" && PYTHONPATH="${AGENT_DIR}" "${PYTHON}" -c "from stats.session_stats import format_summary_log; print(format_summary_log())")"
    log "${summary}"
}

ui_spinner_start() {
    local msg="$1"
    SPINNER_MSG="${msg}"
    SPINNER_PID=""
    if [[ "${USE_TTY_UI}" -eq 0 ]]; then
        log "${msg}..."
        return
    fi
    (
        local frames='|/-\'
        local i=0
        while true; do
            printf '\r  %s %s' "${frames:i:1}" "${SPINNER_MSG}"
            i=$(((i + 1) % 4))
            sleep 0.12
        done
    ) &
    SPINNER_PID=$!
}

ui_spinner_kill() {
    if [[ -n "${SPINNER_PID:-}" ]]; then
        kill "${SPINNER_PID}" 2>/dev/null || true
        wait "${SPINNER_PID}" 2>/dev/null || true
        SPINNER_PID=""
    fi
    if [[ "${USE_TTY_UI}" -eq 1 ]]; then
        printf '\r\033[K'
    fi
}

ui_spinner_stop() {
    local status="${1:-0}"
    ui_spinner_kill
    if [[ "${USE_TTY_UI}" -eq 1 ]]; then
        if [[ "${status}" -eq 0 ]]; then
            _emit_terminal "  ${C_GREEN}✓${C_RESET} ${SPINNER_MSG}"
        else
            _emit_terminal "  ${C_RED}✗${C_RESET} ${SPINNER_MSG}"
        fi
    fi
}

ui_sleep_tick() {
    local elapsed="$1"
    local total="$2"
    local remaining=$((total - elapsed))
    if [[ "${USE_TTY_UI}" -eq 0 ]]; then
        return
    fi
    local mins=$((remaining / 60))
    local secs=$((remaining % 60))
    local bar
    bar="$(ui_progress_bar "${elapsed}" "${total}" 16)"
    printf '\r  %s Next review in %dm %02ds ' "${bar}" "${mins}" "${secs}"
}

ui_cooldown_tick() {
    local elapsed="$1"
    local total="$2"
    local remaining=$((total - elapsed))
    if [[ "${remaining}" -lt 0 ]]; then
        remaining=0
    fi
    if [[ "${USE_TTY_UI}" -eq 0 ]]; then
        return
    fi
    local mins=$((remaining / 60))
    local secs=$((remaining % 60))
    local bar
    bar="$(ui_progress_bar "${elapsed}" "${total}" 16)"
    printf '\r  %s Cooldown ends in %dm %02ds ' "${bar}" "${mins}" "${secs}"
    if [[ "${remaining}" -eq 0 ]]; then
        printf '\r\033[K'
        _emit_terminal "  ${C_GREEN}✓${C_RESET} Cooldown complete"
    fi
}

prompt_review_count() {
    if [[ -n "${MAX_RUNS}" ]]; then
        log "Review count: ${MAX_RUNS}"
        return
    fi

    if [[ "${SKIP_PROMPT}" -eq 1 ]]; then
        die "Review count required. Pass --reviews N or --max-runs N with --no-prompt."
    fi

    if [[ ! -t 0 ]]; then
        die "Interactive prompt unavailable. Pass --reviews N (e.g. ./run.sh --reviews 3)."
    fi

    local count=""
    while true; do
        if [[ "${USE_TTY_UI}" -eq 1 ]]; then
            printf '%b' "${C_BOLD}How many reviews would you like to do today? ${C_RESET}" >/dev/tty
        else
            printf 'How many reviews would you like to do today? ' >/dev/tty
        fi
        read -r count </dev/tty
        if [[ "${count}" =~ ^[1-9][0-9]*$ ]]; then
            MAX_RUNS="${count}"
            log "Plan for today: ${MAX_RUNS} review(s)"
            break
        fi
        printf 'Please enter a whole number greater than 0.\n' >/dev/tty
    done
}

on_signal() {
    SHUTDOWN=1
    log "Shutdown requested; finishing current cycle then exiting"
}

sleep_interruptible() {
    local seconds="$1"
    local elapsed=0
    if [[ "${USE_TTY_UI}" -eq 0 ]]; then
        log "Sleeping ${seconds}s before next review (browser closed, low memory)"
    fi
    while [[ "${elapsed}" -lt "${seconds}" ]] && [[ "${SHUTDOWN}" -eq 0 ]]; do
        ui_sleep_tick "${elapsed}" "${seconds}"
        sleep 1
        elapsed=$((elapsed + 1))
    done
    if [[ "${USE_TTY_UI}" -eq 1 ]]; then
        printf '\r\033[K'
    fi
}

cooldown_interruptible() {
    local seconds="$1"
    local elapsed=0
    if [[ "${USE_TTY_UI}" -eq 0 ]]; then
        log "Cooldown started for ${seconds}s"
    fi
    while [[ "${elapsed}" -lt "${seconds}" ]] && [[ "${SHUTDOWN}" -eq 0 ]]; do
        ui_cooldown_tick "${elapsed}" "${seconds}"
        sleep 1
        elapsed=$((elapsed + 1))
    done
    if [[ "${USE_TTY_UI}" -eq 1 ]]; then
        ui_cooldown_tick "${elapsed}" "${seconds}"
    fi
}

ORIG_ARGC=$#
while [[ $# -gt 0 ]]; do
    case "$1" in
        --mode)
            MODE="${2:?--mode requires a value (reviewer or contributor)}"
            shift 2
            if [[ "${MODE}" == "contributor" ]]; then
                # The rest belongs to the contributor CLI (contribute/cli.py).
                CONTRIB_ARGS=("$@")
                break
            fi
            ;;
        --once)
            ONCE=1
            MAX_RUNS=1
            MAX_RUNS_EXPLICIT=1
            SKIP_PROMPT=1
            shift
            ;;
        --reviews)
            MAX_RUNS="${2:?--reviews requires a value}"
            MAX_RUNS_EXPLICIT=1
            SKIP_PROMPT=1
            shift 2
            ;;
        --no-prompt)
            SKIP_PROMPT=1
            shift
            ;;
        --quest)
            QUEST="${2:?--quest requires a value}"
            shift 2
            ;;
        --review)
            REVIEW=1
            shift
            ;;
        --no-review)
            REVIEW=0
            shift
            ;;
        --submit)
            SUBMIT=1
            SUBMIT_EXPLICIT=1
            REVIEW=1
            shift
            ;;
        --no-submit)
            SUBMIT=0
            shift
            ;;
        --no-clone)
            NO_CLONE=1
            shift
            ;;
        --no-cleanup)
            NO_CLEANUP=1
            shift
            ;;
        --interval)
            INTERVAL="${2:?--interval requires a value}"
            shift 2
            ;;
        --max-runs)
            MAX_RUNS="${2:?--max-runs requires a value}"
            MAX_RUNS_EXPLICIT=1
            SKIP_PROMPT=1
            shift 2
            ;;
        --headed)
            HEADED=1
            shift
            ;;
        --foreground-priority)
            FOREGROUND=1
            shift
            ;;
        --clone-dir)
            CLONE_DIR="${2:?--clone-dir requires a value}"
            shift 2
            ;;
        --log-file)
            LOG_FILE="${2:?--log-file requires a value}"
            shift 2
            ;;
        --separate-steps)
            SEPARATE_STEPS=1
            shift
            ;;
        --fresh)
            FRESH=1
            shift
            ;;
        --provider)
            CLI_PROVIDER="${2:?--provider requires a value}"
            shift 2
            ;;
        --model)
            CLI_MODEL="${2:?--model requires a value}"
            shift 2
            ;;
        --explore-model)
            CLI_EXPLORE_MODEL="${2:?--explore-model requires a value}"
            shift 2
            ;;
        --auto-review-model)
            CLI_AUTO_REVIEW_MODEL="${2:?--auto-review-model requires a value}"
            shift 2
            ;;
        --auto-review)
            CLI_AUTO_REVIEW=1
            shift
            ;;
        --no-auto-review)
            CLI_AUTO_REVIEW=0
            shift
            ;;
        --configure-llm)
            EXTRA_ARGS=(configure_llm)
            shift
            ;;
        --configure-auto-review)
            EXTRA_ARGS=(configure_auto_review)
            shift
            ;;
        --forget-llm-key)
            EXTRA_ARGS=(forget_llm_key)
            shift
            ;;
        --setup)
            EXTRA_ARGS=(setup)
            shift
            ;;
        --check)
            EXTRA_ARGS=(check)
            shift
            ;;
        --status)
            EXTRA_ARGS=(status)
            shift
            ;;
        --version)
            EXTRA_ARGS=(version)
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            die "Unknown option: $1 (try --help)"
            ;;
    esac
done

init_ui

if [[ "${SHIPD_FRESH:-0}" == "1" ]]; then
    FRESH=1
fi

if [[ -z "${LOG_FILE}" ]]; then
    load_env_file "${ROOT_DIR}/.env"
    if [[ -n "${LOG_FILE:-}" ]]; then
        LOG_FILE="${ROOT_DIR}/${LOG_FILE#./}"
    else
        LOG_FILE="${DEFAULT_LOG_FILE}"
    fi
elif [[ "${LOG_FILE}" != /* ]]; then
    LOG_FILE="${ROOT_DIR}/${LOG_FILE#./}"
fi

# shipd.sh owns the run log (it tees every streamed line); keep LOG_FILE out
# of the Python child environment so orchestrator/activity don't double-write.
export -n LOG_FILE 2>/dev/null || true

if [[ -z "${INTERVAL}" ]]; then
    INTERVAL="${WATCH_INTERVAL_SEC:-${DEFAULT_INTERVAL}}"
fi
if [[ -z "${COOLDOWN_EVERY}" ]]; then
    COOLDOWN_EVERY="${WATCH_COOLDOWN_EVERY_COMPLETED:-${DEFAULT_COOLDOWN_EVERY}}"
fi
if [[ -z "${COOLDOWN_SEC}" ]]; then
    COOLDOWN_SEC="${WATCH_COOLDOWN_SEC:-${DEFAULT_COOLDOWN_SEC}}"
fi

mkdir -p "$(dirname "${LOG_FILE}")" "${LOG_DIR}" "${ROOT_DIR}/reviews" "${ROOT_DIR}/submissions"

activate_venv() {
    if [[ -f "${VENV_DIR}/bin/activate" ]]; then
        # shellcheck disable=SC1091
        source "${VENV_DIR}/bin/activate"
        log "Using virtualenv: ${VENV_DIR}"
    else
        log "No virtualenv at ${VENV_DIR}; using system Python"
    fi
}

resolve_python() {
    if command -v python3 >/dev/null 2>&1; then
        PYTHON=python3
    elif command -v python >/dev/null 2>&1; then
        PYTHON=python
    else
        die "Python not found. Install Python 3 or create .venv."
    fi
}

run_setup() {
    ui_header "Shipd setup"
    log "Starting setup"

    ui_spinner_start "Create virtualenv"
    if [[ ! -d "${VENV_DIR}" ]]; then
        "${PYTHON}" -m venv "${VENV_DIR}"
        ui_spinner_stop 0
        log "Created virtualenv at ${VENV_DIR}"
    else
        ui_spinner_stop 0
        log "Virtualenv already exists"
    fi

    # shellcheck disable=SC1091
    source "${VENV_DIR}/bin/activate"

    ui_spinner_start "Install Python dependencies"
    if pip install -q -r "${ROOT_DIR}/requirements.txt"; then
        ui_spinner_stop 0
        log "Dependencies installed"
    else
        ui_spinner_stop 1
        die "pip install failed"
    fi

    ui_spinner_start "Install Playwright Chromium"
    if playwright install chromium; then
        ui_spinner_stop 0
        log "Playwright Chromium ready"
    else
        ui_spinner_stop 1
        die "Playwright install failed"
    fi

    if command -v npm >/dev/null 2>&1; then
        ui_spinner_start "Build contributor terminal UI"
        if build_ts_tui; then
            ui_spinner_stop 0
            log "Terminal UI built (tui/dist)"
        else
            ui_spinner_stop 1
            log "WARNING: terminal UI build failed; contributor mode uses the plain board"
        fi
    fi

    log "Setup complete"
}

# The contributor board's TypeScript UI (tui/). Any failure only means the
# Python-drawn board is used instead.
build_ts_tui() {
    command -v node >/dev/null 2>&1 && command -v npm >/dev/null 2>&1 || return 1
    (
        cd "${TUI_DIR}" \
            && npm ci --no-audit --no-fund --silent >/dev/null 2>&1 \
            && npm run --silent build >/dev/null 2>&1
    )
}

# Use it on a terminal with Node, building it first when missing or stale.
# SHIPD_PLAIN=1 or SHIPD_TUI=python keep the Python board.
use_ts_tui() {
    [[ -t 0 && -t 1 ]] || return 1
    [[ "${SHIPD_PLAIN:-0}" != "1" && "${SHIPD_TUI:-}" != "python" ]] || return 1
    command -v node >/dev/null 2>&1 || return 1
    local entry="${TUI_DIR}/dist/index.js"
    if [[ -f "${entry}" && -d "${TUI_DIR}/node_modules" ]] \
        && [[ -z "$(find "${TUI_DIR}/src" "${TUI_DIR}/package-lock.json" -newer "${entry}" 2>/dev/null | head -1)" ]]; then
        return 0
    fi
    ui_spinner_start "Build terminal UI"
    if build_ts_tui; then
        ui_spinner_stop 0
        return 0
    fi
    ui_spinner_stop 1
    log "WARNING: terminal UI build failed (cd tui && npm ci && npm run build); using the plain board"
    return 1
}

# Apply --provider / --model / --explore-model on top of .env (call after every
# load_env_file). Model vars are blanked rather than unset when switching
# provider so python-dotenv in the child cannot reload the old provider's
# models from .env; an empty value means "use the provider default".
apply_llm_overrides() {
    if [[ -n "${CLI_PROVIDER}" ]]; then
        # tr instead of ${var,,}: macOS still ships bash 3.2.
        local wanted current
        wanted="$(printf '%s' "${CLI_PROVIDER}" | tr '[:upper:]' '[:lower:]')"
        current="$(printf '%s' "${REVIEW_PROVIDER:-anthropic}" | tr '[:upper:]' '[:lower:]')"
        if [[ "${wanted}" != "${current}" ]]; then
            [[ -z "${CLI_MODEL}" ]] && export REVIEW_MODEL=""
            [[ -z "${CLI_EXPLORE_MODEL}" ]] && export REVIEW_EXPLORE_MODEL=""
            [[ -z "${CLI_AUTO_REVIEW_MODEL}" ]] && export REVIEW_AUTO_REVIEW_MODEL=""
        fi
        export REVIEW_PROVIDER="${CLI_PROVIDER}"
    fi
    [[ -n "${CLI_MODEL}" ]] && export REVIEW_MODEL="${CLI_MODEL}"
    [[ -n "${CLI_EXPLORE_MODEL}" ]] && export REVIEW_EXPLORE_MODEL="${CLI_EXPLORE_MODEL}"
    [[ -n "${CLI_AUTO_REVIEW_MODEL}" ]] && export REVIEW_AUTO_REVIEW_MODEL="${CLI_AUTO_REVIEW_MODEL}"
    [[ -n "${CLI_AUTO_REVIEW}" ]] && export REVIEW_AUTO_REVIEW="${CLI_AUTO_REVIEW}"
    return 0
}

# Provider/model/key helper (review/llm_setup.py). API keys never pass through
# the shell: Python reads them from the env, the OS keychain or a hidden prompt.
llm_tool() {
    (cd "${AGENT_DIR}" && PYTHONPATH="${AGENT_DIR}" "${PYTHON}" -m review.llm_setup "$@")
}

log_lines() {
    local line
    while IFS= read -r line || [[ -n "${line}" ]]; do
        [[ -n "${line}" ]] && log "${line}"
    done <<< "$1"
    return 0
}

# First run: with no API key configured for the review LLM yet, walk through
# provider/model/key setup before anything else, then carry on with the run.
# Asks nothing once configured, or without a terminal (preflight then fails
# fast on the missing key).
setup_llm_on_first_run() {
    [[ "${REVIEW}" -eq 1 ]] && [[ -t 0 ]] || return 0
    load_env_file "${ENV_FILE}"
    apply_llm_overrides

    local args=(onboard --env-file "${ENV_FILE}")
    # Provider/models given on the command line: only ask for the key.
    if [[ -n "${CLI_PROVIDER}${CLI_MODEL}${CLI_EXPLORE_MODEL}" ]]; then
        args+=(--key-only)
    fi
    # Runs on the terminal directly: interactive prompts, hidden key input.
    local rc=0
    llm_tool "${args[@]}" || rc=$?
    if [[ "${rc}" -eq 3 ]]; then
        # New settings were saved to .env. Drop this shell's exported copies so
        # a base URL the setup removed cannot linger, then reload them.
        unset REVIEW_PROVIDER REVIEW_MODEL REVIEW_EXPLORE_MODEL REVIEW_LLM_BASE_URL REVIEW_AUTO_REVIEW_MODEL
        load_env_file "${ENV_FILE}"
    elif [[ "${rc}" -ne 0 ]]; then
        if [[ "${MODE}" == "contributor" ]]; then
            die "LLM is not set up (see above): rerun ./run.sh --mode contributor to try again, or set the provider's API key in .env (missing packages: ./run.sh --setup)"
        fi
        die "Review LLM is not set up (see above): rerun ./run.sh to try again, set the provider's API key in .env, or use --no-review (missing packages: ./run.sh --setup)"
    fi
}

# Exit 0 when the review LLM is usable. On a TTY a missing key is prompted for
# (hidden input) and stored; non-interactive runs fail fast instead of waiting.
ensure_llm_ready() {
    local output rc=0
    output="$(llm_tool ensure-key)" || rc=$?
    log_lines "${output}"
    return "${rc}"
}

preflight() {
    log "Preflight checks"
    resolve_python
    activate_venv

    if [[ ! -d "${AGENT_DIR}" ]]; then
        die "Missing agent directory: ${AGENT_DIR}"
    fi

    if [[ ! -f "${ENV_FILE}" ]]; then
        log "WARNING: ${ENV_FILE} not found — copy .env.example and fill in credentials"
    elif [[ -f "${ENV_FILE}" ]]; then
        load_env_file "${ENV_FILE}"
    fi
    apply_llm_overrides

    if [[ "${REVIEW}" -eq 1 ]] && ! ensure_llm_ready; then
        die "Review LLM is not ready (see above): run ./run.sh --configure-llm, set the provider's API key in .env, or use --no-review (missing packages: ./run.sh --setup)"
    fi

    if ! "${PYTHON}" -c "import playwright" 2>/dev/null; then
        die "Playwright not installed. Run: ./run.sh --setup"
    fi

    if [[ "${REVIEW}" -eq 1 ]]; then
        if ! command -v docker >/dev/null 2>&1; then
            die "Docker is required for Phase 0 test execution (install Docker or use --no-review)"
        fi
        if ! docker info >/dev/null 2>&1; then
            die "Docker daemon is not running (start Docker or use --no-review)"
        fi
    fi

    if [[ "${SUBMIT}" -eq 1 ]] && [[ "${REVIEW}" -eq 0 ]]; then
        if [[ "${SUBMIT_EXPLICIT}" -eq 1 ]]; then
            die "--submit requires --review (or a saved reviews/pending-submit.json for manual submit)"
        fi
        # Submit defaults off; --no-review implies nothing to submit.
        SUBMIT=0
    fi

    if [[ "${REVIEW}" -eq 1 ]] && [[ "${NO_CLONE}" -eq 1 ]]; then
        die "--no-review is required when using --no-clone (review needs a cloned repo)"
    fi

    log "Preflight passed (reviews=${MAX_RUNS:-prompt}, quest=${QUEST}, review=${REVIEW}, submit=${SUBMIT}, interval=${INTERVAL}s, cooldown_every=${COOLDOWN_EVERY}, cooldown_sec=${COOLDOWN_SEC}s)"
}

print_version() {
    local version
    version="$(cd "${AGENT_DIR}" && PYTHONPATH="${AGENT_DIR}" "${PYTHON}" -c "from importlib.metadata import version, PackageNotFoundError
try:
    print(version('shipd-agent'))
except PackageNotFoundError:
    from pathlib import Path
    import re
    text = Path('__init__.py').read_text(encoding='utf-8')
    match = re.search(r'__version__\\s*=\\s*[\"\\']([^\"\\']+)[\"\\']', text)
    print(match.group(1) if match else 'unknown')
" 2>/dev/null || echo "unknown")"
    printf 'shipd-agent %s\n' "${version}"
}

run_check() {
    ui_header "Shipd environment check"
    local ok=1

    resolve_python
    log "Python: $("${PYTHON}" --version 2>&1)"

    if [[ -d "${VENV_DIR}" ]]; then
        activate_venv
        log "Virtualenv: ${VENV_DIR}"
    else
        log "WARNING: No virtualenv at ${VENV_DIR} — run ./run.sh --setup"
        ok=0
    fi

    if [[ -f "${ENV_FILE}" ]]; then
        load_env_file "${ENV_FILE}"
        log "Env file: ${ENV_FILE}"
    else
        log "WARNING: Missing ${ENV_FILE} — copy .env.example"
        ok=0
    fi
    apply_llm_overrides

    local missing=()
    [[ -z "${AUTH_EMAIL:-}" ]] && missing+=("AUTH_EMAIL")
    [[ -z "${AUTH_PASSWORD:-}" ]] && missing+=("AUTH_PASSWORD")
    if [[ "${#missing[@]}" -gt 0 ]]; then
        log "WARNING: Missing credentials: ${missing[*]}"
        ok=0
    else
        log "Auth credentials: configured"
    fi

    # Provider, models and key source; the key itself is only shown masked.
    local llm_output llm_rc=0
    llm_output="$(llm_tool status 2>&1)" || llm_rc=$?
    log_lines "${llm_output}"
    if [[ "${llm_rc}" -ne 0 ]]; then
        log "WARNING: Review LLM not ready (required for --review; run ./run.sh --configure-llm)"
        ok=0
    fi

    if "${PYTHON}" -c "import playwright" 2>/dev/null; then
        log "Playwright: installed"
    else
        log "WARNING: Playwright not installed — run ./run.sh --setup"
        ok=0
    fi

    if command -v docker >/dev/null 2>&1; then
        if docker info >/dev/null 2>&1; then
            log "Docker: running"
        else
            log "WARNING: Docker installed but daemon not running"
            ok=0
        fi
    else
        log "WARNING: Docker not found (required for Phase 0 tests)"
        ok=0
    fi

    if [[ -f "${ROOT_DIR}/auth-jwt/shipd-auth.json" ]]; then
        log "Saved Shipd session: present"
    else
        log "Saved Shipd session: none (first run will sign in via IMAP OTP)"
    fi

    log_msg "$(print_version)"

    if [[ "${ok}" -eq 1 ]]; then
        if [[ "${USE_TTY_UI}" -eq 1 ]]; then
            _emit_terminal "${C_GREEN}${C_BOLD}✓ Environment ready${C_RESET}"
        else
            log "Environment ready"
        fi
        return 0
    fi

    if [[ "${USE_TTY_UI}" -eq 1 ]]; then
        _emit_terminal "${C_YELLOW}${C_BOLD}⚠ Fix warnings above before running reviews${C_RESET}"
    else
        log "Fix warnings above before running reviews"
    fi
    return 1
}

run_status() {
    resolve_python
    activate_venv

    ui_header "Shipd session status"
    log_msg "$(print_version)"
    log "Log file: ${LOG_FILE}"

    local summary batch_msg
    summary="$(cd "${AGENT_DIR}" && PYTHONPATH="${AGENT_DIR}" "${PYTHON}" -c "from stats.session_stats import format_summary_log; print(format_summary_log())" 2>/dev/null || true)"
    if [[ -n "${summary}" ]]; then
        log "${summary}"
    fi

    batch_msg="$(cd "${AGENT_DIR}" && PYTHONPATH="${AGENT_DIR}" "${PYTHON}" -c "
from stats import watch_batch
batch = watch_batch.get_active_batch()
if batch is None:
    print('Batch: none (no saved progress)')
else:
    print(watch_batch.format_resume_message(batch))
" 2>/dev/null || true)"
    if [[ -n "${batch_msg}" ]]; then
        log "${batch_msg}"
    fi

    ui_session_panel
}

build_orchestrator_args() {
    ORCH_ARGS=(--quest "${QUEST}")
    [[ "${HEADED}" -eq 1 ]] && ORCH_ARGS+=(--headed)
    [[ "${NO_CLONE}" -eq 1 ]] && ORCH_ARGS+=(--no-clone)
    [[ "${NO_CLEANUP}" -eq 1 ]] && ORCH_ARGS+=(--no-cleanup)
    [[ "${REVIEW}" -eq 1 ]] && ORCH_ARGS+=(--review)
    [[ "${SUBMIT}" -eq 1 ]] && ORCH_ARGS+=(--submit)
    [[ "${FOREGROUND}" -eq 1 ]] && ORCH_ARGS+=(--foreground-priority)
    [[ -n "${CLONE_DIR}" ]] && ORCH_ARGS+=(--clone-dir "${CLONE_DIR}")
    # No --log-file: shipd.sh tees every streamed line into LOG_FILE itself;
    # passing it would write each orchestrator/activity line twice.

    # Single runs (run_once) pass "single" and skip the watch/batch flags.
    if [[ -n "${MAX_RUNS}" ]] && [[ "${1:-}" != "single" ]]; then
        [[ "${FRESH}" -eq 1 ]] && ORCH_ARGS+=(--fresh)
        ORCH_ARGS+=(
            --watch
            --max-runs "${MAX_RUNS}"
            --interval "${INTERVAL}"
            --cooldown-every "${COOLDOWN_EVERY}"
            --cooldown-sec "${COOLDOWN_SEC}"
        )
    fi
}

run_python_stream() {
    local script="$1"
    shift
    log "Running: ${PYTHON} ${script} $*"

    local rc=0
    set +e
    (
        cd "${AGENT_DIR}" && PYTHONUNBUFFERED=1 PYTHONPATH="${AGENT_DIR}" "${PYTHON}" -u "${script}" "$@"
    ) 2>&1 | while IFS= read -r line || [[ -n "${line}" ]]; do
        ui_process_stream_line "$line"
    done
    rc=${PIPESTATUS[0]}
    set -e
    return "${rc}"
}

run_python() {
    run_python_stream "$@"
}

run_python_or_log() {
    local script="$1"
    shift
    local code=0
    run_python_stream "${script}" "$@" || code=$?
    if (( code == 0 )); then
        log "Finished: ${script}"
        return 0
    fi
    log "WARNING: ${script} exited with status ${code}"
    return "${code}"
}

reset_session_stats() {
    (cd "${AGENT_DIR}" && PYTHONPATH="${AGENT_DIR}" "${PYTHON}" -c "from stats.session_stats import reset_session; reset_session()")
    log "Session stats reset"
}

batch_python() {
    (cd "${AGENT_DIR}" && PYTHONPATH="${AGENT_DIR}" "${PYTHON}" -c "$1")
}

clear_watch_batch() {
    batch_python "from stats.watch_batch import clear_batch; clear_batch()"
    log "Cleared saved batch resume state"
}

apply_watch_resume() {
    local info max completed message
    info="$(batch_python "
from stats import watch_batch
batch = watch_batch.get_active_batch()
if batch is None:
    raise SystemExit(1)
print(batch['max_runs'])
print(batch['completed_runs'])
print(watch_batch.format_resume_message(batch))
")" || return 1

    max="$(printf '%s\n' "${info}" | sed -n '1p')"
    completed="$(printf '%s\n' "${info}" | sed -n '2p')"
    message="$(printf '%s\n' "${info}" | sed -n '3p')"

    if [[ "${MAX_RUNS_EXPLICIT}" -eq 1 ]] && [[ -n "${MAX_RUNS}" ]] && [[ "${MAX_RUNS}" != "${max}" ]]; then
        die "Saved batch targets ${max} reviews (${completed} done). Use --fresh to start ${MAX_RUNS} new reviews."
    fi

    MAX_RUNS="${max}"
    RESUME_BATCH=1
    SKIP_PROMPT=1
    log "${message}"
}

check_watch_batch_compatible() {
    local cleanup_arg="None"
    if [[ "${NO_CLEANUP}" -eq 1 ]]; then
        cleanup_arg="False"
    fi
    batch_python "
from stats import watch_batch
batch = watch_batch.get_active_batch()
if batch is None:
    raise SystemExit(0)
options = {
    'review': ${REVIEW} == 1,
    'submit': ${SUBMIT} == 1,
    'clone': $((1 - NO_CLONE)) == 1,
    'cleanup': ${cleanup_arg},
    'separate_steps': ${SEPARATE_STEPS} == 1,
    'cooldown_every': int('${COOLDOWN_EVERY}'),
    'cooldown_sec': int('${COOLDOWN_SEC}'),
}
if not watch_batch.options_compatible(
    batch,
    quest='${QUEST}',
    interval_sec=int('${INTERVAL}'),
    options=options,
):
    raise SystemExit(1)
" || die "Saved batch options differ from current flags — rerun with --fresh or SHIPD_FRESH=1"
}

prepare_watch_batch_start() {
    local cleanup_arg="None"
    if [[ "${NO_CLEANUP}" -eq 1 ]]; then
        cleanup_arg="False"
    fi
    batch_python "
from stats import watch_batch
watch_batch.start_batch(
    max_runs=int('${MAX_RUNS}'),
    quest='${QUEST}',
    interval_sec=int('${INTERVAL}'),
    options={
        'review': ${REVIEW} == 1,
        'submit': ${SUBMIT} == 1,
        'clone': $((1 - NO_CLONE)) == 1,
        'cleanup': ${cleanup_arg},
        'separate_steps': ${SEPARATE_STEPS} == 1,
        'cooldown_every': int('${COOLDOWN_EVERY}'),
        'cooldown_sec': int('${COOLDOWN_SEC}'),
    },
)
"
}

record_watch_run() {
    batch_python "from stats.watch_batch import record_run_complete; record_run_complete('${1}')"
}

next_watch_run_number() {
    batch_python "
from stats import watch_batch
batch = watch_batch.get_active_batch()
if batch is None:
    print(0)
else:
    print(watch_batch.next_run_number(batch))
"
}

watch_batch_is_active() {
    batch_python "
from stats import watch_batch
raise SystemExit(0 if watch_batch.get_active_batch() else 1)
"
}

completed_review_count() {
    batch_python "
from stats.session_stats import get_summary
print(int(get_summary().get('total_completed', 0)))
"
}

get_last_cooldown_at() {
    batch_python "
from stats import watch_batch
batch = watch_batch.get_active_batch()
print(int(batch.get('last_cooldown_at', 0)) if batch else 0)
"
}

record_cooldown_at() {
    batch_python "from stats.watch_batch import record_cooldown; record_cooldown(${1})"
}

init_batch_session() {
    if [[ "${FRESH}" -eq 1 ]]; then
        clear_watch_batch
        reset_session_stats
        return
    fi

    if [[ "${RESUME_BATCH}" -eq 1 ]]; then
        check_watch_batch_compatible
        log "Continuing saved batch (session stats preserved)"
        return
    fi

    reset_session_stats
}

record_workflow_failure() {
    (cd "${AGENT_DIR}" && PYTHONPATH="${AGENT_DIR}" "${PYTHON}" -c "from stats.session_stats import record_failure; record_failure()")
}

log_session_summary() {
    local clock_message
    clock_message="$(cd "${AGENT_DIR}" && PYTHONPATH="${AGENT_DIR}" "${PYTHON}" -c "
from stats.session_stats import format_clock_out_message
print(format_clock_out_message())
" 2>/dev/null || true)"
    if [[ -n "${clock_message}" ]]; then
        log "Clock-out message:"
        while IFS= read -r line || [[ -n "${line}" ]]; do
            log "  ${line}"
        done <<< "${clock_message}"
    fi
    ui_session_panel
}

find_latest_submission() {
    local base="${CLONE_DIR:-${SUBMISSIONS_DIR:-${ROOT_DIR}/submissions}}"
    # Python children run from AGENT_DIR, so relative paths resolve there.
    [[ "${base}" == /* ]] || base="${AGENT_DIR}/${base}"
    local dir
    dir="$(ls -td "${base}"/*/ 2>/dev/null | head -1 || true)"
    dir="${dir%/}"
    if [[ -z "${dir}" ]] || [[ ! -d "${dir}" ]]; then
        log "WARNING: No cloned submission found under ${base}"
        return 1
    fi
    printf '%s' "${dir}"
}

load_session_review_url() {
    (cd "${AGENT_DIR}" && PYTHONPATH=. "${PYTHON}" -c "from review.review_bundles import load_session_meta; print(load_session_meta()['review_url'])")
}

run_separate_phase() {
    local phase="$1"
    local label="$2"
    shift 2
    ui_phase_update "${phase}" "start"
    if run_python_or_log "$@"; then
        ui_phase_update "${phase}" "done"
        return 0
    fi
    ui_phase_update "${phase}" "fail"
    return 1
}

separate_steps_clock_out() {
    # The orchestrator clocks out on its own; separate steps must do it explicitly.
    run_python_or_log workflow/time_logs.py --quest "${QUEST}" --clock-out \
        || log "WARNING: Clock out failed; stop the clock manually on Shipd"
}

run_separate_steps_cycle() {
    log "Cycle mode: separate steps"
    local cycle_ok=0 review_failed=0

    run_separate_phase auth "Sign in (auth/auth.py)" auth/auth.py || return 1
    run_separate_phase clock_in "Clock in for quest ${QUEST} (workflow/time_logs.py)" workflow/time_logs.py --quest "${QUEST}" || return 1

    local review_args=()
    [[ "${HEADED}" -eq 1 ]] && review_args+=(--headed)
    [[ "${NO_CLONE}" -eq 1 ]] && review_args+=(--no-clone)
    [[ -n "${CLONE_DIR}" ]] && review_args+=(--clone-dir "${CLONE_DIR}")
    review_args+=(--quest "${QUEST}")
    run_separate_phase reserve "Reserve submission and clone (workflow/review.py)" workflow/review.py "${review_args[@]}" || return 1

    if [[ "${REVIEW}" -eq 1 ]]; then
        local repo_path review_url
        repo_path="$(find_latest_submission)" || return 1
        review_url="$(load_session_review_url)" || return 1
        log "Review target: ${repo_path}"
        log "Review URL: ${review_url}"
        if run_separate_phase review "Autonomous review (review/agent.py)" review/agent.py "${repo_path}" --quest "${QUEST}" --review-url "${review_url}"; then
            :
        else
            # The caller records the failure once for the whole cycle.
            cycle_ok=1
            review_failed=1
            log "WARNING: Review agent failed; skipping submit"
        fi
    else
        ui_phase_update review "skip"
    fi

    if [[ "${SUBMIT}" -eq 1 ]] && [[ "${review_failed}" -eq 1 ]]; then
        ui_phase_update submit "skip:review-failed"
    elif [[ "${SUBMIT}" -eq 1 ]]; then
        local submit_args=()
        [[ "${HEADED}" -eq 1 ]] && submit_args+=(--headed)
        submit_args+=(--quest "${QUEST}")
        if run_separate_phase submit "Submit on Shipd (workflow/submit_from_json.py)" workflow/submit_from_json.py "${submit_args[@]}"; then
            # Never resubmit a stale review on a later cycle.
            rm -f "${ROOT_DIR}/reviews/pending-submit.json"
        else
            cycle_ok=1
        fi
    else
        ui_phase_update submit "skip"
    fi

    if [[ "${REVIEW}" -eq 1 ]] && [[ "${NO_CLEANUP}" -eq 0 ]]; then
        if run_separate_phase cleanup "Cleanup cloned repo and Docker (workflow/cleanup.py)" workflow/cleanup.py --from-session-meta; then
            :
        else
            log "WARNING: Post-review cleanup failed; artifacts may remain"
        fi
    elif [[ "${NO_CLEANUP}" -eq 1 ]]; then
        ui_phase_update cleanup "skip:no-cleanup"
    else
        ui_phase_update cleanup "skip"
    fi

    ui_phase_update stats "start"
    ui_phase_update stats "done"
    return "${cycle_ok}"
}

run_separate_steps_batch() {
    local cycle=0
    trap on_signal INT TERM
    trap '' TSTP

    if [[ "${RESUME_BATCH}" -eq 0 ]]; then
        prepare_watch_batch_start
    fi

    log "Batch started: ${MAX_RUNS} review(s), interval=${INTERVAL}s between cycles, cooldown every ${COOLDOWN_EVERY} completed review(s) for ${COOLDOWN_SEC}s"

    while [[ "${SHUTDOWN}" -eq 0 ]]; do
        if ! watch_batch_is_active; then
            break
        fi

        cycle="$(next_watch_run_number)"
        if [[ "${cycle}" -le 0 ]] || [[ "${cycle}" -gt "${MAX_RUNS}" ]]; then
            break
        fi

        ui_review_banner "${cycle}" "${MAX_RUNS}"

        if run_separate_steps_cycle; then
            record_watch_run "done"
            if [[ "${USE_TTY_UI}" -eq 1 ]]; then
                _emit_terminal "${C_GREEN}${C_BOLD}  ✓ Review ${cycle}/${MAX_RUNS} completed${C_RESET}"
            else
                log "Review ${cycle}/${MAX_RUNS} completed successfully"
            fi
        else
            record_workflow_failure
            record_watch_run "fail"
            if [[ "${USE_TTY_UI}" -eq 1 ]]; then
                _emit_terminal "${C_RED}${C_BOLD}  ✗ Review ${cycle}/${MAX_RUNS} failed; continuing${C_RESET}"
            else
                log "Review ${cycle}/${MAX_RUNS} failed; continuing with remaining reviews"
            fi
        fi
        log_session_summary

        if ! watch_batch_is_active || [[ "${SHUTDOWN}" -eq 1 ]]; then
            break
        fi

        local completed_reviews=0 last_cooldown_at=0
        completed_reviews="$(completed_review_count)"
        last_cooldown_at="$(get_last_cooldown_at)"
        # Failed runs leave the completed count unchanged; cool down once per milestone.
        if [[ "${COOLDOWN_EVERY}" -gt 0 ]] && [[ "${COOLDOWN_SEC}" -gt 0 ]] && [[ "${completed_reviews}" -gt "${last_cooldown_at}" ]] && (( completed_reviews % COOLDOWN_EVERY == 0 )); then
            record_cooldown_at "${completed_reviews}"
            log "Cooldown triggered after ${completed_reviews} completed reviews. Waiting ${COOLDOWN_SEC}s."
            cooldown_interruptible "${COOLDOWN_SEC}"
        else
            sleep_interruptible "${INTERVAL}"
        fi
    done

    trap - INT TERM
    if watch_batch_is_active; then
        apply_watch_resume >/dev/null 2>&1 || true
        log "Batch paused; rerun ./run.sh to continue"
    else
        log "Batch finished: ${MAX_RUNS} review(s) completed"
        separate_steps_clock_out
    fi
}

run_orchestrator_batch() {
    trap on_signal INT TERM
    trap '' TSTP
    build_orchestrator_args

    log "Batch started: ${MAX_RUNS} review(s) via orchestrator"
    run_python_stream -m workflow.orchestrator "${ORCH_ARGS[@]}" || true
    trap - INT TERM
    log "Batch finished: scheduled ${MAX_RUNS} review(s)"
}

run_once() {
    if [[ "${SEPARATE_STEPS}" -eq 1 ]]; then
        ui_review_banner 1 1
        if run_separate_steps_cycle; then
            if [[ "${USE_TTY_UI}" -eq 1 ]]; then
                _emit_terminal "${C_GREEN}${C_BOLD}  ✓ Review 1/1 completed${C_RESET}"
            else
                log "Review 1/1 completed"
            fi
        else
            record_workflow_failure
            separate_steps_clock_out
            die "Pipeline cycle failed"
        fi
        separate_steps_clock_out
    else
        build_orchestrator_args single
        run_python_stream -m workflow.orchestrator "${ORCH_ARGS[@]}" || die "Pipeline cycle failed"
    fi
}

# Bare interactive ./run.sh asks; any flag or no terminal keeps the reviewer
# default so existing cron jobs and scripts behave exactly as before.
choose_mode() {
    if [[ -n "${MODE}" ]]; then
        case "${MODE}" in
            reviewer|contributor) return 0 ;;
            *) die "--mode must be reviewer or contributor (got: ${MODE})" ;;
        esac
    fi
    if [[ "${ORIG_ARGC}" -gt 0 ]] || [[ ! -t 0 ]]; then
        MODE="reviewer"
        return 0
    fi
    local choice=""
    printf '%b' "${C_BOLD}What are you doing today?${C_RESET}\n  1) Reviewer    — review the Shipd queue\n  2) Contributor — create Olympus submissions\nChoose 1 or 2: " >/dev/tty
    read -r choice </dev/tty
    case "${choice}" in
        2|c|C|contributor) MODE="contributor" ;;
        *) MODE="reviewer" ;;
    esac
}

# First contributor run on a terminal: ask whether to drive Shipd through the
# challenge page in a headless browser (default) or the Shipd CLI, and save the
# answer as SHIPD_BACKEND in .env. A --backend argument answers it for this run.
setup_shipd_backend_on_first_run() {
    [[ -t 0 ]] || return 0
    [[ -z "${SHIPD_BACKEND:-}" ]] || return 0
    local arg
    for arg in ${CONTRIB_ARGS[@]+"${CONTRIB_ARGS[@]}"}; do
        [[ "${arg}" == --backend* ]] && return 0
    done
    (
        cd "${AGENT_DIR}" && PYTHONPATH="${AGENT_DIR}" "${PYTHON}" -m contribute.backend \
            --env-file "${ENV_FILE}" --if-unset </dev/tty
    ) || log "WARNING: could not save the Shipd backend choice; using the browser"
    load_env_file "${ENV_FILE}"
}

# First run on a terminal: ask for the Shipd sign-in email and an app password
# for that mailbox, so sign-in reads the emailed code itself and runs headless.
# The email goes to .env, the password to the OS keychain (never .env). Asks
# nothing once both are set; Enter skips (sign in by hand instead).
setup_shipd_sign_in_on_first_run() {
    [[ -t 0 ]] || return 0
    [[ -n "${AUTH_EMAIL:-}" && -n "${AUTH_PASSWORD:-}" ]] && return 0
    [[ "${SHIPD_SIGN_IN:-}" == "manual" ]] && return 0
    (
        cd "${AGENT_DIR}" && PYTHONPATH="${AGENT_DIR}" "${PYTHON}" -m contribute.backend \
            --env-file "${ENV_FILE}" --sign-in-if-unset </dev/tty
    ) || log "WARNING: Shipd sign-in setup did not finish; sign in by hand when asked"
    load_env_file "${ENV_FILE}"
}

run_contributor() {
    resolve_python
    activate_venv
    load_env_file "${ENV_FILE}"
    apply_llm_overrides
    ui_header "Shipd Agent — Contributor"
    # The content agents run on the review LLM: same first-run setup.
    setup_llm_on_first_run
    setup_shipd_backend_on_first_run
    # The browser signs in to Shipd; the Shipd CLI has its own `shipd login`.
    if [[ "${SHIPD_BACKEND:-browser}" != "cli" ]] && [[ " ${CONTRIB_ARGS[*]-} " != *" --backend cli "* ]]; then
        setup_shipd_sign_in_on_first_run
    fi
    local rc=0
    # bash 3.2 (macOS) treats an empty "${arr[@]}" as unbound under set -u.
    local -a cmd=("${PYTHON}" -m contribute.cli ${CONTRIB_ARGS[@]+"${CONTRIB_ARGS[@]}"})
    if use_ts_tui; then
        cmd=(node "${TUI_DIR}/dist/index.js" -- "${cmd[@]}")
    fi
    # Outlive a Ctrl+C on the plain board so the cleanup below still runs.
    trap ':' INT
    (
        cd "${AGENT_DIR}" && PYTHONUNBUFFERED=1 PYTHONPATH="${AGENT_DIR}" "${cmd[@]}"
    ) || rc=$?
    trap - INT
    # A forced stop (the second Ctrl+C, on either board, exits 137) kills the
    # agents mid-step, so clear what they left. The first Ctrl+C stops
    # gracefully (exit 130) and keeps the storage for the resume.
    if [[ "${rc}" -eq 137 ]]; then
        log "Forced stop: clearing contributor containers, images, volumes, build cache and clones"
        (
            cd "${AGENT_DIR}" && PYTHONPATH="${AGENT_DIR}" "${PYTHON}" -m contribute.cli clean --interrupted
        ) || log "WARNING: cleanup failed; run ./run.sh --mode contributor clean --interrupted"
    fi
    exit "${rc}"
}

main() {
    choose_mode
    if [[ "${MODE}" == "contributor" ]]; then
        run_contributor
    fi

    if [[ "${#EXTRA_ARGS[@]}" -gt 0 ]]; then
        case "${EXTRA_ARGS[0]}" in
            setup)
                resolve_python
                run_setup
                exit 0
                ;;
            check)
                init_ui
                mkdir -p "${LOG_DIR}"
                run_check
                exit $?
                ;;
            status)
                init_ui
                mkdir -p "${LOG_DIR}"
                resolve_python
                run_status
                exit 0
                ;;
            version)
                resolve_python
                print_version
                exit 0
                ;;
            configure_llm|configure_auto_review|forget_llm_key)
                resolve_python
                activate_venv
                load_env_file "${ENV_FILE}"
                apply_llm_overrides
                if [[ "${EXTRA_ARGS[0]}" == "configure_llm" ]]; then
                    # Runs on the terminal directly: interactive prompts, hidden key input.
                    llm_tool configure --env-file "${ENV_FILE}"
                elif [[ "${EXTRA_ARGS[0]}" == "configure_auto_review" ]]; then
                    llm_tool configure-auto-review --env-file "${ENV_FILE}"
                else
                    llm_tool forget
                fi
                exit $?
                ;;
        esac
    fi

    resolve_python
    activate_venv

    ui_header "Shipd Agent"
    log_msg "$(print_version)"
    log "Log file: ${LOG_FILE}"

    setup_llm_on_first_run
    setup_shipd_sign_in_on_first_run

    if [[ "${FRESH}" -eq 0 ]] && [[ "${ONCE}" -eq 0 ]]; then
        apply_watch_resume || true
    fi

    prompt_review_count
    preflight
    init_batch_session

    if [[ "${ONCE}" -eq 1 ]] || [[ "${MAX_RUNS}" -eq 1 ]]; then
        log "Running 1 review"
        run_once
        ui_header "Done — 1/1 review completed"
        log_session_summary
        exit 0
    fi

    if [[ "${SEPARATE_STEPS}" -eq 1 ]]; then
        run_separate_steps_batch
    else
        run_orchestrator_batch
    fi

    ui_header "Done — ${MAX_RUNS} review(s) scheduled"
    log_session_summary
}

main "$@"
