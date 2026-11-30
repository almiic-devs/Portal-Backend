from rest_framework import viewsets, permissions, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.exceptions import MethodNotAllowed, ValidationError
from drf_spectacular.utils import OpenApiResponse, extend_schema
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.filters import SearchFilter, OrderingFilter
from django.db.models import Q
from django.db.models.deletion import ProtectedError


from apps.accounts.permissions import IsAdminOrSuperAdmin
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
    StaffProvisioningSerializer,
    StaffEmploymentSerializer,
    TeacherAssignmentSerializer,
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
            request.user.is_superuser or request.user.roles.filter(name__in=['ADMIN', 'SUPER_ADMIN']).exists()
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
    queryset = Staff.objects.select_related('user').prefetch_related(
        'employment_records__department', 'employment_records__designation',
        'teaching_assignments__academic_session', 'teaching_assignments__class_obj',
        'teaching_assignments__subject', 'qualifications', 'documents'
    ).all()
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
        user = self.request.user
        roles = getattr(user, 'roles', None)
        if getattr(user, 'is_superuser', False) or (roles and roles.filter(name__in=['ADMIN', 'SUPER_ADMIN']).exists()):
            return StaffSerializer
        return StaffReadSerializer

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset()
        if user.is_superuser or user.roles.filter(name__in=['ADMIN', 'SUPER_ADMIN']).exists():
            return qs.distinct()
        if user.roles.filter(name='STAFF').exists() and hasattr(user, 'staff_profile'):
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
        if user.is_superuser or user.roles.filter(name__in=['ADMIN', 'SUPER_ADMIN']).exists():
            return qs
        if user.roles.filter(name='STAFF').exists() and hasattr(user, 'staff_profile'):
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
        if user.is_superuser or user.roles.filter(name__in=['ADMIN', 'SUPER_ADMIN']).exists():
            return qs
        if user.roles.filter(name='STAFF').exists() and hasattr(user, 'staff_profile'):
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
        if user.is_superuser or user.roles.filter(name__in=['ADMIN', 'SUPER_ADMIN']).exists():
            return qs
        if user.roles.filter(name='STAFF').exists() and hasattr(user, 'staff_profile'):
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
    search_fields = ['staff__first_name', 'staff__last_name', 'class_obj__name', 'subject__name']
    ordering_fields = ['academic_session', 'class_obj__display_order']

    def get_queryset(self):
        user = self.request.user
        queryset = super().get_queryset()

        if user.is_superuser or user.roles.filter(name__in=['ADMIN', 'SUPER_ADMIN']).exists():
            return queryset

        if user.roles.filter(name='STAFF').exists():
            if hasattr(user, 'staff_profile'):
                return queryset.filter(staff=user.staff_profile)
            return queryset.none()

        student_ids = set()
        if user.roles.filter(name='STUDENT').exists() and hasattr(user, 'student_profile'):
            student_ids.add(user.student_profile.id)
        if user.roles.filter(name='PARENT').exists():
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
        )
        current_session_id = SchoolSettings.load().current_session_id
        if current_session_id:
            enrollments = enrollments.filter(academic_session_id=current_session_id)

        assignment_scope = Q(pk__in=[])
        for enrollment in enrollments.values('academic_session_id', 'class_obj_id', 'class_arm_id'):
            scope = Q(
                academic_session_id=enrollment['academic_session_id'],
                class_obj_id=enrollment['class_obj_id'],
            )
            if enrollment['class_arm_id']:
                scope &= Q(class_arm__isnull=True) | Q(class_arm_id=enrollment['class_arm_id'])
            else:
                scope &= Q(class_arm__isnull=True)
            assignment_scope |= scope

        return queryset.filter(is_active=True).filter(assignment_scope).distinct()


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
