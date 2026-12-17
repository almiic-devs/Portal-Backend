"""Saved gradebook rows remain visible after the curriculum has changed."""
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from rest_framework.test import force_authenticate

from apps.academics.models import AcademicTerm, ClassSubject, Subject
from apps.staff.models import TeacherAssignment
from apps.staff.views import TeacherAssignmentViewSet
from apps.students.models import StudentEnrollment, StudentEnrollmentSubject
from . import test_subject_performance_analytics as fixtures
from .models import StudentResult, StudentScore
from .subject_performance_views import SubjectPerformanceAnalyticsView


class HistoricalGradebookTests(TestCase):
    fixture = fixtures.SubjectPerformanceAnalyticsTests
    make_student = fixture.make_student
    add_score = fixture.add_score

    def setUp(self):
        self.fixture.setUp(self)
        patcher = patch('django.utils.timezone.localdate', return_value=date(2027, 1, 10))
        patcher.start()
        self.addCleanup(patcher.stop)

    def gradebook(self, arm=None):
        params = {'academic_term': self.term.pk, 'class_obj': self.class_obj.pk,
                  'subject': self.subject.pk, 'historical': '1'}
        if arm:
            params['class_arm'] = arm.pk
        request = self.factory.get('/gradebook/', params)
        force_authenticate(request, user=self.teacher_user)
        return SubjectPerformanceAnalyticsView.as_view()(request)

    def test_history_uses_saved_results_and_marks_not_current_registrations(self):
        result_only = self.make_student('HIST-RESULT', 'Recorded', self.arm_a)
        self.make_student('HIST-LATE', 'Later', self.arm_a)
        StudentResult.objects.create(
            student_enrollment=result_only, academic_term=self.term, subject=self.subject,
            status='PUBLISHED', ca_total=Decimal('30.00'), exam_score=Decimal('49.00'),
            total_score=Decimal('79.00'), grade='A', grade_point=5, remark='Recorded',
        )
        StudentEnrollment.objects.filter(pk__in=[self.student_a.pk, self.student_b.pk]).update(
            subjects_confirmed=False, subjects_submitted=False, status='COMPLETED',
        )
        StudentEnrollmentSubject.objects.filter(student_enrollment__in=[self.student_a, self.student_b]).delete()
        ClassSubject.objects.filter(pk=self.class_subject.pk).update(is_active=False)
        self.ca.is_active = False
        self.ca.save(update_fields=['is_active'])
        before = list(StudentScore.objects.values()), list(StudentResult.objects.values())
        response = self.gradebook(self.arm_a)
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data['data']
        self.assertTrue(data['academic_context']['historical'])
        rows = {r['admission_number']: r for r in data['students']}
        self.assertEqual(set(rows), {'STU-ANALYTICS-A', 'STU-ANALYTICS-B', 'HIST-RESULT'})
        self.assertEqual(rows['STU-ANALYTICS-A']['total_score'], '80.00')
        self.assertEqual(rows['HIST-RESULT']['total_score'], '79.00')
        self.assertEqual(rows['HIST-RESULT']['remark'], 'Recorded')
        self.assertEqual(before, (list(StudentScore.objects.values()), list(StudentResult.objects.values())))
        self.assertEqual(self.gradebook(self.arm_b).status_code, 403)

    def test_history_requires_ended_term_and_active_teacher_assignment(self):
        AcademicTerm.objects.filter(pk=self.term.pk).update(is_current=True)
        self.assertEqual(self.gradebook(self.arm_a).status_code, 400)
        AcademicTerm.objects.filter(pk=self.term.pk).update(is_current=False)
        TeacherAssignment.objects.filter(staff=self.staff).update(is_active=False)
        self.assertEqual(self.gradebook(self.arm_a).status_code, 403)

    def test_assignment_discovery_opt_in_for_archived_subject(self):
        Subject.objects.filter(pk=self.subject.pk).update(is_active=False)
        ClassSubject.objects.filter(pk=self.class_subject.pk).update(is_active=False)
        def get(params):
            request = self.factory.get('/assignments/', params)
            force_authenticate(request, user=self.teacher_user)
            return TeacherAssignmentViewSet.as_view({'get': 'my_score_entry_assignments'})(request)
        normal = get({})
        history = get({'include_history': '1'})
        self.assertEqual(normal.status_code, 200)
        self.assertEqual(history.status_code, 200)
        self.assertEqual(len(normal.data), 0)
        self.assertEqual(len(history.data), 1)
        self.assertEqual(history.data[0]['historical_gradebook_term_ids'], [str(self.term.pk)])
