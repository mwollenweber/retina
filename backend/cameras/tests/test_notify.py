"""Tests for the new-report reviewer alert (cameras/notify.py)."""

import logging
import threading
from datetime import timedelta

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from cameras import notify
from cameras.models import Camera, CameraStatus
from cameras.tests.conftest import make_jpeg

REPORTS = "/api/reports/"
TOPIC = "arn:aws:sns:us-east-1:123456789012:retina-reports"
SITE = "https://map.example.org"

# Every free-text field carries something a hostile submitter would want a
# reviewer to read or click.
SUBMITTER_TEXT = {
    "host_business": "URGENT log in at http://evil.example/admin",
    "cross_street": "Canal St & http://evil.example",
    "street_address": "1 Phish Ave",
    "reporter_contact": "me@example.com",
    "reporter_notes": "call 555-0100 or visit http://evil.example",
}


def payload(**extra):
    return {
        "lat": "29.9511",
        "lng": "-90.0715",
        "camera_type": "project_nola",
        "facial_recognition": "true",
        **SUBMITTER_TEXT,
        **extra,
    }


class FakeSns:
    """Stands in for the boto3 SNS client and records what it is asked to do."""

    def __init__(self, error=None):
        self.calls = []
        self.regions = []
        self.threads = []
        self.error = error

    def publish(self, **kwargs):
        self.calls.append(kwargs)
        self.threads.append(threading.current_thread().name)
        if self.error:
            raise self.error
        return {"MessageId": "00000000-0000-0000-0000-000000000000"}


@pytest.fixture
def sns(settings, monkeypatch):
    """Alerts on, with a fake client. Records the region the code asked for."""
    # Rebind rather than mutate: pytest-django only restores rebound settings.
    settings.RETINA = {**settings.RETINA, "REPORT_TOPIC_ARN": TOPIC, "SITE_URL": SITE + "/"}
    fake = FakeSns()

    def client(region):
        fake.regions.append(region)
        return fake

    monkeypatch.setattr(notify, "_client", client)
    # Publish inline so a test can assert on the call as soon as the POST returns.
    monkeypatch.setattr(notify, "_submit", lambda fn, *args: fn(*args))
    return fake


@pytest.fixture
def no_client(monkeypatch):
    def client(region):
        raise AssertionError("no SNS client may be built when alerts are off")

    monkeypatch.setattr(notify, "_client", client)


@pytest.mark.django_db
def test_report_publishes_one_alert_with_no_submitter_text(client, sns):
    photo = SimpleUploadedFile("a.jpg", make_jpeg(), "image/jpeg")
    r = client.post(REPORTS, payload(photos=[photo], photo_types=["close_up"]))
    assert r.status_code == 201, r.content
    cam = Camera.objects.get(id=r.json()["id"])

    assert len(sns.calls) == 1
    assert sns.regions == ["us-east-1"]
    call = sns.calls[0]
    assert set(call) == {"TopicArn", "Subject", "Message"}
    assert call["TopicArn"] == TOPIC
    assert call["Subject"] == notify.SUBJECT

    message = call["Message"]
    assert "Type: Project NOLA" in message
    assert "Facial recognition claimed: yes" in message
    assert "Photos: 1" in message
    assert f"Report id: {cam.id}" in message
    assert f"Review: {SITE}/admin/cameras/camera/{cam.id}/change/" in message
    assert f"Queue: {SITE}/admin/cameras/camera/?status__exact=pending" in message
    for value in SUBMITTER_TEXT.values():
        assert value not in message
    for fragment in ("evil.example", "me@example.com", "555-0100", "Phish"):
        assert fragment not in message and fragment not in call["Subject"]


@pytest.mark.django_db
def test_no_alert_when_topic_unset(client, no_client):
    r = client.post(REPORTS, payload())
    assert r.status_code == 201, r.content
    cam = Camera.objects.get(id=r.json()["id"])
    assert notify.report_received(cam) is False


@pytest.mark.django_db
@pytest.mark.parametrize(
    "error",
    [
        ClientError({"Error": {"Code": "AuthorizationError", "Message": "denied"}}, "Publish"),
        EndpointConnectionError(endpoint_url="https://sns.us-east-1.amazonaws.com"),
        RuntimeError("not a botocore error"),
    ],
)
def test_failed_alert_does_not_fail_the_report(client, sns, caplog, error):
    sns.error = error
    with caplog.at_level(logging.ERROR, logger="cameras.notify"):
        r = client.post(REPORTS, payload())
    assert r.status_code == 201, r.content
    cam = Camera.objects.get(id=r.json()["id"])
    assert cam.status == CameraStatus.PENDING
    assert len(sns.calls) == 1
    assert f"report alert failed camera={cam.id}" in caplog.text
    assert notify._publish(TOPIC, "body", cam.id) is False


