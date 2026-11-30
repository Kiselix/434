import unittest
from unittest.mock import patch
from access import Access, ADMIN_ID
from bot import Bot, Store, fresh, rich_message
from test_bot import FakeAPI


class AccessTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(':memory:')
        self.access = Access(self.store)
        self.api = FakeAPI()
        self.bot = Bot(self.api, self.store, 999)

    def payment(self, uid=1, plan='month', charge='c1'):
        payload, amount, days = self.access.order(uid, plan)
        return {'invoice_payload': payload, 'currency': 'XTR', 'total_amount': amount,
                'telegram_payment_charge_id': charge}

    def test_first_post_only_and_no_start_reset(self):
        d = fresh()
        self.assertTrue(self.access.allowed(1, d))
        self.access.consume_trial(1, d)
        self.assertTrue(self.access.allowed(1, d))
        self.assertFalse(self.access.allowed(1, fresh()))
        self.store.put(1, d)
        self.bot.start(1)
        self.assertEqual(self.store.get(1)['post_id'], d['post_id'])
        self.assertTrue(self.access.allowed(ADMIN_ID, fresh()))

    def test_checkout_no_access_grant_and_validation(self):
        p = self.payment()
        d = fresh()
        self.access.consume_trial(1, d)
        self.bot.handle({'pre_checkout_query': dict(p, id='q', **{'from': {'id': 1}})})
        self.assertTrue(self.api.calls[-1][1]['ok'])
        self.assertFalse(self.access.allowed(1, fresh()))
        self.assertIsNone(self.access.valid_order(2, p, checkout=True))
        self.assertIsNone(self.access.valid_order(1, dict(p, total_amount=1), checkout=True))
        self.assertIsNone(self.access.valid_order(1, dict(p, currency='USD'), checkout=True))

    def test_payment_idempotent_stacking_expiry_and_refund(self):
        with patch('access.time.time', return_value=1000):
            p = self.payment()
            self.access.record(1, p)
            self.access.record(1, p)
            end = 1000 + 30 * 86400
            self.assertEqual(self.access.until(1), end)
            self.assertIsNone(self.access.valid_order(1, p, checkout=True))
            year = self.payment(plan='year', charge='c2')
            self.access.record(1, year)
            self.assertEqual(self.access.until(1), end + 365 * 86400)
            self.access.refund_record('c1')
            self.assertEqual(self.access.until(1), 1000 + 365 * 86400)
            self.access.consume_trial(2, fresh())
        with patch('access.time.time', return_value=1000 + 366 * 86400):
            self.access.consume_trial(1, fresh())
            self.assertFalse(self.access.allowed(1, fresh()))

    def test_success_message_and_restart(self):
        p = self.payment()
        self.bot.handle({'message': {'from': {'id': 1}, 'successful_payment': p}})
        self.bot = Bot(self.api, self.store, 999)
        self.assertGreater(self.bot.access.until(1), 0)
        self.assertTrue(self.bot.access.allowed(1, fresh()))

    def test_admin_authorization_and_invoice_amounts(self):
        self.bot.commerce_callback(1, 'admin:payments')
        self.assertEqual(self.api.calls[-1][1]['text'], 'Нет доступа.')
        self.bot.commerce_callback(1, 'refund:1')
        self.assertFalse(any(m == 'refundStarPayment' for m,p in self.api.calls))
        for plan, amount in [('month',100), ('year',1000)]:
            self.bot.commerce_callback(1, 'buy:' + plan)
            method, params = self.api.calls[-1]
            self.assertEqual(method, 'sendInvoice')
            self.assertEqual(params['currency'], 'XTR')
            self.assertEqual(params['prices'][0]['amount'], amount)
            self.assertNotIn('subscription_period', params)

    def test_title_description_whitespace_and_customization(self):
        d = fresh()
        d.update(phase='title', photos=[{'file_id':'a','message_id':1},{'file_id':'b','message_id':2}])
        self.store.put(1, d)
        for text in ['Доставка по России', '  Джинсы  Dior\n\n\nЦена 6390₽\n\nЗаказ @shop  ']:
            self.bot.handle({'message': {'from': {'id':1}, 'chat': {'id':1,'type':'private'}, 'text':text}})
        d = self.store.get(1)
        self.assertEqual(d['post_title'], 'Доставка по России')
        self.assertEqual(d['caption'], text)
        blocks = rich_message(d)['blocks']
        self.assertEqual(blocks[1], {'type':'footer','text':'Доставка по России'})
        self.assertEqual(blocks[2]['text'], text)
        d['style'] = {'bold':True,'divider':True,'label':'Купить','url':'https://t.me/shop'}
        blocks = rich_message(d)['blocks']
        self.assertEqual(blocks[-1]['buttons'][0]['url'], 'https://t.me/shop')
        self.assertEqual(next(b for b in blocks if b['type']=='paragraph')['text']['text'], text)

    def test_invalid_link_not_saved(self):
        d=fresh()
        d.update(phase='style_input',style_field='link')
        self.bot.styling_text(1,d,'Купить | javascript:alert(1)')
        self.assertNotIn('url',d.get('style',{}))


if __name__ == '__main__':
    unittest.main()
