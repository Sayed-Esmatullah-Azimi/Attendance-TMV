from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("attendance", "0028_device_connection_status"),
    ]

    operations = [
        migrations.CreateModel(
            name="DeviceAttendanceStatus",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("status", models.CharField(choices=[("completed", "Completed"), ("failed", "Failed")], max_length=20)),
                ("message", models.CharField(blank=True, max_length=255)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("device", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name="manual_attendance_status", to="attendance.device")),
            ],
        ),
    ]
