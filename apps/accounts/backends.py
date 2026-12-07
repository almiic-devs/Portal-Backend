# apps/accounts/backends.py
from django.contrib.auth.backends import ModelBackend
from django.contrib.auth import get_user_model
from .phone_numbers import normalize_phone_number, PhoneNumberFormatError


User = get_user_model()


class MultiTypeAuthBackend(ModelBackend):
    """
    Role-aware authentication:
    - Email for accounts entering an email address
    - Parent phone number for accounts with the PARENT role
    - Generated login_id for students and staff
    """
    def authenticate(self, request, username=None, password=None, **kwargs):
        if username is None:
            username = kwargs.get(User.USERNAME_FIELD)
        
        if not username or not password:
            return None

        user = None

        if '@' in username:
            user = User.objects.filter(email__iexact=username).first()
        else:
            # Parent phone numbers are checked before generated login IDs.
            # Existing student/staff login IDs continue to work unchanged.
            try:
                normalized_phone = normalize_phone_number(username)
            except PhoneNumberFormatError:
                normalized_phone = None

            if normalized_phone:
                user = User.objects.filter(
                    phone_number=normalized_phone,
                    roles__name='PARENT',
                ).distinct().first()

            if user is None:
                user = User.objects.filter(login_id__iexact=username).first()

        if user is None:
            # Run the default password hasher once to mitigate timing attacks.
            User().set_password(password)
            return None

        # Verify password and check if the user is active/can authenticate
        if user.check_password(password) and self.user_can_authenticate(user):
            return user
            
        return None