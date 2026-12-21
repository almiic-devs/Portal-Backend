# apps/examinations/views.py
from rest_framework import viewsets, permissions, status, mixins
from rest_framework.exceptions import MethodNotAllowed, ValidationError
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.pagination import PageNumberPagination
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.filters import SearchFilter, OrderingFilter
from django.db import transaction
from django.db.models import Q, Prefetch, Exists, OuterRef, Subquery, F
from django.http import HttpResponse
from django.template.loader import render_to_string
from django.shortcuts import get_object_or_404
from django.utils.text import slugify
from django.utils import timezone
from uuid import UUID
from drf_spectacular.utils import (
    extend_schema,
    extend_schema_view,
    OpenApiParameter,
    OpenApiResponse,
)
from drf_spectacular.types import OpenApiTypes

from apps.accounts.permissions import IsAdminOrSuperAdmin
from apps.accounts.profile_permissions import is_super_admin_account
from apps.audit.models import AuditAction, AuditCategory
from apps.audit.services import log_audit_event
from apps.accounts.role_utils import has_role, has_any_role
from apps.academics.models import AcademicTerm, Class, ClassArm, Subject, ClassSubject
from .term_subjects import (
    term_curriculum_is_active, get_term_offering,
    get_confirmed_term_subject_enrollment_ids,
    get_unconfirmed_term_subject_enrollment_ids,
)
from apps.students.models import StudentGuardian, StudentEnrollment, StudentEnrollmentSubject
from apps.staff.models import TeacherAssignment
from .models import (
    Examination,
    AssessmentComponent,
    GradingScale,
    PassMarkConfiguration,
    StudentScore,
    StudentResult,
    StudentTermSummary,
    ResultWorkflowAudit,
    ScoreCorrectionRequest,
    ResultWorkflowStatus,
    ResultPublicationHold,
    ResultPublicationWithdrawal,
)
from .serializers import (
    ExaminationSerializer,
    AssessmentComponentSerializer,
    GradingScaleSerializer,
    PassMarkConfigurationSerializer,
    StudentScoreSerializer,
    BulkScoreEntrySerializer,
    SubjectScoreSubmitSerializer,
    ClassResultComputeSerializer,
    ClassResultWorkflowSerializer,
    ClassResultComputationResetSerializer,
    StudentResultSerializer,
    StudentTermSummarySerializer,
    ResultWorkflowAuditSerializer,
    ScoreCorrectionRequestCreateSerializer,
    ScoreCorrectionRequestSerializer,
    ScoreCorrectionReviewSerializer,
    ScoreSheetQuerySerializer,
    ScoreEntryComponentsQuerySerializer,
    ReportCardAssessmentUpdateSerializer,
    BulkReportCardAssessmentSerializer,
    ResultPublicationHoldSerializer,
    BulkResultPublicationHoldSerializer,
)
from .schemas import (
    BulkScoreEntryResponseSerializer,
    SubjectScoreSubmitResponseSerializer,
    ClassResultComputeResponseSerializer,
    ClassResultWorkflowResponseSerializer,
    ReportCardResponseSerializer,
)
from .filters import (
    ExaminationFilter,
    AssessmentComponentFilter,
    GradingScaleFilter,
    PassMarkConfigurationFilter,
    StudentScoreFilter,
    StudentResultFilter,
    StudentTermSummaryFilter,
)
from .permissions import (
    IsExamAdminOrReadOnly,
    IsAssignedScoreEntryTeacher,
    CanAccessResultRecord,
    CanManageClassTeacherReportCard,
    IsSuperAdminOnly,
    IsTeachingStaff,
)
from .services import (
    record_bulk_student_scores,
    submit_subject_scores,
    compute_class_term_results,
    transition_class_result_workflow,
    reset_class_term_result_computation,
    save_assessment_component_configuration,
    delete_assessment_component_configuration,
    save_grading_scale_configuration,
    delete_grading_scale_configuration,
    verify_teacher_subject_authority,
    get_applicable_components,
    invalidate_results_after_score_change,
    save_pass_mark_configuration,
    delete_pass_mark_configuration,
    request_score_correction,
    approve_score_correction_request,
    reject_score_correction_request,
    lock_class_result_scope_for_score_change,
    finalize_batched_class_term_results,
    notify_class_result_publication,
)
from .report_card_constants import AFFECTIVE_TRAITS, PSYCHOMOTOR_TRAITS
from .report_card_utils import report_card_details_complete
from .report_card_verification import build_report_card_verification
from .reports import (
    build_report_card_payload,
    build_bulk_report_card_payloads,
    generate_report_card_pdf_response,
    generate_bulk_report_cards_pdf_response,
)


def _public_report_card_json_value(value):
    """
    Recursively make a report-card payload safe for JSON responses.

    PDF/HTML rendering consumes private FieldFile/PNG sources before this
    helper is called. Browser previews use public media URLs/data URLs.
    Raw bytes are therefore never valid public JSON values.
    """
    if isinstance(value, (bytes, bytearray, memoryview)):
        return None
    if isinstance(value, dict):
        return {
            key: _public_report_card_json_value(item)
            for key, item in value.items()
            if key not in {"_media_files", "_media_paths", "_media_bytes"}
        }
    if isinstance(value, list):
        return [_public_report_card_json_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_public_report_card_json_value(item) for item in value)
    return value


class ExaminationPageNumberPagination(PageNumberPagination):
    """Allow the examination workflow pages to request useful page sizes."""
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 200



class ResultWorkflowAuditPagination(PageNumberPagination):
    """The result workflow audit trail is intentionally fixed at 15 rows/page."""
    page_size = 15
    page_size_query_param = None

def _validated_uuid_query_param(request, name, *, required=True):
    value = request.query_params.get(name)
    if not value and not required:
        return None
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        raise ValidationError({name: "A valid UUID is required."})


def _report_card_color_mode(request):
    """Validate the requested report-card output palette."""
    value = str(request.query_params.get("color_mode", "colour") or "colour").strip().lower().replace("-", "_")
    if value in {"colour", "color"}:
        return "colour"
    if value in {"black_white", "bw", "monochrome", "grayscale", "greyscale"}:
        return "black_white"
    raise ValidationError({
        "color_mode": "Choose either 'colour' or 'black_white'."
    })


@extend_schema_view(
    list=extend_schema(
        tags=['Examinations - Configuration'],
        summary='List examinations',
        description='Retrieve a paginated list of formal examination windows filtered by academic session, term, type, or status.',
    ),
    retrieve=extend_schema(
        tags=['Examinations - Configuration'],
        summary='Get examination details',
    ),
    create=extend_schema(
        tags=['Examinations - Configuration'],
        summary='Create an examination (Admin only)',
    ),
    update=extend_schema(
        tags=['Examinations - Configuration'],
        summary='Update an examination (Admin only)',
    ),
    partial_update=extend_schema(
        tags=['Examinations - Configuration'],
        summary='Partially update an examination (Admin only)',
    ),
    destroy=extend_schema(
        tags=['Examinations - Configuration'],
        summary='Delete an examination (Admin only)',
    ),
)
class ExaminationViewSet(viewsets.ModelViewSet):
    queryset = Examination.objects.select_related('academic_session', 'academic_term').prefetch_related('applicable_classes').all()
    serializer_class = ExaminationSerializer
    permission_classes = [permissions.IsAuthenticated, IsExamAdminOrReadOnly]
    filterset_class = ExaminationFilter
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = ['name', 'instructions']
    ordering_fields = ['start_date', 'created_at']


@extend_schema_view(
    list=extend_schema(
        tags=['Examinations - Configuration'],
        summary='List assessment components',
        description='Retrieve configured assessment components (e.g. CA1, CA2, Assignment, Exam) and their maximum scores and weightings.',
    ),
    retrieve=extend_schema(
        tags=['Examinations - Configuration'],
        summary='Get assessment component details',
    ),
    create=extend_schema(
        tags=['Examinations - Configuration'],
        summary='Create an assessment component (Admin only)',
        description='Creates an assessment component. Validates that active component weights within the same session/term/class scope do not exceed 100%.',
    ),
    update=extend_schema(
        tags=['Examinations - Configuration'],
        summary='Update an assessment component (Admin only)',
    ),
    partial_update=extend_schema(
        tags=['Examinations - Configuration'],
        summary='Partially update an assessment component (Admin only)',
    ),
    destroy=extend_schema(
        tags=['Examinations - Configuration'],
        summary='Delete an assessment component (Admin only)',
    ),
)
class AssessmentComponentViewSet(viewsets.ModelViewSet):
    queryset = AssessmentComponent.objects.select_related('academic_session', 'academic_term', 'class_obj').all()
    serializer_class = AssessmentComponentSerializer
    permission_classes = [permissions.IsAuthenticated, IsExamAdminOrReadOnly]
    filterset_class = AssessmentComponentFilter
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = ['name', 'code']
    ordering_fields = ['display_order', 'weight_percentage']

    def perform_create(self, serializer):
        save_assessment_component_configuration(serializer, self.request.user)

    def perform_update(self, serializer):
        save_assessment_component_configuration(
            serializer, self.request.user, instance=serializer.instance
        )

    def perform_destroy(self, instance):
        delete_assessment_component_configuration(instance, self.request.user)

    @action(
        detail=False,
        methods=['get'],
        url_path='for-score-entry',
        permission_classes=[permissions.IsAuthenticated, IsAssignedScoreEntryTeacher],
    )
    def for_score_entry(self, request):
        """Return only the components actually applicable to this teacher's assignment."""
        query = ScoreEntryComponentsQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        data = query.validated_data

        academic_term = get_object_or_404(
            AcademicTerm.objects.select_related('session'), pk=data['academic_term']
        )
        class_obj = get_object_or_404(Class, pk=data['class_obj'])
        subject = get_object_or_404(Subject, pk=data['subject'])
        class_arm = get_object_or_404(ClassArm, pk=data['class_arm']) if data.get('class_arm') else None

        if class_arm and class_arm.class_obj_id != class_obj.id:
            raise ValidationError({'class_arm': 'The selected class arm does not belong to this class.'})

        verify_teacher_subject_authority(
            request.user, academic_term.session, class_obj, subject, class_arm
        )
        if term_curriculum_is_active(academic_term, class_obj):
            offering = get_term_offering(academic_term, class_obj, subject)
            if offering is None or not offering.is_assessed:
                raise ValidationError({'subject': 'The selected subject is not offered and assessed for this class and term.'})
        elif not class_obj.class_subjects.filter(academic_session=academic_term.session, subject=subject, is_active=True, subject__is_active=True).exists():
            raise ValidationError({'subject': 'The selected subject is not active for this class.'})

        components = get_applicable_components(
            academic_term.session, academic_term, class_obj
        ).select_related('academic_session', 'academic_term', 'class_obj')
        return Response(
            AssessmentComponentSerializer(components, many=True).data,
            status=status.HTTP_200_OK,
        )


@extend_schema_view(
    list=extend_schema(
        tags=['Examinations - Configuration'],
        summary='List grading scales',
        description='Retrieve active or historical grading scales (score boundaries, letter grades, grade points, and remarks).',
    ),
    retrieve=extend_schema(
        tags=['Examinations - Configuration'],
        summary='Get grading scale details',
    ),
    create=extend_schema(
        tags=['Examinations - Configuration'],
        summary='Create a grading scale boundary (Admin only)',
        description='Creates a grade boundary and validates that score ranges do not overlap within the same session and education level.',
    ),
    update=extend_schema(
        tags=['Examinations - Configuration'],
        summary='Update a grading scale boundary (Admin only)',
    ),
    partial_update=extend_schema(
        tags=['Examinations - Configuration'],
        summary='Partially update a grading scale boundary (Admin only)',
    ),
    destroy=extend_schema(
        tags=['Examinations - Configuration'],
        summary='Delete a grading scale boundary (Admin only)',
    ),
)
class GradingScaleViewSet(viewsets.ModelViewSet):
    queryset = GradingScale.objects.select_related('academic_session').all()
    serializer_class = GradingScaleSerializer
    permission_classes = [permissions.IsAuthenticated, IsExamAdminOrReadOnly]
    filterset_class = GradingScaleFilter
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = ['grade_letter', 'remark']
    ordering_fields = ['min_score', 'grade_point']

    def perform_create(self, serializer):
        save_grading_scale_configuration(serializer, self.request.user)

    def perform_update(self, serializer):
        save_grading_scale_configuration(
            serializer, self.request.user, instance=serializer.instance
        )

    def perform_destroy(self, instance):
        delete_grading_scale_configuration(instance, self.request.user)


