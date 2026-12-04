from rest_framework.permissions import BasePermission, SAFE_METHODS
from apps.accounts.role_utils import has_any_role


class TimetableAdminOrReadOnly(BasePermission):
    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.method in SAFE_METHODS:
            return True
        return request.user.is_superuser or has_any_role(request.user, {'ADMIN', 'SUPER_ADMIN'})
