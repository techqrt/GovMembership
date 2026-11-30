import json
from unittest import mock

from django.utils import timezone
from rest_framework.test import APIClient

from gmp.config import Configurations
from gmp_apps.content import tests as base
from gmp_apps.content.models import ContentCategory, ContentItem
from gmp_apps.payments.models import Payment
from gmp_apps.payments.tests import FakeClient, KEY_ID, KEY_SECRET, ORDER_ID

HOUR = base.HOUR
SECRET_TITLE = 'Zebra Training Handbook'


class TrainingGateBase(base.ContentApiBase):
    """Tutorials are the training content: only a member whose Rs 5000 training payment settled can read them."""

    def setUp(self) -> None:
        super().setUp()
        self.training_cat = ContentCategory.objects.create(name='Skills', sort_order=5)
        self.tutorial = self.item(SECRET_TITLE, content_type='tutorial', category=self.training_cat, summary='zebra summary', body='zebra body')
        self.post = self.item('Plain post')

    def everything_a_member_can_see(self, user) -> str:
        """Every member-facing content response, as one string, so a leak anywhere shows up."""
        client = self.as_user(user)
        parts = [client.get('/content/get_all/?limit=100').content.decode(), client.get('/content/category/get_all/').content.decode()]
        parts.append(client.get(f'/content/get/?content_id={self.tutorial.content_id}').content.decode())
        parts.append(client.get('/dashboard/get/').content.decode())
        return ' '.join(parts)


class TutorialsAreHiddenUntilPaidTests(TrainingGateBase):
    def test_a_member_without_the_payment_sees_no_trace_of_a_tutorial(self) -> None:
        for level in ('general', 'active', 'permanent'):
            member = self.member(level)
            text = self.everything_a_member_can_see(member)
            self.assertNotIn(SECRET_TITLE, text, level)
            self.assertNotIn('zebra', text.lower(), level)
            self.assertEqual(self.titles(member), ['Plain post'], level)

    def test_every_channel_is_closed(self) -> None:
        member = self.member('active')
        client = self.as_user(member)
        page = client.get('/content/get_all/?limit=1').data['data']
        self.assertEqual(page['totalPage'], 1)   # counted as if it did not exist
        self.assertEqual(self.titles(member, 'search_key=zebra'), [])
        self.assertEqual(self.titles(member, 'search_key=Skills'), [])                      # its category name finds nothing either
        self.assertEqual(self.titles(member, 'filter_key=type&filter_value=tutorial'), [])
        self.assertEqual(self.titles(member, f'filter_key=categoryId&filter_value={self.training_cat.category_id}'), [])
        self.assertEqual(self.titles(member, 'sort_by=title&sort_order=asc'), ['Plain post'])
        values = client.get('/content/get_all/?values=contentId,title').data['data']['data']
        self.assertEqual([r['title'] for r in values], ['Plain post'])
        self.assertEqual(client.get('/content/get_all/?values=contentId,title&search_key=zebra').data['data']['data'], [])

    def test_get_by_id_is_the_same_404_as_a_missing_item(self) -> None:
        client = self.as_user(self.member('active'))
        hidden = client.get(f'/content/get/?content_id={self.tutorial.content_id}')
        missing = client.get('/content/get/?content_id=999999')
        self.assertEqual((hidden.status_code, missing.status_code), (404, 404))
        self.assertEqual(hidden.json(), missing.json())

    def test_the_categories_list_does_not_show_a_category_that_only_holds_training(self) -> None:
        names = [c['name'] for c in self.as_user(self.member('active')).get('/content/category/get_all/').data['data']['data']]
        self.assertNotIn('Skills', names)
        self.item('Second tutorial', content_type='tutorial', category=self.general)
        counts = {c['name']: c['itemCount'] for c in self.as_user(self.member('active')).get('/content/category/get_all/').data['data']['data']}
        self.assertEqual(counts.get('General'), 1)   # the plain post only

    def test_the_dashboard_tutorials_section_is_empty_and_counts_nothing(self) -> None:
        sections = {r['key']: r['data'] for r in self.as_user(self.member('active')).get('/dashboard/get/').data['data']['sections']}
        self.assertEqual((sections['tutorials']['total'], sections['tutorials']['items']), (0, []))
        self.assertEqual(sections['posts']['total'], 1)

    def test_other_content_types_are_not_affected(self) -> None:
        for kind in ('announcement', 'video', 'org_update'):
            self.item(f'My {kind}', content_type=kind, **({'video_url': 'https://youtu.be/abc'} if kind == 'video' else {}))
        self.assertEqual(sorted(self.titles(self.member('general'))), ['My announcement', 'My org_update', 'My video', 'Plain post'])

    def test_the_default_of_the_model_query_hides_tutorials(self) -> None:
        # A caller that forgets the argument must hide training, not leak it.
        self.assertEqual(sorted(i.title for i in ContentItem.visible_for('permanent')), ['Plain post'])
        self.assertEqual(sorted(i.title for i in ContentItem.visible_for('permanent', training_unlocked=True)), sorted([SECRET_TITLE, 'Plain post']))


