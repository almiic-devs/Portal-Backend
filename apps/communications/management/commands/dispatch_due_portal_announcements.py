from django.core.management.base import BaseCommand
from django.utils import timezone
from django.db.models import Q
from apps.communications.models import PortalAnnouncementBanner
from apps.communications.views import PortalAnnouncementBannerViewSet
from apps.communications.services import process_portal_announcement_push_batch


class Command(BaseCommand):
    help = 'Queue and deliver selected in-app/browser-push channels for due Portal Announcements.'

    def add_arguments(self, parser):
        parser.add_argument('--max-batches-per-announcement', type=int, default=1000)

    def handle(self, *args, **options):
        now = timezone.now()
        banners = PortalAnnouncementBanner.objects.filter(
            status='PUBLISHED', starts_at__lte=now,
        ).filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
        viewset = PortalAnnouncementBannerViewSet()
        max_batches = max(1, options['max_batches_per_announcement'])
        queued = delivered = failed = 0
        for banner in banners.distinct().order_by('starts_at'):
            result = viewset._dispatch_banner_notifications(banner)
            queued += result.get('notification_count', 0)
            if (banner.notification_channels or {}).get('web_push'):
                for _ in range(max_batches):
                    summary = process_portal_announcement_push_batch(banner, batch_size=10)
                    delivered += summary.get('sent_this_batch', 0)
                    failed += summary.get('failed_this_batch', 0)
                    if not summary.get('push_has_more') or not summary.get('processed_this_batch'):
                        break
        self.stdout.write(self.style.SUCCESS(
            f'Due Portal Announcements processed. Notifications queued: {queued}; '
            f'push deliveries accepted: {delivered}; failed attempts: {failed}.'
        ))
