from apps.accounts.role_utils import has_role, has_any_role
from rest_framework import permissions

class IsAdminPortalUser(permissions.BasePermission):
    """
    Allows access strictly to SUPER_ADMIN, ADMIN, or Django superusers.
    """
    message = "You do not have administrator permissions to access this resource."

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if user.is_superuser:
            return True
        return has_any_role(user, {'SUPER_ADMIN', 'ADMIN'})


class IsStaffPortalUser(permissions.BasePermission):
    """
    Allows access to authenticated users with the STAFF role and an attached staff_profile.
    """
    message = "A valid staff profile is required to access this endpoint."

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        return (
            has_role(user, 'STAFF')
            and hasattr(user, 'staff_profile')
            and user.staff_profile is not None
        )


class IsStudentPortalUser(permissions.BasePermission):
    """
    Allows access to authenticated users with the STUDENT role and an attached student_profile.
    """
    message = "A valid student profile is required to access this endpoint."

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        return (
            has_role(user, 'STUDENT')
            and hasattr(user, 'student_profile')
            and user.student_profile is not None
        )

class IsParentPortalUser(permissions.BasePermission):
    """
    Allows access only to authenticated users with the PARENT role.
    """
    message = "A valid parent/guardian account is required to access this endpoint."

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        return has_role(user, 'PARENT')