#!/usr/bin/env bash
# Code checks for scanx_notification_service.
#
#   bash check.sh              run everything: lint, test, security (keeps going after a failure,
#                              prints a summary, exits non-zero if anything failed)
#   bash check.sh lint         ruff: style, unused code, import order, likely bugs
#   bash check.sh test         pytest: unit tests, plus the database tests if TEST_DATABASE_URL is set
#   bash check.sh security     bandit + pip-audit + secrets scan (all three)
#   bash check.sh bandit       bandit only: insecure patterns in app/
#   bash check.sh audit        pip-audit only: known vulnerabilities in requirements.txt (needs internet, ~1 min)
#   bash check.sh secrets      secrets scan only: .env not tracked, no keys/passwords/webhook URLs in files
#   bash check.sh setup        create .venv and install the dev tools (first time, or after requirements change)
#
# Several tasks at once:  bash check.sh lint test
#
# Database tests WIPE the database they point at. Use a throwaway one, never scanx_app:
#   TEST_DATABASE_URL=postgresql://postgres@localhost:55432/scanx_test bash check.sh test
#
# Every check only reads the code; none of them changes a file (ruff runs without --fix).
set -uo pipefail

cd "$(dirname "$0")"

if [[ -x .venv/Scripts/python.exe || -x .venv/Scripts/python ]]; then
  PY=.venv/Scripts/python     # Windows (Git Bash)
elif [[ -x .venv/bin/python ]]; then
  PY=.venv/bin/python         # Linux / macOS / Cloud Shell
else
  PY=""
fi

bold() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
ok()   { printf '\033[32m[ OK ]\033[0m %s\n' "$*"; }
bad()  { printf '\033[31m[FAIL]\033[0m %s\n' "$*"; }

need_venv() {
  if [[ -z "$PY" ]]; then
    bad "No .venv found. Run: bash check.sh setup"
    return 1
  fi
  if ! "$PY" -c "import ruff, pytest, bandit, pip_audit" 2>/dev/null \
     && ! { "$PY" -m ruff --version && "$PY" -m bandit --version && "$PY" -m pip_audit --version; } >/dev/null 2>&1; then
    bad "Dev tools missing from .venv. Run: bash check.sh setup"
    return 1
  fi
}

# --- tasks -------------------------------------------------------------------------------------

task_setup() {
  bold "setup: .venv + dev tools"
  local base
  base="$(command -v python3 || command -v python || true)"
  [[ -z "$base" ]] && { bad "python not found on PATH"; return 1; }
  [[ -z "$PY" ]] && "$base" -m venv .venv
  if [[ -x .venv/Scripts/python.exe || -x .venv/Scripts/python ]]; then PY=.venv/Scripts/python; else PY=.venv/bin/python; fi
  "$PY" -m pip install -q --upgrade pip && "$PY" -m pip install -q -r requirements-dev.txt
}

task_lint() {
  bold "lint: ruff"
  need_venv || return 1
  "$PY" -m ruff check app tests
}

task_test() {
  bold "test: pytest"
  need_venv || return 1
  if [[ -z "${TEST_DATABASE_URL:-}" ]]; then
    echo "TEST_DATABASE_URL is not set: database tests will be SKIPPED (unit tests only)."
    echo "To include them, point it at a throwaway database (it gets wiped), e.g."
    echo "  TEST_DATABASE_URL=postgresql://postgres@localhost:55432/scanx_test bash check.sh test"
  elif [[ "$TEST_DATABASE_URL" == *"/scanx_app"* ]]; then
    bad "TEST_DATABASE_URL points at scanx_app. The tests wipe their database; use a throwaway one."
    return 1
  fi
  "$PY" -m pytest -q -p no:warnings
}

task_bandit() {
  bold "security: bandit (insecure code patterns in app/)"
  need_venv || return 1
  "$PY" -m bandit -q -r app && ok "no issues found"
}

task_audit() {
  bold "security: pip-audit (known vulnerabilities in requirements.txt)"
  need_venv || return 1
  "$PY" -m pip_audit -r requirements.txt --progress-spinner off
}

task_secrets() {
  bold "security: secrets scan"
  local failed=0

  # 1. .env must never be committed.
  if git ls-files --error-unmatch .env >/dev/null 2>&1; then
    bad ".env is tracked by git. Run: git rm --cached .env"
    failed=1
  else
    ok ".env is not tracked by git"
  fi

  # 2. No real secrets in files that would be committed (tracked + new, not ignored).
  #    Placeholders like <password> don't match. A line holding a deliberate fake value can be
  #    excluded with a "secrets-scan: ignore" comment on it.
  local patterns=(
    'chat\.googleapis\.com/v1/spaces/[^"[:space:]]+key=[A-Za-z0-9_-]{20,}'   # real Chat webhook URL
    'AIza[0-9A-Za-z_-]{35}'                                                  # Google API key
    '"private_key": *"-----BEGIN'                                            # service-account key file
    '(sk|rk)_live_[0-9A-Za-z]{20,}'                                          # Stripe live key
    'whsec_[0-9A-Za-z]{20,}'                                                 # Stripe webhook secret
    'postgres(ql)?(\+[a-z0-9]+)?://[^:/@[:space:]]+:[^@[:space:]<>]{6,}@'    # DB URL with a password
  )
  local files
  files="$(git ls-files -co --exclude-standard 2>/dev/null | grep -v -E '^(\.venv|check\.sh$)' || true)"
  local hits=""
  if [[ -n "$files" ]]; then
    local p
    for p in "${patterns[@]}"; do
      hits+="$(echo "$files" | tr '\n' '\0' | xargs -0 grep -n -I -E -- "$p" 2>/dev/null \
               | grep -v 'secrets-scan: ignore' || true)"
      hits+=$'\n'
    done
  fi
  hits="$(echo "$hits" | sed '/^[[:space:]]*$/d')"
  if [[ -n "$hits" ]]; then
    bad "Possible secrets found (file:line, value hidden):"
    echo "$hits" | cut -d: -f1,2 | sort -u | sed 's/^/  /'
    failed=1
  else
    ok "no keys, passwords or webhook URLs found in project files"
  fi
  return $failed
}

task_security() {
  local rc=0
  task_bandit || rc=1
  task_audit || rc=1
  task_secrets || rc=1
  return $rc
}

# --- runner ----------------------------------------------------------------------------------

usage() { sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; }

run() {
  case "$1" in
    setup) task_setup ;;
    lint) task_lint ;;
    test) task_test ;;
    security) task_security ;;
    bandit) task_bandit ;;
    audit) task_audit ;;
    secrets) task_secrets ;;
    all) task_lint; local a=$?; task_test; local b=$?; task_security; local c=$?
         RESULTS+=("lint:$a" "test:$b" "security:$c"); return $(( a || b || c )) ;;
    -h|--help|help) usage; exit 0 ;;
    *) bad "Unknown task: $1"; usage; exit 2 ;;
  esac
}

RESULTS=()
TASKS=("$@")
[[ ${#TASKS[@]} -eq 0 ]] && TASKS=(all)

overall=0
for t in "${TASKS[@]}"; do
  run "$t"
  rc=$?
  [[ "$t" != "all" ]] && RESULTS+=("$t:$rc")
  [[ $rc -ne 0 ]] && overall=1
done

bold "summary"
for r in "${RESULTS[@]}"; do
  name="${r%%:*}"; code="${r##*:}"
  if [[ "$code" == "0" ]]; then ok "$name"; else bad "$name"; fi
done
exit $overall
