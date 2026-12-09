from datetime import date

from django.test import TestCase

from apps.accounts.models import User
from apps.academics.models import AcademicSession, Class, ClassArm
from apps.students.filters import StudentFilter
from apps.students.models import Student, StudentEnrollment


class StudentClassArmFilterTests(TestCase):
    """Class-arm filtering must use one matching enrollment row."""

    @classmethod
    def setUpTestData(cls):
        cls.previous_session = AcademicSession.objects.create(
            name="2025/2026",
            start_date=date(2025, 9, 1),
            end_date=date(2026, 7, 31),
        )
        cls.current_session = AcademicSession.objects.create(
            name="2026/2027",
            start_date=date(2026, 9, 1),
            end_date=date(2027, 7, 31),
        )

        cls.previous_class = Class.objects.create(
            name="JSS 2",
            code="JSS2-ARM-FILTER",
            education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        cls.current_class = Class.objects.create(
            name="JSS 3",
            code="JSS3-ARM-FILTER",
            education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )

        cls.previous_arm_a = ClassArm.objects.create(
            class_obj=cls.previous_class,
            name="A",
        )
        cls.current_arm_a = ClassArm.objects.create(
            class_obj=cls.current_class,
            name="A",
        )
        cls.current_arm_b = ClassArm.objects.create(
            class_obj=cls.current_class,
            name="B",
        )

    def create_student(self, suffix, first_name):
        user = User.objects.create_user(
            login_id=f"ARM-FILTER-{suffix}",
            email=f"arm-filter-{suffix.lower()}@example.invalid",
            password="A-Strong-Test-Password-123",
        )
        return Student.objects.create(
            user=user,
            first_name=first_name,
            last_name="ArmFilter",
            date_of_birth=date(2012, 1, 1),
            gender=Student.GenderChoices.FEMALE,
            admission_date=date(2025, 9, 1),
        )

    def add_enrollment(self, student, session, class_obj, arm, enrolled_on):
        return StudentEnrollment.objects.create(
            student=student,
            academic_session=session,
            class_obj=class_obj,
            class_arm=arm,
            enrollment_date=enrolled_on,
        )

    def test_class_arm_filter_is_scoped_to_the_selected_session_and_class(self):
        promoted_student = self.create_student("HISTORY", "Promoted")
        self.add_enrollment(
            promoted_student,
            self.previous_session,
            self.previous_class,
            self.previous_arm_a,
            date(2025, 9, 1),
        )
        self.add_enrollment(
            promoted_student,
            self.current_session,
            self.current_class,
            self.current_arm_b,
            date(2026, 9, 1),
        )

        current_arm_a_student = self.create_student("CURRENT-A", "CurrentA")
        self.add_enrollment(
            current_arm_a_student,
            self.current_session,
            self.current_class,
            self.current_arm_a,
            date(2026, 9, 1),
        )

        filters = StudentFilter(
            data={
                "session_id": str(self.current_session.pk),
                "class_id": str(self.current_class.pk),
                "class_arm_id": str(self.current_arm_a.pk),
            },
            queryset=Student.objects.all(),
        )

        self.assertTrue(filters.is_valid(), filters.errors)
        self.assertEqual(
            set(filters.qs.values_list("pk", flat=True)),
            {current_arm_a_student.pk},
        )

    def test_class_arm_filter_does_not_mix_historical_and_current_enrollments(self):
        promoted_student = self.create_student("NO-MIX", "NoMix")
        self.add_enrollment(
            promoted_student,
            self.previous_session,
            self.previous_class,
            self.previous_arm_a,
            date(2025, 9, 1),
        )
        self.add_enrollment(
            promoted_student,
            self.current_session,
            self.current_class,
            self.current_arm_b,
            date(2026, 9, 1),
        )

        filters = StudentFilter(
            data={
                "session_id": str(self.current_session.pk),
                "class_id": str(self.current_class.pk),
                "class_arm_id": str(self.previous_arm_a.pk),
            },
            queryset=Student.objects.all(),
        )

        self.assertTrue(filters.is_valid(), filters.errors)
        self.assertFalse(filters.qs.exists())

    def test_class_arm_filter_without_session_matches_the_arm_in_any_session(self):
        promoted_student = self.create_student("ANY-SESSION", "AnySession")
        self.add_enrollment(
            promoted_student,
            self.previous_session,
            self.previous_class,
            self.previous_arm_a,
            date(2025, 9, 1),
        )
        self.add_enrollment(
            promoted_student,
            self.current_session,
            self.current_class,
            self.current_arm_b,
            date(2026, 9, 1),
        )

        filters = StudentFilter(
            data={"class_arm_id": str(self.previous_arm_a.pk)},
            queryset=Student.objects.all(),
        )

        self.assertTrue(filters.is_valid(), filters.errors)
        self.assertEqual(list(filters.qs), [promoted_student])
