from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tracker", "0002_alter_activitylog_event_type"),
    ]

    operations = [
        migrations.CreateModel(
            name="SyncLock",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("owner", models.CharField(blank=True, max_length=36)),
                ("expires_at", models.DateTimeField(blank=True, null=True)),
            ],
        ),
    ]
