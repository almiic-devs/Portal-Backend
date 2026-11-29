# apps/students/views.py
from rest_framework import viewsets, permissions, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.exceptions import MethodNotAllowed
from drf_spectacular.utils import extend_schema
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.filters import SearchFilter, OrderingFilter

from apps.accounts.permissions import IsAdminOrSuperAdmin
from apps.accounts.profile_permissions import assert_can_edit_user_profile
from .models import Student, StudentGuardian, StudentEnrollment, StudentDocument
from .serializers import (
    StudentSerializer,
    StudentReadSerializer,
    StudentProvisioningSerializer,
    StudentDocumentSerializer,
    StudentPromotionSerializer,
    StudentGuardianManagementSerializer,
    StudentEnrollmentManagementSerializer
)
from .filters import StudentFilter
from .permissions import (
    IsStudentAdminOrAuthorizedStaff,
    get_staff_authorized_student_queryset,
)

class StudentViewSet(viewsets.ModelViewSet):
    queryset = Student.objects.select_related('user').prefetch_related(
        'guardians__guardian', 'enrollments__academic_session',
        'enrollments__class_obj', 'enrollments__class_arm', 'documents'
    ).all()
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
        user = self.request.user
        roles = getattr(user, 'roles', None)
        if getattr(user, 'is_superuser', False) or (roles and roles.filter(name__in=['ADMIN', 'SUPER_ADMIN']).exists()):
            return StudentSerializer
        return StudentReadSerializer


    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset()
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
            return Response({
                "success": True,
                "message": f"Student provisioned successfully with admission number {student.user.login_id}.",
                "data": {
                    "student": student_data,
                    "temporary_password": temp_password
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
            for student in serializer.validated_data.get('student_ids', []):
                assert_can_edit_user_profile(request.user, student.user)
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
    permission_classes = [permissions.IsAuthenticated, IsStudentAdminOrAuthorizedStaff]

    def get_queryset(self):
        user = self.request.user
        queryset = super().get_queryset()
        student_id = self.request.query_params.get('student')
        session_id = self.request.query_params.get('academic_session')
        if student_id:
            queryset = queryset.filter(student_id=student_id)
        if session_id:
            queryset = queryset.filter(academic_session_id=session_id)
        if user.is_superuser or user.roles.filter(name__in=['ADMIN', 'SUPER_ADMIN']).exists():
            return queryset
        if user.roles.filter(name='STAFF').exists():
            return queryset.filter(student__in=get_staff_authorized_student_queryset(user))
        if user.roles.filter(name='STUDENT').exists() and hasattr(user, 'student_profile'):
            return queryset.filter(student=user.student_profile)
        if user.roles.filter(name='PARENT').exists():
            return queryset.filter(student__guardians__guardian=user)
        return queryset.none()

    def perform_create(self, serializer):
        assert_can_edit_user_profile(self.request.user, serializer.validated_data['student'].user)
        serializer.save()

    def perform_update(self, serializer):
        student = serializer.validated_data.get('student', serializer.instance.student)
        assert_can_edit_user_profile(self.request.user, student.user)
        serializer.save()

    def destroy(self, request, *args, **kwargs):
        self.get_object()
        return Response(
            {'detail': 'Enrollment history cannot be deleted. Update its status or create a new session enrollment.'},
            status=status.HTTP_409_CONFLICT,
        )
