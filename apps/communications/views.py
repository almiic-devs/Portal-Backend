from datetime import timedelta
import mimetypes
import uuid

from django.conf import settings
from django.utils import timezone
from django.db import transaction
from django.db.models import Count, Q, Case, When, Value, IntegerField
from django.shortcuts import get_object_or_404
from django.contrib.auth import get_user_model
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError, PermissionDenied
from .models import (
    Notification, NotificationDelivery, PushSubscription,
    NotificationPreference, NotificationCategory, NotificationBroadcast,
    PortalAnnouncementBanner, PortalAnnouncementResponse,
)
from .services import (
    notify_users, _send_one_push, process_broadcast_push_batch,
    retry_broadcast_failed_pushes, get_broadcast_push_summary,
    queue_portal_announcement_notifications, get_portal_announcement_push_summary,
    process_portal_announcement_push_batch, retry_portal_announcement_failed_pushes,
)
from .serializers import (
    NotificationSerializer, PushSubscriptionSerializer, PreferenceUpdateSerializer,
    NotificationBroadcastCreateSerializer, StudentNotificationSelectionSerializer,
    PortalAnnouncementCreateSerializer,
)
from apps.dashboard.permissions import IsAdminPortalUser
from apps.academics.models import AcademicSession, Class, ClassArm, SchoolSettings
from apps.students.models import Student, StudentGuardian, StudentEnrollment


class NotificationViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = NotificationSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return Notification.objects.filter(recipient=self.request.user, show_in_app=True).order_by('-created_at')

    @action(detail=False, methods=['get'], url_path='unread-count')
    def unread_count(self, request):
        return Response({'count': self.get_queryset().filter(read_at__isnull=True).count()})

    @action(detail=True, methods=['post'], url_path='mark-read')
    def mark_read(self, request, pk=None):
        notice = self.get_object()
        if notice.read_at is None:
            notice.read_at = timezone.now()
            notice.save(update_fields=['read_at', 'updated_at'])
        return Response(NotificationSerializer(notice).data)

    @action(detail=False, methods=['post'], url_path='mark-all-read')
    def mark_all_read(self, request):
        count = self.get_queryset().filter(read_at__isnull=True).update(read_at=timezone.now())
        return Response({'updated_count': count})


