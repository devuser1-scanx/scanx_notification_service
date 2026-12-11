#!/usr/bin/env bash
# Deploy scanx-notification-service to Cloud Run from source. Same command for the first
# deploy and every one after it: it sets the full list of secrets and env vars each time.
#
# Run from this folder (Cloud Shell or Git Bash):  bash deploy.sh
#
# Steps: 1) check the gcloud login (opens `gcloud auth login` if needed) and ask you to confirm
# the account, 2) check the project, 3) build + deploy, 4) print the URLs and call /healthz.
# Long steps show a spinner, the elapsed time and gcloud's latest status line. Full output of
# each step is kept in a log file whose path is printed if the step fails.
set -euo pipefail

PROJECT_ID="${PROJECT_ID:-vernal-maker-473121-k4}"                  # project number 794794356928
INSTANCE="${INSTANCE:-vernal-maker-473121-k4:us-central1:scanx-postgres-db}" # gcloud sql instances list --format="value(connectionName)"
REGION="us-central1"
SERVICE="scanx-notification-service"
PROJECT_NUMBER="794794356928"

SA="scanx-notification-service@${PROJECT_ID}.iam.gserviceaccount.com"
SCHED_SA="scheduler-invoker@${PROJECT_ID}.iam.gserviceaccount.com"
# Cloud Run's deterministic URL: the audience Cloud Scheduler signs its calls for, and the base
# of the "Images sent" links on the cards.
SERVICE_URL="https://${SERVICE}-${PROJECT_NUMBER}.${REGION}.run.app"

# Service account(s) allowed to call POST /requests/images: Command Center's Cloud Run runtime
# service account (comma-separated if more than one, e.g. staging and production). Find it with:
#   gcloud run services describe scanx-command-center-staging --region us-central1 \
#     --format='value(spec.template.spec.serviceAccountName)'
# (empty output = the default compute account, 794794356928-compute@developer.gserviceaccount.com)
# Set to "" to keep POST /requests/images switched off.
REQUEST_CALLER_EMAILS="${REQUEST_CALLER_EMAILS-794794356928-compute@developer.gserviceaccount.com}"

# --- helpers ---------------------------------------------------------------------------------

LOG_DIR="$(mktemp -d)"
SPIN_PID=""
LAST_LOG=""  # output of the most recent run_step

cleanup() {
  [[ -n "$SPIN_PID" ]] && kill "$SPIN_PID" 2>/dev/null || true
  printf '\033[?25h'  # show the cursor again
}
trap cleanup EXIT
trap 'echo; echo "Cancelled." >&2; exit 130' INT TERM

term_width() {
  local w
  w="$(tput cols 2>/dev/null || true)"
  echo "${w:-100}"
}

# run_step "Message" command args...
# Runs the command in the background with its output going to a log file, and animates
# "Message .  (12s)  <gcloud's latest line>" until it finishes. Exits the script on failure.
run_step() {
  local msg="$1"; shift
  local log="${LOG_DIR}/step-$(date +%s%N).log"
  LAST_LOG="$log"
  local start=$SECONDS frame=0 rc=0
  local dots=('.  ' '.. ' '...' ' ..' '  .' '   ')

  "$@" >"$log" 2>&1 &
  SPIN_PID=$!
  printf '\033[?25l'  # hide the cursor while animating

  local width last="" line
  width="$(term_width)"
  while kill -0 "$SPIN_PID" 2>/dev/null; do
    # Reading the log spawns processes (slow on Git Bash), so refresh it every 3rd frame only.
    if (( frame % 3 == 0 )); then
      last="$(tr '\r' '\n' <"$log" 2>/dev/null | sed '/^[[:space:]]*$/d' | tail -n 1 || true)"
    fi
    printf -v line '%s %s (%ds)  %s' "$msg" "${dots[frame % 6]}" $((SECONDS - start)) "$last"
    printf '\r\033[K%s' "${line:0:$((width - 1))}"
    frame=$((frame + 1))
    sleep 0.3
  done

  if wait "$SPIN_PID"; then rc=0; else rc=$?; fi
  SPIN_PID=""
  printf '\033[?25h'

  if [[ $rc -eq 0 ]]; then
    printf '\r\033[K[ OK ] %s (%ds)\n' "$msg" $((SECONDS - start))
  else
    printf '\r\033[K[FAIL] %s (%ds)\n\n' "$msg" $((SECONDS - start))
    tail -n 40 "$log" >&2
    printf '\nFull output: %s\n' "$log" >&2
    exit "$rc"
  fi
}

active_account() {
  gcloud auth list --filter=status:ACTIVE --format='value(account)' 2>/dev/null | head -n 1
}

# --- 0. sanity -------------------------------------------------------------------------------

