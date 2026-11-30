"""Durable Stars purchases and access; all amounts are whole Telegram Stars."""
import time
import uuid
from datetime import datetime, timezone

ADMIN_IDS = [5251301969, 5090782882]
PLANS = {'month': (100, 30), 'year': (1000, 365)}


def date_text(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime('%d.%m.%Y %H:%M UTC')


class Access:
    def __init__(self, store):
        self.store = store
        self.db = store.db
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS accounts(uid INTEGER PRIMARY KEY, trial TEXT);
        CREATE TABLE IF NOT EXISTS orders(payload TEXT PRIMARY KEY, uid INTEGER, amount INTEGER,
            days INTEGER, created REAL, paid INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS payments(id INTEGER PRIMARY KEY, charge TEXT UNIQUE,
            uid INTEGER, amount INTEGER, days INTEGER, received REAL, refunded INTEGER DEFAULT 0);
        ''')

    def touch(self, uid):
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO accounts(uid) VALUES (?)', (uid,))

    def until(self, uid):
        end = 0
        for days, received in self.db.execute(
                'SELECT days, received FROM payments WHERE uid=? AND refunded=0 ORDER BY received,id', (uid,)):
            end = max(end, received) + days * 86400
        return end

    def allowed(self, uid, draft=None):
        if uid in ADMIN_IDS or self.is_vip(uid) or self.until(uid) > time.time():
            return True
        self.touch(uid)
        trial = self.db.execute('SELECT trial FROM accounts WHERE uid=?', (uid,)).fetchone()[0]
        return trial is None or (draft is not None and trial == draft.get('post_id'))

    def consume_trial(self, uid, draft):
        if uid in ADMIN_IDS or self.is_vip(uid) or self.until(uid) > time.time():
            return
        self.touch(uid)
        with self.db:
            self.db.execute('UPDATE accounts SET trial=? WHERE uid=? AND trial IS NULL',
                            (draft['post_id'], uid))

    def order(self, uid, plan):
        amount, days = PLANS[plan]
        payload = uuid.uuid4().hex
        with self.db:
            self.db.execute('INSERT INTO orders(payload,uid,amount,days,created) VALUES (?,?,?,?,?)',
                            (payload, uid, amount, days, time.time()))
        return payload, amount, days

    def valid_order(self, uid, payment, checkout=False):
        row = self.db.execute('SELECT uid,amount,days,created,paid FROM orders WHERE payload=?',
                              (payment.get('invoice_payload'),)).fetchone()
        valid = (row and row[0] == uid and payment.get('currency') == 'XTR'
                 and payment.get('total_amount') == row[1])
        if checkout:
            valid = valid and not row[4] and time.time() - row[3] < 86400
        return row if valid else None

    def record(self, uid, payment):
        row = self.valid_order(uid, payment)
        charge = payment.get('telegram_payment_charge_id')
        if not row or not charge:
            return False
        self.touch(uid)
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO payments(charge,uid,amount,days,received) VALUES (?,?,?,?,?)',
                            (charge, uid, row[1], row[2], time.time()))
            self.db.execute('UPDATE orders SET paid=1 WHERE payload=?', (payment['invoice_payload'],))
        return True

    def refund_record(self, charge):
        with self.db:
            self.db.execute('UPDATE payments SET refunded=1 WHERE charge=?', (charge,))


class CommerceMixin:
    def menu(self, uid, text, buttons):
        return self.api.call('sendMessage', chat_id=uid, text=text, reply_markup={
            'inline_keyboard': [[{'text': title, 'callback_data': data}] for title, data in buttons]})

    def plans(self, uid):
        until = self.access.until(uid)
        status = ('Администратор: бесплатный доступ.' if uid == ADMIN_ID else
                  'Доступ до ' + date_text(until) if until > time.time() else 'Платный доступ не активен.')
        return self.menu(uid, status + '\nПервый пост бесплатно. Далее:\n'
                         '100 ⭐ — 30 дней; 1000 ⭐ — 365 дней.\n'
                         'Любое количество постов в оплаченный период. Без автосписаний. '
                         'Повторная покупка продлевает срок. Условия: /terms. Помощь: /paysupport.',
                         [('100 ⭐ / 30 дней', 'buy:month'), ('1000 ⭐ / 365 дней', 'buy:year')])

    def commerce(self, update):
        q = update.get('pre_checkout_query')
        if q:
            uid = q['from']['id']
            valid = bool(self.access.valid_order(uid, q, checkout=True))
            valid = valid and (not self.allowed or uid in self.allowed or uid == ADMIN_ID)
            params = dict(pre_checkout_query_id=q['id'], ok=valid)
            if not valid:
                params['error_message'] = 'Счёт недействителен. Откройте /plans и создайте новый.'
            self.api.call('answerPreCheckoutQuery', **params)
            return True
        msg = update.get('message', {})
        uid = msg.get('from', {}).get('id')
        if uid and msg.get('successful_payment'):
            if self.access.record(uid, msg['successful_payment']):
                self.say(uid, 'Оплата получена ✅ Доступ до ' + date_text(self.access.until(uid)) +
                         '. Продолжите черновик или нажмите /new.')
            else:
                self.say(uid, 'Платёж требует проверки. Обратитесь в /paysupport с квитанцией Telegram.')
            return True
        if msg.get('refunded_payment'):
            self.access.refund_record(msg['refunded_payment']['telegram_payment_charge_id'])
            return True
        return False

    def commerce_command(self, uid, text):
        cmd = text.split()[0].split('@')[0] if text.split() else ''
        if cmd in ('/plans', '/account'):
            self.plans(uid)
        elif cmd == '/terms':
            self.say(uid, 'Первый успешно созданный пост (превью) бесплатный. Его можно редактировать '
                     'и пересылать. Для следующих постов: 100 ⭐ за 30 дней или 1000 ⭐ за 365 дней. '
                     'Оплата разовая, автосписаний нет. Срок начинается после оплаты; при продлении '
                     'добавляется к текущему сроку. После окончания нужен новый платёж. '
                     'Помощь и запрос возврата: /paysupport. При возврате оплаченный этим платежом '
                     'срок исключается из расчёта доступа.')
        elif cmd == '/paysupport':
            self.store.put('support:' + str(uid), True)
            self.say(uid, 'Напишите следующим сообщением вопрос об оплате или возврате. '
                     'Не присылайте токены и пароли. Обращение будет доступно администратору. '
                     'Для отмены отправьте /plans.')
        elif cmd in ('/admin', '/refund', '/reply'):
            if uid != ADMIN_ID:
                self.say(uid, 'Нет доступа к панели администратора.')
            elif cmd == '/reply':
                parts = text.split(maxsplit=2)
                if len(parts) != 3 or not parts[1].isdigit():
                    self.say(uid, 'Формат: /reply ID текст ответа')
                elif not self.store.get('ticket:' + parts[1]):
                    self.say(uid, 'Обращение этого пользователя не найдено.')
                else:
                    self.say(int(parts[1]), 'Ответ поддержки:\n' + parts[2])
                    self.say(uid, 'Ответ отправлен.')
            elif cmd == '/admin':
                self.admin_panel(uid)
            else:
                parts = text.split()
                if len(parts) != 2 or not parts[1].isdigit():
                    self.say(uid, 'Формат: /refund НОМЕР_ПЛАТЕЖА. Номера доступны в /admin.')
                else:
                    row = self.store.db.execute('SELECT uid,amount,refunded FROM payments WHERE id=?',
                                                (int(parts[1]),)).fetchone()
                    if not row or row[2]:
                        self.say(uid, 'Платёж не найден или уже возвращён.')
                    else:
                        self.menu(uid, f'Вернуть {row[1]} ⭐ пользователю {row[0]}? Доступ будет пересчитан.',
                                  [('Подтвердить возврат', 'refund:' + parts[1]), ('Отмена', 'admin:home')])
        else:
            if self.store.get('support:' + str(uid)) and text and not text.startswith('/'):
                self.store.put('ticket:' + str(uid), {'uid': uid, 'text': text[:2000], 'time': time.time()})
                self.store.put('support:' + str(uid), False)
                self.say(uid, 'Обращение сохранено для администратора. Ваш ID: ' + str(uid))
                return True
            return False
        if cmd != '/paysupport':
            self.store.put('support:' + str(uid), False)
        return True

    def admin_panel(self, uid):
        if uid != ADMIN_ID:
            return self.say(uid, 'Нет доступа.')
        db = self.store.db
        users = db.execute('SELECT uid FROM accounts').fetchall()
        active = sum(self.access.until(x[0]) > time.time() for x in users)
        stars = db.execute('SELECT COALESCE(SUM(amount),0) FROM payments WHERE refunded=0').fetchone()[0]
        trials = db.execute('SELECT COUNT(*) FROM accounts WHERE trial IS NOT NULL').fetchone()[0]
        self.menu(uid, f'Админ-панель\nПользователей: {len(users)}\nАктивных оплат: {active}\n'
                  f'Бесплатных постов: {trials}\nОплачено без возвратов: {stars} ⭐',
                  [('Последние платежи', 'admin:payments'), ('Обращения', 'admin:support'),
                   ('Обновить', 'admin:home')])

    def commerce_callback(self, uid, data):
        if data.startswith('buy:'):
            plan = data.partition(':')[2]
            if plan not in PLANS:
                return True
            payload, amount, days = self.access.order(uid, plan)
            self.api.call('sendInvoice', chat_id=uid, title=f'Карусели — {days} дней',
                          description=f'Неограниченное создание постов на {days} дней. Без автосписаний. '
                          'Срок продлевается при повторной покупке. Условия: /terms. Помощь: /paysupport.',
                          payload=payload, currency='XTR', provider_token='',
                          prices=[{'label': f'Доступ на {days} дней', 'amount': amount}],
                          start_parameter='plans')
            return True
        if not data.startswith(('admin:', 'refund:')):
            return False
        if uid != ADMIN_ID:
            self.say(uid, 'Нет доступа.')
            return True
        if data == 'admin:home':
            self.admin_panel(uid)
        elif data == 'admin:payments':
            rows = self.store.db.execute('SELECT id,uid,amount,refunded FROM payments ORDER BY id DESC LIMIT 20').fetchall()
            self.say(uid, '\n'.join(f'#{i} · ID {u} · {a} ⭐' + (' · возврат' if r else '')
                                    for i,u,a,r in rows) or 'Платежей пока нет.')
            self.say(uid, 'Для возврата: /refund НОМЕР_ПЛАТЕЖА. Затем подтвердите действие.')
        elif data == 'admin:support':
            rows = self.store.db.execute("SELECT value FROM kv WHERE key LIKE 'ticket:%' ORDER BY rowid DESC LIMIT 10").fetchall()
            import json
            for (raw,) in rows:
                ticket = json.loads(raw)
                self.say(uid, f"ID {ticket['uid']} · {date_text(ticket['time'])}\n{ticket['text']}")
            if not rows:
                self.say(uid, 'Обращений пока нет.')
            else:
                self.say(uid, 'Ответить: /reply ID текст ответа')
        elif data.startswith('refund:'):
            ident = data.partition(':')[2]
            row = self.store.db.execute('SELECT charge,uid,refunded FROM payments WHERE id=?', (ident,)).fetchone()
            if not row or row[2]:
                self.say(uid, 'Платёж не найден или уже возвращён.')
            else:
                self.api.call('refundStarPayment', user_id=row[1], telegram_payment_charge_id=row[0])
                self.access.refund_record(row[0])
                self.say(uid, 'Возврат выполнен. Доступ пересчитан.')
        return True
