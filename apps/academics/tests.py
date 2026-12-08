from datetime import date
from types import SimpleNamespace

from django.core.management import call_command
from django.test import TestCase

from .models import AcademicSession, AcademicTerm, SchoolSettings
from .serializers import AcademicSessionSerializer, ClassArmSerializer, SchoolSettingsSerializer
from .views import (
    AcademicSessionViewSet,
    AcademicTermViewSet,
    ClassViewSet,
    ClassArmViewSet,
    SubjectViewSet,
    ClassSubjectViewSet,
)
from .models import Class, ClassArm, ClassSubject, Subject
from rest_framework.exceptions import ValidationError


class SchoolSettingsValidationTests(TestCase):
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
        self.term_one = AcademicTerm.objects.create(
            session=self.session_one,
            name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 12, 20),
        )
        self.term_two = AcademicTerm.objects.create(
            session=self.session_two,
            name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2027, 9, 1),
            end_date=date(2027, 12, 20),
        )
        self.settings = SchoolSettings.objects.create(
            school_name='MIIC Test School',
            school_code='MIIC-SETTINGS-TEST',
            current_session=self.session_one,
            current_term=self.term_one,
        )

    def test_current_term_must_belong_to_selected_current_session(self):
        serializer = SchoolSettingsSerializer(
            self.settings,
            data={
                'current_session': str(self.session_one.id),
                'current_term': str(self.term_two.id),
            },
            partial=True,
        )

        self.assertFalse(serializer.is_valid())
        self.assertIn('current_term', serializer.errors)

    def test_matching_session_and_term_are_accepted(self):
        serializer = SchoolSettingsSerializer(
            self.settings,
            data={
                'current_session': str(self.session_two.id),
                'current_term': str(self.term_two.id),
            },
            partial=True,
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)


class AcademicSeedSafetyTests(TestCase):
    def test_academic_seed_preserves_existing_current_session_and_term(self):
        configured_session = AcademicSession.objects.create(
            name='2027/2028',
            start_date=date(2027, 9, 1),
            end_date=date(2028, 7, 31),
            is_current=True,
        )
        configured_term = AcademicTerm.objects.create(
            session=configured_session,
            name=AcademicTerm.TermChoices.SECOND,
            start_date=date(2028, 1, 10),
            end_date=date(2028, 4, 10),
            is_current=True,
        )
        settings_obj = SchoolSettings.objects.create(
            school_name='MIIC Test School',
            school_code='MIIC-SEED-TEST',
            current_session=configured_session,
            current_term=configured_term,
        )

        call_command('seed_academics', verbosity=0)

        settings_obj.refresh_from_db()
        configured_session.refresh_from_db()
        configured_term.refresh_from_db()
        self.assertEqual(settings_obj.current_session_id, configured_session.id)
        self.assertEqual(settings_obj.current_term_id, configured_term.id)
        self.assertTrue(configured_session.is_current)
        self.assertTrue(configured_term.is_current)
        self.assertEqual(AcademicSession.objects.filter(is_current=True).count(), 1)


class AcademicContextSynchronizationTests(TestCase):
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
        self.term_one = AcademicTerm.objects.create(
            session=self.session_one,
            name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 12, 20),
        )
        self.term_two = AcademicTerm.objects.create(
            session=self.session_two,
            name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2027, 9, 1),
            end_date=date(2027, 12, 20),
        )

    def test_school_settings_update_synchronizes_current_flags(self):
        settings_obj = SchoolSettings.objects.create(
            school_name='MIIC Test School',
            school_code='MIIC-CONTEXT-TEST',
            current_session=self.session_one,
            current_term=self.term_one,
        )
        self.session_one.refresh_from_db()
        self.term_one.refresh_from_db()
        self.assertTrue(self.session_one.is_current)
        self.assertTrue(self.term_one.is_current)

        settings_obj.current_session = self.session_two
        settings_obj.current_term = self.term_two
        settings_obj.save()

        self.session_one.refresh_from_db()
        self.session_two.refresh_from_db()
        self.term_one.refresh_from_db()
        self.term_two.refresh_from_db()
        self.assertFalse(self.session_one.is_current)
        self.assertTrue(self.session_two.is_current)
        self.assertFalse(self.term_one.is_current)
        self.assertTrue(self.term_two.is_current)

    def test_marking_session_current_updates_school_settings(self):
        settings_obj = SchoolSettings.objects.create(
            school_name='MIIC Test School',
            school_code='MIIC-SESSION-SYNC',
            current_session=self.session_one,
            current_term=self.term_one,
        )

        self.session_two.is_current = True
        self.session_two.save()

        settings_obj.refresh_from_db()
        self.assertEqual(settings_obj.current_session_id, self.session_two.id)
        self.assertIsNone(settings_obj.current_term_id)

    def test_marking_term_current_updates_session_and_school_settings(self):
        settings_obj = SchoolSettings.objects.create(
            school_name='MIIC Test School',
            school_code='MIIC-TERM-SYNC',
            current_session=self.session_one,
            current_term=self.term_one,
        )

        self.term_two.is_current = True
        self.term_two.save()

        settings_obj.refresh_from_db()
        self.assertEqual(settings_obj.current_session_id, self.session_two.id)
        self.assertEqual(settings_obj.current_term_id, self.term_two.id)

    def test_load_initializes_settings_from_existing_current_flags(self):
        self.session_one.is_current = True
        self.session_one.save()
        self.term_one.is_current = True
        self.term_one.save()

        settings_obj = SchoolSettings.load()

        self.assertEqual(settings_obj.current_session_id, self.session_one.id)
        self.assertEqual(settings_obj.current_term_id, self.term_one.id)

    def test_session_date_update_cannot_exclude_existing_term_dates(self):
        serializer = AcademicSessionSerializer(
            instance=self.session_one,
            data={'start_date': '2026-10-01'},
            partial=True,
        )

        self.assertFalse(serializer.is_valid())
        self.assertIn('start_date', serializer.errors)


