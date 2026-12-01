from django.urls import path
from rest_framework_simplejwt.views import TokenRefreshView
from .directory import UserDirectoryListView, UserDirectoryDetailView
from .identity_views import RoleCatalogView, UserRoleManagementView, UserRoleRemovalView
from .identity_settings_api import IdentitySettingsView
from .views import (
    AccountProvisioningView,
    LoginView,
    LogoutView,
    UserProfileView,
    ChangePasswordView,
    AdminSetPasswordView,
)

app_name = 'accounts'


urlpatterns = [
    path('login/', LoginView.as_view(), name='login'),
    path('logout/', LogoutView.as_view(), name='logout'),
    path('token/refresh/', TokenRefreshView.as_view(), name='token_refresh'),
    path('me/', UserProfileView.as_view(), name='user_profile'),
    path('identity-settings/', IdentitySettingsView.as_view(), name='identity_settings'),
    path('change-password/', ChangePasswordView.as_view(), name='change_password'),
    path('provision/', AccountProvisioningView.as_view(), name='provision_account'),
    path('roles/', RoleCatalogView.as_view(), name='role_catalog'),
    path('users/', UserDirectoryListView.as_view(), name='user_directory'),
    path('users/<uuid:pk>/roles/', UserRoleManagementView.as_view(), name='user_role_management'),
    path('users/<uuid:pk>/roles/<str:role_name>/', UserRoleRemovalView.as_view(), name='user_role_removal'),
    path('users/<uuid:pk>/password/', AdminSetPasswordView.as_view(), name='admin_set_user_password'),
    path('users/<uuid:pk>/', UserDirectoryDetailView.as_view(), name='user_directory_detail'),
]