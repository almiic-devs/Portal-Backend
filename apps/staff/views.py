import uuid
from rest_framework import viewsets, permissions, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.exceptions import MethodNotAllowed, ValidationError
from drf_spectacular.utils import OpenApiResponse, extend_schema
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.filters import SearchFilter, OrderingFilter
from django.db import transaction
from django.db.models import Q, Prefetch, Exists, OuterRef
from django.db.models.deletion import ProtectedError


from apps.accounts.permissions import IsAdminOrSuperAdmin
from apps.accounts.role_utils import has_role, has_any_role
from apps.accounts.profile_permissions import assert_can_edit_user_profile
from apps.academics.models import SchoolSettings
from apps.students.models import StudentEnrollment, StudentGuardian
from .models import (
    Department,
    Designation,
    Staff,
    StaffEmployment,
    TeacherAssignment,
    StaffQualification,
    StaffDocument
)
from .serializers import (
    DepartmentSerializer,
    DesignationSerializer,
    StaffSerializer,
    StaffReadSerializer,
    StaffListSerializer,
    StaffDetailSerializer,
    StaffProvisioningSerializer,
    StaffEmploymentSerializer,
    TeacherAssignmentSerializer,
    TeacherAssignmentListSerializer,
    StaffQualificationSerializer,
    StaffDocumentSerializer
)
from .filters import (
    DepartmentFilter,
    DesignationFilter,
    StaffFilter,
    TeacherAssignmentFilter
)

class IsStaffAdminOrReadOnly(permissions.BasePermission):
    def has_permission(self, request, view):
        if request.method in permissions.SAFE_METHODS:
            return request.user and request.user.is_authenticated
        return request.user and request.user.is_authenticated and (
            request.user.is_superuser or has_any_role(request.user, {'ADMIN', 'SUPER_ADMIN'})
        )


class DepartmentViewSet(viewsets.ModelViewSet):
    queryset = Department.objects.select_related('head').all()
    serializer_class = DepartmentSerializer
    permission_classes = [permissions.IsAuthenticated, IsStaffAdminOrReadOnly]
    filterset_class = DepartmentFilter
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = ['name', 'code', 'description']
    ordering_fields = ['name', 'created_at']

    @extend_schema(responses={409: OpenApiResponse(description='The department is referenced by staff employment records; deactivate it instead.')})
    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        try:
            self.perform_destroy(instance)
        except ProtectedError:
            return Response(
                {'detail': 'This department cannot be deleted while staff employment records reference it. Deactivate it instead.'},
                status=status.HTTP_409_CONFLICT,
            )
        return Response(status=status.HTTP_204_NO_CONTENT)


class DesignationViewSet(viewsets.ModelViewSet):
    queryset = Designation.objects.all()
    serializer_class = DesignationSerializer
    permission_classes = [permissions.IsAuthenticated, IsStaffAdminOrReadOnly]
    filterset_class = DesignationFilter
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = ['name', 'code', 'description']
    ordering_fields = ['name', 'category']

    @extend_schema(responses={409: OpenApiResponse(description='The designation is referenced by staff employment records; deactivate it instead.')})
    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        try:
            self.perform_destroy(instance)
        except ProtectedError:
            return Response(
                {'detail': 'This designation cannot be deleted while staff employment records reference it. Deactivate it instead.'},
                status=status.HTTP_409_CONFLICT,
            )
        return Response(status=status.HTTP_204_NO_CONTENT)


