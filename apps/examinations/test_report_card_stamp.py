from django.test import SimpleTestCase

from .reports import (
    _principal_stamp_assets,
    _principal_stamp_png_bytes,
    _chairman_approval_stamp_assets,
    _chairman_approval_stamp_png_bytes,
    _report_card_school_logo_bytes,
    _report_card_watermark_bytes,
    _report_card_principal_stamp_bytes,
    _report_card_exam_stamp_bytes,
    generate_bulk_report_cards_pdf_response,
    generate_report_card_pdf_response,
)


class ReportCardStampTests(SimpleTestCase):
    def setUp(self):
        self.svg_path, self.png_path, self.svg_bytes = _principal_stamp_assets()
        self.chairman_svg_path, self.chairman_png_path, self.chairman_svg_bytes = _chairman_approval_stamp_assets()

    def _report_payload(self, subject_count=12):
        subjects = [
            {
                "subject_name": f"Subject {index + 1}",
                "ca_score": "25.00",
                "exam_score": "60.00",
                "total_score": "85.00",
                "min_score": "12.00",
                "max_score": "98.00",
                "grade": "A",
                "teacher_remark": "Excellent",
            }
            for index in range(subject_count)
        ]
        return {
            "school_info": {
                "school_name": "AL-MAWRID ISLAMIC INTERNATIONAL COLLEGE",
                "school_address": "Ilorin, Kwara State",
                "school_phone": "+234 000 0000",
                "school_email": "info@example.com",
                "principal_name": "Principal Name",
                "chairman_name": "Chairman Name",
            },
            "student_info": {
                "admission_number": "AMIIC/001",
                "full_name": "Student Example",
                "gender": "Female",
                "age": 12,
                "date_of_birth": "2014-01-01",
            },
            "academic_context": {
                "exam_title": "FIRST TERM EXAMINATION",
                "report_date": "2026-12-10",
                "class": "Primary 6",
                "class_arm": "A",
                "class_teacher": "Teacher Example",
                "session": "2026/2027",
                "term": "First Term",
                "next_term_resumption_date": "2027-01-05",
            },
            "performance_summary": {
                "total_score": "765",
                "average_score": "85.00",
                "subjects_offered": subject_count,
                "subjects_passed": subject_count,
                "rank_display": "Class 1/25",
                "class_position": 1,
                "total_students_in_class": 25,
                "arm_position": 1,
                "total_students_in_arm": 12,
                "gpa": "4.0",
            },
            "attendance": {
                "days_present": 55,
                "total_school_days": 60,
                "days_absent": 5,
            },
            "remarks_and_approval": {
                "teacher_remarks": "A very good term. Keep working hard.",
            },
            "subjects": subjects,
            "affective_assessment": [
                {"trait": f"Trait {index + 1}", "rating": "5"}
                for index in range(8)
            ],
            "psychomotor_assessment": [
                {"trait": f"Skill {index + 1}", "rating": "5"}
                for index in range(6)
            ],
            "_media_files": {
                "school_logo": _report_card_school_logo_bytes(),
                "school_logo_watermark": _report_card_watermark_bytes(),
                "principal_stamp": _report_card_principal_stamp_bytes(),
                "chairman_approval_stamp": _report_card_exam_stamp_bytes(),
            },
        }

    def test_official_stamp_svg_and_pdf_raster_are_bundled(self):
        self.assertTrue(self.svg_path.is_file())
        self.assertTrue(self.png_path.is_file())
        self.assertIn(b"AL-MAWRID ISLAMIC INTERNATIONAL COLLEGE", self.svg_bytes)
        self.assertTrue(self.png_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))

    def test_chairman_approved_stamp_svg_and_pdf_raster_are_bundled(self):
        self.assertTrue(self.chairman_svg_path.is_file())
        self.assertTrue(self.chairman_png_path.is_file())
        self.assertIn(b"CHAIRMAN", self.chairman_svg_bytes)
        self.assertIn(b"APPROVED", self.chairman_svg_bytes)
        self.assertIn(b"EXAMINATION COMMITTEE", self.chairman_svg_bytes)
        self.assertTrue(self.chairman_png_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))

    def test_supplied_school_logo_and_official_stamps_are_bundled(self):
        logo = _report_card_school_logo_bytes()
        principal_stamp = _report_card_principal_stamp_bytes()
        exam_stamp = _report_card_exam_stamp_bytes()
        watermark = _report_card_watermark_bytes()

        self.assertTrue(logo and logo.startswith(b"\\xff\\xd8"))
        self.assertTrue(principal_stamp and principal_stamp.startswith(b"\\x89PNG\\r\\n\\x1a\\n"))
        self.assertTrue(exam_stamp and exam_stamp.startswith(b"\\x89PNG\\r\\n\\x1a\\n"))
        self.assertTrue(watermark and watermark.startswith(b"\\x89PNG\\r\\n\\x1a\\n"))

    def test_colour_report_card_pdf_renders_with_stamp_and_multiple_subjects(self):
        response = generate_report_card_pdf_response(
            self._report_payload(subject_count=12), color_mode="colour"
        )
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF-"))
        self.assertEqual(response["X-Report-Card-Color-Mode"], "colour")

    def test_black_white_report_card_pdf_renders_with_stamp(self):
        response = generate_report_card_pdf_response(
            self._report_payload(subject_count=12), color_mode="black_white"
        )
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF-"))
        self.assertEqual(response["X-Report-Card-Color-Mode"], "black_white")

    def test_bulk_report_card_export_keeps_one_page_per_student(self):
        payload = self._report_payload(subject_count=12)
        response = generate_bulk_report_cards_pdf_response(
            [payload, payload], color_mode="colour"
        )
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF-"))
        self.assertEqual(response["X-Report-Card-Count"], "2")