if [[ "$PROJECT_ID" == "<"* || "$INSTANCE" == *"<"* ]]; then
  echo "Set PROJECT_ID and INSTANCE at the top of deploy.sh (or export them) first." >&2
  exit 1
fi
if [[ "$REQUEST_CALLER_EMAILS" == *"<"* ]]; then
  echo "Set REQUEST_CALLER_EMAILS at the top of deploy.sh (Command Center's service account)," >&2
  echo "or set it to \"\" to keep POST /requests/images switched off." >&2
  exit 1
fi
if ! command -v gcloud >/dev/null 2>&1; then
  echo "gcloud is not installed or not on PATH." >&2
  exit 1
fi
if [[ ! -f Dockerfile || ! -d app ]]; then
  echo "Run this from the scanx_notification_service folder (no Dockerfile/app here)." >&2
  exit 1
fi

# --- 1. gcloud login -------------------------------------------------------------------------

echo "== 1/4 gcloud login"
ACCOUNT="$(active_account)"
# --quiet: fail instead of waiting on a hidden password prompt if the login has expired.
if [[ -z "$ACCOUNT" ]] || ! gcloud auth print-access-token --quiet >/dev/null 2>&1; then
  echo "Not logged in to gcloud, or the login has expired. Opening the login page..."
  gcloud auth login
  ACCOUNT="$(active_account)"
fi

while true; do
  read -r -p "Deploy as ${ACCOUNT} to project ${PROJECT_ID}? [Y]es / [n]o / [s]witch account: " answer
  case "${answer:-y}" in
    [Yy]*) break ;;
    [Nn]*) echo "Stopped. Nothing was deployed."; exit 0 ;;
    [Ss]*) gcloud auth login; ACCOUNT="$(active_account)" ;;
    *) echo "Please answer y, n or s." ;;
  esac
done
echo "[ OK ] Logged in as ${ACCOUNT}"

# --- 2. project --------------------------------------------------------------------------------

echo "== 2/4 Project"
run_step "Checking access to ${PROJECT_ID}" \
  gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)'
ACTUAL_NUMBER="$(tr -d '\r' <"$LAST_LOG" | grep -E '^[0-9]+$' | tail -n 1 || true)"  # ignore gcloud warnings
if [[ "$ACTUAL_NUMBER" != "$PROJECT_NUMBER" ]]; then
  echo "Project ${PROJECT_ID} has number ${ACTUAL_NUMBER}, but deploy.sh expects ${PROJECT_NUMBER}." >&2
  echo "Fix PROJECT_NUMBER (it is part of SERVICE_URL)." >&2
  exit 1
fi

# --- 3. build + deploy -------------------------------------------------------------------------

echo "== 3/4 Build and deploy (usually 2-5 minutes)"
# --quiet answers yes to gcloud's own prompts (e.g. creating the Artifact Registry repository
# on the very first deploy), which would otherwise be hidden behind the spinner.
run_step "Building and deploying ${SERVICE}" \
  gcloud run deploy "$SERVICE" \
    --quiet \
    --project "$PROJECT_ID" \
    --region "$REGION" \
    --source . \
    --service-account "$SA" \
    --allow-unauthenticated \
    --add-cloudsql-instances "$INSTANCE" \
    --min-instances 0 \
    --max-instances 3 \
    --memory 512Mi \
    --cpu 1 \
    --timeout 300 \
    --set-secrets "DB_URL=DB_URL:latest,ACUITY_USER_ID=ACUITY_USER_ID:latest,ACUITY_API_KEY=ACUITY_API_KEY:latest,GCHAT_WEBHOOK_IMAGE_INVOICE_SENT=GCHAT_WEBHOOK_IMAGE_INVOICE_SENT:latest,IMAGES_ADDON_ID=IMAGES_ADDON_ID:latest" \
    --set-env-vars "^|^SERVICE_URL=${SERVICE_URL}|SCHEDULER_SA_EMAIL=${SCHED_SA}|REQUEST_CALLER_EMAILS=${REQUEST_CALLER_EMAILS}|REMINDER_HOURS=48|GCP_PROJECT_ID=${PROJECT_ID}"

# --- 4. check ----------------------------------------------------------------------------------

echo "== 4/4 Check"
run_step "Calling ${SERVICE_URL}/healthz" curl -fsS --retry 3 --retry-delay 3 "${SERVICE_URL}/healthz"

echo
echo "Service URLs:"
gcloud run services describe "$SERVICE" --project "$PROJECT_ID" --region "$REGION" \
  --format='value(metadata.annotations."run.googleapis.com/urls")' | tr -d '[]" ' | tr ',' '\n' | sed 's/^/  /'
echo
echo "Done. Logs: gcloud run services logs read ${SERVICE} --project ${PROJECT_ID} --region ${REGION} --limit 50"