class PushSubscriptionViewSet(viewsets.ModelViewSet):
    serializer_class = PushSubscriptionSerializer
    permission_classes = [permissions.IsAuthenticated]
    http_method_names = ['get', 'post', 'delete', 'head', 'options']

    def get_queryset(self):
        return PushSubscription.objects.filter(user=self.request.user)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        existing = PushSubscription.objects.filter(endpoint=data['endpoint']).first()
        if existing and existing.user_id != request.user.id:
            raise PermissionDenied('This browser push endpoint is already registered to another account.')
        subscription, created = PushSubscription.objects.update_or_create(
            endpoint=data['endpoint'],
            defaults={
                'user': request.user,
                'p256dh': data['p256dh'],
                'auth': data['auth'],
                'user_agent': data.get('user_agent', ''),
                'is_active': True,
                'last_error': '',
            },
        )
        return Response(self.get_serializer(subscription).data, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)

    @action(detail=False, methods=['post'], url_path='unsubscribe')
    def unsubscribe(self, request):
        endpoint = request.data.get('endpoint')
        if not endpoint:
            raise ValidationError({'endpoint': 'Push endpoint is required.'})
        updated = self.get_queryset().filter(endpoint=endpoint).update(is_active=False, updated_at=timezone.now())
        return Response({'updated_count': updated})

    @action(detail=False, methods=['post'], url_path='test')
    def test(self, request):
        # Send a real push test to one active subscription owned by this user.
        endpoint = request.data.get('endpoint')
        if not endpoint:
            raise ValidationError({'endpoint': 'The current browser push endpoint is required.'})

        subscription = self.get_queryset().filter(endpoint=endpoint, is_active=True).first()
        if subscription is None:
            raise ValidationError({'endpoint': 'This browser is not registered for push notifications. Enable notifications on this device first.'})

        public_key = getattr(settings, 'WEB_PUSH_VAPID_PUBLIC_KEY', '')
        private_key = getattr(settings, 'WEB_PUSH_VAPID_PRIVATE_KEY', '')
        vapid_subject = getattr(settings, 'WEB_PUSH_VAPID_SUBJECT', '')
        if not public_key or not private_key or not vapid_subject:
            return Response(
                {'detail': 'Web push is not fully configured. Check the VAPID public key, private key and subject on the backend.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        preference = NotificationPreference.objects.filter(
            user=request.user,
            category=NotificationCategory.GENERAL,
        ).first()
        if preference and not preference.push_enabled:
            raise ValidationError({'detail': 'Web push is turned off for General announcements. Enable it and save your preferences before testing.'})

        idempotency_prefix = f'PUSH-TEST-{uuid.uuid4().hex}'
        notify_users(
            [request.user.pk],
            event_type='TEST_PUSH',
            category=NotificationCategory.GENERAL,
            title='Al-MIIC test notification',
            message='Success! Your browser can receive Al-MIIC push notifications on this device.',
            target_url='/settings',
            idempotency_prefix=idempotency_prefix,
        )
        notification = Notification.objects.filter(
            recipient=request.user,
            idempotency_key=f'{idempotency_prefix}:{request.user.pk}',
        ).first()
        if notification is None:
            raise ValidationError({'detail': 'The test notification could not be created. Check your notification preferences and try again.'})

        delivery = NotificationDelivery.objects.filter(
            notification=notification,
            subscription=subscription,
        ).first()
        if delivery is None:
            raise ValidationError({'detail': 'No push delivery was queued for this browser. Check your General web-push preference.'})

        # A user-initiated test is sent immediately; normal school notifications
        # continue to use the scheduled durable outbox dispatcher.
        _send_one_push(notification, subscription, delivery=delivery)
        delivery.refresh_from_db(fields=['status', 'last_error', 'sent_at'])

        if delivery.status == NotificationDelivery.Status.SENT:
            return Response({
                'success': True,
                'message': 'The push service accepted your test notification for this browser.',
                'notification_id': str(notification.pk),
            })

        return Response({
            'success': False,
            'message': 'The push service could not deliver the test notification.',
            'error': delivery.last_error or 'No additional error details were recorded.',
            'notification_id': str(notification.pk),
        })


class NotificationPreferenceViewSet(viewsets.ViewSet):
    permission_classes = [permissions.IsAuthenticated]

    def list(self, request):
        existing = {item.category: item for item in NotificationPreference.objects.filter(user=request.user)}
        data = [{'category': key, 'label': label, 'in_app_enabled': existing[key].in_app_enabled if key in existing else True, 'push_enabled': existing[key].push_enabled if key in existing else True} for key, label in NotificationCategory.choices]
        return Response(data)

    def create(self, request):
        serializer = PreferenceUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        for row in serializer.validated_data['preferences']:
            NotificationPreference.objects.update_or_create(
                user=request.user, category=row['category'], defaults={'in_app_enabled': row['in_app_enabled'], 'push_enabled': row['push_enabled']}
            )
        return self.list(request)


class PushConfigurationView(viewsets.ViewSet):
    permission_classes = [permissions.IsAuthenticated]

    def list(self, request):
        public_key = getattr(settings, 'WEB_PUSH_VAPID_PUBLIC_KEY', '')
        return Response({'enabled': bool(public_key and getattr(settings, 'WEB_PUSH_VAPID_PRIVATE_KEY', '') and getattr(settings, 'WEB_PUSH_VAPID_SUBJECT', '')), 'public_key': public_key or None})


class NotificationBroadcastViewSet(viewsets.ViewSet):
    """Administrator-only composer, immediate batch delivery and campaign history."""
    permission_classes = [permissions.IsAuthenticated, IsAdminPortalUser]
    PUSH_BATCH_SIZE = 10

    def _get_current_session(self):
        school_settings = SchoolSettings.objects.select_related('current_session').first()
        if school_settings and school_settings.current_session_id:
            return school_settings.current_session
        return AcademicSession.objects.filter(is_current=True).order_by('-start_date').first()

    def _validate_audience(self, audience):
        allowed = {'ALL', 'STUDENT', 'PARENT', 'STAFF', 'ADMIN'}
        if not audience or any(role not in allowed for role in audience):
            raise ValidationError({'audience': 'Choose Everyone or one or more valid account groups.'})
        if len(audience) != len(set(audience)) or ('ALL' in audience and len(audience) > 1):
            raise ValidationError({'audience': 'Choose Everyone or individual groups, not both.'})

    def _get_audience_queryset(self, audience, current_session=None):
        User = get_user_model()
        self._validate_audience(audience)
        current_session = current_session if current_session is not None else self._get_current_session()
        selected = {'STUDENT', 'PARENT', 'STAFF', 'ADMIN'} if audience == ['ALL'] else set(audience)
        if 'STUDENT' in selected and current_session is None:
            raise ValidationError({
                'audience': 'No active academic session is configured. Set the current academic session before sending notifications to students or Everyone.'
            })

        role_names = []
        if 'PARENT' in selected:
            role_names.append('PARENT')
        if 'STAFF' in selected:
            role_names.append('STAFF')
        if 'ADMIN' in selected:
            role_names.extend(['ADMIN', 'SUPER_ADMIN'])

        audience_filter = Q(roles__name__in=role_names) if role_names else Q(pk__in=[])
        if 'ADMIN' in selected:
            audience_filter |= Q(is_superuser=True)
        if 'STUDENT' in selected and current_session is not None:
            audience_filter |= Q(
                roles__name='STUDENT',
                student_profile__status='ACTIVE',
                student_profile__enrollments__academic_session_id=current_session.pk,
                student_profile__enrollments__status__in=[
                    StudentEnrollment.EnrollmentStatus.ENROLLED,
                    StudentEnrollment.EnrollmentStatus.REPEATING,
                ],
            )

        return User.objects.filter(is_active=True).filter(audience_filter).distinct()

    def _resolve_student_selection(self, selection):
        """Validate selected students against live session enrolments and resolve their notifying guardians."""
        session = get_object_or_404(AcademicSession, pk=selection['session_id'])
        selected_ids = [str(item) for item in selection['student_ids']]
        enrollments = list(
            StudentEnrollment.objects.select_related(
                'student__user', 'class_obj', 'class_arm'
            ).filter(
                student_id__in=selected_ids,
                academic_session=session,
                status__in=[
                    StudentEnrollment.EnrollmentStatus.ENROLLED,
                    StudentEnrollment.EnrollmentStatus.REPEATING,
                ],
                student__status=Student.StatusChoices.ACTIVE,
                student__user__is_active=True,
                student__user__roles__name='STUDENT',
            ).distinct()
        )
        eligible_ids = {str(row.student_id) for row in enrollments}
        missing_ids = [student_id for student_id in selected_ids if student_id not in eligible_ids]
        if missing_ids:
            raise ValidationError({
                'student_selection': (
                    f'{len(missing_ids)} selected student(s) are no longer eligible in {session.name}. '
                    'Refresh the student list and select only active students with an enrolled or repeating record.'
                )
            })

        student_user_ids = [row.student.user_id for row in enrollments]
        guardian_ids = list(
            StudentGuardian.objects.filter(
                student_id__in=[row.student_id for row in enrollments],
                receives_notifications=True,
                guardian__is_active=True,
                guardian__roles__name='PARENT',
            ).values_list('guardian_id', flat=True).distinct()
        )
        recipient_ids = list(dict.fromkeys([*student_user_ids, *guardian_ids]))

        class_scope = {}
        arm_scope = {}
        for row in enrollments:
            class_scope[str(row.class_obj_id)] = {'id': str(row.class_obj_id), 'name': row.class_obj.name}
            if row.class_arm_id:
                arm_scope[str(row.class_arm_id)] = {'id': str(row.class_arm_id), 'name': row.class_arm.name}
        scope = {
            'session_id': str(session.pk),
            'session_name': session.name,
            'classes': list(class_scope.values()),
            'arms': list(arm_scope.values()),
        }
        return {
            'session': session,
            'enrollments': enrollments,
            'student_ids': selected_ids,
            'student_count': len(enrollments),
            'guardian_ids': guardian_ids,
            'guardian_count': len(guardian_ids),
            'recipient_ids': recipient_ids,
            'scope': scope,
        }

    @action(detail=False, methods=['get'], url_path='student-options')
    def student_options(self, request):
        """Paginated active/repeating student list for class/arm-targeted broadcasts."""
        session_id = request.query_params.get('session_id')
        if not session_id:
            raise ValidationError({'session_id': 'Select an academic session.'})
        session = get_object_or_404(AcademicSession, pk=session_id)
        class_id = request.query_params.get('class_id')
        class_arm_id = request.query_params.get('class_arm_id')
        if class_id:
            class_obj = get_object_or_404(Class, pk=class_id, is_active=True)
        else:
            class_obj = None
        if class_arm_id:
            if not class_obj:
                raise ValidationError({'class_id': 'Select a class before filtering by arm.'})
            get_object_or_404(ClassArm, pk=class_arm_id, class_obj=class_obj, is_active=True)

        enrollments = StudentEnrollment.objects.filter(
            academic_session=session,
            status__in=[StudentEnrollment.EnrollmentStatus.ENROLLED, StudentEnrollment.EnrollmentStatus.REPEATING],
            class_obj__is_active=True,
        )
        if class_obj:
            enrollments = enrollments.filter(class_obj=class_obj)
        if class_arm_id:
            enrollments = enrollments.filter(class_arm_id=class_arm_id)
        search = (request.query_params.get('search') or '').strip()
        students = Student.objects.filter(
            enrollments__in=enrollments,
            status=Student.StatusChoices.ACTIVE,
            user__is_active=True,
            user__roles__name='STUDENT',
        ).annotate(
            guardian_count=Count(
                'guardians__guardian_id',
                filter=Q(
                    guardians__receives_notifications=True,
                    guardians__guardian__is_active=True,
                    guardians__guardian__roles__name='PARENT',
                ),
                distinct=True,
            )
        ).distinct().order_by('last_name', 'first_name', 'pk')
        if search:
            students = students.filter(
                Q(first_name__icontains=search)
                | Q(middle_name__icontains=search)
                | Q(last_name__icontains=search)
                | Q(user__login_id__icontains=search)
            )

        try:
            page = max(int(request.query_params.get('page', 1)), 1)
            page_size = min(max(int(request.query_params.get('page_size', 50)), 1), 100)
        except (TypeError, ValueError):
            page, page_size = 1, 50
        total = students.count()
        start = (page - 1) * page_size
        rows = list(students[start:start + page_size])
        enrollment_map = {
            str(enrollment.student_id): enrollment
            for enrollment in StudentEnrollment.objects.filter(
                student_id__in=[row.pk for row in rows], academic_session=session
            ).select_related('class_obj', 'class_arm')
        }
        results = []
        for student in rows:
            enrollment = enrollment_map[str(student.pk)]
            results.append({
                'id': str(student.pk),
                'full_name': f'{student.first_name} {student.middle_name or ""} {student.last_name}'.replace('  ', ' ').strip(),
                'admission_number': student.user.login_id,
                'guardian_count': student.guardian_count or 0,
                'class_id': str(enrollment.class_obj_id),
                'class_name': enrollment.class_obj.name,
                'class_arm_id': str(enrollment.class_arm_id) if enrollment.class_arm_id else None,
                'class_arm_name': enrollment.class_arm.name if enrollment.class_arm_id else None,
            })
        return Response({
            'count': total,
            'page': page,
            'page_size': page_size,
            'next_page': page + 1 if start + page_size < total else None,
            'previous_page': page - 1 if page > 1 else None,
            'results': results,
            'session_name': session.name,
        })

    @action(detail=False, methods=['post'], url_path='student-audience-preview')
    def student_audience_preview(self, request):
        serializer = StudentNotificationSelectionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        resolved = self._resolve_student_selection(serializer.validated_data)
        return Response({
            'student_count': resolved['student_count'],
            'linked_parent_count': resolved['guardian_count'],
            'recipient_count': len(resolved['recipient_ids']),
            'target_scope': resolved['scope'],
        })

    @action(detail=False, methods=['get'], url_path='audience-count')
    def audience_count(self, request):
        audience = request.query_params.getlist('audience')
        current_session = self._get_current_session()
        users = self._get_audience_queryset(audience, current_session=current_session)
        return Response({
            'count': users.count(),
            'current_session_name': current_session.name if current_session else None,
            'student_eligibility': 'Students must have an active/repeating enrollment in the current academic session.',
        })

    def _serialize_broadcast(self, broadcast, notice_stats=None, delivery_stats=None):
        if notice_stats is None:
            notice_stats = Notification.objects.filter(broadcast=broadcast).aggregate(
                in_app_count=Count('id', filter=Q(show_in_app=True)),
            )
        if delivery_stats is None:
            delivery_stats = NotificationDelivery.objects.filter(notification__broadcast=broadcast).aggregate(
                total=Count('id'),
                sent=Count('id', filter=Q(status=NotificationDelivery.Status.SENT)),
                pending=Count('id', filter=Q(status__in=[NotificationDelivery.Status.PENDING, NotificationDelivery.Status.PROCESSING])),
                failed=Count('id', filter=Q(status=NotificationDelivery.Status.FAILED)),
            )
        total = delivery_stats.get('total') or 0
        sent = delivery_stats.get('sent') or 0
        pending = delivery_stats.get('pending') or 0
        failed = delivery_stats.get('failed') or 0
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
        return {
            'id': str(broadcast.pk),
            'title': broadcast.title,
            'message': broadcast.message,
            'category': broadcast.category,
            'target_url': broadcast.target_url,
            'audience': broadcast.audience_roles,
            'audience_mode': broadcast.audience_mode,
            'target_scope': broadcast.target_scope or {},
            'selected_student_count': broadcast.selected_student_count,
            'linked_parent_count': broadcast.linked_parent_count,
            'channels': broadcast.channels,
            'targeted_count': broadcast.targeted_count,
            'recipient_count': broadcast.recipient_count,
            'in_app_count': notice_stats.get('in_app_count') or 0,
            'push_delivery_count': total,
            'push_sent_count': sent,
            'push_pending_count': pending,
            'push_failed_count': failed,
            'push_status': push_status,
            'push_progress_percent': progress,
            'has_more': pending > 0,
            'push_batch_size': self.PUSH_BATCH_SIZE,
            'target_session_id': broadcast.target_session_id,
            'target_session_name': broadcast.target_session_name,
            'created_by_name': broadcast.created_by.get_full_name() if broadcast.created_by else 'Administrator',
            'created_at': broadcast.created_at.isoformat(),
        }

    def list(self, request):
        broadcasts = list(NotificationBroadcast.objects.select_related('created_by').all()[:100])
        broadcast_ids = [item.pk for item in broadcasts]
        notice_stats = {
            row['broadcast_id']: row
            for row in Notification.objects.filter(broadcast_id__in=broadcast_ids)
            .values('broadcast_id')
            .annotate(in_app_count=Count('id', filter=Q(show_in_app=True)))
        }
        delivery_stats = {
            row['notification__broadcast_id']: row
            for row in NotificationDelivery.objects.filter(notification__broadcast_id__in=broadcast_ids)
            .values('notification__broadcast_id')
            .annotate(
                total=Count('id'),
                sent=Count('id', filter=Q(status=NotificationDelivery.Status.SENT)),
                pending=Count('id', filter=Q(status__in=[NotificationDelivery.Status.PENDING, NotificationDelivery.Status.PROCESSING])),
                failed=Count('id', filter=Q(status=NotificationDelivery.Status.FAILED)),
            )
        }
        return Response([
            self._serialize_broadcast(item, notice_stats.get(item.pk, {}), delivery_stats.get(item.pk, {}))
            for item in broadcasts
        ])

    def create(self, request):
        serializer = NotificationBroadcastCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        if data['channels']['web_push'] and not (
            getattr(settings, 'WEB_PUSH_VAPID_PUBLIC_KEY', '')
            and getattr(settings, 'WEB_PUSH_VAPID_PRIVATE_KEY', '')
            and getattr(settings, 'WEB_PUSH_VAPID_SUBJECT', '')
        ):
            raise ValidationError({
                'channels': 'Browser push is not configured by the school. Publish through the in-app inbox or ask the system administrator to configure the VAPID keys.'
            })

        audience = data['audience']
        audience_mode = data.get('audience_mode', NotificationBroadcast.AudienceMode.GROUPS)
        selected_student_ids = []
        target_scope = {}
        selected_student_count = 0
        linked_parent_count = 0

        if audience_mode == NotificationBroadcast.AudienceMode.STUDENT_SELECTION:
            resolved = self._resolve_student_selection(data['student_selection'])
            current_session = resolved['session']
            recipient_ids = resolved['recipient_ids']
            selected_student_ids = resolved['student_ids']
            target_scope = resolved['scope']
            selected_student_count = resolved['student_count']
            linked_parent_count = resolved['guardian_count']
            includes_students = True
            audience = ['STUDENT']
        else:
            includes_students = audience == ['ALL'] or 'STUDENT' in audience
            current_session = self._get_current_session()
            users = self._get_audience_queryset(audience, current_session=current_session)
            # Materialise the distinct recipient IDs once. This avoids a separate
            # COUNT query followed by a second full audience query during creation.
            recipient_ids = list(users.values_list('pk', flat=True))

        targeted_count = len(recipient_ids)
        if targeted_count == 0:
            raise ValidationError({'audience': 'No eligible active accounts were found in the selected audience and current academic session.'})

        with transaction.atomic():
            broadcast = NotificationBroadcast.objects.create(
                created_by=request.user,
                title=data['title'],
                message=data['message'],
                category=data['category'],
                target_url=data['target_url'],
                audience_roles=audience,
                audience_mode=audience_mode,
                target_scope=target_scope,
                target_student_ids=selected_student_ids,
                selected_student_count=selected_student_count,
                linked_parent_count=linked_parent_count,
                channels=data['channels'],
                targeted_count=targeted_count,
                target_session_id=str(current_session.pk) if current_session and includes_students else '',
                target_session_name=current_session.name if current_session and includes_students else '',
            )
            created_count = notify_users(
                recipient_ids,
                event_type='ADMIN_BROADCAST',
                category=data['category'],
                title=data['title'],
                message=data['message'],
                target_url=data['target_url'],
                payload={'broadcast_id': str(broadcast.pk)},
                idempotency_prefix=f'BROADCAST-{broadcast.pk}',
                send_in_app=data['channels']['in_app'],
                send_push=data['channels']['web_push'],
                broadcast=broadcast,
            )
            broadcast.recipient_count = created_count
            broadcast.save(update_fields=['recipient_count', 'updated_at'])

        # Do not make external push-service calls in the campaign-creation
        # request. Persist the campaign and outbox, return promptly, then let the
        # frontend begin process-batch requests immediately after this response.
        # This keeps the publish request independent of push gateway latency.
        result = self._serialize_broadcast(broadcast)
        if not data['channels']['web_push']:
            detail = f'Notification published to {created_count} eligible account(s). In-app delivery is available immediately.'
        elif result['push_status'] == 'NO_SUBSCRIPTIONS':
            detail = f'Notification published to {created_count} eligible account(s). No active browser subscriptions were found; in-app delivery is available immediately.'
        elif result['has_more']:
            detail = f'Notification published to {created_count} eligible account(s). Browser push delivery will begin immediately in resumable batches.'
        else:
            detail = f'Notification published to {created_count} eligible account(s). There are no pending browser push deliveries.'
        if created_count == 0:
            detail = 'The audience was reached, but all selected accounts have opted out of the selected notification channels.'
        result['message_detail'] = detail
        return Response(result, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], url_path='process-batch')
    def process_batch(self, request, pk=None):
        broadcast = get_object_or_404(NotificationBroadcast, pk=pk)
        if not broadcast.channels.get('web_push'):
            return Response(self._serialize_broadcast(broadcast))
        summary = process_broadcast_push_batch(broadcast, self.PUSH_BATCH_SIZE)
        result = self._serialize_broadcast(broadcast)
        result.update(summary)
        result['message_detail'] = 'Push batch processed immediately.' if summary['processed_this_batch'] else 'No currently available pending batch. Any in-flight batch can be resumed after its processing lease expires.'
        return Response(result)

    @action(detail=True, methods=['post'], url_path='retry-failed')
    def retry_failed(self, request, pk=None):
        broadcast = get_object_or_404(NotificationBroadcast, pk=pk)
        reset_count = retry_broadcast_failed_pushes(broadcast)
        summary = process_broadcast_push_batch(broadcast, self.PUSH_BATCH_SIZE) if reset_count else get_broadcast_push_summary(broadcast)
        result = self._serialize_broadcast(broadcast)
        result.update(summary)
        result['retried_count'] = reset_count
        result['message_detail'] = f'Requeued {reset_count} failed device delivery/deliveries for immediate retry.' if reset_count else 'There are no retryable failed deliveries. User-disabled push preferences are not retried.'
        return Response(result)



