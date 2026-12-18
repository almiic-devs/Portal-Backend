"""Unauthenticated, read-only public verification for issued report cards."""

import logging
import re

from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from .models import ReportCardVerificationRecord, ResultWorkflowStatus, ResultPublicationWithdrawal
from .report_card_verification import report_card_record_fingerprint
from .reports import build_report_card_payload

logger = logging.getLogger(__name__)

SERIAL_PATTERN = re.compile(r"^MIIC-\d{4}-[A-F0-9]{12}$", re.IGNORECASE)
PUBLISHED_STATES = {str(ResultWorkflowStatus.PUBLISHED), str(ResultWorkflowStatus.LOCKED)}


class PublicReportCardVerificationView(APIView):
    """Verify a report-card token or serial without requiring a portal account."""

    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "public_result_verification"

    def get(self, request, token=None):
        if token:
            if len(token) > 80:
                return self._invalid_response()
            record = self._verification_records().filter(public_token=token).first()
        else:
            serial_number = str(request.query_params.get("serial", "")).strip().upper()
            if not SERIAL_PATTERN.fullmatch(serial_number):
                return self._invalid_response()
            record = self._verification_records().filter(serial_number=serial_number).first()

        if not record:
            return self._invalid_response()

        try:
            return self._evaluate_record(record)
        except Exception:
            logger.exception(
                "Public report-card verification failed for serial %s",
                record.serial_number,
            )
            return self._no_store(Response(
                {
                    "success": False,
                    "status": "UNAVAILABLE",
                    "message": "The school's verification service is temporarily unavailable. Please try again shortly.",
                    "result": None,
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            ))

    @staticmethod
    def _verification_records():
        return ReportCardVerificationRecord.objects.select_related(
            "summary__student_enrollment__student__user",
            "summary__student_enrollment__class_obj",
            "summary__student_enrollment__class_arm",
            "summary__student_enrollment__academic_session",
            "summary__academic_term__session",
            "summary__examination",
        )

    def _evaluate_record(self, record):
        summary = record.summary
        # Enrollment erasure deliberately detaches immutable report-card
        # verification artifacts. Keep the serial/QR discoverable, but never
        # expose the erased student's details or treat the old report as valid.
        if summary is None:
            return self._no_store(Response(
                {
                    "success": True,
                    "status": "REVOKED",
                    "message": "This report card is no longer valid. The underlying academic enrollment has been erased by the school.",
                    "result": {
                        "serial_number": record.serial_number,
                        "issued_at": record.published_at.isoformat(),
                    },
                    "verified_at": timezone.now().isoformat(),
                },
                status=status.HTTP_200_OK,
            ))

        current_state = str(summary.status or "").upper()

        # Build the same canonical report data used by the official PDF. The
        # response below deliberately selects only non-academic identity data.
        report_data = build_report_card_payload(summary)
        student = report_data.get("student_info", {}) or {}
        academic = report_data.get("academic_context", {}) or {}
        school = report_data.get("school_info", {}) or {}

        result_details = {
            "serial_number": record.serial_number,
            "issued_at": record.published_at.isoformat(),
            "school_name": school.get("school_name") or "Al-Mawrid Islamic International College",
            "student_name": student.get("full_name") or "",
            "admission_number": student.get("admission_number") or "",
            "class_name": academic.get("class") or "",
            "class_arm": academic.get("class_arm") or "",
            "academic_session": academic.get("session") or "",
            "academic_term": academic.get("term") or "",
        }

        withdrawal_active = ResultPublicationWithdrawal.objects.filter(
            academic_term_id=summary.academic_term_id,
            class_obj_id=summary.student_enrollment.class_obj_id,
            is_active=True,
        ).filter(class_arm_id=summary.student_enrollment.class_arm_id).exists()
        if withdrawal_active:
            verification_status = "WITHDRAWN"
            message = "This report card has been temporarily withdrawn by the school while the result is being reviewed. It is not currently valid for verification."
        elif current_state not in PUBLISHED_STATES or not summary.published_at:
            verification_status = "REVOKED"
            message = "This report card is no longer valid. The school has withdrawn or reopened the result. Contact the school for confirmation."
        elif summary.published_at != record.published_at:
            verification_status = "SUPERSEDED"
            message = "This report card was previously issued, but a newer version has since been published. Request the latest copy from the school."
        else:
            current_fingerprint = report_card_record_fingerprint(report_data)
            if current_fingerprint != record.record_fingerprint:
                verification_status = "REVIEW_REQUIRED"
                message = "The current school record does not match the version originally issued. Contact the school administration before accepting this document."
            else:
                verification_status = "AUTHENTIC"
                message = "This report card matches the school's current published academic record."

        return self._no_store(Response(
            {
                "success": True,
                "status": verification_status,
                "message": message,
                "result": result_details,
                "verified_at": timezone.now().isoformat(),
            },
            status=status.HTTP_200_OK,
        ))

    @staticmethod
    def _invalid_response():
        return PublicReportCardVerificationView._no_store(Response(
            {
                "success": True,
                "status": "INVALID",
                "message": "We could not find a report card matching this verification code. Check the QR code or serial number and try again.",
                "result": None,
            },
            status=status.HTTP_200_OK,
        ))

    @staticmethod
    def _no_store(response):
        response["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response["Pragma"] = "no-cache"
        return response
