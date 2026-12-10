from datetime import timedelta
from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone
from apps.communications.models import NotificationDelivery
from apps.communications.services import _send_one_push


class Command(BaseCommand):
    help = 'Deliver queued system-event web push notifications. Admin broadcasts are sent immediately from the Communication Centre.'

    def add_arguments(self, parser):
        parser.add_argument('--limit', type=int, default=200)

    def handle(self, *args, **options):
        if not getattr(settings, 'WEB_PUSH_VAPID_PUBLIC_KEY', '') or not getattr(settings, 'WEB_PUSH_VAPID_PRIVATE_KEY', ''):
            self.stdout.write(self.style.WARNING('Web Push VAPID keys are not configured; no push deliveries were attempted.'))
            return
        limit = max(1, min(options['limit'], 1000))
        stale_before = timezone.now() - timedelta(minutes=10)
        eligible = (
            Q(status=NotificationDelivery.Status.PENDING)
            | Q(status=NotificationDelivery.Status.FAILED, attempt_count__lt=5)
            | Q(status=NotificationDelivery.Status.PROCESSING, updated_at__lt=stale_before, attempt_count__lt=5)
        )
        query = NotificationDelivery.objects.select_related(
            'notification__recipient', 'subscription'
        ).filter(eligible, subscription__is_active=True, notification__broadcast__isnull=True).order_by('created_at')
        if connection.features.has_select_for_update:
            query = query.select_for_update(
                skip_locked=connection.features.has_select_for_update_skip_locked
            )
        with transaction.atomic():
            rows = list(query[:limit])
            for row in rows:
                row.status = NotificationDelivery.Status.PROCESSING
                row.save(update_fields=['status', 'updated_at'])

        delivered = 0
        failed = 0
        for row in rows:
            _send_one_push(row.notification, row.subscription, delivery=row)
            row.refresh_from_db(fields=['status'])
            if row.status == NotificationDelivery.Status.SENT:
                delivered += 1
            else:
                failed += 1
        self.stdout.write(self.style.SUCCESS(f'Push outbox processed: {delivered} sent, {failed} failed/pending.'))
