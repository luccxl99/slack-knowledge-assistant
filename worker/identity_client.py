import os
import requests

SLACK_BOT_TOKEN_ENV = "SLACK_BOT_TOKEN"
ALLOWED_DOMAIN = os.environ.get("WORKSPACE_DOMAIN", "example.com")


def get_user_email(slack_user_id, slack_bot_token):
    """Resolve um user_id do Slack para o e-mail do Google Workspace correspondente."""
    response = requests.get(
        "https://slack.com/api/users.info",
        headers={"Authorization": f"Bearer {slack_bot_token}"},
        params={"user": slack_user_id},
        timeout=5,
    )
    data = response.json()
    if not data.get("ok"):
        raise RuntimeError(f"Falha ao buscar usuário no Slack: {data.get('error')}")

    email = data["user"]["profile"].get("email", "")
    if not email.endswith(f"@{ALLOWED_DOMAIN}"):
        raise PermissionError(f"Usuário fora do domínio permitido: {email}")

    return email
