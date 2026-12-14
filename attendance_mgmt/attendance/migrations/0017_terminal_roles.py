import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def normalize_supervisor(apps, schema_editor):
    profiles = apps.get_model("attendance", "TerminalProfile").objects.using(schema_editor.connection.alias)
    profiles.filter(role__iexact="suppervisor").update(role="supervisor")


class Migration(migrations.Migration):

    dependencies = [
        ('attendance', '0016_employee_transfer'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RunPython(normalize_supervisor, migrations.RunPython.noop),
        migrations.AlterModelOptions(
            name='terminalprofile',
            options={'permissions': [('manage_terminal_roles', 'Change employee terminal roles'), ('assign_supervisor', 'Manage Supervisor accounts and device administrator privileges'), ('sync_terminal_roles', 'Synchronize employee roles on assigned terminals')]},
        ),
        migrations.AlterField(
            model_name='terminalprofile',
            name='role',
            field=models.CharField(choices=[('invalid', 'Invalid'), ('user', 'User'), ('enroller', 'Enroller'), ('manager', 'Manager'), ('supervisor', 'Supervisor')], default='user', max_length=16),
        ),
        migrations.CreateModel(
            name='TerminalOperator',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('operator', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL)),
                ('profile', models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, to='attendance.terminalprofile')),
            ],
        ),
        migrations.CreateModel(
            name='TerminalRoleEvent',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('employee_id', models.PositiveBigIntegerField(db_index=True)),
                ('device_id', models.PositiveBigIntegerField(null=True)),
                ('identity', models.CharField(blank=True, max_length=64)),
                ('created', models.DateTimeField(auto_now_add=True)),
                ('previous_role', models.CharField(blank=True, max_length=16)),
                ('role', models.CharField(max_length=16)),
                ('previous_privilege', models.PositiveSmallIntegerField(null=True)),
                ('privilege', models.PositiveSmallIntegerField(null=True)),
                ('result', models.CharField(max_length=24)),
                ('message', models.CharField(blank=True, max_length=255)),
                ('enrollment', models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='role_events', to='attendance.deviceenrollment')),
                ('operator', models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'ordering': ['-pk'],
                'default_permissions': ('view',),
            },
        ),
    ]
