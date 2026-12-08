from datetime import date
from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase
from django.urls import resolve, reverse
from rest_framework.test import APIClient, APIRequestFactory

from apps.accounts.models import Role, User
from apps.academics.models import AcademicSession, AcademicTerm, Class, ClassArm, ClassSubject, SchoolSettings, Subject
from apps.dashboard.permissions import IsParentPortalUser
from .models import Student, StudentEnrollment, StudentEnrollmentSubject, StudentGuardian, StudentPromotionLog, StudentPromotionJob
from .filters import StudentFilter
from apps.audit.models import AuditLog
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

    def test_regular_student_profile_edits_cannot_clear_historical_nullable_fields(self):
        for field in ('date_of_birth', 'gender', 'admission_date'):
            serializer = StudentSerializer(data={field: None}, partial=True)
            with self.subTest(field=field):
                self.assertFalse(serializer.is_valid())
                self.assertIn(field, serializer.errors)

    def test_historical_import_context_can_accept_blank_profile_fields(self):
        serializer = StudentSerializer(
            data={
                'first_name': 'Historical',
                'last_name': 'Student',
                'date_of_birth': None,
                'gender': None,
                'admission_date': None,
            },
            context={'historical_import': True},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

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
            'admission_date': '2026-09-01',
        }
        payload.update(overrides)
        return payload

    def test_new_admission_requires_date_of_birth_gender_and_admission_date(self):
        for field in ('date_of_birth', 'gender', 'admission_date'):
            payload = self.student_payload()
            payload.pop(field)
            serializer = StudentProvisioningSerializer(data=payload)
            with self.subTest(field=field):
                self.assertFalse(serializer.is_valid())
                self.assertIn(field, serializer.errors)

    def test_historical_student_can_be_saved_without_the_three_unavailable_profile_fields(self):
        user = User.objects.create_user(
            login_id='HISTORICAL-NULL-001',
            email='historical-null@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        student = Student.objects.create(
            user=user,
            first_name='Historical',
            last_name='Student',
            date_of_birth=None,
            gender=None,
            admission_date=None,
        )

        self.assertIsNone(student.date_of_birth)
        self.assertIsNone(student.gender)
        self.assertIsNone(student.admission_date)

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

    def test_bulk_promotion_processes_twenty_five_students_and_preserves_required_subjects(self):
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
        compulsory_subject = Subject.objects.create(
            name='Bulk Promotion Mathematics',
            code='BPM-001',
        )
        class_subject = ClassSubject.objects.create(
            academic_session=destination_session,
            class_obj=self.class_two,
            subject=compulsory_subject,
            is_compulsory=True,
        )

        students = []
        for index in range(25):
            user = User.objects.create_user(
                login_id=f'STU-BULK-PROMO-{index:03d}',
                email=f'bulk-promo-{index}@example.invalid',
                password='A-Strong-Test-Password-123',
            )
            student = Student.objects.create(
                user=user,
                first_name=f'Bulk{index:03d}',
                last_name='Promotion',
                date_of_birth=date(2012, 1, 1),
                gender='MALE',
                admission_date=date(2026, 9, 1),
            )
            StudentEnrollment.objects.create(
                student=student,
                academic_session=self.session,
                academic_term=self.term,
                class_obj=self.class_one,
                enrollment_date=date(2026, 9, 1),
            )
            students.append(student)

        serializer = StudentPromotionSerializer(data={
            'source_session': str(self.session.id),
            'source_class': str(self.class_one.id),
            'destination_session': str(destination_session.id),
            'student_ids': [str(student.id) for student in students],
            'destination_class': str(self.class_two.id),
            'destination_class_arm': str(self.arm_two.id),
            'remarks': 'Bulk promotion regression test.',
        })
        self.assertTrue(serializer.is_valid(), serializer.errors)

        promotion_log, promoted_count = serializer.save()

        self.assertEqual(promoted_count, 25)
        self.assertEqual(promotion_log.promoted_students_count, 25)
        self.assertEqual(
            StudentEnrollment.objects.filter(
                student__in=students,
                academic_session=self.session,
                status=StudentEnrollment.EnrollmentStatus.COMPLETED,
            ).count(),
            25,
        )
        destination_enrollments = StudentEnrollment.objects.filter(
            student__in=students,
            academic_session=destination_session,
        )
        self.assertEqual(destination_enrollments.count(), 25)
        self.assertTrue(destination_enrollments.filter(
            class_obj=self.class_two,
            class_arm=self.arm_two,
            academic_term=destination_term,
            enrollment_type=StudentEnrollment.EnrollmentType.PROMOTION,
            subjects_submitted=True,
            subjects_confirmed=True,
        ).count() == 25)
        self.assertEqual(
            StudentEnrollmentSubject.objects.filter(
                student_enrollment__in=destination_enrollments,
                class_subject=class_subject,
            ).count(),
            25,
        )
        self.assertEqual(
            AuditLog.objects.filter(
                metadata__operation='bulk_student_promotion',
                metadata__promotion_log_id=str(promotion_log.pk),
            ).count(),
            50,
        )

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


