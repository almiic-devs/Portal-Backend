import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection, transaction
from django.db.models import Q, Count
from django.utils import timezone
from .models import Notification, NotificationPreference, NotificationDelivery, PushSubscription, NotificationCategory

logger = logging.getLogger(__name__)


def _send_one_push(notification, subscription, delivery=None):
    if delivery is None:
        delivery, _ = NotificationDelivery.objects.get_or_create(notification=notification, subscription=subscription)
    if delivery.status == NotificationDelivery.Status.SENT:
        return
    if not subscription.is_active:
        delivery.status = NotificationDelivery.Status.FAILED
        delivery.attempt_count = max(delivery.attempt_count, 5)
        delivery.last_error = 'Push subscription is inactive.'
        delivery.save(update_fields=['status', 'attempt_count', 'last_error', 'updated_at'])
        return
    if NotificationPreference.objects.filter(
        user=notification.recipient, category=notification.category, push_enabled=False,
    ).exists():
        delivery.status = NotificationDelivery.Status.FAILED
        delivery.attempt_count = 5
        delivery.last_error = 'Web push disabled by the user notification preference.'
        delivery.save(update_fields=['status', 'attempt_count', 'last_error', 'updated_at'])
        return
    delivery.attempt_count += 1
    try:
        from pywebpush import webpush, WebPushException
        private_key = getattr(settings, 'WEB_PUSH_VAPID_PRIVATE_KEY', '')
        subject = getattr(settings, 'WEB_PUSH_VAPID_SUBJECT', '')
        if not private_key or not subject:
            raise RuntimeError('Web push VAPID keys are not configured.')
        webpush(
            subscription_info={
                'endpoint': subscription.endpoint,
                'keys': {'p256dh': subscription.p256dh, 'auth': subscription.auth},
            },
            data=json.dumps({
                'title': notification.title,
                'body': notification.message,
                'url': notification.target_url or '/',
                'notification_id': str(notification.pk),
            }),
            vapid_private_key=private_key,
            vapid_claims={'sub': subject},
            timeout=8,
        )
        delivery.status = NotificationDelivery.Status.SENT
        delivery.sent_at = timezone.now()
        delivery.last_error = ''
        subscription.last_success_at = timezone.now()
        subscription.last_error = ''
        subscription.save(update_fields=['last_success_at', 'last_error', 'updated_at'])
    except Exception as exc:  # push failure must never roll back an in-app notice or academic workflow
        delivery.status = NotificationDelivery.Status.FAILED
        delivery.last_error = str(exc)[:500]
        subscription.last_error = str(exc)[:500]
        if getattr(exc, 'response', None) is not None and getattr(exc.response, 'status_code', None) in (404, 410):
            subscription.is_active = False
            subscription.save(update_fields=['is_active', 'last_error', 'updated_at'])
        else:
            subscription.save(update_fields=['last_error', 'updated_at'])
        logger.warning('Web push delivery failed for notification %s: %s', notification.pk, exc)
    delivery.save()


