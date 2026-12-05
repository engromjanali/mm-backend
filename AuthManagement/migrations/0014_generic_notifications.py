import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def backfill(apps, schema_editor):
    """Existing rows are all notice notifications."""
    notification = apps.get_model('AuthManagement', 'Notification')
    alias = schema_editor.connection.alias
    for item in notification.objects.using(alias).select_related('season').iterator():
        item.dedupe_key = f'notice:{item.entity_id}'
        item.mess_id = item.season.mess_id if item.season_id else None
        item.save(update_fields=['dedupe_key', 'mess'])
    # Updating `mess` queues PostgreSQL's deferred foreign key checks, and a table
    # with checks pending can't be altered ("pending trigger events"). Run them now.
    if schema_editor.connection.vendor == 'postgresql':
        schema_editor.execute('SET CONSTRAINTS ALL IMMEDIATE')


class Migration(migrations.Migration):
    dependencies = [
        ('AuthManagement', '0013_sms_gateways'),
        ('MessManagement', '0032_anonymousopinion_nullable_identity'),
    ]

    operations = [
        migrations.RemoveConstraint(model_name='notification', name='notification_user_notice_unique'),
        migrations.RenameField(model_name='notification', old_name='notice_id', new_name='entity_id'),
        migrations.AlterField(model_name='notification', name='entity_id', field=models.PositiveBigIntegerField(blank=True, null=True)),
        migrations.AddField(model_name='notification', name='type', field=models.CharField(default='notice.created', max_length=40), preserve_default=False),
        migrations.AddField(model_name='notification', name='entity_type', field=models.CharField(default='notice', max_length=30), preserve_default=False),
        migrations.AddField(model_name='notification', name='params', field=models.JSONField(blank=True, default=dict)),
        migrations.AddField(model_name='notification', name='dedupe_key', field=models.CharField(default='', max_length=120), preserve_default=False),
        migrations.AddField(model_name='notification', name='mess', field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='MessManagement.mess')),
        migrations.AddField(model_name='notification', name='actor', field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
        migrations.RunPython(backfill, migrations.RunPython.noop),
        migrations.AddConstraint(model_name='notification', constraint=models.UniqueConstraint(fields=('user', 'dedupe_key'), name='notification_user_dedupe_unique')),
    ]
