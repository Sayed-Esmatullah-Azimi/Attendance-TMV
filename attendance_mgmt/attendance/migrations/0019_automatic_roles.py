import django.core.validators
from django.db import migrations, models


def seed_settings(apps, schema_editor):
    apps.get_model("attendance", "RoleSyncSettings").objects.using(schema_editor.connection.alias).get_or_create(pk=1)


class Migration(migrations.Migration):

    dependencies = [
        ('attendance', '0018_bidirectional_roles'),
    ]

    operations = [
        migrations.AddField(
            model_name='deviceenrollment',
            name='role_import_disabled',
            field=models.BooleanField(null=True, editable=False),
        ),
        migrations.CreateModel(
            name='RoleSyncSettings',
            fields=[
                ('id', models.PositiveSmallIntegerField(default=1, editable=False, primary_key=True, serialize=False)),
                ('enabled', models.BooleanField(default=True, verbose_name='Automatic role synchronization')),
                ('outbound', models.BooleanField(default=True, verbose_name='Django to device sync')),
                ('inbound', models.BooleanField(default=True, verbose_name='Device to Django sync')),
                ('interval', models.PositiveIntegerField(default=60, validators=[django.core.validators.MinValueValidator(1), django.core.validators.MaxValueValidator(86400)], verbose_name='Synchronization interval (seconds)')),
                ('retry', models.BooleanField(default=True, verbose_name='Automatic retry')),
                ('last_success', models.DateTimeField(editable=False, null=True, verbose_name='Last successful synchronization')),
                ('heartbeat', models.DateTimeField(editable=False, null=True)),
                ('worker_state', models.CharField(default='Stopped', editable=False, max_length=32)),
            ],
            options={
                'verbose_name': 'Role synchronization',
                'verbose_name_plural': 'Role synchronization',
                'constraints': [models.CheckConstraint(condition=models.Q(('id', 1)), name='single_role_sync_config')],
            },
        ),
        migrations.RunPython(seed_settings, migrations.RunPython.noop),
    ]