def notify_users(user_ids, *, event_type, category, title, message, target_url='', payload=None, idempotency_prefix='', send_in_app=True, send_push=True, broadcast=None):
    """Persist in-app notifications first; push is best-effort and never blocks the academic transaction."""
    ids = list({str(value) for value in user_ids if value})
    if not ids:
        return 0
    preferences = {str(item.user_id): item for item in NotificationPreference.objects.filter(user_id__in=ids, category=category)}
    rows = []
    for user_id in ids:
        preference = preferences.get(user_id)
        in_app_enabled = bool(send_in_app and (preference.in_app_enabled if preference else True))
        push_enabled = bool(send_push and (preference.push_enabled if preference else True))
        if not in_app_enabled and not push_enabled:
            continue
        key = f'{idempotency_prefix}:{user_id}' if idempotency_prefix else ''
        rows.append(Notification(
            recipient_id=user_id,
            broadcast=broadcast,
            event_type=event_type,
            category=category,
            title=title,
            message=message,
            target_url=target_url,
            payload=payload or {},
            idempotency_key=key,
            show_in_app=in_app_enabled,
        ))
    created = []
    with transaction.atomic():
        if broadcast is not None:
            # Broadcasts have a new campaign row and a unique recipient
            # idempotency key. Bulk insert avoids one SELECT + INSERT round-trip
            # per account on the remote production database.
            Notification.objects.bulk_create(rows, ignore_conflicts=True, batch_size=500)
            created = list(
                Notification.objects.filter(broadcast=broadcast)
                .only('id', 'recipient_id', 'broadcast_id')
            )
        else:
            # Preserve the existing idempotent behaviour for system-generated
            # notifications, which may be retried independently of campaigns.
            for row in rows:
                if row.idempotency_key:
                    obj, was_created = Notification.objects.get_or_create(
                        recipient_id=row.recipient_id,
                        idempotency_key=row.idempotency_key,
                        defaults={
                            'event_type': row.event_type, 'category': row.category, 'title': row.title,
                            'message': row.message, 'target_url': row.target_url, 'payload': row.payload, 'show_in_app': row.show_in_app, 'broadcast': row.broadcast,
                        },
                    )
                    if was_created:
                        created.append(obj)
                else:
                    created.append(Notification.objects.create(
                        recipient_id=row.recipient_id, broadcast=row.broadcast, event_type=row.event_type, category=row.category,
                        title=row.title, message=row.message, target_url=row.target_url, payload=row.payload, show_in_app=row.show_in_app,
                    ))
    # Durable push outbox: queue one delivery per active device. Administrator
    # campaigns drain this outbox immediately in resumable API batches; system
    # event notifications may still be handled by the optional dispatcher.
    # Batch subscription lookup avoids one query per recipient.
    notification_by_user = {str(item.recipient_id): item for item in created}
    push_enabled_user_ids = [
        user_id for user_id in notification_by_user
        if send_push and (preferences.get(user_id).push_enabled if preferences.get(user_id) else True)
    ]
    if push_enabled_user_ids:
        delivery_rows = []
        subscriptions = PushSubscription.objects.filter(
            user_id__in=push_enabled_user_ids,
            is_active=True,
        ).iterator()
        for subscription in subscriptions:
            notification = notification_by_user.get(str(subscription.user_id))
            if notification is not None:
                delivery_rows.append(NotificationDelivery(notification=notification, subscription=subscription))
        if delivery_rows:
            NotificationDelivery.objects.bulk_create(delivery_rows, ignore_conflicts=True)
    return len(created)


def get_student_and_guardian_user_ids(enrollments):
    from apps.students.models import StudentGuardian
    student_ids = [item.student_id for item in enrollments]
    user_ids = list(
        enrollment.student.user_id
        for enrollment in enrollments
        if getattr(enrollment.student, 'user_id', None)
    )
    guardian_ids = StudentGuardian.objects.filter(
        student_id__in=student_ids,
        receives_notifications=True,
        guardian__is_active=True,
    ).values_list('guardian_id', flat=True)
    return list(set(user_ids).union(str(value) for value in guardian_ids))


PUSH_BROADCAST_BATCH_SIZE = 10
PUSH_BROADCAST_MAX_WORKERS = 5
PUSH_PROCESSING_STALE_AFTER = timedelta(minutes=2)