class PortalAnnouncementBannerViewSet(viewsets.ViewSet):
    """Admin management and authenticated-user delivery for targeted portal banners."""
    permission_classes = [permissions.IsAuthenticated]

    def _current_session(self):
        settings_row = SchoolSettings.objects.select_related('current_session').first()
        return settings_row.current_session if settings_row and settings_row.current_session_id else AcademicSession.objects.filter(is_current=True).order_by('-start_date').first()

    def _eligible_selected_students(self, selection):
        session = get_object_or_404(AcademicSession, pk=selection['session_id'])
        selected_ids = [str(value) for value in selection['student_ids']]
        rows = list(StudentEnrollment.objects.select_related('student__user').filter(
            student_id__in=selected_ids, academic_session=session,
            status__in=[StudentEnrollment.EnrollmentStatus.ENROLLED, StudentEnrollment.EnrollmentStatus.REPEATING],
            student__status=Student.StatusChoices.ACTIVE, student__user__is_active=True,
            student__user__roles__name='STUDENT',
        ).distinct())
        found = {str(row.student_id) for row in rows}
        if len(found) != len(set(selected_ids)):
            raise ValidationError({'student_selection': 'One or more selected students are no longer actively enrolled in the selected session. Refresh the list and try again.'})
        return session, rows

    def _file_url(self, field, request):
        if not field:
            return None
        try:
            url = field.url
            return request.build_absolute_uri(url) if request else url
        except (ValueError, AttributeError):
            return None

    def _serialize(self, banner, user=None, request=None):
        response = PortalAnnouncementResponse.objects.filter(banner=banner, user=user).first() if user else None
        attachment = banner.attachment
        return {
            'id': str(banner.pk), 'title': banner.title, 'message': banner.message,
            'subtitle': banner.subtitle, 'template_style': banner.template_style,
            'background_color': banner.background_color, 'foreground_color': banner.foreground_color,
            'cover_image_url': self._file_url(banner.cover_image, request),
            'attachment_url': self._file_url(attachment, request),
            'attachment_name': attachment.name.rsplit('/', 1)[-1] if attachment else '',
            'attachment_content_type': mimetypes.guess_type(attachment.name)[0] if attachment else '',
            'banner_type': banner.banner_type, 'audience_mode': banner.audience_mode,
            'audience': banner.audience_roles, 'selected_student_count': len(banner.target_student_ids or []),
            'include_linked_parents': banner.include_linked_parents,
            'target_url': banner.target_url, 'action_label': banner.action_label,
            'dismissal_policy': banner.dismissal_policy, 'remind_after_hours': banner.remind_after_hours,
            'notification_channels': banner.notification_channels or {},
            'notification_dispatched_at': banner.notification_dispatched_at.isoformat() if banner.notification_dispatched_at else None,
            'starts_at': banner.starts_at.isoformat(),
            'expires_at': banner.expires_at.isoformat() if banner.expires_at else None,
            'status': banner.status, 'created_by_name': banner.created_by.get_full_name() if banner.created_by else 'Administrator',
            'created_at': banner.created_at.isoformat(),
            **(get_portal_announcement_push_summary(banner) if user is None else {}),
            'viewed_at': response.viewed_at.isoformat() if response and response.viewed_at else None,
            'acknowledged_at': response.acknowledged_at.isoformat() if response and response.acknowledged_at else None,
        }

    def _eligible_user_queryset(self, banner):
        User = get_user_model()
        role_names = set(banner.audience_roles or [])
        if banner.audience_mode == 'STUDENT_SELECTION':
            active_students = Student.objects.filter(
                pk__in=banner.target_student_ids or [], status=Student.StatusChoices.ACTIVE,
                user__is_active=True, user__roles__name='STUDENT',
                enrollments__academic_session_id=banner.target_session_id,
                enrollments__status__in=[StudentEnrollment.EnrollmentStatus.ENROLLED, StudentEnrollment.EnrollmentStatus.REPEATING],
            ).distinct()
            active_student_ids = list(active_students.values_list('pk', flat=True))
            student_user_ids = active_students.values_list('user_id', flat=True)
            recipient_ids = list(student_user_ids)
            if banner.include_linked_parents:
                parent_ids = StudentGuardian.objects.filter(
                    student_id__in=active_student_ids, receives_notifications=True,
                    guardian__is_active=True, guardian__roles__name='PARENT',
                ).values_list('guardian_id', flat=True).distinct()
                recipient_ids.extend(parent_ids)
            return User.objects.filter(is_active=True, pk__in=set(recipient_ids)).distinct()

        selected = {'STUDENT', 'PARENT', 'STAFF', 'ADMIN'} if 'ALL' in role_names else role_names
        role_filter = Q(pk__in=[])
        ordinary_roles = [role for role in selected if role in {'PARENT', 'STAFF'}]
        if ordinary_roles:
            role_filter |= Q(roles__name__in=ordinary_roles)
        if 'ADMIN' in selected:
            role_filter |= Q(roles__name__in=['ADMIN', 'SUPER_ADMIN']) | Q(is_superuser=True)
        if 'STUDENT' in selected:
            current = self._current_session()
            if current:
                role_filter |= Q(
                    roles__name='STUDENT',
                    student_profile__status='ACTIVE',
                    student_profile__enrollments__academic_session=current,
                    student_profile__enrollments__status__in=[
                        StudentEnrollment.EnrollmentStatus.ENROLLED,
                        StudentEnrollment.EnrollmentStatus.REPEATING,
                    ],
                )
        if not selected:
            return User.objects.none()
        return User.objects.filter(is_active=True).filter(role_filter).distinct()

    def _is_admin(self, request):
        return bool(request.user.is_authenticated and (request.user.is_superuser or request.user.roles.filter(name__in=['ADMIN', 'SUPER_ADMIN']).exists()))

    def _user_is_targeted(self, banner, user):
        role_names = set(user.roles.values_list('name', flat=True))
        if banner.audience_mode == 'STUDENT_SELECTION':
            selected = banner.target_student_ids or []
            if 'STUDENT' in role_names and banner.target_session_id and StudentEnrollment.objects.filter(
                student__user=user, student_id__in=selected, academic_session_id=banner.target_session_id,
                status__in=[StudentEnrollment.EnrollmentStatus.ENROLLED, StudentEnrollment.EnrollmentStatus.REPEATING],
                student__status=Student.StatusChoices.ACTIVE,
            ).exists():
                return True
            return bool(banner.include_linked_parents and 'PARENT' in role_names and StudentGuardian.objects.filter(
                student_id__in=selected, guardian=user, receives_notifications=True,
                student__status=Student.StatusChoices.ACTIVE,
                student__enrollments__academic_session_id=banner.target_session_id,
                student__enrollments__status__in=[StudentEnrollment.EnrollmentStatus.ENROLLED, StudentEnrollment.EnrollmentStatus.REPEATING],
                guardian__is_active=True, guardian__roles__name='PARENT',
            ).exists())
        roles = set(banner.audience_roles or [])
        if 'ALL' in roles:
            if role_names & {'PARENT', 'STAFF', 'ADMIN', 'SUPER_ADMIN'} or user.is_superuser:
                return True
            current = self._current_session()
            return bool('STUDENT' in role_names and current and StudentEnrollment.objects.filter(
                student__user=user, academic_session=current,
                status__in=[StudentEnrollment.EnrollmentStatus.ENROLLED, StudentEnrollment.EnrollmentStatus.REPEATING],
                student__status=Student.StatusChoices.ACTIVE,
            ).exists())
        if 'PARENT' in roles and 'PARENT' in role_names: return True
        if 'STAFF' in roles and 'STAFF' in role_names: return True
        if 'ADMIN' in roles and (role_names & {'ADMIN', 'SUPER_ADMIN'} or user.is_superuser): return True
        if 'STUDENT' in roles and 'STUDENT' in role_names:
            current = self._current_session()
            return bool(current and StudentEnrollment.objects.filter(
                student__user=user, academic_session=current,
                status__in=[StudentEnrollment.EnrollmentStatus.ENROLLED, StudentEnrollment.EnrollmentStatus.REPEATING],
                student__status=Student.StatusChoices.ACTIVE,
            ).exists())
        return False

    def _dispatch_banner_notifications(self, banner):
        """Create idempotent inbox entries and durable push outbox rows once."""
        channels = banner.notification_channels or {}
        if not channels.get('in_app') and not channels.get('web_push'):
            if banner.notification_dispatched_at is None:
                PortalAnnouncementBanner.objects.filter(pk=banner.pk, notification_dispatched_at__isnull=True).update(notification_dispatched_at=timezone.now())
            return {'notification_count': 0, 'push_delivery_count': 0}
        with transaction.atomic():
            locked = PortalAnnouncementBanner.objects.select_for_update().get(pk=banner.pk)
            if locked.notification_dispatched_at:
                return get_portal_announcement_push_summary(locked)
            recipients = list(self._eligible_user_queryset(locked).values_list('pk', flat=True))
            result = queue_portal_announcement_notifications(
                locked, recipients,
                send_in_app=bool(channels.get('in_app')),
                send_push=bool(channels.get('web_push')),
            )
            locked.notification_dispatched_at = timezone.now()
            locked.save(update_fields=['notification_dispatched_at', 'updated_at'])
            return result

    def _dispatch_due_announcement_notifications(self):
        now = timezone.now()
        due = PortalAnnouncementBanner.objects.filter(
            status='PUBLISHED', starts_at__lte=now, notification_dispatched_at__isnull=True,
        ).filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now)).order_by('starts_at')[:100]
        for banner in due:
            self._dispatch_banner_notifications(banner)

    def list(self, request):
        if request.query_params.get('active_for_me') == 'true':
            # Opportunistic dispatch ensures scheduled in-app notices are queued
            # when the portal is active, even if no scheduler is configured.
            self._dispatch_due_announcement_notifications()
            now = timezone.now()
            banners = PortalAnnouncementBanner.objects.filter(status='PUBLISHED', starts_at__lte=now).filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now)).annotate(priority=Case(When(banner_type='URGENT', then=Value(0)), When(banner_type='IMPORTANT', then=Value(1)), When(banner_type='INFO', then=Value(2)), default=Value(3), output_field=IntegerField())).order_by('priority', '-created_at')
            visible = []
            for banner in banners:
                matched = self._user_is_targeted(banner, request.user)
                if not matched:
                    continue
                state, _ = PortalAnnouncementResponse.objects.get_or_create(banner=banner, user=request.user)
                if state.viewed_at is None:
                    state.viewed_at = now
                    state.save(update_fields=['viewed_at', 'updated_at'])
                if state:
                    if state.acknowledged_at:
                        continue
                    if banner.dismissal_policy == 'DISMISS_ONCE' and state.dismissed_at:
                        continue
                    if banner.dismissal_policy == 'REMIND_LATER' and state.snoozed_until and state.snoozed_until > now:
                        continue
                visible.append(self._serialize(banner, request.user, request))
            return Response(visible)

        if not self._is_admin(request):
            raise PermissionDenied('Only administrators can manage Portal Announcements.')
        return Response([self._serialize(item, request=request) for item in PortalAnnouncementBanner.objects.select_related('created_by').all()[:200]])

    def create(self, request):
        if not self._is_admin(request):
            raise PermissionDenied('Only administrators can create Portal Announcements.')
        serializer = PortalAnnouncementCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        channels = data.get('notification_channels') or {}
        if channels.get('web_push') and not (
            getattr(settings, 'WEB_PUSH_VAPID_PUBLIC_KEY', '')
            and getattr(settings, 'WEB_PUSH_VAPID_PRIVATE_KEY', '')
            and getattr(settings, 'WEB_PUSH_VAPID_SUBJECT', '')
        ):
            raise ValidationError({'notification_channels': 'Browser push is not configured. Configure the VAPID public key, private key and subject, or turn off browser push.'})
        session = None
        student_ids = []
        audience = data.get('audience', [])
        if data['audience_mode'] == 'STUDENT_SELECTION':
            session, rows = self._eligible_selected_students(data['student_selection'])
            student_ids = [str(row.student_id) for row in rows]
            audience = ['STUDENT']
        elif 'STUDENT' in audience or 'ALL' in audience:
            session = self._current_session()
            if session is None:
                raise ValidationError({'audience': 'Configure the active academic session before targeting students or Everyone.'})
        banner = PortalAnnouncementBanner.objects.create(
            created_by=request.user, title=data['title'].strip(), message=data['message'].strip(),
            subtitle=data.get('subtitle', '').strip(), template_style=data.get('template_style', 'ILLUSTRATED'),
            background_color=data.get('background_color', '#123C68'), foreground_color=data.get('foreground_color', '#FFFFFF'),
            cover_image=data.get('cover_image'), attachment=data.get('attachment'),
            banner_type=data['banner_type'], audience_mode=data['audience_mode'], audience_roles=audience,
            target_student_ids=student_ids, target_session_id=str(session.pk) if session else '',
            target_session_name=session.name if session else '', include_linked_parents=data['include_linked_parents'],
            target_url=data['target_url'].strip(), action_label=data['action_label'].strip(),
            dismissal_policy=data['dismissal_policy'], remind_after_hours=data.get('remind_after_hours', 24),
            notification_channels=channels, starts_at=data['starts_at'], expires_at=data['expires_at'],
            status=data['status'],
        )
        if banner.status == 'PUBLISHED' and banner.starts_at <= timezone.now():
            self._dispatch_banner_notifications(banner)
        result = self._serialize(banner, request=request)
        return Response(result, status=status.HTTP_201_CREATED)

    def retrieve(self, request, pk=None):
        if not self._is_admin(request):
            raise PermissionDenied('Only administrators can view banner management details.')
        banner = get_object_or_404(PortalAnnouncementBanner, pk=pk)
        return Response(self._serialize(banner, request=request))

    @action(detail=True, methods=['get'], url_path='open')
    def open_for_user(self, request, pk=None):
        banner = get_object_or_404(PortalAnnouncementBanner, pk=pk, status='PUBLISHED')
        now = timezone.now()
        if banner.starts_at > now or (banner.expires_at and banner.expires_at <= now):
            raise ValidationError({'detail': 'This announcement is no longer available.'})
        if not self._user_is_targeted(banner, request.user):
            raise PermissionDenied('This announcement is not addressed to your account.')
        return Response(self._serialize(banner, request.user, request))

    @action(detail=True, methods=['post'], url_path='dismiss')
    def dismiss(self, request, pk=None):
        banner = get_object_or_404(PortalAnnouncementBanner, pk=pk, status='PUBLISHED')
        if not self._user_is_targeted(banner, request.user):
            raise PermissionDenied('This announcement is not addressed to your account.')
        response, _ = PortalAnnouncementResponse.objects.get_or_create(banner=banner, user=request.user)
        if banner.dismissal_policy == 'ACKNOWLEDGEMENT':
            raise ValidationError({'detail': 'This notice requires acknowledgement. Use the acknowledge action.'})
        if banner.dismissal_policy == 'REMIND_LATER':
            response.snoozed_until = timezone.now() + timedelta(hours=banner.remind_after_hours)
            response.dismissed_at = timezone.now()
            response.save(update_fields=['snoozed_until', 'dismissed_at', 'updated_at'])
        else:
            response.dismissed_at = timezone.now()
            response.save(update_fields=['dismissed_at', 'updated_at'])
        return Response({'success': True})

    @action(detail=True, methods=['post'], url_path='acknowledge')
    def acknowledge(self, request, pk=None):
        banner = get_object_or_404(PortalAnnouncementBanner, pk=pk, status='PUBLISHED')
        if not self._user_is_targeted(banner, request.user):
            raise PermissionDenied('This announcement is not addressed to your account.')
        response, _ = PortalAnnouncementResponse.objects.get_or_create(banner=banner, user=request.user)
        response.acknowledged_at = timezone.now()
        response.dismissed_at = response.dismissed_at or timezone.now()
        response.save(update_fields=['acknowledged_at', 'dismissed_at', 'updated_at'])
        return Response({'success': True, 'acknowledged_at': response.acknowledged_at.isoformat()})

    @action(detail=True, methods=['get'], url_path='analytics')
    def analytics(self, request, pk=None):
        if not self._is_admin(request):
            raise PermissionDenied('Only administrators can view announcement analytics.')
        banner = get_object_or_404(PortalAnnouncementBanner, pk=pk)
        eligible = self._eligible_user_queryset(banner)
        eligible_count = eligible.count()
        recipients = eligible.prefetch_related('roles').order_by('last_name', 'first_name')
        recipient_page = list(recipients[:200])
        page_user_ids = [row.pk for row in recipient_page]
        responses = PortalAnnouncementResponse.objects.filter(banner=banner, user__in=eligible)
        response_by_user = {str(row.user_id): row for row in responses.filter(user_id__in=page_user_ids)}
        rows = []
        for recipient in recipient_page:
            response = response_by_user.get(str(recipient.pk))
            role_names = [role.name for role in recipient.roles.all()]
            role = next((name for name in ['STUDENT', 'PARENT', 'STAFF', 'ADMIN', 'SUPER_ADMIN'] if name in role_names), 'USER')
            rows.append({
                'user_id': str(recipient.pk),
                'name': recipient.get_full_name() or getattr(recipient, 'login_id', str(recipient.pk)),
                'role': role,
                'viewed_at': response.viewed_at.isoformat() if response and response.viewed_at else None,
                'dismissed_at': response.dismissed_at.isoformat() if response and response.dismissed_at else None,
                'snoozed_until': response.snoozed_until.isoformat() if response and response.snoozed_until else None,
                'acknowledged_at': response.acknowledged_at.isoformat() if response and response.acknowledged_at else None,
            })
        viewed = responses.filter(viewed_at__isnull=False).count()
        acknowledged = responses.filter(acknowledged_at__isnull=False).count()
        dismissed = responses.filter(dismissed_at__isnull=False, acknowledged_at__isnull=True, snoozed_until__isnull=True).count()
        return Response({
            'announcement_id': str(banner.pk),
            'eligible_count': eligible_count,
            'viewed_count': viewed,
            'not_viewed_count': max(eligible_count - viewed, 0),
            'acknowledged_count': acknowledged,
            'dismissed_count': dismissed,
            'snoozed_count': responses.filter(snoozed_until__gt=timezone.now()).count(),
            'recipients': rows,
            'recipients_truncated': eligible_count > 200,
        })

    @action(detail=True, methods=['post'], url_path='process-push-batch')
    def process_push_batch(self, request, pk=None):
        if not self._is_admin(request):
            raise PermissionDenied('Only administrators can process announcement push deliveries.')
        banner = get_object_or_404(PortalAnnouncementBanner, pk=pk)
        if not (banner.notification_channels or {}).get('web_push'):
            raise ValidationError({'detail': 'Browser push was not selected for this announcement.'})
        if banner.notification_dispatched_at is None and banner.status == 'PUBLISHED' and banner.starts_at <= timezone.now():
            self._dispatch_banner_notifications(banner)
        summary = process_portal_announcement_push_batch(banner, batch_size=10)
        result = self._serialize(banner, request=request)
        result.update(summary)
        return Response(result)

    @action(detail=True, methods=['post'], url_path='retry-failed-push')
    def retry_failed_push(self, request, pk=None):
        if not self._is_admin(request):
            raise PermissionDenied('Only administrators can retry announcement push deliveries.')
        banner = get_object_or_404(PortalAnnouncementBanner, pk=pk)
        reset_count = retry_portal_announcement_failed_pushes(banner)
        summary = process_portal_announcement_push_batch(banner, batch_size=10) if reset_count else get_portal_announcement_push_summary(banner)
        result = self._serialize(banner, request=request)
        result.update(summary)
        result['retried_count'] = reset_count
        return Response(result)

    @action(detail=True, methods=['post'], url_path='archive')
    def archive(self, request, pk=None):
        if not self._is_admin(request):
            raise PermissionDenied('Only administrators can archive banners.')
        banner = get_object_or_404(PortalAnnouncementBanner, pk=pk)
        banner.status = 'ARCHIVED'
        banner.save(update_fields=['status', 'updated_at'])
        return Response(self._serialize(banner, request=request))
