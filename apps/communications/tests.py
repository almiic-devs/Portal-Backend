from datetime import date
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.utils import timezone
from unittest.mock import patch
from rest_framework.test import APITestCase
from apps.accounts.models import Role
from apps.academics.models import AcademicSession, AcademicTerm, Class, ClassArm
from apps.students.models import Student, StudentEnrollment, StudentGuardian
from apps.examinations.models import ResultPublicationHold
from .models import Notification, NotificationCategory, NotificationPreference, NotificationBroadcast, NotificationDelivery, PushSubscription, PortalAnnouncementBanner, PortalAnnouncementResponse
from .services import notify_users, process_broadcast_push_batch

User = get_user_model()


class NotificationServiceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(login_id='NOTICE/001', password='StrongPassword!123')

    def test_in_app_notification_is_idempotent(self):
        kwargs = dict(
            event_type='RESULT_PUBLISHED', category=NotificationCategory.RESULTS,
            title='Results available', message='Your results have been published.',
            target_url='/student/results', idempotency_prefix='TEST-RESULT-PUBLISH',
        )
        self.assertEqual(notify_users([self.user.pk], **kwargs), 1)
        self.assertEqual(notify_users([self.user.pk], **kwargs), 0)
        self.assertEqual(Notification.objects.filter(recipient=self.user).count(), 1)

    def test_user_can_disable_both_channels_for_a_category(self):
        NotificationPreference.objects.create(
            user=self.user, category=NotificationCategory.RESULTS,
            in_app_enabled=False, push_enabled=False,
        )
        created = notify_users(
            [self.user.pk], event_type='RESULT_PUBLISHED', category=NotificationCategory.RESULTS,
            title='Results available', message='Your results have been published.',
        )
        self.assertEqual(created, 0)
        self.assertFalse(Notification.objects.filter(recipient=self.user).exists())


class NotificationBroadcastBatchTests(TestCase):
    def test_push_deliveries_are_processed_in_resumable_batches(self):
        user = User.objects.create_user(login_id='BATCH/NOTICE', password='StrongPassword!123')
        broadcast = NotificationBroadcast.objects.create(
            title='Batch campaign', message='Batch message', category=NotificationCategory.GENERAL,
            channels={'in_app': True, 'web_push': True}, audience_roles=['STUDENT'],
        )
        notification = Notification.objects.create(
            recipient=user, broadcast=broadcast, event_type='ADMIN_BROADCAST',
            category=NotificationCategory.GENERAL, title=broadcast.title, message=broadcast.message,
        )
        for index in range(12):
            subscription = PushSubscription.objects.create(
                user=user, endpoint=f'https://push.example.invalid/subscription/{index}',
                p256dh='public-key', auth='auth-secret', is_active=True,
            )
            NotificationDelivery.objects.create(notification=notification, subscription=subscription)

        def mark_sent(notice, subscription, delivery=None):
            delivery.status = NotificationDelivery.Status.SENT
            delivery.sent_at = timezone.now()
            delivery.save(update_fields=['status', 'sent_at', 'updated_at'])

        with patch('apps.communications.services._send_one_push', side_effect=mark_sent):
            first = process_broadcast_push_batch(broadcast, batch_size=10)
            self.assertEqual(first['push_sent_count'], 10)
            self.assertEqual(first['push_pending_count'], 2)
            self.assertTrue(first['has_more'])

            second = process_broadcast_push_batch(broadcast, batch_size=10)
            self.assertEqual(second['push_sent_count'], 12)
            self.assertEqual(second['push_pending_count'], 0)
            self.assertFalse(second['has_more'])


class ResultPublicationHoldModelTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(login_id='ADMIN/001', password='StrongPassword!123')
        self.student_user = User.objects.create_user(login_id='STU/001', password='StrongPassword!123')
        self.student = Student.objects.create(user=self.student_user, first_name='Test', last_name='Student')
        self.session = AcademicSession.objects.create(
            name='2026/2027', start_date=date(2026, 9, 1), end_date=date(2027, 7, 31),
        )
        self.term = AcademicTerm.objects.create(
            session=self.session, name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2026, 9, 1), end_date=date(2026, 12, 15),
        )

    def test_only_one_active_hold_per_student_and_term(self):
        ResultPublicationHold.objects.create(
            student=self.student, academic_term=self.term,
            reason_code=ResultPublicationHold.ReasonCode.ADMINISTRATIVE,
            reason='Pending school clearance.', placed_by=self.admin,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ResultPublicationHold.objects.create(
                    student=self.student, academic_term=self.term,
                    reason_code=ResultPublicationHold.ReasonCode.OTHER,
                    reason='Duplicate active hold.', placed_by=self.admin,
                )

    def test_released_hold_allows_a_new_term_hold(self):
        hold = ResultPublicationHold.objects.create(
            student=self.student, academic_term=self.term,
            reason_code=ResultPublicationHold.ReasonCode.ADMINISTRATIVE,
            reason='Pending school clearance.', placed_by=self.admin,
        )
        hold.status = ResultPublicationHold.Status.RELEASED
        hold.released_by = self.admin
        hold.save(update_fields=['status', 'released_by', 'updated_at'])
        replacement = ResultPublicationHold.objects.create(
            student=self.student, academic_term=self.term,
            reason_code=ResultPublicationHold.ReasonCode.OTHER,
            reason='A new, separate reason.', placed_by=self.admin,
        )
        self.assertEqual(replacement.status, ResultPublicationHold.Status.ACTIVE)


class NotificationBroadcastApiTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(login_id='ADMIN/NOTICE', password='StrongPassword!123')
        admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        self.admin.roles.add(admin_role)

        self.student = User.objects.create_user(login_id='STUDENT/NOTICE', password='StrongPassword!123')
        student_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STUDENT)
        self.student.roles.add(student_role)
        self.current_session = AcademicSession.objects.create(
            name='2026/2027', start_date=date(2026, 9, 1), end_date=date(2027, 7, 31), is_current=True,
        )
        self.student_profile = Student.objects.create(
            user=self.student, first_name='Current', last_name='Student',
        )
        self.student_class = Class.objects.create(
            name='Broadcast JSS 1', code='BROADCAST-JSS1',
            education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        StudentEnrollment.objects.create(
            student=self.student_profile, academic_session=self.current_session,
            class_obj=self.student_class, enrollment_date=date(2026, 9, 1),
            status=StudentEnrollment.EnrollmentStatus.ENROLLED,
        )

    def test_admin_can_broadcast_to_selected_role(self):
        self.client.force_authenticate(user=self.admin)
        response = self.client.post('/api/v1/communications/broadcasts/', {
            'title': 'School assembly update',
            'message': 'The assembly venue has changed.',
            'category': NotificationCategory.GENERAL,
            'target_url': '/student/dashboard',
            'audience': ['STUDENT'],
            'channels': {'in_app': True, 'web_push': False},
        }, format='json')

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['targeted_count'], 1)
        self.assertEqual(response.data['recipient_count'], 1)
        self.assertTrue(Notification.objects.filter(
            recipient=self.student,
            broadcast__isnull=False,
            show_in_app=True,
            title='School assembly update',
        ).exists())
        self.assertEqual(NotificationBroadcast.objects.count(), 1)



    def test_selected_student_broadcast_includes_unique_linked_parent_accounts(self):
        parent = User.objects.create_user(login_id='PARENT/SELECTED/NOTICE', password='StrongPassword!123')
        parent_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.PARENT)
        parent.roles.add(parent_role)
        StudentGuardian.objects.create(
            student=self.student_profile, guardian=parent, receives_notifications=True,
        )
        second_user = User.objects.create_user(login_id='STUDENT/NOTICE/2', password='StrongPassword!123')
        student_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STUDENT)
        second_user.roles.add(student_role)
        second_profile = Student.objects.create(
            user=second_user, first_name='Second', last_name='Student',
        )
        StudentEnrollment.objects.create(
            student=second_profile, academic_session=self.current_session,
            class_obj=self.student_class, enrollment_date=date(2026, 9, 1),
            status=StudentEnrollment.EnrollmentStatus.REPEATING,
        )
        StudentGuardian.objects.create(
            student=second_profile, guardian=parent, receives_notifications=True,
        )

        self.client.force_authenticate(user=self.admin)
        preview = self.client.post('/api/v1/communications/broadcasts/student-audience-preview/', {
            'session_id': str(self.current_session.pk),
            'student_ids': [str(self.student_profile.pk), str(second_profile.pk)],
        }, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.data['student_count'], 2)
        self.assertEqual(preview.data['linked_parent_count'], 1)
        self.assertEqual(preview.data['recipient_count'], 3)

        response = self.client.post('/api/v1/communications/broadcasts/', {
            'title': 'Selected class update',
            'message': 'A targeted message for selected students and their parents.',
            'category': NotificationCategory.GENERAL,
            'target_url': '/student/dashboard',
            'audience_mode': 'STUDENT_SELECTION',
            'audience': ['STUDENT'],
            'student_selection': {
                'session_id': str(self.current_session.pk),
                'student_ids': [str(self.student_profile.pk), str(second_profile.pk)],
            },
            'channels': {'in_app': True, 'web_push': False},
        }, format='json')

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['targeted_count'], 3)
        self.assertEqual(response.data['selected_student_count'], 2)
        self.assertEqual(response.data['linked_parent_count'], 1)
        self.assertEqual(response.data['audience_mode'], 'STUDENT_SELECTION')
        self.assertEqual(
            set(Notification.objects.filter(broadcast_id=response.data['id']).values_list('recipient_id', flat=True)),
            {self.student.pk, second_user.pk, parent.pk},
        )

    def test_student_options_are_scoped_to_active_session_enrolments_and_selected_class(self):
        self.client.force_authenticate(user=self.admin)
        response = self.client.get('/api/v1/communications/broadcasts/student-options/', {
            'session_id': str(self.current_session.pk),
            'class_id': str(self.student_class.pk),
            'page': 1,
            'page_size': 50,
        })
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['results'][0]['id'], str(self.student_profile.pk))

    def test_web_push_broadcast_creation_returns_before_external_push_batch(self):
        self.client.force_authenticate(user=self.admin)
        PushSubscription.objects.create(
            user=self.student,
            endpoint='https://push.example.invalid/subscription/current-student',
            p256dh='public-key',
            auth='auth-secret',
            is_active=True,
        )

        with override_settings(
            WEB_PUSH_VAPID_PUBLIC_KEY='test-public-key',
            WEB_PUSH_VAPID_PRIVATE_KEY='test-private-key',
            WEB_PUSH_VAPID_SUBJECT='mailto:admin@example.com',
        ), patch('apps.communications.views.process_broadcast_push_batch') as process_batch:
            response = self.client.post('/api/v1/communications/broadcasts/', {
                'title': 'Immediate campaign creation',
                'message': 'Push processing starts after the API response.',
                'category': NotificationCategory.GENERAL,
                'target_url': '/student/dashboard',
                'audience': ['STUDENT'],
                'channels': {'in_app': True, 'web_push': True},
            }, format='json')

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['targeted_count'], 1)
        self.assertEqual(response.data['recipient_count'], 1)
        self.assertEqual(response.data['push_pending_count'], 1)
        self.assertTrue(response.data['has_more'])
        process_batch.assert_not_called()
        self.assertEqual(
            NotificationDelivery.objects.filter(
                notification__broadcast_id=response.data['id'],
                status=NotificationDelivery.Status.PENDING,
            ).count(),
            1,
        )

    def test_student_broadcast_excludes_students_without_current_session_enrolment(self):
        old_session = AcademicSession.objects.create(
            name='2025/2026', start_date=date(2025, 9, 1), end_date=date(2026, 7, 31),
        )
        old_user = User.objects.create_user(login_id='STUDENT/OLD', password='StrongPassword!123')
        student_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STUDENT)
        old_user.roles.add(student_role)
        old_profile = Student.objects.create(user=old_user, first_name='Historical', last_name='Student')
        StudentEnrollment.objects.create(
            student=old_profile, academic_session=old_session, class_obj=self.student_class,
            enrollment_date=date(2025, 9, 1), status=StudentEnrollment.EnrollmentStatus.ENROLLED,
        )

        self.client.force_authenticate(user=self.admin)
        response = self.client.post('/api/v1/communications/broadcasts/', {
            'title': 'Current students only',
            'message': 'This announcement is for the active session.',
            'category': NotificationCategory.GENERAL,
            'target_url': '/student/dashboard',
            'audience': ['STUDENT'],
            'channels': {'in_app': True, 'web_push': False},
        }, format='json')

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['targeted_count'], 1)
        self.assertTrue(Notification.objects.filter(recipient=self.student, broadcast__isnull=False).exists())
        self.assertFalse(Notification.objects.filter(recipient=old_user, broadcast__isnull=False).exists())
        self.assertEqual(response.data['target_session_name'], '2026/2027')

    def test_everyone_includes_general_parent_staff_admin_and_current_students(self):
        parent = User.objects.create_user(login_id='PARENT/NOTICE', password='StrongPassword!123')
        staff = User.objects.create_user(login_id='STAFF/NOTICE', password='StrongPassword!123')
        parent_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.PARENT)
        staff_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STAFF)
        parent.roles.add(parent_role)
        staff.roles.add(staff_role)

        self.client.force_authenticate(user=self.admin)
        response = self.client.post('/api/v1/communications/broadcasts/', {
            'title': 'Everyone',
            'message': 'This is for the school community.',
            'category': NotificationCategory.GENERAL,
            'target_url': '/',
            'audience': ['ALL'],
            'channels': {'in_app': True, 'web_push': False},
        }, format='json')

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['targeted_count'], 4)
        self.assertEqual(
            set(Notification.objects.filter(broadcast__isnull=False).values_list('recipient_id', flat=True)),
            {self.admin.pk, self.student.pk, parent.pk, staff.pk},
        )

    def test_non_admin_cannot_create_broadcast(self):
        self.client.force_authenticate(user=self.student)
        response = self.client.post('/api/v1/communications/broadcasts/', {
            'title': 'Unauthorised notice',
            'message': 'This should not be sent.',
            'category': NotificationCategory.GENERAL,
            'target_url': '/',
            'audience': ['ALL'],
            'channels': {'in_app': True, 'web_push': False},
        }, format='json')

        self.assertEqual(response.status_code, 403)
        self.assertEqual(NotificationBroadcast.objects.count(), 0)

    def test_external_target_url_is_rejected(self):
        self.client.force_authenticate(user=self.admin)
        response = self.client.post('/api/v1/communications/broadcasts/', {
            'title': 'External link test',
            'message': 'This URL should be rejected.',
            'category': NotificationCategory.GENERAL,
            'target_url': 'https://example.com',
            'audience': ['STUDENT'],
            'channels': {'in_app': True, 'web_push': False},
        }, format='json')

        self.assertEqual(response.status_code, 400)
        self.assertEqual(NotificationBroadcast.objects.count(), 0)


class PortalAnnouncementAnalyticsTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(login_id='ADMIN/PORTAL/BANNER', password='StrongPassword!123')
        admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        self.admin.roles.add(admin_role)
        self.student_user = User.objects.create_user(login_id='STUDENT/PORTAL/BANNER', password='StrongPassword!123')
        student_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STUDENT)
        self.student_user.roles.add(student_role)
        session = AcademicSession.objects.create(
            name='2026/2027', start_date=date(2026, 9, 1), end_date=date(2027, 7, 31), is_current=True,
        )
        student = Student.objects.create(user=self.student_user, first_name='Portal', last_name='Student')
        class_obj = Class.objects.create(
            name='Portal JSS 1', code='PORTAL-JSS1',
            education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        StudentEnrollment.objects.create(
            student=student, academic_session=session, class_obj=class_obj,
            enrollment_date=date(2026, 9, 1), status=StudentEnrollment.EnrollmentStatus.ENROLLED,
        )
        self.banner = PortalAnnouncementBanner.objects.create(
            created_by=self.admin, title='Portal notice', message='Please read this notice.',
            audience_mode='GROUPS', audience_roles=['STUDENT'], status='PUBLISHED',
            starts_at=timezone.now(), dismissal_policy='REMIND_LATER', remind_after_hours=6,
        )

    def test_view_is_recorded_once_and_admin_can_view_analytics(self):
        self.client.force_authenticate(user=self.student_user)
        first = self.client.get('/api/v1/communications/portal-announcements/?active_for_me=true')
        self.assertEqual(first.status_code, 200)
        self.assertEqual(len(first.data), 1)
        response = PortalAnnouncementResponse.objects.get(banner=self.banner, user=self.student_user)
        first_viewed_at = response.viewed_at
        self.assertIsNotNone(first_viewed_at)

        self.client.get('/api/v1/communications/portal-announcements/?active_for_me=true')
        response.refresh_from_db()
        self.assertEqual(response.viewed_at, first_viewed_at)

        self.client.force_authenticate(user=self.admin)
        analytics = self.client.get(f'/api/v1/communications/portal-announcements/{self.banner.pk}/analytics/')
        self.assertEqual(analytics.status_code, 200, analytics.data)
        self.assertEqual(analytics.data['eligible_count'], 1)
        self.assertEqual(analytics.data['viewed_count'], 1)
        self.assertEqual(analytics.data['not_viewed_count'], 0)

    def test_remind_later_uses_configured_interval(self):
        self.client.force_authenticate(user=self.student_user)
        response = self.client.post(f'/api/v1/communications/portal-announcements/{self.banner.pk}/dismiss/')
        self.assertEqual(response.status_code, 200, response.data)
        state = PortalAnnouncementResponse.objects.get(banner=self.banner, user=self.student_user)
        remaining = state.snoozed_until - timezone.now()
        self.assertGreater(remaining.total_seconds(), 5 * 60 * 60)
        self.assertLessEqual(remaining.total_seconds(), 6 * 60 * 60)