def get_broadcast_push_summary(broadcast):
    """Return durable per-device delivery totals for an administrator campaign."""
    stats = NotificationDelivery.objects.filter(notification__broadcast=broadcast).aggregate(
        total=Count('id'),
        sent=Count('id', filter=Q(status=NotificationDelivery.Status.SENT)),
        pending=Count('id', filter=Q(status__in=[
            NotificationDelivery.Status.PENDING, NotificationDelivery.Status.PROCESSING,
        ])),
        failed=Count('id', filter=Q(status=NotificationDelivery.Status.FAILED)),
    )
    total = stats['total'] or 0
    sent = stats['sent'] or 0
    pending = stats['pending'] or 0
    failed = stats['failed'] or 0
    if not broadcast.channels.get('web_push'):
        push_status = 'NOT_REQUESTED'
    elif total == 0:
        push_status = 'NO_SUBSCRIPTIONS'
    elif pending:
        push_status = 'IN_PROGRESS'
    elif failed:
        push_status = 'PARTIAL'
    else:
        push_status = 'COMPLETED'
    progress = round(((sent + failed) / total) * 100) if total else 0
    in_app_count = Notification.objects.filter(
        idempotency_key__startswith=prefix, show_in_app=True,
    ).count()
    return {
        'in_app_notification_count': in_app_count,
        'push_delivery_count': total,
        'push_sent_count': sent,
        'push_pending_count': pending,
        'push_failed_count': failed,
        'push_status': push_status,
        'push_progress_percent': progress,
        'has_more': pending > 0,
    }


def process_broadcast_push_batch(broadcast, batch_size=PUSH_BROADCAST_BATCH_SIZE):
    """Immediately attempt one resumable batch of a campaign's pending device pushes.

    This is deliberately request-driven: no scheduler or worker is required. A caller
    can invoke it repeatedly until has_more is false. Rows left PROCESSING by a crashed
    request become eligible again after PUSH_PROCESSING_STALE_AFTER.
    """
    limit = max(1, min(int(batch_size or PUSH_BROADCAST_BATCH_SIZE), 50))
    stale_before = timezone.now() - PUSH_PROCESSING_STALE_AFTER
    eligible = (
        Q(status=NotificationDelivery.Status.PENDING)
        | Q(status=NotificationDelivery.Status.PROCESSING, updated_at__lt=stale_before)
    )
    query = NotificationDelivery.objects.filter(
        notification__broadcast=broadcast,
    ).filter(eligible).select_related('notification', 'subscription').order_by('created_at')

    with transaction.atomic():
        if connection.features.has_select_for_update:
            query = query.select_for_update(
                skip_locked=connection.features.has_select_for_update_skip_locked
            )
        rows = list(query[:limit])
        for row in rows:
            row.status = NotificationDelivery.Status.PROCESSING
            row.save(update_fields=['status', 'updated_at'])

    def deliver_row(row):
        # Each worker owns its own Django DB connection while making the network
        # request and persisting that device's delivery result.
        close_old_connections()
        try:
            _send_one_push(row.notification, row.subscription, delivery=row)
            row.refresh_from_db(fields=['status'])
            return row.status
        finally:
            close_old_connections()

    statuses = []
    if rows and connection.vendor == 'sqlite':
        # SQLite is commonly used for local development and Django TestCase; keep
        # writes on the main connection to avoid cross-thread database locks.
        for row in rows:
            _send_one_push(row.notification, row.subscription, delivery=row)
            row.refresh_from_db(fields=['status'])
            statuses.append(row.status)
    elif rows:
        with ThreadPoolExecutor(max_workers=min(PUSH_BROADCAST_MAX_WORKERS, len(rows))) as executor:
            statuses = list(executor.map(deliver_row, rows))
    sent_this_batch = sum(status == NotificationDelivery.Status.SENT for status in statuses)
    failed_this_batch = sum(status == NotificationDelivery.Status.FAILED for status in statuses)

    summary = get_broadcast_push_summary(broadcast)
    summary.update({
        'processed_this_batch': len(rows),
        'sent_this_batch': sent_this_batch,
        'failed_this_batch': failed_this_batch,
        'batch_size': limit,
    })
    return summary


def retry_broadcast_failed_pushes(broadcast):
    """Re-queue failed deliveries for an explicit administrator retry.

    User preference opt-outs are not retried because doing so would ignore consent.
    """
    return NotificationDelivery.objects.filter(
        notification__broadcast=broadcast,
        status=NotificationDelivery.Status.FAILED,
        subscription__is_active=True,
    ).exclude(last_error='Web push disabled by the user notification preference.').update(
        status=NotificationDelivery.Status.PENDING,
        attempt_count=0,
        last_error='',
        sent_at=None,
        updated_at=timezone.now(),
    )


