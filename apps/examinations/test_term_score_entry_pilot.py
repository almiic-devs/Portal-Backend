from datetime import date
from decimal import Decimal
from io import StringIO
import json

from django.core.management import call_command
from django.test import TestCase, override_settings
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.accounts.models import Role, User
from apps.academics.models import (
    AcademicSession, AcademicTerm, Class, ClassArm, ClassSubject, Subject,
    TermSubjectOffering, TermStudentRegistration, TermStudentSubject,
)
from apps.staff.models import Staff, TeacherAssignment
from apps.staff.views import TeacherAssignmentViewSet
from apps.students.models import Student, StudentEnrollment

from .models import AssessmentComponent, StudentScore
from .serializers import StudentScoreSerializer
from .services import record_bulk_student_scores, submit_subject_scores
from .term_subjects import term_curriculum_is_active
from .views import AssessmentComponentViewSet, StudentScoreViewSet


class TermScoreEntryPilotTests(TestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.session = AcademicSession.objects.create(
            name='2099/2100', start_date=date(2099, 9, 1), end_date=date(2100, 7, 31),
        )
        self.term = AcademicTerm.objects.create(
            session=self.session, name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2099, 9, 1), end_date=date(2099, 12, 20),
        )
        self.second_term = AcademicTerm.objects.create(
            session=self.session, name=AcademicTerm.TermChoices.SECOND,
            start_date=date(2100, 1, 6), end_date=date(2100, 4, 1),
        )
        self.class_obj = Class.objects.create(
            name='Pilot JSS 1', code='PILOT-JSS1',
            education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.arm_a = ClassArm.objects.create(class_obj=self.class_obj, name='A')
        self.arm_b = ClassArm.objects.create(class_obj=self.class_obj, name='B')
        self.subject = Subject.objects.create(name='Pilot Yoruba', code='PILOT-YOR')
        self.legacy = ClassSubject.objects.create(
            academic_session=self.session, class_obj=self.class_obj, subject=self.subject,
            is_compulsory=True,
        )
        self.component = AssessmentComponent.objects.create(
            academic_session=self.session, academic_term=self.term,
            class_obj=self.class_obj, category='EXAMINATION', name='Pilot Exam', code='PILOT-EX',
            maximum_score=100, weight_percentage=100, is_active=True,
        )
        self.teacher_user = User.objects.create_user(
            login_id='PILOT-TEACHER', email='pilot-teacher@example.invalid', password='Test-password-12345',
        )
        role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STAFF)
        self.teacher_user.roles.add(role)
        self.staff = Staff.objects.create(
            user=self.teacher_user, first_name='Pilot', last_name='Teacher', gender='FEMALE',
        )
        self.assignment = TeacherAssignment.objects.create(
            staff=self.staff, academic_session=self.session, class_obj=self.class_obj,
            class_arm=None, subject=self.subject,
            assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
        )
        self.a = self.enroll('A', self.arm_a, 'SCIENCE')
        self.b = self.enroll('B', self.arm_b, 'GENERAL')
        self.offering = TermSubjectOffering.objects.create(
            academic_term=self.term, class_obj=self.class_obj, subject=self.subject,
            is_assessed=True, is_compulsory=True, available_tracks=['GENERAL'],
        )
        self.scope = f'{self.term.pk}:{self.class_obj.pk}'

    def enroll(self, suffix, arm, track):
        user = User.objects.create_user(
            login_id=f'PILOT-{suffix}', email=f'pilot-{suffix}@example.invalid',
            password='Test-password-12345',
        )
        student = Student.objects.create(
            user=user, first_name=suffix, last_name='Learner', gender='FEMALE',
            date_of_birth=date(2012, 1, 1), admission_date=date(2099, 9, 1),
        )
        return StudentEnrollment.objects.create(
            student=student, academic_session=self.session, class_obj=self.class_obj,
            class_arm=arm, academic_track=track, enrollment_date=date(2099, 9, 1),
        )

    def registration(self, enrollment, status=TermStudentRegistration.Status.CONFIRMED, selected=True):
        reg = TermStudentRegistration.objects.create(
            academic_term=self.term, student_enrollment=enrollment,
            academic_track=enrollment.academic_track, status=status,
        )
        if selected:
            TermStudentSubject.objects.create(registration=reg, offering=self.offering)
        return reg

    def pilot(self):
        return override_settings(DEBUG=True, TERM_SUBJECT_SCORE_ENTRY_SCOPES=[self.scope])

    def request(self, components=False, arm=None):
        params = {
            'academic_term': str(self.term.pk), 'class_obj': str(self.class_obj.pk),
            'subject': str(self.subject.pk),
        }
        if arm:
            params['class_arm'] = str(arm.pk)
        if not components:
            params['assessment_component'] = str(self.component.pk)
        req = self.factory.get('/score-entry/', params)
        force_authenticate(req, user=self.teacher_user)
        if components:
            return AssessmentComponentViewSet.as_view({'get': 'for_score_entry'})(req)
        return StudentScoreViewSet.as_view({'get': 'score_sheet'})(req)

    def rows(self, arm=None):
        response = self.request(arm=arm)
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data['data']
        return {row['student_enrollment']: row for row in data['rows']}, data

    def save(self, enrollment, arm=None):
        payload = {
            'academic_term': self.term.pk, 'class_obj': self.class_obj.pk,
            'subject': self.subject.pk, 'assessment_component': self.component.pk,
            'scores': [{'student_enrollment': enrollment.pk, 'score': Decimal('71.00')}],
        }
        if arm:
            payload['class_arm'] = arm.pk
        return record_bulk_student_scores(payload, self.teacher_user)[0]

    def submit(self, arm=None):
        return submit_subject_scores(
            self.term.pk, self.class_obj.pk, self.subject.pk, self.teacher_user,
            class_arm_id=arm.pk if arm else None,
        )

    def test_partial_import_does_not_switch_live_roster_or_hide_existing_scores(self):
        self.registration(self.a)
        with override_settings(DEBUG=True, TERM_SUBJECT_SCORE_ENTRY_SCOPES=[]):
            score = self.save(self.b)
            rows, _ = self.rows()
            self.assertEqual(set(rows), {str(self.a.pk), str(self.b.pk)})
            self.assertEqual(rows[str(self.b.pk)]['score_id'], str(score.pk))
        with override_settings(DEBUG=False, TERM_SUBJECT_SCORE_ENTRY_SCOPES=[self.scope]):
            rows, _ = self.rows()
            self.assertEqual(set(rows), {str(self.a.pk), str(self.b.pk)})

    def test_pilot_only_selects_exact_term_class_and_does_not_fall_back(self):
        with self.pilot():
            self.assertTrue(term_curriculum_is_active(self.term, self.class_obj))
            self.assertFalse(term_curriculum_is_active(self.second_term, self.class_obj))
            self.offering.is_active = False
            self.offering.save(update_fields=['is_active'])
            self.assertEqual(self.request().status_code, 400)
            with self.assertRaises(ValidationError):
                self.save(self.a)

    def test_jss_compulsory_is_class_wide_across_arms_and_existing_score_identity_is_preserved(self):
        self.registration(self.a)
        self.registration(self.b)
        with override_settings(DEBUG=False):
            previous = self.save(self.a)
        with self.pilot():
            rows, _ = self.rows()
            self.assertEqual(set(rows), {str(self.a.pk), str(self.b.pk)})
            self.assertEqual(rows[str(self.a.pk)]['score_id'], str(previous.pk))
            self.assertEqual(self.save(self.a).pk, previous.pk)
            self.save(self.b)
            self.assertEqual(self.submit(), 2)
        self.assertEqual(StudentScore.objects.count(), 2)
        previous.refresh_from_db()
        self.assertEqual(previous.status, StudentScore.ScoreSubmissionStatus.SUBMITTED)

    def test_arm_authority_and_pending_registration_without_subject_link(self):
        self.registration(self.a)
        self.registration(self.b, TermStudentRegistration.Status.DRAFT, selected=False)
        with self.pilot():
            rows, data = self.rows()
            self.assertEqual(set(rows), {str(self.a.pk)})
            self.assertEqual(data['unconfirmed_enrollment_count'], 1)
            with self.assertRaises(ValidationError):
                self.save(self.b)
            self.assignment.class_arm = self.arm_a
            self.assignment.save(update_fields=['class_arm'])
            self.assertEqual(self.request(arm=self.arm_b).status_code, 403)
            self.assertEqual(self.request().status_code, 403)
            with self.assertRaises(PermissionDenied):
                self.save(self.b, self.arm_b)

    def test_missing_registration_is_counted_and_not_score_eligible(self):
        self.registration(self.a)
        with self.pilot():
            rows, data = self.rows()
            self.assertEqual(set(rows), {str(self.a.pk)})
            self.assertEqual(data['unconfirmed_enrollment_count'], 1)
            with self.assertRaises(ValidationError):
                self.save(self.b)
            self.save(self.a)
            self.assertEqual(self.submit(), 1)

    def test_senior_track_rules_use_term_snapshot_in_every_score_path(self):
        self.class_obj.education_level = Class.EducationLevel.SENIOR_SECONDARY
        self.class_obj.save(update_fields=['education_level'])
        self.registration(self.a)
        self.registration(self.b)
        with self.pilot():
            rows, _ = self.rows()
            self.assertEqual(set(rows), {str(self.b.pk)})
            with self.assertRaises(ValidationError):
                self.save(self.a)
            serializer = StudentScoreSerializer(data={
                'student_enrollment': str(self.a.pk), 'academic_term': str(self.term.pk),
                'subject': str(self.subject.pk), 'assessment_component': str(self.component.pk),
                'score': '72.00',
            })
            self.assertFalse(serializer.is_valid(), serializer.errors)
            self.assertIn('student_enrollment', serializer.errors)
            self.save(self.b)
            self.assertEqual(self.submit(), 1)

    def test_unassessed_offering_rejected_in_components_sheet_bulk_submit_and_serializer(self):
        self.registration(self.a)
        self.offering.is_assessed = False
        self.offering.save(update_fields=['is_assessed'])
        with self.pilot():
            self.assertEqual(self.request(components=True).status_code, 400)
            self.assertEqual(self.request().status_code, 400)
            with self.assertRaises(ValidationError):
                self.save(self.a)
            with self.assertRaises(ValidationError):
                self.submit()
            serializer = StudentScoreSerializer(data={
                'student_enrollment': str(self.a.pk), 'academic_term': str(self.term.pk),
                'subject': str(self.subject.pk), 'assessment_component': str(self.component.pk),
                'score': '72.00',
            })
            self.assertFalse(serializer.is_valid(), serializer.errors)
            self.assertIn('subject', serializer.errors)
        self.assertEqual(StudentScore.objects.count(), 0)

    def test_component_lookup_uses_pilot_offering_not_legacy_subject(self):
        self.registration(self.a)
        self.legacy.is_active = False
        self.legacy.save(update_fields=['is_active'])
        with self.pilot():
            self.assertEqual(self.request(components=True).status_code, 200)
            self.assertEqual(self.request().status_code, 200)
            self.save(self.a)

    def test_audit_detects_missing_roster_and_existing_scores_without_modification(self):
        self.registration(self.a)
        with override_settings(DEBUG=False):
            score = self.save(self.b)
        output = StringIO()
        call_command('audit_term_score_entry', term=str(self.term.pk), stdout=output)
        self.assertIn('REVIEW REQUIRED', output.getvalue())
        self.assertIn("'missing_registrations': 1", output.getvalue())
        self.assertIn("'missing_legacy_pairs': 1", output.getvalue())
        self.assertIn("'saved_score_rows_not_eligible': 1", output.getvalue())
        self.registration(self.b)
        output = StringIO()
        call_command('audit_term_score_entry', term=str(self.term.pk), stdout=output)
        self.assertIn('MATCH', output.getvalue())
        self.assertIn(self.scope, output.getvalue())
        self.assertTrue(StudentScore.objects.filter(pk=score.pk, score=Decimal('71.00')).exists())
        self.assertEqual(TermStudentRegistration.objects.count(), 2)


    def assignment_options(self):
        request = self.factory.get('/api/v1/staff/assignments/my-score-entry-assignments/')
        force_authenticate(request, user=self.teacher_user)
        response = TeacherAssignmentViewSet.as_view({'get': 'my_score_entry_assignments'})(request)
        self.assertEqual(response.status_code, 200, response.data)
        return {row['id']: row for row in response.data}

    def test_assignment_selector_only_restricts_the_exact_pilot_term(self):
        self.offering.is_assessed = False
        self.offering.save(update_fields=['is_assessed'])
        # Session assignment remains available, so other terms remain selectable.
        with self.pilot():
            row = self.assignment_options()[str(self.assignment.pk)]
            self.assertEqual(row['unavailable_score_entry_term_ids'], [str(self.term.pk)])
            self.assertNotIn(str(self.second_term.pk), row['unavailable_score_entry_term_ids'])
            self.assertEqual(self.request(components=True).status_code, 400)
        with override_settings(DEBUG=False, TERM_SUBJECT_SCORE_ENTRY_SCOPES=[self.scope]):
            self.assertEqual(self.assignment_options()[str(self.assignment.pk)]['unavailable_score_entry_term_ids'], [])
            self.assertEqual(self.request(components=True).status_code, 200)

    def test_assignment_selector_missing_offering_never_falls_back_in_pilot(self):
        self.offering.delete()
        with self.pilot():
            row = self.assignment_options()[str(self.assignment.pk)]
            self.assertEqual(row['unavailable_score_entry_term_ids'], [str(self.term.pk)])
        # Importing a term offering alone does not change a legacy selector.
        self.offering = TermSubjectOffering.objects.create(
            academic_term=self.term, class_obj=self.class_obj, subject=self.subject,
            is_assessed=True,
        )
        with self.pilot():
            self.assertEqual(self.assignment_options()[str(self.assignment.pk)]['unavailable_score_entry_term_ids'], [])

    def readiness(self):
        output = StringIO()
        call_command(
            'audit_term_curriculum_readiness', term=str(self.term.pk),
            class_id=str(self.class_obj.pk), stdout=output,
        )
        return json.loads(next(line for line in output.getvalue().splitlines() if line.startswith('{')))

    def test_readiness_reports_hidden_scores_and_missing_registrations_without_mutation(self):
        self.registration(self.b)
        with override_settings(DEBUG=False):
            self.save(self.a)
        before = list(StudentScore.objects.order_by('pk').values())
        report = self.readiness()
        self.assertEqual(report['status'], 'REVIEW REQUIRED')
        self.assertEqual(report['counts']['missing_registrations'], 1)
        self.assertEqual(report['counts']['active_scores_outside_term_subjects'], 1)
        self.assertEqual(list(StudentScore.objects.order_by('pk').values()), before)
        self.assertEqual(TermStudentRegistration.objects.count(), 1)

    def test_readiness_checks_teacher_coverage_and_component_weights(self):
        self.registration(self.a)  # JSS stored SCIENCE is deliberately different.
        self.registration(self.b)
        TermStudentRegistration.objects.filter(
            academic_term=self.term, student_enrollment=self.a,
        ).update(academic_track='GENERAL')
        self.assertEqual(self.readiness()['status'], 'PREFLIGHT MATCH')
        TeacherAssignment.objects.filter(pk=self.assignment.pk).update(is_active=False)
        AssessmentComponent.objects.filter(pk=self.component.pk).update(weight_percentage=90)
        report = self.readiness()
        self.assertEqual(report['status'], 'REVIEW REQUIRED')
        self.assertEqual(report['counts']['pairs_without_teacher_assignment'], 2)
        self.assertIn('invalid_assessment_component_weight_total', report['review'])