class StaffViewSet(viewsets.ModelViewSet):
    queryset = Staff.objects.select_related('user').all()
    serializer_class = StaffSerializer
    # Staff members have a dedicated, restricted self-service endpoint under
    # /api/v1/profile/staff/.  The administrative endpoint must not expose
    # the broader StaffSerializer as a way to edit confidential fields such
    # as administrative_notes.
    permission_classes = [permissions.IsAuthenticated, IsStaffAdminOrReadOnly]
    filterset_class = StaffFilter
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = ['first_name', 'last_name', 'user__login_id', 'user__email', 'phone_number']
    ordering_fields = ['last_name', 'created_at']

    @extend_schema(exclude=True)
    def create(self, request, *args, **kwargs):
        # Staff and their linked authentication account must be created
        # together through the dedicated atomic provisioning workflow.
        raise MethodNotAllowed(
            'POST',
            detail='Use POST /api/v1/staff/provision/ to create a staff account and profile together.'
        )

    @extend_schema(exclude=True)
    def destroy(self, request, *args, **kwargs):
        # A hard delete here would remove the Staff profile and its employment,
        # assignment, qualification and document history while leaving the
        # linked User account active with its STAFF role. Offboarding semantics
        # must be defined before permanent deletion can safely be exposed.
        return Response(
            {'detail': 'Permanent staff deletion is disabled. Use an approved staff offboarding workflow; this endpoint preserves the account and employment history.'},
            status=status.HTTP_409_CONFLICT,
        )

    def get_serializer_class(self):
        if self.action == 'list':
            return StaffListSerializer
        user = self.request.user
        roles = getattr(user, 'roles', None)
        if getattr(user, 'is_superuser', False) or has_any_role(user, {'ADMIN', 'SUPER_ADMIN'}):
            return StaffDetailSerializer if self.action == 'retrieve' else StaffSerializer
        return StaffReadSerializer

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset().select_related('user').prefetch_related(None)
        if self.action == 'list':
            employment = StaffEmployment.objects.select_related(
                'department', 'designation'
            ).only(
                'id', 'staff_id', 'department_id', 'designation_id',
                'employment_type', 'start_date', 'end_date', 'status',
                'department__id', 'department__name',
                'designation__id', 'designation__name',
            ).order_by('-start_date', '-created_at')[:1]
            qs = qs.prefetch_related(
                'user__roles',
                Prefetch('employment_records', queryset=employment, to_attr='_list_employment_records')
            )
        elif self.action == 'retrieve':
            qs = qs.prefetch_related(
                'user__roles', 'employment_records__department', 'employment_records__designation',
                'teaching_assignments__academic_session__terms', 'teaching_assignments__class_obj__arms',
                'teaching_assignments__class_arm', 'teaching_assignments__subject',
                'qualifications', 'documents__uploaded_by'
            )
        if user.is_superuser or has_any_role(user, {'ADMIN', 'SUPER_ADMIN'}):
            return qs.distinct()
        if has_role(user, 'STAFF') and hasattr(user, 'staff_profile'):
            return qs.filter(pk=user.staff_profile.pk).distinct()
        return qs.none()

    def perform_update(self, serializer):
        assert_can_edit_user_profile(self.request.user, serializer.instance.user)
        serializer.save()

    @action(detail=False, methods=['post'], permission_classes=[permissions.IsAuthenticated, IsAdminOrSuperAdmin])
    def provision(self, request):
        serializer = StaffProvisioningSerializer(data=request.data, context={'request': request})
        if serializer.is_valid():
            staff, temp_password = serializer.save(admin_user=request.user)
            staff_data = StaffSerializer(staff, context={'request': request}).data
            return Response({
                "success": True,
                "message": f"Staff provisioned successfully with staff ID {staff.user.login_id}.",
                "data": {
                    "staff": staff_data,
                    "temporary_password": temp_password
                }
            }, status=status.HTTP_201_CREATED)
        return Response({
            "success": False,
            "message": "Staff provisioning failed.",
            "errors": serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=['get'], permission_classes=[permissions.IsAuthenticated, IsAdminOrSuperAdmin])
    def lookup(self, request):
        """Resolve one staff member by exact staff ID for explicit assignment workflows."""
        staff_id = (request.query_params.get('staff_id') or '').strip()
        if not staff_id:
            raise ValidationError({'staff_id': 'Enter a staff ID to look up.'})
        staff = self.get_queryset().filter(user__login_id__iexact=staff_id, user__is_active=True).first()
        if not staff:
            return Response({'success': False, 'message': f'No active staff account was found for ID {staff_id}.'}, status=status.HTTP_404_NOT_FOUND)
        return Response({'success': True, 'staff': {
            'id': str(staff.id),
            'staff_id': staff.user.login_id,
            'first_name': staff.first_name,
            'middle_name': staff.middle_name,
            'last_name': staff.last_name,
            'email': staff.user.email,
            'department': staff.employment_records.filter(status=StaffEmployment.EmploymentStatus.ACTIVE).select_related('department').values_list('department__name', flat=True).first(),
        }})

    @action(detail=True, methods=['post'], permission_classes=[permissions.IsAuthenticated, IsAdminOrSuperAdmin])
    def upload_document(self, request, pk=None):
        staff = self.get_object()
        assert_can_edit_user_profile(request.user, staff.user)
        upload_data = request.data.copy()
        upload_data['staff'] = str(staff.id)
        serializer = StaffDocumentSerializer(data=upload_data)
        if serializer.is_valid():
            serializer.save(staff=staff, uploaded_by=request.user)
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


class StaffEmploymentViewSet(viewsets.ModelViewSet):
    queryset = StaffEmployment.objects.select_related('staff__user', 'department', 'designation').all()
    serializer_class = StaffEmploymentSerializer
    permission_classes = [permissions.IsAuthenticated, IsStaffAdminOrReadOnly]
    http_method_names = ['get', 'post', 'patch', 'put', 'head', 'options']

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset()
        staff_id = self.request.query_params.get('staff')
        if staff_id:
            qs = qs.filter(staff_id=staff_id)
        if user.is_superuser or has_any_role(user, {'ADMIN', 'SUPER_ADMIN'}):
            return qs
        if has_role(user, 'STAFF') and hasattr(user, 'staff_profile'):
            return qs.filter(staff=user.staff_profile)
        return qs.none()

    def perform_create(self, serializer):
        staff = serializer.validated_data['staff']
        assert_can_edit_user_profile(self.request.user, staff.user)
        serializer.save()

    def perform_update(self, serializer):
        assert_can_edit_user_profile(self.request.user, serializer.instance.staff.user)
        if serializer.validated_data.get('staff', serializer.instance.staff) != serializer.instance.staff:
            raise ValidationError({'staff': 'An employment record cannot be moved to another staff profile.'})
        serializer.save()


class StaffQualificationViewSet(viewsets.ModelViewSet):
    queryset = StaffQualification.objects.select_related('staff__user').all()
    serializer_class = StaffQualificationSerializer
    permission_classes = [permissions.IsAuthenticated, IsStaffAdminOrReadOnly]
    http_method_names = ['get', 'post', 'patch', 'put', 'delete', 'head', 'options']

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset()
        staff_id = self.request.query_params.get('staff')
        if staff_id:
            qs = qs.filter(staff_id=staff_id)
        if user.is_superuser or has_any_role(user, {'ADMIN', 'SUPER_ADMIN'}):
            return qs
        if has_role(user, 'STAFF') and hasattr(user, 'staff_profile'):
            return qs.filter(staff=user.staff_profile)
        return qs.none()

    def perform_create(self, serializer):
        staff = serializer.validated_data['staff']
        assert_can_edit_user_profile(self.request.user, staff.user)
        serializer.save()

    def perform_update(self, serializer):
        assert_can_edit_user_profile(self.request.user, serializer.instance.staff.user)
        if serializer.validated_data.get('staff', serializer.instance.staff) != serializer.instance.staff:
            raise ValidationError({'staff': 'A qualification cannot be moved to another staff profile.'})
        serializer.save()

    def perform_destroy(self, instance):
        assert_can_edit_user_profile(self.request.user, instance.staff.user)
        instance.delete()


class StaffDocumentViewSet(viewsets.ModelViewSet):
    queryset = StaffDocument.objects.select_related('staff__user', 'uploaded_by').all()
    serializer_class = StaffDocumentSerializer
    permission_classes = [permissions.IsAuthenticated, IsStaffAdminOrReadOnly]
    http_method_names = ['get', 'post', 'patch', 'put', 'delete', 'head', 'options']

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset()
        staff_id = self.request.query_params.get('staff')
        if staff_id:
            qs = qs.filter(staff_id=staff_id)
        if user.is_superuser or has_any_role(user, {'ADMIN', 'SUPER_ADMIN'}):
            return qs
        if has_role(user, 'STAFF') and hasattr(user, 'staff_profile'):
            return qs.filter(staff=user.staff_profile)
        return qs.none()

    def perform_create(self, serializer):
        staff = serializer.validated_data['staff']
        assert_can_edit_user_profile(self.request.user, staff.user)
        serializer.save(uploaded_by=self.request.user)

    def perform_update(self, serializer):
        assert_can_edit_user_profile(self.request.user, serializer.instance.staff.user)
        if serializer.validated_data.get('staff', serializer.instance.staff) != serializer.instance.staff:
            raise ValidationError({'staff': 'A document cannot be moved to another staff profile.'})
        serializer.save()

    def perform_destroy(self, instance):
        assert_can_edit_user_profile(self.request.user, instance.staff.user)
        instance.delete()


class TeacherAssignmentViewSet(viewsets.ModelViewSet):
    queryset = TeacherAssignment.objects.select_related(
        'staff', 'academic_session', 'class_obj', 'class_arm', 'subject'
    ).all()
    serializer_class = TeacherAssignmentSerializer
    permission_classes = [permissions.IsAuthenticated, IsStaffAdminOrReadOnly]
    filterset_class = TeacherAssignmentFilter
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    # Include the staff login ID so searches such as STF/2026/0001 resolve
    # through the same search box as teacher names, classes and subjects.
    search_fields = [
        'staff__first_name', 'staff__last_name', 'staff__user__login_id',
        'staff__user__email', 'class_obj__name', 'subject__name',
    ]
    ordering_fields = ['academic_session', 'class_obj__display_order']

    @action(
        detail=False,
        methods=['get'],
        url_path='search',
        permission_classes=[permissions.IsAuthenticated, IsAdminOrSuperAdmin],
    )
    def search(self, request):
        """Admin-only paginated assignment search endpoint.

        The frontend uses /staff/assignments/search/ for its explicit search
        workflow. Keep it as a named route instead of relying on the generic
        router list endpoint, and reuse DRF's normal filtering, SearchFilter,
        ordering and pagination behaviour.
        """
        return self.list(request)

    @action(
        detail=False,
        methods=['get'],
        url_path='class-teachers',
    )
    def class_teachers(self, request):
        """Return compact active class-teacher assignments for one class/session.

        The class and academic session are required so the endpoint never
        scans the full assignment directory. Legacy records are included when
        either the CLASS_TEACHER assignment type or the is_class_teacher flag
        identifies the assignment.
        """
        class_id = request.query_params.get('class_obj')
        session_id = request.query_params.get('academic_session')
        if not class_id or not session_id:
            return Response(
                {'detail': 'Both class_obj and academic_session are required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            class_uuid = uuid.UUID(str(class_id))
            session_uuid = uuid.UUID(str(session_id))
        except (TypeError, ValueError, AttributeError):
            return Response(
                {'detail': 'class_obj and academic_session must be valid UUIDs.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        assignments = self.get_queryset().filter(
            class_obj_id=class_uuid,
            academic_session_id=session_uuid,
            is_active=True,
        ).filter(
            Q(is_class_teacher=True)
            | Q(assignment_type=TeacherAssignment.AssignmentType.CLASS_TEACHER)
        ).select_related(
            'staff__user', 'academic_session', 'class_obj', 'class_arm'
        ).order_by(
            'class_arm__name', 'staff__last_name', 'staff__first_name', 'pk'
        )

        serializer = TeacherAssignmentListSerializer(
            assignments,
            many=True,
            context=self.get_serializer_context(),
        )
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(
        detail=False,
        methods=['get'],
        url_path='my-score-entry-assignments',
        permission_classes=[permissions.IsAuthenticated],
    )
    def my_score_entry_assignments(self, request):
        """Return only this staff member's active subject-teaching assignments.

        This compact endpoint is dedicated to the staff score-entry workspace.
        It intentionally does not use the administrator-wide assignment list,
        even when the authenticated user also has an administrator role.
        """
        if not has_role(request.user, 'STAFF') or not hasattr(request.user, 'staff_profile'):
            return Response(
                {'detail': 'Only authenticated staff members can access their score-entry assignments.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        include_history = request.query_params.get('include_history') == '1'
        assignments = TeacherAssignment.objects.filter(
            staff_id=request.user.staff_profile.pk,
            staff__user__is_active=True,
            is_active=True,
            assignment_type=TeacherAssignment.AssignmentType.SUBJECT_TEACHER,
            subject__isnull=False,
            academic_session__isnull=False,
        ).select_related(
            'staff__user', 'academic_session', 'class_obj', 'class_arm', 'subject'
        ).order_by(
            '-academic_session__start_date', 'class_obj__display_order',
            'class_arm__name', 'subject__name',
        )

        if not include_history:
            assignments = assignments.filter(
                subject__is_active=True, class_obj__is_active=True,
            ).filter(Q(class_arm__isnull=True) | Q(class_arm__is_active=True))

        # Keep the assignment records session-scoped. Only the explicitly
        # selected, DEBUG-only pilot can restrict their available term options.
        # Older clients can ignore this additive field; the assessment and
        # gradebook endpoints still enforce the same offering check themselves.
        from apps.examinations.term_subjects import unavailable_score_entry_terms
        assignments = list(assignments)
        history = {}
        if include_history:
            from apps.examinations.gradebook_history import historical_gradebook_terms
            history = historical_gradebook_terms(assignments)
        def live_available(a):
            return a.class_obj.is_active and a.subject.is_active and (not a.class_arm_id or a.class_arm.is_active)
        assignments = [a for a in assignments if live_available(a) or history.get(a.pk)]
        unavailable = unavailable_score_entry_terms(assignments)
        payload = TeacherAssignmentListSerializer(assignments, many=True).data
        for row, assignment in zip(payload, assignments):
            row['unavailable_score_entry_term_ids'] = unavailable[assignment.pk]
            if include_history:
                row['historical_gradebook_term_ids'] = history.get(assignment.pk, [])
                row['historical_only'] = not live_available(assignment)
        return Response(payload, status=status.HTTP_200_OK)

    def get_queryset(self):
        user = self.request.user
        queryset = super().get_queryset()

        if user.is_superuser or has_any_role(user, {'ADMIN', 'SUPER_ADMIN'}):
            return queryset

        if has_role(user, 'STAFF'):
            if hasattr(user, 'staff_profile'):
                return queryset.filter(staff=user.staff_profile)
            return queryset.none()

        student_ids = set()
        if has_role(user, 'STUDENT') and hasattr(user, 'student_profile'):
            student_ids.add(user.student_profile.id)
        if has_role(user, 'PARENT'):
            student_ids.update(
                StudentGuardian.objects.filter(guardian=user).values_list('student_id', flat=True)
            )
        if not student_ids:
            return queryset.none()

        enrollments = StudentEnrollment.objects.filter(
            student_id__in=student_ids,
            status__in=[
                StudentEnrollment.EnrollmentStatus.ENROLLED,
                StudentEnrollment.EnrollmentStatus.REPEATING,
            ],
            academic_session_id=OuterRef('academic_session_id'),
            class_obj_id=OuterRef('class_obj_id'),
        ).filter(
            Q(class_arm__isnull=True) | Q(class_arm_id=OuterRef('class_arm_id'))
        )

        current_session_id = SchoolSettings.load().current_session_id
        if current_session_id:
            enrollments = enrollments.filter(academic_session_id=current_session_id)

        # Keep the assignment-to-enrolment scope in SQL. The previous Python
        # loop materialised every matching enrolment and generated a potentially
        # large OR expression for the assignment query.
        return queryset.filter(
            is_active=True
        ).filter(
            Exists(enrollments)
        )


    @action(detail=False, methods=['post'], url_path='bulk-create')
    def bulk_create(self, request):
        """Create a group of assignments in one atomic API request.

        The normal model save path is intentionally retained for every row so
        model validation and post-save audit/dashboard signals still run.
        """
        if not isinstance(request.data, list):
            raise ValidationError({'detail': 'Expected a JSON array of assignment objects.'})
        if not request.data:
            raise ValidationError({'detail': 'At least one assignment is required.'})
        if len(request.data) > 100:
            raise ValidationError({'detail': 'A maximum of 100 assignments can be created per request.'})

        serializers_to_save = []
        requested_keys = set()
        class_teacher_keys = set()

        # Catch duplicate combinations in the submitted batch before any writes.
        for index, payload in enumerate(request.data):
            if not isinstance(payload, dict):
                raise ValidationError({'index': index, 'detail': 'Each assignment must be an object.'})

            if payload.get('is_active', True):
                key = (
                    str(payload.get('staff', '')),
                    str(payload.get('academic_session', '')),
                    str(payload.get('class_obj', '')),
                    str(payload.get('class_arm') or ''),
                    str(payload.get('subject') or ''),
                    str(payload.get('assignment_type') or 'SUBJECT_TEACHER'),
                )
                if key in requested_keys:
                    raise ValidationError({
                        'index': index,
                        'detail': 'The batch contains the same active staff/class/arm/subject assignment more than once.',
                    })
                requested_keys.add(key)

                if payload.get('is_class_teacher'):
                    class_teacher_key = (
                        str(payload.get('academic_session', '')),
                        str(payload.get('class_obj', '')),
                        str(payload.get('class_arm') or ''),
                    )
                    if class_teacher_key in class_teacher_keys:
                        raise ValidationError({
                            'index': index,
                            'detail': 'The batch assigns more than one class teacher to the same class and arm.',
                        })
                    class_teacher_keys.add(class_teacher_key)

        # Validate every row before writing, then persist inside one transaction.
        for index, payload in enumerate(request.data):
            serializer = self.get_serializer(data=payload)
            try:
                serializer.is_valid(raise_exception=True)
            except ValidationError as exc:
                raise ValidationError({'index': index, 'errors': exc.detail}) from exc
            staff = serializer.validated_data.get('staff')
            if staff:
                assert_can_edit_user_profile(request.user, staff.user)
            serializers_to_save.append(serializer)

        with transaction.atomic():
            created = [serializer.save() for serializer in serializers_to_save]

        output = TeacherAssignmentSerializer(created, many=True, context=self.get_serializer_context())
        return Response(output.data, status=status.HTTP_201_CREATED)

    def perform_create(self, serializer):
        staff = serializer.validated_data.get('staff')
        if staff:
            assert_can_edit_user_profile(self.request.user, staff.user)
        serializer.save()

    def perform_update(self, serializer):
        staff = serializer.instance.staff
        assert_can_edit_user_profile(self.request.user, staff.user)
        serializer.save()

    def perform_destroy(self, instance):
        assert_can_edit_user_profile(self.request.user, instance.staff.user)
        super().perform_destroy(instance)
