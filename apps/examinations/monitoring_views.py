from django.shortcuts import get_object_or_404
from rest_framework import permissions, serializers
from rest_framework.response import Response
from rest_framework.views import APIView
from drf_spectacular.utils import extend_schema, OpenApiParameter, OpenApiTypes

from apps.accounts.permissions import IsAdminOrSuperAdmin
from apps.academics.models import AcademicTerm, Class, ClassArm
from .monitoring import build_score_submission_monitor


class ScoreSubmissionMonitorQuerySerializer(serializers.Serializer):
    academic_term = serializers.UUIDField(required=True)
    class_obj = serializers.UUIDField(required=True)
    class_arm = serializers.UUIDField(required=False)


class ScoreSubmissionMonitorView(APIView):
    """Administrator-only aggregated score-submission progress for a class."""
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]

    @extend_schema(
        tags=["Examinations - Score Entry"],
        summary="Get class score-submission progress",
        description=(
            "Returns subject and class-arm progress for every active assessment component. "
            "Expected entries are based on administrator-confirmed student-subject registrations "
            "for active ENROLLED and REPEATING students, multiplied by the applicable active components. "
            "Unconfirmed enrollments are reported separately and are not included in score sheets."
        ),
        parameters=[
            OpenApiParameter("academic_term", OpenApiTypes.UUID, OpenApiParameter.QUERY, required=True),
            OpenApiParameter("class_obj", OpenApiTypes.UUID, OpenApiParameter.QUERY, required=True),
            OpenApiParameter("class_arm", OpenApiTypes.UUID, OpenApiParameter.QUERY, required=False),
        ],
    )
    def get(self, request):
        query = ScoreSubmissionMonitorQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        data = query.validated_data

        academic_term = get_object_or_404(
            AcademicTerm.objects.select_related("session"),
            pk=data["academic_term"],
        )
        class_obj = get_object_or_404(Class, pk=data["class_obj"])
        class_arm = None
        if data.get("class_arm"):
            class_arm = get_object_or_404(
                ClassArm,
                pk=data["class_arm"],
                class_obj=class_obj,
            )

        payload = build_score_submission_monitor(
            academic_term=academic_term,
            class_obj=class_obj,
            class_arm=class_arm,
        )
        return Response({"success": True, "data": payload})
