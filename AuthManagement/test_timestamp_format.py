import re
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from django.utils import timezone
from rest_framework.test import APITestCase

from AuthManagement.models import User
from ContentManagement.models import ContentPage
from MessManagement.models import Mess, MessMemberShip, MessSeason

# UTC, written the one way the API writes it.
TIMESTAMP = re.compile(r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{6})?Z$')


class TimestampFormatTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='time@test.com', phone='01711111111', full_name='Time', password='pass12345')
        self.mess = Mess.objects.create(name='Mess', manager=self.user)
        self.season = MessSeason.objects.create(mess=self.mess, name='Now', start_date=date.today() - timedelta(days=3))
        membership = MessMemberShip.objects.create(user=self.user, mess=self.mess, season=self.season)
        self.user.current_season, self.user.current_membership = self.season, membership
        self.user.save()
        self.client.force_authenticate(self.user)

    def assert_timestamp(self, value):
        self.assertRegex(value, TIMESTAMP)

    def test_meal_request_times_are_utc_even_when_sent_with_an_offset(self):
        end = timezone.now().astimezone(ZoneInfo('Asia/Dhaka')) + timedelta(days=1)
        created = self.client.post('/api/v1/admin/meal-requests', {'date': timezone.localdate().isoformat(), 'end_at': end.isoformat()}, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        self.assert_timestamp(created.json()['end_at'])
        closed = self.client.post(f"/api/v1/admin/meal-requests/{created.json()['id']}/close").json()
        self.assert_timestamp(closed['closed_at'])
        self.assert_timestamp(self.client.get('/api/v1/admin/meal-requests').json()['data'][0]['end_at'])

    def test_feedback_and_comment_times(self):
        created = self.client.post('/api/v1/user/feedbacks', {'description': 'Good'}, format='multipart')
        self.assertEqual(created.status_code, 201, created.content)
        listed = self.client.get('/api/v1/user/feedbacks').json()
        feedback = (listed['data'] if isinstance(listed, dict) else listed)[0]
        self.assert_timestamp(feedback['created_at'])
        comment = self.client.post(f"/api/v1/user/feedbacks/{feedback['id']}/comments", {'comment': 'Yes'}, format='multipart')
        self.assertEqual(comment.status_code, 201, comment.content)
        body = comment.json()
        self.assert_timestamp(body.get('data', body)['created_at'])

    def test_content_pages_in_the_app_and_on_the_web(self):
        ContentPage.objects.update_or_create(kind=ContentPage.PRIVACY_POLICY, language='en', defaults={'title': 'Privacy', 'body': 'Text', 'is_public': True})
        for url in ('/api/v1/app/privacy-policy', '/privacy-policy?format=json'):
            self.assert_timestamp(self.client.get(url).json()['updated_at'])

    def test_calendar_dates_are_that_days_midnight_utc(self):
        day = self.season.start_date.isoformat()
        for value in (
            self.client.get('/api/v1/admin/seasons').json()['seasons'][0]['start_date'],
            self.client.get('/api/v1/user/membership/status').json()['current']['season_start_date'],
            self.client.get('/api/v1/user/season-summary').json()['season']['start_date'],
        ):
            self.assertEqual(value, f'{day}T00:00:00Z')

    def test_a_date_can_be_sent_back_the_way_it_was_received(self):
        sent = f'{timezone.localdate().isoformat()}T00:00:00Z'
        created = self.client.post('/api/v1/admin/funds', {'amount': '5', 'date': sent}, format='json')
        self.assertEqual(created.status_code, 201, created.content)
        self.assertEqual(created.json()['date'], sent)