def queue_portal_announcement_notifications(banner, user_ids, *, send_in_app=False, send_push=False):
    """Queue idempotent inbox and browser-push notifications for a portal announcement.

    This uses bulk inserts so a large school-wide audience does not incur one
    SELECT/INSERT round-trip per recipient. Delivery preferences are respected.
    """
    ids = list({str(value) for value in user_ids if value})
    if not ids or not (send_in_app or send_push):
        return {'notification_count': 0, 'push_delivery_count': 0}

    preferences = {
        str(row.user_id): row
        for row in NotificationPreference.objects.filter(
            user_id__in=ids, category=NotificationCategory.GENERAL,
        )
    }
    rows = []
    push_user_ids = set()
    prefix = f'PORTAL-ANNOUNCEMENT:{banner.pk}'
    User = get_user_model()
    users = list(User.objects.filter(pk__in=ids).prefetch_related('roles'))
    target_urls = {}
    for user in users:
        roles = {role.name for role in user.roles.all()}
        base = '/admin/notifications' if (roles & {'ADMIN', 'SUPER_ADMIN'} or user.is_superuser) else '/student/notifications' if 'STUDENT' in roles else '/parent/notifications' if 'PARENT' in roles else '/staff/notifications' if 'STAFF' in roles else '/notifications'
        target_urls[str(user.pk)] = f'{base}?announcement_id={banner.pk}'
    for user_id in ids:
        preference = preferences.get(user_id)
        in_app_enabled = bool(send_in_app and (preference.in_app_enabled if preference else True))
        push_enabled = bool(send_push and (preference.push_enabled if preference else True))
        if not in_app_enabled and not push_enabled:
            continue
        rows.append(Notification(
            recipient_id=user_id,
            event_type='PORTAL_ANNOUNCEMENT',
            category=NotificationCategory.GENERAL,
            title=banner.title,
            message=banner.message[:600],
            target_url=target_urls.get(user_id, f'/notifications?announcement_id={banner.pk}'),
            payload={
                'source_type': 'PORTAL_ANNOUNCEMENT',
                'portal_announcement_id': str(banner.pk),
                'action_url': banner.target_url or '',
            },
            idempotency_key=f'{prefix}:{user_id}',
            show_in_app=in_app_enabled,
        ))
        if push_enabled:
            push_user_ids.add(user_id)

    if not rows:
        return {'notification_count': 0, 'push_delivery_count': 0}

    with transaction.atomic():
        Notification.objects.bulk_create(rows, ignore_conflicts=True, batch_size=500)
        notifications = list(Notification.objects.filter(
            idempotency_key__startswith=f'{prefix}:', recipient_id__in=ids,
        ).only('id', 'recipient_id'))
        notification_by_user = {str(row.recipient_id): row for row in notifications}
        delivery_rows = []
        if send_push and push_user_ids:
            for subscription in PushSubscription.objects.filter(
                user_id__in=push_user_ids, is_active=True,
            ).only('id', 'user_id'):
                notice = notification_by_user.get(str(subscription.user_id))
                if notice:
                    delivery_rows.append(NotificationDelivery(notification=notice, subscription=subscription))
            if delivery_rows:
                NotificationDelivery.objects.bulk_create(delivery_rows, ignore_conflicts=True, batch_size=500)

    return {
        'notification_count': len(notifications),
        'push_delivery_count': len(delivery_rows) if send_push else 0,
    }