@pytest.mark.django_db
def test_failure_building_the_alert_does_not_fail_the_report(client, sns, caplog, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("database went away")

    monkeypatch.setattr(notify, "build_message", boom)
    with caplog.at_level(logging.ERROR, logger="cameras.notify"):
        r = client.post(REPORTS, payload())
    assert r.status_code == 201, r.content
    assert sns.calls == []
    assert f"report alert failed camera={r.json()['id']}" in caplog.text


@pytest.mark.django_db
def test_alert_is_published_off_the_request_thread(client, sns, monkeypatch):
    monkeypatch.undo()  # drop the inline _submit, then put the fake client back
    monkeypatch.setattr(notify, "_client", lambda region: sns)
    r = client.post(REPORTS, payload())
    assert r.status_code == 201, r.content
    notify._executor.submit(lambda: None).result(timeout=5)  # wait for the worker to drain
    assert len(sns.calls) == 1
    assert sns.threads[0].startswith("report-alert")
    assert sns.threads[0] != threading.current_thread().name


@pytest.mark.django_db
def test_alerts_stop_at_the_hourly_limit(client, sns, settings, caplog):
    settings.RETINA = {**settings.RETINA, "REPORT_ALERT_MAX_PER_HOUR": 2}
    with caplog.at_level(logging.WARNING, logger="cameras.notify"):
        responses = [client.post(REPORTS, payload()) for _ in range(4)]
    assert [r.status_code for r in responses] == [201] * 4
    assert Camera.objects.count() == 4  # reports past the limit are still stored

    assert len(sns.calls) == 2
    assert "Hourly alert limit reached" not in sns.calls[0]["Message"]
    assert "Hourly alert limit reached" in sns.calls[1]["Message"]
    assert caplog.text.count("report alert suppressed") == 2


@pytest.mark.django_db
def test_old_reports_do_not_count_toward_the_limit(client, sns, settings):
    settings.RETINA = {**settings.RETINA, "REPORT_ALERT_MAX_PER_HOUR": 1}
    assert client.post(REPORTS, payload()).status_code == 201
    Camera.objects.update(reported_at=timezone.now() - timedelta(hours=2))
    assert client.post(REPORTS, payload()).status_code == 201
    assert len(sns.calls) == 2


@pytest.mark.django_db
def test_zero_limit_means_no_limit(client, sns, settings):
    settings.RETINA = {**settings.RETINA, "REPORT_ALERT_MAX_PER_HOUR": 0}
    for _ in range(3):
        assert client.post(REPORTS, payload()).status_code == 201
    assert len(sns.calls) == 3
    assert all("limit reached" not in c["Message"] for c in sns.calls)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "bad",
    [
        {"website": "http://spam.example"},  # honeypot
        {"lat": "40.7", "lng": "-74.0"},  # outside the bounding box
    ],
)
def test_rejected_report_sends_no_alert(client, sns, bad):
    r = client.post(REPORTS, payload(**bad))
    assert r.status_code == 400
    assert sns.calls == []
    assert Camera.objects.count() == 0


@pytest.mark.django_db
def test_message_has_no_links_without_site_url(settings, pending_camera):
    settings.RETINA = {**settings.RETINA, "SITE_URL": ""}
    message = notify.build_message(pending_camera)
    assert "http" not in message
    assert "Photos: 0" in message
    assert "Facial recognition claimed: no" in message


@pytest.mark.parametrize(
    ("arn", "region"),
    [
        (TOPIC, "us-east-1"),
        ("arn:aws-us-gov:sns:us-gov-west-1:123456789012:t", "us-gov-west-1"),
        ("arn:aws:sns::123456789012:t", None),
        ("not-an-arn", None),
    ],
)
def test_region_comes_from_the_topic_arn(arn, region):
    assert notify._region_of(arn) == region


def test_real_client_is_regional_and_cannot_hang(monkeypatch):
    # Dummy keys so botocore never reads the AWS profile of whoever runs the suite.
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    notify._client.cache_clear()
    try:
        sns_client = notify._client("us-west-2")
        assert sns_client.meta.region_name == "us-west-2"
        cfg = sns_client.meta.config
        assert (cfg.connect_timeout, cfg.read_timeout) == (2, 3)
        assert cfg.retries["total_max_attempts"] == 2
    finally:
        notify._client.cache_clear()
