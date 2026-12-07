from rest_framework import status, generics
from rest_framework.exceptions import NotFound, ValidationError
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils.crypto import get_random_string
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import AllowAny, IsAuthenticated
from drf_spectacular.utils import extend_schema
from .serializers import (
    LoginSerializer,
    LogoutSerializer,
    UserSerializer,
    ChangePasswordSerializer,
    AccountProvisioningSerializer,
    IdentitySettingsSerializer
)

from .permissions import IsAdminOrSuperAdmin
from .models import IdentitySettings
from .profile_permissions import assert_can_edit_user_profile
from .throttles import LoginRateThrottle


class LoginView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [LoginRateThrottle]
    serializer_class = LoginSerializer

    @extend_schema(
        summary="User Login",
        description="Authenticate using login_id (students/staff), phone number (parents), or email address. Returns JWT access/refresh tokens and user profile.",
        responses={200: UserSerializer}
    )
    def post(self, request):
        serializer = self.serializer_class(data=request.data, context={'request': request})
        if serializer.is_valid():
            user = serializer.validated_data['user']
            tokens = serializer.validated_data['tokens']
            user_data = UserSerializer(user).data
            return Response({
                "success": True,
                "message": "Login successful.",
                "data": {
                    "user": user_data,
                    "tokens": tokens
                }
            }, status=status.HTTP_200_OK)
        return Response({
            "success": False,
            "message": "Validation error.",
            "errors": serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)


class LogoutView(APIView):
    permission_classes = [IsAuthenticated]
    serializer_class = LogoutSerializer

    @extend_schema(
        summary="User Logout",
        description="Blacklists the provided refresh token to terminate the session.",
        responses={200: {"description": "Successfully logged out."}}
    )
    def post(self, request):
        serializer = self.serializer_class(
            data=request.data,
            context={'request': request},
        )
        if serializer.is_valid():
            serializer.save()
            return Response({
                "success": True,
                "message": "Successfully logged out.",
                "data": None
            }, status=status.HTTP_200_OK)
        return Response({
            "success": False,
            "message": "Invalid token.",
            "errors": serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)


class UserProfileView(generics.RetrieveAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = UserSerializer

    @extend_schema(
        summary="Get Current User Profile",
        description="Retrieves the authenticated user's profile details and assigned roles."
    )
    def get(self, request, *args, **kwargs):
        serializer = self.get_serializer(request.user)
        return Response({
            "success": True,
            "message": "User profile retrieved successfully.",
            "data": serializer.data
        }, status=status.HTTP_200_OK)


class ChangePasswordView(APIView):
    permission_classes = [IsAuthenticated]
    serializer_class = ChangePasswordSerializer

    @extend_schema(
        summary="Change Password",
        description="Allows an authenticated user to change their password securely."
    )
    def post(self, request):
        serializer = self.serializer_class(data=request.data, context={'request': request})
        if serializer.is_valid():
            serializer.save()
            return Response({
                "success": True,
                "message": "Password changed successfully.",
                "data": None
            }, status=status.HTTP_200_OK)
        return Response({
            "success": False,
            "message": "Password change failed.",
            "errors": serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)



class AccountProvisioningView(APIView):
    permission_classes = [IsAuthenticated, IsAdminOrSuperAdmin]
    serializer_class = AccountProvisioningSerializer

    @extend_schema(
        summary="Provision User Account",
        description="Admin-only endpoint for generic administrator accounts with auto-generated credentials. Parent, student and staff accounts must use their profile-specific provisioning endpoints.",
        responses={201: UserSerializer}
    )
    def post(self, request):
        serializer = self.serializer_class(
            data=request.data,
            context={'request': request},
        )
        if serializer.is_valid():
            user, temp_password = serializer.save()
            user_data = UserSerializer(user).data
            return Response({
                "success": True,
                "message": f"Account successfully provisioned for {user.first_name} {user.last_name}.",
                "data": {
                    "user": user_data,
                    "temporary_password": temp_password
                }
            }, status=status.HTTP_201_CREATED)
        return Response({
            "success": False,
            "message": "Provisioning failed.",
            "errors": serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)

class AdminSetPasswordView(APIView):
    """Allow an administrator to set/reset another user's password."""
    permission_classes = [IsAuthenticated, IsAdminOrSuperAdmin]

    @transaction.atomic
    def post(self, request, pk):
        User = get_user_model()
        try:
            target = User.objects.select_for_update().get(pk=pk)
        except User.DoesNotExist as exc:
            raise NotFound('The selected user account was not found.') from exc

        assert_can_edit_user_profile(request.user, target)
        supplied_password = request.data.get('new_password')
        if supplied_password is not None and not isinstance(supplied_password, str):
            raise ValidationError({'new_password': 'Password must be text.'})

        if supplied_password:
            try:
                validate_password(supplied_password, user=target)
            except DjangoValidationError as exc:
                raise ValidationError({'new_password': exc.messages}) from exc
            new_password = supplied_password
        else:
            new_password = get_random_string(length=18)

        target.set_password(new_password)
        target.must_change_password = True
        target.save(update_fields=['password', 'must_change_password', 'updated_at'])

        try:
            from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
            for outstanding in OutstandingToken.objects.filter(user=target):
                BlacklistedToken.objects.get_or_create(token=outstanding)
        except Exception:
            # Token blacklist is optional in installations that have not enabled it.
            pass

        return Response({
            'success': True,
            'message': 'Password reset successfully. The user must change it at next sign-in.',
            'data': {
                'user_id': str(target.pk),
                'temporary_password': new_password,
                'must_change_password': True,
            },
        }, status=status.HTTP_200_OK)


class IdentitySettingsView(APIView):
    """Admin endpoint for configuring generated account ID prefixes."""
    permission_classes = [IsAuthenticated, IsAdminOrSuperAdmin]

    @extend_schema(
        summary='Retrieve account ID settings',
        description='Returns the configurable prefixes used for generated student, staff and administrator IDs.',
        responses={200: IdentitySettingsSerializer},
    )
    def get(self, request):
        settings_obj = IdentitySettings.get_solo()
        return Response({
            'success': True,
            'data': IdentitySettingsSerializer(settings_obj).data,
        }, status=status.HTTP_200_OK)

    @transaction.atomic
    @extend_schema(
        summary='Update account ID settings',
        description='Updates role-based ID prefixes. Existing login IDs are never changed.',
        request=IdentitySettingsSerializer,
        responses={200: IdentitySettingsSerializer},
    )
    def patch(self, request):
        settings_obj = IdentitySettings.objects.select_for_update().get(pk=1)
        serializer = IdentitySettingsSerializer(
            settings_obj,
            data=request.data,
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response({
            'success': True,
            'message': 'Account ID settings updated. Existing account IDs were not changed.',
            'data': serializer.data,
        }, status=status.HTTP_200_OK)
