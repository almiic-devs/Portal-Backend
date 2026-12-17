from datetime import date
from decimal import Decimal

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.accounts.models import Role, User
from apps.academics.models import (
    AcademicSession, AcademicTerm, Class, ClassArm, ClassSubject, Subject,
    TermSubjectOffering, TermStudentRegistration, TermStudentSubject,
)
from apps.staff.models import Staff, TeacherAssignment
from apps.students.models import Student, StudentEnrollment, StudentEnrollmentSubject

from .models import AssessmentComponent, ResultWorkflowAudit, ResultWorkflowStatus, StudentScore
from .monitoring import build_score_submission_monitor
from .monitoring_views import ScoreSubmissionMonitorView


class ScoreSubmissionMonitorTests(TestCase):
    def setUp(self):
        self.session = AcademicSession.objects.create(
            name="2098/2099",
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
            name="Monitor JSS 1",
            code="MON-JSS1",
            education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.arm_a = ClassArm.objects.create(class_obj=self.class_obj, name="A")
        self.arm_b = ClassArm.objects.create(class_obj=self.class_obj, name="B")
        self.subject = Subject.objects.create(name="Mathematics", code="MON-MTH")
        ClassSubject.objects.create(
            class_obj=self.class_obj,
            subject=self.subject,
            is_active=True,
        )
        self.ca1 = AssessmentComponent.objects.create(
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_obj,
            category="CA",
            name="First CA",
            code="MON-CA1",
            maximum_score=10,
            weight_percentage=50,
            display_order=1,
            is_active=True,
        )
        self.exam = AssessmentComponent.objects.create(
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_obj,
            category="EXAMINATION",
            name="Examination",
            code="MON-EXAM",
            maximum_score=50,
            weight_percentage=50,
            display_order=2,
            is_active=True,
        )

        self.teacher_user = User.objects.create_user(
            login_id="STF-MON-001",
            email="monitor-teacher@example.invalid",
            password="A-Strong-Test-Password-123",
        )
        self.teacher = Staff.objects.create(
            user=self.teacher_user,
            first_name="Ada",
            last_name="Teacher",
            gender="FEMALE",
        )
        TeacherAssignment.objects.create(
            staff=self.teacher,
            academic_session=self.session,
            class_obj=self.class_obj,
            class_arm=self.arm_a,
            subject=self.subject,
            assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
            is_active=True,
        )

        self.enrollment_a1 = self.create_enrollment("MON-STU-001", "Ada", self.arm_a)
        self.enrollment_a2 = self.create_enrollment("MON-STU-002", "Bola", self.arm_a)
        self.enrollment_b1 = self.create_enrollment("MON-STU-003", "Chika", self.arm_b)

        self.create_score(
            self.enrollment_a1, self.ca1, score="8.00",
            status=StudentScore.ScoreSubmissionStatus.SUBMITTED,
        )
        self.create_score(
            self.enrollment_a1, self.exam, absent=True,
            status=StudentScore.ScoreSubmissionStatus.DRAFT,
        )
        self.create_score(
            self.enrollment_a2, self.ca1, score="7.00",
            status=StudentScore.ScoreSubmissionStatus.SUBMITTED,
        )
        # A2 has no examination record: this is one missing expected entry.
        self.create_score(
            self.enrollment_b1, self.ca1, score="6.00",
            status=StudentScore.ScoreSubmissionStatus.DRAFT,
        )
        self.create_score(
            self.enrollment_b1, self.exam, exempted=True,
            status=StudentScore.ScoreSubmissionStatus.SUBMITTED,
        )

    def create_enrollment(self, login_id, first_name, arm, track=StudentEnrollment.AcademicTrack.GENERAL):
        user = User.objects.create_user(
            login_id=login_id,
            email=f"{login_id.lower()}@example.invalid",
            password="A-Strong-Test-Password-123",
        )
        student = Student.objects.create(
            user=user,
            first_name=first_name,
            last_name="Learner",
            date_of_birth=date(2012, 1, 1),
            gender="FEMALE",
            admission_date=date(2098, 9, 1),
        )
        return StudentEnrollment.objects.create(
            student=student,
            academic_session=self.session,
            class_obj=self.class_obj,
            class_arm=arm,
            enrollment_date=date(2098, 9, 1),
            academic_track=track,
        )

    def create_score(self, enrollment, component, *, score=None, absent=False, exempted=False, status):
        return StudentScore.objects.create(
            student_enrollment=enrollment,
            academic_term=self.term,
            subject=self.subject,
            assessment_component=component,
            score=Decimal(score) if score is not None else None,
            is_absent=absent,
            is_exempted=exempted,
            max_score_snapshot=component.maximum_score,
            weight_snapshot=component.weight_percentage,
            status=status,
            submitted_at=timezone.now() if status == StudentScore.ScoreSubmissionStatus.SUBMITTED else None,
        )

    def test_monitor_aggregates_expected_entries_per_arm_and_component(self):
        data = build_score_submission_monitor(self.term, self.class_obj)

        self.assertEqual(data["active_students_count"], 3)
        self.assertEqual(data["active_subjects_count"], 1)
        self.assertEqual(data["active_components_count"], 2)
        self.assertEqual(len(data["subjects"]), 2)

        by_arm = {row["class_arm_name"]: row for row in data["subjects"]}
        arm_a = by_arm["A"]
        self.assertEqual(arm_a["expected_students"], 2)
        self.assertEqual(arm_a["expected_entries"], 4)
        self.assertEqual(arm_a["saved_entries"], 3)
        self.assertEqual(arm_a["submitted_entries"], 2)
        self.assertEqual(arm_a["draft_entries"], 1)
        self.assertEqual(arm_a["missing_entries"], 1)
        self.assertEqual(arm_a["absent_entries"], 1)
        self.assertEqual(arm_a["status"], "IN_PROGRESS")
        self.assertEqual(arm_a["teachers"][0]["login_id"], "STF-MON-001")

        component_rows = {row["code"]: row for row in arm_a["components"]}
        self.assertEqual(component_rows["MON-CA1"]["status"], "SUBMITTED")
        self.assertEqual(component_rows["MON-EXAM"]["missing_entries"], 1)
        self.assertEqual(component_rows["MON-EXAM"]["absent_entries"], 1)

        arm_b = by_arm["B"]
        self.assertEqual(arm_b["expected_entries"], 2)
        self.assertEqual(arm_b["saved_entries"], 2)
        self.assertEqual(arm_b["submitted_entries"], 1)
        self.assertEqual(arm_b["draft_entries"], 1)
        self.assertEqual(arm_b["exempted_entries"], 1)
        self.assertEqual(arm_b["status"], "READY_TO_SUBMIT")

    def test_monitor_excludes_unavailable_and_unconfirmed_track_students_from_subject_totals(self):
        # Track restrictions apply to senior secondary, not JSS. Exercise
        # the intended rule rather than defeating JSS's common curriculum.
        self.class_obj.education_level = Class.EducationLevel.SENIOR_SECONDARY
        self.class_obj.save(update_fields=['education_level'])
        class_subject = ClassSubject.objects.get(
            academic_session=self.session,
            class_obj=self.class_obj,
            subject=self.subject,
        )
        class_subject.available_tracks = ['ARTS', 'COMMERCIAL', 'GENERAL']
        class_subject.save(update_fields=['available_tracks'])
        science_enrollment = self.create_enrollment(
            'MON-STU-SCI', 'Science', self.arm_a,
            track=StudentEnrollment.AcademicTrack.SCIENCE,
        )

        data = build_score_submission_monitor(self.term, self.class_obj)
        arm_a = next(row for row in data['subjects'] if row['class_arm_name'] == 'A')

        self.assertEqual(data['active_students_count'], 4)
        self.assertEqual(data['unconfirmed_students_count'], 1)
        self.assertEqual(arm_a['expected_students'], 2)
        self.assertFalse(StudentEnrollmentSubject.objects.filter(
            student_enrollment=science_enrollment,
            class_subject=class_subject,
        ).exists())
        science_enrollment.refresh_from_db()
        self.assertFalse(science_enrollment.subjects_confirmed)

    def test_junior_monitor_keeps_common_curriculum_despite_stale_tracks(self):
        class_subject = ClassSubject.objects.get(
            academic_session=self.session,
            class_obj=self.class_obj,
            subject=self.subject,
        )
        class_subject.available_tracks = ['ARTS', 'COMMERCIAL', 'GENERAL']
        class_subject.save(update_fields=['available_tracks'])
        science_enrollment = self.create_enrollment(
            'MON-STU-SCI', 'Science', self.arm_a,
            track=StudentEnrollment.AcademicTrack.SCIENCE,
        )

        data = build_score_submission_monitor(self.term, self.class_obj)
        arm_a = next(row for row in data['subjects'] if row['class_arm_name'] == 'A')
        self.assertEqual(data['active_students_count'], 4)
        self.assertEqual(data['unconfirmed_students_count'], 0)
        self.assertEqual(arm_a['expected_students'], 3)
        self.assertTrue(StudentEnrollmentSubject.objects.filter(
            student_enrollment=science_enrollment,
            class_subject=class_subject,
        ).exists())

    def test_term_monitor_uses_confirmed_term_registrations_and_term_offerings(self):
        offering = TermSubjectOffering.objects.create(
            academic_term=self.term, class_obj=self.class_obj, subject=self.subject,
            is_assessed=True, is_compulsory=True,
        )
        for enrollment in (self.enrollment_a1, self.enrollment_a2, self.enrollment_b1):
            registration = TermStudentRegistration.objects.create(
                academic_term=self.term,
                student_enrollment=enrollment,
                academic_track=enrollment.academic_track,
                status=TermStudentRegistration.Status.CONFIRMED,
            )
            TermStudentSubject.objects.create(
                registration=registration, offering=offering,
                is_compulsory_snapshot=True,
            )

        # Legacy confirmation must not be required for a confirmed term.
        StudentEnrollment.objects.filter(
            pk__in=[self.enrollment_a1.pk, self.enrollment_a2.pk, self.enrollment_b1.pk],
        ).update(subjects_submitted=False, subjects_confirmed=False)
        scope = f'{self.term.pk}:{self.class_obj.pk}'
        with override_settings(DEBUG=True, TERM_SUBJECT_SCORE_ENTRY_SCOPES=[scope]):
            data = build_score_submission_monitor(self.term, self.class_obj)

        self.assertEqual(data["active_subjects_count"], 1)
        self.assertEqual(data["unconfirmed_students_count"], 0)
        by_arm = {row["class_arm_name"]: row for row in data["subjects"]}
        self.assertEqual(by_arm["A"]["expected_students"], 2)
        self.assertEqual(by_arm["A"]["expected_entries"], 4)
        self.assertEqual(by_arm["A"]["saved_entries"], 3)
        self.assertEqual(by_arm["B"]["expected_students"], 1)
        self.assertEqual(by_arm["B"]["expected_entries"], 2)
        self.assertEqual(by_arm["B"]["saved_entries"], 2)

    def test_term_monitor_counts_pending_registrations_even_without_assessed_offerings(self):
        TermSubjectOffering.objects.create(
            academic_term=self.term, class_obj=self.class_obj, subject=self.subject,
            is_assessed=False, is_compulsory=True,
        )
        TermStudentRegistration.objects.create(
            academic_term=self.term, student_enrollment=self.enrollment_a1,
            status=TermStudentRegistration.Status.CONFIRMED,
        )
        TermStudentRegistration.objects.create(
            academic_term=self.term, student_enrollment=self.enrollment_a2,
            status=TermStudentRegistration.Status.DRAFT,
        )
        # B1 has no term registration. All three legacy registrations are
        # confirmed, but only A1 is confirmed for this term.
        scope = f'{self.term.pk}:{self.class_obj.pk}'
        with override_settings(DEBUG=True, TERM_SUBJECT_SCORE_ENTRY_SCOPES=[scope]):
            data = build_score_submission_monitor(self.term, self.class_obj)
            arm_b = build_score_submission_monitor(self.term, self.class_obj, self.arm_b)

        self.assertEqual(data['active_subjects_count'], 0)
        self.assertEqual(data['active_students_count'], 3)
        self.assertEqual(data['unconfirmed_students_count'], 2)
        self.assertEqual(data['totals']['saved_entries'], 0)
        self.assertEqual(arm_b['unconfirmed_students_count'], 1)

    def test_term_monitor_excludes_scores_outside_term_track_snapshot(self):
        self.class_obj.education_level = Class.EducationLevel.SENIOR_SECONDARY
        self.class_obj.save(update_fields=['education_level'])
        offering = TermSubjectOffering.objects.create(
            academic_term=self.term, class_obj=self.class_obj, subject=self.subject,
            is_assessed=True, available_tracks=['GENERAL'],
        )
        # A2's saved CA exists but its term track excludes this offering.
        # Its legacy enrollment track is GENERAL, so the test also checks
        # that monitoring uses the independent term snapshot.
        for enrollment, track in (
            (self.enrollment_a1, 'GENERAL'),
            (self.enrollment_a2, 'SCIENCE'),
        ):
            registration = TermStudentRegistration.objects.create(
                academic_term=self.term, student_enrollment=enrollment,
                academic_track=track, status=TermStudentRegistration.Status.CONFIRMED,
            )
            TermStudentSubject.objects.create(registration=registration, offering=offering)
        # B1 is unconfirmed and cannot contribute scores.
        TermStudentRegistration.objects.create(
            academic_term=self.term, student_enrollment=self.enrollment_b1,
            academic_track='SCIENCE', status=TermStudentRegistration.Status.SUBMITTED,
        )
        scores = list(StudentScore.objects.order_by('pk').values())
        scope = f'{self.term.pk}:{self.class_obj.pk}'
        with override_settings(DEBUG=True, TERM_SUBJECT_SCORE_ENTRY_SCOPES=[scope]):
            data = build_score_submission_monitor(self.term, self.class_obj)

        self.assertEqual(data['unconfirmed_students_count'], 1)
        by_arm = {row['class_arm_name']: row for row in data['subjects']}
        self.assertEqual(by_arm['A']['expected_students'], 1)
        self.assertEqual(by_arm['A']['expected_entries'], 2)
        self.assertEqual(by_arm['A']['saved_entries'], 2)
        self.assertEqual(by_arm['A']['submitted_entries'], 1)
        self.assertEqual(by_arm['A']['status'], 'READY_TO_SUBMIT')
        self.assertEqual(by_arm['B']['saved_entries'], 0)
        self.assertEqual(list(StudentScore.objects.order_by('pk').values()), scores)

    def test_monitor_can_be_scoped_to_one_arm(self):
        data = build_score_submission_monitor(self.term, self.class_obj, self.arm_b)
        self.assertEqual(len(data["subjects"]), 1)
        self.assertEqual(data["subjects"][0]["class_arm_id"], str(self.arm_b.id))
        self.assertEqual(data["active_students_count"], 1)

    def test_monitor_reports_latest_submission_actor(self):
        ResultWorkflowAudit.objects.create(
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_obj,
            class_arm=self.arm_a,
            subject=self.subject,
            previous_status=ResultWorkflowStatus.DRAFT,
            new_status=ResultWorkflowStatus.SCORES_SUBMITTED,
            performed_by=self.teacher_user,
            reason="Submitted subject score sheet.",
        )
        data = build_score_submission_monitor(self.term, self.class_obj, self.arm_a)
        row = data["subjects"][0]
        self.assertEqual(row["last_submitted_by_name"], "STF-MON-001")
        self.assertEqual(row["last_submitted_by_login_id"], "STF-MON-001")

    def test_admin_endpoint_returns_monitor_and_rejects_non_admin(self):
        admin = User.objects.create_user(
            login_id="ADM-MON-001",
            email="monitor-admin@example.invalid",
            password="A-Strong-Test-Password-123",
        )
        admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        admin.roles.add(admin_role)

        factory = APIRequestFactory()
        request = factory.get("/api/v1/examinations/scores/submission-monitor/", {
            "academic_term": str(self.term.id),
            "class_obj": str(self.class_obj.id),
        })
        force_authenticate(request, user=admin)
        response = ScoreSubmissionMonitorView.as_view()(request)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["success"])
        self.assertEqual(response.data["data"]["totals"]["subject_sheets"], 2)

        staff_user = User.objects.create_user(
            login_id="STF-MON-002",
            email="monitor-staff@example.invalid",
            password="A-Strong-Test-Password-123",
        )
        staff_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STAFF)
        staff_user.roles.add(staff_role)
        denied_request = factory.get("/api/v1/examinations/scores/submission-monitor/", {
            "academic_term": str(self.term.id),
            "class_obj": str(self.class_obj.id),
        })
        force_authenticate(denied_request, user=staff_user)
        denied_response = ScoreSubmissionMonitorView.as_view()(denied_request)
        self.assertEqual(denied_response.status_code, 403)
