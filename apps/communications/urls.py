from django.urls import include, path
from rest_framework.routers import DefaultRouter
from .views import NotificationViewSet, PushSubscriptionViewSet, NotificationPreferenceViewSet, PushConfigurationView, NotificationBroadcastViewSet, PortalAnnouncementBannerViewSet

from .mail_views import SchoolMailboxViewSet
from .email_views import SchoolEmailViewSet

router = DefaultRouter()
router.register('notifications', NotificationViewSet, basename='portal-notification')
router.register('push-subscriptions', PushSubscriptionViewSet, basename='push-subscription')
router.register('preferences', NotificationPreferenceViewSet, basename='notification-preference')
router.register('push-config', PushConfigurationView, basename='push-config')
router.register('broadcasts', NotificationBroadcastViewSet, basename='notification-broadcast')
router.register('portal-announcements', PortalAnnouncementBannerViewSet, basename='portal-announcement-banner')

router.register('mailboxes', SchoolMailboxViewSet, basename='school-mailbox')

router.register('email-messages', SchoolEmailViewSet, basename='school-email')

urlpatterns = [path('', include(router.urls))]
