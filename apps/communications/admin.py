from django.contrib import admin
from .models import Notification, NotificationBroadcast, PushSubscription, NotificationPreference, NotificationDelivery, PortalAnnouncementBanner, PortalAnnouncementResponse

admin.site.register(Notification)
admin.site.register(NotificationBroadcast)
admin.site.register(PushSubscription)
admin.site.register(NotificationPreference)
admin.site.register(NotificationDelivery)

admin.site.register(PortalAnnouncementBanner)
admin.site.register(PortalAnnouncementResponse)
