import os


def post_worker_init(worker):
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "afterwatcharr.settings")
    from tracker.scheduler import start_scheduler

    start_scheduler()
