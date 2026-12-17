from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.examinations.views import StudentTermSummaryViewSet


class ReportCardJsonMediaSerializationTests(SimpleTestCase):
    def test_json_report_card_excludes_private_binary_media(self):
        user = SimpleNamespace(is_authenticated=True, is_superuser=True)
        request = APIRequestFactory().get(
            "/api/v1/examinations/term-summaries/00000000-0000-0000-0000-000000000001/report-card/"
        )
        force_authenticate(request, user=user)
        payload = {
            "school_info": {
                "logo_url": None,
                "principal_signature_url": None,
                "chairman_signature_url": None,
                "principal_stamp_url": "data:image/svg+xml;base64,PHN2Zz4=",
                "chairman_approval_stamp_url": "data:image/svg+xml;base64,PHN2Zz4=",
            },
            "student_info": {"passport_photo_url": None},
            "_media_files": {
                "principal_stamp": b"\\x89PNG\\r\\n\\x1a\\nprivate-binary-stamp",
            },
            "_media_paths": {"principal_stamp": "/private/stamp.png"},
            "unexpected_nested": {
                "binary_preview": memoryview(b"\\x89PNG\\r\\n\\x1a\\n"),
            },
        }

        with patch(
            "apps.examinations.views.StudentTermSummaryViewSet.get_object",
            return_value=SimpleNamespace(status="UNDER_REVIEW", published_at=None),
        ), patch(
            "apps.examinations.views.build_report_card_payload",
            return_value=payload,
        ):
            view = StudentTermSummaryViewSet.as_view({"get": "report_card"})
            response = view(
                request,
                pk="00000000-0000-0000-0000-000000000001",
            )

        # Rendering must succeed exactly as it does in the browser preview.
        response.render()
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("_media_files", response.data["data"])
        self.assertNotIn("_media_paths", response.data["data"])
        self.assertEqual(
            response.data["data"]["school_info"]["principal_stamp_url"],
            "data:image/svg+xml;base64,PHN2Zz4=",
        )
        self.assertIsNone(response.data["data"]["unexpected_nested"]["binary_preview"])
