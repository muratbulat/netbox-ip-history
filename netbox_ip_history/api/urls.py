from django.urls import path
from netbox.api.routers import NetBoxRouter

from . import views

router = NetBoxRouter()
router.register("sources", views.ImportSourceViewSet)
router.register("import-jobs", views.ImportJobViewSet)
router.register("events", views.HistoricalIPEventViewSet)
router.register("assets", views.HistoricalAssetViewSet)

urlpatterns = [
    path("timeline/", views.TimelineView.as_view(), name="timeline"),
    path("compare/", views.CompareView.as_view(), name="compare"),
    path("ownership/", views.OwnershipView.as_view(), name="ownership"),
    path("asset-lookup/", views.AssetLookupView.as_view(), name="asset-lookup"),
    path("recovery/", views.RecoveryView.as_view(), name="recovery"),
    *router.urls,
]