class TutorialsAreVisibleOnceTrainingIsPaidTests(TrainingGateBase):
    def test_a_settled_training_payment_shows_everything_everywhere(self) -> None:
        member = self.member('active', training=True)
        client = self.as_user(member)
        self.assertEqual(sorted(self.titles(member)), sorted([SECRET_TITLE, 'Plain post']))
        self.assertEqual(client.get(f'/content/get/?content_id={self.tutorial.content_id}').status_code, 200)
        self.assertEqual(self.titles(member, 'search_key=zebra'), [SECRET_TITLE])
        self.assertEqual(self.titles(member, 'filter_key=type&filter_value=tutorial'), [SECRET_TITLE])
        names = [c['name'] for c in client.get('/content/category/get_all/').data['data']['data']]
        self.assertIn('Skills', names)
        sections = {r['key']: r['data'] for r in client.get('/dashboard/get/').data['data']['sections']}
        self.assertEqual([i['title'] for i in sections['tutorials']['items']], [SECRET_TITLE])
        self.assertEqual(sections['tutorials']['total'], 1)

    def test_only_a_settled_payment_unlocks(self) -> None:
        member = self.member('active')
        for status in ('pending', 'failed', 'refund_owed', 'refunded'):
            Payment.objects.create(user=member, purpose='training', amount=5000, status=status)
        self.assertEqual(self.titles(member), ['Plain post'])
        Payment.objects.create(user=member, purpose='activation', amount=100, status='paid')   # the other purpose does not unlock it
        self.assertEqual(self.titles(member), ['Plain post'])

    def test_another_members_payment_does_not_unlock_mine(self) -> None:
        self.member('active', training=True)
        self.assertEqual(self.titles(self.member('active')), ['Plain post'])

    def test_the_level_rule_still_applies_on_top_of_the_payment(self) -> None:
        self.tutorial.min_level = 'permanent'
        self.tutorial.save()
        self.assertEqual(self.titles(self.member('active', training=True)), ['Plain post'])
        self.assertEqual(sorted(self.titles(self.member('permanent', training=True))), sorted([SECRET_TITLE, 'Plain post']))

    def test_it_is_read_from_the_database_on_every_request_with_no_new_login(self) -> None:
        member = self.member('active')
        client = self.as_user(member)
        self.assertEqual(len(client.get('/content/get_all/').data['data']['data']), 1)
        Payment.objects.create(user=member, purpose='training', amount=5000, status='paid')
        self.assertEqual(len(client.get('/content/get_all/').data['data']['data']), 2)
        Payment.objects.filter(user=member).update(status='refunded')   # money returned: it closes again at once
        self.assertEqual(len(client.get('/content/get_all/').data['data']['data']), 1)

    def test_the_whole_flow_paying_unlocks_and_a_failed_payment_does_not(self) -> None:
        member = self.member('active')
        Payment.objects.create(user=member, purpose='activation', amount=100, status='paid', paid_date_time=timezone.now())
        fake = FakeClient()
        fake.order.fetch.return_value = {'amount': 500000, 'amount_paid': 500000, 'status': 'paid'}
        fake.payment.fetch.return_value = {'order_id': ORDER_ID, 'status': 'captured', 'currency': 'INR', 'amount': 500000}
        client = self.as_user(member)
        with mock.patch.object(Configurations, 'razorpay_key_id', KEY_ID), mock.patch.object(Configurations, 'razorpay_key_secret', KEY_SECRET), \
                mock.patch('gmp_apps.payments.gateway.RazorpayGateway.get_client', return_value=fake):
            self.assertEqual(client.post('/payments/training/initiate/', {}, format='json').status_code, 201)
            self.assertEqual(self.titles(member), ['Plain post'])   # an order alone unlocks nothing
            fake.payment.fetch.return_value = {'order_id': ORDER_ID, 'status': 'authorized', 'currency': 'INR', 'amount': 500000}
            bad = client.post('/payments/verify/', {'razorpay_order_id': ORDER_ID, 'razorpay_payment_id': 'pay_1', 'razorpay_signature': 'sig'}, format='json')
            self.assertEqual(bad.status_code, 400)
            self.assertEqual(self.titles(member), ['Plain post'])
            fake.payment.fetch.return_value = {'order_id': ORDER_ID, 'status': 'captured', 'currency': 'INR', 'amount': 500000}
            good = client.post('/payments/verify/', {'razorpay_order_id': ORDER_ID, 'razorpay_payment_id': 'pay_1', 'razorpay_signature': 'sig'}, format='json')
            self.assertEqual(good.status_code, 200)
        self.assertEqual(sorted(self.titles(member)), sorted([SECRET_TITLE, 'Plain post']))


class AdminIsNotAffectedTests(TrainingGateBase):
    def test_the_admin_content_list_still_shows_tutorials(self) -> None:
        from django.urls import reverse
        admin = self.staff('Content Publishers')
        self.client.force_login(admin)
        response = self.client.get(reverse('admin:content_contentitem_changelist'))
        self.assertEqual(response.status_code, 200)
        self.assertIn(SECRET_TITLE, response.content.decode())
