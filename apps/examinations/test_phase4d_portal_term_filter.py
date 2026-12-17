"""Published reports and holds must remain isolated by the selected term UUID."""
from datetime import date
from django.test import TestCase

from apps.academics.models import AcademicTerm
from . import test_result_publication_holds as fixtures
from .models import ResultPublicationHold, StudentTermSummary, ResultWorkflowStatus


class PortalTermFilterTests(TestCase):
    setUp = fixtures.ResultPublicationHoldAccessTests.setUp

    def test_exact_term_for_student_and_linked_parent(self):
        second = AcademicTerm.objects.create(
            session=self.session, name='SECOND',
            start_date=date(2027, 1, 11), end_date=date(2027, 4, 26),
        )
        second_summary = StudentTermSummary.objects.create(
            student_enrollment=self.enrollment, academic_term=second,
            status=ResultWorkflowStatus.PUBLISHED,
        )
        ResultPublicationHold.objects.create(
            student=self.student, academic_term=second,
            reason_code=ResultPublicationHold.ReasonCode.DOCUMENTATION,
            reason='Pending documentation', placed_by=self.admin_user,
        )
        for account, expected in ((self.student_user, {str(self.summary.pk)}),
                                  (self.parent_user, {str(self.summary.pk), str(self.other_summary.pk)})):
            self.client.force_authenticate(account)
            params = {'academic_session_name': self.session.name, 'academic_term': str(self.term.pk)}
            first = self.client.get('/api/v1/examinations/term-summaries/', params)
            self.assertEqual(first.status_code, 200, first.data)
            self.assertEqual({r['id'] for r in first.data['results']}, expected)
            holds = self.client.get('/api/v1/examinations/publication-holds/my-status/', params)
            self.assertEqual(holds.data['results'], [])
            params['academic_term'] = str(second.pk)
            held = self.client.get('/api/v1/examinations/term-summaries/', params)
            self.assertEqual(held.data['results'], [])
            holds = self.client.get('/api/v1/examinations/publication-holds/my-status/', params)
            self.assertEqual([r['academic_term'] for r in holds.data['results']], [str(second.pk)])
        self.assertTrue(StudentTermSummary.objects.filter(pk=second_summary.pk).exists())
