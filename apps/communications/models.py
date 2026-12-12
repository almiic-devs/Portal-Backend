from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone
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


class PortalAnnouncementBanner(TimeStampedUUIDModel):
    """Targeted, dismissible in-portal announcement shown to eligible accounts."""
    class BannerType(models.TextChoices):
        INFO = 'INFO', 'Information'
        IMPORTANT = 'IMPORTANT', 'Important'
        URGENT = 'URGENT', 'Urgent'
        CELEBRATION = 'CELEBRATION', 'Celebration'

    class AudienceMode(models.TextChoices):
        GROUPS = 'GROUPS', 'Account groups'
        STUDENT_SELECTION = 'STUDENT_SELECTION', 'Selected students and linked parents'

    class TemplateStyle(models.TextChoices):
        ILLUSTRATED = 'ILLUSTRATED', 'Illustrated'
        PHOTO = 'PHOTO', 'Photo feature'
        CLASSIC = 'CLASSIC', 'Classic notice'
        MINIMAL = 'MINIMAL', 'Minimal'

    class DismissalPolicy(models.TextChoices):
        DISMISS_ONCE = 'DISMISS_ONCE', 'Dismiss permanently for this user'
        REMIND_LATER = 'REMIND_LATER', 'Remind again after 24 hours'
        ACKNOWLEDGEMENT = 'ACKNOWLEDGEMENT', 'Require acknowledgement'

    class Status(models.TextChoices):
        DRAFT = 'DRAFT', 'Draft'
        PUBLISHED = 'PUBLISHED', 'Published'
        ARCHIVED = 'ARCHIVED', 'Archived'

    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='created_portal_banners')
    title = models.CharField(max_length=160)
    message = models.TextField(max_length=3000)
    subtitle = models.CharField(max_length=240, blank=True)
    template_style = models.CharField(max_length=16, choices=TemplateStyle.choices, default=TemplateStyle.ILLUSTRATED)
    background_color = models.CharField(max_length=7, default='#123C68')
    foreground_color = models.CharField(max_length=7, default='#FFFFFF')
    cover_image = models.ImageField(upload_to='communications/portal-announcements/covers/', blank=True, null=True)
    attachment = models.FileField(upload_to='communications/portal-announcements/attachments/', blank=True, null=True)
    banner_type = models.CharField(max_length=16, choices=BannerType.choices, default=BannerType.INFO)
    audience_mode = models.CharField(max_length=24, choices=AudienceMode.choices, default=AudienceMode.GROUPS)
    audience_roles = models.JSONField(default=list, blank=True)
    target_student_ids = models.JSONField(default=list, blank=True)
    target_session_id = models.CharField(max_length=36, blank=True, default='')
    target_session_name = models.CharField(max_length=20, blank=True, default='')
    include_linked_parents = models.BooleanField(default=True)
    target_url = models.CharField(max_length=500, blank=True)
    action_label = models.CharField(max_length=40, blank=True)
    dismissal_policy = models.CharField(max_length=20, choices=DismissalPolicy.choices, default=DismissalPolicy.DISMISS_ONCE)
    remind_after_hours = models.PositiveSmallIntegerField(default=24)
    # Optional secondary delivery channels; portal display remains the primary channel.
    notification_channels = models.JSONField(default=dict, blank=True)
    notification_dispatched_at = models.DateTimeField(null=True, blank=True)
    starts_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PUBLISHED, db_index=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['status', 'starts_at', 'expires_at'], name='portal_banner_live_idx')]


class PortalAnnouncementResponse(TimeStampedUUIDModel):
    """Per-account dismissal, snooze and acknowledgement state for a banner."""
    banner = models.ForeignKey(PortalAnnouncementBanner, on_delete=models.CASCADE, related_name='responses')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='portal_banner_responses')
    viewed_at = models.DateTimeField(null=True, blank=True, db_index=True)
    dismissed_at = models.DateTimeField(null=True, blank=True)
    snoozed_until = models.DateTimeField(null=True, blank=True)
    acknowledged_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['banner', 'user'], name='uniq_portal_banner_user')]
