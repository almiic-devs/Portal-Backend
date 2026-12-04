from django.contrib import admin
from .models import Timetable, TimetablePeriod, LessonRequirement, TimetableEntry, TeacherAvailability


class TimetablePeriodInline(admin.TabularInline):
    model = TimetablePeriod
    extra = 0


@admin.register(Timetable)
class TimetableAdmin(admin.ModelAdmin):
    list_display = ('name', 'session', 'term', 'version', 'status', 'created_at')
    list_filter = ('status', 'session', 'term')
    search_fields = ('name', 'session__name')
    inlines = [TimetablePeriodInline]


@admin.register(LessonRequirement)
class LessonRequirementAdmin(admin.ModelAdmin):
    list_display = ('timetable', 'teacher_assignment', 'lessons_per_week', 'consecutive_periods', 'is_active')
    list_filter = ('timetable', 'is_active')


@admin.register(TimetableEntry)
class TimetableEntryAdmin(admin.ModelAdmin):
    list_display = ('requirement', 'period')
    list_filter = ('period__timetable', 'period__day_of_week')


@admin.register(TeacherAvailability)
class TeacherAvailabilityAdmin(admin.ModelAdmin):
    list_display = ('timetable', 'staff', 'day_of_week', 'start_time', 'end_time', 'is_available')
    list_filter = ('timetable', 'day_of_week', 'is_available')
    search_fields = ('staff__first_name', 'staff__last_name', 'staff__user__login_id')
