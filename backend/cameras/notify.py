"""
Reviewer alerts for public camera reports.

A report is stored as a pending row and nothing else happens, so a reviewer
only finds it by opening the admin. When ``REPORT_TOPIC_ARN`` is set, each
accepted report also publishes one message to that SNS topic.

The message is built only from values a submitter cannot turn into text of
their own choosing: the camera type (a fixed choice), the facial recognition
flag, the photo count, the time received and the camera id. Host business,
addresses, notes and the reporter's contact stay in the database. The report
endpoint takes no authentication, so any free-form field in the alert would
let a stranger put a message or a link into a reviewer's inbox.
"""

import logging
from datetime import UTC
from functools import lru_cache
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.urls import reverse

from .models import Camera

log = logging.getLogger(__name__)

SUBJECT = "Retina: new camera report to review"

# The submitter waits on this call. Two attempts at these timeouts cap the
# added latency at about ten seconds when SNS cannot be reached.
_CLIENT_CONFIG = Config(
    connect_timeout=2,
    read_timeout=3,
    retries={"total_max_attempts": 2, "mode": "standard"},
)


@lru_cache(maxsize=4)
def _client(region: str | None) -> Any:
    return boto3.client("sns", region_name=region, config=_CLIENT_CONFIG)


def _region_of(topic_arn: str) -> str | None:
    # arn:partition:sns:region:account:name. Taking the region from the ARN
    # means the web process needs no AWS_REGION of its own to publish.
    parts = topic_arn.split(":")
    return parts[3] if len(parts) > 3 and parts[3] else None


def build_message(camera: Camera) -> str:
    """Render the alert body for a pending report.

    Args:
        camera: The pending camera a public report created.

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
    return "\n".join(lines)


def report_received(camera: Camera) -> bool:
    """Publish an alert that a public report is waiting for review.

    Never raises. The report is already saved when this runs, and a failed
    alert must not turn an accepted submission into an error for the person
    who sent it. Failures are logged at ERROR with the camera id.

    Args:
        camera: The pending camera a public report just created.

    Returns:
        True if SNS accepted the message. False if ``REPORT_TOPIC_ARN`` is
        unset or the publish failed.
    """
    topic_arn = settings.RETINA.get("REPORT_TOPIC_ARN")
    if not topic_arn:
        return False
    try:
        _client(_region_of(topic_arn)).publish(
            TopicArn=topic_arn,
            Subject=SUBJECT,
            Message=build_message(camera),
        )
    except (BotoCoreError, ClientError):
        log.exception("report alert failed camera=%s", camera.id)
        return False
    return True
