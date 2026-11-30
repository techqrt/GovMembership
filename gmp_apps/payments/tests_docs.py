import yaml
from rest_framework.test import APIClient, APITestCase

MEMBER_PATHS = {
    ('get', '/payments/activation/get/'), ('post', '/payments/activation/initiate/'), ('get', '/payments/training/get/'),
    ('post', '/payments/training/initiate/'), ('post', '/payments/verify/'), ('get', '/payments/get_all/'), ('get', '/payments/get/'),
}
WEBHOOK = ('post', '/payments/webhook/razorpay/')


class PaymentDocsTests(APITestCase):
    """The payment endpoints are documented completely and the schema carries no secret. A new payment endpoint without
    text, or with an undocumented error, fails here."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.schema = yaml.safe_load(APIClient().get('/api/schema/').content)

    def operation(self, method: str, path: str) -> dict:
        return self.schema['paths'][path][method]

    def test_every_payment_endpoint_is_in_the_schema_with_real_text(self) -> None:
        paths = {(m, p) for p, ops in self.schema['paths'].items() if p.startswith('/payments/') for m in ops}
        self.assertEqual(paths, MEMBER_PATHS | {WEBHOOK})
        for method, path in paths:
            self.assertGreaterEqual(len(self.operation(method, path).get('description', '')), 90, path)

    def test_the_documented_status_codes_match_what_the_endpoints_really_return(self) -> None:
        expected = {
            ('get', '/payments/activation/get/'): {'200', '401', '403'},
            ('get', '/payments/training/get/'): {'200', '401', '403'},
            ('post', '/payments/activation/initiate/'): {'200', '201', '400', '401', '403', '429', '503'},
            ('post', '/payments/training/initiate/'): {'200', '201', '400', '401', '403', '429', '503'},
            ('post', '/payments/verify/'): {'200', '400', '401', '403', '404', '429'},
            ('get', '/payments/get_all/'): {'200', '400', '401', '403'},
            ('get', '/payments/get/'): {'200', '400', '401', '403', '404'},
        }
        for key, codes in expected.items():
            self.assertTrue(codes <= set(self.operation(*key)['responses']), key)

    def test_the_webhook_is_documented_as_signed_not_token_authenticated(self) -> None:
        operation = self.operation(*WEBHOOK)
        self.assertEqual(operation['tags'], ['payments-webhook'])
        self.assertTrue({'200', '400', '500', '503'} <= set(operation['responses']))
        for word in ('X-Razorpay-Signature', 'HMAC', '503'):
            self.assertIn(word, operation['description'])
        self.assertEqual(operation.get('security'), [{}])   # no login is asked for
        for method, path in MEMBER_PATHS:
            self.assertEqual(self.operation(method, path).get('security'), [{'jwtAuth': []}], path)   # every member endpoint needs the token

    def test_member_endpoints_state_the_rules_the_frontend_needs(self) -> None:
        for path, words in {
            '/payments/activation/initiate/': ('amount', 'razorpayKeyId', 'verify'),
            '/payments/training/initiate/': ('activation', 'refund', 'verify'),
            '/payments/verify/': ('signature', '404', 'refunded'),
        }.items():
            text = self.operation('post', path)['description']
            for word in words:
                self.assertIn(word.lower(), text.lower(), (path, word))

    def test_no_secret_or_gateway_internal_is_a_response_field_anywhere(self) -> None:
        forbidden = ('razorpay_key_secret', 'webhook_secret', 'gatewayPaymentId', 'gatewayRefundId', 'failureReason', 'failure_reason')
        for path, ops in self.schema['paths'].items():
            if not path.startswith('/payments/'):
                continue
            for operation in ops.values():
                for response in operation['responses'].values():
                    text = yaml.dump(response)
                    for word in forbidden:
                        self.assertNotIn(word, text, path)
        for name, component in self.schema['components']['schemas'].items():
            if 'Payment' in name or 'Order' in name or 'Training' in name or 'Activation' in name:
                for word in forbidden:
                    self.assertNotIn(word, yaml.dump(component), name)

    def test_the_request_bodies_never_ask_for_an_amount_or_a_member(self) -> None:
        for path in ('/payments/activation/initiate/', '/payments/training/initiate/'):
            body = yaml.dump(self.operation('post', path).get('requestBody', {}))
            for word in ('amount', 'user_id', 'userId', 'member'):
                self.assertNotIn(word, body, path)
