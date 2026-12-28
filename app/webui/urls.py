from django.urls import path

from webui import views

app_name = "webui"

urlpatterns = [
    path("login/", views.login_view, name="login"),
    path("logout/", views.logout_view, name="logout"),
    path("", views.dashboard, name="dashboard"),
    path("movies/", views.movies_list, name="movies"),
    path("movies/<int:media_id>/", views.movie_detail, name="movie_detail"),
    path("series/", views.series_list, name="series"),
    path("series/<int:media_id>/", views.series_detail, name="series_detail"),
    path("users/", views.users_list, name="users"),
    path("users/<int:user_id>/update/", views.user_update, name="user_update"),
    path("history/", views.history_view, name="history"),
    path("history/activity/", views.activity_log, name="activity_log"),
    path("history/export/<str:fmt>/", views.export_history, name="export_history"),
    path("media/<int:media_id>/poster/", views.media_poster, name="media_poster"),
    path("settings/", views.settings_view, name="settings"),
    path("settings/sync/", views.trigger_sync, name="trigger_sync"),
    path("settings/sync/status/", views.sync_status, name="sync_status"),
    path("settings/test-emby/", views.test_emby, name="test_emby"),
    path("settings/arr/add/", views.arr_instance_save, name="arr_add"),
    path("settings/arr/<int:instance_id>/edit/", views.arr_instance_save, name="arr_edit"),
    path("settings/arr/<int:instance_id>/delete/", views.arr_instance_delete, name="arr_delete"),
    path("settings/arr/<int:instance_id>/test/", views.arr_instance_test, name="arr_test"),
]