@extend_schema_view(
    list=extend_schema(
        tags=['Examinations - Configuration'],
        summary='List pass-mark configurations',
        description='Retrieve the pass mark configured for each academic-session and education-level pair.',
    ),
    retrieve=extend_schema(
        tags=['Examinations - Configuration'],
        summary='Get pass-mark configuration details',
    ),
    create=extend_schema(
        tags=['Examinations - Configuration'],
        summary='Create a pass-mark configuration (Admin only)',
    ),
    update=extend_schema(
        tags=['Examinations - Configuration'],
        summary='Update a pass-mark configuration (Admin only)',
    ),
    partial_update=extend_schema(
        tags=['Examinations - Configuration'],
        summary='Partially update a pass-mark configuration (Admin only)',
    ),
    destroy=extend_schema(
        tags=['Examinations - Configuration'],
        summary='Delete a pass-mark configuration (Admin only)',
    ),
)
class PassMarkConfigurationViewSet(viewsets.ModelViewSet):
    queryset = PassMarkConfiguration.objects.select_related('academic_session').all()
    serializer_class = PassMarkConfigurationSerializer
    permission_classes = [permissions.IsAuthenticated, IsExamAdminOrReadOnly]
    filterset_class = PassMarkConfigurationFilter
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = ['education_level', 'academic_session__name']
    ordering_fields = ['pass_mark', 'education_level']

    def perform_create(self, serializer):
        save_pass_mark_configuration(serializer, self.request.user)

    def perform_update(self, serializer):
        save_pass_mark_configuration(
            serializer, self.request.user, instance=serializer.instance
        )

    def perform_destroy(self, instance):
        delete_pass_mark_configuration(instance, self.request.user)


@extend_schema_view(
    list=extend_schema(
        tags=['Examinations - Score Entry'],
        summary='List student raw assessment scores',
        description='Only authenticated STAFF accounts with a linked profile can access score records, and only within their own active subject-teacher assignments. Administrator roles do not grant score-sheet access.',
    ),
    retrieve=extend_schema(
        tags=['Examinations - Score Entry'],
        summary='Get individual student score record',
    ),
    create=extend_schema(
        tags=['Examinations - Score Entry'],
        summary='Create a single student score record',
    ),
    update=extend_schema(
        tags=['Examinations - Score Entry'],
        summary='Update a single student score record',
    ),
    partial_update=extend_schema(
        tags=['Examinations - Score Entry'],
        summary='Partially update a single student score record',
    ),
    destroy=extend_schema(
        tags=['Examinations - Score Entry'],
        summary='Delete a student score record',
    ),
)
class StudentScoreViewSet(viewsets.ModelViewSet):
    queryset = StudentScore.objects.select_related(
        'student_enrollment__student__user',
        'student_enrollment__class_obj',
        'student_enrollment__class_arm',
        'academic_term',
        'subject',
        'assessment_component',
    ).all()
    serializer_class = StudentScoreSerializer
    permission_classes = [permissions.IsAuthenticated, IsAssignedScoreEntryTeacher]
    filterset_class = StudentScoreFilter
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = [
        'student_enrollment__student__first_name',
        'student_enrollment__student__last_name',
        'student_enrollment__student__user__login_id',
        'subject__name',
    ]
    ordering_fields = ['score', 'created_at']

    @extend_schema(
        tags=['Examinations - Score Entry'],
        summary='Retrieve an assignment-scoped student score sheet',
        description=(
            'Returns the active enrolled/repeating students and their saved score for the selected '
            'assessment component. Teachers must provide the exact class arm when their assignment '
            'is arm-specific. The endpoint is scoped by the authenticated teaching assignment.'
        ),
        responses={200: OpenApiResponse(description='Score sheet and enrolled student rows.')},
    )
    @action(detail=False, methods=['get'], url_path='score-sheet')
    def score_sheet(self, request):
        query = ScoreSheetQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        data = query.validated_data

        academic_term = get_object_or_404(
            AcademicTerm.objects.select_related('session'),
            pk=data['academic_term'],
        )
        class_obj = get_object_or_404(Class, pk=data['class_obj'])
        subject = get_object_or_404(Subject, pk=data['subject'])
        component = get_object_or_404(
            AssessmentComponent.objects.select_related('academic_session', 'academic_term'),
            pk=data['assessment_component'],
        )
        class_arm = (
            get_object_or_404(ClassArm, pk=data['class_arm'])
            if data.get('class_arm') else None
        )

        if class_arm and class_arm.class_obj_id != class_obj.id:
            raise ValidationError({"class_arm": "The selected class arm does not belong to this class."})
        if component.academic_term_id != academic_term.id:
            raise ValidationError({"assessment_component": "Component does not belong to this term."})
        if component.academic_session_id != academic_term.session_id:
            raise ValidationError({"assessment_component": "Component does not belong to this academic session."})
        if component.class_obj_id and component.class_obj_id != class_obj.id:
            raise ValidationError({"assessment_component": "Component is restricted to a different class."})
        if not component.is_active or not get_applicable_components(
            academic_term.session, academic_term, class_obj
        ).filter(pk=component.pk).exists():
            raise ValidationError({"assessment_component": "Component is not active for this class and term."})
        use_term_registrations = term_curriculum_is_active(academic_term, class_obj)
        term_offering = get_term_offering(academic_term, class_obj, subject) if use_term_registrations else None
        class_subject = None
        if use_term_registrations:
            if term_offering is None:
                raise ValidationError({"subject": "The selected subject is not offered for this class and term."})
            if not term_offering.is_assessed:
                raise ValidationError({"subject": "This subject is not enabled for assessment in the selected term."})
        else:
            class_subject = class_obj.class_subjects.filter(
                academic_session=academic_term.session, subject=subject,
                is_active=True, subject__is_active=True,
            ).first()
            if class_subject is None:
                raise ValidationError({"subject": "The selected subject is not active for this class."})

        verify_teacher_subject_authority(
            request.user, academic_term.session, class_obj, subject, class_arm
        )

        enrollment_statuses = [
            StudentEnrollment.EnrollmentStatus.ENROLLED,
            StudentEnrollment.EnrollmentStatus.REPEATING,
        ]
        enrollments = StudentEnrollment.objects.filter(
            academic_session=academic_term.session,
            class_obj=class_obj,
            status__in=enrollment_statuses,
        ).select_related('student__user', 'class_arm').only(
            'id', 'student_id', 'class_arm_id', 'academic_track',
            'subjects_submitted', 'subjects_confirmed',
            'student__first_name', 'student__last_name', 'student__middle_name',
            'student__user__login_id',
            'class_arm__id', 'class_arm__name',
        ).order_by(
            'student__last_name', 'student__first_name'
        )
        if class_arm:
            enrollments = enrollments.filter(class_arm=class_arm)

        all_enrollment_rows = list(enrollments)
        if use_term_registrations:
            scoped_ids = [row.id for row in all_enrollment_rows]
            unconfirmed_ids = get_unconfirmed_term_subject_enrollment_ids(
                academic_term, class_obj, term_offering, enrollment_ids=scoped_ids,
            )
            registered_enrollment_ids = get_confirmed_term_subject_enrollment_ids(
                academic_term, class_obj, term_offering, enrollment_ids=scoped_ids,
            )
            unconfirmed_enrollment_count = len(unconfirmed_ids)
            enrollment_rows = [row for row in all_enrollment_rows
                               if row.id in registered_enrollment_ids]
        else:
            unconfirmed_enrollment_count = sum(
                1 for enrollment in all_enrollment_rows
                if class_subject.is_available_for_track(enrollment.academic_track)
                and (not enrollment.subjects_submitted or not enrollment.subjects_confirmed)
            )
            subject_registrations = StudentEnrollmentSubject.objects.filter(
                student_enrollment_id__in=[row.id for row in all_enrollment_rows],
                class_subject__academic_session=academic_term.session,
                class_subject__class_obj=class_obj, class_subject__subject=subject,
                class_subject__is_active=True, class_subject__subject__is_active=True,
            ).select_related('class_subject__subject')
            track_by_enrollment = {enrollment.id: enrollment.academic_track for enrollment in all_enrollment_rows}
            registered_enrollment_ids = {
                registration.student_enrollment_id for registration in subject_registrations
                if registration.class_subject.is_available_for_track(track_by_enrollment.get(registration.student_enrollment_id))
            }
            enrollment_rows = [enrollment for enrollment in all_enrollment_rows
                               if enrollment.subjects_submitted and enrollment.subjects_confirmed
                               and enrollment.id in registered_enrollment_ids]
        # Only retrieve saved marks for confirmed students registered for this
        # subject and eligible under the selected track's curriculum.
        existing_scores_qs = StudentScore.objects.filter(
            student_enrollment_id__in=[row.id for row in enrollment_rows],
            academic_term=academic_term,
            subject=subject,
            assessment_component=component,
        )
        if class_arm:
            existing_scores_qs = existing_scores_qs.filter(
                student_enrollment__class_arm=class_arm
            )
        latest_correction = ScoreCorrectionRequest.objects.filter(
            student_score_id=OuterRef('pk'),
        ).order_by('-created_at', '-id')
        existing_scores = existing_scores_qs.annotate(
            latest_correction_id=Subquery(latest_correction.values('id')[:1]),
            latest_correction_status=Subquery(latest_correction.values('status')[:1]),
            latest_correction_review_reason=Subquery(latest_correction.values('review_reason')[:1]),
        ).only(
            'id', 'student_enrollment_id', 'score', 'is_absent',
            'is_exempted', 'remarks', 'status', 'submitted_at', 'max_score_snapshot',
        )
        score_by_enrollment = {
            score.student_enrollment_id: score for score in existing_scores
        }

        rows = []
        for enrollment in enrollment_rows:
            student = enrollment.student
            score = score_by_enrollment.get(enrollment.id)
            rows.append({
                "student_enrollment": str(enrollment.id),
                "student_id": str(student.id),
                "admission_number": student.user.login_id,
                "student_name": (
                    f"{student.last_name}, {student.first_name} {student.middle_name or ''}"
                ).strip(),
                "class_arm_id": str(enrollment.class_arm_id) if enrollment.class_arm_id else None,
                "class_arm_name": enrollment.class_arm.name if enrollment.class_arm else None,
                "score_id": str(score.id) if score else None,
                "score": str(score.score) if score and score.score is not None else None,
                "is_absent": score.is_absent if score else False,
                "is_exempted": score.is_exempted if score else False,
                "remarks": score.remarks or "" if score else "",
                "status": score.status if score else None,
                "submitted_at": score.submitted_at.isoformat() if score and score.submitted_at else None,
                "max_score_snapshot": str(score.max_score_snapshot) if score else None,
                "latest_correction_id": str(score.latest_correction_id)
                    if score and score.latest_correction_id else None,
                "latest_correction_status": score.latest_correction_status if score else None,
                "latest_correction_review_reason": score.latest_correction_review_reason if score else None,
            })

        return Response({
            "success": True,
            "data": {
                "academic_term": str(academic_term.id),
                "session_name": academic_term.session.name,
                "class_obj": str(class_obj.id),
                "class_name": class_obj.name,
                "class_arm": str(class_arm.id) if class_arm else None,
                "class_arm_name": class_arm.name if class_arm else None,
                "subject": str(subject.id),
                "subject_name": subject.name,
                "unconfirmed_enrollment_count": unconfirmed_enrollment_count,
                "registered_student_count": len(enrollment_rows),
                "assessment_component": {
                    "id": str(component.id),
                    "name": component.name,
                    "code": component.code,
                    "category": component.category,
                    "maximum_score": str(component.maximum_score),
                    "weight_percentage": str(component.weight_percentage),
                },
                "rows": rows,
            },
        }, status=status.HTTP_200_OK)

    @transaction.atomic
    def perform_create(self, serializer):
        enrollment = serializer.validated_data['student_enrollment']
        academic_term = serializer.validated_data['academic_term']
        subject = serializer.validated_data['subject']
        self._assert_score_context_editable(enrollment, academic_term, subject)
        score = serializer.save(
            entered_by=self.request.user,
            last_modified_by=self.request.user,
        )
        invalidate_results_after_score_change(
            score.student_enrollment, score.academic_term, self.request.user
        )

    @transaction.atomic
    def perform_update(self, serializer):
        instance = serializer.instance
        old_enrollment = instance.student_enrollment
        old_term = instance.academic_term

        self._assert_score_context_editable(
            old_enrollment, old_term, instance.subject
        )
        new_enrollment = serializer.validated_data.get(
            'student_enrollment', old_enrollment
        )
        new_term = serializer.validated_data.get('academic_term', old_term)
        new_subject = serializer.validated_data.get('subject', instance.subject)
        self._assert_score_context_editable(
            new_enrollment, new_term, new_subject
        )

        score = serializer.save(last_modified_by=self.request.user)
        invalidate_results_after_score_change(
            old_enrollment, old_term, self.request.user
        )
        if (
            new_enrollment.id != old_enrollment.id
            or new_term.id != old_term.id
            or new_enrollment.class_obj_id != old_enrollment.class_obj_id
            or new_enrollment.academic_session_id != old_enrollment.academic_session_id
        ):
            invalidate_results_after_score_change(
                score.student_enrollment, score.academic_term, self.request.user
            )

    @transaction.atomic
    def perform_destroy(self, instance):
        self._assert_score_context_editable(
            instance.student_enrollment,
            instance.academic_term,
            instance.subject,
        )
        enrollment = instance.student_enrollment
        academic_term = instance.academic_term
        instance.delete()
        invalidate_results_after_score_change(
            enrollment, academic_term, self.request.user
        )

    @staticmethod
    def _assert_score_context_editable(enrollment, academic_term, subject):
        lock_class_result_scope_for_score_change(
            academic_session_id=enrollment.academic_session_id,
            class_obj_id=enrollment.class_obj_id,
            academic_term_id=academic_term.id,
        )

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset()
        if not has_role(user, 'STAFF') or not hasattr(user, 'staff_profile'):
            return qs.none()

        # Keep the assignment tuple correlated in SQL. This avoids materialising
        # every assignment and constructing a large OR expression per teacher.
        # Administrator roles do not widen this queryset; only the user's own
        # active subject-teacher assignments can expose score records.
        assigned_scope = TeacherAssignment.objects.filter(
            staff_id=user.staff_profile.pk,
            academic_session_id=OuterRef('student_enrollment__academic_session_id'),
            class_obj_id=OuterRef('student_enrollment__class_obj_id'),
            subject_id=OuterRef('subject_id'),
            assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
            is_active=True,
            staff__user__is_active=True,
            class_obj__is_active=True,
            subject__is_active=True,
        ).filter(
            Q(class_arm__isnull=True, class_obj__is_active=True)
            | Q(class_arm_id=OuterRef('student_enrollment__class_arm_id'), class_arm__is_active=True)
        )
        return qs.annotate(
            _has_active_score_assignment=Exists(assigned_scope)
        ).filter(_has_active_score_assignment=True)

    @extend_schema(
        tags=['Examinations - Score Entry'],
        summary='Bulk enter or update raw student scores',
        description=(
            'Atomically records or updates raw marks for a class, subject, and assessment component. '
            'Verifies TeacherAssignment authority, checks maximum score bounds, and snapshots component weights.'
        ),
        request=BulkScoreEntrySerializer,
        responses={
            200: BulkScoreEntryResponseSerializer,
            400: OpenApiResponse(description='Validation error (score exceeds max, invalid enrollment, or locked result).'),
            403: OpenApiResponse(description='Permission denied (teacher not assigned to subject/class).'),
        },
    )
    @action(detail=False, methods=['post'], url_path='bulk-entry')
    def bulk_entry(self, request):
        serializer = BulkScoreEntrySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        saved_scores = record_bulk_student_scores(serializer.validated_data, request.user)
        return Response({
            "success": True,
            "message": f"Successfully saved {len(saved_scores)} student score record(s).",
            "data": StudentScoreSerializer(saved_scores, many=True).data,
        }, status=status.HTTP_200_OK)

    @extend_schema(
        tags=['Examinations - Score Entry'],
        summary='Submit subject scores for administrative review',
        description='Transitions DRAFT scores for the specified term, class, subject, and optional class arm to SUBMITTED and records a workflow audit entry.',
        request=SubjectScoreSubmitSerializer,
        responses={
            200: SubjectScoreSubmitResponseSerializer,
            400: OpenApiResponse(description='No draft scores found for the specified class and subject.'),
            403: OpenApiResponse(description='User is not authorized for this subject/class.'),
        },
    )
    @action(detail=False, methods=['post'], url_path='submit')
    def submit_scores(self, request):
        serializer = SubjectScoreSubmitSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        updated_count = submit_subject_scores(
            academic_term_id=data['academic_term'],
            class_id=data['class_obj'],
            subject_id=data['subject'],
            user=request.user,
            class_arm_id=data.get('class_arm'),
        )
        return Response({
            "success": True,
            "message": f"Successfully submitted {updated_count} score record(s) for review.",
            "data": {"submitted_count": updated_count},
        }, status=status.HTTP_200_OK)


class ScoreCorrectionRequestViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """Teacher-created correction requests with administrator-only decisions."""
    serializer_class = ScoreCorrectionRequestSerializer
    pagination_class = ExaminationPageNumberPagination

    def get_permissions(self):
        if self.action == 'create':
            return [permissions.IsAuthenticated(), IsTeachingStaff()]
        return [permissions.IsAuthenticated(), IsAdminOrSuperAdmin()]

    def get_queryset(self):
        queryset = ScoreCorrectionRequest.objects.select_related(
            'student_score__student_enrollment__academic_session',
            'student_score__student_enrollment__class_obj',
            'student_score__student_enrollment__class_arm',
            'student_score__student_enrollment__student__user',
            'student_score__subject',
            'student_score__assessment_component',
            'requested_by',
            'reviewed_by',
        ).all()
        params = self.request.query_params
        status_filter = params.get('status')
        if status_filter and status_filter.upper() != 'ALL':
            queryset = queryset.filter(status=status_filter.upper())
        if params.get('academic_term'):
            queryset = queryset.filter(student_score__academic_term_id=params['academic_term'])
        if params.get('class_obj'):
            queryset = queryset.filter(student_score__student_enrollment__class_obj_id=params['class_obj'])
        if params.get('class_arm'):
            queryset = queryset.filter(student_score__student_enrollment__class_arm_id=params['class_arm'])
        return queryset.order_by('-created_at')

    def get_serializer_class(self):
        if self.action == 'create':
            return ScoreCorrectionRequestCreateSerializer
        if self.action in {'approve', 'reject'}:
            return ScoreCorrectionReviewSerializer
        return ScoreCorrectionRequestSerializer

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        correction = request_score_correction(
            student_score_id=data['student_score'],
            proposed_score=data.get('proposed_score'),
            proposed_is_absent=data.get('proposed_is_absent', False),
            proposed_is_exempted=data.get('proposed_is_exempted', False),
            reason=data['reason'],
            user=request.user,
        )
        output = ScoreCorrectionRequestSerializer(correction, context=self.get_serializer_context())
        return Response({
            'success': True,
            'message': 'Score correction request submitted for administrator review.',
            'data': output.data,
        }, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], url_path='approve')
    def approve(self, request, pk=None):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        correction = approve_score_correction_request(
            correction_id=pk,
            user=request.user,
            review_reason=serializer.validated_data.get('review_reason', ''),
        )
        output = ScoreCorrectionRequestSerializer(correction, context=self.get_serializer_context())
        return Response({
            'success': True,
            'message': 'Correction approved and applied. Affected computed results were invalidated where applicable.',
            'data': output.data,
        }, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='reject')
    def reject(self, request, pk=None):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        correction = reject_score_correction_request(
            correction_id=pk,
            user=request.user,
            review_reason=serializer.validated_data.get('review_reason', ''),
        )
        output = ScoreCorrectionRequestSerializer(correction, context=self.get_serializer_context())
        return Response({
            'success': True,
            'message': 'Score correction request rejected. The submitted score remains unchanged.',
            'data': output.data,
        }, status=status.HTTP_200_OK)


@extend_schema_view(
    list=extend_schema(
        tags=['Examinations - Results & Report Cards'],
        summary='List computed subject-level results',
        description=(
            'Returns computed subject results (CA total, exam score, total score, grade, position, and class stats). '
            'Students and Parents only see results in PUBLISHED or LOCKED status.'
        ),
    ),
    retrieve=extend_schema(
        tags=['Examinations - Results & Report Cards'],
        summary='Get a single subject-level result record',
    ),
)
class StudentResultViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = StudentResult.objects.select_related(
        'student_enrollment__student__user',
        'student_enrollment__class_obj',
        'student_enrollment__class_arm',
        'academic_term',
        'subject',
    ).all()
    serializer_class = StudentResultSerializer
    permission_classes = [permissions.IsAuthenticated, CanAccessResultRecord]
    filterset_class = StudentResultFilter
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = [
        'student_enrollment__student__first_name',
        'student_enrollment__student__last_name',
        'student_enrollment__student__user__login_id',
        'subject__name',
    ]
    ordering_fields = ['total_score', 'subject_position']

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset()
        published_states = [ResultWorkflowStatus.PUBLISHED, ResultWorkflowStatus.LOCKED]

        if user.is_superuser or has_any_role(user, {'SUPER_ADMIN', 'ADMIN'}):
            return qs

        if has_role(user, 'STAFF') and hasattr(user, 'staff_profile'):
            assignments = TeacherAssignment.objects.filter(
                staff=user.staff_profile,
                is_active=True,
            ).values_list(
                'academic_session_id', 'class_obj_id', 'class_arm_id', 'subject_id'
            )
            assignment_scope = Q(pk__in=[])
            for session_id, class_id, class_arm_id, subject_id in assignments:
                scope = Q(
                    student_enrollment__academic_session_id=session_id,
                    student_enrollment__class_obj_id=class_id,
                )
                if class_arm_id:
                    scope &= Q(student_enrollment__class_arm_id=class_arm_id)
                # A subject-specific assignment grants access only to that
                # subject. A class-level assignment (subject=None) grants
                # access to the class's subject results.
                if subject_id:
                    scope &= Q(subject_id=subject_id)
                assignment_scope |= scope
            return qs.filter(assignment_scope)

        if has_role(user, 'STUDENT') and hasattr(user, 'student_profile'):
            active_holds = ResultPublicationHold.objects.filter(
                student_id=OuterRef('student_enrollment__student_id'),
                academic_term_id=OuterRef('academic_term_id'),
                status=ResultPublicationHold.Status.ACTIVE,
            )
            active_withdrawals = ResultPublicationWithdrawal.objects.filter(
                academic_term_id=OuterRef('academic_term_id'),
                class_obj_id=OuterRef('student_enrollment__class_obj_id'), is_active=True,
            ).filter(class_arm_id=OuterRef('student_enrollment__class_arm_id'))
            return qs.annotate(
                _has_active_publication_hold=Exists(active_holds),
                _has_active_result_withdrawal=Exists(active_withdrawals),
            ).filter(
                student_enrollment__student=user.student_profile,
                status__in=published_states,
                _has_active_publication_hold=False,
                _has_active_result_withdrawal=False,
            )

        if has_role(user, 'PARENT'):
            linked_students = StudentGuardian.objects.filter(guardian=user).values_list('student_id', flat=True)
            active_holds = ResultPublicationHold.objects.filter(
                student_id=OuterRef('student_enrollment__student_id'),
                academic_term_id=OuterRef('academic_term_id'),
                status=ResultPublicationHold.Status.ACTIVE,
            )
            active_withdrawals = ResultPublicationWithdrawal.objects.filter(
                academic_term_id=OuterRef('academic_term_id'),
                class_obj_id=OuterRef('student_enrollment__class_obj_id'), is_active=True,
            ).filter(class_arm_id=OuterRef('student_enrollment__class_arm_id'))
            return qs.annotate(
                _has_active_publication_hold=Exists(active_holds),
                _has_active_result_withdrawal=Exists(active_withdrawals),
            ).filter(
                student_enrollment__student_id__in=linked_students,
                status__in=published_states,
                _has_active_publication_hold=False,
                _has_active_result_withdrawal=False,
            )

        return qs.none()


