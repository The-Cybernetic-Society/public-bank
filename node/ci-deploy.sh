#!/bin/bash
# The deploy step of node/cloudbuild.yaml: roll the image just built out to Cloud Run. Settings arrive as environment
# variables from the build's substitutions (Cloud Build reads $NAME inside its own file as a substitution, so the shell
# lives here). Secrets are mounted by name; none is read here.
set -euo pipefail
CONN=$(gcloud sql instances describe publicbank --format='value(connectionName)')
EXTRA=""
# WhatsApp through Twilio and the voice-note transcription turn on the same way: each setting is a secret of the same name,
# mounted when it exists (the non-secret ones too, so that one mechanism carries them all).
for s in ANTHROPIC_API_KEY PB_WA_TOKEN PB_WA_APP_SECRET PB_WA_PROVIDER PB_WA_NUMBER PB_WA_TEMPLATE PB_WA_QUESTION_TEMPLATE PB_WA_TREASURERS PB_TW_ACCOUNT_SID PB_TW_API_KEY_SID PB_TW_API_KEY_SECRET PB_TW_WEBHOOK_SECRET PB_TW_AUTH_TOKEN PB_TW_FROM PB_TW_CONTENT PB_STT_URL PB_STT_KEY PB_STT_MODEL PB_STT_MODE PB_STT_LANGUAGE PB_TALK PB_TALK_MODEL PB_TALK_READ_MODEL PB_TALK_GOAL PB_WA_AUDITORS PB_AI_BUDGET_USD PB_AI_PRICES PB_ASK_PER_DAY; do
  if gcloud secrets describe "$s" >/dev/null 2>&1; then EXTRA="$EXTRA,$s=$s:latest"; fi
done
# "^|^" makes | the separator between settings (gcloud topic escaping), because PB_OLD_HOSTS is itself a comma-separated list
ENV="^|^PB_BASE_URL=$BASE_URL|PB_OLD_HOSTS=$OLD_HOSTS|PB_BOT_USERNAME=cybernetic_society_bot|EDGEOS_API_BASE=https://api.edgeos.world"
if [ -n "${EXTRA_ENV:-}" ]; then ENV="$ENV|${EXTRA_ENV//,/|}"; fi
gcloud run deploy "$SERVICE" --image "$IMAGE" --region="$REGION" --allow-unauthenticated \
  --add-cloudsql-instances="$CONN" --min-instances="$MIN_INSTANCES" --max-instances=3 --memory=512Mi \
  --set-env-vars="$ENV" \
  --set-secrets="DATABASE_URL=$DB_SECRET:latest,PB_SECRET=PB_SECRET:latest,PB_APP_TOKEN=PB_APP_TOKEN:latest,TELEGRAM_BOT_TOKEN=TELEGRAM_BOT_TOKEN:latest$EXTRA" --quiet
# the one-off job runs the code just deployed, so "No module named …" never follows a deploy again
if [ "$SERVICE" = "publicbank" ]; then
  gcloud run jobs update publicbank-seed --region="$REGION" --image "$IMAGE" --quiet || true
fi
gcloud run services describe "$SERVICE" --region="$REGION" --format='value(status.url)'
