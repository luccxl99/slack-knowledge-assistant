import os
import json
import base64
import functions_framework
import requests as rq
from google.cloud import secretmanager

from identity_client import get_user_email
from search_client import DocSearch
import time
from concurrent.futures import ThreadPoolExecutor

from gemini_client import generate_grounded_answer, plan_query, extract_linked_titles, pick_from_catalog
from slack_format import build_blocks, to_slack_mrkdwn
from bigquery_logger import log_interaction

PROJECT_ID = os.environ["PROJECT_ID"]

_processed_ts = set()

# Memória curta por usuário, em memória da instância (perde-se em restart/escala)
_HISTORY_TTL_SECONDS = 15 * 60
_HISTORY_MAX_TURNS = 4
_history = {}


def _get_history(user_id):
    turns = [t for t in _history.get(user_id, []) if time.time() - t[0] < _HISTORY_TTL_SECONDS]
    _history[user_id] = turns
    return [(q, a) for _, q, a in turns]


def _add_history(user_id, question, answer):
    turns = _history.setdefault(user_id, [])
    turns.append((time.time(), question, answer))
    del turns[:-_HISTORY_MAX_TURNS]


def get_secret(secret_id):
    client = secretmanager.SecretManagerServiceClient()
    name = f"projects/{PROJECT_ID}/secrets/{secret_id}/versions/latest"
    return client.access_secret_version(name=name).payload.data.decode("utf-8")


SLACK_BOT_TOKEN = get_secret("slack-bot-token")


def gather_context(question, plan, user_email):
    search = DocSearch(user_email)

    # Escolha por nome e pasta (acha documentos de nome curto) roda junto com as buscas por texto
    with ThreadPoolExecutor(max_workers=1) as pool:
        catalog_future = pool.submit(lambda: pick_from_catalog(question, search.catalog()))

        cited = search.find_titles(plan["document_titles"])
        index_pages, drive_docs = search.search(plan["search_queries"])

        # O Index não expõe os links das páginas, só os nomes dos documentos citados nos trechos
        linked_titles = extract_linked_titles(question, index_pages)
        print(f"Documentos linkados no Index: {linked_titles}")
        linked = search.find_titles(linked_titles, per_title=2)[:4]

        picked = catalog_future.result()
    print(f"Catálogo escolheu: {[(d['path'], d['title']) for d in picked]}")

    # Documentos da pasta vêm antes; as páginas do Index (só trechos) complementam
    return search.assemble([
        ("cited", cited),
        ("index_link", linked),
        ("catalog", picked),
        ("drive", drive_docs),
        ("index", index_pages),
    ])


@functions_framework.http
def handle_question(request):
    envelope = request.get_json()
    pubsub_message = envelope["message"]
    data = json.loads(base64.b64decode(pubsub_message["data"]).decode("utf-8"))

    question = data["text"]
    channel = data["channel"]
    slack_user_id = data["user"]
    ts = data.get("ts", "")

    if ts in _processed_ts:
        print(f"Duplicate ts={ts}, skipping")
        return "", 204
    _processed_ts.add(ts)
    if len(_processed_ts) > 500:
        _processed_ts.clear()

    user_email = get_user_email(slack_user_id, SLACK_BOT_TOKEN)
    history = _get_history(slack_user_id)
    plan = plan_query(question, history)
    full_question = plan["question"]
    print(f"Plano: pergunta='{full_question}' buscas={plan['search_queries']} títulos={plan['document_titles']}")
    pages = gather_context(full_question, plan, user_email)
    answer, sources = generate_grounded_answer(
        full_question, pages, pre_ranked=True, history=history
    )
    _add_history(slack_user_id, full_question, answer)

    blocks = build_blocks(answer, sources)
    dm_channel = open_dm(slack_user_id)
    print(f"Posting DM to user={slack_user_id} channel={dm_channel} answer_len={len(answer)}")
    post_response(dm_channel, blocks, to_slack_mrkdwn(answer))
    try:
        log_interaction(question, user_email, sources, answer)
    except Exception:
        pass

    return "", 204


def open_dm(user_id):
    resp = rq.post(
        "https://slack.com/api/conversations.open",
        headers={"Authorization": f"Bearer {SLACK_BOT_TOKEN}"},
        json={"users": user_id},
    ).json()
    if not resp.get("ok"):
        print(f"Failed to open DM: {resp}")
    return resp.get("channel", {}).get("id")


def post_response(channel, blocks, fallback_text):
    resp = rq.post(
        "https://slack.com/api/chat.postMessage",
        headers={"Authorization": f"Bearer {SLACK_BOT_TOKEN}"},
        # "text" aparece nas notificações e em clientes que não renderizam blocks
        # Sem unfurl: links do Drive/Sites exigem login e a prévia vira a tela de sign-in do Google
        json={
            "channel": channel,
            "blocks": blocks,
            "text": fallback_text[:300],
            "unfurl_links": False,
            "unfurl_media": False,
        },
    )
    data = resp.json()
    if not data.get("ok"):
        print(f"Slack post error: {data}")