@extend_schema_view(
    list=extend_schema(
        tags=['Examinations - Results & Report Cards'],
        summary='List student term performance summaries',
        description=(
            'Returns term performance master records (total score, average, GPA, class/arm position, and workflow status). '
            'Students and Parents only receive their own or linked children\'s PUBLISHED/LOCKED summaries.'
        ),
    ),
    retrieve=extend_schema(
        tags=['Examinations - Results & Report Cards'],
        summary='Get a student term performance summary',
    ),
    update=extend_schema(
        tags=['Examinations - Results & Report Cards'],
        summary='Update teacher/principal remarks on a term summary',
    ),
    partial_update=extend_schema(
        tags=['Examinations - Results & Report Cards'],
        summary='Partially update teacher/principal remarks on a term summary',
    ),
)
class StudentTermSummaryViewSet(viewsets.ModelViewSet):
    queryset = StudentTermSummary.objects.select_related(
        'student_enrollment__student__user',
        'student_enrollment__academic_session',
        'student_enrollment__class_obj',
        'student_enrollment__class_arm',
        'academic_term',
        'examination',
    ).prefetch_related(
        Prefetch(
            'student_enrollment__subject_results',
            queryset=StudentResult.objects.select_related('subject').order_by('subject__name'),
            to_attr='_prefetched_subject_results',
        )
    ).all()
    serializer_class = StudentTermSummarySerializer
    permission_classes = [permissions.IsAuthenticated, CanAccessResultRecord]
    filterset_class = StudentTermSummaryFilter
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = [
        'student_enrollment__student__first_name',
        'student_enrollment__student__last_name',
        'student_enrollment__student__user__login_id',
    ]
    ordering_fields = ['average_score', 'class_position', 'arm_position']
    pagination_class = ExaminationPageNumberPagination

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset()
        published_states = [ResultWorkflowStatus.PUBLISHED, ResultWorkflowStatus.LOCKED]

        if user.is_superuser or has_any_role(user, {'SUPER_ADMIN', 'ADMIN'}):
            return qs

        if has_role(user, 'STAFF') and hasattr(user, 'staff_profile'):
            # A complete term summary exposes every subject mark, overall
            # average, position and report-card remarks. Only an assigned
            # class teacher may see it; subject teachers and supervisors must
            # use their narrower workspaces.
            class_teacher_assignment = TeacherAssignment.objects.filter(
                staff_id=user.staff_profile.pk,
                academic_session_id=OuterRef('student_enrollment__academic_session_id'),
                class_obj_id=OuterRef('student_enrollment__class_obj_id'),
                is_active=True,
                staff__user__is_active=True,
                class_obj__is_active=True,
            ).filter(
                Q(class_arm__isnull=True)
                | Q(
                    class_arm_id=OuterRef('student_enrollment__class_arm_id'),
                    class_arm__is_active=True,
                )
            ).filter(
                Q(is_class_teacher=True)
                | Q(assignment_type=TeacherAssignment.AssignmentType.CLASS_TEACHER)
            )
            return qs.annotate(
                _has_class_teacher_assignment=Exists(class_teacher_assignment)
            ).filter(_has_class_teacher_assignment=True)

        if has_role(user, 'STUDENT') and hasattr(user, 'student_profile'):
            active_holds = ResultPublicationHold.objects.filter(
                student_id=OuterRef('student_enrollment__student_id'),
                academic_term_id=OuterRef('academic_term_id'),
                status=ResultPublicationHold.Status.ACTIVE,
            )
            active_withdrawals = ResultPublicationWithdrawal.objects.filter(
                academic_term_id=OuterRef('academic_term_id'),
                class_obj_id=OuterRef('student_enrollment__class_obj_id'), is_active=True,
            ).filter(class_arm_id=OuterRef('student_enrollment__class_arm_id'))
            return qs.annotate(
                _has_active_publication_hold=Exists(active_holds),
                _has_active_result_withdrawal=Exists(active_withdrawals),
            ).filter(
                student_enrollment__student=user.student_profile,
                status__in=published_states,
                _has_active_publication_hold=False,
                _has_active_result_withdrawal=False,
            )

        if has_role(user, 'PARENT'):
            linked_students = StudentGuardian.objects.filter(guardian=user).values_list('student_id', flat=True)
            active_holds = ResultPublicationHold.objects.filter(
                student_id=OuterRef('student_enrollment__student_id'),
                academic_term_id=OuterRef('academic_term_id'),
                status=ResultPublicationHold.Status.ACTIVE,
            )
            active_withdrawals = ResultPublicationWithdrawal.objects.filter(
                academic_term_id=OuterRef('academic_term_id'),
                class_obj_id=OuterRef('student_enrollment__class_obj_id'), is_active=True,
            ).filter(class_arm_id=OuterRef('student_enrollment__class_arm_id'))
            return qs.annotate(
                _has_active_publication_hold=Exists(active_holds),
                _has_active_result_withdrawal=Exists(active_withdrawals),
            ).filter(
                student_enrollment__student_id__in=linked_students,
                status__in=published_states,
                _has_active_publication_hold=False,
                _has_active_result_withdrawal=False,
            )

        return qs.none()

    def create(self, request, *args, **kwargs):
        raise MethodNotAllowed(request.method)

    def update(self, request, *args, **kwargs):
        # Full replacement is not a supported way to change a computed result.
        raise MethodNotAllowed(request.method)

    def destroy(self, request, *args, **kwargs):
        # Summary rows are created by the computation service and must never
        # be removed through the generic CRUD endpoint.
        raise MethodNotAllowed(request.method)

    def partial_update(self, request, *args, **kwargs):
        """Allow audited administrator-only remark edits while still in review."""
        summary = self.get_object()
        allowed_fields = {'teacher_remarks', 'principal_remarks'}
        supplied_fields = set(request.data.keys())
        unsupported_fields = supplied_fields - allowed_fields
        if unsupported_fields:
            raise ValidationError({
                'detail': (
                    'Only teacher_remarks and principal_remarks may be edited '
                    'through this endpoint. Use the dedicated report-card assessment workflow '
                    'for attendance and trait ratings.'
                ),
                'unsupported_fields': sorted(unsupported_fields),
            })
        if not supplied_fields:
            raise ValidationError({'detail': 'Provide at least one remark field to update.'})

        with transaction.atomic():
            summary = StudentTermSummary.objects.select_for_update(of=('self',)).select_related(
                'student_enrollment__student'
            ).get(pk=summary.pk)
            if summary.status in (
                ResultWorkflowStatus.APPROVED,
                ResultWorkflowStatus.PUBLISHED,
                ResultWorkflowStatus.LOCKED,
            ):
                raise ValidationError(
                    'Reopen the class result for review before editing report-card remarks.'
                )

            serializer = self.get_serializer(summary, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            previous_values = {
                field: getattr(summary, field) or ''
                for field in serializer.validated_data
            }
            updated_summary = serializer.save()
            new_values = {
                field: getattr(updated_summary, field) or ''
                for field in serializer.validated_data
            }
            student = summary.student_enrollment.student
            student_name = f'{student.last_name}, {student.first_name} {student.middle_name or ""}'.strip()
            log_audit_event(
                action=AuditAction.UPDATE,
                category=AuditCategory.EXAMINATIONS,
                description=f'Updated administrator report-card remarks for {student_name}.',
                actor=request.user,
                affected_object=updated_summary,
                previous_values=previous_values,
                new_values=new_values,
                metadata={
                    'academic_term_id': str(summary.academic_term_id),
                    'academic_session_id': str(summary.student_enrollment.academic_session_id),
                    'class_id': str(summary.student_enrollment.class_obj_id),
                    'class_arm_id': str(summary.student_enrollment.class_arm_id)
                    if summary.student_enrollment.class_arm_id else None,
                    'updated_fields': list(serializer.validated_data.keys()),
                },
            )

        return Response(self.get_serializer(updated_summary).data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=['Examinations - Results & Report Cards'],
        summary='Update supplementary report-card details (assigned class teacher or admin)',
        description=(
            'Updates term attendance totals, class-teacher remarks and affective/psychomotor ratings for one student report card. '
            'This does not alter computed marks. Approved, published or locked results must be reopened before editing.'
        ),
        request=ReportCardAssessmentUpdateSerializer,
        responses={200: OpenApiResponse(description='Report-card supplementary details saved.')},
    )
    @action(
        detail=True,
        methods=['patch'],
        url_path='report-card-assessment',
        permission_classes=[permissions.IsAuthenticated, CanManageClassTeacherReportCard],
    )
    def report_card_assessment(self, request, pk=None):
        # get_object applies the existing queryset scoping and object permission.
        current = self.get_object()
        with transaction.atomic():
            # Lock only the summary row. Avoid select_related joins here because
            # student/class-arm relations may be nullable and PostgreSQL cannot
            # lock the nullable side of an outer join.
            summary = StudentTermSummary.objects.select_for_update().get(pk=current.pk)
            if summary.status in (
                ResultWorkflowStatus.APPROVED,
                ResultWorkflowStatus.PUBLISHED,
                ResultWorkflowStatus.LOCKED,
            ):
                raise ValidationError({
                    'detail': 'Reopen this class result for review before editing report-card details.'
                })

            serializer = ReportCardAssessmentUpdateSerializer(
                data=request.data,
                context={'summary': summary},
            )
            serializer.is_valid(raise_exception=True)
            changes = serializer.validated_data
            if not changes:
                raise ValidationError({'detail': 'Provide at least one report-card field to update.'})

            previous_values = {
                field: (str(getattr(summary, field).pk) if hasattr(getattr(summary, field), 'pk') else getattr(summary, field))
                for field in changes
            }
            for field, value in changes.items():
                setattr(summary, field, value)
            summary.save(update_fields=[*changes.keys(), 'updated_at'])
            new_values = {
                field: (str(getattr(summary, field).pk) if hasattr(getattr(summary, field), 'pk') else getattr(summary, field))
                for field in changes
            }

            student = current.student_enrollment.student
            student_name = f'{student.last_name}, {student.first_name} {student.middle_name or ""}'.strip()
            log_audit_event(
                action=AuditAction.UPDATE,
                category=AuditCategory.EXAMINATIONS,
                description=f'Updated supplementary report-card details for {student_name}.',
                actor=request.user,
                affected_object=summary,
                previous_values=previous_values,
                new_values=new_values,
                metadata={
                    'academic_term_id': str(summary.academic_term_id),
                    'academic_session_id': str(current.student_enrollment.academic_session_id),
                    'class_id': str(current.student_enrollment.class_obj_id),
                    'class_arm_id': str(current.student_enrollment.class_arm_id) if current.student_enrollment.class_arm_id else None,
                    'updated_fields': list(changes.keys()),
                },
            )

        affective = summary.affective_assessment or {}
        psychomotor = summary.psychomotor_assessment or {}
        total_school_days = (
            summary.examination.total_school_days
            if summary.examination_id and summary.examination.total_school_days is not None
            else summary.attendance_total_school_days
        )
        days_absent = summary.attendance_days_absent
        if days_absent is None and total_school_days is not None and summary.attendance_days_present is not None:
            days_absent = total_school_days - summary.attendance_days_present
        days_present = (
            total_school_days - days_absent
            if total_school_days is not None and days_absent is not None
            else summary.attendance_days_present
        )
        attendance = {
            'is_recorded': total_school_days is not None and days_absent is not None,
            'total_school_days': total_school_days,
            'days_present': days_present,
            'days_absent': days_absent,
        }
        details_complete = report_card_details_complete(summary)
        return Response({
            'success': True,
            'message': 'Report-card supplementary details saved successfully.',
            'data': {
                'attendance': attendance,
                'affective_assessment': [
                    {'trait': trait, 'rating': affective.get(trait, '')}
                    for trait in AFFECTIVE_TRAITS
                ],
                'psychomotor_assessment': [
                    {'trait': trait, 'rating': psychomotor.get(trait, '')}
                    for trait in PSYCHOMOTOR_TRAITS
                ],
                'report_card_details_complete': details_complete,
            },
        }, status=status.HTTP_200_OK)

    @extend_schema(
        tags=['Examinations - Results & Report Cards'],
        summary='Save all class-teacher report-card details in one batch',
        description=(
            'Atomically saves attendance days absent, 1-to-5 affective and psychomotor ratings, '
            'and teacher remarks for every student in the selected class/term/examination.'
        ),
        request=BulkReportCardAssessmentSerializer,
        responses={200: OpenApiResponse(description='Batch report-card details saved.')},
    )
    @action(
        detail=False,
        methods=['post'],
        url_path='bulk-report-card-assessment',
        permission_classes=[permissions.IsAuthenticated, CanManageClassTeacherReportCard],
    )
    def bulk_report_card_assessment(self, request):
        serializer = BulkReportCardAssessmentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        academic_term = get_object_or_404(AcademicTerm, pk=data['academic_term'])
        class_obj = get_object_or_404(Class, pk=data['class_obj'])
        class_arm = None
        if data.get('class_arm'):
            class_arm = get_object_or_404(ClassArm, pk=data['class_arm'], class_obj=class_obj)
        examination = data['examination']
        save_mode = data.get('save_mode', 'COMPLETE')
        if (
            examination.academic_term_id != academic_term.pk
            or examination.academic_session_id != academic_term.session_id
        ):
            raise ValidationError({'examination': 'The selected examination does not belong to the selected academic term and session.'})
        if examination.applicable_classes.exists() and not examination.applicable_classes.filter(pk=class_obj.pk).exists():
            raise ValidationError({'examination': 'The selected examination does not apply to this class.'})

        student_payloads = {str(item['summary_id']): item for item in data['students']}
        requested_ids = list(student_payloads.keys())
        scoped = self.get_queryset().filter(
            pk__in=requested_ids,
            academic_term=academic_term,
            student_enrollment__academic_session=academic_term.session,
            student_enrollment__class_obj=class_obj,
        )
        if class_arm:
            scoped = scoped.filter(student_enrollment__class_arm=class_arm)
        summaries = list(scoped.select_related('student_enrollment__student', 'student_enrollment__class_obj', 'student_enrollment__class_arm'))
        if len(summaries) != len(requested_ids):
            raise ValidationError({'students': 'One or more student report records are outside the selected class, term, or your authorised class-teacher assignment.'})

        for summary in summaries:
            self.check_object_permissions(request, summary)
            if summary.status in (
                ResultWorkflowStatus.APPROVED,
                ResultWorkflowStatus.PUBLISHED,
                ResultWorkflowStatus.LOCKED,
            ):
                raise ValidationError({
                    'students': f'{summary.student_enrollment.student} has a locked result. Reopen the class result before completing this batch.'
                })

        previous_by_id = {}
        with transaction.atomic():
            locked_queryset = StudentTermSummary.objects.select_for_update().filter(
                pk__in=requested_ids,
                academic_term=academic_term,
                student_enrollment__academic_session=academic_term.session,
                student_enrollment__class_obj=class_obj,
            )
            if class_arm:
                locked_queryset = locked_queryset.filter(student_enrollment__class_arm=class_arm)
            locked_summaries = list(locked_queryset.select_related('student_enrollment__student'))
            if len(locked_summaries) != len(requested_ids):
                raise ValidationError({'students': 'The class roster changed while the batch was being prepared. Refresh the list and try again.'})
            now = timezone.now()
            for summary in locked_summaries:
                self.check_object_permissions(request, summary)
                if summary.status in (
                    ResultWorkflowStatus.APPROVED,
                    ResultWorkflowStatus.PUBLISHED,
                    ResultWorkflowStatus.LOCKED,
                ):
                    raise ValidationError({'students': 'One or more student results were locked while the batch was being prepared. Refresh and try again.'})
                row = student_payloads[str(summary.pk)]
                # Draft saves preserve values that were not supplied. New
                # records default to zero days absent, as requested.
                absent_days = row.get('attendance_days_absent', summary.attendance_days_absent)
                if absent_days is None:
                    absent_days = 0
                if absent_days > examination.total_school_days:
                    raise ValidationError({
                        'students': f'{summary.student_enrollment.student} has more absent days than the configured examination school days.'
                    })
                previous_by_id[str(summary.pk)] = {
                    'examination': str(summary.examination_id) if summary.examination_id else None,
                    'attendance_days_absent': summary.attendance_days_absent,
                    'affective_assessment': summary.affective_assessment or {},
                    'psychomotor_assessment': summary.psychomotor_assessment or {},
                    'teacher_remarks': summary.teacher_remarks or '',
                }
                summary.examination = examination
                summary.attendance_total_school_days = examination.total_school_days
                summary.attendance_days_absent = absent_days
                summary.attendance_days_present = examination.total_school_days - absent_days
                summary.affective_assessment = {
                    **(summary.affective_assessment or {}),
                    **row.get('affective_assessment', {}),
                }
                summary.psychomotor_assessment = {
                    **(summary.psychomotor_assessment or {}),
                    **row.get('psychomotor_assessment', {}),
                }
                if 'teacher_remarks' in row:
                    summary.teacher_remarks = row['teacher_remarks']
                summary.updated_at = now

            StudentTermSummary.objects.bulk_update(
                locked_summaries,
                [
                    'examination', 'attendance_total_school_days', 'attendance_days_absent',
                    'attendance_days_present', 'affective_assessment', 'psychomotor_assessment',
                    'teacher_remarks', 'updated_at',
                ],
                batch_size=200,
            )

            for summary in locked_summaries:
                row = student_payloads[str(summary.pk)]
                student = summary.student_enrollment.student
                student_name = f'{student.last_name}, {student.first_name} {student.middle_name or ""}'.strip()
                log_audit_event(
                    action=AuditAction.UPDATE,
                    category=AuditCategory.EXAMINATIONS,
                    description=(f'Saved draft report-card details for {student_name} in a class-teacher batch.' if save_mode == 'DRAFT' else f'Completed report-card details for {student_name} in a class-teacher batch.'),
                    actor=request.user,
                    affected_object=summary,
                    previous_values=previous_by_id[str(summary.pk)],
                    new_values={
                        'examination': str(examination.pk),
                        'attendance_days_absent': summary.attendance_days_absent,
                        'affective_assessment': summary.affective_assessment,
                        'psychomotor_assessment': summary.psychomotor_assessment,
                        'teacher_remarks': summary.teacher_remarks or '',
                        'save_mode': save_mode,
                    },
                    metadata={
                        'academic_term_id': str(academic_term.pk),
                        'academic_session_id': str(academic_term.session_id),
                        'class_id': str(class_obj.pk),
                        'class_arm_id': str(class_arm.pk) if class_arm else None,
                        'examination_id': str(examination.pk),
                        'batch_size': len(locked_summaries),
                    },
                )

        return Response({
            'success': True,
            'message': (f'Report-card draft saved for {len(locked_summaries)} student(s).' if save_mode == 'DRAFT' else f'Report-card details saved for {len(locked_summaries)} student(s).'),
            'data': {
                'updated_count': len(locked_summaries),
                'save_mode': save_mode,
                'examination_id': str(examination.pk),
                'total_school_days': examination.total_school_days,
            },
        }, status=status.HTTP_200_OK)

    @extend_schema(
        tags=['Examinations - Computation & Workflow'],
        summary='Compute class term results, grades, and rankings (Admin only)',
        description=(
            'Executes the backend result computation engine for a class and term: normalizes component scores, '
            'requires existing score records to be submitted, creates incomplete records for subjects with missing scores, '
            'applies grading scales, computes subject highest/lowest/average statistics, and calculates standard competition rankings.'
        ),
        request=ClassResultComputeSerializer,
        responses={
            200: ClassResultComputeResponseSerializer,
            400: OpenApiResponse(description='Component weights do not equal 100%, or results are already locked/published.'),
            403: OpenApiResponse(description='Only administrators can trigger class result computation.'),
        },
    )
    @action(detail=False, methods=['post'], permission_classes=[permissions.IsAuthenticated, IsAdminOrSuperAdmin])
    def compute(self, request):
        serializer = ClassResultComputeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        summaries = compute_class_term_results(
            academic_term_id=data['academic_term'],
            class_id=data['class_obj'],
            user=request.user,
            class_arm_id=data.get('class_arm'),
            allow_incomplete_assessments=data.get('allow_incomplete_assessments', False),
        )
        return Response({
            "success": True,
            "message": f"Successfully computed term results for {len(summaries)} student(s).",
            "data": {"computed_students_count": len(summaries)},
        }, status=status.HTTP_200_OK)

    @extend_schema(
        tags=['Examinations - Computation & Workflow'],
        summary='Transition class result workflow status (Admin only)',
        description=(
            'Transitions computed class results across UNDER_REVIEW -> APPROVED -> PUBLISHED -> LOCKED. '
            'Reopening APPROVED, PUBLISHED, or LOCKED results back to UNDER_REVIEW requires a mandatory audit reason.'
        ),
        request=ClassResultWorkflowSerializer,
        responses={
            200: ClassResultWorkflowResponseSerializer,
            400: OpenApiResponse(description='Invalid state transition or missing mandatory reason when reopening.'),
            403: OpenApiResponse(description='Only administrators can perform workflow transitions.'),
        },
    )
    @action(detail=False, methods=['post'], url_path='workflow-transition', permission_classes=[permissions.IsAuthenticated, IsAdminOrSuperAdmin])
    def workflow_transition(self, request):
        serializer = ClassResultWorkflowSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        count = transition_class_result_workflow(
            academic_term_id=data['academic_term'],
            class_id=data['class_obj'],
            target_status=data['target_status'],
            user=request.user,
            class_arm_id=data.get('class_arm'),
            reason=data.get('reason', ''),
            allow_incomplete_assessments=data.get('allow_incomplete_assessments', False),
        )
        return Response({
            "success": True,
            "message": f"Successfully transitioned {count} result summary record(s) to '{data['target_status']}'.",
            "data": {
                "updated_count": count,
                "new_status": data['target_status'],
            },
        }, status=status.HTTP_200_OK)

    @extend_schema(
        tags=['Examinations - Computation & Workflow'],
        summary='Reset unpublished class result computation (SUPER_ADMIN only)',
        description=(
            'Deletes computed subject-result rows and resets term-summary calculation fields to DRAFT for the entire class and term. '
            'All class arms are included. Raw student scores, confirmed subject registrations, remarks, attendance, ratings and examination links are preserved. '
            'The operation is rejected if any affected result is currently or was previously published/locked and requires a detailed audit reason.'
        ),
        request=ClassResultComputationResetSerializer,
        responses={
            200: OpenApiResponse(description='Unpublished computation reset successfully.'),
            400: OpenApiResponse(description='Published results exist or no computation is available to reset.'),
            403: OpenApiResponse(description='Only SUPER_ADMIN can reset result computation.'),
        },
    )
    @action(
        detail=False,
        methods=['post'],
        url_path='reset-computation',
        permission_classes=[permissions.IsAuthenticated, IsSuperAdminOnly],
    )
    def reset_computation(self, request):
        serializer = ClassResultComputationResetSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        reset_data = reset_class_term_result_computation(
            academic_term_id=data['academic_term'],
            class_id=data['class_obj'],
            user=request.user,
            reason=data['reason'],
        )
        return Response({
            'success': True,
            'message': (
                f"Reset computation successfully: {reset_data['deleted_subject_results']} subject result(s) deleted and "
                f"{reset_data['reset_term_summaries']} student summary record(s) returned to DRAFT. "
                'Original scores and report-card details were preserved.'
            ),
            'data': reset_data,
        }, status=status.HTTP_200_OK)

    @extend_schema(
        tags=['Examinations - Results & Report Cards'],
        summary='Download all report cards currently under review for a class',
        description=(
            'Creates one combined PDF containing every student term report card whose workflow status is UNDER_REVIEW '
            'for the selected academic term and class. If class_arm is omitted, all arms are included. Each student '
            'report card is rendered on its own A4 portrait page. This is an administrator-only export.'
        ),
        parameters=[
            OpenApiParameter(
                name='academic_term', type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY, required=True,
            ),
            OpenApiParameter(
                name='class_obj', type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY, required=True,
            ),
            OpenApiParameter(
                name='class_arm', type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY, required=False,
                description='Optional class arm. Omit to export all arms in the selected class.',
            ),
            OpenApiParameter(
                name='color_mode', type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY, required=False,
                enum=['colour', 'black_white'],
                description='PDF palette. Defaults to colour; use black_white for monochrome printing.',
            ),
        ],
        responses={
            200: OpenApiResponse(description='Combined PDF with one report card per page.'),
            400: OpenApiResponse(description='Invalid filters or no results currently under review.'),
            403: OpenApiResponse(description='Only administrators can download bulk report cards.'),
        },
    )
    @action(
        detail=False,
        methods=['get'],
        url_path='download-under-review',
        permission_classes=[permissions.IsAuthenticated, IsAdminOrSuperAdmin],
    )
    def download_under_review(self, request):
        color_mode = _report_card_color_mode(request)
        academic_term_id = _validated_uuid_query_param(request, 'academic_term')
        class_id = _validated_uuid_query_param(request, 'class_obj')
        class_arm_id = _validated_uuid_query_param(request, 'class_arm', required=False)

        academic_term = get_object_or_404(
            AcademicTerm.objects.select_related('session'), pk=academic_term_id
        )
        class_obj = get_object_or_404(Class, pk=class_id)
        class_arm = get_object_or_404(ClassArm, pk=class_arm_id) if class_arm_id else None

        if class_arm and class_arm.class_obj_id != class_obj.id:
            raise ValidationError({
                'class_arm': 'The selected class arm does not belong to the selected class.'
            })

        summaries_qs = StudentTermSummary.objects.filter(
            academic_term=academic_term,
            student_enrollment__academic_session_id=academic_term.session_id,
            student_enrollment__class_obj=class_obj,
            status=ResultWorkflowStatus.UNDER_REVIEW,
        ).select_related(
            'student_enrollment__student__user',
            'student_enrollment__academic_session',
            'student_enrollment__class_obj',
            'student_enrollment__class_arm',
            'academic_term',
            'examination',
        ).prefetch_related(
            Prefetch(
                'student_enrollment__subject_results',
                queryset=StudentResult.objects.filter(
                    academic_term=academic_term
                ).select_related('subject').order_by('subject__name'),
                to_attr='_bulk_report_subject_results',
            ),
            Prefetch(
                'student_enrollment__assessment_scores',
                queryset=StudentScore.objects.filter(
                    academic_term=academic_term
                ).select_related('assessment_component').order_by(
                    'assessment_component__display_order'
                ),
                to_attr='_bulk_report_scores',
            ),
        ).order_by(
            'student_enrollment__student__last_name',
            'student_enrollment__student__first_name',
            'student_enrollment__student__user__login_id',
        )

        if class_arm:
            summaries_qs = summaries_qs.filter(
                student_enrollment__class_arm=class_arm
            )

        summaries = list(summaries_qs)
        if not summaries:
            raise ValidationError({
                'detail': 'There are no student results currently under review for the selected class, term and arm.'
            })

        report_payloads = build_bulk_report_card_payloads(summaries)
        try:
            response = generate_bulk_report_cards_pdf_response(report_payloads, color_mode=color_mode)
        except RuntimeError as exc:
            raise ValidationError({'detail': str(exc)}) from exc

        arm_label = class_arm.name if class_arm else 'all-arms'
        filename = '_'.join(filter(None, (
            'miic',
            slugify(class_obj.name),
            slugify(arm_label),
            slugify(academic_term.session.name),
            slugify(academic_term.get_name_display()),
            'under-review-report-cards',
        ))) + '.pdf'
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        response['X-Report-Card-Count'] = str(len(summaries))
        return response

    @extend_schema(
        tags=['Examinations - Results & Report Cards'],
        summary='Retrieve or download student term report card (JSON or PDF)',
        description=(
            'Returns the complete student report card payload (including admission number via User.login_id, '
            'subject breakdowns, grades, and positions). Pass `?export=pdf` to download a printable PDF report card.'
        ),
        parameters=[
            OpenApiParameter(
                name='export',
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=['pdf'],
                description='Set to `pdf` to download the report card as a printable PDF document.',
            ),
            OpenApiParameter(
                name='color_mode',
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=['colour', 'black_white'],
                description='PDF palette. Defaults to colour; use black_white for monochrome printing.',
            ),
        ],
        responses={
            200: ReportCardResponseSerializer,
            403: OpenApiResponse(description='Permission denied (unpublished result or unlinked student/guardian).'),
            404: OpenApiResponse(description='Term summary not found.'),
        },
    )
    @action(detail=True, methods=['get'], url_path='report-card')
    def report_card(self, request, pk=None):
        summary = self.get_object()
        payload = build_report_card_payload(summary)

        # Every published report version receives one stable public serial and
        # opaque token. The token URL points to the frontend's public page,
        # which is deliberately outside the mandatory-install route gate.
        verification, verification_qr_bytes = build_report_card_verification(summary, payload)
        if verification:
            payload["verification"] = verification
            if verification_qr_bytes:
                payload.setdefault("_media_files", {})["verification_qr"] = verification_qr_bytes

        # Convert stored media URLs to absolute URLs for HTML preview and
        # browser rendering outside the API host.
        for section, field in (
            ('school_info', 'logo_url'),
            ('school_info', 'principal_signature_url'),
            ('school_info', 'chairman_signature_url'),
            ('student_info', 'passport_photo_url'),
        ):
            value = payload.get(section, {}).get(field)
            if value and not value.startswith(('http://', 'https://')):
                payload[section][field] = request.build_absolute_uri(value)

        export_format = request.query_params.get('export')
        if export_format in {'pdf', 'html'}:
            color_mode = _report_card_color_mode(request)
        else:
            color_mode = 'colour'
        if export_format == 'pdf':
            return generate_report_card_pdf_response(payload, color_mode=color_mode)
        if export_format == 'html':
            html = render_to_string(
                'examinations/report_card.html',
                {'report': payload, 'color_mode': color_mode},
                request=request,
            )
            return HttpResponse(html, content_type='text/html; charset=utf-8')

        # Keep private binary media available to PDF/HTML rendering above,
        # but never expose it in JSON. The sanitizer also catches unexpected
        # nested bytes, preventing DRF's encoder from trying UTF-8 decoding.
        payload = _public_report_card_json_value(payload)
        return Response({
            "success": True,
            "data": payload,
        }, status=status.HTTP_200_OK)



@extend_schema_view(
    list=extend_schema(
        tags=['Examinations - Computation & Workflow'],
        summary='List result workflow audit logs (Admin only)',
        description='Immutable audit history of all score submissions, result computations, approvals, publications, and reopenings.',
    ),
    retrieve=extend_schema(
        tags=['Examinations - Computation & Workflow'],
        summary='Get result workflow audit log details (Admin only)',
    ),
)
class ResultWorkflowAuditViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = ResultWorkflowAudit.objects.select_related(
        'academic_session', 'academic_term', 'class_obj', 'class_arm', 'subject', 'performed_by'
    ).all()
    serializer_class = ResultWorkflowAuditSerializer
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]
    filter_backends = [DjangoFilterBackend, OrderingFilter]
    filterset_fields = ['academic_session', 'academic_term', 'class_obj', 'class_arm', 'subject', 'new_status']
    ordering_fields = ['created_at']
    pagination_class = ResultWorkflowAuditPagination

