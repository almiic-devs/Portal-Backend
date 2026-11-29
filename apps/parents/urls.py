from rest_framework.routers import DefaultRouter
from .views import ParentRelationshipViewSet, ParentViewSet

router = DefaultRouter()
# Register fixed routes before the parent UUID detail route.
router.register(r'relationships', ParentRelationshipViewSet, basename='parent-relationship')
router.register(r'', ParentViewSet, basename='parent')

app_name = 'parents'
urlpatterns = router.urls
