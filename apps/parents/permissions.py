from rest_framework.permissions import BasePermission, SAFE_METHODS


class IsParentManagementOrOwnRelationship(BasePermission):
    """Admins manage all guardian links; a parent may only read their own links."""

    message = 'You do not have permission to manage these parent/guardian relationships.'

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if user.is_superuser or user.roles.filter(name__in=('ADMIN', 'SUPER_ADMIN')).exists():
            return True
        return (
            request.method in SAFE_METHODS
            and user.roles.filter(name='PARENT').exists()
        )

    def has_object_permission(self, request, view, obj):
        user = request.user
        if user.is_superuser or user.roles.filter(name__in=('ADMIN', 'SUPER_ADMIN')).exists():
            return True
        return request.method in SAFE_METHODS and obj.guardian_id == user.pk