class ResultPublicationHoldViewSet(viewsets.ModelViewSet):
    """Admin-managed, student-term-specific result access holds."""
    serializer_class = ResultPublicationHoldSerializer
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]
    http_method_names = ['get', 'post', 'head', 'options']
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = ['academic_term', 'status', 'reason_code']
    search_fields = ['student__first_name', 'student__last_name', 'student__user__login_id']
    ordering_fields = ['created_at', 'released_at']

    def get_queryset(self):
        queryset = ResultPublicationHold.objects.select_related(
            'student__user', 'academic_term__session', 'placed_by', 'released_by'
        ).prefetch_related(
            Prefetch(
                'student__enrollments',
                queryset=StudentEnrollment.objects.select_related('class_obj', 'class_arm'),
                to_attr='hold_enrollments',
            )
        ).all()
        class_id = self.request.query_params.get('class_obj')
        class_arm_id = self.request.query_params.get('class_arm')
        if class_id:
            queryset = queryset.filter(
                student__enrollments__academic_session_id=F('academic_term__session_id'),
                student__enrollments__class_obj_id=class_id,
            )
        if class_arm_id:
            queryset = queryset.filter(
                student__enrollments__academic_session_id=F('academic_term__session_id'),
                student__enrollments__class_arm_id=class_arm_id,
            )
        return queryset.distinct()

    @action(detail=False, methods=['get'], url_path='active-student-ids')
    def active_student_ids(self, request):
        term_id = request.query_params.get('academic_term')
        if not term_id:
            raise ValidationError({'academic_term': 'Select an academic term.'})
        get_object_or_404(AcademicTerm, pk=term_id)
        student_ids = list(ResultPublicationHold.objects.filter(
            academic_term_id=term_id, status=ResultPublicationHold.Status.ACTIVE,
        ).values_list('student_id', flat=True))
        return Response({'student_ids': [str(student_id) for student_id in student_ids]})

    @action(
        detail=False, methods=['get'], url_path='my-status',
        permission_classes=[permissions.IsAuthenticated],
    )
    def my_status(self, request):
        """Expose only active hold reasons for the authenticated student or linked parent."""
        user = request.user
        holds = ResultPublicationHold.objects.filter(
            status=ResultPublicationHold.Status.ACTIVE,
        ).select_related('student__user', 'academic_term__session')

        if has_role(user, 'STUDENT') and hasattr(user, 'student_profile'):
            holds = holds.filter(student_id=user.student_profile.pk)
        elif has_role(user, 'PARENT'):
            holds = holds.filter(student__guardians__guardian=user)
            student_id = request.query_params.get('student_id')
            if student_id:
                holds = holds.filter(student_id=student_id)
        else:
            return Response({'results': []})

        session_name = (request.query_params.get('academic_session_name') or '').strip()
        if session_name:
            holds = holds.filter(academic_term__session__name__iexact=session_name)
        term_id = _validated_uuid_query_param(request, 'academic_term', required=False)
        if term_id:
            holds = holds.filter(academic_term_id=term_id)

        results = [{
            'id': str(hold.pk),
            'student_id': str(hold.student_id),
            'student_name': f'{hold.student.first_name} {hold.student.last_name}'.strip(),
            'admission_number': hold.student.user.login_id,
            'academic_term': str(hold.academic_term_id),
            'term_name': hold.academic_term.get_name_display(),
            'session_name': hold.academic_term.session.name,
            'reason_code': hold.reason_code,
            'reason_code_display': hold.get_reason_code_display(),
            'reason': hold.reason,
            'created_at': hold.created_at.isoformat() if hold.created_at else None,
        } for hold in holds.order_by('-created_at')]
        return Response({'results': results})

    @transaction.atomic
    def perform_create(self, serializer):
        from apps.students.models import StudentEnrollment, StudentGuardian, Student
        from apps.communications.models import NotificationCategory
        from apps.communications.services import notify_users
        student = Student.objects.select_for_update().get(pk=serializer.validated_data['student'].pk)
        term = serializer.validated_data['academic_term']
        if student.status != Student.StatusChoices.ACTIVE or not student.user.is_active or not StudentEnrollment.objects.filter(
            student=student, academic_session=term.session,
            status__in=[StudentEnrollment.EnrollmentStatus.ENROLLED, StudentEnrollment.EnrollmentStatus.REPEATING],
        ).exists():
            raise ValidationError({'student': 'The student must have an active profile and an enrolled or repeating record in the academic session for this term.'})
        if ResultPublicationHold.objects.filter(student=student, academic_term=term, status=ResultPublicationHold.Status.ACTIVE).exists():
            raise ValidationError({'detail': 'An active publication hold already exists for this student and term.'})
        hold = serializer.save(placed_by=self.request.user)
        guardian_ids = list(StudentGuardian.objects.filter(
            student=student, receives_notifications=True, guardian__is_active=True
        ).values_list('guardian_id', flat=True))
        neutral_message = f'Access to the academic report for {term.get_name_display()} ({term.session.name}) is currently unavailable. Please contact the school office.'
        already_published = StudentTermSummary.objects.filter(
            student_enrollment__student=student, academic_term=term,
            status__in=[ResultWorkflowStatus.PUBLISHED, ResultWorkflowStatus.LOCKED],
        ).exists()
        if already_published:
            already_published = StudentTermSummary.objects.filter(
                student_enrollment__student=student, academic_term=term,
                status__in=[ResultWorkflowStatus.PUBLISHED, ResultWorkflowStatus.LOCKED],
            ).exists()
            if already_published:
                notify_users(
                    [student.user_id], event_type='RESULT_ACCESS_WITHHELD', category=NotificationCategory.RESULTS,
                    title='Result access temporarily restricted', message=neutral_message,
                    target_url='/student/results', idempotency_prefix=f'RESULT_HOLD:{hold.pk}:STUDENT',
                )
                notify_users(
                    guardian_ids, event_type='RESULT_ACCESS_WITHHELD', category=NotificationCategory.RESULTS,
                    title="A linked student's result is temporarily unavailable", message=neutral_message,
                    target_url='/parent/results', idempotency_prefix=f'RESULT_HOLD:{hold.pk}:PARENT',
                )
        log_audit_event(
            action=AuditAction.OTHER, category=AuditCategory.EXAMINATIONS,
            description=f'Result publication access hold placed for {student} — {term}.',
            actor=self.request.user, metadata={'hold_id': str(hold.pk), 'student_id': str(student.pk), 'academic_term_id': str(term.pk), 'reason_code': hold.reason_code},
        )

    @action(detail=False, methods=['post'], url_path='bulk-create')
    @transaction.atomic
    def bulk_create(self, request):
        from apps.students.models import Student, StudentEnrollment, StudentGuardian
        from apps.communications.models import NotificationCategory
        from apps.communications.services import notify_users
        serializer = BulkResultPublicationHoldSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        students = list(Student.objects.select_for_update().select_related('user').filter(pk__in=data['student_ids']).order_by('pk'))
        if len(students) != len(data['student_ids']):
            raise ValidationError({'student_ids': 'One or more selected students could not be found.'})
        term = get_object_or_404(AcademicTerm.objects.select_related('session'), pk=data['academic_term'])
        enrolled_ids = set(StudentEnrollment.objects.filter(
            student_id__in=data['student_ids'],
            academic_session=term.session,
            status__in=[StudentEnrollment.EnrollmentStatus.ENROLLED, StudentEnrollment.EnrollmentStatus.REPEATING],
            student__status=Student.StatusChoices.ACTIVE,
            student__user__is_active=True,
        ).values_list('student_id', flat=True))
        missing_enrollment = set(data['student_ids']) - enrolled_ids
        if missing_enrollment:
            raise ValidationError({'student_ids': f'{len(missing_enrollment)} selected student(s) do not have an active enrolled or repeating record in {term.session.name}.'})
        existing_ids = set(ResultPublicationHold.objects.filter(
            student_id__in=data['student_ids'], academic_term=term,
            status=ResultPublicationHold.Status.ACTIVE,
        ).values_list('student_id', flat=True))
        if existing_ids:
            raise ValidationError({'student_ids': f'{len(existing_ids)} selected student(s) already have an active hold for this term. Remove them from the selection or release their existing hold first.'})

        created_rows = []
        for student in students:
            hold = ResultPublicationHold.objects.create(
                student=student, academic_term=term,
                reason_code=data['reason_code'], reason=data['reason'],
                administrative_notes=data.get('administrative_notes', ''),
                placed_by=request.user,
            )
            created_rows.append(hold)
            guardian_ids = list(StudentGuardian.objects.filter(
                student=student, receives_notifications=True, guardian__is_active=True,
            ).values_list('guardian_id', flat=True))
            neutral_message = f'Access to the academic report for {term.get_name_display()} ({term.session.name}) is currently unavailable. Please contact the school office.'
            notify_users(
                [student.user_id], event_type='RESULT_ACCESS_WITHHELD', category=NotificationCategory.RESULTS,
                title='Result access temporarily restricted', message=neutral_message,
                target_url='/student/results', idempotency_prefix=f'RESULT_HOLD:{hold.pk}:STUDENT',
            )
            notify_users(
                guardian_ids, event_type='RESULT_ACCESS_WITHHELD', category=NotificationCategory.RESULTS,
                title="A linked student's result is temporarily unavailable", message=neutral_message,
                target_url='/parent/results', idempotency_prefix=f'RESULT_HOLD:{hold.pk}:PARENT',
            )
        log_audit_event(
            action=AuditAction.OTHER, category=AuditCategory.EXAMINATIONS,
            description=f'Result publication access holds placed for {len(created_rows)} student(s) — {term}.',
            actor=request.user,
            metadata={'hold_ids': [str(item.pk) for item in created_rows], 'student_ids': [str(item.student_id) for item in created_rows], 'academic_term_id': str(term.pk), 'reason_code': data['reason_code']},
        )
        return Response({
            'created_count': len(created_rows),
            'results': self.get_serializer(created_rows, many=True).data,
        }, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], url_path='release')
    def release(self, request, pk=None):
        from apps.students.models import StudentGuardian
        from apps.communications.models import NotificationCategory
        from apps.communications.services import notify_users
        from django.db import transaction
        from django.utils import timezone
        with transaction.atomic():
            hold = ResultPublicationHold.objects.select_for_update().select_related(
                'student__user', 'academic_term__session'
            ).get(pk=pk)
            if hold.status != ResultPublicationHold.Status.ACTIVE:
                raise ValidationError({'detail': 'This publication hold has already been released.'})
            hold.status = ResultPublicationHold.Status.RELEASED
            hold.released_by = request.user
            hold.released_at = timezone.now()
            hold.save(update_fields=['status', 'released_by', 'released_at', 'updated_at'])
        guardian_ids = list(StudentGuardian.objects.filter(
            student=hold.student, receives_notifications=True, guardian__is_active=True
        ).values_list('guardian_id', flat=True))
        restored_message = f'Access to the academic report for {hold.academic_term.get_name_display()} ({hold.academic_term.session.name}) has been restored.'
        already_published = StudentTermSummary.objects.filter(
            student_enrollment__student=hold.student, academic_term=hold.academic_term,
            status__in=[ResultWorkflowStatus.PUBLISHED, ResultWorkflowStatus.LOCKED],
        ).exists()
        if already_published:
            notify_users(
                [hold.student.user_id], event_type='RESULT_ACCESS_RESTORED', category=NotificationCategory.RESULTS,
                title='Result access restored', message=restored_message,
                target_url='/student/results', idempotency_prefix=f'RESULT_HOLD_RELEASE:{hold.pk}:STUDENT',
            )
            notify_users(
                guardian_ids, event_type='RESULT_ACCESS_RESTORED', category=NotificationCategory.RESULTS,
                title="A linked student's result is available again", message=restored_message,
                target_url='/parent/results', idempotency_prefix=f'RESULT_HOLD_RELEASE:{hold.pk}:PARENT',
            )
        log_audit_event(
            action=AuditAction.UPDATE, category=AuditCategory.EXAMINATIONS,
            description=f'Result publication access hold released for {hold.student} — {hold.academic_term}.',
            actor=request.user, metadata={'hold_id': str(hold.pk), 'student_id': str(hold.student_id), 'academic_term_id': str(hold.academic_term_id)},
        )
        return Response(self.get_serializer(hold).data, status=status.HTTP_200_OK)


