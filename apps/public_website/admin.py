from django.contrib import admin

from .models import ContactEnquiry


@admin.register(ContactEnquiry)
class ContactEnquiryAdmin(admin.ModelAdmin):
    list_display = ('reference', 'subject', 'topic', 'full_name', 'status', 'notification_status', 'created_at')
    list_filter = ('status', 'topic', 'notification_status', 'created_at')
    search_fields = ('reference', 'subject', 'full_name', 'email', 'phone')
    ordering = ('-created_at',)
    list_per_page = 25
    readonly_fields = (
        'reference', 'request_id', 'full_name', 'email', 'phone', 'topic', 'subject',
        'message', 'consent_at', 'notification_status', 'notified_at',
        'created_at', 'updated_at', 'updated_by',
    )
    fieldsets = (
        ('Enquiry', {'fields': ('reference', 'created_at', 'topic', 'subject', 'message')}),
        ('Contact details', {'fields': ('full_name', 'email', 'phone', 'consent_at')}),
        ('Office handling', {'fields': ('status', 'internal_notes', 'updated_by', 'updated_at')}),
        ('Delivery diagnostics', {'fields': ('notification_status', 'notified_at', 'request_id')}),
    )

    def has_add_permission(self, request):
        return False

    def save_model(self, request, obj, form, change):
        obj.updated_by = request.user
        super().save_model(request, obj, form, change)


from .models import EmploymentApplication


@admin.register(EmploymentApplication)
class EmploymentApplicationAdmin(admin.ModelAdmin):
    """Read-only emergency inbox. Decisions go through the audited recruitment API."""
    list_display = ('reference', 'first_name', 'last_name', 'position', 'status', 'created_at')
    list_filter = ('status', 'area', 'created_at')
    search_fields = ('reference', 'first_name', 'last_name', 'email', 'position')
    exclude = ('request_id', 'submission_digest')
    readonly_fields = tuple(
        field.name for field in EmploymentApplication._meta.fields
        if field.name not in ('request_id', 'submission_digest')
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
