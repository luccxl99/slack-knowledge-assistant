#!/bin/bash
# Deploy do receptor e do worker no Cloud Run.
#
# Uso:
#   PROJECT_ID=<projeto-gcp> WORKSPACE_DOMAIN=<dominio> \
#   SITES_ENGINE_ID=<engine-do-sites> DRIVE_FOLDER_ID=<id-da-pasta> \
#   ./infra/deploy.sh
#
# As variáveis do worker usam --update-env-vars, então o que já estiver configurado
# no serviço e não for informado aqui é preservado.
set -e

: "${PROJECT_ID:?Defina PROJECT_ID}"
: "${WORKSPACE_DOMAIN:?Defina WORKSPACE_DOMAIN}"
REGION="${REGION:-us-central1}"

WORKER_ENV="PROJECT_ID=$PROJECT_ID,WORKSPACE_DOMAIN=$WORKSPACE_DOMAIN"
[ -n "$SITES_ENGINE_ID" ] && WORKER_ENV="$WORKER_ENV,SITES_ENGINE_ID=$SITES_ENGINE_ID"
[ -n "$DRIVE_FOLDER_ID" ] && WORKER_ENV="$WORKER_ENV,DRIVE_FOLDER_ID=$DRIVE_FOLDER_ID"

# Deploy do Receptor
gcloud run deploy slack-receptor \
  --source=./receptor \
  --region=$REGION \
  --project=$PROJECT_ID \
  --no-allow-unauthenticated \
  --update-env-vars="PROJECT_ID=$PROJECT_ID"

# Deploy do Worker
gcloud run deploy slack-worker \
  --source=./worker \
  --region=$REGION \
  --project=$PROJECT_ID \
  --allow-unauthenticated \
  --memory=1Gi \
  --update-env-vars="$WORKER_ENV"

# Permitir que o Slack invoque o Receptor (requer endpoint público para Events API)
gcloud run services add-iam-policy-binding slack-receptor \
  --region=$REGION \
  --member="allUsers" \
  --role="roles/run.invoker" \
  --project=$PROJECT_ID

# Permitir que o Pub/Sub Service Agent invoque o Worker
PROJECT_NUMBER=$(gcloud projects describe $PROJECT_ID --format='value(projectNumber)')
gcloud run services add-iam-policy-binding slack-worker \
  --region=$REGION \
  --member="serviceAccount:service-${PROJECT_NUMBER}@gcp-sa-pubsub.iam.gserviceaccount.com" \
  --role="roles/run.invoker" \
  --project=$PROJECT_ID
