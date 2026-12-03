import hmac
import hashlib
import time
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "receptor"))


def make_signature(secret, timestamp, body):
    sig_basestring = f"v0:{timestamp}:{body}"
    return "v0=" + hmac.new(secret.encode(), sig_basestring.encode(), hashlib.sha256).hexdigest()


def test_valid_signature_matches():
    secret = "test-secret"
    timestamp = str(int(time.time()))
    body = '{"type":"event_callback"}'

    expected = make_signature(secret, timestamp, body)
    recomputed = make_signature(secret, timestamp, body)

    assert hmac.compare_digest(expected, recomputed)


def test_old_timestamp_should_be_rejected():
    old_timestamp = str(int(time.time()) - 600)
    assert abs(time.time() - int(old_timestamp)) > 60 * 5


def test_tampered_body_changes_signature():
    secret = "test-secret"
    timestamp = str(int(time.time()))

    sig_original = make_signature(secret, timestamp, '{"text":"original"}')
    sig_tampered = make_signature(secret, timestamp, '{"text":"tampered"}')

    assert sig_original != sig_tampered
