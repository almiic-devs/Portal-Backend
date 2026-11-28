from datetime import date
from decimal import Decimal

from django.test import TestCase

from apps.accounts.models import Role, User
from apps.academics.models import (
    AcademicSession,
    AcademicTerm,
    Class,
    ClassArm,
    ClassSubject,
    SchoolSettings,
    Subject,
)
from apps.dashboard.serializers import DashboardContextFilterSerializer
from apps.dashboard.services.academic_services import build_academic_overview_payload
from apps.dashboard.services.dashboard_services import build_consolidated_me_payload
from apps.dashboard.services.guardian_services import build_parent_dashboard_payload
from apps.dashboard.services.staff_services import build_staff_dashboard_payload
from apps.examinations.models import AssessmentCategory, AssessmentComponent, Examination, StudentScore
from apps.staff.models import Staff, TeacherAssignment
from apps.students.models import Student, StudentEnrollment, StudentGuardian


class DashboardContextFilterTests(TestCase):
    def setUp(self):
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

    def test_term_without_session_infers_its_session(self):
        serializer = DashboardContextFilterSerializer(data={'term_id': str(self.term.id)})
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data['session_id'], self.session.id)

    def test_term_from_another_session_is_rejected(self):
        other_session = AcademicSession.objects.create(
            name='2027/2028',
            start_date=date(2027, 9, 1),
            end_date=date(2028, 7, 31),
        )
        serializer = DashboardContextFilterSerializer(data={
            'session_id': str(other_session.id),
            'term_id': str(self.term.id),
        })
        self.assertFalse(serializer.is_valid())
        self.assertIn('term_id', serializer.errors)


