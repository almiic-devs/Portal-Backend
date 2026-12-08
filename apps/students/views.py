# apps/students/views.py
from rest_framework import viewsets, permissions, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.exceptions import MethodNotAllowed, ValidationError, PermissionDenied, NotFound
from drf_spectacular.utils import extend_schema
from django_filters.rest_framework import DjangoFilterBackend
from django.db import transaction
from django.db.models.deletion import ProtectedError
from django.db.models import Q, Prefetch
from django.core.exceptions import ValidationError as DjangoValidationError
from uuid import UUID
from rest_framework.filters import SearchFilter, OrderingFilter

from apps.accounts.permissions import IsAdminOrSuperAdmin
from apps.accounts.profile_permissions import assert_can_edit_user_profile, is_super_admin_account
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

    @transaction.atomic
    def perform_update(self, serializer):
        enrollment = serializer.instance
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
            selected_ids = set(
                enrollment.subject_registrations.values_list(
                    'class_subject__subject_id', flat=True
                )
            )
            links = ClassSubject.objects.filter(
                academic_session=enrollment.academic_session,
                class_obj=enrollment.class_obj,
            ).select_related('subject').order_by('display_order', 'subject__name')
            if not is_admin:
                links = [link for link in links if link.is_available_for_track(enrollment.academic_track)]
            else:
                links = list(links)
            minimum_subject_count = enrollment.class_obj.get_minimum_subject_count(enrollment.academic_track, enrollment.academic_session)
            return Response({
                'enrollment_id': str(enrollment.id),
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
        """Return submitted, unconfirmed registrations for administrative bulk review."""
        queryset = self.get_queryset().filter(subjects_submitted=True, subjects_confirmed=False)
        for param, field in (
            ('academic_session', 'academic_session_id'),
            ('class_obj', 'class_obj_id'),
            ('class_arm', 'class_arm_id'),
            ('academic_track', 'academic_track'),
        ):
            value = request.query_params.get(param)
            if value:
                queryset = queryset.filter(**{field: value})
        rows = []
        from .services import validate_enrollment_subject_selection
        for enrollment in queryset.select_related('student__user', 'academic_session', 'class_obj', 'class_arm').prefetch_related('subject_registrations__class_subject__subject'):
            selected_ids = list(enrollment.subject_registrations.values_list('class_subject__subject_id', flat=True))
            try:
                validate_enrollment_subject_selection(enrollment, selected_ids, for_submission=True)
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
                'selected_subject_count': len(selected_ids),
                'subjects': [
                    row.class_subject.subject.name
                    for row in enrollment.subject_registrations.select_related('class_subject__subject').all()
                ],
                'submitted_at': enrollment.subjects_submitted_at,
                'is_valid': valid,
                'validation_errors': errors,
            })
        return Response({
            'count': len(rows),
            'valid_count': sum(1 for row in rows if row['is_valid']),
            'exception_count': sum(1 for row in rows if not row['is_valid']),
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
        """Confirm all valid submitted registrations matching the supplied scope."""
        from .services import validate_enrollment_subject_selection, confirm_enrollment_subject_selection
        enrollment_ids = request.data.get('enrollment_ids')
        queryset = self.get_queryset().filter(subjects_submitted=True, subjects_confirmed=False)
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
        for enrollment in queryset.select_for_update().select_related('student', 'academic_session'):
            selected_ids = list(enrollment.subject_registrations.values_list('class_subject__subject_id', flat=True))
            try:
                validate_enrollment_subject_selection(enrollment, selected_ids, for_submission=True)
            except DjangoValidationError as exc:
                exceptions.append({
                    'enrollment_id': str(enrollment.id),
                    'student': str(enrollment.student),
                    'errors': list(getattr(exc, 'messages', [])),
                })
                continue
            confirm_enrollment_subject_selection(enrollment, admin_user=request.user)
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
