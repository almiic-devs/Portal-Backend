from django.test import SimpleTestCase

from .report_card_verification import report_card_record_fingerprint, _qr_png_data
from io import BytesIO
from PIL import Image


class ReportCardRecordFingerprintTests(SimpleTestCase):
    def setUp(self):
        self.payload = {
            "school_info": {"school_name": "Al-MIIC", "logo_url": "https://media.example/logo.png"},
            "student_info": {
                "student_id": "student-1",
                "admission_number": "ALMIIC/2026/0001",
                "full_name": "STUDENT, TEST",
                "gender": "FEMALE",
                "date_of_birth": "NIL",
                "age": 16,
            },
            "academic_context": {
                "session": "2026/2027",
                "term": "First Term",
                "exam_title": "2026/2027 FIRST TERM EXAMINATION",
                "class": "SSS 1",
                "class_arm": "Science",
                "class_teacher": "Test Teacher",
                "report_date": "2026-12-14",
                "next_term_resumption_date": "2027-01-04",
            },
            "performance_summary": {"total_score": "780.00", "average_score": "78.00", "overall_grade": "A"},
            "attendance": {"total_school_days": 60, "days_present": 58, "days_absent": 2},
            "affective_assessment": [{"trait": "Punctuality", "rating": "5"}],
            "psychomotor_assessment": [{"trait": "Handwriting", "rating": "4"}],
            "assessment_components": [{"id": "ca", "name": "C.A", "maximum_score": "40"}],
            "subjects": [{"subject_id": "math", "subject_name": "Mathematics", "total_score": "80.00"}],
            "remarks_and_approval": {
                "teacher_remarks": "Good work",
                "principal_remarks": "",
                "status": "PUBLISHED",
                "published_at": "2026-12-14T10:00:00+01:00",
            },
            "_media_files": {"school_logo": b"private bytes are excluded"},
        }

    def test_verification_qr_is_high_resolution_for_printing(self):
        qr_bytes = _qr_png_data("https://portal.almawrid.com.ng/verify/result/long-signed-token")
        with Image.open(BytesIO(qr_bytes)) as qr_image:
            self.assertEqual(qr_image.width, qr_image.height)
            self.assertGreaterEqual(qr_image.width, 700)

    def test_same_published_record_has_same_fingerprint(self):
        self.assertEqual(
            report_card_record_fingerprint(self.payload),
            report_card_record_fingerprint(self.payload),
        )

    def test_score_change_changes_fingerprint(self):
        original = report_card_record_fingerprint(self.payload)
        changed = {**self.payload, "subjects": [{"subject_id": "math", "subject_name": "Mathematics", "total_score": "81.00"}]}
        self.assertNotEqual(original, report_card_record_fingerprint(changed))

    def test_dynamic_report_date_and_media_urls_do_not_change_fingerprint(self):
        original = report_card_record_fingerprint(self.payload)
        changed = {
            **self.payload,
            "academic_context": {**self.payload["academic_context"], "report_date": "2026-12-15"},
            "school_info": {"school_name": "Al-MIIC", "logo_url": "https://cdn.example/new-logo.png"},
            "_media_files": {"school_logo": b"different bytes"},
        }
        self.assertEqual(original, report_card_record_fingerprint(changed))

    def test_locked_status_remains_same_issued_result_version(self):
        original = report_card_record_fingerprint(self.payload)
        changed = {
            **self.payload,
            "remarks_and_approval": {**self.payload["remarks_and_approval"], "status": "LOCKED"},
        }
        self.assertEqual(original, report_card_record_fingerprint(changed))