def get_portal_announcement_push_summary(banner):
    prefix = f'PORTAL-ANNOUNCEMENT:{banner.pk}:'
    channels = banner.notification_channels or {}
    if channels.get('web_push'):
        deliveries = NotificationDelivery.objects.filter(notification__idempotency_key__startswith=prefix)
        stats = deliveries.aggregate(
            total=Count('id'),
            sent=Count('id', filter=Q(status=NotificationDelivery.Status.SENT)),
            pending=Count('id', filter=Q(status__in=[NotificationDelivery.Status.PENDING, NotificationDelivery.Status.PROCESSING])),
            failed=Count('id', filter=Q(status=NotificationDelivery.Status.FAILED)),
        )
        total = stats['total'] or 0
        sent = stats['sent'] or 0
        pending = stats['pending'] or 0
        failed = stats['failed'] or 0
        if total == 0:
            state = 'NO_SUBSCRIPTIONS'
        elif pending:
            state = 'IN_PROGRESS'
        elif failed:
            state = 'PARTIAL'
        else:
            state = 'COMPLETED'
    else:
        total = sent = pending = failed = 0
        state = 'NOT_REQUESTED'
    in_app_count = Notification.objects.filter(
        idempotency_key__startswith=prefix, show_in_app=True,
    ).count() if channels.get('in_app') else 0
    return {
        'in_app_notification_count': in_app_count,
        'push_delivery_count': total,
        'push_sent_count': sent,
        'push_pending_count': pending,
        'push_failed_count': failed,
        'push_status': state,
        'push_progress_percent': round(((sent + failed) / total) * 100) if total else 0,
        'push_has_more': pending > 0,
    }


def process_portal_announcement_push_batch(banner, batch_size=PUSH_BROADCAST_BATCH_SIZE):
    """Send one resumable batch of browser-push deliveries for an announcement."""
    limit = max(1, min(int(batch_size or PUSH_BROADCAST_BATCH_SIZE), 50))
    stale_before = timezone.now() - PUSH_PROCESSING_STALE_AFTER
    prefix = f'PORTAL-ANNOUNCEMENT:{banner.pk}:'
    eligible = Q(status=NotificationDelivery.Status.PENDING) | Q(
        status=NotificationDelivery.Status.PROCESSING, updated_at__lt=stale_before,
    )
    query = NotificationDelivery.objects.filter(
        notification__idempotency_key__startswith=prefix,
    ).filter(eligible).select_related('notification', 'subscription').order_by('created_at')
    with transaction.atomic():
        if connection.features.has_select_for_update:
            query = query.select_for_update(skip_locked=connection.features.has_select_for_update_skip_locked)
        rows = list(query[:limit])
        for row in rows:
            row.status = NotificationDelivery.Status.PROCESSING
            row.save(update_fields=['status', 'updated_at'])

    def deliver(row):
        close_old_connections()
        try:
            _send_one_push(row.notification, row.subscription, delivery=row)
            row.refresh_from_db(fields=['status'])
            return row.status
        finally:
            close_old_connections()

    statuses = []
    if rows and connection.vendor == 'sqlite':
        for row in rows:
            _send_one_push(row.notification, row.subscription, delivery=row)
            row.refresh_from_db(fields=['status'])
            statuses.append(row.status)
    elif rows:
        with ThreadPoolExecutor(max_workers=min(PUSH_BROADCAST_MAX_WORKERS, len(rows))) as executor:
            statuses = list(executor.map(deliver, rows))
    summary = get_portal_announcement_push_summary(banner)
    summary.update({
        'processed_this_batch': len(rows),
        'sent_this_batch': sum(item == NotificationDelivery.Status.SENT for item in statuses),
        'failed_this_batch': sum(item == NotificationDelivery.Status.FAILED for item in statuses),
        'batch_size': limit,
    })
    return summary


def retry_portal_announcement_failed_pushes(banner):
    prefix = f'PORTAL-ANNOUNCEMENT:{banner.pk}:'
    return NotificationDelivery.objects.filter(
        notification__idempotency_key__startswith=prefix,
        status=NotificationDelivery.Status.FAILED,
        subscription__is_active=True,
    ).exclude(last_error='Web push disabled by the user notification preference.').update(
        status=NotificationDelivery.Status.PENDING, attempt_count=0, last_error='', sent_at=None,
        updated_at=timezone.now(),
    )