class ResultProcessingJobStartView(APIView):
    """Create a durable result workflow job; processing happens in three-student requests."""
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]

    def get(self, request):
        from .models import ResultProcessingJob
        jobs = ResultProcessingJob.objects.select_related('academic_term', 'class_obj', 'class_arm').order_by('-created_at')[:20]
        return Response({'success': True, 'results': [result_processing_job_data(job) for job in jobs]})

    def post(self, request):
        from .models import ResultProcessingJob
        operation = str(request.data.get('operation') or '').upper()
        allowed = {choice for choice, _label in ResultProcessingJob.Operation.choices}
        if operation not in allowed:
            return Response({'success': False, 'message': 'Select a valid result operation.'}, status=400)
        if operation == 'WITHDRAW' and not is_super_admin_account(request.user):
            return Response({'success': False, 'message': 'Only SUPER_ADMIN can withdraw published results.'}, status=403)
        term = get_object_or_404(AcademicTerm.objects.select_related('session'), pk=request.data.get('academic_term'))
        class_obj = get_object_or_404(Class, pk=request.data.get('class_obj'))
        arm_id = request.data.get('class_arm') or None
        if arm_id and not ClassArm.objects.filter(pk=arm_id, class_obj=class_obj).exists():
            return Response({'success': False, 'message': 'The selected arm does not belong to this class.'}, status=400)
        active = [StudentEnrollment.EnrollmentStatus.ENROLLED, StudentEnrollment.EnrollmentStatus.REPEATING]
        enrollments = StudentEnrollment.objects.filter(academic_session=term.session, class_obj=class_obj, status__in=active).order_by('pk')
        if arm_id:
            enrollments = enrollments.filter(class_arm_id=arm_id)
        enrollment_ids = [str(value) for value in enrollments.values_list('pk', flat=True)]
        if not enrollment_ids:
            return Response({'success': False, 'message': 'No active student enrollments were found.'}, status=400)
        # Do not create duplicate active jobs for the same class/term/operation.
        existing = ResultProcessingJob.objects.filter(
            academic_term=term, class_obj=class_obj, class_arm_id=arm_id,
            operation=operation, status__in=[ResultProcessingJob.Status.QUEUED, ResultProcessingJob.Status.PROCESSING],
        ).order_by('-created_at').first()
        if existing:
            if existing.created_by_id and existing.created_by_id != request.user.id and not is_super_admin_account(request.user):
                return Response({'success': False, 'message': 'A resumable job already exists for this result scope and can only be resumed by its creator or a SUPER_ADMIN.'}, status=403)
            return Response({'success': True, 'message': 'An existing resumable job was found.', 'data': result_processing_job_data(existing)}, status=200)

        target_map = {
            'APPROVE': ResultWorkflowStatus.APPROVED, 'PUBLISH': ResultWorkflowStatus.PUBLISHED,
            'LOCK': ResultWorkflowStatus.LOCKED, 'REOPEN': ResultWorkflowStatus.UNDER_REVIEW,
            'WITHDRAW': ResultWorkflowStatus.UNDER_REVIEW,
        }
        target = target_map.get(operation, '')
        previous_status = ''
        reason = str(request.data.get('reason') or '').strip()
        if operation in {'REOPEN', 'WITHDRAW'} and len(reason) < 10:
            return Response({'success': False, 'message': 'Provide a detailed audit reason of at least 10 characters.'}, status=400)
        if operation != 'COMPUTE':
            summary_qs = StudentTermSummary.objects.filter(academic_term=term, student_enrollment_id__in=enrollment_ids)
            if summary_qs.count() != len(enrollment_ids):
                return Response({'success': False, 'message': 'Compute results for every active student before starting this workflow operation.'}, status=400)
            statuses = set(summary_qs.values_list('status', flat=True).distinct())
            if len(statuses) != 1:
                return Response({'success': False, 'message': 'The selected class contains mixed workflow statuses. Reconcile the results before starting a batch.'}, status=400)
            previous_status = next(iter(statuses))
            allowed_transitions = {
                ResultWorkflowStatus.UNDER_REVIEW: {ResultWorkflowStatus.APPROVED},
                ResultWorkflowStatus.APPROVED: {ResultWorkflowStatus.PUBLISHED, ResultWorkflowStatus.UNDER_REVIEW},
                ResultWorkflowStatus.PUBLISHED: {ResultWorkflowStatus.LOCKED, ResultWorkflowStatus.UNDER_REVIEW},
                ResultWorkflowStatus.LOCKED: {ResultWorkflowStatus.UNDER_REVIEW},
            }
            if operation == 'WITHDRAW' and previous_status not in {ResultWorkflowStatus.PUBLISHED, ResultWorkflowStatus.LOCKED}:
                return Response({'success': False, 'message': 'Only published or locked results can be withdrawn for revision.'}, status=400)
            if target not in allowed_transitions.get(previous_status, set()):
                return Response({'success': False, 'message': f'Cannot transition results from {previous_status} to {target}.'}, status=400)
        with transaction.atomic():
            job = ResultProcessingJob.objects.create(
                academic_term=term, class_obj=class_obj, class_arm_id=arm_id,
                operation=operation, target_status=target, previous_status=previous_status, reason=reason,
                enrollment_ids=enrollment_ids, total_students=len(enrollment_ids), chunk_size=3,
                status=ResultProcessingJob.Status.QUEUED, created_by=request.user,
            )
            if operation == 'WITHDRAW':
                # Create one immediate visibility barrier per arm so a later arm-only
                # republication cannot accidentally expose other withdrawn arms.
                arm_ids = list(enrollments.order_by().values_list('class_arm_id', flat=True).distinct())
                for scope_arm_id in arm_ids:
                    ResultPublicationWithdrawal.objects.create(
                        academic_term=term, class_obj=class_obj, class_arm_id=scope_arm_id,
                        reason=reason, withdrawn_by=request.user, is_active=True,
                    )
                log_audit_event(
                    action=AuditAction.UPDATE, category=AuditCategory.EXAMINATIONS,
                    description=f'Immediately withdrew published results from student and parent access for {class_obj.name} — {term}.',
                    actor=request.user, metadata={'job_id': str(job.pk), 'term_id': str(term.pk), 'class_id': str(class_obj.pk), 'class_arm_id': str(arm_id) if arm_id else None, 'reason': reason, 'stage': 'withdrawal_barrier_created'},
                )
        return Response({'success': True, 'message': f'{operation.title()} job created.', 'data': result_processing_job_data(job)}, status=201)


