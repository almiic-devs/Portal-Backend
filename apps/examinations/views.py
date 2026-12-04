# apps/examinations/views.py
from rest_framework import viewsets, permissions, status
from rest_framework.exceptions import ValidationError
from rest_framework.decorators import action
from rest_framework.response import Response
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.filters import SearchFilter, OrderingFilter
from django.db.models import Q, Prefetch
from django.http import HttpResponse
from django.template.loader import render_to_string
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import (
    extend_schema,
    extend_schema_view,
    OpenApiParameter,
    OpenApiResponse,
)
from drf_spectacular.types import OpenApiTypes

from apps.accounts.permissions import IsAdminOrSuperAdmin
from apps.accounts.role_utils import has_role, has_any_role
from apps.academics.models import AcademicTerm, Class, ClassArm, Subject
from apps.students.models import StudentGuardian, StudentEnrollment
from apps.staff.models import TeacherAssignment
from .models import (
    Examination,
    AssessmentComponent,
    GradingScale,
    StudentScore,
    StudentResult,
    StudentTermSummary,
    ResultWorkflowAudit,
    ResultWorkflowStatus,
)
from .serializers import (
    ExaminationSerializer,
    AssessmentComponentSerializer,
    GradingScaleSerializer,
    StudentScoreSerializer,
    BulkScoreEntrySerializer,
    SubjectScoreSubmitSerializer,
    ClassResultComputeSerializer,
    ClassResultWorkflowSerializer,
    StudentResultSerializer,
    StudentTermSummarySerializer,
    ResultWorkflowAuditSerializer,
    ScoreSheetQuerySerializer,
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
    StudentScoreFilter,
    StudentResultFilter,
    StudentTermSummaryFilter,
)
from .permissions import (
    IsExamAdminOrReadOnly,
    IsTeacherOrExamAdmin,
    CanAccessResultRecord,
)
from .services import (
    record_bulk_student_scores,
    submit_subject_scores,
    compute_class_term_results,
    transition_class_result_workflow,
    verify_teacher_subject_authority,
    get_applicable_components,
    invalidate_results_after_score_change,
)
from .reports import build_report_card_payload, generate_report_card_pdf_response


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


@extend_schema_view(
    list=extend_schema(
        tags=['Examinations - Score Entry'],
        summary='List student raw assessment scores',
        description='Admins view all scores; Teachers automatically view scores scoped to their active TeacherAssignments.',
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
    permission_classes = [permissions.IsAuthenticated, IsTeacherOrExamAdmin]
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
        if not class_obj.class_subjects.filter(subject=subject, is_active=True).exists():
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
        ).select_related('student__user', 'class_arm').order_by(
            'student__last_name', 'student__first_name'
        )
        if class_arm:
            enrollments = enrollments.filter(class_arm=class_arm)

        enrollment_rows = list(enrollments)
        # Filter saved marks through the same enrollment scope instead of
        # constructing a potentially large IN (...) list of enrollment UUIDs.
        existing_scores_qs = StudentScore.objects.filter(
            student_enrollment__academic_session=academic_term.session,
            student_enrollment__class_obj=class_obj,
            student_enrollment__status__in=enrollment_statuses,
            academic_term=academic_term,
            subject=subject,
            assessment_component=component,
        )
        if class_arm:
            existing_scores_qs = existing_scores_qs.filter(
                student_enrollment__class_arm=class_arm
            )
        existing_scores = existing_scores_qs.only(
            'id', 'student_enrollment_id', 'score', 'is_absent',
            'is_exempted', 'remarks', 'status', 'submitted_at',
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
        locked_statuses = [
            ResultWorkflowStatus.APPROVED,
            ResultWorkflowStatus.PUBLISHED,
            ResultWorkflowStatus.LOCKED,
        ]
        if StudentResult.objects.filter(
            student_enrollment=enrollment,
            academic_term=academic_term,
            subject=subject,
            status__in=locked_statuses,
        ).exists():
            raise ValidationError(
                'Scores cannot be changed while the corresponding result is approved, published or locked. Reopen the result first.'
            )
        if StudentTermSummary.objects.filter(
            student_enrollment=enrollment,
            academic_term=academic_term,
            status__in=locked_statuses,
        ).exists():
            raise ValidationError(
                'Scores cannot be changed while the student term summary is approved, published or locked. Reopen the result first.'
            )

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset()
        if user.is_superuser or has_any_role(user, {'SUPER_ADMIN', 'ADMIN'}):
            return qs
        if hasattr(user, 'staff_profile'):
            # Keep each assignment's session/class/subject/arm tuple intact.
            # Separate IN filters create a cross-product and can expose scores
            # for class/subject combinations the teacher was never assigned.
            assignments = TeacherAssignment.objects.filter(
                staff=user.staff_profile,
                is_active=True,
                subject__isnull=False,
            ).values_list(
                'academic_session_id', 'class_obj_id', 'class_arm_id', 'subject_id'
            )

            assignment_scope = Q(pk__in=[])
            for session_id, class_id, class_arm_id, subject_id in assignments:
                scope = Q(
                    student_enrollment__academic_session_id=session_id,
                    student_enrollment__class_obj_id=class_id,
                    subject_id=subject_id,
                )
                if class_arm_id:
                    scope &= Q(student_enrollment__class_arm_id=class_arm_id)
                assignment_scope |= scope

            return qs.filter(assignment_scope)
        return qs.none()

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
            return qs.filter(
                student_enrollment__student=user.student_profile,
                status__in=published_states
            )

        if has_role(user, 'PARENT'):
            linked_students = StudentGuardian.objects.filter(guardian=user).values_list('student_id', flat=True)
            return qs.filter(
                student_enrollment__student_id__in=linked_students,
                status__in=published_states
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
            ).values_list('academic_session_id', 'class_obj_id', 'class_arm_id')
            assignment_scope = Q(pk__in=[])
            for session_id, class_id, class_arm_id in assignments:
                scope = Q(
                    student_enrollment__academic_session_id=session_id,
                    student_enrollment__class_obj_id=class_id,
                )
                if class_arm_id:
                    scope &= Q(student_enrollment__class_arm_id=class_arm_id)
                assignment_scope |= scope
            return qs.filter(assignment_scope)

        if has_role(user, 'STUDENT') and hasattr(user, 'student_profile'):
            return qs.filter(
                student_enrollment__student=user.student_profile,
                status__in=published_states
            )

        if has_role(user, 'PARENT'):
            linked_students = StudentGuardian.objects.filter(guardian=user).values_list('student_id', flat=True)
            return qs.filter(
                student_enrollment__student_id__in=linked_students,
                status__in=published_states
            )

        return qs.none()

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
        if export_format == 'pdf':
            return generate_report_card_pdf_response(payload)
        if export_format == 'html':
            html = render_to_string(
                'examinations/report_card.html',
                {'report': payload},
                request=request,
            )
            return HttpResponse(html, content_type='text/html; charset=utf-8')

        payload.pop('_media_paths', None)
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