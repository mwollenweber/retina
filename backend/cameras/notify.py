"""
Reviewer alerts for public camera reports.

A report is stored as a pending row and nothing else happens, so a reviewer
only finds it by opening the admin. When ``REPORT_TOPIC_ARN`` is set, each
accepted report also publishes one message to that SNS topic. The publish
runs on a background thread, so the submitter never waits on SNS, and at most
``REPORT_ALERT_MAX_PER_HOUR`` alerts go out in any hour.

The message is built only from values a submitter cannot turn into text of
their own choosing: the camera type (a fixed choice), the facial recognition
flag, the photo count, the time received and the camera id. Host business,
addresses, notes and the reporter's contact stay in the database. The report
endpoint takes no authentication, so any free-form field in the alert would
let a stranger put a message or a link into a reviewer's inbox.
"""

import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, timedelta
from functools import lru_cache
from typing import Any

import boto3
from botocore.config import Config
from django.conf import settings
from django.urls import reverse
from django.utils import timezone

from .models import Camera, CameraSource

log = logging.getLogger(__name__)

SUBJECT = "Retina: new camera report to review"

# Two attempts at these timeouts keep one unreachable-SNS publish to about ten
# seconds, so the single background worker cannot fall far behind.
_CLIENT_CONFIG = Config(
    connect_timeout=2,
    read_timeout=3,
    retries={"total_max_attempts": 2, "mode": "standard"},
)


@lru_cache(maxsize=4)
def _client(region: str | None) -> Any:
    return boto3.client("sns", region_name=region, config=_CLIENT_CONFIG)


# One worker: alerts leave in the order reports arrived, and an SNS outage
# ties up this thread instead of the request threads.
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="report-alert")


def _submit(fn: Callable[..., Any], *args: Any) -> None:
    """Run ``fn(*args)`` off the request thread. Tests replace this to run inline."""
    _executor.submit(fn, *args)


def _region_of(topic_arn: str) -> str | None:
    # arn:partition:sns:region:account:name. Taking the region from the ARN
    # means the web process needs no AWS_REGION of its own to publish.
    parts = topic_arn.split(":")
    return parts[3] if len(parts) > 3 and parts[3] else None


def _reports_in_last_hour() -> int:
    since = timezone.now() - timedelta(hours=1)
    return Camera.objects.filter(source=CameraSource.FIELD_REPORT, reported_at__gte=since).count()


def build_message(camera: Camera, *, last_before_pause: bool = False) -> str:
    """Render the alert body for a pending report.

    Args:
        camera: The pending camera a public report created.
        last_before_pause: True when this alert reaches the hourly limit, so
            the body says that later reports will not send one.

    Returns:
        Plain text holding the camera type, the facial recognition flag, the
        photo count, the time received in UTC and the camera id. When
        ``SITE_URL`` is set it ends with links to the camera's admin page and
        to the pending queue. It never contains text the submitter typed.
    """
    lines = [
        "A camera report is waiting for review.",
        "",
        f"Type: {camera.get_camera_type_display()}",
        f"Facial recognition claimed: {'yes' if camera.facial_recognition else 'no'}",
        f"Photos: {camera.photos.count()}",
        f"Received (UTC): {camera.reported_at.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}",
        f"Report id: {camera.id}",
    ]
    site = (settings.RETINA.get("SITE_URL") or "").rstrip("/")
    if site:
        change = reverse("admin:cameras_camera_change", args=[camera.pk])
        queue = reverse("admin:cameras_camera_changelist")
        lines += [
            "",
            f"Review: {site}{change}",
            f"Queue: {site}{queue}?status__exact=pending",
        ]
    if last_before_pause:
        lines += [
            "",
            "Hourly alert limit reached. Further reports will not send an alert",
            "until fewer arrive in an hour. Check the queue for the rest.",
        ]
    return "\n".join(lines)


def _publish(topic_arn: str, message: str, camera_id: Any) -> bool:
    """Send one alert to SNS. Runs on the background worker and never raises.

    Args:
        topic_arn: The topic to publish to.
        message: The alert body from ``build_message``.
        camera_id: The camera the alert is about, for the failure log line.

    Returns:
        True if SNS accepted the message. False if the publish failed, which
        is logged at ERROR with the camera id.
    """
    try:
        _client(_region_of(topic_arn)).publish(TopicArn=topic_arn, Subject=SUBJECT, Message=message)
    except Exception:  # best effort: nothing may escape the worker
        log.exception("report alert failed camera=%s", camera_id)
        return False
    return True


def report_received(camera: Camera) -> bool:
    """Queue an alert that a public report is waiting for review.

    Never raises. The report is already saved when this runs, and a failed
    alert must not turn an accepted submission into an error for the person
    who sent it. The message is built here, on the request thread, and SNS is
    called on a background thread, so the submitter does not wait on it.

    At most ``REPORT_ALERT_MAX_PER_HOUR`` alerts go out per hour (0 means no
    limit). The alert that reaches the limit says so; reports after it are
    stored as usual and logged at WARNING, but send nothing until fewer than
    the limit have arrived in the past hour.

    Args:
        camera: The pending camera a public report just created.

    Returns:
        True if an alert was queued. False if ``REPORT_TOPIC_ARN`` is unset,
        the hourly limit suppressed the alert, or building it failed.
    """
    topic_arn = settings.RETINA.get("REPORT_TOPIC_ARN")
    if not topic_arn:
        return False
    try:
        limit = int(settings.RETINA.get("REPORT_ALERT_MAX_PER_HOUR") or 0)
        recent = _reports_in_last_hour() if limit > 0 else 0
        if limit > 0 and recent > limit:
            log.warning(
                "report alert suppressed camera=%s reports_last_hour=%d limit=%d",
                camera.id,
                recent,
                limit,
            )
            return False
        message = build_message(camera, last_before_pause=limit > 0 and recent == limit)
        _submit(_publish, topic_arn, message, camera.id)
    except Exception:  # best effort: the report is already saved
        log.exception("report alert failed camera=%s", camera.id)
        return False
    return True
