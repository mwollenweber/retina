"""ReportAlerts: the SNS topic Django publishes to when a public report arrives.

Reports land as pending rows that nobody is told about. Django publishes one
message per accepted report to this topic (backend/cameras/notify.py); the
people named in the `reportAlertEmails` context key get it by email.

The addresses identify a deployment, so they belong in deploy.local.json and
not in git. With none set the topic still exists and Django still publishes;
subscribe by hand with `aws sns subscribe` (see the README).
"""
from aws_cdk import CfnOutput, Stack
from aws_cdk import aws_iam as iam
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subscriptions
from constructs import Construct


class ReportAlerts(Construct):
    """An SNS topic for new-report alerts, with optional email subscribers."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        emails: str | list[str] | None = None,
    ) -> None:
        """Create the topic and subscribe each address.

        Args:
            scope: The stack that owns the topic.
            construct_id: Construct id within that stack.
            emails: Addresses to subscribe, as a comma-separated string or
                a list, or None for no subscribers. Each one receives a confirmation email from SNS
                and gets no alerts until its link is clicked.
        """
        super().__init__(scope, construct_id)

        self.topic = sns.Topic(
            self,
            "Topic",
            # Shown as the sender name on the emails.
            display_name="Retina reports",
            enforce_ssl=True,
        )
        # deploy.local.json is JSON, so accept an array as well as "a,b".
        if isinstance(emails, str):
            emails = emails.split(",")
        self.emails: list[str] = [e.strip() for e in (emails or []) if e.strip()]
        for address in self.emails:
            self.topic.add_subscription(subscriptions.EmailSubscription(address))

        CfnOutput(Stack.of(self), "ReportTopicArn", value=self.topic.topic_arn)

    def grant_publish(self, grantee: iam.IGrantable) -> iam.Grant:
        """Let a principal publish alerts to the topic.

        Args:
            grantee: The role Django runs as.

        Returns:
            The grant that was added to the principal's policy.
        """
        return self.topic.grant_publish(grantee)
