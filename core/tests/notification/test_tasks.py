import pytest
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType

from notification.models import Notification, NotificationVerb
from notification.tasks import send_notifications_for_user_upcoming_events
from test.factories import UserFactory


@pytest.mark.django_db
def test_task_fails_when_a_user_email_fails_but_still_processes_others():
    failing_user = UserFactory.create(email="failing@uni.lu")
    succeeding_user = UserFactory.create(email="succeeding@uni.lu")

    for user in (failing_user, succeeding_user):
        Notification.objects.create(
            recipient=user,
            verb=NotificationVerb.expire,
            dispatch_by_email=True,
            content_type=ContentType.objects.get_for_model(user),
            object_id=user.id,
        )

    def fail_for_failing_user(sender, recipient, *args, **kwargs):
        if recipient == failing_user.email:
            raise RuntimeError("SMTP is down")

    with patch("notification.tasks.send_the_email", side_effect=fail_for_failing_user):
        with pytest.raises(RuntimeError, match="Failed to send"):
            send_notifications_for_user_upcoming_events()

    succeeding_notification = Notification.objects.get(recipient=succeeding_user)
    assert succeeding_notification.processing_date is not None

    failing_notification = Notification.objects.get(recipient=failing_user)
    assert failing_notification.processing_date is None
