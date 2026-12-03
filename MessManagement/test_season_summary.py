from datetime import date
from decimal import Decimal

from rest_framework.test import APITestCase

from AuthManagement.models import User
from CostManagement.models import Cost
from DepositManagement.models import Deposit
from MealManagement.models import Meals
from .models import MessMemberShip


class SeasonSummaryAPITests(APITestCase):
    def setUp(self):
        self.manager = User.objects.create_user(email='manager@test.com', phone='01711111111', full_name='Manager Mia', password='pass12345')
        self.alice = User.objects.create_user(email='alice@test.com', phone='01722222222', full_name='Alice', password='pass12345')
        self.bob = User.objects.create_user(email='bob@test.com', phone='01733333333', full_name='Bob', password='pass12345')
        self.client.force_authenticate(user=self.manager)
        self.client.post('/api/v1/user/messes/create', {'name': 'Green House', 'season_name': 'July 2026', 'address': 'Mirpur 10'}, format='json')
        for user in (self.alice, self.bob):
            self.client.force_authenticate(user=self.manager)
            invite = self.client.post('/api/v1/admin/invites', {'user_id': user.id}, format='json').data
            self.client.force_authenticate(user=user)
            self.client.post('/api/v1/user/invites/accept', {'invite_code': invite['invite_code']}, format='json')
        self.manager_m = MessMemberShip.objects.get(user=self.manager)
        self.alice_m = MessMemberShip.objects.get(user=self.alice)
        self.bob_m = MessMemberShip.objects.get(user=self.bob)
        self.season = self.manager_m.season
        # 10 meals total (alice 6, bob 4), cost 100 -> rate 10.
        Meals.objects.create(mess_season=self.season, mess_member=self.alice_m, date=date.today(), lunch=Decimal('6'), total_meals=Decimal('6'))
        Meals.objects.create(mess_season=self.season, mess_member=self.bob_m, date=date.today(), lunch=Decimal('4'), total_meals=Decimal('4'))
        Cost.objects.create(season=self.season, performed_by=self.alice_m, date=date.today(), amount=Decimal('100'))
        Deposit.objects.create(season=self.season, performed_by=self.alice_m, date=date.today(), amount=Decimal('100'))

    def test_member_sees_own_totals_and_details(self):
        self.client.force_authenticate(user=self.alice)
        data = self.client.get('/api/v1/user/season-summary').data
        self.assertEqual(data['mess']['name'], 'Green House')
        self.assertEqual(data['member']['name'], 'Alice')
        self.assertEqual(data['totals']['meals']['total'], 6.0)
        self.assertEqual(data['totals']['meals']['cost'], 60.0)
        self.assertEqual(data['totals']['deposits']['net'], 100.0)
        self.assertEqual(data['totals']['shopping']['total'], 100.0)
        self.assertEqual(data['totals']['remaining'], 40.0)

    def test_member_without_records_has_zero_remaining(self):
        self.client.force_authenticate(user=self.manager)
        data = self.client.get('/api/v1/user/season-summary').data
        self.assertEqual(data['totals']['remaining'], 0.0)

    def test_manager_sees_overall_members_and_mine(self):
        self.client.force_authenticate(user=self.manager)
        data = self.client.get('/api/v1/admin/season-summary').data
        self.assertEqual(data['totals']['total_cost'], 100.0)
        self.assertEqual(data['totals']['meal_rate'], 10.0)
        self.assertEqual(data['totals']['mess_balance'], 0.0)
        self.assertEqual(data['totals']['due_members'], 1)
        by_name = {m['name']: m for m in data['members']}
        self.assertEqual(by_name['Alice']['remaining'], 40.0)
        self.assertEqual(by_name['Bob']['remaining'], -40.0)
        self.assertEqual(data['mine']['member']['name'], 'Manager Mia')

    def test_manager_sees_one_member(self):
        self.client.force_authenticate(user=self.manager)
        data = self.client.get(f'/api/v1/admin/season-summary/members/{self.bob_m.id}').data
        self.assertEqual(data['member']['name'], 'Bob')
        self.assertEqual(data['totals']['remaining'], -40.0)

    def test_unknown_member_is_not_found(self):
        self.client.force_authenticate(user=self.manager)
        response = self.client.get('/api/v1/admin/season-summary/members/999999')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.data['detail'], 'Member not found in the current season.')

    def test_members_cannot_use_admin_endpoints(self):
        self.client.force_authenticate(user=self.alice)
        self.assertEqual(self.client.get('/api/v1/admin/season-summary').status_code, 403)
        self.assertEqual(self.client.get(f'/api/v1/admin/season-summary/members/{self.bob_m.id}').status_code, 403)

    def test_requires_login(self):
        self.client.force_authenticate(user=None)
        self.assertIn(self.client.get('/api/v1/user/season-summary').status_code, (401, 403))
