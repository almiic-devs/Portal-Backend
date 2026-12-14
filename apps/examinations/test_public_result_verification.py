from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from .public_verification_views import PublicReportCardVerificationView


class FakeVerificationQuerySet:
    def __init__(self, record):
        self.record = record

    def filter(self, **_kwargs):
        return self

    def first(self):
        return self.record


class PublicReportCardVerificationTests(SimpleTestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.published_at = timezone.now()
        self.record = SimpleNamespace(
            summary=SimpleNamespace(status="PUBLISHED", published_at=self.published_at),
            published_at=self.published_at,
            serial_number="MIIC-2026-ABCDEF123456",
            record_fingerprint="a" * 64,
        )
        self.report_data = {
            "school_info": {"school_name": "Al-MIIC"},
            "student_info": {
                "full_name": "TEST STUDENT",
                "admission_number": "ALMIIC/2026/0001",
            },
            "academic_context": {
                "class": "SSS 1",
                "class_arm": "Science",
                "session": "2026/2027",
                "term": "First Term",
            },
        }

    def _get(self, *, token=None, serial="MIIC-2026-ABCDEF123456", fingerprint="a" * 64):
        request = self.factory.get(
            "/api/v1/examinations/public/verify-result/",
            {"serial": serial} if not token else {},
        )
        with (
            patch.object(PublicReportCardVerificationView, "throttle_classes", []),
            patch.object(PublicReportCardVerificationView, "_verification_records", return_value=FakeVerificationQuerySet(self.record)),
            patch("apps.examinations.public_verification_views.build_report_card_payload", return_value=self.report_data),
            patch("apps.examinations.public_verification_views.report_card_record_fingerprint", return_value=fingerprint),
        ):
            return PublicReportCardVerificationView.as_view()(request, token=token)

    def test_current_published_record_is_authentic_and_does_not_expose_marks(self):
        response = self._get()
        self.assertEqual(response.data["status"], "AUTHENTIC")
        self.assertEqual(response.data["result"]["student_name"], "TEST STUDENT")
        self.assertNotIn("subjects", response.data["result"])
        self.assertNotIn("performance_summary", response.data["result"])

    def test_public_token_path_verifies_without_login(self):
        response = self._get(token="opaque-public-token")
        self.assertEqual(response.data["status"], "AUTHENTIC")

    def test_republished_record_marks_old_copy_as_superseded(self):
        self.record.summary.published_at = self.published_at + timedelta(minutes=1)
        response = self._get()
        self.assertEqual(response.data["status"], "SUPERSEDED")

    def test_reopened_result_marks_old_copy_as_revoked(self):
        self.record.summary.status = "UNDER_REVIEW"
        self.record.summary.published_at = None
        response = self._get()
        self.assertEqual(response.data["status"], "REVOKED")

    def test_changed_published_data_requires_manual_review(self):
        response = self._get(fingerprint="b" * 64)
        self.assertEqual(response.data["status"], "REVIEW_REQUIRED")

    def test_unknown_serial_is_invalid(self):
        self.record = None
        response = self._get()
        self.assertEqual(response.data["status"], "INVALID")
        self.assertIsNone(response.data["result"])

    def test_malformed_serial_is_invalid(self):
        response = self._get(serial="not-a-valid-serial")
        self.assertEqual(response.data["status"], "INVALID")
