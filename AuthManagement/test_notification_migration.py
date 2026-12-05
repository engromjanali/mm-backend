from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


class GenericNotificationMigrationTests(TransactionTestCase):
    """Notifications saved before 0014 were all about notices and must keep working."""
    before = [('AuthManagement', '0013_sms_gateways')]
    after = [('AuthManagement', '0014_generic_notifications')]

    def migrate(self, targets):
        executor = MigrationExecutor(connection)
        executor.migrate(targets)
        return executor.loader.project_state(targets).apps

    def tearDown(self):
        # Back to the newest schema for the tests that run after this one.
        self.migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())

    def test_old_notice_rows_become_generic_notice_notifications(self):
        old = self.migrate(self.before)
        user = old.get_model('AuthManagement', 'User').objects.create(email='old@test.com', phone='01711111111', full_name='Old')
        mess = old.get_model('MessManagement', 'Mess').objects.create(name='Mess')
        season = old.get_model('MessManagement', 'MessSeason').objects.create(mess=mess, name='S', start_date='2026-01-01')
        old.get_model('AuthManagement', 'Notification').objects.create(user=user, season=season, notice_id=42, title='New Notice', description='Dinner')

        new = self.migrate(self.after)
        item = new.get_model('AuthManagement', 'Notification').objects.get()
        self.assertEqual((item.type, item.entity_type, item.entity_id, item.dedupe_key), ('notice.created', 'notice', 42, 'notice:42'))
        self.assertEqual((item.mess_id, item.params, item.actor_id), (mess.id, {}, None))
        self.assertEqual((item.title, item.description), ('New Notice', 'Dinner'))
