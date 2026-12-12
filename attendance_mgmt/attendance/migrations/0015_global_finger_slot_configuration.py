from django.db import migrations, models


def preserve_device_modes(apps, schema_editor):
    Device = apps.get_model("attendance", "Device")
    Device.objects.using(schema_editor.connection.alias).exclude(finger_slot_map={}).update(use_global_finger_slots=False)


class Migration(migrations.Migration):
    dependencies = [("attendance", "0014_device_remote_enrollment_enabled")]

    operations = [
        migrations.CreateModel(
            name="GlobalFingerSlotConfiguration",
            fields=[
                ("id", models.PositiveSmallIntegerField(default=1, editable=False, primary_key=True, serialize=False)),
                ("slots", models.JSONField(blank=True, default=dict)),
            ],
            options={
                "verbose_name": "Global finger-slot configuration",
                "verbose_name_plural": "Global finger-slot configuration",
                "constraints": [models.CheckConstraint(condition=models.Q(id=1), name="single_global_finger_slot_config")],
            },
        ),
        migrations.AddField(
            model_name="device",
            name="use_global_finger_slots",
            field=models.BooleanField(default=True, verbose_name="Use Global Finger-slot Configuration"),
        ),
        migrations.RunPython(preserve_device_modes, migrations.RunPython.noop),
    ]
