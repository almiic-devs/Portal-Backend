"""Small, deliberately attribute-free subset of rich email formatting."""
from html import escape
from html.parser import HTMLParser
import re


ALLOWED = {'p', 'div', 'br', 'b', 'strong', 'i', 'em', 'u', 'ul', 'ol', 'li', 'blockquote', 's', 'strike'}
BLOCK = {'p', 'div', 'ul', 'ol', 'li', 'blockquote'}
DROP = {'script', 'style', 'iframe', 'object', 'svg', 'math', 'template'}


class EmailHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.output = []
        self.plain = []
        self.stack = []
        self.blocked = []

    def handle_starttag(self, tag, attrs):
        if self.blocked:
            if tag in DROP:
                self.blocked.append(tag)
            return
        if tag in DROP:
            self.blocked.append(tag)
            return
        if tag not in ALLOWED:
            return
        self.output.append(f'<{tag}>')
        if tag == 'br':
            self.plain.append('\n')
            return
        if tag in BLOCK:
            self.plain.append('\n')
        if tag == 'li':
            self.plain.append('• ')
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if self.blocked:
            if tag == self.blocked[-1]:
                self.blocked.pop()
            return
        if tag not in self.stack:
            return
        while self.stack:
            current = self.stack.pop()
            self.output.append(f'</{current}>')
            if current in BLOCK:
                self.plain.append('\n')
            if current == tag:
                break

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag != 'br':
            self.handle_endtag(tag)

    def handle_data(self, data):
        if not self.blocked:
            data = data.replace('\x00', '')
            self.output.append(escape(data, quote=False))
            self.plain.append(data)


def clean_email_html(value):
    parser = EmailHTMLParser()
    parser.feed(value)
    parser.close()
    while parser.stack:
        parser.handle_endtag(parser.stack[-1])
        # An unclosed disallowed tag may leave a safe outer tag open.
        if parser.blocked:
            parser.blocked.clear()
    text = re.sub(r'\n{3,}', '\n\n', ''.join(parser.plain)).strip()
    return ''.join(parser.output), text
