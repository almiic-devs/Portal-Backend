from rest_framework.exceptions import PermissionDenied
from rest_framework_simplejwt.authentication import JWTAuthentication


class PasswordChangeRequiredJWTAuthentication(JWTAuthentication):
    """Block normal API use until an initial/reset password has been changed.

    The consolidated profile endpoint remains available so the frontend can
    route the user to the password-change screen after login or page refresh.
    """

    ALLOWED_PATH_SUFFIXES = (
        '/auth/login/',
        '/auth/change-password/',
        '/auth/logout/',
        '/auth/token/refresh/',
        '/auth/me/',
        '/profile/me/',
    )

    def authenticate(self, request):
        result = super().authenticate(request)
        if result is None:
            return None
        user, token = result
        if user.must_change_password and not any(
            request.path_info.endswith(suffix)
            for suffix in self.ALLOWED_PATH_SUFFIXES
        ):
            raise PermissionDenied(
                'You must change your temporary password before using the portal.'
            )
        return user, token
