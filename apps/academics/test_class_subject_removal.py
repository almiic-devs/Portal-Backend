from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.academics.models import (
    AcademicSession,
    AcademicTerm,
    Class,
    ClassSubject,
    Subject,
)
from apps.academics.views import ClassSubjectViewSet
from apps.academics.serializers import ClassSubjectSerializer
from apps.examinations.models import (
    AssessmentComponent,
    ResultWorkflowStatus,
    StudentResult,
    StudentScore,
    StudentTermSummary,
)
from apps.staff.models import Staff, TeacherAssignment
from apps.students.models import Student, StudentEnrollment, StudentEnrollmentSubject

User = get_user_model()


class ClassSubjectRemovalWorkflowTests(TestCase):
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
        self.class_obj = Class.objects.create(
            name='JSS 1',
            code='JSS1',
            education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.subject = Subject.objects.create(name='Mathematics', code='MTH')
        self.class_subject = ClassSubject.objects.create(
            academic_session=self.session,
            class_obj=self.class_obj,
            subject=self.subject,
            is_compulsory=True,
            is_active=True,
        )
        self.student_user = User.objects.create_user(
            login_id='STU-REMOVE-001',
            email='student-remove@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        self.student = Student.objects.create(
            user=self.student_user,
            first_name='Test',
            last_name='Student',
            gender='FEMALE',
            admission_date=date(2026, 9, 1),
        )
        self.enrollment = StudentEnrollment.objects.create(
            student=self.student,
            academic_session=self.session,
            class_obj=self.class_obj,
            enrollment_date=date(2026, 9, 1),
            subjects_submitted=True,
            subjects_confirmed=True,
        )
        self.component = AssessmentComponent.objects.create(
            academic_session=self.session,
            academic_term=self.term,
            class_obj=self.class_obj,
            category='CA',
            name='First Test',
            code='CA1',
            maximum_score=10,
            weight_percentage=10,
        )
        self.view = ClassSubjectViewSet()

    def create_track_enrollment(self, track, suffix):
        user = User.objects.create_user(
            login_id=f'STU-TRACK-{suffix}',
            email=f'student-track-{suffix}@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        student = Student.objects.create(
            user=user,
            first_name='Track',
            last_name=f'Student {suffix}',
            gender='FEMALE',
            admission_date=date(2026, 9, 1),
        )
        return StudentEnrollment.objects.create(
            student=student,
            academic_session=self.session,
            class_obj=self.class_obj,
            enrollment_date=date(2026, 9, 1),
            academic_track=track,
            subjects_submitted=True,
            subjects_confirmed=True,
        )

    def update_available_tracks(self, available_tracks):
        serializer = ClassSubjectSerializer(
            self.class_subject,
            data={'available_tracks': available_tracks},
            partial=True,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.view.perform_update(serializer)

    def create_staff_assignment(self, is_active=True):
        user = User.objects.create_user(
            login_id=f'STF-REMOVE-{int(is_active)}',
            email=f'teacher-{int(is_active)}@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        staff = Staff.objects.create(
            user=user,
            first_name='Test',
            last_name='Teacher',
            gender='FEMALE',
        )
        return TeacherAssignment.objects.create(
            staff=staff,
            academic_session=self.session,
            class_obj=self.class_obj,
            subject=self.subject,
            assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
            is_active=is_active,
        )

    def test_automatically_created_student_registration_does_not_block_removal(self):
        self.assertEqual(
            StudentEnrollmentSubject.objects.filter(class_subject=self.class_subject).count(),
            1,
        )
        impact = self.view._class_subject_removal_impact(self.class_subject)
        self.assertTrue(impact['can_remove'])
        self.assertEqual(impact['student_registration_count'], 1)

        self.view.perform_destroy(self.class_subject)

        self.assertFalse(ClassSubject.objects.filter(pk=self.class_subject.pk).exists())
        self.assertFalse(StudentEnrollmentSubject.objects.filter(
            class_subject=self.class_subject
        ).exists())
        self.enrollment.refresh_from_db()
        self.assertFalse(self.enrollment.subjects_submitted)
        self.assertFalse(self.enrollment.subjects_confirmed)

    def test_blank_draft_score_placeholder_is_cleaned(self):
        blank_score = StudentScore.objects.create(
            student_enrollment=self.enrollment,
            academic_term=self.term,
            subject=self.subject,
            assessment_component=self.component,
            score=None,
            is_absent=False,
            is_exempted=False,
            max_score_snapshot=Decimal('10.00'),
            weight_snapshot=Decimal('10.00'),
            status=StudentScore.ScoreSubmissionStatus.DRAFT,
        )
        impact = self.view._class_subject_removal_impact(self.class_subject)
        self.assertTrue(impact['can_remove'])
        self.assertEqual(impact['blank_score_records_to_clean'], 1)

        self.view.perform_destroy(self.class_subject)

        self.assertFalse(StudentScore.objects.filter(pk=blank_score.pk).exists())

    def test_entered_zero_score_blocks_removal(self):
        score = StudentScore.objects.create(
            student_enrollment=self.enrollment,
            academic_term=self.term,
            subject=self.subject,
            assessment_component=self.component,
            score=Decimal('0.00'),
            max_score_snapshot=Decimal('10.00'),
            weight_snapshot=Decimal('10.00'),
        )
        impact = self.view._class_subject_removal_impact(self.class_subject)
        self.assertFalse(impact['can_remove'])
        self.assertEqual(impact['entered_score_records'], 1)

        with self.assertRaises(ValidationError):
            self.view.perform_destroy(self.class_subject)

        self.assertTrue(ClassSubject.objects.filter(pk=self.class_subject.pk).exists())
        self.assertTrue(StudentScore.objects.filter(pk=score.pk).exists())

    def test_existing_draft_result_blocks_removal(self):
        result = StudentResult.objects.create(
            student_enrollment=self.enrollment,
            academic_term=self.term,
            subject=self.subject,
            total_score=Decimal('55.00'),
            grade='C',
            status=ResultWorkflowStatus.DRAFT,
        )
        impact = self.view._class_subject_removal_impact(self.class_subject)
        self.assertFalse(impact['can_remove'])
        self.assertEqual(impact['result_records'], 1)

        with self.assertRaises(ValidationError):
            self.view.perform_destroy(self.class_subject)

        self.assertTrue(StudentResult.objects.filter(pk=result.pk).exists())

    def test_empty_draft_result_placeholder_is_cleaned(self):
        empty_result = StudentResult.objects.create(
            student_enrollment=self.enrollment,
            academic_term=self.term,
            subject=self.subject,
            status=ResultWorkflowStatus.DRAFT,
        )
        impact = self.view._class_subject_removal_impact(self.class_subject)
        self.assertTrue(impact['can_remove'])
        self.assertEqual(impact['draft_result_records_to_clean'], 1)

        self.view.perform_destroy(self.class_subject)

        self.assertFalse(StudentResult.objects.filter(pk=empty_result.pk).exists())

    def test_published_term_summary_blocks_full_subject_removal(self):
        summary = StudentTermSummary.objects.create(
            student_enrollment=self.enrollment,
            academic_term=self.term,
            status=ResultWorkflowStatus.PUBLISHED,
            subjects_offered=1,
            total_score=Decimal('62.00'),
            average_score=Decimal('62.00'),
        )
        impact = self.view._class_subject_removal_impact(self.class_subject)
        self.assertFalse(impact['can_remove'])
        self.assertEqual(impact['term_summary_records'], 1)

        with self.assertRaises(ValidationError):
            self.view.perform_destroy(self.class_subject)

        self.assertTrue(StudentTermSummary.objects.filter(pk=summary.pk).exists())
        self.assertTrue(ClassSubject.objects.filter(pk=self.class_subject.pk).exists())

    def test_active_teacher_assignment_blocks_removal(self):
        assignment = self.create_staff_assignment(is_active=True)
        impact = self.view._class_subject_removal_impact(self.class_subject)
        self.assertFalse(impact['can_remove'])
        self.assertEqual(impact['active_teacher_assignments'], 1)

        with self.assertRaises(ValidationError):
            self.view.perform_destroy(self.class_subject)

        self.assertTrue(TeacherAssignment.objects.filter(pk=assignment.pk).exists())

    def test_inactive_teacher_assignment_is_preserved_and_does_not_block_removal(self):
        assignment = self.create_staff_assignment(is_active=False)
        impact = self.view._class_subject_removal_impact(self.class_subject)
        self.assertTrue(impact['can_remove'])
        self.assertEqual(impact['inactive_teacher_assignments_preserved'], 1)

        self.view.perform_destroy(self.class_subject)

        self.assertTrue(TeacherAssignment.objects.filter(pk=assignment.pk).exists())

    def test_removal_reopens_registration_when_remaining_curriculum_requires_student_choice(self):
        optional_subject = Subject.objects.create(name='Agricultural Science', code='AGR')
        ClassSubject.objects.create(
            academic_session=self.session,
            class_obj=self.class_obj,
            subject=optional_subject,
            is_compulsory=False,
            is_active=True,
        )
        self.view.perform_destroy(self.class_subject)

        self.enrollment.refresh_from_db()
        self.assertFalse(self.enrollment.subjects_submitted)
        self.assertFalse(self.enrollment.subjects_confirmed)

    def test_removal_keeps_remaining_required_subjects_and_recalculates_confirmation(self):
        second_subject = Subject.objects.create(name='English Language', code='ENG')
        ClassSubject.objects.create(
            academic_session=self.session,
            class_obj=self.class_obj,
            subject=second_subject,
            is_compulsory=True,
            is_active=True,
        )
        # Refresh enrollment subject rows to represent both compulsory offerings.
        second_link = ClassSubject.objects.get(subject=second_subject)
        StudentEnrollmentSubject.objects.get_or_create(
            student_enrollment=self.enrollment,
            class_subject=second_link,
        )

        self.view.perform_destroy(self.class_subject)

        self.enrollment.refresh_from_db()
        self.assertTrue(self.enrollment.subjects_submitted)
        self.assertTrue(self.enrollment.subjects_confirmed)
        self.assertEqual(
            list(self.enrollment.subject_registrations.values_list('class_subject__subject_id', flat=True)),
            [second_subject.id],
        )
    def test_deactivation_uses_the_same_safe_cleanup_workflow(self):
        serializer = ClassSubjectSerializer(
            self.class_subject,
            data={'is_active': False},
            partial=True,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

        self.view.perform_update(serializer)

        self.class_subject.refresh_from_db()
        self.assertFalse(self.class_subject.is_active)
        self.assertFalse(StudentEnrollmentSubject.objects.filter(
            class_subject=self.class_subject
        ).exists())
        self.enrollment.refresh_from_db()
        self.assertFalse(self.enrollment.subjects_submitted)
        self.assertFalse(self.enrollment.subjects_confirmed)
    def test_bulk_curriculum_save_rolls_back_all_changes_if_one_removal_is_blocked(self):
        protected_subject = Subject.objects.create(name='Biology', code='BIO')
        protected_link = ClassSubject.objects.create(
            academic_session=self.session,
            class_obj=self.class_obj,
            subject=protected_subject,
            is_compulsory=True,
            is_active=True,
        )
        StudentScore.objects.create(
            student_enrollment=self.enrollment,
            academic_term=self.term,
            subject=protected_subject,
            assessment_component=self.component,
            score=Decimal('7.00'),
            max_score_snapshot=Decimal('10.00'),
            weight_snapshot=Decimal('10.00'),
        )
        admin_user = User.objects.create_user(
            login_id='ADMIN-CURRICULUM-001',
            email='admin-curriculum@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        admin_user.is_superuser = True
        admin_user.save(update_fields=['is_superuser'])

        request = APIRequestFactory().post(
            '/academics/class-subjects/sync-curriculum/',
            {
                'academic_session': str(self.session.pk),
                'class_obj': str(self.class_obj.pk),
                'assignments': [],
            },
            format='json',
        )
        force_authenticate(request, user=admin_user)
        response = ClassSubjectViewSet.as_view({'post': 'sync_curriculum'})(request)

        self.assertEqual(response.status_code, 400)
        self.assertTrue(ClassSubject.objects.filter(pk=self.class_subject.pk).exists())
        self.assertTrue(ClassSubject.objects.filter(pk=protected_link.pk).exists())
        self.assertTrue(StudentEnrollmentSubject.objects.filter(
            class_subject=self.class_subject
        ).exists())



    def test_restricting_availability_removes_only_excluded_track_and_reopens_it(self):
        science = self.create_track_enrollment(StudentEnrollment.AcademicTrack.SCIENCE, 'SCI-001')
        arts = self.create_track_enrollment(StudentEnrollment.AcademicTrack.ARTS, 'ART-001')
        optional_subject = Subject.objects.create(name='Agricultural Science', code='AGR-TRACK')
        ClassSubject.objects.create(
            academic_session=self.session,
            class_obj=self.class_obj,
            subject=optional_subject,
            is_compulsory=False,
            is_active=True,
        )
        # The class now has an optional choice. Restore the submitted state to
        # represent students whose current combinations have already been confirmed.
        from django.utils import timezone
        StudentEnrollment.objects.filter(pk__in=[science.pk, arts.pk]).update(
            subjects_submitted=True,
            subjects_submitted_at=timezone.now(),
            subjects_confirmed=True,
        )

        self.update_available_tracks(['ARTS', 'COMMERCIAL', 'GENERAL'])

        self.assertFalse(StudentEnrollmentSubject.objects.filter(
            student_enrollment=science,
            class_subject=self.class_subject,
        ).exists())
        self.assertTrue(StudentEnrollmentSubject.objects.filter(
            student_enrollment=arts,
            class_subject=self.class_subject,
        ).exists())
        science.refresh_from_db()
        arts.refresh_from_db()
        self.assertFalse(science.subjects_submitted)
        self.assertFalse(science.subjects_confirmed)
        self.assertTrue(arts.subjects_submitted)
        self.assertTrue(arts.subjects_confirmed)

    def test_other_track_scores_do_not_block_science_availability_change(self):
        science = self.create_track_enrollment(StudentEnrollment.AcademicTrack.SCIENCE, 'SCI-002')
        arts = self.create_track_enrollment(StudentEnrollment.AcademicTrack.ARTS, 'ART-002')
        arts_score = StudentScore.objects.create(
            student_enrollment=arts,
            academic_term=self.term,
            subject=self.subject,
            assessment_component=self.component,
            score=Decimal('8.00'),
            max_score_snapshot=Decimal('10.00'),
            weight_snapshot=Decimal('10.00'),
        )

        self.update_available_tracks(['ARTS', 'COMMERCIAL', 'GENERAL'])

        self.assertFalse(StudentEnrollmentSubject.objects.filter(
            student_enrollment=science,
            class_subject=self.class_subject,
        ).exists())
        self.assertTrue(StudentEnrollmentSubject.objects.filter(
            student_enrollment=arts,
            class_subject=self.class_subject,
        ).exists())
        self.assertTrue(StudentScore.objects.filter(pk=arts_score.pk).exists())

    def test_entered_score_for_excluded_track_blocks_change_without_mutation(self):
        science = self.create_track_enrollment(StudentEnrollment.AcademicTrack.SCIENCE, 'SCI-003')
        score = StudentScore.objects.create(
            student_enrollment=science,
            academic_term=self.term,
            subject=self.subject,
            assessment_component=self.component,
            score=Decimal('0.00'),
            max_score_snapshot=Decimal('10.00'),
            weight_snapshot=Decimal('10.00'),
        )

        serializer = ClassSubjectSerializer(
            self.class_subject,
            data={'available_tracks': ['ARTS', 'COMMERCIAL', 'GENERAL']},
            partial=True,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        with self.assertRaises(ValidationError):
            self.view.perform_update(serializer)

        self.class_subject.refresh_from_db()
        self.assertEqual(self.class_subject.available_tracks, [])
        self.assertTrue(StudentEnrollmentSubject.objects.filter(
            student_enrollment=science,
            class_subject=self.class_subject,
        ).exists())
        self.assertTrue(StudentScore.objects.filter(pk=score.pk).exists())

    def test_published_term_summary_for_unaffected_track_does_not_block_restriction(self):
        self.create_track_enrollment(StudentEnrollment.AcademicTrack.SCIENCE, 'SCI-ART-SUM')
        arts = self.create_track_enrollment(StudentEnrollment.AcademicTrack.ARTS, 'ART-SUM')
        summary = StudentTermSummary.objects.create(
            student_enrollment=arts,
            academic_term=self.term,
            status=ResultWorkflowStatus.PUBLISHED,
            subjects_offered=1,
            total_score=Decimal('70.00'),
            average_score=Decimal('70.00'),
        )

        self.update_available_tracks(['ARTS', 'COMMERCIAL', 'GENERAL'])

        self.assertTrue(StudentTermSummary.objects.filter(pk=summary.pk).exists())
        self.assertFalse(StudentEnrollmentSubject.objects.filter(
            student_enrollment__academic_track=StudentEnrollment.AcademicTrack.SCIENCE,
            class_subject=self.class_subject,
        ).exists())

    def test_published_term_summary_for_excluded_track_blocks_change(self):
        science = self.create_track_enrollment(StudentEnrollment.AcademicTrack.SCIENCE, 'SCI-004')
        summary = StudentTermSummary.objects.create(
            student_enrollment=science,
            academic_term=self.term,
            status=ResultWorkflowStatus.PUBLISHED,
            subjects_offered=1,
            total_score=Decimal('65.00'),
            average_score=Decimal('65.00'),
        )

        serializer = ClassSubjectSerializer(
            self.class_subject,
            data={'available_tracks': ['ARTS', 'COMMERCIAL', 'GENERAL']},
            partial=True,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        with self.assertRaises(ValidationError):
            self.view.perform_update(serializer)

        self.assertTrue(StudentTermSummary.objects.filter(pk=summary.pk).exists())
        self.assertTrue(StudentEnrollmentSubject.objects.filter(
            student_enrollment=science,
            class_subject=self.class_subject,
        ).exists())

    def test_removing_compulsory_status_keeps_existing_student_registrations(self):
        science = self.create_track_enrollment(StudentEnrollment.AcademicTrack.SCIENCE, 'SCI-005')
        serializer = ClassSubjectSerializer(
            self.class_subject,
            data={'is_compulsory': False},
            partial=True,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.view.perform_update(serializer)

        self.assertTrue(StudentEnrollmentSubject.objects.filter(
            student_enrollment=science,
            class_subject=self.class_subject,
        ).exists())
        self.class_subject.refresh_from_db()
        self.assertFalse(self.class_subject.is_required_for_track(StudentEnrollment.AcademicTrack.SCIENCE))
        science.refresh_from_db()
        self.assertTrue(science.subjects_submitted)
        self.assertTrue(science.subjects_confirmed)

    def test_empty_draft_score_placeholders_are_cleaned_only_for_excluded_track(self):
        science = self.create_track_enrollment(StudentEnrollment.AcademicTrack.SCIENCE, 'SCI-006')
        arts = self.create_track_enrollment(StudentEnrollment.AcademicTrack.ARTS, 'ART-006')
        science_blank = StudentScore.objects.create(
            student_enrollment=science,
            academic_term=self.term,
            subject=self.subject,
            assessment_component=self.component,
            score=None,
            is_absent=False,
            is_exempted=False,
            max_score_snapshot=Decimal('10.00'),
            weight_snapshot=Decimal('10.00'),
            status=StudentScore.ScoreSubmissionStatus.DRAFT,
        )
        arts_blank = StudentScore.objects.create(
            student_enrollment=arts,
            academic_term=self.term,
            subject=self.subject,
            assessment_component=self.component,
            score=None,
            is_absent=False,
            is_exempted=False,
            max_score_snapshot=Decimal('10.00'),
            weight_snapshot=Decimal('10.00'),
            status=StudentScore.ScoreSubmissionStatus.DRAFT,
        )

        self.update_available_tracks(['ARTS', 'COMMERCIAL', 'GENERAL'])

        self.assertFalse(StudentScore.objects.filter(pk=science_blank.pk).exists())
        self.assertTrue(StudentScore.objects.filter(pk=arts_blank.pk).exists())

    def test_active_teacher_assignment_is_preserved_for_remaining_tracks(self):
        self.create_track_enrollment(StudentEnrollment.AcademicTrack.SCIENCE, 'SCI-007')
        assignment = self.create_staff_assignment(is_active=True)

        self.update_available_tracks(['ARTS', 'COMMERCIAL', 'GENERAL'])

        self.assertTrue(TeacherAssignment.objects.filter(pk=assignment.pk, is_active=True).exists())
