from django.contrib import admin

from tracker.models import (
    ActivityLog,
    AppSettings,
    ArrInstance,
    ArrLibraryLink,
    EmbyUser,
    Episode,
    MediaItem,
    SyncRun,
    WatchRecord,
)

admin.site.register(AppSettings)
admin.site.register(ArrInstance)
admin.site.register(EmbyUser)
admin.site.register(MediaItem)
admin.site.register(Episode)
admin.site.register(ArrLibraryLink)
admin.site.register(WatchRecord)
admin.site.register(ActivityLog)
admin.site.register(SyncRun)
