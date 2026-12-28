import pytest


@pytest.fixture(autouse=True)
def _use_simple_staticfiles_storage(settings):
    """Avoid requiring collectstatic before running pytest with DEBUG=False."""
    settings.STORAGES = {
        **settings.STORAGES,
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }
