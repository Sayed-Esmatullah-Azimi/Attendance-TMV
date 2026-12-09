import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError


def normalize_empty_pins(apps, schema_editor):
    enrollment = apps.get_model("attendance", "DeviceEnrollment")
    enrollment.objects.using(schema_editor.connection.alias).filter(user_id="").update(user_id=None)


def check_pending_assignments(apps, schema_editor):
    enrollment = apps.get_model("attendance", "DeviceEnrollment")
    if enrollment.objects.using(schema_editor.connection.alias).filter(user_id__isnull=True).exists():
        raise IrreversibleError("Resolve device assignments with no PIN before downgrading.")


class Migration(migrations.Migration):

    dependencies = [
        ('attendance', '0009_cms_personnel'),
    ]

    operations = [
        migrations.AddField(
            model_name='device',
            name='branch',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='devices', to='attendance.branch'),
        ),
        migrations.AlterField(
            model_name='deviceenrollment',
            name='user_id',
            field=models.CharField(blank=True, max_length=64, null=True, verbose_name='terminal User ID / PIN'),
        ),
        migrations.RunPython(normalize_empty_pins, check_pending_assignments),
        migrations.AddConstraint(
            model_name='deviceenrollment',
            constraint=models.UniqueConstraint(condition=models.Q(('user_id__isnull', True)), fields=('device', 'employee'), name='unique_device_assignment_without_pin'),
        ),
    ]
