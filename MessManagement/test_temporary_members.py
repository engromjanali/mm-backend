from datetime import date

from django.utils import timezone
from rest_framework.test import APITestCase

from AuthManagement.models import User
from CostManagement.models import Cost
from DepositManagement.models import Deposit
from MealManagement.models import Meals
from .models import MessMemberShip, MessSeason


class TemporaryMemberAPITests(APITestCase):
    def setUp(self):
        self.manager = User.objects.create_user(email='manager@test.com', phone='01711111111', full_name='Manager Mia', password='pass12345')
        self.alice = User.objects.create_user(email='alice@test.com', phone='01722222222', full_name='Alice', password='pass12345')
        self.bob = User.objects.create_user(email='bob@test.com', phone='01733333333', full_name='Bob', password='pass12345')
        self.as_user(self.manager)
        self.client.post('/api/v1/user/messes/create', {'name': 'Green House', 'season_name': 'July 2026'}, format='json')
        for user in (self.alice, self.bob):
            self.as_user(self.manager)
            invite = self.client.post('/api/v1/admin/invites', {'user_id': user.id}, format='json').data
            self.as_user(user)
            self.client.post('/api/v1/user/invites/accept', {'invite_code': invite['invite_code']}, format='json')
        self.manager_m = MessMemberShip.objects.get(user=self.manager)
        self.mess = self.manager_m.mess
        self.season = self.manager_m.season
        self.alice_m = MessMemberShip.objects.get(user=self.alice)
        self.as_user(self.manager)

    def as_user(self, user):
        self.client.force_authenticate(user=user)

    def create_temporary(self, name, season_id=None):
        response = self.client.post('/api/v1/admin/members/temporary', {'name': name, 'season_id': season_id} if season_id else {'name': name}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def membership_of(self, name):
        return MessMemberShip.objects.get(user__full_name=name)

    def transfer(self, membership, target):
        return self.client.post(f'/api/v1/admin/members/{membership.id}/transfer-records', {'target_user_id': target.id}, format='json')

    def assertRejected(self, response, text, status_code=400):
        self.assertEqual(response.status_code, status_code, response.data)
        self.assertIn(text, str(response.data))

    # -- adding a temporary member --------------------------------------------

    def test_manager_adds_a_temporary_member_with_just_a_name(self):
        self.create_temporary('Rahim')
        user = User.objects.get(full_name='Rahim')
        self.assertTrue(user.is_temporary)
        self.assertIsNone(user.email)
        self.assertIsNone(user.phone)
        self.assertFalse(user.has_usable_password())
        membership = MessMemberShip.objects.get(user=user)
        self.assertEqual((membership.mess_id, membership.season_id, membership.status), (self.mess.id, self.season.id, 'active'))

        listed = {m['name']: m['temporary'] for m in self.client.get('/api/v1/admin/members').data}
        self.assertEqual(listed.get('Rahim'), True)
        self.assertEqual(listed.get('Alice'), False)

    def test_a_temporary_member_needs_a_name_and_a_running_season(self):
        self.assertRejected(self.client.post('/api/v1/admin/members/temporary', {'name': '   '}, format='json'), "Enter the temporary member's name.")
        ended = MessSeason.objects.create(mess=self.mess, name='Ended', start_date=timezone.localdate(), end_date=timezone.localdate())
        self.assertRejected(self.client.post('/api/v1/admin/members/temporary', {'name': 'Rahim', 'season_id': ended.id}, format='json'), 'has ended. Choose a running season.')

    def test_a_temporary_member_cant_hold_a_mess_role(self):
        self.create_temporary('Rahim')
        membership = self.membership_of('Rahim')
        self.assertRejected(self.client.post(f'/api/v1/admin/members/{membership.id}/acting-manager'), 'temporary member and can\'t hold a mess role')
        self.assertRejected(self.client.post(f'/api/v1/admin/members/{membership.id}/transfer-ownership'), 'temporary member and can\'t become the primary manager')

    # -- transferring the records ---------------------------------------------

    def test_transfer_moves_every_record_across_all_seasons(self):
        self.create_temporary('Rahim', season_id=self.season.id)
        old_season = MessSeason.objects.create(mess=self.mess, name='Old 2025', start_date=date(2025, 12, 1))
        self.create_temporary('Karim', season_id=old_season.id)

        current_temp = self.membership_of('Rahim')
        old_temp = self.membership_of('Karim')
        old_joined_at = old_temp.joined_at
        Meals.objects.create(mess_season=old_season, mess_member=old_temp, date=date(2025, 12, 12), lunch=3)
        Deposit.objects.create(season=old_season, performed_by=old_temp, date=date(2025, 12, 15), amount=500)
        Cost.objects.create(season=old_season, performed_by=old_temp, date=date(2025, 12, 16), amount=200)
        Meals.objects.create(mess_season=self.season, mess_member=current_temp, date=date(2026, 7, 2), breakfast=1, dinner=2)

        response = self.transfer(old_temp, self.alice)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn('All records of Karim were transferred to Alice', response.data['message'])
        self.assertEqual((response.data['meals'], response.data['deposits'], response.data['costs']), (1, 1, 1))

        # Alice joined the season she had never joined, keeping the join date.
        alice_old = MessMemberShip.objects.get(user=self.alice, season=old_season)
        self.assertEqual(alice_old.joined_at, old_joined_at)
        self.assertEqual(Meals.objects.get(mess_member=alice_old, date=date(2025, 12, 12)).lunch, 3)
        self.assertEqual(Deposit.objects.get(performed_by=alice_old).amount, 500)
        self.assertEqual(Cost.objects.get(performed_by=alice_old).amount, 200)

        # The stub account and every record of it are gone.
        self.assertFalse(User.objects.filter(full_name='Karim').exists())
        self.assertFalse(MessMemberShip.objects.filter(season=old_season, user__is_temporary=True).exists())
        # Rahim (another temporary member, with records) is untouched.
        self.assertTrue(User.objects.filter(full_name='Rahim').exists())

    def test_transfer_merges_a_same_day_meal_by_appending_the_counts(self):
        self.create_temporary('Rahim')
        temp = self.membership_of('Rahim')
        Meals.objects.create(mess_season=self.season, mess_member=temp, date=date(2025, 12, 12), lunch=3)
        Meals.objects.create(mess_season=self.season, mess_member=self.alice_m, date=date(2025, 12, 12), lunch=3, dinner=1)

        response = self.transfer(temp, self.alice)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['meals'], 1)
        merged = Meals.objects.get(mess_member=self.alice_m, date=date(2025, 12, 12))
        self.assertEqual((merged.lunch, merged.dinner, merged.total_meals), (6, 1, 7))
        self.assertFalse(User.objects.filter(full_name='Rahim').exists())

    def test_transfer_guards_and_all_or_nothing(self):
        self.create_temporary('Rahim')
        temp = self.membership_of('Rahim')
        Meals.objects.create(mess_season=self.season, mess_member=temp, date=date(2025, 12, 12), lunch=3)

        # A real member can't be transferred; a same-mess temp isn't a target.
        self.assertRejected(self.transfer(self.alice_m, self.bob), "Alice isn't a temporary member.")
        self.create_temporary('Second temp')
        self.assertRejected(self.transfer(temp, User.objects.get(full_name='Second temp')), 'is also a temporary member.')
        charlie = User.objects.create_user(email='charlie@test.com', phone='01744444444', full_name='Charlie', password='pass12345')
        self.assertRejected(self.transfer(temp, charlie), 'Charlie must join this mess first.')
        # Not found in this mess.
        self.assertRejected(self.client.post('/api/v1/admin/members/999999/transfer-records', {'target_user_id': self.alice.id}, format='json'), 'Member not found in this mess.', 404)

        # Nothing moved while the target wasn't valid: all-or-nothing.
        temp.refresh_from_db()
        self.assertTrue(User.objects.filter(full_name='Rahim').exists())
        self.assertTrue(Meals.objects.filter(mess_member=temp).exists())
        self.assertFalse(MessMemberShip.objects.filter(user=self.alice).exclude(season=self.season).exists())

    def test_transfer_needs_a_target(self):
        self.create_temporary('Rahim')
        temp = self.membership_of('Rahim')
        self.assertRejected(self.client.post(f'/api/v1/admin/members/{temp.id}/transfer-records', format='json'), 'Select the real member to transfer the records to.')

    def test_only_managers_can_add_or_transfer(self):
        self.create_temporary('Rahim')
        temp = self.membership_of('Rahim')
        self.as_user(self.alice)
        self.assertRejected(self.client.post('/api/v1/admin/members/temporary', {'name': 'X'}, format='json'), 'Only the manager or acting manager', 403)
        self.assertRejected(self.transfer(temp, self.alice), 'Only the manager or acting manager', 403)
