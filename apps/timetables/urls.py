from django.urls import include, path
from rest_framework.routers import DefaultRouter
from .views import TimetableViewSet, TimetablePeriodViewSet, LessonRequirementViewSet, TimetableEntryViewSet, TeacherAvailabilityViewSet, TimetableNotificationViewSet

router = DefaultRouter()
router.register('timetables', TimetableViewSet, basename='timetable')
router.register('periods', TimetablePeriodViewSet, basename='timetable-period')
router.register('lesson-requirements', LessonRequirementViewSet, basename='lesson-requirement')
router.register('entries', TimetableEntryViewSet, basename='timetable-entry')
router.register('teacher-availability', TeacherAvailabilityViewSet, basename='teacher-availability')
router.register('notifications', TimetableNotificationViewSet, basename='timetable-notification')

app_name = 'timetables'
urlpatterns = [path('', include(router.urls))]
