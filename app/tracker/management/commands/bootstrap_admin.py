import logging
import os

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand

from tracker.diagnostics import log_event

logger = logging.getLogger("tracker")


class Command(BaseCommand):
    help = "Create an initial admin user from ADMIN_USERNAME/ADMIN_PASSWORD if none exist."

    def handle(self, *args, **options) -> None:
        username = os.environ.get("ADMIN_USERNAME", "").strip()
        password = os.environ.get("ADMIN_PASSWORD", "")
        email = os.environ.get("ADMIN_EMAIL", "").strip()
        if not username or not password:
            return
        user_model = get_user_model()
        if user_model.objects.filter(username=username).exists():
            return
        user_model.objects.create_superuser(username=username, email=email, password=password)
        log_event(logger, logging.INFO, "admin_bootstrapped")
        self.stdout.write(f"Bootstrapped admin user '{username}'.")
