from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('attendance', '0013_device_finger_slot_map'),
    ]

    operations = [
        migrations.AddField(
            model_name='device',
            name='remote_enrollment_enabled',
            field=models.BooleanField(default=True, verbose_name='Enable Remote Fingerprint Enrollment'),
        ),
    ]
