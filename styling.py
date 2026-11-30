from urllib.parse import urlparse


def decorate(blocks, draft):
    style = draft.get('style', {})
    if style.get('heading'):
        blocks.insert(0, {'type': 'heading', 'size': 2, 'text': style['heading']})
    if style.get('divider'):
        # Put the divider immediately after the slideshow.
        index = next(i for i,b in enumerate(blocks) if b['type'] == 'slideshow')
        blocks.insert(index + 1, {'type': 'divider'})
    for block in blocks:
        if block['type'] == 'paragraph' and style.get('bold'):
            block['text'] = {'type': 'bold', 'text': block['text']}
    if style.get('footer'):
        blocks.append({'type': 'footer', 'text': style['footer']})
    if style.get('url'):
        blocks.append({'type': 'buttons', 'buttons': [
            {'text': style['label'], 'url': style['url'], 'style': 'primary'}]})
    return blocks


class StylingMixin:
    def styling_menu(self, uid, d):
        d['phase'] = 'styling'
        self.save(uid, d)
        s = d.get('style', {})
        self.say(uid, 'Оформление поста. Изменения будут видны в новом превью.', d,
                 [('Заголовок', 'style_heading'), ('Подпись внизу', 'style_footer'),
                  ('Кнопка-ссылка', 'style_link'),
                  ('Жирный текст: ' + ('вкл' if s.get('bold') else 'выкл'), 'style_bold'),
                  ('Разделитель: ' + ('вкл' if s.get('divider') else 'выкл'), 'style_divider'),
                  ('Сбросить оформление', 'style_reset'), ('Посмотреть результат', 'style_preview')])

    def styling_callback(self, uid, d, action):
        if action == 'style' and d['phase'] == 'preview':
            self.styling_menu(uid, d)
            return True
        if not action.startswith('style_') or d['phase'] not in ('styling', 'style_input'):
            return False
        field = action.removeprefix('style_')
        s = d.setdefault('style', {})
        if field in ('bold', 'divider'):
            s[field] = not s.get(field, False)
            self.styling_menu(uid, d)
        elif field == 'reset':
            d['style'] = {}
            self.styling_menu(uid, d)
        elif field == 'preview':
            self.preview(uid, d)
        elif field in ('heading', 'footer', 'link'):
            d.update(phase='style_input', style_field=field)
            self.save(uid, d)
            prompt = ('Пришлите кнопку в формате: Купить | https://t.me/username'
                      if field == 'link' else 'Пришлите текст до 200 символов. Эмодзи можно добавлять.')
            self.say(uid, prompt + '\nЧтобы удалить элемент, отправьте «-».', d,
                     [('Назад', 'style_back')])
        else:
            self.styling_menu(uid, d)
        return True

    def styling_text(self, uid, d, text):
        if d['phase'] != 'style_input' or not text:
            return False
        field = d['style_field']
        s = d.setdefault('style', {})
        if text == '-':
            for key in (('url','label') if field == 'link' else (field,)):
                s.pop(key, None)
        elif field == 'link':
            label, sep, url = text.partition('|')
            label, url = label.strip(), url.strip()
            parsed = urlparse(url)
            if not sep or not 1 <= len(label) <= 40 or parsed.scheme != 'https' or not parsed.hostname or any(c.isspace() for c in url) or len(url) > 1000:
                self.say(uid, 'Нужен формат: Название кнопки | https://адрес. Название — до 40 символов.')
                return True
            s.update(label=label, url=url)
        elif len(text) > 200:
            self.say(uid, 'Сократите текст до 200 символов.')
            return True
        else:
            s[field] = text
        self.styling_menu(uid, d)
        return True
