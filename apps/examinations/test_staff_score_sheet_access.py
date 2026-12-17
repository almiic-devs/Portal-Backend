from datetime import date

from django.test import TestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.accounts.models import Role, User
from apps.academics.models import (
    AcademicSession, AcademicTerm, Class, ClassArm, ClassSubject, Subject,
)
from apps.staff.models import Staff, TeacherAssignment
from apps.staff.views import TeacherAssignmentViewSet
from apps.students.models import Student, StudentEnrollment

from .models import AssessmentComponent
from .views import AssessmentComponentViewSet, StudentScoreViewSet


class StaffScoreSheetAccessTests(TestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.session = AcademicSession.objects.create(
            name='2099/2100', start_date=date(2099, 9, 1), end_date=date(2100, 7, 31),
        )
        self.term = AcademicTerm.objects.create(
            session=self.session, name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2099, 9, 1), end_date=date(2099, 12, 20),
        )
        self.class_obj = Class.objects.create(
            name='Score Sheet JSS 1', code='SS-JSS1',
            education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.arm_a = ClassArm.objects.create(class_obj=self.class_obj, name='A')
        self.arm_b = ClassArm.objects.create(class_obj=self.class_obj, name='B')
        self.subject = Subject.objects.create(name='Mathematics', code='SS-MTH')
        ClassSubject.objects.create(class_obj=self.class_obj, subject=self.subject, is_active=True)

        staff_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STAFF)
        self.teacher_user = User.objects.create_user(
            login_id='STF-SHEET-001', email='sheet-teacher@example.invalid',
            password='Strong-Test-Password-123!',
        )
        self.teacher_user.roles.add(staff_role)
        self.teacher = Staff.objects.create(
            user=self.teacher_user, first_name='Score', last_name='Teacher', gender='FEMALE',
        )
        self.assignment = TeacherAssignment.objects.create(
            staff=self.teacher, academic_session=self.session,
            class_obj=self.class_obj, class_arm=self.arm_a, subject=self.subject,
            assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
            is_active=True,
        )

        self.component = AssessmentComponent.objects.create(
            academic_session=self.session, academic_term=self.term,
            class_obj=self.class_obj, category='CA', name='First CA', code='SS-CA1',
            maximum_score=10, weight_percentage=20, is_active=True,
        )
        self.global_component = AssessmentComponent.objects.create(
            academic_session=self.session, academic_term=self.term,
            class_obj=None, category='EXAMINATION', name='Global Exam', code='SS-EXAM',
            maximum_score=70, weight_percentage=70, is_active=True,
        )

        student_user = User.objects.create_user(
            login_id='STU-SHEET-001', email='sheet-student@example.invalid',
            password='Strong-Test-Password-123!',
        )
        student = Student.objects.create(
            user=student_user, first_name='Test', last_name='Learner',
            date_of_birth=date(2012, 1, 1), gender='FEMALE',
            admission_date=date(2099, 9, 1),
        )
        self.enrollment = StudentEnrollment.objects.create(
            student=student, academic_session=self.session,
            class_obj=self.class_obj, class_arm=self.arm_a,
            enrollment_date=date(2099, 9, 1),
        )

    def score_sheet_request(self, user, *, class_arm=None):
        params = {
            'academic_term': str(self.term.id),
            'class_obj': str(self.class_obj.id),
            'subject': str(self.subject.id),
            'assessment_component': str(self.component.id),
        }
        if class_arm is not None:
            params['class_arm'] = str(class_arm.id)
        request = self.factory.get('/api/v1/examinations/scores/score-sheet/', params)
        force_authenticate(request, user=user)
        return StudentScoreViewSet.as_view({'get': 'score_sheet'})(request)

    def test_assigned_teacher_can_load_their_exact_score_sheet(self):
        response = self.score_sheet_request(self.teacher_user, class_arm=self.arm_a)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['data']['rows']), 1)
        self.assertEqual(response.data['data']['rows'][0]['student_enrollment'], str(self.enrollment.id))

    def test_score_sheet_excludes_students_without_confirmed_track_subject_registration(self):
        # Track restrictions apply to Senior Secondary, not the common JSS curriculum.
        self.class_obj.education_level = Class.EducationLevel.SENIOR_SECONDARY
        self.class_obj.save(update_fields=['education_level'])
        # Restrict Mathematics to the other tracks before enrolling a Science student.
        class_subject = ClassSubject.objects.get(
            academic_session=self.session,
            class_obj=self.class_obj,
            subject=self.subject,
        )
        class_subject.available_tracks = ['ARTS', 'COMMERCIAL', 'GENERAL']
        class_subject.save(update_fields=['available_tracks'])

        science_user = User.objects.create_user(
            login_id='STU-SHEET-SCI', email='sheet-science@example.invalid',
            password='Strong-Test-Password-123!',
        )
        science_student = Student.objects.create(
            user=science_user, first_name='Science', last_name='Learner',
            date_of_birth=date(2012, 3, 1), gender='FEMALE',
            admission_date=date(2099, 9, 1),
        )
        science_enrollment = StudentEnrollment.objects.create(
            student=science_student, academic_session=self.session,
            class_obj=self.class_obj, class_arm=self.arm_a,
            enrollment_date=date(2099, 9, 1),
            academic_track=StudentEnrollment.AcademicTrack.SCIENCE,
        )
        arts_user = User.objects.create_user(
            login_id='STU-SHEET-ART', email='sheet-arts@example.invalid',
            password='Strong-Test-Password-123!',
        )
        arts_student = Student.objects.create(
            user=arts_user, first_name='Arts', last_name='Learner',
            date_of_birth=date(2012, 4, 2), gender='FEMALE',
            admission_date=date(2099, 9, 1),
        )
        arts_enrollment = StudentEnrollment.objects.create(
            student=arts_student, academic_session=self.session,
            class_obj=self.class_obj, class_arm=self.arm_a,
            enrollment_date=date(2099, 9, 1),
            academic_track=StudentEnrollment.AcademicTrack.ARTS,
        )
        StudentEnrollment.objects.filter(pk=arts_enrollment.pk).update(
            subjects_submitted=False,
            subjects_confirmed=False,
        )

        response = self.score_sheet_request(self.teacher_user, class_arm=self.arm_a)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['data']['rows']), 1)
        self.assertEqual(response.data['data']['rows'][0]['student_enrollment'], str(self.enrollment.id))
        self.assertEqual(response.data['data']['unconfirmed_enrollment_count'], 1)
        self.assertNotEqual(response.data['data']['rows'][0]['student_enrollment'], str(science_enrollment.id))

    def test_arm_assigned_teacher_cannot_load_another_arm(self):
        response = self.score_sheet_request(self.teacher_user, class_arm=self.arm_b)
        self.assertEqual(response.status_code, 403)

    def test_arm_assigned_teacher_cannot_omit_arm(self):
        response = self.score_sheet_request(self.teacher_user)
        self.assertEqual(response.status_code, 403)

    def test_class_wide_assignment_can_load_all_arms(self):
        class_wide_user = User.objects.create_user(
            login_id='STF-SHEET-WIDE', email='sheet-wide@example.invalid',
            password='Strong-Test-Password-123!',
        )
        staff_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STAFF)
        class_wide_user.roles.add(staff_role)
        class_wide_staff = Staff.objects.create(
            user=class_wide_user, first_name='Classwide', last_name='Teacher', gender='MALE',
        )
        TeacherAssignment.objects.create(
            staff=class_wide_staff, academic_session=self.session,
            class_obj=self.class_obj, class_arm=None, subject=self.subject,
            assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
            is_active=True,
        )
        other_student_user = User.objects.create_user(
            login_id='STU-SHEET-002', email='sheet-student-2@example.invalid',
            password='Strong-Test-Password-123!',
        )
        other_student = Student.objects.create(
            user=other_student_user, first_name='Second', last_name='Learner',
            date_of_birth=date(2012, 2, 1), gender='MALE',
            admission_date=date(2099, 9, 1),
        )
        StudentEnrollment.objects.create(
            student=other_student, academic_session=self.session,
            class_obj=self.class_obj, class_arm=self.arm_b,
            enrollment_date=date(2099, 9, 1),
        )

        response = self.score_sheet_request(class_wide_user)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['data']['rows']), 2)

    def test_administrator_without_teacher_assignment_cannot_access_score_sheet(self):
        admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        admin_user = User.objects.create_user(
            login_id='ADM-SHEET-001', email='sheet-admin@example.invalid',
            password='Strong-Test-Password-123!',
        )
        admin_user.roles.add(admin_role)
        response = self.score_sheet_request(admin_user, class_arm=self.arm_a)
        self.assertEqual(response.status_code, 403)

    def test_admin_staff_user_still_needs_its_own_active_assignment(self):
        admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        staff_user = User.objects.create_user(
            login_id='ADMSTAFF-SHEET-001', email='admin-staff-sheet@example.invalid',
            password='Strong-Test-Password-123!',
        )
        staff_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STAFF)
        staff_user.roles.add(admin_role, staff_role)
        Staff.objects.create(
            user=staff_user, first_name='Admin', last_name='Staff', gender='MALE',
        )
        response = self.score_sheet_request(staff_user, class_arm=self.arm_a)
        self.assertEqual(response.status_code, 403)

    def test_score_entry_components_return_only_the_applicable_class_scope(self):
        params = {
            'academic_term': str(self.term.id),
            'class_obj': str(self.class_obj.id),
            'subject': str(self.subject.id),
            'class_arm': str(self.arm_a.id),
        }
        request = self.factory.get('/api/v1/examinations/components/for-score-entry/', params)
        force_authenticate(request, user=self.teacher_user)
        response = AssessmentComponentViewSet.as_view({'get': 'for_score_entry'})(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row['id'] for row in response.data], [str(self.component.id)])

    def test_staff_score_entry_assignment_endpoint_returns_only_own_subject_assignments(self):
        other_user = User.objects.create_user(
            login_id='STF-SHEET-002', email='other-sheet-teacher@example.invalid',
            password='Strong-Test-Password-123!',
        )
        staff_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STAFF)
        other_user.roles.add(staff_role)
        other_staff = Staff.objects.create(
            user=other_user, first_name='Other', last_name='Teacher', gender='MALE',
        )
        TeacherAssignment.objects.create(
            staff=other_staff, academic_session=self.session,
            class_obj=self.class_obj, class_arm=self.arm_b, subject=self.subject,
            assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
            is_active=True,
        )
        request = self.factory.get('/api/v1/staff/assignments/my-score-entry-assignments/')
        force_authenticate(request, user=self.teacher_user)
        response = TeacherAssignmentViewSet.as_view({'get': 'my_score_entry_assignments'})(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['id'], str(self.assignment.id))

    def test_administrator_cannot_use_score_entry_assignment_endpoint(self):
        admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        admin_user = User.objects.create_user(
            login_id='ADM-SHEET-002', email='sheet-admin-2@example.invalid',
            password='Strong-Test-Password-123!',
        )
        admin_user.roles.add(admin_role)
        request = self.factory.get('/api/v1/staff/assignments/my-score-entry-assignments/')
        force_authenticate(request, user=admin_user)
        response = TeacherAssignmentViewSet.as_view({'get': 'my_score_entry_assignments'})(request)
        self.assertEqual(response.status_code, 403)
