from django.contrib.auth import get_user_model
from django.db.models import Prefetch
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.response import Response
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema, OpenApiResponse

from apps.accounts.permissions import IsAdminOrSuperAdmin
from apps.accounts.profile_permissions import assert_can_edit_user_profile
from apps.students.models import StudentGuardian
from .filters import ParentFilter
from .permissions import IsParentManagementOrOwnRelationship
from .serializers import (
    ParentDetailSerializer,
    ParentListSerializer,
    ParentProvisionSerializer,
    ParentRelationshipSerializer,
    ParentUpdateSerializer,
    ParentWardInputSerializer,
    ParentWardSerializer,
)

User = get_user_model()


class ParentViewSet(viewsets.ModelViewSet):
    """Administrative directory and lifecycle management for PARENT accounts.

    A parent is an existing accounts.User with the PARENT role. Ward relationships
    are stored in students.StudentGuardian; this API deliberately does not create
    a duplicate Parent identity table.
    """
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]
    http_method_names = ['get', 'post', 'patch', 'put', 'delete', 'head', 'options']
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_class = ParentFilter
    search_fields = [
        'first_name', 'last_name', 'phone_number', 'email',
        'wards__student__first_name', 'wards__student__last_name',
        'wards__student__user__login_id',
    ]
    ordering_fields = ['first_name', 'last_name', 'phone_number', 'email', 'date_joined', 'last_login', 'created_at']
    ordering = ['last_name', 'first_name']

    def get_queryset(self):
        return (
            User.objects.filter(roles__name='PARENT')
            .prefetch_related(
                'roles',
                Prefetch(
                    'wards',
                    queryset=StudentGuardian.objects.select_related('student__user').order_by(
                        'student__last_name', 'student__first_name'
                    ),
                ),
            )
            .distinct()
        )

    def get_serializer_class(self):
        if self.action in ('create', 'provision'):
            return ParentProvisionSerializer
        if self.action in ('update', 'partial_update'):
            return ParentUpdateSerializer
        if self.action == 'list':
            return ParentListSerializer
        return ParentDetailSerializer

    def _provision(self, request):
        serializer = ParentProvisionSerializer(
            data=request.data,
            context={'request': request},
        )
        serializer.is_valid(raise_exception=True)
        parent, temporary_password, account_created = serializer.save()
        parent_data = ParentDetailSerializer(
            self.get_queryset().get(pk=parent.pk),
            context={'request': request},
        ).data
        return Response(
            {
                'success': True,
                'message': (
                    'Parent account created successfully.' if account_created
                    else 'Existing account linked to the PARENT role successfully.'
                ),
                'data': {
                    'parent': parent_data,
                    'temporary_password': temporary_password,
                    'account_created': account_created,
                },
            },
            status=status.HTTP_201_CREATED if account_created else status.HTTP_200_OK,
        )

    @extend_schema(
        summary='Provision a parent/guardian account',
        description=(
            'Creates a PARENT account and optionally links students in one atomic operation. '
            'To avoid duplicate identities, an existing account must be explicitly selected '
            'with existing_user_id before the PARENT role is added.'
        ),
        request=ParentProvisionSerializer,
        responses={201: OpenApiResponse(description='Parent account provisioned.'), 400: OpenApiResponse(description='Validation errors.')},
        tags=['Parents & Guardians'],
    )
    def create(self, request, *args, **kwargs):
        return self._provision(request)

    @extend_schema(
        summary='Provision a parent/guardian account',
        request=ParentProvisionSerializer,
        responses={201: OpenApiResponse(description='Parent account provisioned.')},
        tags=['Parents & Guardians'],
    )
    @action(detail=False, methods=['post'], url_path='provision')
    def provision(self, request):
        return self._provision(request)

    def perform_update(self, serializer):
        assert_can_edit_user_profile(self.request.user, serializer.instance)
        serializer.save()

    @extend_schema(
        summary='List students linked to a parent',
        responses={200: ParentWardSerializer(many=True)},
        tags=['Parents & Guardians'],
    )
    @action(detail=True, methods=['get'], url_path='wards')
    def wards(self, request, pk=None):
        parent = self.get_object()
        links = StudentGuardian.objects.filter(guardian=parent).select_related('student__user').order_by(
            'student__last_name', 'student__first_name'
        )
        return Response({
            'success': True,
            'count': links.count(),
            'data': ParentWardSerializer(links, many=True, context={'request': request}).data,
        })

    @extend_schema(
        summary='Link a student to a parent',
        request=ParentWardInputSerializer,
        responses={201: OpenApiResponse(description='Relationship created in the data envelope.')},
        tags=['Parents & Guardians'],
    )
    @action(detail=True, methods=['post'], url_path='link-student')
    def link_student(self, request, pk=None):
        parent = self.get_object()
        payload = request.data.copy()
        payload['guardian_id'] = str(parent.pk)
        serializer = ParentRelationshipSerializer(data=payload, context={'request': request})
        serializer.is_valid(raise_exception=True)
        link = serializer.save()
        return Response({
            'success': True,
            'message': 'Student linked to parent successfully.',
            'data': ParentRelationshipSerializer(link, context={'request': request}).data,
        }, status=status.HTTP_201_CREATED)

    def destroy(self, request, *args, **kwargs):
        self.get_object()
        return Response(
            {
                'success': False,
                'message': 'Parent accounts cannot be permanently deleted because guardian and student history must be preserved. Set is_active=false to disable portal access.',
            },
            status=status.HTTP_409_CONFLICT,
        )


class ParentRelationshipViewSet(viewsets.ModelViewSet):
    """Manage StudentGuardian links, with parent self-read restricted to own links."""
    serializer_class = ParentRelationshipSerializer
    permission_classes = [permissions.IsAuthenticated, IsParentManagementOrOwnRelationship]
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = [
        'guardian__first_name', 'guardian__last_name', 'guardian__email',
        'student__first_name', 'student__last_name', 'student__user__login_id',
    ]
    ordering_fields = ['created_at', 'relationship_type', 'student__last_name']
    ordering = ['student__last_name', 'student__first_name']

    def get_queryset(self):
        user = self.request.user
        queryset = StudentGuardian.objects.select_related(
            'guardian', 'student__user'
        ).prefetch_related('guardian__roles').all()
        parent_id = self.request.query_params.get('parent') or self.request.query_params.get('guardian')
        student_id = self.request.query_params.get('student')
        relationship_type = self.request.query_params.get('relationship_type')
        if parent_id:
            queryset = queryset.filter(guardian_id=parent_id)
        if student_id:
            queryset = queryset.filter(student_id=student_id)
        if relationship_type:
            queryset = queryset.filter(relationship_type=relationship_type)
        for field in ('is_primary', 'is_emergency_contact', 'can_collect_student', 'receives_notifications'):
            value = self.request.query_params.get(field)
            if value in ('true', 'false'):
                queryset = queryset.filter(**{field: value == 'true'})

        if user.is_superuser or user.roles.filter(name__in=('ADMIN', 'SUPER_ADMIN')).exists():
            return queryset
        if user.roles.filter(name='PARENT').exists():
            return queryset.filter(guardian=user)
        return queryset.none()

    def perform_destroy(self, instance):
        # Preserve the same SUPER_ADMIN protection used by profile updates.
        assert_can_edit_user_profile(self.request.user, instance.guardian)
        # Relationship removal is supported; the audit middleware records the action.
        instance.delete()
