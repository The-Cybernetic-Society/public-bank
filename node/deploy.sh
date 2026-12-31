#!/bin/sh
# Deploy the node to Cloud Run BY HAND. The normal way is a merge to main (Cloud Build, node/cloudbuild.yaml); this is the
# fallback when that is broken. Run from anywhere: `sh node/deploy.sh`. Needs `gcloud auth login` first.
set -e
HERE=$(cd "$(dirname "$0")" && pwd)
PROJECT=cybernetic-society
REGION=asia-southeast1
CONN=$(gcloud sql instances describe publicbank --project "$PROJECT" --format='value(connectionName)')
# the twin's model path turns on when an ANTHROPIC_API_KEY secret exists:
#   printf '%s' "$KEY" | gcloud secrets create ANTHROPIC_API_KEY --data-file=- --project cybernetic-society
EXTRA=""
# WhatsApp through Twilio and voice-note transcription turn on the same way, each setting a secret of the same name.
for s in ANTHROPIC_API_KEY PB_WA_TOKEN PB_WA_APP_SECRET PB_WA_PROVIDER PB_WA_NUMBER PB_WA_TEMPLATE PB_WA_QUESTION_TEMPLATE PB_WA_TREASURERS PB_TW_ACCOUNT_SID PB_TW_API_KEY_SID PB_TW_API_KEY_SECRET PB_TW_WEBHOOK_SECRET PB_TW_AUTH_TOKEN PB_TW_FROM PB_TW_CONTENT PB_STT_URL PB_STT_KEY PB_STT_MODEL PB_STT_MODE PB_STT_LANGUAGE PB_TALK PB_TALK_MODEL PB_TALK_READ_MODEL PB_TALK_GOAL PB_WA_AUDITORS PB_AI_BUDGET_USD PB_AI_PRICES PB_ASK_PER_DAY; do
  if gcloud secrets describe "$s" --project "$PROJECT" >/dev/null 2>&1; then EXTRA="$EXTRA,$s=$s:latest"; fi
done
gcloud run deploy publicbank --project "$PROJECT" --source "$HERE" --region="$REGION" --allow-unauthenticated \
  --add-cloudsql-instances="$CONN" --min-instances=1 --max-instances=3 --memory=512Mi \
  --set-env-vars="^|^PB_BASE_URL=https://goa.cyberneticsociety.com|PB_OLD_HOSTS=goa.cyberneticsutra.com,bank.cyberneticsutra.com|PB_BOT_USERNAME=cybernetic_society_bot|EDGEOS_API_BASE=https://api.edgeos.world" \
  --set-secrets="DATABASE_URL=DATABASE_URL:latest,PB_SECRET=PB_SECRET:latest,PB_APP_TOKEN=PB_APP_TOKEN:latest,TELEGRAM_BOT_TOKEN=TELEGRAM_BOT_TOKEN:latest$EXTRA" \
  --quiet
