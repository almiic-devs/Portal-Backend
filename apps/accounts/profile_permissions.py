from rest_framework.exceptions import PermissionDenied


def is_super_admin_account(user):
    return bool(user and (
        getattr(user, 'is_superuser', False)
        or user.roles.filter(name='SUPER_ADMIN').exists()
    ))


def assert_can_edit_user_profile(actor, target_user):
    """Enforce the account hierarchy across generic and specialised profiles."""
    if is_super_admin_account(target_user) and not is_super_admin_account(actor):
        raise PermissionDenied('An ADMIN account cannot edit a SUPER_ADMIN profile.')
