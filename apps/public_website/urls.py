from django.urls import include, path
from rest_framework.routers import SimpleRouter

from .views import AdminContactEnquiryViewSet, ContactSubmissionView
from .recruitment import AdminApplicationViewSet, ApplicationSubmissionView

router = SimpleRouter()
router.register('admin/enquiries', AdminContactEnquiryViewSet, basename='website-enquiry')

router.register('admin/applications', AdminApplicationViewSet, basename='website-application')

urlpatterns = [
    path('careers/apply/', ApplicationSubmissionView.as_view(), name='website-career-apply'),
    path('contact/', ContactSubmissionView.as_view(), name='website-contact-submit'),
    path('', include(router.urls)),
]
