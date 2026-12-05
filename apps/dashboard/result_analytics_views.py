from django.http import HttpResponse
from rest_framework import permissions, serializers, status
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from drf_spectacular.types import OpenApiTypes

from apps.academics.models import AcademicSession, AcademicTerm, Class, ClassArm
from apps.dashboard.cache import get_or_compute_admin_aggregate
from apps.dashboard.permissions import IsAdminPortalUser
from .services.result_analytics import build_result_analytics_payload
from .services.result_analytics_reports import (
    build_result_analytics_excel_response,
    build_result_analytics_pdf_response,
)


class ResultAnalyticsFilterSerializer(serializers.Serializer):
    session_id = serializers.UUIDField(required=False)
    term_id = serializers.UUIDField(required=False)
    class_id = serializers.UUIDField(required=False)
    class_arm_id = serializers.UUIDField(required=False)
    all_terms = serializers.BooleanField(required=False, default=False)
    refresh = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs):
        session_id = attrs.get('session_id')
        term_id = attrs.get('term_id')
        class_id = attrs.get('class_id')
        class_arm_id = attrs.get('class_arm_id')

        session = None
        if session_id:
            session = AcademicSession.objects.filter(pk=session_id).first()
            if not session:
                raise serializers.ValidationError({'session_id': 'The selected academic session does not exist.'})

        if term_id:
            if attrs.get('all_terms'):
                raise serializers.ValidationError({'term_id': 'Select either one term or all terms, not both.'})
            term = AcademicTerm.objects.filter(pk=term_id).first()
            if not term:
                raise serializers.ValidationError({'term_id': 'The selected academic term does not exist.'})
            if session and term.session_id != session.id:
                raise serializers.ValidationError({'term_id': 'The selected term does not belong to the selected academic session.'})
            if not session:
                attrs['session_id'] = term.session_id
                session = term.session

        if class_id and not Class.objects.filter(pk=class_id).exists():
            raise serializers.ValidationError({'class_id': 'The selected class does not exist.'})

        if class_arm_id:
            arm = ClassArm.objects.select_related('class_obj').filter(pk=class_arm_id).first()
            if not arm:
                raise serializers.ValidationError({'class_arm_id': 'The selected class arm does not exist.'})
            if class_id and arm.class_obj_id != class_id:
                raise serializers.ValidationError({'class_arm_id': 'The selected class arm does not belong to the selected class.'})
            if not class_id:
                attrs['class_id'] = arm.class_obj_id

        return attrs


def _analytics_payload(validated_data):
    params = {
        'session_id': validated_data.get('session_id'),
        'term_id': validated_data.get('term_id'),
        'class_id': validated_data.get('class_id'),
        'class_arm_id': validated_data.get('class_arm_id'),
        'all_terms': validated_data.get('all_terms', False),
    }
    return get_or_compute_admin_aggregate(
        namespace='analytics_results_v2',
        params=params,
        builder_fn=lambda: build_result_analytics_payload(**params),
        force_refresh=validated_data.get('refresh', False),
        ttl=120,
    )


class ResultAnalyticsAPIView(APIView):
    """Enhanced, administrator-only academic performance analytics."""
    permission_classes = [permissions.IsAuthenticated, IsAdminPortalUser]

    @extend_schema(
        tags=['Portal - Academic Overview & Analytics'],
        summary='Get academic performance analytics (Admin only)',
        parameters=[
            OpenApiParameter('session_id', OpenApiTypes.UUID, OpenApiParameter.QUERY, required=False),
            OpenApiParameter('term_id', OpenApiTypes.UUID, OpenApiParameter.QUERY, required=False),
            OpenApiParameter('class_id', OpenApiTypes.UUID, OpenApiParameter.QUERY, required=False),
            OpenApiParameter('class_arm_id', OpenApiTypes.UUID, OpenApiParameter.QUERY, required=False),
            OpenApiParameter('all_terms', OpenApiTypes.BOOL, OpenApiParameter.QUERY, required=False),
            OpenApiParameter('refresh', OpenApiTypes.BOOL, OpenApiParameter.QUERY, required=False),
        ],
        responses={
            200: OpenApiResponse(description='Academic performance analytics payload.'),
            403: OpenApiResponse(description='Forbidden — requires ADMIN or SUPER_ADMIN role.'),
        },
    )
    def get(self, request):
        serializer = ResultAnalyticsFilterSerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        payload = _analytics_payload(serializer.validated_data)
        return Response({'success': True, 'data': payload}, status=status.HTTP_200_OK)


class ResultAnalyticsReportAPIView(APIView):
    """Download management-ready academic performance analytics as PDF or Excel."""
    permission_classes = [permissions.IsAuthenticated, IsAdminPortalUser]

    @extend_schema(
        tags=['Portal - Academic Overview & Analytics'],
        summary='Download academic performance management report (Admin only)',
        parameters=[
            OpenApiParameter('session_id', OpenApiTypes.UUID, OpenApiParameter.QUERY, required=False),
            OpenApiParameter('term_id', OpenApiTypes.UUID, OpenApiParameter.QUERY, required=False),
            OpenApiParameter('class_id', OpenApiTypes.UUID, OpenApiParameter.QUERY, required=False),
            OpenApiParameter('class_arm_id', OpenApiTypes.UUID, OpenApiParameter.QUERY, required=False),
            OpenApiParameter('all_terms', OpenApiTypes.BOOL, OpenApiParameter.QUERY, required=False),
            OpenApiParameter('format', OpenApiTypes.STR, OpenApiParameter.QUERY, required=False, enum=['pdf', 'xlsx']),
        ],
        responses={
            200: OpenApiResponse(description='PDF or Excel management report.'),
            400: OpenApiResponse(description='Unsupported report format or invalid filter.'),
            403: OpenApiResponse(description='Forbidden — requires ADMIN or SUPER_ADMIN role.'),
        },
    )
    def get(self, request):
        serializer = ResultAnalyticsFilterSerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        payload = _analytics_payload(serializer.validated_data)
        export_format = str(request.query_params.get('format', 'pdf')).strip().lower()

        if export_format == 'pdf':
            return build_result_analytics_pdf_response(payload)
        if export_format in {'xlsx', 'excel'}:
            return build_result_analytics_excel_response(payload)
        raise ValidationError({'format': 'Choose pdf or xlsx.'})
