# apps/students/views.py
from rest_framework import viewsets, permissions, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.exceptions import MethodNotAllowed, ValidationError, PermissionDenied, NotFound
from drf_spectacular.utils import extend_schema
from django_filters.rest_framework import DjangoFilterBackend
from django.db import transaction
from django.db.models.deletion import ProtectedError
from django.db.models import Exists, OuterRef, Q, Prefetch
from decimal import Decimal, ROUND_HALF_UP
from collections import defaultdict
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils import timezone
from uuid import UUID
from rest_framework.filters import SearchFilter, OrderingFilter

from apps.accounts.permissions import IsAdminOrSuperAdmin
from apps.accounts.profile_permissions import assert_can_edit_user_profile, is_super_admin_account
from apps.audit.models import AuditAction, AuditCategory
from apps.audit.services import log_audit_event
from .models import Student, StudentGuardian, StudentEnrollment, StudentDocument
from .serializers import (
    StudentSerializer,
    StudentReadSerializer,
    StudentListSerializer,
    StudentProvisioningSerializer,
    StudentDocumentSerializer,
    StudentPromotionSerializer,
    StudentGuardianManagementSerializer,
    StudentEnrollmentManagementSerializer,
    EnrollmentSubjectSelectionSerializer,
)
from .filters import StudentFilter
from .services import (
    update_enrollment_subject_selection,
    submit_enrollment_subject_selection,
    confirm_enrollment_subject_selection,
    validate_enrollment_subject_selection,
)
from .permissions import (
    IsStudentAdminOrAuthorizedStaff,
    get_staff_authorized_student_queryset,
)



class IsStudentEnrollmentAccess(permissions.BasePermission):
    """Allow read access to related portals and narrowly scoped self-service actions."""

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        # Permanently deleting an enrollment is a higher-risk operation than
        # ordinary enrollment maintenance. ADMIN may create/update records, but
        # only SUPER_ADMIN (or the Django root superuser) may delete them.
        if request.method == 'DELETE':
            return user.is_superuser or user.roles.filter(name='SUPER_ADMIN').exists()

        if user.is_superuser or user.roles.filter(name__in=['ADMIN', 'SUPER_ADMIN']).exists():
            return True

        role_names = set(user.roles.values_list('name', flat=True))
        if request.method in permissions.SAFE_METHODS:
            return bool(role_names.intersection({'STAFF', 'STUDENT', 'PARENT'}))

        if getattr(view, 'action', None) == 'subjects' and request.method == 'PUT':
            return bool(role_names.intersection({'STUDENT', 'PARENT'}))
        if getattr(view, 'action', None) == 'submit_subjects' and request.method == 'POST':
            return bool(role_names.intersection({'STUDENT', 'PARENT'}))
        return False