class AcademicDeletionProtectionTests(TestCase):
    def test_session_with_terms_cannot_be_deleted(self):
        session = AcademicSession.objects.create(
            name='2026/2027',
            start_date=date(2026, 9, 1),
            end_date=date(2027, 7, 31),
        )
        AcademicTerm.objects.create(
            session=session,
            name=AcademicTerm.TermChoices.FIRST,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 12, 20),
        )

        with self.assertRaises(ValidationError):
            AcademicSessionViewSet().perform_destroy(session)

    def test_current_term_cannot_be_deleted(self):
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

        with self.assertRaises(ValidationError):
            AcademicTermViewSet().perform_destroy(term)

    def test_class_with_arms_cannot_be_deleted(self):
        class_obj = Class.objects.create(
            name='JSS 1', code='JSS1', education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        ClassArm.objects.create(class_obj=class_obj, name='A')

        with self.assertRaises(ValidationError):
            ClassViewSet().perform_destroy(class_obj)

    def test_class_arm_with_enrollments_or_assignments_cannot_be_deleted(self):
        class_obj = Class.objects.create(
            name='JSS 1', code='JSS1', education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        arm = ClassArm.objects.create(class_obj=class_obj, name='A')
        # The arm is also protected by a student promotion reference, even if
        # it has no current enrollment or teacher assignment.
        from apps.students.models import StudentPromotionLog
        session = AcademicSession.objects.create(
            name='2026/2027',
            start_date=date(2026, 9, 1),
            end_date=date(2027, 7, 31),
        )
        StudentPromotionLog.objects.create(
            source_session=session,
            destination_session=session,
            destination_class=class_obj,
            destination_class_arm=arm,
            promoted_students_count=0,
        )

        with self.assertRaises(ValidationError):
            ClassArmViewSet().perform_destroy(arm)

    def test_subject_with_class_link_cannot_be_deleted(self):
        AcademicSession.objects.create(
            name='2026/2027',
            start_date=date(2026, 9, 1),
            end_date=date(2027, 7, 31),
        )
        class_obj = Class.objects.create(
            name='JSS 1', code='JSS1', education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        subject = Subject.objects.create(name='Mathematics', code='MTH')
        ClassSubject.objects.create(class_obj=class_obj, subject=subject)

        with self.assertRaises(ValidationError):
            SubjectViewSet().perform_destroy(subject)

    def test_class_subject_with_teacher_assignment_cannot_be_deleted(self):
        from apps.accounts.models import User
        from apps.staff.models import Staff, TeacherAssignment

        session = AcademicSession.objects.create(
            name='2026/2027',
            start_date=date(2026, 9, 1),
            end_date=date(2027, 7, 31),
        )
        class_obj = Class.objects.create(
            name='JSS 1', code='JSS1', education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        subject = Subject.objects.create(name='Mathematics', code='MTH')
        class_subject = ClassSubject.objects.create(class_obj=class_obj, subject=subject)
        user = User.objects.create_user(
            login_id='STAFF-CLASS-SUBJECT',
            email='staff-class-subject@example.invalid',
            password='A-Strong-Test-Password-123',
        )
        staff = Staff.objects.create(user=user, first_name='Class', last_name='Teacher', gender='MALE')
        TeacherAssignment.objects.create(
            staff=staff,
            academic_session=session,
            class_obj=class_obj,
            subject=subject,
            assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
        )

        with self.assertRaises(ValidationError):
            ClassSubjectViewSet().perform_destroy(class_subject)

        serializer = SimpleNamespace(
            instance=class_subject,
            validated_data={'is_active': False},
            save=lambda: None,
        )
        with self.assertRaises(ValidationError):
            ClassSubjectViewSet().perform_update(serializer)

    def test_class_arm_capacity_must_be_positive(self):
        class_obj = Class.objects.create(
            name='JSS 1', code='JSS1', education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        serializer = ClassArmSerializer(data={
            'class_obj': str(class_obj.id),
            'name': 'A',
            'capacity': 0,
        })

        self.assertFalse(serializer.is_valid())
        self.assertIn('capacity', serializer.errors)
