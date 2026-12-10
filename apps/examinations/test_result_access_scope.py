from datetime import date
from types import SimpleNamespace

from django.test import TestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.accounts.models import Role, User
from apps.academics.models import AcademicSession, AcademicTerm, Class, ClassArm, Subject
from apps.staff.models import Staff, TeacherAssignment
from apps.students.models import Student, StudentEnrollment, StudentGuardian

from .models import ResultWorkflowStatus, StudentResult, StudentTermSummary
from .permissions import CanAccessResultRecord
from .views import StudentResultViewSet, StudentTermSummaryViewSet


class ResultAccessScopeTests(TestCase):
    """Regression coverage for subject, class-teacher, student and parent result access."""

    def setUp(self):
        self.factory = APIRequestFactory()
        self.session = AcademicSession.objects.create(
            name='2098/2099',
            start_date=date(2098, 9, 1),
            end_date=date(2099, 7, 31),
        )
        self.term = AcademicTerm.objects.create(
            session=self.session,
            name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2098, 9, 1),
            end_date=date(2098, 12, 20),
        )
        self.class_obj = Class.objects.create(
            name='Access Test JSS 1',
            code='ACCESS-JSS1',
            education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.arm_a = ClassArm.objects.create(class_obj=self.class_obj, name='A')
        self.arm_b = ClassArm.objects.create(class_obj=self.class_obj, name='B')
        self.math = Subject.objects.create(name='Mathematics', code='ACCESS-MTH')
        self.english = Subject.objects.create(name='English Language', code='ACCESS-ENG')

        self.student_a, self.enrollment_a = self.make_student(
            'STU-ACCESS-001', 'student-a@example.invalid', 'Ada', self.arm_a
        )
        self.student_b, self.enrollment_b = self.make_student(
            'STU-ACCESS-002', 'student-b@example.invalid', 'Bola', self.arm_b
        )

        self.math_a = self.make_result(self.enrollment_a, self.math)
        self.english_a = self.make_result(self.enrollment_a, self.english)
        self.math_b = self.make_result(self.enrollment_b, self.math)
        self.summary_a = StudentTermSummary.objects.create(
            student_enrollment=self.enrollment_a,
            academic_term=self.term,
            status=ResultWorkflowStatus.UNDER_REVIEW,
        )
        self.summary_b = StudentTermSummary.objects.create(
            student_enrollment=self.enrollment_b,
            academic_term=self.term,
            status=ResultWorkflowStatus.UNDER_REVIEW,
        )

    def make_student(self, login_id, email, first_name, arm):
        user = User.objects.create_user(
            login_id=login_id,
            email=email,
            password='Strong-Test-Password-123!',
        )
        student = Student.objects.create(
            user=user,
            first_name=first_name,
            last_name='Access',
            date_of_birth=date(2012, 1, 1),
            gender='FEMALE',
            admission_date=date(2098, 9, 1),
        )
        enrollment = StudentEnrollment.objects.create(
            student=student,
            academic_session=self.session,
            class_obj=self.class_obj,
            class_arm=arm,
            enrollment_date=date(2098, 9, 1),
        )
        return student, enrollment

    def make_result(self, enrollment, subject, status=ResultWorkflowStatus.UNDER_REVIEW):
        return StudentResult.objects.create(
            student_enrollment=enrollment,
            academic_term=self.term,
            subject=subject,
            status=status,
        )

    def make_staff_user(self, login_id, email, first_name):
        user = User.objects.create_user(
            login_id=login_id,
            email=email,
            password='Strong-Test-Password-123!',
        )
        staff_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STAFF)
        user.roles.add(staff_role)
        staff = Staff.objects.create(
            user=user,
            first_name=first_name,
            last_name='Teacher',
            gender='FEMALE',
        )
        return user, staff

    def add_assignment(
        self, staff, *, assignment_type, subject=None, arm=None, is_class_teacher=False
    ):
        return TeacherAssignment.objects.create(
            staff=staff,
            academic_session=self.session,
            class_obj=self.class_obj,
            class_arm=arm,
            subject=subject,
            assignment_type=assignment_type,
            is_class_teacher=is_class_teacher,
            is_active=True,
        )

    def queryset_ids(self, view_class, user):
        view = view_class()
        view.request = SimpleNamespace(user=user)
        return set(view.get_queryset().values_list('id', flat=True))

    def object_permission(self, user, obj):
        request = self.factory.get('/api/v1/examinations/results/')
        request.user = user
        return CanAccessResultRecord().has_object_permission(request, None, obj)

    def retrieve_as(self, view_class, user, object_id):
        request = self.factory.get('/api/v1/examinations/result-record/')
        force_authenticate(request, user=user)
        view = view_class.as_view({'get': 'retrieve'})
        return view(request, pk=str(object_id))

    def test_subject_teacher_only_sees_assigned_subject_not_complete_report_card(self):
        teacher_user, teacher = self.make_staff_user(
            'STF-ACCESS-SUBJ', 'subject-teacher@example.invalid', 'Subject'
        )
        self.add_assignment(
            teacher,
            assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
            subject=self.math,
            arm=self.arm_a,
        )

        visible_results = self.queryset_ids(StudentResultViewSet, teacher_user)
        visible_summaries = self.queryset_ids(StudentTermSummaryViewSet, teacher_user)

        self.assertIn(self.math_a.id, visible_results)
        self.assertNotIn(self.english_a.id, visible_results)
        self.assertNotIn(self.math_b.id, visible_results)
        self.assertEqual(visible_summaries, set())
        self.assertTrue(self.object_permission(teacher_user, self.math_a))
        self.assertFalse(self.object_permission(teacher_user, self.english_a))
        self.assertFalse(self.object_permission(teacher_user, self.summary_a))

        # UUID guessing must not bypass the scoped queryset on retrieve.
        summary_response = self.retrieve_as(
            StudentTermSummaryViewSet, teacher_user, self.summary_a.id
        )
        self.assertEqual(summary_response.status_code, 404)
        other_subject_response = self.retrieve_as(
            StudentResultViewSet, teacher_user, self.english_a.id
        )
        self.assertEqual(other_subject_response.status_code, 404)

    def test_class_teacher_can_see_all_results_and_summaries_in_assigned_arm_only(self):
        teacher_user, teacher = self.make_staff_user(
            'STF-ACCESS-CLASS', 'class-teacher@example.invalid', 'Class'
        )
        self.add_assignment(
            teacher,
            assignment_type=TeacherAssignment.AssignmentType.CLASS_TEACHER,
            arm=self.arm_a,
            is_class_teacher=False,
        )

        visible_results = self.queryset_ids(StudentResultViewSet, teacher_user)
        visible_summaries = self.queryset_ids(StudentTermSummaryViewSet, teacher_user)

        self.assertIn(self.math_a.id, visible_results)
        self.assertIn(self.english_a.id, visible_results)
        self.assertNotIn(self.math_b.id, visible_results)
        self.assertIn(self.summary_a.id, visible_summaries)
        self.assertNotIn(self.summary_b.id, visible_summaries)
        self.assertTrue(self.object_permission(teacher_user, self.summary_a))
        self.assertFalse(self.object_permission(teacher_user, self.summary_b))

    def test_class_supervisor_without_class_teacher_role_does_not_receive_full_results(self):
        supervisor_user, supervisor = self.make_staff_user(
            'STF-ACCESS-SUP', 'supervisor@example.invalid', 'Supervisor'
        )
        self.add_assignment(
            supervisor,
            assignment_type=TeacherAssignment.AssignmentType.CLASS_SUPERVISOR,
            arm=self.arm_a,
        )

        self.assertEqual(self.queryset_ids(StudentResultViewSet, supervisor_user), set())
        self.assertEqual(self.queryset_ids(StudentTermSummaryViewSet, supervisor_user), set())
        self.assertFalse(self.object_permission(supervisor_user, self.math_a))
        self.assertFalse(self.object_permission(supervisor_user, self.summary_a))

    def test_parent_only_sees_published_results_for_linked_children(self):
        parent_user = User.objects.create_user(
            login_id='PARENT-ACCESS-001',
            email='parent-a@example.invalid',
            password='Strong-Test-Password-123!',
        )
        parent_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.PARENT)
        parent_user.roles.add(parent_role)
        StudentGuardian.objects.create(student=self.student_a, guardian=parent_user)

        self.math_a.status = ResultWorkflowStatus.PUBLISHED
        self.math_a.save(update_fields=['status'])
        self.english_a.status = ResultWorkflowStatus.PUBLISHED
        self.english_a.save(update_fields=['status'])
        self.math_b.status = ResultWorkflowStatus.PUBLISHED
        self.math_b.save(update_fields=['status'])
        self.summary_a.status = ResultWorkflowStatus.PUBLISHED
        self.summary_a.save(update_fields=['status'])
        self.summary_b.status = ResultWorkflowStatus.PUBLISHED
        self.summary_b.save(update_fields=['status'])

        visible_results = self.queryset_ids(StudentResultViewSet, parent_user)
        visible_summaries = self.queryset_ids(StudentTermSummaryViewSet, parent_user)

        self.assertIn(self.math_a.id, visible_results)
        self.assertNotIn(self.math_b.id, visible_results)
        self.assertIn(self.english_a.id, visible_results)
        self.assertIn(self.summary_a.id, visible_summaries)
        self.assertNotIn(self.summary_b.id, visible_summaries)
        self.assertTrue(self.object_permission(parent_user, self.math_a))
        self.assertFalse(self.object_permission(parent_user, self.math_b))
        self.assertTrue(self.object_permission(parent_user, self.english_a))
        self.assertTrue(self.object_permission(parent_user, self.summary_a))
        self.assertFalse(self.object_permission(parent_user, self.summary_b))

        unrelated_result_response = self.retrieve_as(
            StudentResultViewSet, parent_user, self.math_b.id
        )
        unrelated_summary_response = self.retrieve_as(
            StudentTermSummaryViewSet, parent_user, self.summary_b.id
        )
        self.assertEqual(unrelated_result_response.status_code, 404)
        self.assertEqual(unrelated_summary_response.status_code, 404)

    def test_student_only_sees_own_published_results_and_summary(self):
        student_user = self.student_a.user
        student_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STUDENT)
        student_user.roles.add(student_role)

        self.math_a.status = ResultWorkflowStatus.PUBLISHED
        self.math_a.save(update_fields=['status'])
        self.english_a.status = ResultWorkflowStatus.PUBLISHED
        self.english_a.save(update_fields=['status'])
        self.math_b.status = ResultWorkflowStatus.PUBLISHED
        self.math_b.save(update_fields=['status'])
        self.summary_a.status = ResultWorkflowStatus.PUBLISHED
        self.summary_a.save(update_fields=['status'])
        self.summary_b.status = ResultWorkflowStatus.PUBLISHED
        self.summary_b.save(update_fields=['status'])

        visible_results = self.queryset_ids(StudentResultViewSet, student_user)
        visible_summaries = self.queryset_ids(StudentTermSummaryViewSet, student_user)

        self.assertIn(self.math_a.id, visible_results)
        self.assertNotIn(self.math_b.id, visible_results)
        self.assertIn(self.english_a.id, visible_results)
        self.assertIn(self.summary_a.id, visible_summaries)
        self.assertNotIn(self.summary_b.id, visible_summaries)
        self.assertTrue(self.object_permission(student_user, self.math_a))
        self.assertFalse(self.object_permission(student_user, self.math_b))
        self.assertTrue(self.object_permission(student_user, self.summary_a))
        self.assertFalse(self.object_permission(student_user, self.summary_b))

    def test_parent_and_student_cannot_open_summary_if_any_subject_result_is_unpublished(self):
        parent_user = User.objects.create_user(
            login_id='PARENT-ACCESS-MIXED',
            email='parent-mixed@example.invalid',
            password='Strong-Test-Password-123!',
        )
        parent_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.PARENT)
        parent_user.roles.add(parent_role)
        StudentGuardian.objects.create(student=self.student_a, guardian=parent_user)

        student_user = self.student_a.user
        student_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STUDENT)
        student_user.roles.add(student_role)

        self.math_a.status = ResultWorkflowStatus.PUBLISHED
        self.math_a.save(update_fields=['status'])
        # English remains UNDER_REVIEW while the term summary is published.
        self.summary_a.status = ResultWorkflowStatus.PUBLISHED
        self.summary_a.save(update_fields=['status'])

        for user in (parent_user, student_user):
            visible_summaries = self.queryset_ids(StudentTermSummaryViewSet, user)
            self.assertNotIn(self.summary_a.id, visible_summaries)
            self.assertFalse(self.object_permission(user, self.summary_a))
            response = self.retrieve_as(
                StudentTermSummaryViewSet, user, self.summary_a.id
            )
            self.assertEqual(response.status_code, 404)

    def make_admin_user(self):
        user = User.objects.create_user(
            login_id='ADM-ACCESS-001',
            email='admin-access@example.invalid',
            password='Strong-Test-Password-123!',
        )
        admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        user.roles.add(admin_role)
        return user

    def test_admin_can_edit_remarks_before_approval_and_change_is_audited(self):
        from unittest.mock import patch

        admin_user = self.make_admin_user()
        request = self.factory.patch(
            f'/api/v1/examinations/term-summaries/{self.summary_a.id}/',
            {'principal_remarks': 'Continue working hard.'},
            format='json',
        )
        force_authenticate(request, user=admin_user)
        view = StudentTermSummaryViewSet.as_view({'patch': 'partial_update'})

        with patch('apps.examinations.views.log_audit_event') as audit_mock:
            response = view(request, pk=str(self.summary_a.id))

        self.assertEqual(response.status_code, 200, getattr(response, 'data', None))
        self.summary_a.refresh_from_db()
        self.assertEqual(self.summary_a.principal_remarks, 'Continue working hard.')
        audit_mock.assert_called_once()

    def test_approved_or_published_report_card_remarks_cannot_be_changed_directly(self):
        admin_user = self.make_admin_user()
        self.summary_a.status = ResultWorkflowStatus.PUBLISHED
        self.summary_a.principal_remarks = 'Previously approved remark.'
        self.summary_a.save(update_fields=['status', 'principal_remarks'])

        request = self.factory.patch(
            f'/api/v1/examinations/term-summaries/{self.summary_a.id}/',
            {'principal_remarks': 'Attempted post-publication change.'},
            format='json',
        )
        force_authenticate(request, user=admin_user)
        response = StudentTermSummaryViewSet.as_view({'patch': 'partial_update'})(
            request, pk=str(self.summary_a.id)
        )

        self.assertEqual(response.status_code, 400)
        self.summary_a.refresh_from_db()
        self.assertEqual(self.summary_a.principal_remarks, 'Previously approved remark.')

    def test_direct_term_summary_creation_and_deletion_are_disabled(self):
        admin_user = self.make_admin_user()
        delete_request = self.factory.delete(
            f'/api/v1/examinations/term-summaries/{self.summary_a.id}/'
        )
        force_authenticate(delete_request, user=admin_user)
        delete_response = StudentTermSummaryViewSet.as_view({'delete': 'destroy'})(
            delete_request, pk=str(self.summary_a.id)
        )
        self.assertEqual(delete_response.status_code, 405)
        self.assertTrue(StudentTermSummary.objects.filter(pk=self.summary_a.id).exists())

        create_request = self.factory.post(
            '/api/v1/examinations/term-summaries/', {}, format='json'
        )
        force_authenticate(create_request, user=admin_user)
        create_response = StudentTermSummaryViewSet.as_view({'post': 'create'})(
            create_request
        )
        self.assertEqual(create_response.status_code, 405)

    def test_direct_put_update_is_disabled(self):
        admin_user = self.make_admin_user()
        request = self.factory.put(
            f'/api/v1/examinations/term-summaries/{self.summary_a.id}/',
            {'principal_remarks': 'Full replacement attempt.'},
            format='json',
        )
        force_authenticate(request, user=admin_user)
        response = StudentTermSummaryViewSet.as_view({'put': 'update'})(
            request, pk=str(self.summary_a.id)
        )
        self.assertEqual(response.status_code, 405)