class StudentPromotionJobAPITests(TestCase):
    def setUp(self):
        self.client = APIClient()
        admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        self.admin = User.objects.create_user(
            login_id='ADMIN-PROMOTION-JOB-001',
            email='admin-promotion-job@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        self.admin.roles.add(admin_role)
        self.client.force_authenticate(user=self.admin)

        self.source_session = AcademicSession.objects.create(
            name='2026/2027', start_date=date(2026, 9, 1), end_date=date(2027, 7, 31),
        )
        self.destination_session = AcademicSession.objects.create(
            name='2027/2028', start_date=date(2027, 9, 1), end_date=date(2028, 7, 31),
        )
        self.source_term = AcademicTerm.objects.create(
            session=self.source_session, name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2026, 9, 1), end_date=date(2026, 12, 20),
        )
        AcademicTerm.objects.create(
            session=self.destination_session, name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2027, 9, 1), end_date=date(2027, 12, 20),
        )
        self.source_class = Class.objects.create(
            name='Promotion Source JSS 1', code='PROMO-SRC-1',
            education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.destination_class = Class.objects.create(
            name='Promotion Destination JSS 2', code='PROMO-DEST-2',
            education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.destination_arm = ClassArm.objects.create(
            class_obj=self.destination_class, name='A', capacity=100,
        )

    def create_source_students(self, count):
        students = []
        for index in range(count):
            user = User.objects.create_user(
                login_id=f'PROMO-JOB-STU-{index:04d}',
                email=f'promo-job-{index}@example.invalid',
                password='A-Strong-Test-Password-123',
            )
            student = Student.objects.create(
                user=user,
                first_name=f'Promotion{index}',
                last_name='JobStudent',
                date_of_birth=date(2012, 1, 1),
                gender='MALE',
                admission_date=date(2026, 9, 1),
            )
            StudentEnrollment.objects.create(
                student=student,
                academic_session=self.source_session,
                academic_term=self.source_term,
                class_obj=self.source_class,
                enrollment_date=date(2026, 9, 1),
            )
            students.append(student)
        return students

    def create_job(self, students):
        return self.client.post('/api/v1/students/promotion-jobs/', {
            'source_session': str(self.source_session.pk),
            'source_class': str(self.source_class.pk),
            'destination_session': str(self.destination_session.pk),
            'student_ids': [str(student.pk) for student in students],
            'destination_class': str(self.destination_class.pk),
            'destination_class_arm': str(self.destination_arm.pk),
            'remarks': 'Resumable promotion API test.',
        }, format='json')

    def process_next(self, job_id):
        return self.client.post(
            f'/api/v1/students/promotion-jobs/{job_id}/process-next/', {}, format='json'
        )

    def test_entering_senior_secondary_requires_an_explicit_track_for_each_student(self):
        students = self.create_source_students(2)
        senior_class = Class.objects.create(
            name='Promotion Destination SSS 1', code='PROMO-DEST-SSS-1',
            education_level=Class.EducationLevel.SENIOR_SECONDARY,
        )
        senior_arm = ClassArm.objects.create(class_obj=senior_class, name='Science', capacity=100)

        response = self.client.post('/api/v1/students/promotion-jobs/', {
            'source_session': str(self.source_session.pk),
            'source_class': str(self.source_class.pk),
            'destination_session': str(self.destination_session.pk),
            'student_ids': [str(student.pk) for student in students],
            'destination_class': str(senior_class.pk),
            'destination_class_arm': str(senior_arm.pk),
        }, format='json')

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('destination_track_mapping', response.data['errors'])
        self.assertEqual(StudentPromotionJob.objects.count(), 0)

    def test_per_student_destination_tracks_and_subjects_survive_batch_resume(self):
        students = self.create_source_students(11)
        senior_class = Class.objects.create(
            name='Promotion Destination SSS 1 Tracks', code='PROMO-DEST-SSS-TRACKS',
            education_level=Class.EducationLevel.SENIOR_SECONDARY,
        )
        senior_arm = ClassArm.objects.create(class_obj=senior_class, name='A', capacity=100)

        track_subject_names = {
            StudentEnrollment.AcademicTrack.SCIENCE: 'Promotion Physics',
            StudentEnrollment.AcademicTrack.ARTS: 'Promotion Literature',
            StudentEnrollment.AcademicTrack.COMMERCIAL: 'Promotion Accounting',
        }
        for track, subject_name in track_subject_names.items():
            subject = Subject.objects.create(
                name=subject_name,
                code=f'PT-{track[:3]}-001',
            )
            ClassSubject.objects.create(
                academic_session=self.destination_session,
                class_obj=senior_class,
                subject=subject,
                is_compulsory=False,
                available_tracks=[track],
                required_for_tracks=[track],
            )

        destination_tracks = {}
        expected_track_by_student = {}
        for index, student in enumerate(students):
            if index < 4:
                destination_track = StudentEnrollment.AcademicTrack.SCIENCE
            elif index < 8:
                destination_track = StudentEnrollment.AcademicTrack.ARTS
            else:
                destination_track = StudentEnrollment.AcademicTrack.COMMERCIAL
            destination_tracks[str(student.pk)] = destination_track
            expected_track_by_student[student.pk] = destination_track

        created = self.client.post('/api/v1/students/promotion-jobs/', {
            'source_session': str(self.source_session.pk),
            'source_class': str(self.source_class.pk),
            'destination_session': str(self.destination_session.pk),
            'student_ids': [str(student.pk) for student in students],
            'destination_class': str(senior_class.pk),
            'destination_class_arm': str(senior_arm.pk),
            'destination_track_mapping': destination_tracks,
            'remarks': 'JSS 3 to SSS 1 track allocation test.',
        }, format='json')

        self.assertEqual(created.status_code, 201, created.data)
        job_id = created.data['data']['job_id']
        job = StudentPromotionJob.objects.get(pk=job_id)
        self.assertEqual(job.destination_track_mapping, destination_tracks)
        self.assertEqual(created.data['data']['destination_track_counts'], {
            'ARTS': 4,
            'COMMERCIAL': 3,
            'SCIENCE': 4,
        })

        first = self.process_next(job_id)
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(first.data['data']['processed_students'], 10)
        second = self.process_next(job_id)
        self.assertEqual(second.status_code, 200, second.data)
        self.assertEqual(second.data['data']['status'], StudentPromotionJob.Status.COMPLETED)

        destination_enrollments = StudentEnrollment.objects.filter(
            student__in=students,
            academic_session=self.destination_session,
        ).select_related('student')
        self.assertEqual(destination_enrollments.count(), 11)
        for enrollment in destination_enrollments:
            expected_track = expected_track_by_student[enrollment.student_id]
            self.assertEqual(enrollment.academic_track, expected_track)
            self.assertEqual(
                set(enrollment.subject_registrations.values_list('class_subject__subject__name', flat=True)),
                {track_subject_names[expected_track]},
            )
            self.assertTrue(enrollment.subjects_submitted)
            self.assertTrue(enrollment.subjects_confirmed)

    def test_same_level_promotion_preserves_existing_track_when_no_override_is_sent(self):
        student = self.create_source_students(1)[0]
        StudentEnrollment.objects.filter(
            student=student,
            academic_session=self.source_session,
        ).update(academic_track=StudentEnrollment.AcademicTrack.SCIENCE)

        created = self.create_job([student])
        self.assertEqual(created.status_code, 201, created.data)
        completed = self.process_next(created.data['data']['job_id'])
        self.assertEqual(completed.status_code, 200, completed.data)
        destination_enrollment = StudentEnrollment.objects.get(
            student=student,
            academic_session=self.destination_session,
        )
        self.assertEqual(destination_enrollment.academic_track, StudentEnrollment.AcademicTrack.SCIENCE)

    def test_large_promotion_is_committed_in_batches_under_one_audit_log(self):
        students = self.create_source_students(25)
        created = self.create_job(students)

        self.assertEqual(created.status_code, 201, created.data)
        job_id = created.data['data']['job_id']
        job = StudentPromotionJob.objects.get(pk=job_id)
        self.assertEqual(job.status, StudentPromotionJob.Status.QUEUED)
        self.assertEqual(job.chunk_size, 10)
        self.assertEqual(job.promotion_log.promoted_students_count, 0)

        first = self.process_next(job_id)
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(first.data['data']['processed_students'], 10)
        self.assertEqual(first.data['data']['status'], StudentPromotionJob.Status.PROCESSING)
        self.assertEqual(
            StudentEnrollment.objects.filter(
                academic_session=self.destination_session,
            ).count(),
            10,
        )

        second = self.process_next(job_id)
        self.assertEqual(second.status_code, 200, second.data)
        self.assertEqual(second.data['data']['processed_students'], 20)

        third = self.process_next(job_id)
        self.assertEqual(third.status_code, 200, third.data)
        self.assertEqual(third.data['data']['processed_students'], 25)
        self.assertEqual(third.data['data']['status'], StudentPromotionJob.Status.COMPLETED)

        job.refresh_from_db()
        self.assertEqual(job.processed_students, 25)
        self.assertEqual(job.promotion_log.promoted_students_count, 25)
        self.assertEqual(
            StudentEnrollment.objects.filter(
                student__in=students,
                academic_session=self.source_session,
                status=StudentEnrollment.EnrollmentStatus.COMPLETED,
            ).count(),
            25,
        )
        self.assertEqual(
            StudentEnrollment.objects.filter(
                student__in=students,
                academic_session=self.destination_session,
                enrollment_type=StudentEnrollment.EnrollmentType.PROMOTION,
            ).count(),
            25,
        )
        self.assertEqual(
            AuditLog.objects.filter(
                metadata__operation='bulk_student_promotion',
                metadata__promotion_log_id=str(job.promotion_log_id),
            ).count(),
            50,
        )

        # Replaying a completed job is idempotent and cannot create duplicates.
        replay = self.process_next(job_id)
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(
            StudentEnrollment.objects.filter(academic_session=self.destination_session).count(),
            25,
        )

    def test_failed_chunk_can_resume_without_reprocessing_committed_students(self):
        students = self.create_source_students(11)
        created = self.create_job(students)
        self.assertEqual(created.status_code, 201, created.data)
        job_id = created.data['data']['job_id']

        first = self.process_next(job_id)
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(first.data['data']['processed_students'], 10)

        Student.objects.filter(pk=students[-1].pk).update(status=Student.StatusChoices.INACTIVE)
        failed = self.process_next(job_id)
        self.assertEqual(failed.status_code, 400, failed.data)
        self.assertEqual(failed.data['data']['status'], StudentPromotionJob.Status.FAILED)
        self.assertEqual(failed.data['data']['processed_students'], 10)
        self.assertEqual(
            StudentEnrollment.objects.filter(academic_session=self.destination_session).count(),
            10,
        )

        Student.objects.filter(pk=students[-1].pk).update(status=Student.StatusChoices.ACTIVE)
        resumed = self.process_next(job_id)
        self.assertEqual(resumed.status_code, 200, resumed.data)
        self.assertEqual(resumed.data['data']['status'], StudentPromotionJob.Status.COMPLETED)
        self.assertEqual(resumed.data['data']['processed_students'], 11)
        self.assertEqual(
            StudentEnrollment.objects.filter(academic_session=self.destination_session).count(),
            11,
        )


class StudentDirectoryEnrollmentFilterTests(TestCase):
    """Directory filters must match one exact session-bound enrollment."""

    def setUp(self):
        self.previous_session = AcademicSession.objects.create(
            name='2025/2026',
            start_date=date(2025, 9, 1),
            end_date=date(2026, 7, 31),
        )
        self.selected_session = AcademicSession.objects.create(
            name='2026/2027',
            start_date=date(2026, 9, 1),
            end_date=date(2027, 7, 31),
        )
        self.ss1 = Class.objects.create(
            name='SS1',
            code='SS1',
            education_level=Class.EducationLevel.SENIOR_SECONDARY,
        )
        self.ss2 = Class.objects.create(
            name='SS2',
            code='SS2',
            education_level=Class.EducationLevel.SENIOR_SECONDARY,
        )
        self.ss1_science = ClassArm.objects.create(
            class_obj=self.ss1,
            name='Science',
            code='SCI',
        )
        self.ss2_science = ClassArm.objects.create(
            class_obj=self.ss2,
            name='Science',
            code='SCI',
        )

        self.promoted_student = self.create_student(
            'DIR-PROMOTED-001',
            'Promoted',
        )
        StudentEnrollment.objects.create(
            student=self.promoted_student,
            academic_session=self.previous_session,
            class_obj=self.ss1,
            class_arm=self.ss1_science,
            enrollment_date=date(2025, 9, 1),
            status=StudentEnrollment.EnrollmentStatus.COMPLETED,
            academic_track=StudentEnrollment.AcademicTrack.SCIENCE,
        )
        StudentEnrollment.objects.create(
            student=self.promoted_student,
            academic_session=self.selected_session,
            class_obj=self.ss2,
            class_arm=self.ss2_science,
            enrollment_date=date(2026, 9, 1),
            status=StudentEnrollment.EnrollmentStatus.ENROLLED,
            academic_track=StudentEnrollment.AcademicTrack.SCIENCE,
        )

        self.correct_student = self.create_student(
            'DIR-CORRECT-001',
            'Correct',
        )
        StudentEnrollment.objects.create(
            student=self.correct_student,
            academic_session=self.selected_session,
            class_obj=self.ss1,
            class_arm=self.ss1_science,
            # The session foreign key, not this date field or the student's
            # original admission year, determines which session owns the row.
            enrollment_date=date(2025, 9, 1),
            status=StudentEnrollment.EnrollmentStatus.ENROLLED,
            academic_track=StudentEnrollment.AcademicTrack.SCIENCE,
        )

    @staticmethod
    def create_student(login_id, first_name):
        user = User.objects.create_user(
            login_id=login_id,
            email=f'{login_id.lower()}@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        return Student.objects.create(
            user=user,
            first_name=first_name,
            last_name='Directory',
            date_of_birth=date(2010, 1, 1),
            gender=Student.GenderChoices.MALE,
            admission_date=date(2025, 9, 1),
        )

    def test_session_class_arm_and_track_must_match_the_same_enrollment(self):
        student_ids = list(
            StudentFilter(
                data={
                    'session_id': str(self.selected_session.pk),
                    'class_id': str(self.ss1.pk),
                    'class_arm': str(self.ss1_science.pk),
                    'academic_track': StudentEnrollment.AcademicTrack.SCIENCE,
                },
                queryset=Student.objects.all(),
            ).qs.values_list('pk', flat=True)
        )

        self.assertEqual(student_ids, [self.correct_student.pk])
        self.assertNotIn(self.promoted_student.pk, student_ids)

    def test_session_filter_does_not_depend_on_admission_or_enrollment_date_year(self):
        student_ids = list(
            StudentFilter(
                data={'session_id': str(self.selected_session.pk)},
                queryset=Student.objects.all(),
            ).qs.values_list('pk', flat=True)
        )

        self.assertCountEqual(
            student_ids,
            [self.promoted_student.pk, self.correct_student.pk],
        )


class StudentEnrollmentDeletionTests(TestCase):
    """Only SUPER_ADMIN may remove an enrollment, and academic history is protected."""

    def setUp(self):
        self.super_admin_role, _ = Role.objects.get_or_create(
            name=Role.RoleChoices.SUPER_ADMIN,
        )
        self.admin_role, _ = Role.objects.get_or_create(
            name=Role.RoleChoices.ADMIN,
        )
        student_role, _ = Role.objects.get_or_create(
            name=Role.RoleChoices.STUDENT,
        )

        self.super_admin = User.objects.create_user(
            login_id='SUPER-ENROLL-DELETE-001',
            email='super-enroll-delete@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        self.super_admin.roles.add(self.super_admin_role)

        self.admin = User.objects.create_user(
            login_id='ADMIN-ENROLL-DELETE-001',
            email='admin-enroll-delete@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        self.admin.roles.add(self.admin_role)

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
        self.class_obj = Class.objects.create(
            name='SS1',
            code='SS1-ENR-DEL',
            education_level=Class.EducationLevel.SENIOR_SECONDARY,
        )
        self.subject = Subject.objects.create(
            name='Enrollment Deletion Mathematics',
            code='ENR-DEL-MTH',
        )
        ClassSubject.objects.create(
            academic_session=self.session,
            class_obj=self.class_obj,
            subject=self.subject,
            is_compulsory=True,
        )

        student_user = User.objects.create_user(
            login_id='STU-ENROLL-DELETE-001',
            email='student-enroll-delete@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        student_user.roles.add(student_role)
        self.student = Student.objects.create(
            user=student_user,
            first_name='Enrollment',
            last_name='Deletion',
            date_of_birth=date(2010, 1, 1),
            gender=Student.GenderChoices.FEMALE,
            admission_date=date(2026, 9, 1),
        )
        self.enrollment = StudentEnrollment.objects.create(
            student=self.student,
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_obj,
            enrollment_date=date(2026, 9, 1),
            status=StudentEnrollment.EnrollmentStatus.ENROLLED,
            enrollment_type=StudentEnrollment.EnrollmentType.NEW_ADMISSION,
            academic_track=StudentEnrollment.AcademicTrack.GENERAL,
        )
        self.url = reverse(
            'students:student-enrollment-detail',
            kwargs={'pk': self.enrollment.pk},
        )
        self.client = APIClient()

    def test_super_admin_can_delete_enrollment_without_academic_history(self):
        registration_ids = list(
            StudentEnrollmentSubject.objects.filter(
                student_enrollment=self.enrollment,
            ).values_list('pk', flat=True)
        )
        self.assertTrue(registration_ids, 'The fixture should create the compulsory subject registration.')

        self.client.force_authenticate(user=self.super_admin)
        response = self.client.delete(self.url)

        self.assertEqual(response.status_code, 204)
        self.assertFalse(
            StudentEnrollment.objects.filter(pk=self.enrollment.pk).exists()
        )
        self.assertFalse(
            StudentEnrollmentSubject.objects.filter(pk__in=registration_ids).exists()
        )
        self.assertTrue(Student.objects.filter(pk=self.student.pk).exists())
        self.assertTrue(
            AuditLog.objects.filter(
                action='DELETE',
                category='STUDENTS',
                object_id=str(self.enrollment.pk),
            ).exists()
        )

    def test_admin_cannot_delete_enrollment(self):
        self.client.force_authenticate(user=self.admin)
        response = self.client.delete(self.url)

        self.assertEqual(response.status_code, 403)
        self.assertTrue(
            StudentEnrollment.objects.filter(pk=self.enrollment.pk).exists()
        )

    def test_super_admin_cannot_delete_enrollment_with_subject_results(self):
        from apps.examinations.models import StudentResult

        result = StudentResult.objects.create(
            student_enrollment=self.enrollment,
            academic_term=self.term,
            subject=self.subject,
        )

        self.client.force_authenticate(user=self.super_admin)
        response = self.client.delete(self.url)

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.data['code'],
            'ENROLLMENT_HAS_ACADEMIC_RECORDS',
        )
        self.assertEqual(response.data['protected_records']['subject_results'], 1)
        self.assertTrue(
            StudentEnrollment.objects.filter(pk=self.enrollment.pk).exists()
        )
        self.assertTrue(StudentResult.objects.filter(pk=result.pk).exists())
