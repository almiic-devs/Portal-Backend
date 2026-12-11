from django.conf import settings
from django.db import models
from django.db.models import Q
from apps.core.models import TimeStampedUUIDModel


class NotificationCategory(models.TextChoices):
    RESULTS = 'RESULTS', 'Results and report cards'
    EXAMINATIONS = 'EXAMINATIONS', 'Examinations'
    ACADEMIC = 'ACADEMIC', 'Academic sessions'
    GENERAL = 'GENERAL', 'General announcements'


class NotificationBroadcast(TimeStampedUUIDModel):
    """Admin-created notification campaign metadata and delivery summary."""
    class AudienceMode(models.TextChoices):
        GROUPS = 'GROUPS', 'General audience groups'
        STUDENT_SELECTION = 'STUDENT_SELECTION', 'Selected students and linked parents'

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_notification_broadcasts',
    )
    title = models.CharField(max_length=160)
    message = models.CharField(max_length=600)
    category = models.CharField(max_length=20, choices=NotificationCategory.choices, default=NotificationCategory.GENERAL)
    target_url = models.CharField(max_length=500, blank=True)
    audience_roles = models.JSONField(default=list, blank=True)
    audience_mode = models.CharField(max_length=24, choices=AudienceMode.choices, default=AudienceMode.GROUPS)
    target_scope = models.JSONField(default=dict, blank=True)
    target_student_ids = models.JSONField(default=list, blank=True)
    selected_student_count = models.PositiveIntegerField(default=0)
    linked_parent_count = models.PositiveIntegerField(default=0)
    channels = models.JSONField(default=dict, blank=True)
    targeted_count = models.PositiveIntegerField(default=0)
    recipient_count = models.PositiveIntegerField(default=0)
    # Snapshot of the active session used to resolve student recipients.
    target_session_id = models.CharField(max_length=36, blank=True, default='')
    target_session_name = models.CharField(max_length=20, blank=True, default='')

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.title} ({self.created_at:%Y-%m-%d})'


class Notification(TimeStampedUUIDModel):
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='portal_notifications')
    broadcast = models.ForeignKey('NotificationBroadcast', on_delete=models.SET_NULL, null=True, blank=True, related_name='notifications')
    event_type = models.CharField(max_length=60, db_index=True)
    category = models.CharField(max_length=20, choices=NotificationCategory.choices, default=NotificationCategory.GENERAL, db_index=True)
    title = models.CharField(max_length=160)
    message = models.CharField(max_length=600)
    target_url = models.CharField(max_length=500, blank=True)
    payload = models.JSONField(default=dict, blank=True)
    idempotency_key = models.CharField(max_length=180, blank=True)
    show_in_app = models.BooleanField(default=True, db_index=True)
    read_at = models.DateTimeField(null=True, blank=True, db_index=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['recipient', 'read_at', '-created_at'], name='portal_notice_user_idx')]
        constraints = [models.UniqueConstraint(fields=['recipient', 'idempotency_key'], condition=~Q(idempotency_key=''), name='uniq_portal_notice_idem')]

    def __str__(self):
        return f'{self.title} → {self.recipient}'


class PushSubscription(TimeStampedUUIDModel):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='web_push_subscriptions')
    endpoint = models.URLField(max_length=2048, unique=True)
    p256dh = models.CharField(max_length=255)
    auth = models.CharField(max_length=255)
    user_agent = models.CharField(max_length=500, blank=True)
    is_active = models.BooleanField(default=True, db_index=True)
    last_success_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=500, blank=True)

    class Meta:
        ordering = ['-updated_at']
        indexes = [models.Index(fields=['user', 'is_active'], name='push_sub_user_active_idx')]

    def __str__(self):
        return f'Push subscription for {self.user_id}'


class NotificationPreference(TimeStampedUUIDModel):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='notification_preferences')
    category = models.CharField(max_length=20, choices=NotificationCategory.choices)
    in_app_enabled = models.BooleanField(default=True)
    push_enabled = models.BooleanField(default=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['user', 'category'], name='uniq_notice_pref_user_cat')]


class NotificationDelivery(TimeStampedUUIDModel):
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending'
        PROCESSING = 'PROCESSING', 'Processing'
        SENT = 'SENT', 'Sent'
        FAILED = 'FAILED', 'Failed'

    notification = models.ForeignKey(Notification, on_delete=models.CASCADE, related_name='push_deliveries')
    subscription = models.ForeignKey(PushSubscription, on_delete=models.CASCADE, related_name='deliveries')
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING, db_index=True)
    attempt_count = models.PositiveSmallIntegerField(default=0)
    last_error = models.CharField(max_length=500, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['notification', 'subscription'], name='uniq_notice_push_delivery')]
