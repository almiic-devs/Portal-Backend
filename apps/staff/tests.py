import json
from datetime import date
from io import BytesIO
from types import SimpleNamespace

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.exceptions import ValidationError as DjangoValidationError
from django.test import SimpleTestCase, TestCase
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate
from PIL import Image

from apps.accounts.models import Role, User
from apps.accounts.serializers import UserSerializer
from apps.academics.models import AcademicSession, AcademicTerm, Class, ClassArm, ClassSubject, SchoolSettings, Subject
from .models import Department, Designation, Staff, StaffEmployment, TeacherAssignment
from .serializers import (
    StaffProvisioningSerializer,
    StaffReadSerializer,
    StaffSerializer,
    TeacherAssignmentSerializer,
)
from .views import IsStaffAdminOrReadOnly, TeacherAssignmentViewSet
from apps.students.models import Student, StudentEnrollment, StudentGuardian


class FakeRoleQuerySet:
    def __init__(self, role_names):
        self.role_names = set(role_names)

    def filter(self, name__in=None):
        return FakeRoleQuerySet(self.role_names.intersection(set(name__in or [])))

    def exists(self):
        return bool(self.role_names)


class StaffEndpointPermissionTests(SimpleTestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.permission = IsStaffAdminOrReadOnly()
        self.view = SimpleNamespace()

    def make_user(self, *roles, is_superuser=False):
        return SimpleNamespace(
            is_authenticated=True,
            is_superuser=is_superuser,
            roles=FakeRoleQuerySet(roles),
        )

    def test_staff_can_read_but_cannot_write_through_admin_staff_endpoint(self):
        user = self.make_user('STAFF')
        get_request = self.factory.get('/api/v1/staff/')
        get_request.user = user
        patch_request = self.factory.patch('/api/v1/staff/example-id/', {})
        patch_request.user = user

        self.assertTrue(self.permission.has_permission(get_request, self.view))
        self.assertFalse(self.permission.has_permission(patch_request, self.view))

    def test_admin_can_write_staff_records(self):
        user = self.make_user('ADMIN')
        request = self.factory.patch('/api/v1/staff/example-id/', {})
        request.user = user

        self.assertTrue(self.permission.has_permission(request, self.view))

    def test_staff_read_serializer_does_not_expose_administrative_notes(self):
        self.assertNotIn('administrative_notes', StaffReadSerializer().fields)
        self.assertIn('administrative_notes', StaffSerializer().fields)

class TeacherAssignmentValidationTests(TestCase):
    def setUp(self):
        self.session = AcademicSession.objects.create(
            name='2026/2027',
            start_date=date(2026, 9, 1),
            end_date=date(2027, 7, 31),
        )
        self.class_one = Class.objects.create(
            name='JSS 1', code='JSS1', education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.class_two = Class.objects.create(
            name='JSS 2', code='JSS2', education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.arm_two = ClassArm.objects.create(class_obj=self.class_two, name='A')
        self.subject = Subject.objects.create(name='Mathematics', code='MTH')
        ClassSubject.objects.create(class_obj=self.class_one, subject=self.subject, is_active=True)
        self.user = User.objects.create_user(
            login_id='STF-ASSIGN-001',
            email='assignment-teacher@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        self.staff = Staff.objects.create(
            user=self.user,
            first_name='Assignment',
            last_name='Teacher',
            gender='FEMALE',
        )

    def assignment_payload(self, **overrides):
        payload = {
            'staff': str(self.staff.id),
            'academic_session': str(self.session.id),
            'class_obj': str(self.class_one.id),
            'subject': str(self.subject.id),
            'assignment_type': TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
        }
        payload.update(overrides)
        return payload

    def test_subject_teacher_assignment_is_validated_against_its_own_session_curriculum(self):
        next_session = AcademicSession.objects.create(
            name='2027/2028',
            start_date=date(2027, 9, 1),
            end_date=date(2028, 7, 31),
        )

        with self.assertRaises(DjangoValidationError):
            TeacherAssignment.objects.create(
                staff=self.staff,
                academic_session=next_session,
                class_obj=self.class_one,
                subject=self.subject,
                assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
            )

        ClassSubject.objects.create(
            academic_session=next_session,
            class_obj=self.class_one,
            subject=self.subject,
            is_active=True,
        )
        assignment = TeacherAssignment.objects.create(
            staff=self.staff,
            academic_session=next_session,
            class_obj=self.class_one,
            subject=self.subject,
            assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
        )
        self.assertEqual(assignment.academic_session_id, next_session.id)

    def test_class_teacher_endpoint_returns_only_scoped_active_class_teachers(self):
        admin = User.objects.create_user(
            login_id='ADMIN-CLASS-TEACHER-001',
            email='admin-class-teacher@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        admin_role, _ = Role.objects.get_or_create(
            name=Role.RoleChoices.ADMIN,
            defaults={'description': 'Administrator'},
        )
        admin.roles.add(admin_role)

        class_teacher = TeacherAssignment.objects.create(
            staff=self.staff,
            academic_session=self.session,
            class_obj=self.class_one,
            class_arm=None,
            subject=None,
            assignment_type=TeacherAssignment.AssignmentType.CLASS_TEACHER,
            is_class_teacher=True,
            is_active=True,
        )
        # A normal subject-teacher row for the same class must not leak into
        # the compact class-teacher response.
        TeacherAssignment.objects.create(
            staff=self.staff,
            academic_session=self.session,
            class_obj=self.class_one,
            subject=self.subject,
            assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
            is_class_teacher=False,
            is_active=True,
        )
        TeacherAssignment.objects.create(
            staff=self.staff,
            academic_session=self.session,
            class_obj=self.class_two,
            class_arm=self.arm_two,
            subject=None,
            assignment_type=TeacherAssignment.AssignmentType.CLASS_TEACHER,
            is_class_teacher=True,
            is_active=True,
        )

        request = APIRequestFactory().get(
            '/api/v1/staff/assignments/class-teachers/',
            {'class_obj': str(self.class_one.id), 'academic_session': str(self.session.id)},
        )
        force_authenticate(request, user=admin)
        response = TeacherAssignmentViewSet.as_view({'get': 'class_teachers'})(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['id'], str(class_teacher.id))
        self.assertEqual(response.data[0]['staff_login_id'], self.user.login_id)

    def test_class_teacher_endpoint_requires_class_and_session(self):
        admin = User.objects.create_user(
            login_id='ADMIN-CLASS-TEACHER-002',
            email='admin-class-teacher-2@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        admin_role, _ = Role.objects.get_or_create(
            name=Role.RoleChoices.ADMIN,
            defaults={'description': 'Administrator'},
        )
        admin.roles.add(admin_role)

        request = APIRequestFactory().get('/api/v1/staff/assignments/class-teachers/')
        force_authenticate(request, user=admin)
        response = TeacherAssignmentViewSet.as_view({'get': 'class_teachers'})(request)

        self.assertEqual(response.status_code, 400)

    def test_assignment_rejects_class_arm_from_another_class(self):
        serializer = TeacherAssignmentSerializer(data=self.assignment_payload(class_arm=str(self.arm_two.id)))

        self.assertFalse(serializer.is_valid())
        self.assertTrue(serializer.errors)

    def test_subject_teacher_assignment_requires_a_subject(self):
        serializer = TeacherAssignmentSerializer(data=self.assignment_payload(subject=None))

        self.assertFalse(serializer.is_valid())
        self.assertIn('subject', serializer.errors)

    def test_valid_assignment_saves_resolved_model_relations(self):
        serializer = TeacherAssignmentSerializer(data=self.assignment_payload())

        self.assertTrue(serializer.is_valid(), serializer.errors)
        assignment = serializer.save()
        self.assertEqual(assignment.staff, self.staff)
        self.assertEqual(assignment.academic_session, self.session)
        self.assertEqual(assignment.class_obj, self.class_one)
        self.assertEqual(assignment.subject, self.subject)

    def test_assignment_read_payload_includes_relation_ids_for_staff_score_entry(self):
        serializer = TeacherAssignmentSerializer(data=self.assignment_payload())
        self.assertTrue(serializer.is_valid(), serializer.errors)
        assignment = serializer.save()

        payload = TeacherAssignmentSerializer(assignment).data

        self.assertEqual(payload['academic_session'], str(self.session.id))
        self.assertEqual(payload['class_obj'], str(self.class_one.id))
        self.assertEqual(payload['subject'], str(self.subject.id))
        self.assertIsNone(payload['class_arm'])
        self.assertEqual(payload['academic_session_details']['id'], str(self.session.id))
        self.assertEqual(payload['class_details']['id'], str(self.class_one.id))
        self.assertEqual(payload['subject_details']['id'], str(self.subject.id))

    def test_duplicate_active_assignment_for_same_staff_and_scope_is_rejected(self):
        first = TeacherAssignmentSerializer(data=self.assignment_payload())
        self.assertTrue(first.is_valid(), first.errors)
        first.save()

        duplicate = TeacherAssignmentSerializer(data=self.assignment_payload())
        self.assertFalse(duplicate.is_valid())
        self.assertTrue(duplicate.errors)

    def test_save_rechecks_duplicate_after_two_requests_validate_concurrently(self):
        # Both serializers validate before either row is persisted. The model
        # save path must re-check under the class-row lock so the second write
        # cannot slip through a race between serializer validation and save.
        first = TeacherAssignmentSerializer(data=self.assignment_payload())
        second = TeacherAssignmentSerializer(data=self.assignment_payload())
        self.assertTrue(first.is_valid(), first.errors)
        self.assertTrue(second.is_valid(), second.errors)

        first.save()
        with self.assertRaises(DjangoValidationError):
            second.save()

    def test_save_rechecks_class_teacher_conflict_after_validation(self):
        payload = self.assignment_payload(
            subject=None,
            assignment_type=TeacherAssignment.AssignmentType.CLASS_TEACHER,
            is_class_teacher=True,
        )
        first = TeacherAssignmentSerializer(data=payload)
        second = TeacherAssignmentSerializer(data=payload)
        self.assertTrue(first.is_valid(), first.errors)
        self.assertTrue(second.is_valid(), second.errors)

        first.save()
        with self.assertRaises(DjangoValidationError):
            second.save()

    def test_multiple_active_class_teachers_can_be_assigned_to_same_class_arm(self):
        class_arm = ClassArm.objects.create(class_obj=self.class_one, name='A')
        payload = self.assignment_payload(
            subject=None,
            class_arm=str(class_arm.id),
            assignment_type=TeacherAssignment.AssignmentType.CLASS_TEACHER,
            is_class_teacher=True,
        )
        first = TeacherAssignmentSerializer(data=payload)
        self.assertTrue(first.is_valid(), first.errors)
        first.save()

        second_user = User.objects.create_user(
            login_id='STF-ASSIGN-002',
            email='second-class-teacher@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        second_staff = Staff.objects.create(
            user=second_user,
            first_name='Second',
            last_name='Teacher',
            gender='MALE',
        )
        payload['staff'] = str(second_staff.id)
        second = TeacherAssignmentSerializer(data=payload)
        self.assertTrue(second.is_valid(), second.errors)
        second.save()

        self.assertEqual(
            TeacherAssignment.objects.filter(
                academic_session=self.session,
                class_obj=self.class_one,
                class_arm=class_arm,
                assignment_type=TeacherAssignment.AssignmentType.CLASS_TEACHER,
                is_class_teacher=True,
                is_active=True,
            ).count(),
            2,
        )

    def test_same_staff_cannot_be_assigned_twice_as_class_teacher_in_same_scope(self):
        payload = self.assignment_payload(
            subject=None,
            assignment_type=TeacherAssignment.AssignmentType.CLASS_TEACHER,
            is_class_teacher=True,
        )
        first = TeacherAssignmentSerializer(data=payload)
        self.assertTrue(first.is_valid(), first.errors)
        first.save()

        duplicate = TeacherAssignmentSerializer(data=payload)
        self.assertFalse(duplicate.is_valid())
        self.assertTrue(duplicate.errors)

    def test_terminated_staff_cannot_receive_new_active_assignment(self):
        department = Department.objects.create(name='Teaching', code='TEACH')
        designation = Designation.objects.create(name='Teacher', code='TCH')
        StaffEmployment.objects.create(
            staff=self.staff,
            department=department,
            designation=designation,
            start_date=date(2025, 1, 1),
            status=StaffEmployment.EmploymentStatus.TERMINATED,
        )

        serializer = TeacherAssignmentSerializer(data=self.assignment_payload())

        self.assertFalse(serializer.is_valid())
        self.assertIn('staff', serializer.errors)

    def test_terminating_last_active_employment_deactivates_teacher_assignments(self):
        department = Department.objects.create(name='Teaching', code='TEACH')
        designation = Designation.objects.create(name='Teacher', code='TCH')
        employment = StaffEmployment.objects.create(
            staff=self.staff,
            department=department,
            designation=designation,
            start_date=date(2025, 1, 1),
            status=StaffEmployment.EmploymentStatus.ACTIVE,
        )
        serializer = TeacherAssignmentSerializer(data=self.assignment_payload())
        self.assertTrue(serializer.is_valid(), serializer.errors)
        assignment = serializer.save()

        employment.status = StaffEmployment.EmploymentStatus.TERMINATED
        employment.save()

        assignment.refresh_from_db()
        self.assertFalse(assignment.is_active)


class StaffProvisioningValidationTests(TestCase):
    def setUp(self):
        self.department = Department.objects.create(name='Teaching', code='TEACH')
        self.designation = Designation.objects.create(name='Teacher', code='TCH')
        Role.objects.get_or_create(name=Role.RoleChoices.STAFF)

    def test_staff_provisioning_creates_employment_with_resolved_relations(self):
        serializer = StaffProvisioningSerializer(data={
            'first_name': 'New',
            'last_name': 'Teacher',
            'gender': 'FEMALE',
            'email': 'new-teacher@example.invalid',
            'employment': {
                'department': str(self.department.id),
                'designation': str(self.designation.id),
                'employment_type': StaffEmployment.EmploymentType.FULL_TIME,
                'start_date': '2026-11-28',
            },
        })

        self.assertTrue(serializer.is_valid(), serializer.errors)
        staff, temporary_password = serializer.save()
        employment = StaffEmployment.objects.get(staff=staff)
        self.assertEqual(temporary_password, staff.user.login_id)
        self.assertTrue(staff.user.check_password(staff.user.login_id))
        self.assertTrue(staff.user.must_change_password)

        self.assertEqual(employment.department, self.department)
        self.assertEqual(employment.designation, self.designation)

    def test_staff_provisioning_rejects_duplicate_email(self):
        User.objects.create_user(
            login_id='EXISTING-USER-001',
            email='already-used@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        serializer = StaffProvisioningSerializer(data={
            'first_name': 'Duplicate',
            'last_name': 'Email',
            'gender': 'MALE',
            'email': 'ALREADY-USED@example.invalid',
        })

        self.assertFalse(serializer.is_valid())
        self.assertIn('email', serializer.errors)


class TeacherAssignmentVisibilityTests(TestCase):
    def test_parent_sees_only_assignments_for_linked_child_class_arm(self):
        session = AcademicSession.objects.create(
            name='2026/2027',
            start_date=date(2026, 9, 1),
            end_date=date(2027, 7, 31),
            is_current=True,
        )
        term = AcademicTerm.objects.create(
            session=session,
            name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 12, 20),
            is_current=True,
        )
        SchoolSettings.objects.create(
            school_name='MIIC Test School',
            school_code='MIIC-ASSIGNMENT-VISIBILITY',
            current_session=session,
            current_term=term,
        )
        class_one = Class.objects.create(
            name='JSS 1', code='JSS1', education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        class_two = Class.objects.create(
            name='JSS 2', code='JSS2', education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        arm_a = ClassArm.objects.create(class_obj=class_one, name='A')
        arm_b = ClassArm.objects.create(class_obj=class_one, name='B')
        arm_two = ClassArm.objects.create(class_obj=class_two, name='A')
        subject_one = Subject.objects.create(name='Mathematics', code='MTH')
        subject_two = Subject.objects.create(name='Basic Science', code='BSC')
        ClassSubject.objects.create(class_obj=class_one, subject=subject_one)
        ClassSubject.objects.create(class_obj=class_one, subject=subject_two)
        ClassSubject.objects.create(class_obj=class_two, subject=subject_one)

        parent = User.objects.create_user(
            login_id='PARENT-ASSIGN-VIS-001',
            email='parent-assignment-visibility@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        parent_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.PARENT)
        parent.roles.add(parent_role)
        student_user = User.objects.create_user(
            login_id='STUDENT-ASSIGN-VIS-001',
            email='student-assignment-visibility@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        student_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STUDENT)
        student_user.roles.add(student_role)
        student = Student.objects.create(
            user=student_user,
            first_name='Child',
            last_name='Student',
            date_of_birth=date(2012, 1, 1),
            gender='MALE',
            admission_date=date(2026, 9, 1),
        )
        StudentEnrollment.objects.create(
            student=student,
            academic_session=session,
            academic_term=term,
            class_obj=class_one,
            class_arm=arm_a,
            enrollment_date=date(2026, 9, 1),
        )
        StudentGuardian.objects.create(student=student, guardian=parent)

        assignment_records = []
        for index, (class_obj, class_arm, subject) in enumerate([
            (class_one, arm_a, subject_one),
            (class_one, arm_b, subject_one),
            (class_one, None, subject_two),
            (class_two, arm_two, subject_one),
        ], start=1):
            staff_user = User.objects.create_user(
                login_id=f'STAFF-ASSIGN-VIS-{index:03d}',
                email=f'staff-assignment-visibility-{index}@example.invalid',
                password='A-Strong-Test-Password-123',
            )
            staff = Staff.objects.create(
                user=staff_user,
                first_name='Teacher',
                last_name=str(index),
                gender='FEMALE',
            )
            assignment_records.append(TeacherAssignment.objects.create(
                staff=staff,
                academic_session=session,
                class_obj=class_obj,
                class_arm=class_arm,
                subject=subject,
                assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
            ))

        request = APIRequestFactory().get('/api/v1/staff/assignments/')
        request.user = parent
        view = TeacherAssignmentViewSet()
        view.request = request
        visible_ids = set(view.get_queryset().values_list('id', flat=True))

        self.assertEqual(visible_ids, {assignment_records[0].id, assignment_records[2].id})


class StaffAPIContractTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        Role.objects.get_or_create(name=Role.RoleChoices.STAFF)
        self.admin = User.objects.create_user(
            login_id='ADMIN-API-001',
            email='admin-api@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        self.admin.roles.add(admin_role)
        self.client.force_authenticate(user=self.admin)
        self.department = Department.objects.create(name='Teaching API', code='TEACH-API')
        self.designation = Designation.objects.create(name='Teacher API', code='TCH-API')

    def test_generic_staff_post_returns_method_not_allowed(self):
        response = self.client.post('/api/v1/staff/', {}, format='json')

        self.assertEqual(response.status_code, 405)
        self.assertIn('staff/provision/', response.data['detail'])

    def test_staff_provision_accepts_photo_and_json_encoded_employment_in_multipart_request(self):
        image_buffer = BytesIO()
        Image.new('RGB', (2, 2), color='white').save(image_buffer, format='PNG')
        image_buffer.seek(0)
        passport = SimpleUploadedFile('passport.png', image_buffer.read(), content_type='image/png')

        response = self.client.post(
            '/api/v1/staff/provision/',
            {
                'first_name': 'Multipart',
                'last_name': 'Teacher',
                'gender': 'FEMALE',
                'email': 'multipart-teacher@example.invalid',
                'passport_photograph': passport,
                'employment': json.dumps({
                    'department': str(self.department.id),
                    'designation': str(self.designation.id),
                    'employment_type': StaffEmployment.EmploymentType.FULL_TIME,
                    'start_date': '2026-11-28',
                }),
            },
            format='multipart',
        )

        self.assertEqual(response.status_code, 201, response.data)
        staff_payload = response.data['data']['staff']
        self.assertEqual(staff_payload['first_name'], 'Multipart')
        self.assertTrue(staff_payload['passport_photograph'])
        self.assertTrue(staff_payload['user']['is_active'])
        self.assertTrue(response.data['data']['temporary_password'])
        staff = Staff.objects.get(pk=staff_payload['id'])
        self.assertEqual(staff.employment_records.count(), 1)
        staff.passport_photograph.delete(save=False)

    def test_staff_document_upload_uses_document_type_file_and_description(self):
        user = User.objects.create_user(
            login_id='STF-DOCUMENT-001',
            email='document-staff@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        staff = Staff.objects.create(
            user=user,
            first_name='Document',
            last_name='Staff',
            gender='MALE',
        )
        document = SimpleUploadedFile(
            'cv.pdf',
            b'%PDF-1.4 test document',
            content_type='application/pdf',
        )

        response = self.client.post(
            f'/api/v1/staff/{staff.id}/upload_document/',
            {
                'document_type': 'CV',
                'file': document,
                'description': 'Curriculum vitae',
            },
            format='multipart',
        )

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['data']['document_type'], 'CV')
        self.assertEqual(staff.documents.count(), 1)
        staff.documents.first().file.delete(save=False)

    def test_staff_list_filter_does_not_duplicate_profiles_with_employment_history(self):
        user = User.objects.create_user(
            login_id='STF-HISTORY-001',
            email='history-teacher@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        staff = Staff.objects.create(
            user=user,
            first_name='History',
            last_name='Teacher',
            gender='MALE',
        )
        StaffEmployment.objects.create(
            staff=staff,
            department=self.department,
            designation=self.designation,
            start_date=date(2024, 1, 1),
            status=StaffEmployment.EmploymentStatus.RESIGNED,
        )
        StaffEmployment.objects.create(
            staff=staff,
            department=self.department,
            designation=self.designation,
            start_date=date(2025, 1, 1),
            status=StaffEmployment.EmploymentStatus.ACTIVE,
        )

        response = self.client.get('/api/v1/staff/', {'department': str(self.department.id)})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['count'], 1)
        self.assertEqual(len(response.data['results']), 1)

    def test_user_serializer_exposes_account_activation_as_read_only(self):
        serializer = UserSerializer(self.admin)

        self.assertIn('is_active', serializer.data)
        self.assertTrue(serializer.data['is_active'])
        self.assertTrue(UserSerializer().fields['is_active'].read_only)

    def test_staff_delete_is_blocked_until_offboarding_policy_exists(self):
        staff_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STAFF)
        user = User.objects.create_user(
            login_id='STF-DELETE-GUARD-001',
            email='delete-guard@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        user.roles.add(staff_role)
        staff = Staff.objects.create(
            user=user,
            first_name='Protected',
            last_name='Staff',
            gender='MALE',
        )

        response = self.client.delete(f'/api/v1/staff/{staff.id}/')

        self.assertEqual(response.status_code, 409)
        self.assertTrue(Staff.objects.filter(pk=staff.pk).exists())
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertTrue(user.roles.filter(name=Role.RoleChoices.STAFF).exists())

    def test_department_and_designation_delete_return_conflict_when_in_use(self):
        user = User.objects.create_user(
            login_id='STF-EMPLOYED-001',
            email='employed-staff@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        staff = Staff.objects.create(
            user=user,
            first_name='Employed',
            last_name='Staff',
            gender='FEMALE',
        )
        StaffEmployment.objects.create(
            staff=staff,
            department=self.department,
            designation=self.designation,
            start_date=date(2026, 1, 1),
        )

        department_response = self.client.delete(f'/api/v1/staff/departments/{self.department.id}/')
        designation_response = self.client.delete(f'/api/v1/staff/designations/{self.designation.id}/')

        self.assertEqual(department_response.status_code, 409)
        self.assertEqual(designation_response.status_code, 409)
        self.assertTrue(Department.objects.filter(pk=self.department.pk).exists())
        self.assertTrue(Designation.objects.filter(pk=self.designation.pk).exists())
