import logging

from django.conf import settings
from django.core.mail import send_mail
from django.utils import timezone

from .models import ContactEnquiry

logger = logging.getLogger(__name__)


def notify_office(enquiry_id):
    """Best-effort office alert; the database record remains the source of truth."""
    reference = str(enquiry_id)
    try:
        enquiry = ContactEnquiry.objects.get(pk=enquiry_id)
        reference = enquiry.reference
        if enquiry.notification_status != ContactEnquiry.NotificationStatus.PENDING:
            return
        recipient = getattr(settings, 'CONTACT_NOTIFICATION_EMAIL', '').strip()
        if not recipient:
            ContactEnquiry.objects.filter(pk=enquiry_id).update(
                notification_status=ContactEnquiry.NotificationStatus.NOT_CONFIGURED,
            )
            return

        try:
            delivered = send_mail(
                f'New AL-MIIC website enquiry: {enquiry.reference}',
                f'A new website enquiry has been saved.\n\n'
                f'Reference: {enquiry.reference}\n'
                f'Category: {enquiry.get_topic_display()}\n\n'
                'Open Public Website → Website enquiries in Django administration '
                'to securely read and respond to the message.',
                settings.DEFAULT_FROM_EMAIL,
                [recipient],
                fail_silently=False,
            )
        except Exception as exc:  # noqa: BLE001 - alert delivery must never undo receipt
            # Do not log the enquiry body, email, or SMTP error containing PII.
            logger.warning('Website enquiry email failed: %s (%s)', reference, type(exc).__name__)
            delivered = 0

        ContactEnquiry.objects.filter(pk=enquiry_id).update(
            notification_status=(
                ContactEnquiry.NotificationStatus.SENT if delivered
                else ContactEnquiry.NotificationStatus.FAILED
            ),
            notified_at=timezone.now() if delivered else None,
        )
    except Exception as exc:  # noqa: BLE001 - alert delivery must never undo receipt
        # An alert failure must not turn a persisted enquiry into a false failure.
        logger.warning('Website enquiry notification unavailable: %s (%s)', reference, type(exc).__name__)
