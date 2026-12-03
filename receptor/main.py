import os
import time
import hmac
import hashlib
import json
import functions_framework
from google.cloud import pubsub_v1, secretmanager

PROJECT_ID = os.environ["PROJECT_ID"]
TOPIC_ID = "slack-questions"


def get_secret(secret_id):
    client = secretmanager.SecretManagerServiceClient()
    name = f"projects/{PROJECT_ID}/secrets/{secret_id}/versions/latest"
    return client.access_secret_version(name=name).payload.data.decode("utf-8")


SLACK_SIGNING_SECRET = get_secret("slack-signing-secret")
publisher = pubsub_v1.PublisherClient()
topic_path = publisher.topic_path(PROJECT_ID, TOPIC_ID)

_published_ts = set()


def verify_slack_signature(request):
    timestamp = request.headers.get("X-Slack-Request-Timestamp", "")
    if not timestamp or abs(time.time() - int(timestamp)) > 60 * 5:
        return False

    sig_basestring = f"v0:{timestamp}:{request.get_data(as_text=True)}"
    my_signature = "v0=" + hmac.new(
        SLACK_SIGNING_SECRET.encode(), sig_basestring.encode(), hashlib.sha256
    ).hexdigest()

    slack_signature = request.headers.get("X-Slack-Signature", "")
    return hmac.compare_digest(my_signature, slack_signature)


@functions_framework.http
def receive_event(request):
    if not verify_slack_signature(request):
        return "Invalid signature", 403

    body = request.get_json(silent=True) or {}

    if body.get("type") == "url_verification":
        return json.dumps({"challenge": body.get("challenge")}), 200, {"Content-Type": "application/json"}

    event = body.get("event", {})
    is_dm = event.get("channel_type") == "im"
    is_mention = event.get("type") == "app_mention"

    if (is_dm and event.get("type") == "message" and not event.get("bot_id")) or is_mention:
        ts = event.get("ts", "")
        if ts and ts in _published_ts:
            return "", 200
        if ts:
            _published_ts.add(ts)
            if len(_published_ts) > 200:
                _published_ts.clear()
        message = {
            "text": event.get("text", ""),
            "channel": event.get("channel"),
            "user": event.get("user"),
            "ts": ts,
        }
        publisher.publish(topic_path, json.dumps(message).encode("utf-8"))

    return "", 200
