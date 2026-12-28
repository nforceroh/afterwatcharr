from django.urls import path

from tracker import views

app_name = "tracker"

urlpatterns = [
    path("healthz/", views.healthz, name="healthz"),
    path("webhooks/emby/", views.emby_webhook, name="emby_webhook"),
]