class StudentViewSet(viewsets.ModelViewSet):
    queryset = Student.objects.select_related('user').all()
    serializer_class = StudentSerializer
    permission_classes = [permissions.IsAuthenticated, IsStudentAdminOrAuthorizedStaff]
    filterset_class = StudentFilter
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = ['first_name', 'last_name', 'user__login_id', 'user__email']
    ordering_fields = ['last_name', 'admission_date', 'created_at']

    @extend_schema(exclude=True)
    def create(self, request, *args, **kwargs):
        # Student and linked account provisioning must occur together so the
        # admission number, role, profile and optional first enrollment remain atomic.
        raise MethodNotAllowed(
            'POST',
            detail='Use POST /api/v1/students/provision/ to create a student account and profile together.'
        )

    @extend_schema(exclude=True)
    def destroy(self, request, *args, **kwargs):
        # Student records carry admission, guardian and enrollment history.
        # Status changes should be used instead of hard deletion.
        return Response(
            {'detail': 'Permanent student deletion is disabled to preserve admission and enrollment history. Update the student status instead.'},
            status=status.HTTP_409_CONFLICT,
        )

    def get_serializer_class(self):
        if self.action == 'list':
            return StudentListSerializer
        user = self.request.user
        roles = getattr(user, 'roles', None)
        if getattr(user, 'is_superuser', False) or (roles and roles.filter(name__in=['ADMIN', 'SUPER_ADMIN']).exists()):
            return StudentSerializer
        return StudentReadSerializer


    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset().select_related('user').prefetch_related(None)
        if self.action == 'list':
            list_enrollments = StudentEnrollment.objects.select_related(
                'academic_session', 'class_obj', 'class_arm'
            )

            # When the directory is filtered by an academic session, class,
            # arm or track, show that matching enrollment in the row instead
            # of always displaying the student's latest enrollment. Apply the
            # same constraints together so the displayed placement agrees
            # with the correlated enrollment filter in StudentFilter.
            enrollment_filter_fields = {
                'session_id': 'academic_session_id',
                'class_id': 'class_obj_id',
                'class_arm': 'class_arm_id',
                'class_arm_id': 'class_arm_id',
                'academic_track': 'academic_track',
            }
            selected_enrollment_filters = {}
            for query_param, model_field in enrollment_filter_fields.items():
                value = self.request.query_params.get(query_param)
                if value in (None, ''):
                    continue
                if model_field.endswith('_id'):
                    try:
                        value = UUID(value)
                    except (TypeError, ValueError, AttributeError):
                        # Let django-filter return the normal validation error;
                        # do not fail early while constructing the display prefetch.
                        continue
                selected_enrollment_filters[model_field] = value

            if selected_enrollment_filters:
                list_enrollments = list_enrollments.filter(**selected_enrollment_filters)
            enrollment_statuses = [
                item.strip().upper()
                for item in (self.request.query_params.get('enrollment_status') or '').split(',')
                if item.strip()
            ]
            if enrollment_statuses:
                list_enrollments = list_enrollments.filter(status__in=enrollment_statuses)

            list_enrollments = list_enrollments.order_by(
                '-academic_session__start_date', '-created_at'
            )[:1]

            qs = qs.prefetch_related(
                'user__roles',
                Prefetch('enrollments', queryset=list_enrollments, to_attr='_list_enrollments')
            )
        elif self.action == 'retrieve':
            qs = qs.prefetch_related(
                'user__roles', 'guardians__guardian__roles', 'enrollments__academic_session__terms',
                'enrollments__class_obj__arms', 'enrollments__class_obj__class_subjects__subject',
                'enrollments__class_arm', 'documents__uploaded_by'
            )
        if user.is_superuser or user.roles.filter(name__in=['ADMIN', 'SUPER_ADMIN']).exists():
            return qs
        if user.roles.filter(name='STAFF').exists():
            return get_staff_authorized_student_queryset(user, qs)
        if user.roles.filter(name='STUDENT').exists() and hasattr(user, 'student_profile'):
            return qs.filter(pk=user.student_profile.pk)
        if user.roles.filter(name='PARENT').exists():
            return qs.filter(guardians__guardian=user)
        return qs.none()


    def perform_update(self, serializer):
        assert_can_edit_user_profile(self.request.user, serializer.instance.user)
        serializer.save()

    @action(detail=False, methods=['post'], permission_classes=[permissions.IsAuthenticated, IsAdminOrSuperAdmin])
    def provision(self, request):
        serializer = StudentProvisioningSerializer(data=request.data, context={'request': request})
        if serializer.is_valid():
            student, temp_password = serializer.save(admin_user=request.user)
            student_data = StudentSerializer(student, context={'request': request}).data
            parent_credentials = getattr(serializer, 'parent_credentials', None)
            return Response({
                "success": True,
                "message": f"Student provisioned successfully with admission number {student.user.login_id}.",
                "data": {
                    "student": student_data,
                    "temporary_password": temp_password,
                    "parent_credentials": parent_credentials,
                }
            }, status=status.HTTP_201_CREATED)
        return Response({
            "success": False,
            "message": "Student provisioning failed.",
            "errors": serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)


    @action(detail=True, methods=['post'], permission_classes=[permissions.IsAuthenticated, IsAdminOrSuperAdmin])
    def upload_document(self, request, pk=None):
        student = self.get_object()
        assert_can_edit_user_profile(request.user, student.user)
        serializer = StudentDocumentSerializer(data=request.data)
        if serializer.is_valid():
            serializer.save(student=student, uploaded_by=request.user)
            return Response({
                "success": True,
                "message": "Document uploaded successfully.",
                "data": serializer.data
            }, status=status.HTTP_201_CREATED)
        return Response({
            "success": False,
            "message": "Document upload failed.",
            "errors": serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)


    @action(detail=False, methods=['post'], permission_classes=[permissions.IsAuthenticated, IsAdminOrSuperAdmin])
    def promote(self, request):
        """
        Endpoint for individual or bulk student promotion across academic sessions.
        Requires ADMIN or SUPER_ADMIN role.
        """
        serializer = StudentPromotionSerializer(data=request.data)
        if serializer.is_valid():
            selected_student_ids = [
                student.pk if isinstance(student, Student) else student
                for student in serializer.validated_data.get('student_ids', [])
            ]
            # The hierarchy rule is checked with one query instead of calling
            # assert_can_edit_user_profile once per student in a large batch.
            if not is_super_admin_account(request.user):
                protected_login_ids = list(
                    Student.objects.filter(
                        pk__in=selected_student_ids,
                        user__roles__name='SUPER_ADMIN',
                    ).values_list('user__login_id', flat=True)
                )
                if protected_login_ids:
                    raise PermissionDenied(
                        'An ADMIN account cannot promote a SUPER_ADMIN student profile: '
                        + ', '.join(protected_login_ids)
                    )
            log, count = serializer.save(admin_user=request.user)
            return Response({
                "success": True,
                "message": f"Successfully promoted {count} student(s) to the new academic session.",
                "data": {
                    "promoted_count": count,
                    "log_id": str(log.id),
                    "source_session": str(log.source_session.name),
                    "destination_session": str(log.destination_session.name),
                    "destination_class": str(log.destination_class.name)
                }
            }, status=status.HTTP_200_OK)
        return Response({
            "success": False,
            "message": "Student promotion failed.",
            "errors": serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)



class StudentDocumentViewSet(viewsets.ModelViewSet):
    queryset = StudentDocument.objects.select_related('student', 'uploaded_by').all()
    serializer_class = StudentDocumentSerializer
    permission_classes = [permissions.IsAuthenticated, IsStudentAdminOrAuthorizedStaff]

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset()
        if user.is_superuser or user.roles.filter(name__in=['ADMIN', 'SUPER_ADMIN']).exists():
            return qs
        if user.roles.filter(name='STAFF').exists():
            authorized_students = get_staff_authorized_student_queryset(user)
            return qs.filter(student__in=authorized_students)
        if user.roles.filter(name='STUDENT').exists() and hasattr(user, 'student_profile'):
            return qs.filter(student=user.student_profile)
        if user.roles.filter(name='PARENT').exists():
            return qs.filter(student__guardians__guardian=user)
        return qs.none()

    def perform_update(self, serializer):
        assert_can_edit_user_profile(self.request.user, serializer.instance.student.user)
        serializer.save()

    def perform_destroy(self, instance):
        assert_can_edit_user_profile(self.request.user, instance.student.user)
        super().perform_destroy(instance)


class StudentGuardianViewSet(viewsets.ModelViewSet):
    queryset = StudentGuardian.objects.select_related('student', 'guardian').all()
    serializer_class = StudentGuardianManagementSerializer
    permission_classes = [permissions.IsAuthenticated, IsStudentAdminOrAuthorizedStaff]
    http_method_names = ['get', 'post', 'patch', 'put', 'delete', 'head', 'options']

    def get_queryset(self):
        user = self.request.user
        queryset = super().get_queryset()
        student_id = self.request.query_params.get('student')
        if student_id:
            queryset = queryset.filter(student_id=student_id)
        if user.is_superuser or user.roles.filter(name__in=['ADMIN', 'SUPER_ADMIN']).exists():
            return queryset
        if user.roles.filter(name='STAFF').exists():
            return queryset.filter(student__in=get_staff_authorized_student_queryset(user))
        if user.roles.filter(name='STUDENT').exists() and hasattr(user, 'student_profile'):
            return queryset.filter(student=user.student_profile)
        if user.roles.filter(name='PARENT').exists():
            return queryset.filter(guardian=user)
        return queryset.none()

    def perform_create(self, serializer):
        student = serializer.validated_data['student']
        assert_can_edit_user_profile(self.request.user, student.user)
        serializer.save()

    def perform_update(self, serializer):
        student = serializer.validated_data.get('student', serializer.instance.student)
        assert_can_edit_user_profile(self.request.user, student.user)
        serializer.save()

    def perform_destroy(self, instance):
        assert_can_edit_user_profile(self.request.user, instance.student.user)
        super().perform_destroy(instance)


class StudentEnrollmentViewSet(viewsets.ModelViewSet):
    queryset = StudentEnrollment.objects.select_related(
        'student', 'academic_session', 'academic_term', 'class_obj', 'class_arm'
    ).all()
    serializer_class = StudentEnrollmentManagementSerializer
    permission_classes = [IsStudentEnrollmentAccess]

    def get_queryset(self):
        user = self.request.user
        queryset = super().get_queryset()
        student_id = self.request.query_params.get('student')
        session_id = self.request.query_params.get('academic_session')
        if student_id:
            queryset = queryset.filter(student_id=student_id)
        if session_id:
            queryset = queryset.filter(academic_session_id=session_id)
        class_id = self.request.query_params.get('class_obj')
        class_arm_id = self.request.query_params.get('class_arm')
        academic_track = self.request.query_params.get('academic_track')
        if class_id:
            queryset = queryset.filter(class_obj_id=class_id)
        if class_arm_id:
            queryset = queryset.filter(class_arm_id=class_arm_id)
        if academic_track:
            queryset = queryset.filter(academic_track=academic_track)
        if user.is_superuser or user.roles.filter(name__in=['ADMIN', 'SUPER_ADMIN']).exists():
            return queryset
        if user.roles.filter(name='STAFF').exists():
            return queryset.filter(student__in=get_staff_authorized_student_queryset(user))
        related_students = Q(pk__in=[])
        if user.roles.filter(name='STUDENT').exists() and hasattr(user, 'student_profile'):
            related_students |= Q(student=user.student_profile)
        if user.roles.filter(name='PARENT').exists():
            related_students |= Q(student__guardians__guardian=user)
        return queryset.filter(related_students).distinct()

    def perform_create(self, serializer):
        assert_can_edit_user_profile(self.request.user, serializer.validated_data['student'].user)
        serializer.save()

    def destroy(self, request, *args, **kwargs):
        """Delete one session enrollment only when no protected academic history exists.

        StudentEnrollmentSubject rows cascade with the enrollment. Scores,
        computed subject results and term summaries are intentionally
        protected because deleting their parent would destroy official
        academic history. The row lock also prevents a score/result write from
        racing the deletion check on PostgreSQL.
        """
        enrollment = self.get_object()
        from apps.examinations.models import (
            StudentScore,
            StudentResult,
            StudentTermSummary,
            ScoreCorrectionRequest,
        )

        try:
            with transaction.atomic():
                enrollment = StudentEnrollment.objects.select_for_update().get(pk=enrollment.pk)

                # A computed subject result or term report card is official
                # academic history and must never be silently destroyed.
                protected_records = {
                    'subject_results': StudentResult.objects.filter(
                        student_enrollment=enrollment
                    ).count(),
                    'term_summaries': StudentTermSummary.objects.filter(
                        student_enrollment=enrollment
                    ).count(),
                    # Correction requests are a separate audit trail attached
                    # to assessment scores. Preserve them rather than deleting
                    # their underlying score records.
                    'score_correction_requests': ScoreCorrectionRequest.objects.filter(
                        student_score__student_enrollment=enrollment
                    ).count(),
                }
                if any(protected_records.values()):
                    return Response(
                        {
                            'success': False,
                            'code': 'ENROLLMENT_HAS_ACADEMIC_RESULTS',
                            'message': (
                                'This enrollment cannot be deleted because computed subject '
                                'results, term report cards or score-correction audit records '
                                'are attached. These records have been preserved.'
                            ),
                            'protected_records': protected_records,
                        },
                        status=status.HTTP_409_CONFLICT,
                    )

                # Raw assessment scores are not computed results. If no result
                # or report card exists, remove those uncomputed score rows in
                # the same transaction so their PROTECT FK does not block the
                # enrollment deletion.
                _deleted_score_count, _ = StudentScore.objects.filter(
                    student_enrollment=enrollment
                ).delete()
                enrollment.delete()
        except StudentEnrollment.DoesNotExist:
            raise NotFound('The enrollment no longer exists.')
        except ProtectedError:
            # Defensive fallback for any additional PROTECT relationship added
            # elsewhere in the application in the future.
            return Response(
                {
                    'success': False,
                    'code': 'ENROLLMENT_HAS_PROTECTED_RECORDS',
                    'message': (
                        'This enrollment is referenced by protected records and cannot be deleted. '
                        'No records were removed.'
                    ),
                },
                status=status.HTTP_409_CONFLICT,
            )

        return Response(status=status.HTTP_204_NO_CONTENT)


    @action(detail=True, methods=['post'], url_path='correct-mistaken')
    def correct_mistaken(self, request, pk=None):
        """
        SUPER_ADMIN-only correction path for an incorrectly created enrollment.

        Computed results may be removed only while every affected result and
        term summary is still UNDER_REVIEW. The action recalculates stored
        class/arm statistics and rankings for the remaining cohort without
        recomputing individual students' marks from raw scores.
        """
        if not is_super_admin_account(request.user):
            raise PermissionDenied(
                'Only SUPER_ADMIN can correct and delete a mistaken enrollment.'
            )

        reason = str(request.data.get('reason', '')).strip()
        if not reason:
            raise ValidationError({'reason': 'A correction reason is required.'})
        if len(reason) > 2000:
            raise ValidationError({'reason': 'The correction reason cannot exceed 2,000 characters.'})

        from apps.examinations.models import (
            ResultWorkflowAudit,
            ResultWorkflowStatus,
            StudentScore,
            StudentResult,
            StudentTermSummary,
            ScoreCorrectionRequest,
        )

        active_statuses = [
            StudentEnrollment.EnrollmentStatus.ENROLLED,
            StudentEnrollment.EnrollmentStatus.REPEATING,
        ]

        try:
            with transaction.atomic():
                enrollment = StudentEnrollment.objects.select_for_update().get(pk=pk)
                student = enrollment.student
                session = enrollment.academic_session
                class_obj = enrollment.class_obj

                result_rows = list(
                    StudentResult.objects.select_for_update().filter(
                        student_enrollment=enrollment
                    ).order_by('academic_term_id', 'subject_id')
                )
                summary_rows = list(
                    StudentTermSummary.objects.select_for_update().filter(
                        student_enrollment=enrollment
                    ).order_by('academic_term_id')
                )
                score_correction_count = ScoreCorrectionRequest.objects.filter(
                    student_score__student_enrollment=enrollment
                ).count()

                if score_correction_count:
                    return Response(
                        {
                            'success': False,
                            'code': 'ENROLLMENT_HAS_SCORE_CORRECTION_AUDIT',
                            'message': (
                                'This enrollment has score-correction audit requests. '
                                'Resolve or preserve those requests before correcting the enrollment.'
                            ),
                            'protected_records': {
                                'score_correction_requests': score_correction_count,
                            },
                        },
                        status=status.HTTP_409_CONFLICT,
                    )

                # A correction may remove a computed report only while it is
                # explicitly in UNDER_REVIEW. Approved, published, locked,
                # draft or mixed states are never silently discarded.
                target_result_statuses = {row.status for row in result_rows}
                target_summary_statuses = {row.status for row in summary_rows}
                if (
                    (target_result_statuses and target_result_statuses != {ResultWorkflowStatus.UNDER_REVIEW})
                    or (target_summary_statuses and target_summary_statuses != {ResultWorkflowStatus.UNDER_REVIEW})
                ):
                    return Response(
                        {
                            'success': False,
                            'code': 'ENROLLMENT_RESULTS_NOT_UNDER_REVIEW',
                            'message': (
                                'This correction is permitted only while all computed subject results '
                                'and term summaries attached to this enrollment are UNDER_REVIEW. '
                                'Approved, published, locked, draft or mixed result states must be '
                                'handled through the result workflow first.'
                            ),
                            'protected_records': {
                                'subject_results': len(result_rows),
                                'term_summaries': len(summary_rows),
                                'subject_result_statuses': sorted(target_result_statuses),
                                'term_summary_statuses': sorted(target_summary_statuses),
                            },
                        },
                        status=status.HTTP_409_CONFLICT,
                    )

                affected_term_ids = sorted(
                    {row.academic_term_id for row in result_rows}
                    | {row.academic_term_id for row in summary_rows},
                    key=str,
                )

                # Determine the original computation scope for each term from
                # the immutable workflow audit. A null class_arm means the
                # entire class was computed; a populated class_arm means that
                # only that arm was computed. Never guess if this audit is
                # missing or predates the result rows.
                scopes = []
                for term_id in affected_term_ids:
                    term_results = [
                        row for row in result_rows if row.academic_term_id == term_id
                    ]
                    latest_computed_at = max(
                        (row.computed_at for row in term_results if row.computed_at),
                        default=None,
                    )

                    audit_qs = ResultWorkflowAudit.objects.filter(
                        academic_session_id=enrollment.academic_session_id,
                        academic_term_id=term_id,
                        class_obj_id=enrollment.class_obj_id,
                        previous_status=ResultWorkflowStatus.SCORES_SUBMITTED,
                        new_status=ResultWorkflowStatus.UNDER_REVIEW,
                    )
                    if enrollment.class_arm_id:
                        audit_qs = audit_qs.filter(
                            Q(class_arm_id=enrollment.class_arm_id)
                            | Q(class_arm__isnull=True)
                        )
                    else:
                        audit_qs = audit_qs.filter(class_arm__isnull=True)
                    if latest_computed_at:
                        audit_qs = audit_qs.filter(created_at__gte=latest_computed_at)

                    computation_audit = audit_qs.order_by('-created_at').first()
                    if not computation_audit:
                        return Response(
                            {
                                'success': False,
                                'code': 'RESULT_COMPUTATION_SCOPE_UNAVAILABLE',
                                'message': (
                                    'The system cannot safely identify whether this term was computed '
                                    'for the whole class or for one arm. No records were changed. '
                                    'Please ask the administrator to review the result computation audit.'
                                ),
                                'academic_term_id': str(term_id),
                            },
                            status=status.HTTP_409_CONFLICT,
                        )

                    scope_arm_id = computation_audit.class_arm_id
                    if scope_arm_id and scope_arm_id != enrollment.class_arm_id:
                        return Response(
                            {
                                'success': False,
                                'code': 'RESULT_COMPUTATION_SCOPE_MISMATCH',
                                'message': 'The recorded result-computation scope does not match this enrollment. No records were changed.',
                                'academic_term_id': str(term_id),
                            },
                            status=status.HTTP_409_CONFLICT,
                        )

                    # Lock the exact cohort whose aggregates will be updated.
                    cohort_qs = StudentEnrollment.objects.select_for_update().filter(
                        academic_session_id=enrollment.academic_session_id,
                        class_obj_id=enrollment.class_obj_id,
                        status__in=active_statuses,
                    )
                    if scope_arm_id:
                        cohort_qs = cohort_qs.filter(class_arm_id=scope_arm_id)
                    cohort_ids = list(cohort_qs.values_list('pk', flat=True))

                    # Include the target while checking workflow consistency,
                    # even if an administrator changed its enrollment status
                    # after the original computation.
                    check_ids = list(set(cohort_ids + [enrollment.pk]))
                    cohort_results = list(
                        StudentResult.objects.select_for_update().filter(
                            student_enrollment_id__in=check_ids,
                            academic_term_id=term_id,
                        )
                    )
                    cohort_summaries = list(
                        StudentTermSummary.objects.select_for_update().filter(
                            student_enrollment_id__in=check_ids,
                            academic_term_id=term_id,
                        )
                    )
                    if any(row.status != ResultWorkflowStatus.UNDER_REVIEW for row in cohort_results) or any(
                        row.status != ResultWorkflowStatus.UNDER_REVIEW for row in cohort_summaries
                    ):
                        return Response(
                            {
                                'success': False,
                                'code': 'RESULT_COHORT_NOT_UNDER_REVIEW',
                                'message': (
                                    'Other students in the affected class/arm have results outside '
                                    'UNDER_REVIEW. The system will not change cohort rankings or '
                                    'statistics while any result is approved, published, locked or otherwise protected.'
                                ),
                                'academic_term_id': str(term_id),
                                'scope': 'class' if scope_arm_id is None else 'class_arm',
                            },
                            status=status.HTTP_409_CONFLICT,
                        )

                    scopes.append({
                        'academic_term_id': term_id,
                        'scope_arm_id': scope_arm_id,
                        'cohort_enrollment_ids': cohort_ids,
                        'computation_audit_id': computation_audit.pk,
                    })

                # Capture an immutable central audit record before deleting
                # the target row. It remains valid after the enrollment is gone.
                result_count = len(result_rows)
                summary_count = len(summary_rows)
                raw_score_count = StudentScore.objects.filter(
                    student_enrollment=enrollment
                ).count()

                log_audit_event(
                    action=AuditAction.DELETE,
                    category=AuditCategory.STUDENTS,
                    description=(
                        f'SUPER_ADMIN corrected a mistaken enrollment for '
                        f'{student} in {class_obj.name} ({session.name}). '
                        f'Removed {result_count} under-review subject result(s), '
                        f'{summary_count} under-review term summary/ies and '
                        f'{raw_score_count} raw score record(s).'
                    ),
                    actor=request.user,
                    affected_object=enrollment,
                    previous_values={
                        'student_id': str(student.pk),
                        'admission_number': student.user.login_id,
                        'academic_session_id': str(session.pk),
                        'academic_session': session.name,
                        'class_id': str(class_obj.pk),
                        'class_name': class_obj.name,
                        'class_arm_id': str(enrollment.class_arm_id) if enrollment.class_arm_id else None,
                        'class_arm': enrollment.class_arm.name if enrollment.class_arm_id else None,
                        'academic_track': enrollment.academic_track,
                        'enrollment_status': enrollment.status,
                        'enrollment_type': enrollment.enrollment_type,
                    },
                    metadata={
                        'correction_reason': reason,
                        'correction_type': 'MISTAKEN_ENROLLMENT',
                        'removed_subject_results': result_count,
                        'removed_term_summaries': summary_count,
                        'removed_raw_scores': raw_score_count,
                        'affected_terms': [
                            {
                                'academic_term_id': str(scope['academic_term_id']),
                                'scope': 'class' if scope['scope_arm_id'] is None else 'class_arm',
                                'class_arm_id': str(scope['scope_arm_id']) if scope['scope_arm_id'] else None,
                                'computation_audit_id': str(scope['computation_audit_id']),
                            }
                            for scope in scopes
                        ],
                        'student_profile_preserved': True,
                        'other_session_enrollments_preserved': True,
                    },
                )

                # Remove only the target enrollment's unapproved computed
                # rows and raw scores. Subject registrations cascade with the
                # enrollment; student, guardian, document and other-session
                # records remain untouched.
                StudentResult.objects.filter(student_enrollment=enrollment).delete()
                StudentTermSummary.objects.filter(student_enrollment=enrollment).delete()
                StudentScore.objects.filter(student_enrollment=enrollment).delete()

                deleted_enrollment_id = enrollment.pk
                enrollment.delete()

                # Recalculate cohort-only statistics from the remaining stored
                # UNDER_REVIEW results. This deliberately does NOT recompute
                # individual marks from scores or alter anyone else's grades.
                now = timezone.now()
                recalculated_terms = []
                for scope in scopes:
                    term_id = scope['academic_term_id']
                    cohort_ids = scope['cohort_enrollment_ids']
                    # The target was included in cohort_ids before deletion.
                    remaining_ids = [value for value in cohort_ids if value != deleted_enrollment_id]

                    result_qs = StudentResult.objects.filter(
                        student_enrollment_id__in=remaining_ids,
                        academic_term_id=term_id,
                    ).order_by('subject_id', 'student_enrollment_id')
                    remaining_results = list(result_qs)
                    by_subject = defaultdict(list)
                    by_enrollment = defaultdict(list)
                    for row in remaining_results:
                        by_subject[row.subject_id].append(row)
                        by_enrollment[row.student_enrollment_id].append(row)

                    result_update_fields = [
                        'class_highest', 'class_lowest', 'class_average',
                        'subject_position', 'updated_at',
                    ]
                    for subject_rows in by_subject.values():
                        complete_rows = [row for row in subject_rows if not row.is_incomplete]
                        if complete_rows:
                            scores = [row.total_score for row in complete_rows]
                            highest = max(scores).quantize(Decimal('0.01'))
                            lowest = min(scores).quantize(Decimal('0.01'))
                            average = (
                                sum(scores, Decimal('0.00')) / Decimal(len(scores))
                            ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

                            ordered = sorted(
                                complete_rows,
                                key=lambda row: row.total_score,
                                reverse=True,
                            )
                            current_rank = 0
                            previous_score = None
                            for index, row in enumerate(ordered, start=1):
                                if row.total_score != previous_score:
                                    current_rank = index
                                    previous_score = row.total_score
                                row.subject_position = current_rank
                        else:
                            highest = lowest = average = Decimal('0.00')

                        for row in subject_rows:
                            row.class_highest = highest
                            row.class_lowest = lowest
                            row.class_average = average
                            row.updated_at = now
                            if row.is_incomplete:
                                row.subject_position = None

                    if remaining_results:
                        StudentResult.objects.bulk_update(
                            remaining_results,
                            result_update_fields,
                            batch_size=500,
                        )

                    remaining_summaries = list(
                        StudentTermSummary.objects.filter(
                            student_enrollment_id__in=remaining_ids,
                            academic_term_id=term_id,
                        ).order_by('student_enrollment_id')
                    )
                    summary_update_fields = [
                        'total_students_in_class', 'class_position', 'arm_position', 'updated_at',
                    ]
                    complete_summaries = []
                    for summary in remaining_summaries:
                        summary.total_students_in_class = len(remaining_ids)
                        summary.class_position = None
                        summary.arm_position = None
                        student_results = by_enrollment.get(summary.student_enrollment_id, [])
                        complete_count = sum(1 for row in student_results if not row.is_incomplete)
                        if (
                            summary.subjects_offered > 0
                            and complete_count == summary.subjects_offered
                        ):
                            complete_summaries.append(summary)
                        summary.updated_at = now

                    rank_field = 'class_position' if scope['scope_arm_id'] is None else 'arm_position'
                    ordered_summaries = sorted(
                        complete_summaries,
                        key=lambda row: row.average_score,
                        reverse=True,
                    )
                    current_rank = 0
                    previous_average = None
                    for index, summary in enumerate(ordered_summaries, start=1):
                        if summary.average_score != previous_average:
                            current_rank = index
                            previous_average = summary.average_score
                        setattr(summary, rank_field, current_rank)

                    if remaining_summaries:
                        StudentTermSummary.objects.bulk_update(
                            remaining_summaries,
                            summary_update_fields,
                            batch_size=500,
                        )

                    recalculated_terms.append({
                        'academic_term_id': str(term_id),
                        'scope': 'class' if scope['scope_arm_id'] is None else 'class_arm',
                        'remaining_students': len(remaining_ids),
                        'subject_result_records_updated': len(remaining_results),
                        'term_summaries_updated': len(remaining_summaries),
                    })

        except StudentEnrollment.DoesNotExist:
            raise NotFound('The enrollment no longer exists.')
        except ProtectedError:
            return Response(
                {
                    'success': False,
                    'code': 'ENROLLMENT_HAS_PROTECTED_RECORDS',
                    'message': (
                        'Another protected record is attached to this enrollment. '
                        'The correction was rolled back and no records were removed.'
                    ),
                },
                status=status.HTTP_409_CONFLICT,
            )

        return Response(
            {
                'success': True,
                'message': (
                    'The mistaken enrollment was removed. Its under-review results and raw scores '
                    'were deleted, and the remaining class/arm result statistics and rankings were updated.'
                ),
                'deleted_enrollment_id': str(deleted_enrollment_id),
                'removed_records': {
                    'subject_results': result_count,
                    'term_summaries': summary_count,
                    'raw_scores': raw_score_count,
                },
                'recalculated_terms': recalculated_terms,
                'student_profile_preserved': True,
            },
            status=status.HTTP_200_OK,
        )

    @transaction.atomic
    def perform_update(self, serializer):
        # Share the enrollment lock with live term registration mutations.
        enrollment = StudentEnrollment.objects.select_for_update().get(pk=serializer.instance.pk)
        serializer.instance = enrollment
        student = serializer.validated_data.get('student', enrollment.student)
        assert_can_edit_user_profile(self.request.user, student.user)
        next_class = serializer.validated_data.get('class_obj', enrollment.class_obj)
        next_session = serializer.validated_data.get('academic_session', enrollment.academic_session)
        next_track = serializer.validated_data.get('academic_track', enrollment.academic_track)
        curriculum_context_changed = (
            next_class.pk != enrollment.class_obj_id
            or next_session.pk != enrollment.academic_session_id
            or next_track != enrollment.academic_track
        )
        if curriculum_context_changed:
            from apps.examinations.models import StudentScore, StudentResult, StudentTermSummary
            from .models import StudentEnrollmentSubject

            has_history = (
                StudentScore.objects.filter(student_enrollment=enrollment).exists()
                or StudentResult.objects.filter(student_enrollment=enrollment).exists()
                or StudentTermSummary.objects.filter(student_enrollment=enrollment).exists()
            )
            if has_history:
                raise ValidationError(
                    'The class or academic session cannot be changed after scores or results exist. Create a new session enrollment or correct the historical records first.'
                )
            from apps.academics.models import TermStudentRegistration
            if TermStudentRegistration.objects.filter(student_enrollment=enrollment).exists():
                raise ValidationError(
                    'The class, session or academic track cannot be changed while independent term registrations exist. '
                    'Review the term records with the administrator; no registration or score was changed.'
                )
            enrollment.subject_registrations.all().delete()
            updated = serializer.save(
                subjects_confirmed=False,
                subjects_submitted=False,
                subjects_submitted_at=None,
            )
            from apps.academics.models import ClassSubject
            updated.class_obj.get_or_create_session_curriculum(updated.academic_session)
            active_links = list(ClassSubject.objects.filter(
                academic_session=updated.academic_session,
                class_obj=updated.class_obj,
                is_active=True,
                subject__is_active=True,
            ).select_related('subject'))
            applicable_links = [link for link in active_links if link.is_available_for_track(updated.academic_track)]
            required_links = [link for link in applicable_links if link.is_required_for_track(updated.academic_track)]
            StudentEnrollmentSubject.objects.bulk_create(
                [
                    StudentEnrollmentSubject(student_enrollment=updated, class_subject=link)
                    for link in required_links
                ],
                ignore_conflicts=True,
            )
            minimum_count = updated.class_obj.get_minimum_subject_count(updated.academic_track, updated.academic_session)
            optional_count = len([link for link in applicable_links if not link.is_required_for_track(updated.academic_track)])
            has_required_choice = any(link.choice_group and link.choice_group_min_select > 0 for link in applicable_links)
            needs_selection = optional_count > 0 or has_required_choice or len(required_links) < minimum_count
            if not needs_selection:
                from django.utils import timezone
                updated.subjects_confirmed = True
                updated.subjects_submitted = True
                updated.subjects_submitted_at = timezone.now()
                updated.save(update_fields=['subjects_confirmed', 'subjects_submitted', 'subjects_submitted_at', 'updated_at'])
            return
        serializer.save()

    @action(detail=True, methods=['get', 'put'], url_path='subjects')
    def subjects(self, request, pk=None):
        enrollment = self.get_object()
        is_admin = request.user.is_superuser or request.user.roles.filter(name__in=['ADMIN', 'SUPER_ADMIN']).exists()
        if request.method == 'GET':
            from apps.academics.models import ClassSubject
            from .services import legacy_registration_is_read_only
            selected_ids = set(
                enrollment.subject_registrations.values_list(
                    'class_subject__subject_id', flat=True
                )
            )
            links = ClassSubject.objects.filter(
                academic_session=enrollment.academic_session,
                class_obj=enrollment.class_obj,
            ).select_related('subject').order_by('display_order', 'subject__name')
            # Return the complete class/session curriculum to every portal.
            # Track-ineligible and inactive offerings are labelled below and
            # remain non-selectable; server-side validation still enforces eligibility.
            links = list(links)
            minimum_subject_count = enrollment.class_obj.get_minimum_subject_count(enrollment.academic_track, enrollment.academic_session)
            return Response({
                'enrollment_id': str(enrollment.id),
                'legacy_read_only': legacy_registration_is_read_only(enrollment),
                'academic_track': enrollment.academic_track,
                'minimum_subject_count': minimum_subject_count,
                'subjects_submitted': enrollment.subjects_submitted,
                'subjects_submitted_at': enrollment.subjects_submitted_at,
                'subjects_confirmed': enrollment.subjects_confirmed,
                'selected_subject_ids': [str(value) for value in selected_ids],
                'subjects': [
                    {
                        'class_subject_id': str(link.id),
                        'subject_id': str(link.subject_id),
                        'name': link.subject.name,
                        'code': link.subject.code,
                        'category': link.subject.category,
                        'is_compulsory': link.is_required_for_track(enrollment.academic_track),
                        'is_compulsory_for_all': link.is_compulsory,
                        'required_for_tracks': link.required_for_tracks or [],
                        'available_tracks': link.available_tracks or [],
                        'is_available_for_track': link.is_available_for_track(enrollment.academic_track),
                        'choice_group': link.choice_group,
                        'choice_group_min_select': link.choice_group_min_select,
                        'choice_group_max_select': link.choice_group_max_select,
                        'is_class_subject_active': link.is_active,
                        'is_subject_active': link.subject.is_active,
                        'is_active': link.is_active and link.subject.is_active,
                        'is_selected': link.subject_id in selected_ids,
                    }
                    for link in links
                ],
            })

        serializer = EnrollmentSubjectSelectionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            update_enrollment_subject_selection(
                enrollment,
                serializer.validated_data['subject_ids'],
                admin_user=request.user if is_admin else None,
                admin_override=is_admin,
            )
        except DjangoValidationError as exc:
            raise ValidationError(exc.message_dict if hasattr(exc, 'message_dict') else exc.messages) from exc
        enrollment.refresh_from_db()
        return Response({
            'success': True,
            'message': 'Subject selection saved. Submit it for administrator review.' if not is_admin else 'Administrator subject changes saved. Confirm the registration after review.',
            'enrollment_id': str(enrollment.id),
            'subjects_submitted': enrollment.subjects_submitted,
            'subjects_confirmed': enrollment.subjects_confirmed,
            'selected_subject_ids': [
                str(value) for value in enrollment.subject_registrations.values_list(
                    'class_subject__subject_id', flat=True
                )
            ],
        })

    @action(detail=True, methods=['post'], url_path='subjects/submit')
    def submit_subjects(self, request, pk=None):
        enrollment = self.get_object()
        try:
            submit_enrollment_subject_selection(enrollment, submitted_by=request.user)
        except DjangoValidationError as exc:
            raise ValidationError(exc.message_dict if hasattr(exc, 'message_dict') else exc.messages) from exc
        enrollment.refresh_from_db()
        return Response({
            'success': True,
            'message': 'Subject registration submitted successfully. Further changes require administrator assistance.',
            'subjects_submitted': enrollment.subjects_submitted,
            'subjects_confirmed': enrollment.subjects_confirmed,
            'subjects_submitted_at': enrollment.subjects_submitted_at,
        })

    @action(
        detail=True,
        methods=['post'],
        url_path='subjects/confirm',
        permission_classes=[permissions.IsAuthenticated, IsAdminOrSuperAdmin],
    )
    def confirm_subjects(self, request, pk=None):
        enrollment = self.get_object()
        try:
            confirm_enrollment_subject_selection(enrollment, admin_user=request.user)
        except DjangoValidationError as exc:
            raise ValidationError(exc.message_dict if hasattr(exc, 'message_dict') else exc.messages) from exc
        enrollment.refresh_from_db()
        return Response({
            'success': True,
            'message': 'Subject registration confirmed. The student can now be included in score entry and result computation.',
            'subjects_submitted': enrollment.subjects_submitted,
            'subjects_confirmed': enrollment.subjects_confirmed,
        })

    @action(detail=False, methods=['get'], url_path='registered-subjects')
    def registered_subjects(self, request):
        """Read-only session-based subject history for students, parents and administrators."""
        queryset = self.get_queryset()
        for param, field in (
            ('academic_session', 'academic_session_id'),
            ('class_obj', 'class_obj_id'),
            ('class_arm', 'class_arm_id'),
            ('academic_track', 'academic_track'),
        ):
            value = request.query_params.get(param)
            if value:
                queryset = queryset.filter(**{field: value})
        queryset = queryset.select_related(
            'student__user', 'academic_session', 'class_obj', 'class_arm'
        ).prefetch_related('subject_registrations__class_subject__subject').order_by(
            '-academic_session__start_date', 'student__last_name', 'student__first_name'
        )
        page = self.paginate_queryset(queryset)
        page_rows = page if page is not None else queryset
        rows = []
        for enrollment in page_rows:
            registrations = list(enrollment.subject_registrations.select_related(
                'class_subject__subject'
            ).order_by('class_subject__display_order', 'class_subject__subject__name'))
            rows.append({
                'enrollment_id': str(enrollment.id),
                'student_id': str(enrollment.student_id),
                'student_name': str(enrollment.student),
                'student_login_id': enrollment.student.user.login_id,
                'academic_session_id': str(enrollment.academic_session_id),
                'academic_session_name': enrollment.academic_session.name,
                'class_id': str(enrollment.class_obj_id),
                'class_name': enrollment.class_obj.name,
                'class_arm_id': str(enrollment.class_arm_id) if enrollment.class_arm_id else None,
                'class_arm_name': enrollment.class_arm.name if enrollment.class_arm_id else None,
                'academic_track': enrollment.academic_track,
                'enrollment_status': enrollment.status,
                'subjects_submitted': enrollment.subjects_submitted,
                'subjects_submitted_at': enrollment.subjects_submitted_at,
                'subjects_confirmed': enrollment.subjects_confirmed,
                'subjects': [
                    {
                        'id': str(row.class_subject.subject_id),
                        'name': row.class_subject.subject.name,
                        'code': row.class_subject.subject.code,
                    }
                    for row in registrations
                ],
            })
        if page is not None:
            return self.get_paginated_response(rows)
        return Response({'count': len(rows), 'results': rows})

    @action(
        detail=False,
        methods=['get'],
        url_path='subject-approval-queue',
        permission_classes=[permissions.IsAuthenticated, IsAdminOrSuperAdmin],
    )
    def subject_approval_queue(self, request):
        """Return every active, unconfirmed registration, including inherited subjects."""
        from apps.academics.models import ClassSubject, TermCurriculumRelease

        active_statuses = [
            StudentEnrollment.EnrollmentStatus.ENROLLED,
            StudentEnrollment.EnrollmentStatus.REPEATING,
        ]
        queryset = self.get_queryset().filter(
            status__in=active_statuses,
            subjects_confirmed=False,
        ).exclude(Exists(TermCurriculumRelease.objects.filter(
            academic_term__is_current=True,
            academic_term__session_id=OuterRef('academic_session_id'),
            class_obj_id=OuterRef('class_obj_id'),
        )))
        for param, field in (
            ('academic_session', 'academic_session_id'),
            ('class_obj', 'class_obj_id'),
            ('class_arm', 'class_arm_id'),
            ('academic_track', 'academic_track'),
        ):
            value = request.query_params.get(param)
            if value:
                queryset = queryset.filter(**{field: value})

        enrollments = list(
            queryset.select_related(
                'student__user', 'academic_session', 'class_obj', 'class_arm'
            ).prefetch_related(
                'subject_registrations__class_subject__subject'
            ).order_by(
                'class_obj__display_order',
                'class_obj__name',
                'class_arm__name',
                'student__last_name',
                'student__first_name',
            )
        )

        # Load each class/session curriculum once, then reuse it for all
        # students in that scope.
        curriculum_cache = {}
        rows = []
        for enrollment in enrollments:
            registration_rows = list(enrollment.subject_registrations.all())
            selected_ids = {
                row.class_subject.subject_id for row in registration_rows
            }
            scope_key = (
                enrollment.academic_session_id,
                enrollment.class_obj_id,
            )
            if scope_key not in curriculum_cache:
                curriculum_cache[scope_key] = list(
                    ClassSubject.objects.filter(
                        academic_session_id=enrollment.academic_session_id,
                        class_obj_id=enrollment.class_obj_id,
                    ).select_related('subject').order_by(
                        'display_order', 'subject__name'
                    )
                )
            curriculum_links = curriculum_cache[scope_key]

            required_subject_ids = {
                link.subject_id
                for link in curriculum_links
                if link.is_active
                and link.subject.is_active
                and link.is_available_for_track(enrollment.academic_track)
                and link.is_required_for_track(enrollment.academic_track)
            }

            if enrollment.subjects_submitted:
                registration_source = 'STUDENT_SUBMITTED'
            elif selected_ids and selected_ids == required_subject_ids:
                registration_source = 'SYSTEM_INHERITED'
            elif selected_ids:
                registration_source = 'UNSUBMITTED_DRAFT'
            else:
                registration_source = 'AWAITING_SELECTION'

            try:
                validate_enrollment_subject_selection(
                    enrollment, selected_ids, for_submission=True
                )
                valid, errors = True, []
            except DjangoValidationError as exc:
                valid = False
                errors = list(getattr(exc, 'messages', []))

            rows.append({
                'enrollment_id': str(enrollment.id),
                'student_id': str(enrollment.student_id),
                'student_name': str(enrollment.student),
                'student_login_id': enrollment.student.user.login_id,
                'academic_session_id': str(enrollment.academic_session_id),
                'academic_session_name': enrollment.academic_session.name,
                'class_id': str(enrollment.class_obj_id),
                'class_name': enrollment.class_obj.name,
                'class_arm_id': str(enrollment.class_arm_id) if enrollment.class_arm_id else None,
                'class_arm_name': enrollment.class_arm.name if enrollment.class_arm_id else None,
                'academic_track': enrollment.academic_track,
                'subjects_submitted': enrollment.subjects_submitted,
                'subjects_confirmed': enrollment.subjects_confirmed,
                'registration_source': registration_source,
                'selected_subject_count': len(selected_ids),
                'subjects': [
                    row.class_subject.subject.name
                    for row in registration_rows
                ],
                'curriculum_subjects': [
                    {
                        'subject_id': str(link.subject_id),
                        'name': link.subject.name,
                        'code': link.subject.code,
                        'is_available_for_track': link.is_available_for_track(enrollment.academic_track),
                        'is_compulsory': link.is_required_for_track(enrollment.academic_track),
                        'is_compulsory_for_all': link.is_compulsory,
                        'required_for_tracks': link.required_for_tracks or [],
                        'available_tracks': link.available_tracks or [],
                        'is_class_subject_active': link.is_active,
                        'is_subject_active': link.subject.is_active,
                        'is_active': link.is_active and link.subject.is_active,
                        'is_selected': link.subject_id in selected_ids,
                        'choice_group': link.choice_group,
                        'choice_group_min_select': link.choice_group_min_select,
                        'choice_group_max_select': link.choice_group_max_select,
                    }
                    for link in curriculum_links
                ],
                'submitted_at': enrollment.subjects_submitted_at,
                'is_valid': valid,
                'validation_errors': errors,
            })

        return Response({
            'count': len(rows),
            'valid_count': sum(1 for row in rows if row['is_valid']),
            'exception_count': sum(1 for row in rows if not row['is_valid']),
            'inherited_count': sum(1 for row in rows if row['registration_source'] == 'SYSTEM_INHERITED'),
            'results': rows,
        })

    @action(
        detail=False,
        methods=['post'],
        url_path='bulk-confirm-subjects',
        permission_classes=[permissions.IsAuthenticated, IsAdminOrSuperAdmin],
    )
    @transaction.atomic
    def bulk_confirm_subjects(self, request):
        """Confirm all valid pending registrations matching the supplied scope."""
        from .services import validate_enrollment_subject_selection, confirm_enrollment_subject_selection
        enrollment_ids = request.data.get('enrollment_ids')
        active_statuses = [
            StudentEnrollment.EnrollmentStatus.ENROLLED,
            StudentEnrollment.EnrollmentStatus.REPEATING,
        ]
        # Administrator confirmation may complete a valid system-inherited
        # combination even when the student/parent has not submitted it.
        queryset = self.get_queryset().filter(
            status__in=active_statuses,
            subjects_confirmed=False,
        )
        if enrollment_ids is not None:
            if not isinstance(enrollment_ids, list) or not enrollment_ids:
                raise ValidationError({'enrollment_ids': 'Provide a non-empty list of enrollment IDs.'})
            queryset = queryset.filter(pk__in=enrollment_ids)
        else:
            for param, field in (
                ('academic_session', 'academic_session_id'),
                ('class_obj', 'class_obj_id'),
                ('class_arm', 'class_arm_id'),
                ('academic_track', 'academic_track'),
            ):
                value = request.data.get(param)
                if value:
                    queryset = queryset.filter(**{field: value})
            if not request.data.get('academic_session'):
                raise ValidationError({'academic_session': 'Select an academic session before bulk confirmation.'})
        confirmed_ids, exceptions = [], []
        # This queryset also joins nullable academic_term and class_arm relations.
        # PostgreSQL rejects FOR UPDATE on the nullable side of an outer join.
        # Lock the enrollment rows themselves without locking joined relations.
        for enrollment in queryset.select_for_update(of=('self',)).select_related('student', 'academic_session'):
            selected_ids = list(enrollment.subject_registrations.values_list('class_subject__subject_id', flat=True))
            try:
                validate_enrollment_subject_selection(enrollment, selected_ids, for_submission=True)
            except DjangoValidationError as exc:
                exceptions.append({
                    'enrollment_id': str(enrollment.id),
                    'student': str(enrollment.student),
                    'registration_source': (
                        'STUDENT_SUBMITTED' if enrollment.subjects_submitted
                        else 'ADMIN_REVIEW_REQUIRED'
                    ),
                    'errors': list(getattr(exc, 'messages', [])),
                })
                continue
            try:
                confirm_enrollment_subject_selection(enrollment, admin_user=request.user)
            except DjangoValidationError as exc:
                exceptions.append({
                    'enrollment_id': str(enrollment.id), 'student': str(enrollment.student),
                    'registration_source': 'ADMIN_REVIEW_REQUIRED',
                    'errors': list(exc.messages),
                })
                continue
            confirmed_ids.append(str(enrollment.id))
        return Response({
            'success': True,
            'message': f'Confirmed {len(confirmed_ids)} valid registration(s).',
            'confirmed_count': len(confirmed_ids),
            'confirmed_enrollment_ids': confirmed_ids,
            'exception_count': len(exceptions),
            'exceptions': exceptions,
        })

    @action(
        detail=False,
        methods=['get'],
        url_path='promotion-preview',
        permission_classes=[permissions.IsAuthenticated, IsAdminOrSuperAdmin],
    )
    def promotion_preview(self, request):
        """Preview all active source-class enrollments and explain promotion eligibility."""
        source_session = request.query_params.get('source_session')
        source_class = request.query_params.get('source_class')
        if not source_session or not source_class:
            raise ValidationError({'source_session': 'Source session and source class are required.'})
        source_arm = request.query_params.get('source_class_arm')
        destination_session = request.query_params.get('destination_session')
        active_statuses = [StudentEnrollment.EnrollmentStatus.ENROLLED, StudentEnrollment.EnrollmentStatus.REPEATING]
        enrollments = StudentEnrollment.objects.filter(
            academic_session_id=source_session,
            class_obj_id=source_class,
            status__in=active_statuses,
        ).select_related('student__user', 'class_arm').order_by('student__last_name', 'student__first_name')
        if source_arm:
            enrollments = enrollments.filter(class_arm_id=source_arm)
        track_filter = request.query_params.get('academic_track')
        if track_filter:
            enrollments = enrollments.filter(academic_track=track_filter)
        # Fetch destination-session memberships in one query instead of issuing
        # one EXISTS query per source enrolment (N+1 query pattern).
        destination_student_ids = set()
        if destination_session:
            destination_student_ids = set(
                StudentEnrollment.objects.filter(
                    academic_session_id=destination_session,
                    student_id__in=enrollments.values('student_id'),
                ).values_list('student_id', flat=True)
            )

        rows = []
        for enrollment in enrollments:
            reason = None
            if enrollment.student.status != Student.StatusChoices.ACTIVE:
                reason = 'Student record is not active.'
            elif enrollment.student_id in destination_student_ids:
                reason = 'Student already has an enrollment record in the destination session.'
            rows.append({
                'student_id': str(enrollment.student_id),
                'student_name': str(enrollment.student),
                'student_login_id': enrollment.student.user.login_id,
                'source_enrollment_id': str(enrollment.id),
                'source_class_arm_id': str(enrollment.class_arm_id) if enrollment.class_arm_id else None,
                'source_class_arm_name': enrollment.class_arm.name if enrollment.class_arm_id else None,
                'academic_track': enrollment.academic_track,
                'eligible': reason is None,
                'reason': reason,
            })
        return Response({
            'count': len(rows),
            'eligible_count': sum(1 for row in rows if row['eligible']),
            'ineligible_count': sum(1 for row in rows if not row['eligible']),
            'results': rows,
        })
