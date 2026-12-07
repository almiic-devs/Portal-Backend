from datetime import date
from unittest.mock import patch

from django.test import TestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.accounts.models import Role, User
from apps.academics.models import AcademicSession, AcademicTerm, Class, ClassArm
from apps.staff.models import Staff, TeacherAssignment
from apps.students.models import Student, StudentEnrollment
from .models import Examination, ResultWorkflowStatus, StudentTermSummary
from .report_card_constants import AFFECTIVE_TRAITS, PSYCHOMOTOR_TRAITS
from .views import StudentTermSummaryViewSet


class ClassTeacherReportCardPermissionTests(TestCase):
    def setUp(self):
        self.session = AcademicSession.objects.create(
            name="2026/2027",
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
            name="JSS 1",
            code="JSS1",
            education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.arm = ClassArm.objects.create(class_obj=self.class_obj, name="A")
        student_user = User.objects.create_user(
            login_id="STU-CT-001",
            email="student-class-teacher@example.invalid",
            password="A-Strong-Test-Password-123",
        )
        student = Student.objects.create(
            user=student_user,
            first_name="Ada",
            last_name="Student",
            date_of_birth=date(2012, 1, 1),
            gender="FEMALE",
            admission_date=date(2026, 9, 1),
        )
        enrollment = StudentEnrollment.objects.create(
            student=student,
            academic_session=self.session,
            class_obj=self.class_obj,
            class_arm=self.arm,
            enrollment_date=date(2026, 9, 1),
        )
        self.summary = StudentTermSummary.objects.create(
            student_enrollment=enrollment,
            academic_term=self.term,
            status=ResultWorkflowStatus.UNDER_REVIEW,
        )

        self.teacher_user = User.objects.create_user(
            login_id="STF-CT-001",
            email="class-teacher@example.invalid",
            password="A-Strong-Test-Password-123",
        )
        staff_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STAFF)
        self.teacher_user.roles.add(staff_role)
        self.teacher = Staff.objects.create(
            user=self.teacher_user,
            first_name="Class",
            last_name="Teacher",
            gender="FEMALE",
        )
        self.assignment = TeacherAssignment.objects.create(
            staff=self.teacher,
            academic_session=self.session,
            class_obj=self.class_obj,
            class_arm=self.arm,
            subject=None,
            assignment_type=TeacherAssignment.AssignmentType.CLASS_TEACHER,
            is_class_teacher=True,
            is_active=True,
        )

        self.admin_user = User.objects.create_user(
            login_id="ADM-CT-001",
            email="admin-class-teacher@example.invalid",
            password="A-Strong-Test-Password-123",
        )
        admin_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.ADMIN)
        self.admin_user.roles.add(admin_role)

        self.factory = APIRequestFactory()
        self.view = StudentTermSummaryViewSet.as_view({"patch": "report_card_assessment"})
        self.bulk_view = StudentTermSummaryViewSet.as_view({"post": "bulk_report_card_assessment"})

    def patch_as(self, user, payload):
        request = self.factory.patch(
            f"/api/v1/examinations/term-summaries/{self.summary.pk}/report-card-assessment/",
            payload,
            format="json",
        )
        force_authenticate(request, user=user)
        return self.view(request, pk=str(self.summary.pk))

    def bulk_as(self, user, payload):
        request = self.factory.post(
            "/api/v1/examinations/term-summaries/bulk-report-card-assessment/",
            payload,
            format="json",
        )
        force_authenticate(request, user=user)
        return self.bulk_view(request)

    def make_bulk_payload(self):
        examination = Examination.objects.create(
            name="2026/2027 First Term Examination",
            examination_type=Examination.ExamType.FIRST_TERM,
            academic_session=self.session,
            academic_term=self.term,
            start_date=date(2026, 11, 1),
            end_date=date(2026, 12, 10),
            total_school_days=60,
        )
        return examination, {
            "academic_term": str(self.term.pk),
            "class_obj": str(self.class_obj.pk),
            "class_arm": str(self.arm.pk),
            "examination": str(examination.pk),
            "students": [{
                "summary_id": str(self.summary.pk),
                "attendance_days_absent": 2,
                "affective_assessment": {trait: 4 for trait in AFFECTIVE_TRAITS},
                "psychomotor_assessment": {trait: 3 for trait in PSYCHOMOTOR_TRAITS},
                "teacher_remarks": "A respectful learner who is making good progress.",
            }],
        }

    @patch("apps.examinations.views.log_audit_event")
    def test_assigned_class_teacher_can_complete_report_cards_in_one_batch(self, audit_mock):
        examination, payload = self.make_bulk_payload()
        response = self.bulk_as(self.teacher_user, payload)
        self.assertEqual(response.status_code, 200, getattr(response, "data", None))
        self.summary.refresh_from_db()
        self.assertEqual(self.summary.examination_id, examination.pk)
        self.assertEqual(self.summary.attendance_days_absent, 2)
        self.assertEqual(self.summary.attendance_days_present, 58)
        audit_mock.assert_called_once()

    def test_subject_teacher_without_class_teacher_assignment_cannot_bulk_complete_reports(self):
        other_user = User.objects.create_user(
            login_id="STF-CT-BULK-002",
            email="subject-bulk-teacher@example.invalid",
            password="A-Strong-Test-Password-123",
        )
        staff_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STAFF)
        other_user.roles.add(staff_role)
        other_staff = Staff.objects.create(
            user=other_user,
            first_name="Subject",
            last_name="BulkTeacher",
            gender="MALE",
        )
        TeacherAssignment.objects.create(
            staff=other_staff,
            academic_session=self.session,
            class_obj=self.class_obj,
            class_arm=self.arm,
            subject=None,
            assignment_type=TeacherAssignment.AssignmentType.CLASS_SUPERVISOR,
            is_class_teacher=False,
            is_active=True,
        )
        _examination, payload = self.make_bulk_payload()
        response = self.bulk_as(other_user, payload)
        self.assertEqual(response.status_code, 403)
        self.summary.refresh_from_db()
        self.assertIsNone(self.summary.examination_id)

    @patch("apps.examinations.views.log_audit_event")
    def test_assigned_class_teacher_can_save_report_card_details_and_teacher_remark(self, audit_mock):
        response = self.patch_as(self.teacher_user, {
            "attendance_total_school_days": 60,
            "attendance_days_present": 57,
            "teacher_remarks": "A diligent learner who participates actively.",
        })

        self.assertEqual(response.status_code, 200, getattr(response, "data", None))
        self.summary.refresh_from_db()
        self.assertEqual(self.summary.attendance_total_school_days, 60)
        self.assertEqual(self.summary.attendance_days_present, 57)
        self.assertEqual(self.summary.teacher_remarks, "A diligent learner who participates actively.")
        audit_mock.assert_called_once()

    def test_staff_with_subject_assignment_but_not_class_teacher_cannot_edit(self):
        other_user = User.objects.create_user(
            login_id="STF-CT-002",
            email="subject-teacher@example.invalid",
            password="A-Strong-Test-Password-123",
        )
        staff_role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STAFF)
        other_user.roles.add(staff_role)
        other_staff = Staff.objects.create(
            user=other_user,
            first_name="Subject",
            last_name="Teacher",
            gender="MALE",
        )
        TeacherAssignment.objects.create(
            staff=other_staff,
            academic_session=self.session,
            class_obj=self.class_obj,
            class_arm=self.arm,
            subject=None,
            assignment_type=TeacherAssignment.AssignmentType.CLASS_SUPERVISOR,
            is_class_teacher=False,
            is_active=True,
        )

        response = self.patch_as(other_user, {"teacher_remarks": "Not authorised."})
        self.assertEqual(response.status_code, 403)
        self.summary.refresh_from_db()
        self.assertFalse(self.summary.teacher_remarks)

    def test_admin_can_still_edit_report_card_details(self):
        response = self.patch_as(self.admin_user, {"teacher_remarks": "Administrator-approved comment."})
        self.assertEqual(response.status_code, 200, getattr(response, "data", None))
        self.summary.refresh_from_db()
        self.assertEqual(self.summary.teacher_remarks, "Administrator-approved comment.")

    def test_class_teacher_cannot_edit_another_class_arm(self):
        other_arm = ClassArm.objects.create(class_obj=self.class_obj, name="B")
        other_student_user = User.objects.create_user(
            login_id="STU-CT-002",
            email="other-arm-student@example.invalid",
            password="A-Strong-Test-Password-123",
        )
        other_student = Student.objects.create(
            user=other_student_user,
            first_name="Other",
            last_name="Arm",
            date_of_birth=date(2012, 2, 1),
            gender="MALE",
            admission_date=date(2026, 9, 1),
        )
        other_enrollment = StudentEnrollment.objects.create(
            student=other_student,
            academic_session=self.session,
            class_obj=self.class_obj,
            class_arm=other_arm,
            enrollment_date=date(2026, 9, 1),
        )
        other_summary = StudentTermSummary.objects.create(
            student_enrollment=other_enrollment,
            academic_term=self.term,
            status=ResultWorkflowStatus.UNDER_REVIEW,
        )
        request = self.factory.patch(
            f"/api/v1/examinations/term-summaries/{other_summary.pk}/report-card-assessment/",
            {"teacher_remarks": "Outside assigned arm."},
            format="json",
        )
        force_authenticate(request, user=self.teacher_user)
        response = self.view(request, pk=str(other_summary.pk))
        self.assertEqual(response.status_code, 404)

    def test_published_result_must_be_reopened_before_class_teacher_edit(self):
        self.summary.status = ResultWorkflowStatus.PUBLISHED
        self.summary.save(update_fields=["status"])
        response = self.patch_as(self.teacher_user, {"teacher_remarks": "Updated after publication."})
        self.assertEqual(response.status_code, 400)
        self.summary.refresh_from_db()
        self.assertFalse(self.summary.teacher_remarks)
