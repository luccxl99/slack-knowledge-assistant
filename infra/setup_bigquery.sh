#!/bin/bash
# Cria o dataset e a tabela de log das interações.
# Uso: PROJECT_ID=<projeto-gcp> ./infra/setup_bigquery.sh
set -e

: "${PROJECT_ID:?Defina PROJECT_ID}"
DATASET="${BQ_DATASET:-slack_assistant}"
TABLE="${BQ_TABLE:-interactions}"

bq --project_id=$PROJECT_ID mk --dataset $DATASET || true

bq --project_id=$PROJECT_ID mk --table \
  "${DATASET}.${TABLE}" \
  timestamp:TIMESTAMP,question:STRING,user_email:STRING,sources:STRING,answer:STRING
