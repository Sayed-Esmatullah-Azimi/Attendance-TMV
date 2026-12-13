import attendance.models
import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('attendance', '0015_global_finger_slot_configuration'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='EmployeeTransfer',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('operation', models.CharField(choices=[('copy', 'Copy'), ('move', 'Move')], max_length=4)),
                ('identities', models.CharField(max_length=64)),
                ('status', models.CharField(default='Preview', max_length=32)),
                ('created', models.DateTimeField(auto_now_add=True)),
                ('started', models.DateTimeField(null=True)),
                ('finished', models.DateTimeField(null=True)),
            ],
            options={
                'permissions': [('copy_employees', 'Copy employees between terminals'), ('move_employees', 'Move employees between terminals'), ('view_transfer_history', 'View employee transfer history'), ('retry_transfers', 'Retry failed transfers'), ('transfer_privileged', 'Transfer privileged terminal accounts')],
                'default_permissions': ('view',),
            },
        ),
        migrations.CreateModel(
            name='TransferItem',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('enrollment_id', models.PositiveBigIntegerField()),
                ('employee_id', models.PositiveBigIntegerField()),
                ('name', models.CharField(max_length=201)),
                ('pin', models.CharField(max_length=64)),
                ('uid', models.PositiveIntegerField(null=True)),
                ('target_uid', models.PositiveIntegerField(null=True)),
                ('fingerprint_count', models.PositiveSmallIntegerField(default=0)),
                ('signature', models.CharField(blank=True, max_length=64)),
                ('status', models.CharField(default='Pending', max_length=48)),
                ('message', models.CharField(blank=True, max_length=255)),
                ('writing', models.BooleanField(default=False)),
                ('removing', models.BooleanField(default=False)),
            ],
            options={
                'ordering': ['pk'],
                'default_permissions': (),
            },
        ),
        migrations.RemoveConstraint(
            model_name='deviceenrollment',
            name='unique_terminal_user_id',
        ),
        migrations.RemoveConstraint(
            model_name='deviceenrollment',
            name='unique_terminal_uid',
        ),
        migrations.RemoveConstraint(
            model_name='deviceenrollment',
            name='unique_device_assignment_without_pin',
        ),
        migrations.AddField(
            model_name='deviceenrollment',
            name='active',
            field=models.BooleanField(default=True, editable=False),
        ),
        migrations.AddConstraint(
            model_name='deviceenrollment',
            constraint=models.UniqueConstraint(condition=models.Q(('active', True)), fields=('device', 'user_id'), name='unique_terminal_user_id'),
        ),
        migrations.AddConstraint(
            model_name='deviceenrollment',
            constraint=models.UniqueConstraint(condition=models.Q(('active', True)), fields=('device', 'uid'), name='unique_terminal_uid'),
        ),
        migrations.AddConstraint(
            model_name='deviceenrollment',
            constraint=models.UniqueConstraint(condition=models.Q(('active', True), ('user_id__isnull', True)), fields=('device', 'employee'), name='unique_device_assignment_without_pin'),
        ),
        migrations.AddField(
            model_name='employeetransfer',
            name='destination',
            field=models.ForeignKey(on_delete=attendance.models.protect_transfer_history, related_name='incoming_transfers', to='attendance.device'),
        ),
        migrations.AddField(
            model_name='employeetransfer',
            name='operator',
            field=models.ForeignKey(on_delete=attendance.models.protect_transfer_history, to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddField(
            model_name='employeetransfer',
            name='source',
            field=models.ForeignKey(on_delete=attendance.models.protect_transfer_history, related_name='outgoing_transfers', to='attendance.device'),
        ),
        migrations.AddField(
            model_name='transferitem',
            name='transfer',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='items', to='attendance.employeetransfer'),
        ),
        migrations.AddConstraint(
            model_name='transferitem',
            constraint=models.UniqueConstraint(fields=('transfer', 'enrollment_id'), name='one_item_per_assignment'),
        ),
    ]