class AcademicOverviewScopeTests(TestCase):
    def setUp(self):
        self.session = AcademicSession.objects.create(
            name='2026/2027',
            start_date=date(2026, 9, 1),
            end_date=date(2027, 7, 31),
            is_current=True,
        )
        self.term = AcademicTerm.objects.create(
            session=self.session,
            name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 12, 20),
            is_current=True,
        )
        SchoolSettings.objects.create(
            school_name='MIIC Test School',
            school_code='MIIC-DASH-OVERVIEW',
            current_session=self.session,
            current_term=self.term,
        )

        self.class_one = Class.objects.create(
            name='JSS 1', code='JSS1', education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.class_two = Class.objects.create(
            name='JSS 2', code='JSS2', education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.arm_one_a = ClassArm.objects.create(class_obj=self.class_one, name='A')
        self.arm_one_b = ClassArm.objects.create(class_obj=self.class_one, name='B')
        self.arm_two_a = ClassArm.objects.create(class_obj=self.class_two, name='A')
        self.math = Subject.objects.create(name='Mathematics', code='MTH')
        self.science = Subject.objects.create(name='Basic Science', code='BSC')
        ClassSubject.objects.create(class_obj=self.class_one, subject=self.math)
        ClassSubject.objects.create(class_obj=self.class_one, subject=self.science)
        ClassSubject.objects.create(class_obj=self.class_two, subject=self.math)

    def make_user(self, login_id, role=None):
        user = User.objects.create_user(
            login_id=login_id,
            email=f'{login_id.lower()}@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        if role:
            role_obj, _ = Role.objects.get_or_create(name=role)
            user.roles.add(role_obj)
        return user

    def test_subject_teacher_sees_only_assigned_class_arm_and_subject(self):
        user = self.make_user('STAFF-OVERVIEW-001', Role.RoleChoices.STAFF)
        staff = Staff.objects.create(user=user, first_name='Subject', last_name='Teacher', gender='MALE')
        TeacherAssignment.objects.create(
            staff=staff,
            academic_session=self.session,
            class_obj=self.class_one,
            class_arm=self.arm_one_a,
            subject=self.math,
            assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
        )

        payload = build_academic_overview_payload(user)

        self.assertEqual([item['id'] for item in payload['classes']], [str(self.class_one.id)])
        self.assertEqual([item['id'] for item in payload['class_arms']], [str(self.arm_one_a.id)])
        self.assertEqual([item['id'] for item in payload['subjects']], [str(self.math.id)])
        self.assertEqual([item['subject_id'] for item in payload['class_subjects']], [str(self.math.id)])

    def test_general_authenticated_user_sees_no_classes_or_subjects(self):
        user = self.make_user('GENERAL-OVERVIEW-001')
        payload = build_academic_overview_payload(user)

        self.assertEqual(payload['classes'], [])
        self.assertEqual(payload['class_arms'], [])
        self.assertEqual(payload['subjects'], [])
        self.assertEqual(payload['class_subjects'], [])

    def test_class_teacher_sees_all_subjects_and_arms_only_in_assigned_class(self):
        user = self.make_user('STAFF-OVERVIEW-002', Role.RoleChoices.STAFF)
        staff = Staff.objects.create(user=user, first_name='Class', last_name='Teacher', gender='FEMALE')
        TeacherAssignment.objects.create(
            staff=staff,
            academic_session=self.session,
            class_obj=self.class_one,
            class_arm=None,
            subject=None,
            assignment_type=TeacherAssignment.AssignmentType.CLASS_TEACHER,
            is_class_teacher=True,
        )

        payload = build_academic_overview_payload(user)

        self.assertEqual([item['id'] for item in payload['classes']], [str(self.class_one.id)])
        self.assertEqual(
            {item['id'] for item in payload['class_arms']},
            {str(self.arm_one_a.id), str(self.arm_one_b.id)},
        )
        self.assertEqual(
            {item['id'] for item in payload['subjects']},
            {str(self.math.id), str(self.science.id)},
        )

    def test_parent_link_without_parent_role_does_not_grant_parent_academic_scope(self):
        user = self.make_user('UNROLEDPARENT-OVERVIEW-001')
        student_user = self.make_user('STUDENT-OVERVIEW-001', Role.RoleChoices.STUDENT)
        student = Student.objects.create(
            user=student_user,
            first_name='Child',
            last_name='Student',
            date_of_birth=date(2012, 1, 1),
            gender='FEMALE',
            admission_date=date(2026, 9, 1),
        )
        StudentGuardian.objects.create(student=student, guardian=user)
        StudentEnrollment.objects.create(
            student=student,
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_one,
            class_arm=self.arm_one_a,
            enrollment_date=date(2026, 9, 1),
        )

        payload = build_academic_overview_payload(user)
        me_payload = build_consolidated_me_payload(user)

        self.assertEqual(payload['classes'], [])
        self.assertNotIn('PARENT', me_payload['account']['available_portals'])
        self.assertFalse(me_payload['profiles']['is_parent'])


class StaffDashboardScopeTests(TestCase):
    def setUp(self):
        self.session = AcademicSession.objects.create(
            name='2026/2027',
            start_date=date(2026, 9, 1),
            end_date=date(2027, 7, 31),
            is_current=True,
        )
        self.term = AcademicTerm.objects.create(
            session=self.session,
            name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 12, 20),
            is_current=True,
        )
        SchoolSettings.objects.create(
            school_name='MIIC Test School',
            school_code='MIIC-DASH-STAFF',
            current_session=self.session,
            current_term=self.term,
        )
        self.class_obj = Class.objects.create(
            name='JSS 1', code='JSS1', education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.arm_a = ClassArm.objects.create(class_obj=self.class_obj, name='A')
        self.arm_b = ClassArm.objects.create(class_obj=self.class_obj, name='B')
        self.subject = Subject.objects.create(name='Mathematics', code='MTH')
        ClassSubject.objects.create(class_obj=self.class_obj, subject=self.subject)

        self.staff_user = User.objects.create_user(
            login_id='STAFF-SCOPE-001',
            email='staff-scope@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        staff_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STAFF)
        self.staff_user.roles.add(staff_role)
        self.staff = Staff.objects.create(
            user=self.staff_user,
            first_name='Arm',
            last_name='Teacher',
            gender='MALE',
        )
        TeacherAssignment.objects.create(
            staff=self.staff,
            academic_session=self.session,
            class_obj=self.class_obj,
            class_arm=self.arm_a,
            subject=self.subject,
            assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
        )

        self.student_a = self._create_enrolled_student('STUDENT-ARM-A', self.arm_a)
        self.student_b = self._create_enrolled_student('STUDENT-ARM-B', self.arm_b)
        self.component = AssessmentComponent.objects.create(
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_obj,
            category=AssessmentCategory.CA,
            name='First CA',
            code='CA1',
            maximum_score=10,
            weight_percentage=10,
        )
        StudentScore.objects.create(
            student_enrollment=self.student_a,
            academic_term=self.term,
            subject=self.subject,
            assessment_component=self.component,
            score=Decimal('8.00'),
        )
        StudentScore.objects.create(
            student_enrollment=self.student_b,
            academic_term=self.term,
            subject=self.subject,
            assessment_component=self.component,
            score=Decimal('9.00'),
            status=StudentScore.ScoreSubmissionStatus.SUBMITTED,
        )

    def _create_enrolled_student(self, login_id, arm):
        user = User.objects.create_user(
            login_id=login_id,
            email=f'{login_id.lower()}@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        student_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STUDENT)
        user.roles.add(student_role)
        student = Student.objects.create(
            user=user,
            first_name='Test',
            last_name=login_id,
            date_of_birth=date(2012, 1, 1),
            gender='MALE',
            admission_date=date(2026, 9, 1),
        )
        return StudentEnrollment.objects.create(
            student=student,
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_obj,
            class_arm=arm,
            enrollment_date=date(2026, 9, 1),
        )

    def test_arm_specific_teacher_dashboard_excludes_other_arm_progress_and_roster(self):
        payload = build_staff_dashboard_payload(self.staff_user)

        assignment = payload['teaching_overview']['subject_assignments'][0]
        self.assertEqual(assignment['term_score_progress']['total_entries'], 1)
        self.assertEqual(assignment['term_score_progress']['draft_entries'], 1)
        self.assertEqual(assignment['term_score_progress']['submitted_entries'], 0)
        self.assertEqual(payload['teaching_overview']['total_students_in_authorized_classes'], 1)
        self.assertEqual(payload['teaching_overview']['authorized_students_preview'][0]['class_arm'], 'A')

    def test_arm_specific_teacher_only_sees_examinations_for_assigned_class(self):
        other_class = Class.objects.create(
            name='JSS 2', code='JSS2', education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        excluded_exam = Examination.objects.create(
            name='Other Class Exam',
            academic_session=self.session,
            academic_term=self.term,
            start_date=date(2026, 11, 1),
            end_date=date(2026, 11, 10),
        )
        excluded_exam.applicable_classes.add(other_class)
        included_exam = Examination.objects.create(
            name='Assigned Class Exam',
            academic_session=self.session,
            academic_term=self.term,
            start_date=date(2026, 11, 12),
            end_date=date(2026, 11, 20),
        )
        included_exam.applicable_classes.add(self.class_obj)

        payload = build_staff_dashboard_payload(self.staff_user)

        self.assertEqual(
            [item['name'] for item in payload['recent_academic_activities']['active_term_examinations']],
            ['Assigned Class Exam'],
        )


class ParentDashboardScopeTests(TestCase):
    def test_parent_does_not_receive_class_teacher_from_another_arm(self):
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
            school_code='MIIC-PARENT-SCOPE',
            current_session=session,
            current_term=term,
        )
        class_obj = Class.objects.create(
            name='JSS 1', code='JSS1', education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        arm_a = ClassArm.objects.create(class_obj=class_obj, name='A')
        arm_b = ClassArm.objects.create(class_obj=class_obj, name='B')

        parent = User.objects.create_user(
            login_id='PARENT-SCOPE-001',
            email='parent-scope@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        parent_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.PARENT)
        parent.roles.add(parent_role)
        student_user = User.objects.create_user(
            login_id='STUDENT-PARENT-SCOPE-001',
            email='student-parent-scope@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        student_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STUDENT)
        student_user.roles.add(student_role)
        student = Student.objects.create(
            user=student_user,
            first_name='Child',
            last_name='One',
            date_of_birth=date(2012, 1, 1),
            gender='FEMALE',
            admission_date=date(2026, 9, 1),
        )
        StudentEnrollment.objects.create(
            student=student,
            academic_session=session,
            academic_term=term,
            class_obj=class_obj,
            class_arm=arm_a,
            enrollment_date=date(2026, 9, 1),
        )
        StudentGuardian.objects.create(student=student, guardian=parent)

        teacher_user = User.objects.create_user(
            login_id='STAFF-PARENT-SCOPE-001',
            email='staff-parent-scope@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        staff_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STAFF)
        teacher_user.roles.add(staff_role)
        staff = Staff.objects.create(
            user=teacher_user,
            first_name='Wrong',
            last_name='ArmTeacher',
            gender='MALE',
        )
        TeacherAssignment.objects.create(
            staff=staff,
            academic_session=session,
            class_obj=class_obj,
            class_arm=arm_b,
            assignment_type=TeacherAssignment.AssignmentType.CLASS_TEACHER,
            is_class_teacher=True,
        )

        payload = build_parent_dashboard_payload(parent, session_id=str(session.id))

        self.assertEqual(len(payload['children']), 1)
        self.assertEqual(payload['children'][0]['current_enrollment']['class_arm_name'], 'A')
        self.assertIsNone(payload['children'][0]['current_enrollment']['class_teacher'])
