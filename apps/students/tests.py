from datetime import date
from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from unittest.mock import patch
from django.urls import resolve, reverse
from rest_framework.test import APIClient, APIRequestFactory

from apps.accounts.models import Role, User
from apps.academics.models import AcademicSession, AcademicTerm, Class, ClassArm, ClassSubject, SchoolSettings, Subject
from apps.dashboard.permissions import IsParentPortalUser
from .models import Student, StudentEnrollment, StudentGuardian, StudentPromotionLog
from .permissions import IsStudentAdminOrAuthorizedStaff
from .serializers import StudentPromotionSerializer, StudentProvisioningSerializer, StudentReadSerializer, StudentSerializer


class FakeRoleQuerySet:
    def __init__(self, role_names):
        self.role_names = set(role_names)

    def filter(self, name__in=None, name=None):
        if name is not None:
            return FakeRoleQuerySet(self.role_names.intersection({name}))
        if name__in is not None:
            return FakeRoleQuerySet(self.role_names.intersection(set(name__in)))
        return FakeRoleQuerySet(self.role_names)

    def exists(self):
        return bool(self.role_names)


class StudentRecordPermissionTests(SimpleTestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.permission = IsStudentAdminOrAuthorizedStaff()
        self.view = SimpleNamespace()

    def make_user(self, *roles, is_superuser=False):
        return SimpleNamespace(
            is_authenticated=True,
            is_superuser=is_superuser,
            roles=FakeRoleQuerySet(roles),
        )

    def test_student_can_read_but_cannot_create_student_records(self):
        user = self.make_user('STUDENT')
        get_request = self.factory.get('/api/v1/students/')
        get_request.user = user
        post_request = self.factory.post('/api/v1/students/', {})
        post_request.user = user

        self.assertTrue(self.permission.has_permission(get_request, self.view))
        self.assertFalse(self.permission.has_permission(post_request, self.view))

    def test_parent_cannot_update_a_linked_student_record(self):
        user = self.make_user('PARENT')
        request = self.factory.patch('/api/v1/students/example-id/', {})
        request.user = user

        self.assertFalse(self.permission.has_permission(request, self.view))

    def test_only_administrators_retain_write_access(self):
        for role in ('ADMIN', 'SUPER_ADMIN'):
            user = self.make_user(role)
            request = self.factory.post('/api/v1/students/', {})
            request.user = user
            with self.subTest(role=role):
                self.assertTrue(self.permission.has_permission(request, self.view))

    def test_staff_are_read_only_through_the_student_api(self):
        user = self.make_user('STAFF')
        get_request = self.factory.get('/api/v1/students/')
        get_request.user = user
        patch_request = self.factory.patch('/api/v1/students/example-id/', {})
        patch_request.user = user

        self.assertTrue(self.permission.has_permission(get_request, self.view))
        self.assertFalse(self.permission.has_permission(patch_request, self.view))

    def test_non_admin_student_serializer_does_not_expose_administrative_notes(self):
        self.assertNotIn('administrative_notes', StudentReadSerializer().fields)
        self.assertIn('administrative_notes', StudentSerializer().fields)

    def test_parent_portal_requires_explicit_parent_role(self):
        permission = IsParentPortalUser()
        parent_user = self.make_user('PARENT')
        unrelated_user = self.make_user('STUDENT')
        request = self.factory.get('/api/v1/profile/parent/me/')

        request.user = parent_user
        self.assertTrue(permission.has_permission(request, self.view))
        request.user = unrelated_user
        self.assertFalse(permission.has_permission(request, self.view))


class StudentAndAuditRouteTests(SimpleTestCase):
    def test_documents_route_is_not_shadowed_by_student_detail_route(self):
        match = resolve('/api/v1/students/documents/')
        self.assertEqual(match.view_name, 'students:student-document-list')
        self.assertEqual(reverse('students:student-document-list'), '/api/v1/students/documents/')

    def test_audit_routes_are_included_in_the_main_url_configuration(self):
        match = resolve('/api/v1/audit/logs/')
        self.assertEqual(match.view_name, 'audit:audit-log-list')
        self.assertEqual(reverse('audit:audit-log-list'), '/api/v1/audit/logs/')


class StudentProvisioningValidationTests(TestCase):
    def setUp(self):
        Role.objects.get_or_create(name=Role.RoleChoices.STUDENT)
        self.session = AcademicSession.objects.create(
            name='2026/2027',
            start_date=date(2026, 9, 1),
            end_date=date(2027, 7, 31),
        )
        self.term = AcademicTerm.objects.create(
            session=self.session,
            name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 12, 20),
        )
        self.class_one = Class.objects.create(
            name='JSS 1', code='JSS1', education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.class_two = Class.objects.create(
            name='JSS 2', code='JSS2', education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.arm_two = ClassArm.objects.create(class_obj=self.class_two, name='A')
        SchoolSettings.objects.create(
            school_name='MIIC Test School',
            school_code='MIIC-TEST',
            current_session=self.session,
            current_term=self.term,
        )

    def student_payload(self, **overrides):
        payload = {
            'first_name': 'Test',
            'last_name': 'Student',
            'date_of_birth': '2012-01-01',
            'gender': 'FEMALE',
        }
        payload.update(overrides)
        return payload

    def test_initial_enrollment_rejects_class_arm_from_another_class(self):
        serializer = StudentProvisioningSerializer(data=self.student_payload(enrollment={
            'class_obj': str(self.class_one.id),
            'class_arm': str(self.arm_two.id),
        }))

        self.assertFalse(serializer.is_valid())
        self.assertIn('enrollment', serializer.errors)

    def test_initial_enrollment_rejects_current_term_from_another_session(self):
        other_session = AcademicSession.objects.create(
            name='2027/2028',
            start_date=date(2027, 9, 1),
            end_date=date(2028, 7, 31),
        )
        other_term = AcademicTerm.objects.create(
            session=other_session,
            name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2027, 9, 1),
            end_date=date(2027, 12, 20),
        )
        SchoolSettings.objects.filter(pk=SchoolSettings.objects.first().pk).update(current_term=other_term)
        serializer = StudentProvisioningSerializer(data=self.student_payload(enrollment={
            'class_obj': str(self.class_one.id),
        }))

        self.assertFalse(serializer.is_valid())
        self.assertIn('enrollment', serializer.errors)

    def test_guardian_must_have_active_parent_role(self):
        unrelated_user = User.objects.create_user(
            login_id='USR-TEST-001',
            email='unrelated@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        serializer = StudentProvisioningSerializer(data=self.student_payload(guardians=[{
            'guardian': str(unrelated_user.id),
            'relationship_type': StudentGuardian.RelationshipChoices.FATHER,
        }]))

        self.assertFalse(serializer.is_valid())
        self.assertIn('guardians', serializer.errors)

    def test_valid_student_provisioning_creates_consistent_enrollment_and_guardian_link(self):
        parent_user = User.objects.create_user(
            login_id='PAR-TEST-001',
            email='parent@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        parent_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.PARENT)
        parent_user.roles.add(parent_role)
        class_one_arm = ClassArm.objects.create(class_obj=self.class_one, name='A')

        serializer = StudentProvisioningSerializer(data=self.student_payload(
            email='new-student@example.invalid',
            enrollment={
                'class_obj': str(self.class_one.id),
                'class_arm': str(class_one_arm.id),
            },
            guardians=[{
                'guardian': str(parent_user.id),
                'relationship_type': StudentGuardian.RelationshipChoices.MOTHER,
                'is_primary': True,
            }],
        ))

        self.assertTrue(serializer.is_valid(), serializer.errors)
        student, temporary_password = serializer.save()
        enrollment = StudentEnrollment.objects.get(student=student, academic_session=self.session)
        self.assertEqual(temporary_password, student.user.login_id)
        self.assertTrue(student.user.check_password(student.user.login_id))
        self.assertTrue(student.user.must_change_password)
        guardian_link = StudentGuardian.objects.get(student=student, guardian=parent_user)

        self.assertEqual(enrollment.class_obj, self.class_one)
        self.assertEqual(enrollment.class_arm, class_one_arm)
        self.assertEqual(enrollment.academic_term, self.term)
        self.assertTrue(guardian_link.is_primary)

    def test_initial_enrollment_rejects_a_full_class_arm(self):
        class_one_arm = ClassArm.objects.create(class_obj=self.class_one, name='A', capacity=1)
        existing_user = User.objects.create_user(
            login_id='STU-FULL-001',
            email='full-arm-student@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        existing_student = Student.objects.create(
            user=existing_user,
            first_name='Existing',
            last_name='Student',
            date_of_birth=date(2012, 1, 1),
            gender='FEMALE',
            admission_date=date(2026, 9, 1),
        )
        StudentEnrollment.objects.create(
            student=existing_student,
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_one,
            class_arm=class_one_arm,
            enrollment_date=date(2026, 9, 1),
        )

        serializer = StudentProvisioningSerializer(data=self.student_payload(enrollment={
            'class_obj': str(self.class_one.id),
            'class_arm': str(class_one_arm.id),
        }))

        self.assertFalse(serializer.is_valid())
        self.assertIn('enrollment', serializer.errors)

    def test_promotion_validates_and_creates_consistent_destination_enrollment(self):
        destination_session = AcademicSession.objects.create(
            name='2027/2028',
            start_date=date(2027, 9, 1),
            end_date=date(2028, 7, 31),
        )
        destination_term = AcademicTerm.objects.create(
            session=destination_session,
            name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2027, 9, 1),
            end_date=date(2027, 12, 20),
        )
        student_user = User.objects.create_user(
            login_id='STU-PROMO-001',
            email='promotion-student@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        student = Student.objects.create(
            user=student_user,
            first_name='Promotion',
            last_name='Student',
            date_of_birth=date(2012, 1, 1),
            gender='MALE',
            admission_date=date(2026, 9, 1),
        )
        source_enrollment = StudentEnrollment.objects.create(
            student=student,
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_one,
            enrollment_date=date(2026, 9, 1),
        )

        serializer = StudentPromotionSerializer(data={
            'source_session': str(self.session.id),
            'destination_session': str(destination_session.id),
            'student_ids': [str(student.id)],
            'destination_class': str(self.class_two.id),
            'destination_class_arm': str(self.arm_two.id),
        })

        self.assertTrue(serializer.is_valid(), serializer.errors)
        promotion_log, promoted_count = serializer.save()
        source_enrollment.refresh_from_db()
        destination_enrollment = StudentEnrollment.objects.get(
            student=student,
            academic_session=destination_session,
        )

        self.assertEqual(promoted_count, 1)
        self.assertEqual(promotion_log.promoted_students_count, 1)
        self.assertEqual(source_enrollment.status, StudentEnrollment.EnrollmentStatus.COMPLETED)
        self.assertEqual(destination_enrollment.class_obj, self.class_two)
        self.assertEqual(destination_enrollment.class_arm, self.arm_two)
        self.assertEqual(destination_enrollment.academic_term, destination_term)

    def test_promotion_rejects_class_arm_from_another_destination_class(self):
        destination_session = AcademicSession.objects.create(
            name='2027/2028',
            start_date=date(2027, 9, 1),
            end_date=date(2028, 7, 31),
        )
        student_user = User.objects.create_user(
            login_id='STU-X-001',
            email='student-x@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        student = Student.objects.create(
            user=student_user,
            first_name='Test',
            last_name='Student',
            date_of_birth=date(2012, 1, 1),
            gender='MALE',
            admission_date=date(2026, 9, 1),
        )
        serializer = StudentPromotionSerializer(data={
            'source_session': str(self.session.id),
            'destination_session': str(destination_session.id),
            'student_ids': [str(student.id)],
            'destination_class': str(self.class_one.id),
            'destination_class_arm': str(self.arm_two.id),
        })

        self.assertFalse(serializer.is_valid())
        self.assertIn('destination_class_arm', serializer.errors)

    def test_promotion_rejects_destination_arm_without_enough_capacity(self):
        destination_session = AcademicSession.objects.create(
            name='2027/2028',
            start_date=date(2027, 9, 1),
            end_date=date(2028, 7, 31),
        )
        destination_term = AcademicTerm.objects.create(
            session=destination_session,
            name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2027, 9, 1),
            end_date=date(2027, 12, 20),
        )
        self.arm_two.capacity = 1
        self.arm_two.save()

        existing_user = User.objects.create_user(
            login_id='STU-DEST-FULL-001',
            email='destination-full@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        existing_student = Student.objects.create(
            user=existing_user,
            first_name='Existing',
            last_name='Destination',
            date_of_birth=date(2012, 1, 1),
            gender='FEMALE',
            admission_date=date(2027, 9, 1),
        )
        StudentEnrollment.objects.create(
            student=existing_student,
            academic_session=destination_session,
            academic_term=destination_term,
            class_obj=self.class_two,
            class_arm=self.arm_two,
            enrollment_date=date(2027, 9, 1),
        )

        source_user = User.objects.create_user(
            login_id='STU-PROMO-FULL-001',
            email='promotion-full@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        source_student = Student.objects.create(
            user=source_user,
            first_name='Source',
            last_name='Student',
            date_of_birth=date(2012, 1, 1),
            gender='MALE',
            admission_date=date(2026, 9, 1),
        )
        StudentEnrollment.objects.create(
            student=source_student,
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_one,
            enrollment_date=date(2026, 9, 1),
        )

        serializer = StudentPromotionSerializer(data={
            'source_session': str(self.session.id),
            'destination_session': str(destination_session.id),
            'student_ids': [str(source_student.id)],
            'destination_class': str(self.class_two.id),
            'destination_class_arm': str(self.arm_two.id),
        })

        self.assertFalse(serializer.is_valid())
        self.assertIn('destination_class_arm', serializer.errors)


class StudentAPIContractTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        self.admin = User.objects.create_user(
            login_id='ADMIN-STUDENT-API-001',
            email='admin-student-api@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        self.admin.roles.add(admin_role)
        self.client.force_authenticate(user=self.admin)

    def test_generic_student_post_returns_method_not_allowed(self):
        response = self.client.post('/api/v1/students/', {}, format='json')

        self.assertEqual(response.status_code, 405)
        self.assertIn('students/provision/', response.data['detail'])

    def test_student_delete_is_blocked_to_preserve_student_history(self):
        student_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STUDENT)
        user = User.objects.create_user(
            login_id='STU-DELETE-GUARD-001',
            email='delete-student-guard@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        user.roles.add(student_role)
        student = Student.objects.create(
            user=user,
            first_name='Protected',
            last_name='Student',
            date_of_birth=date(2012, 1, 1),
            gender='FEMALE',
            admission_date=date(2026, 9, 1),
        )

        response = self.client.delete(f'/api/v1/students/{student.id}/')

        self.assertEqual(response.status_code, 409)
        self.assertTrue(Student.objects.filter(pk=student.pk).exists())
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertTrue(user.roles.filter(name=Role.RoleChoices.STUDENT).exists())


class BulkSubjectApprovalRegressionTests(TestCase):
    """Regression coverage for PostgreSQL row locking in bulk approvals."""

    def setUp(self):
        self.client = APIClient()
        admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        self.admin = User.objects.create_user(
            login_id='ADMIN-BULK-APPROVAL-001',
            email='admin-bulk-approval@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        self.admin.roles.add(admin_role)
        self.client.force_authenticate(user=self.admin)

        self.session = AcademicSession.objects.create(
            name='2026/2027 Bulk Approval',
            start_date=date(2026, 9, 1),
            end_date=date(2027, 7, 31),
        )
        self.term = AcademicTerm.objects.create(
            session=self.session,
            name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 12, 20),
        )
        self.school_class = Class.objects.create(
            name='JSS 1 Bulk Approval',
            code='JSS1-BA',
            education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        subject = Subject.objects.create(name='Mathematics Bulk Approval', code='MTH-BA')
        self.class_subject = ClassSubject.objects.create(
            class_obj=self.school_class,
            subject=subject,
            is_compulsory=True,
        )

    def make_pending_enrollment(self, suffix):
        student_user = User.objects.create_user(
            login_id=f'STU-BULK-APPROVAL-{suffix}',
            email=f'student-bulk-approval-{suffix}@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        student = Student.objects.create(
            user=student_user,
            first_name='Bulk',
            last_name=f'Student {suffix}',
            date_of_birth=date(2012, 1, 1),
            gender=Student.GenderChoices.FEMALE,
            admission_date=date(2026, 9, 1),
        )
        enrollment = StudentEnrollment.objects.create(
            student=student,
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.school_class,
            enrollment_date=date(2026, 9, 1),
            academic_track=StudentEnrollment.AcademicTrack.GENERAL,
        )
        StudentEnrollment.objects.filter(pk=enrollment.pk).update(
            subjects_submitted=True,
            subjects_submitted_at=timezone.now(),
            subjects_confirmed=False,
        )
        enrollment.refresh_from_db()
        return enrollment

    @patch('apps.audit.services.log_audit_event')
    def test_bulk_approval_locks_only_enrolment_rows_and_keeps_invalid_rows_pending(self, _audit_log):
        valid_enrollment = self.make_pending_enrollment('VALID')
        invalid_enrollment = self.make_pending_enrollment('INVALID')
        invalid_enrollment.subject_registrations.all().delete()

        response = self.client.post(
            '/api/v1/students/enrollments/bulk-confirm-subjects/',
            {'academic_session': str(self.session.id)},
            format='json',
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['confirmed_count'], 1)
        self.assertEqual(response.data['exception_count'], 1)
        self.assertEqual(response.data['confirmed_enrollment_ids'], [str(valid_enrollment.id)])

        valid_enrollment.refresh_from_db()
        invalid_enrollment.refresh_from_db()
        self.assertTrue(valid_enrollment.subjects_confirmed)
        self.assertTrue(invalid_enrollment.subjects_submitted)
        self.assertFalse(invalid_enrollment.subjects_confirmed)
