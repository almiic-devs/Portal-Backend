from datetime import date

from django.core.exceptions import ValidationError
from django.test import TestCase

from apps.accounts.models import User
from apps.academics.models import (
    AcademicSession,
    Class,
    ClassSessionCurriculum,
    ClassSubject,
    SchoolSettings,
    Subject,
)
from apps.students.models import (
    Student,
    StudentEnrollment,
    StudentEnrollmentSubject,
)


class SessionScopedSubjectEnrollmentTests(TestCase):
    def setUp(self):
        self.session_one = AcademicSession.objects.create(
            name='2026/2027',
            start_date=date(2026, 9, 1),
            end_date=date(2027, 7, 31),
        )
        self.session_two = AcademicSession.objects.create(
            name='2027/2028',
            start_date=date(2027, 9, 1),
            end_date=date(2028, 7, 31),
        )
        SchoolSettings.objects.create(
            school_name='Session Curriculum Test School',
            school_code='SESSION-CURRICULUM-TEST',
            current_session=self.session_two,
        )
        self.class_obj = Class.objects.create(
            name='SS1',
            code='SS1',
            education_level=Class.EducationLevel.SENIOR_SECONDARY,
            minimum_subject_count=1,
        )
        self.mathematics = Subject.objects.create(name='Mathematics', code='MTH')
        self.biology = Subject.objects.create(name='Biology', code='BIO')

        self.session_one_math = ClassSubject.objects.create(
            academic_session=self.session_one,
            class_obj=self.class_obj,
            subject=self.mathematics,
            is_compulsory=False,
            available_tracks=['SCIENCE'],
            required_for_tracks=['SCIENCE'],
        )
        self.session_two_math = ClassSubject.objects.create(
            academic_session=self.session_two,
            class_obj=self.class_obj,
            subject=self.mathematics,
            is_compulsory=False,
            available_tracks=['ARTS'],
            required_for_tracks=['ARTS'],
        )
        self.session_two_biology = ClassSubject.objects.create(
            academic_session=self.session_two,
            class_obj=self.class_obj,
            subject=self.biology,
            is_compulsory=False,
            available_tracks=['ARTS'],
            required_for_tracks=['ARTS'],
        )

        ClassSessionCurriculum.objects.create(
            academic_session=self.session_one,
            class_obj=self.class_obj,
            minimum_subject_count=2,
            minimum_subjects_by_track={'SCIENCE': 2},
        )
        ClassSessionCurriculum.objects.create(
            academic_session=self.session_two,
            class_obj=self.class_obj,
            minimum_subject_count=3,
            minimum_subjects_by_track={'ARTS': 4},
        )

        user = User.objects.create_user(
            login_id='SESSION-SUBJECT-STUDENT',
            email='session-subject-student@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        self.student = Student.objects.create(
            user=user,
            first_name='Session',
            last_name='Student',
            date_of_birth=date(2010, 1, 1),
            gender='FEMALE',
            admission_date=date(2026, 9, 1),
        )

    def test_same_class_can_have_different_subjects_per_session(self):
        first_enrollment = StudentEnrollment.objects.create(
            student=self.student,
            academic_session=self.session_one,
            class_obj=self.class_obj,
            enrollment_date=date(2026, 9, 1),
            academic_track=StudentEnrollment.AcademicTrack.SCIENCE,
        )
        second_enrollment = StudentEnrollment.objects.create(
            student=self.student,
            academic_session=self.session_two,
            class_obj=self.class_obj,
            enrollment_date=date(2027, 9, 1),
            academic_track=StudentEnrollment.AcademicTrack.ARTS,
        )

        first_link_ids = set(first_enrollment.subject_registrations.values_list(
            'class_subject_id', flat=True
        ))
        second_link_ids = set(second_enrollment.subject_registrations.values_list(
            'class_subject_id', flat=True
        ))

        self.assertEqual(first_link_ids, {self.session_one_math.id})
        self.assertEqual(second_link_ids, {self.session_two_math.id, self.session_two_biology.id})
        self.assertNotEqual(self.session_one_math.id, self.session_two_math.id)
        self.assertEqual(self.session_one_math.subject_id, self.session_two_math.subject_id)

    def test_session_minimums_are_independent(self):
        self.assertEqual(
            self.class_obj.get_minimum_subject_count(
                StudentEnrollment.AcademicTrack.SCIENCE,
                self.session_one,
            ),
            2,
        )
        self.assertEqual(
            self.class_obj.get_minimum_subject_count(
                StudentEnrollment.AcademicTrack.ARTS,
                self.session_two,
            ),
            4,
        )

    def test_enrollment_cannot_register_subject_from_another_session(self):
        enrollment = StudentEnrollment.objects.create(
            student=self.student,
            academic_session=self.session_one,
            class_obj=self.class_obj,
            enrollment_date=date(2026, 9, 1),
            academic_track=StudentEnrollment.AcademicTrack.SCIENCE,
        )

        with self.assertRaises(ValidationError):
            StudentEnrollmentSubject.objects.create(
                student_enrollment=enrollment,
                class_subject=self.session_two_biology,
            )
