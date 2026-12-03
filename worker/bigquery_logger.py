import os
import datetime
from google.cloud import bigquery

PROJECT_ID = os.environ["PROJECT_ID"]
DATASET = os.environ.get("BQ_DATASET", "slack_assistant")
TABLE = os.environ.get("BQ_TABLE", "interactions")

client = bigquery.Client(project=PROJECT_ID)
table_ref = f"{PROJECT_ID}.{DATASET}.{TABLE}"


def log_interaction(question, user_email, sources, answer):
    row = {
        "timestamp": datetime.datetime.utcnow().isoformat(),
        "question": question,
        "user_email": user_email,
        "sources": [s["title"] for s in sources],
        "answer": answer,
    }
    errors = client.insert_rows_json(table_ref, [row])
    if errors:
        raise RuntimeError(f"Falha ao gravar log no BigQuery: {errors}")
