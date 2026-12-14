import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('attendance', '0017_terminal_roles'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name='deviceenrollment',
            name='role_import_binding',
            field=models.CharField(blank=True, editable=False, max_length=128),
        ),
        migrations.AddField(
            model_name='deviceenrollment',
            name='role_import_by',
            field=models.ForeignKey(editable=False, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddField(
            model_name='terminalroleevent',
            name='approved_by',
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddField(
            model_name='terminalroleevent',
            name='queued',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='terminalroleevent',
            name='source',
            field=models.CharField(default='Django', max_length=8),
        ),
        migrations.AddField(
            model_name='terminalroleevent',
            name='terminal',
            field=models.CharField(blank=True, max_length=64),
        ),
    ]