class ResultProcessingJobStatusView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]
    def get(self, request, job_id):
        from .models import ResultProcessingJob
        job = get_object_or_404(ResultProcessingJob.objects.select_related('academic_term', 'class_obj', 'class_arm'), pk=job_id)
        return Response({'success': True, 'data': result_processing_job_data(job)})


class ResultProcessingJobNextBatchView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]
    def post(self, request, job_id):
        from .models import ResultProcessingJob
        from django.utils import timezone
        try:
            with transaction.atomic():
                job = ResultProcessingJob.objects.select_for_update(of=('self',)).select_related('academic_term', 'class_obj', 'class_arm').get(pk=job_id)
                if job.created_by_id and job.created_by_id != request.user.id and not is_super_admin_account(request.user):
                    return Response({'success': False, 'message': 'Only the job creator or a SUPER_ADMIN may resume this result job.'}, status=403)
                if job.status == ResultProcessingJob.Status.COMPLETED:
                    return Response({'success': True, 'message': 'This job is already complete.', 'data': result_processing_job_data(job)})
                if job.status == ResultProcessingJob.Status.CANCELLED:
                    return Response({'success': False, 'message': 'This result job was cancelled and cannot be resumed. Start a new computation.', 'data': result_processing_job_data(job)}, status=409)
                active_statuses = [StudentEnrollment.EnrollmentStatus.ENROLLED, StudentEnrollment.EnrollmentStatus.REPEATING]
                current_roster_qs = StudentEnrollment.objects.filter(
                    academic_session=job.academic_term.session, class_obj=job.class_obj, status__in=active_statuses,
                )
                if job.class_arm_id:
                    current_roster_qs = current_roster_qs.filter(class_arm_id=job.class_arm_id)
                current_roster_ids = [str(value) for value in current_roster_qs.order_by('pk').values_list('pk', flat=True)]
                if current_roster_ids != job.enrollment_ids:
                    raise ValidationError('The active class roster changed after this job was created. Stop and start a new result workflow job to avoid publishing an incomplete roster.')
                super_override = is_super_admin_account(request.user)
                job.status = ResultProcessingJob.Status.PROCESSING
                job.started_at = job.started_at or timezone.now()
                job.failure_message = ''
                job.save(update_fields=['status', 'started_at', 'failure_message', 'updated_at'])

                if job.operation == ResultProcessingJob.Operation.COMPUTE and job.processed_students >= job.total_students:
                    offset = job.finalized_students
                    chunk_ids = job.enrollment_ids[offset:offset + 3]
                    if chunk_ids:
                        finalize_batched_class_term_results(
                            job.academic_term_id, job.class_obj_id, request.user, job.class_arm_id,
                            enrollment_ids=chunk_ids,
                        )
                        job.finalized_students = min(offset + len(chunk_ids), job.total_students)
                else:
                    offset = job.processed_students
                    chunk_ids = job.enrollment_ids[offset:offset + 3]
                    if chunk_ids and job.operation == ResultProcessingJob.Operation.COMPUTE:
                        compute_class_term_results(
                            academic_term_id=job.academic_term_id, class_id=job.class_obj_id,
                            user=request.user, class_arm_id=job.class_arm_id,
                            allow_incomplete_assessments=super_override,
                            enrollment_ids=chunk_ids, write_audit=False,
                        )
                        job.processed_students = min(offset + len(chunk_ids), job.total_students)
                    elif chunk_ids:
                        transition_class_result_workflow(
                            academic_term_id=job.academic_term_id, class_id=job.class_obj_id,
                            target_status=job.target_status, user=request.user,
                            class_arm_id=job.class_arm_id, reason=job.reason,
                            allow_incomplete_assessments=super_override,
                            enrollment_ids=chunk_ids, write_audit=False,
                            notification_key=f'RESULT_PUBLISHED_JOB:{job.pk}' if job.operation == 'PUBLISH' else None,
                        )
                        job.processed_students = min(offset + len(chunk_ids), job.total_students)

                job_is_complete = (
                    job.processed_students >= job.total_students
                    and (job.operation != ResultProcessingJob.Operation.COMPUTE or job.finalized_students >= job.total_students)
                )
                if job_is_complete:
                    if job.operation == ResultProcessingJob.Operation.PUBLISH:
                        withdrawals = ResultPublicationWithdrawal.objects.select_for_update().filter(
                            academic_term=job.academic_term, class_obj=job.class_obj, is_active=True,
                        )
                        if job.class_arm_id:
                            withdrawals = withdrawals.filter(class_arm_id=job.class_arm_id)
                        had_withdrawal_barrier = withdrawals.exists()
                        withdrawals.update(is_active=False, released_by=request.user, released_at=timezone.now(), updated_at=timezone.now())
                        if had_withdrawal_barrier:
                            republished_enrollments = list(StudentEnrollment.objects.filter(
                                pk__in=job.enrollment_ids,
                            ).select_related('student__user', 'class_arm'))
                            notify_class_result_publication(
                                academic_term=job.academic_term, academic_session=job.academic_term.session,
                                class_obj=job.class_obj, class_arm_id=job.class_arm_id,
                                active_enrollments=republished_enrollments,
                                notification_key=f'RESULT_REPUBLISHED_AFTER_WITHDRAWAL:{job.pk}',
                                now=timezone.now(),
                            )
                    if job.operation == ResultProcessingJob.Operation.COMPUTE:
                        ResultWorkflowAudit.objects.create(
                            academic_session=job.academic_term.session, academic_term=job.academic_term,
                            class_obj=job.class_obj, class_arm=job.class_arm,
                            previous_status=ResultWorkflowStatus.SCORES_SUBMITTED,
                            new_status=ResultWorkflowStatus.UNDER_REVIEW, performed_by=request.user,
                            reason=f'Batched computation and class-wide ranking finalization completed for {job.total_students} students in batches of 3.' + (' SUPER_ADMIN incomplete-assessment override used.' if super_override else ''),
                        )
                        log_audit_event(
                            action=AuditAction.CREATE, category=AuditCategory.EXAMINATIONS,
                            description=f'Completed batched result computation for {job.total_students} students in {job.class_obj.name}.',
                            actor=request.user, metadata={'job_id': str(job.pk), 'term_id': str(job.academic_term_id), 'class_id': str(job.class_obj_id), 'batch_size': 3, 'super_admin_override': super_override},
                        )
                    else:
                        ResultWorkflowAudit.objects.create(
                            academic_session=job.academic_term.session, academic_term=job.academic_term,
                            class_obj=job.class_obj, class_arm=job.class_arm,
                            previous_status=job.previous_status, new_status=job.target_status,
                            performed_by=request.user,
                            reason=job.reason or f'Batched {job.operation.lower()} completed for {job.total_students} students.',
                        )
                        log_audit_event(
                            action=AuditAction.PUBLISH if job.operation == 'PUBLISH' else AuditAction.APPROVE if job.operation == 'APPROVE' else AuditAction.UPDATE,
                            category=AuditCategory.EXAMINATIONS,
                            description=f'Completed batched {job.operation.lower()} workflow for {job.total_students} students in {job.class_obj.name}.',
                            actor=request.user, metadata={'job_id': str(job.pk), 'term_id': str(job.academic_term_id), 'class_id': str(job.class_obj_id), 'operation': job.operation, 'batch_size': 3},
                        )
                    job.status = ResultProcessingJob.Status.COMPLETED
                    job.completed_at = timezone.now()
                job.save(update_fields=['processed_students', 'finalized_students', 'status', 'completed_at', 'updated_at'])
                return Response({'success': True, 'message': 'Batch committed.', 'data': result_processing_job_data(job)})
        except ResultProcessingJob.DoesNotExist:
            return Response({'success': False, 'message': 'Result processing job not found.'}, status=404)
        except Exception as exc:
            message = str(exc) or 'This batch failed. Committed progress is saved and can be resumed.'
            ResultProcessingJob.objects.filter(pk=job_id).exclude(status__in=[ResultProcessingJob.Status.COMPLETED, ResultProcessingJob.Status.CANCELLED]).update(
                status=ResultProcessingJob.Status.FAILED, failure_message=message[:4000], updated_at=timezone.now(),
            )
            latest = ResultProcessingJob.objects.filter(pk=job_id).first()
            return Response({'success': False, 'message': message, 'data': result_processing_job_data(latest) if latest else None}, status=400)


