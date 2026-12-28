import json

from django.core.management.base import BaseCommand

from tracker.services import run_sync_all


class Command(BaseCommand):
    help = "Run full Emby + *arr backfill, relink unmatched watches, and apply managed tags."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--triggered-by",
            default="cli",
            help="Label stored on the SyncRun record (default: cli).",
        )

    def handle(self, *args, **options) -> None:
        run = run_sync_all(triggered_by=options["triggered_by"])
        if run is None:
            self.stdout.write("A sync is already running.")
            return
        self.stdout.write(json.dumps({"status": run.status, "summary": run.summary}, indent=2))
        if run.status != "completed":
            raise SystemExit(1)
