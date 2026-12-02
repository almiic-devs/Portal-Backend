from io import BytesIO
from unittest.mock import patch

from django.test import TestCase
from openpyxl import Workbook

from apps.academics.models import AcademicSession
from .importers import (
    student_import_temporary_password,
    validate_enrolments,
    validate_student_master,
)


def make_workbook(headers, rows):
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


class StudentMasterImportValidationTests(TestCase):
    headers = [
        "S/N", "Login ID / Admission Number", "First Name", "Middle Name",
        "Last Name", "Date of Birth", "Gender", "State of Origin",
        "Nationality", "LGA", "Residential Address", "Admission Date",
    ]

    def test_historical_optional_fields_may_be_blank(self):
        content = make_workbook(
            self.headers,
            [[1, "HIST-001", "xxxx", None, "Student", None, None, None, "Nigerian", None, None, None]],
        )
        records = validate_student_master(content)

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["first_name"], "xxxx")
        self.assertEqual(records[0]["date_of_birth"], None)
        self.assertEqual(records[0]["gender"], None)
        self.assertEqual(records[0]["admission_date"], None)
        self.assertEqual(records[0]["errors"], [])

    def test_first_and_last_name_are_required(self):
        content = make_workbook(
            self.headers,
            [[1, None, None, None, None, None, None, None, None, None, None, None]],
        )
        records = validate_student_master(content)

        self.assertTrue(any("First Name is required" in error for error in records[0]["errors"]))
        self.assertTrue(any("Last Name is required" in error for error in records[0]["errors"]))

    def test_duplicate_supplied_ids_in_same_workbook_are_rejected(self):
        content = make_workbook(
            self.headers,
            [
                [1, "HIST-002", "A", None, "Student A", None, None, None, None, None, None, None],
                [2, "hist-002", "B", None, "Student B", None, None, None, None, None, None, None],
            ],
        )
        records = validate_student_master(content)

        self.assertTrue(any("occurs more than once" in error for error in records[1]["errors"]))


class AnnualEnrolmentImportValidationTests(TestCase):
    def test_missing_session_is_reported_and_never_created(self):
        content = make_workbook(
            ["S/N", "Admission Number", "Academic Session", "Class", "Section", "Academic Track", "Enrolment Date"],
            [[1, "NOT-FOUND", "1900/1901", "JSS1", "A", "GENERAL", None]],
        )
        before_count = AcademicSession.objects.count()

        records = validate_enrolments(content)

        self.assertTrue(any("does not exist" in error and "1900/1901" in error for error in records[0]["errors"]))
        self.assertEqual(AcademicSession.objects.count(), before_count)



class StudentImportTemporaryCredentialTests(TestCase):
    @patch.dict('os.environ', {'STUDENT_IMPORT_CREDENTIAL_SECRET': 'test-import-secret-that-is-long-and-stable'})
    def test_temporary_password_is_stable_for_same_account(self):
        first = student_import_temporary_password('user-1', 'ALMIIC/2026/0001')
        second = student_import_temporary_password('user-1', 'ALMIIC/2026/0001')

        self.assertEqual(first, second)
        self.assertGreaterEqual(len(first), 20)

    @patch.dict('os.environ', {'STUDENT_IMPORT_CREDENTIAL_SECRET': 'test-import-secret-that-is-long-and-stable'})
    def test_temporary_password_is_different_for_each_account(self):
        first = student_import_temporary_password('user-1', 'ALMIIC/2026/0001')
        second = student_import_temporary_password('user-2', 'ALMIIC/2026/0002')

        self.assertNotEqual(first, second)