class ResultProcessingJobCancelView(APIView):
    """Cancel a queued, failed or processing job after any in-flight batch releases its row lock."""
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]

    def post(self, request, job_id):
        from .models import ResultProcessingJob
        from django.utils import timezone
        try:
            with transaction.atomic():
                job = ResultProcessingJob.objects.select_for_update().get(pk=job_id)
                if job.created_by_id and job.created_by_id != request.user.id and not is_super_admin_account(request.user):
                    return Response({'success': False, 'message': 'Only the job creator or a SUPER_ADMIN may cancel this result job.'}, status=403)
                if job.status == ResultProcessingJob.Status.COMPLETED:
                    return Response({'success': False, 'message': 'A completed job cannot be cancelled.'}, status=409)
                if job.status != ResultProcessingJob.Status.CANCELLED:
                    job.status = ResultProcessingJob.Status.CANCELLED
                    job.failure_message = 'Cancelled manually by an administrator.'
                    job.completed_at = timezone.now()
                    job.save(update_fields=['status', 'failure_message', 'completed_at', 'updated_at'])
                    log_audit_event(
                        action=AuditAction.UPDATE, category=AuditCategory.EXAMINATIONS,
                        description=f'Cancelled result processing job {job.pk} for {job.class_obj.name}.',
                        actor=request.user,
                        metadata={'job_id': str(job.pk), 'term_id': str(job.academic_term_id),
                                  'class_id': str(job.class_obj_id), 'class_arm_id': str(job.class_arm_id) if job.class_arm_id else None,
                                  'operation': job.operation, 'processed_students': job.processed_students,
                                  'finalized_students': job.finalized_students},
                    )
                return Response({'success': True, 'message': 'Result processing job cancelled. A new job can now be started.', 'data': result_processing_job_data(job)})
        except ResultProcessingJob.DoesNotExist:
            return Response({'success': False, 'message': 'Result processing job not found.'}, status=404)


def result_processing_job_data(job):
    total, processed, finalized = job.total_students or 0, job.processed_students or 0, job.finalized_students or 0
    is_compute = job.operation == 'COMPUTE'
    completed_units = processed + finalized if is_compute else processed
    total_units = total * 2 if is_compute else total
    stage = 'COMPUTING' if is_compute and processed < total else 'FINALIZING_RANKINGS' if is_compute and finalized < total else 'COMPLETED' if job.status == 'COMPLETED' else 'WORKFLOW'
    return {'job_id': str(job.pk), 'operation': job.operation, 'status': job.status, 'stage': stage,
            'academic_term_id': str(job.academic_term_id), 'class_id': str(job.class_obj_id),
            'class_arm_id': str(job.class_arm_id) if job.class_arm_id else None,
            'total_students': total, 'processed_students': processed, 'finalized_students': finalized,
            'remaining_students': max(total - (finalized if is_compute and processed >= total else processed), 0),
            'progress_percent': round(completed_units / total_units * 100, 1) if total_units else 100,
            'chunk_size': 3, 'failure_message': job.failure_message or '',
            'created_at': job.created_at.isoformat() if job.created_at else None,
            'completed_at': job.completed_at.isoformat() if job.completed_at else None}
