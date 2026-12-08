from datetime import date

from django.test import TestCase
from rest_framework.test import APIClient

from apps.accounts.models import Role, User
from apps.academics.models import AcademicSession, Class, ClassArm, SchoolSettings
from apps.staff.models import Staff, TeacherAssignment
from apps.students.models import Student, StudentEnrollment


class StaffClassStudentsEndpointTests(TestCase):
    def setUp(self):
        self.current_session = AcademicSession.objects.create(
            name='2026/2027',
            start_date=date(2026, 9, 1),
            end_date=date(2027, 7, 31),
            is_current=True,
        )
        self.previous_session = AcademicSession.objects.create(
            name='2025/2026',
            start_date=date(2025, 9, 1),
            end_date=date(2026, 7, 31),
        )
        SchoolSettings.objects.create(
            school_name='MIIC Staff Class Test School',
            school_code='MIIC-STAFF-CLASS-STUDENTS',
            current_session=self.current_session,
        )

        self.class_one = Class.objects.create(
            name='SS 1',
            code='SS1',
            education_level=Class.EducationLevel.SENIOR_SECONDARY,
        )
        self.class_two = Class.objects.create(
            name='SS 2',
            code='SS2',
            education_level=Class.EducationLevel.SENIOR_SECONDARY,
        )
        self.arm_a = ClassArm.objects.create(class_obj=self.class_one, name='A')
        self.arm_b = ClassArm.objects.create(class_obj=self.class_one, name='B')
        self.class_two_arm_a = ClassArm.objects.create(class_obj=self.class_two, name='A')
        self.class_two_arm_b = ClassArm.objects.create(class_obj=self.class_two, name='B')

        self.staff_user = self._create_user('STAFF-CLASS-001', Role.RoleChoices.STAFF)
        self.staff = Staff.objects.create(
            user=self.staff_user,
            first_name='Class',
            last_name='Teacher',
            gender='FEMALE',
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.staff_user)

        self.ss1_arm_a_assignment = TeacherAssignment.objects.create(
            staff=self.staff,
            academic_session=self.current_session,
            class_obj=self.class_one,
            class_arm=self.arm_a,
            subject=None,
            assignment_type=TeacherAssignment.AssignmentType.CLASS_TEACHER,
            is_class_teacher=True,
        )
        self.ss2_all_arms_assignment = TeacherAssignment.objects.create(
            staff=self.staff,
            academic_session=self.current_session,
            class_obj=self.class_two,
            class_arm=None,
            subject=None,
            assignment_type=TeacherAssignment.AssignmentType.CLASS_TEACHER,
            is_class_teacher=True,
        )

    def _create_user(self, login_id, role=None):
        user = User.objects.create_user(
            login_id=login_id,
            email=f'{login_id.lower()}@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        if role:
            role_obj, _ = Role.objects.get_or_create(name=role)
            user.roles.add(role_obj)
        return user

    def _create_student(self, login_id, first_name, last_name='Student'):
        user = self._create_user(login_id)
        return Student.objects.create(
            user=user,
            first_name=first_name,
            last_name=last_name,
            date_of_birth=date(2011, 1, 1),
            gender='FEMALE',
            admission_date=date(2025, 9, 1),
        )

    def _enroll(self, student, session, class_obj, class_arm, status=StudentEnrollment.EnrollmentStatus.ENROLLED):
        enrollment_date = date(2026, 9, 1) if session == self.current_session else date(2025, 9, 1)
        return StudentEnrollment.objects.create(
            student=student,
            academic_session=session,
            class_obj=class_obj,
            class_arm=class_arm,
            enrollment_date=enrollment_date,
            status=status,
        )

    def _get_roster(self, assignment, **params):
        return self.client.get(
            '/api/v1/dashboard/staff/class-students/',
            {'assignment_id': str(assignment.pk), **params},
        )

    def test_arm_specific_assignment_returns_only_current_active_enrollments_in_that_arm(self):
        expected = self._create_student('STUDENT-SS1-A-001', 'Ada')
        repeating = self._create_student('STUDENT-SS1-A-002', 'Bola')
        other_arm = self._create_student('STUDENT-SS1-B-001', 'Chika')
        promoted = self._create_student('STUDENT-PROMOTED-001', 'Dayo')
        completed = self._create_student('STUDENT-COMPLETED-001', 'Efe')
        previous_only = self._create_student('STUDENT-OLD-SESSION-001', 'Feyi')

        self._enroll(expected, self.current_session, self.class_one, self.arm_a)
        self._enroll(repeating, self.current_session, self.class_one, self.arm_a, StudentEnrollment.EnrollmentStatus.REPEATING)
        self._enroll(other_arm, self.current_session, self.class_one, self.arm_b)
        self._enroll(promoted, self.previous_session, self.class_one, self.arm_a, StudentEnrollment.EnrollmentStatus.COMPLETED)
        self._enroll(promoted, self.current_session, self.class_two, self.class_two_arm_a)
        self._enroll(completed, self.current_session, self.class_one, self.arm_a, StudentEnrollment.EnrollmentStatus.COMPLETED)
        self._enroll(previous_only, self.previous_session, self.class_one, self.arm_a, StudentEnrollment.EnrollmentStatus.COMPLETED)

        response = self._get_roster(self.ss1_arm_a_assignment)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['count'], 2)
        self.assertEqual(
            {row['id'] for row in response.data['results']},
            {str(expected.pk), str(repeating.pk)},
        )
        for row in response.data['results']:
            self.assertEqual(row['current_enrollment']['academic_session_id'], str(self.current_session.pk))
            self.assertEqual(row['current_enrollment']['class_id'], str(self.class_one.pk))
            self.assertEqual(row['current_enrollment']['class_arm_id'], str(self.arm_a.pk))

    def test_class_wide_assignment_includes_all_arms_but_not_other_classes(self):
        class_two_a = self._create_student('STUDENT-SS2-A-001', 'Grace')
        class_two_b = self._create_student('STUDENT-SS2-B-001', 'Hauwa')
        class_one_student = self._create_student('STUDENT-SS1-A-003', 'Ife')

        self._enroll(class_two_a, self.current_session, self.class_two, self.class_two_arm_a)
        self._enroll(class_two_b, self.current_session, self.class_two, self.class_two_arm_b)
        self._enroll(class_one_student, self.current_session, self.class_one, self.arm_a)

        response = self._get_roster(self.ss2_all_arms_assignment)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['count'], 2)
        self.assertEqual(
            {row['id'] for row in response.data['results']},
            {str(class_two_a.pk), str(class_two_b.pk)},
        )

    def test_search_and_pagination_apply_inside_the_authorized_roster(self):
        first = self._create_student('STUDENT-SEARCH-001', 'Jane')
        second = self._create_student('STUDENT-SEARCH-002', 'Janet')
        self._enroll(first, self.current_session, self.class_one, self.arm_a)
        self._enroll(second, self.current_session, self.class_one, self.arm_a)

        response = self._get_roster(self.ss1_arm_a_assignment, search='Jane', page_size=1)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['count'], 2)
        self.assertEqual(len(response.data['results']), 1)
        self.assertIsNotNone(response.data['next'])

    def test_non_class_teacher_assignment_is_not_accepted(self):
        supervisor_assignment = TeacherAssignment.objects.create(
            staff=self.staff,
            academic_session=self.current_session,
            class_obj=self.class_one,
            class_arm=self.arm_b,
            subject=None,
            assignment_type=TeacherAssignment.AssignmentType.CLASS_SUPERVISOR,
            is_class_teacher=False,
        )

        response = self._get_roster(supervisor_assignment)

        self.assertEqual(response.status_code, 403)

    def test_assignment_from_another_staff_member_is_not_accepted(self):
        other_user = self._create_user('STAFF-CLASS-002', Role.RoleChoices.STAFF)
        other_staff = Staff.objects.create(
            user=other_user,
            first_name='Other',
            last_name='Teacher',
            gender='MALE',
        )
        other_assignment = TeacherAssignment.objects.create(
            staff=other_staff,
            academic_session=self.current_session,
            class_obj=self.class_one,
            class_arm=self.arm_b,
            subject=None,
            assignment_type=TeacherAssignment.AssignmentType.CLASS_TEACHER,
            is_class_teacher=True,
        )

        response = self._get_roster(other_assignment)

        self.assertEqual(response.status_code, 403)

    def test_assignment_from_a_previous_session_is_not_accepted(self):
        old_assignment = TeacherAssignment.objects.create(
            staff=self.staff,
            academic_session=self.previous_session,
            class_obj=self.class_one,
            class_arm=self.arm_b,
            subject=None,
            assignment_type=TeacherAssignment.AssignmentType.CLASS_TEACHER,
            is_class_teacher=True,
        )

        response = self._get_roster(old_assignment)

        self.assertEqual(response.status_code, 403)


    def _get_student_detail(self, student):
        return self.client.get(f'/api/v1/dashboard/staff/class-students/{student.pk}/')

    def test_class_teacher_can_view_read_only_profile_for_current_assigned_class(self):
        student = self._create_student('STUDENT-DETAIL-001', 'Ifeoma')
        student.administrative_notes = 'Internal office note'
        student.medical_info = 'Requires attention during sports activities'
        student.save(update_fields=['administrative_notes', 'medical_info'])
        self._enroll(student, self.current_session, self.class_one, self.arm_a)

        response = self._get_student_detail(student)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['id'], str(student.pk))
        self.assertEqual(response.data['first_name'], 'Ifeoma')
        self.assertNotIn('administrative_notes', response.data)
        self.assertIn('enrollments', response.data)
        self.assertIn('guardians', response.data)
        self.assertIn('documents', response.data)

    def test_class_teacher_cannot_view_student_outside_assigned_arm(self):
        student = self._create_student('STUDENT-DETAIL-OTHER-ARM', 'Kelechi')
        self._enroll(student, self.current_session, self.class_one, self.arm_b)

        response = self._get_student_detail(student)

        self.assertEqual(response.status_code, 404)

    def test_class_teacher_cannot_view_student_in_unassigned_class(self):
        unassigned_class = Class.objects.create(
            name='SS 3',
            code='SS3',
            education_level=Class.EducationLevel.SENIOR_SECONDARY,
        )
        unassigned_arm = ClassArm.objects.create(class_obj=unassigned_class, name='A')
        student = self._create_student('STUDENT-DETAIL-UNASSIGNED', 'Lara')
        self._enroll(student, self.current_session, unassigned_class, unassigned_arm)

        response = self._get_student_detail(student)

        self.assertEqual(response.status_code, 404)

    def test_class_teacher_cannot_view_previous_session_only_student(self):
        student = self._create_student('STUDENT-DETAIL-OLD-SESSION', 'Musa')
        self._enroll(student, self.previous_session, self.class_one, self.arm_a)

        response = self._get_student_detail(student)

        self.assertEqual(response.status_code, 404)

    def test_class_wide_assignment_allows_student_from_any_arm(self):
        student = self._create_student('STUDENT-DETAIL-CLASS-WIDE', 'Nneka')
        self._enroll(student, self.current_session, self.class_two, self.class_two_arm_b)

        response = self._get_student_detail(student)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['id'], str(student.pk))

    def test_student_detail_endpoint_does_not_allow_mutations(self):
        student = self._create_student('STUDENT-DETAIL-READONLY', 'Ola')
        self._enroll(student, self.current_session, self.class_one, self.arm_a)
        url = f'/api/v1/dashboard/staff/class-students/{student.pk}/'

        patch_response = self.client.patch(url, {'first_name': 'Changed'}, format='json')
        delete_response = self.client.delete(url)

        self.assertEqual(patch_response.status_code, 405)
        self.assertEqual(delete_response.status_code, 405)

    def test_staff_without_class_teacher_assignment_cannot_view_profile(self):
        other_user = self._create_user('STAFF-SUBJECT-ONLY-001', Role.RoleChoices.STAFF)
        other_staff = Staff.objects.create(
            user=other_user,
            first_name='Subject',
            last_name='Teacher',
            gender='MALE',
        )
        TeacherAssignment.objects.create(
            staff=other_staff,
            academic_session=self.current_session,
            class_obj=self.class_one,
            class_arm=self.arm_a,
            subject=None,
            assignment_type=TeacherAssignment.AssignmentType.CLASS_SUPERVISOR,
            is_class_teacher=False,
        )
        student = self._create_student('STUDENT-DETAIL-NO-CLASS-TEACHER', 'Pius')
        self._enroll(student, self.current_session, self.class_one, self.arm_a)
        self.client.force_authenticate(user=other_user)

        response = self._get_student_detail(student)

        self.assertEqual(response.status_code, 404)

    def test_completed_current_session_enrollment_is_not_visible(self):
        student = self._create_student('STUDENT-DETAIL-COMPLETED', 'Ruth')
        self._enroll(
            student,
            self.current_session,
            self.class_one,
            self.arm_a,
            StudentEnrollment.EnrollmentStatus.COMPLETED,
        )

        response = self._get_student_detail(student)

        self.assertEqual(response.status_code, 404)

    def test_missing_or_invalid_assignment_id_is_rejected(self):
        missing = self.client.get('/api/v1/dashboard/staff/class-students/')
        invalid = self.client.get(
            '/api/v1/dashboard/staff/class-students/',
            {'assignment_id': 'not-a-uuid'},
        )

        self.assertEqual(missing.status_code, 400)
        self.assertEqual(invalid.status_code, 400)
