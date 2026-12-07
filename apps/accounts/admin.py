from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin

from .models import IdentitySequence, IdentitySettings, User, Role, UserRole


class UserRoleInline(admin.TabularInline):
    model = UserRole
    extra = 1


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    inlines = [UserRoleInline]
    list_display = (
        'login_id', 'phone_number', 'email', 'first_name', 'last_name',
        'is_active', 'is_staff', 'is_verified', 'created_at',
    )
    list_filter = ('is_active', 'is_staff', 'is_superuser', 'is_verified', 'roles')
    search_fields = ('login_id', 'phone_number', 'email', 'first_name', 'last_name', 'username')
    ordering = ('-created_at',)

    fieldsets = (
        ('Authentication Identifiers', {'fields': ('login_id', 'phone_number', 'email', 'password')}),
        ('Personal Info', {'fields': ('first_name', 'last_name', 'username')}),
        ('Status & Permissions', {
            'fields': (
                'is_active', 'is_staff', 'is_superuser', 'is_verified',
                'must_change_password', 'groups', 'user_permissions',
            )
        }),
        ('Important Dates', {'fields': ('last_login', 'date_joined', 'created_at', 'updated_at')}),
    )
    readonly_fields = ('id', 'created_at', 'updated_at', 'last_login', 'date_joined')


@admin.register(Role)
class RoleAdmin(admin.ModelAdmin):
    list_display = ('name', 'description', 'created_at')
    search_fields = ('name', 'description')
    ordering = ('name',)
    readonly_fields = ('id', 'created_at', 'updated_at')


@admin.register(UserRole)
class UserRoleAdmin(admin.ModelAdmin):
    list_display = ('user', 'role', 'created_at')
    list_filter = ('role',)
    search_fields = ('user__login_id', 'user__phone_number', 'user__email', 'role__name')
    readonly_fields = ('id', 'created_at', 'updated_at')


@admin.register(IdentitySettings)
class IdentitySettingsAdmin(admin.ModelAdmin):
    list_display = (
        'id', 'student_prefix', 'staff_prefix',
        'admin_prefix', 'super_admin_prefix', 'updated_at',
    )
    readonly_fields = ('id', 'updated_at')

    def has_add_permission(self, request):
        return not IdentitySettings.objects.filter(pk=1).exists()

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(IdentitySequence)
class IdentitySequenceAdmin(admin.ModelAdmin):
    list_display = ('role_name', 'prefix', 'year', 'next_value', 'updated_at')
    list_filter = ('role_name', 'year', 'prefix')
    search_fields = ('prefix', 'role_name')
    readonly_fields = ('id', 'created_at', 'updated_at')
