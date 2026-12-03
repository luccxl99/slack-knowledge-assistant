"""
Script de autenticação OAuth — execute UMA VEZ localmente.

Abre o browser para você autorizar o acesso ao Drive/Vertex AI Search,
depois salva o refresh token no Secret Manager automaticamente.

Pré-requisito:
    pip install google-auth-oauthlib google-cloud-secret-manager

Uso:
    PROJECT_ID=<projeto-gcp> [WORKER_SERVICE_ACCOUNT=<sa-do-worker>] \\
        python get_token.py <caminho-para-client_secrets.json>
"""
import json
import os
import sys

from google_auth_oauthlib.flow import InstalledAppFlow
from google.cloud import secretmanager

SCOPES = [
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/drive.readonly",
]
PROJECT_ID = os.environ.get("PROJECT_ID", "")
SECRET_NAME = os.environ.get("OAUTH_TOKEN_SECRET", "vertex-search-oauth-token")
# Service account usada pelo serviço do worker no Cloud Run
CLOUD_RUN_SA = os.environ.get("WORKER_SERVICE_ACCOUNT", "<service-account-do-worker>")


def main():
    if len(sys.argv) < 2:
        print("Uso: python get_token.py <caminho-para-client_secrets.json>")
        print("Exemplo: python get_token.py ~/Downloads/client_secrets.json")
        sys.exit(1)

    if not PROJECT_ID:
        print("Defina a variável de ambiente PROJECT_ID com o projeto GCP.")
        sys.exit(1)

    client_secrets_path = sys.argv[1]

    print("Abrindo browser para autenticação...")
    flow = InstalledAppFlow.from_client_secrets_file(client_secrets_path, SCOPES)
    creds = flow.run_local_server(port=0, prompt="consent", access_type="offline")

    token_data = {
        "refresh_token": creds.refresh_token,
        "token_uri": creds.token_uri,
        "client_id": creds.client_id,
        "client_secret": creds.client_secret,
        "scopes": list(creds.scopes),
    }

    print(f"\nRefresh token obtido: {creds.refresh_token[:30]}...")

    sm = secretmanager.SecretManagerServiceClient()
    parent = f"projects/{PROJECT_ID}"
    secret_path = f"{parent}/secrets/{SECRET_NAME}"

    try:
        sm.create_secret(
            request={
                "parent": parent,
                "secret_id": SECRET_NAME,
                "secret": {"replication": {"automatic": {}}},
            }
        )
        print(f"Secret '{SECRET_NAME}' criado no Secret Manager.")
    except Exception:
        print(f"Secret '{SECRET_NAME}' já existe — adicionando nova versão.")

    sm.add_secret_version(
        request={
            "parent": secret_path,
            "payload": {"data": json.dumps(token_data).encode("utf-8")},
        }
    )
    print(f"Token salvo em: projects/{PROJECT_ID}/secrets/{SECRET_NAME}")

    print("\nAgora rode este comando para dar acesso ao Cloud Run:")
    print(f"""
gcloud secrets add-iam-policy-binding {SECRET_NAME} \\
  --member="serviceAccount:{CLOUD_RUN_SA}" \\
  --role="roles/secretmanager.secretAccessor" \\
  --project={PROJECT_ID}
""")
    print("Depois faça o deploy do worker com a variável OAUTH_TOKEN_SECRET=vertex-search-oauth-token")


if __name__ == "__main__":
    main()
