"""Bounded public HTTPS retrieval on explicitly approved exact domains."""
from html.parser import HTMLParser
import http.client
import ipaddress
import socket
import ssl
from urllib.parse import urlsplit


class SourceError(ValueError):
    pass


class SourceTooLarge(SourceError):
    """A permitted response supplied more text than this client may read."""
    def __init__(self, revision):
        super().__init__('Source exceeds text limits')
        self.revision = revision


def approved_url(url, domains):
    try:
        parts = urlsplit(url)
        host = (parts.hostname or '').encode('idna').decode('ascii').lower()
        allowed = {str(d).encode('idna').decode('ascii').lower() for d in domains}
        if parts.scheme != 'https' or host not in allowed or parts.username or parts.password or parts.port not in (None, 443):
            raise SourceError('Only approved HTTPS domains may be fetched')
        return parts
    except (ValueError, UnicodeError):
        raise SourceError('Invalid or unapproved source URL') from None


class _Text(HTMLParser):
    blocks = {'p', 'div', 'li', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'tr',
              'section', 'article', 'header', 'footer', 'nav', 'dt', 'dd', 'blockquote'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip, self.parts, self.buffer, self.pre = 0, [], [], 0

    def flush(self):
        raw = ''.join(self.buffer)
        self.buffer.clear()
        text = raw.strip('\r\n') if self.pre else ' '.join(raw.split())
        if text.strip():
            self.parts.append(text)

    def handle_starttag(self, tag, attrs):
        if tag in {'script', 'style', 'noscript', 'svg'}:
            self.skip += 1
        elif not self.skip:
            if tag == 'pre':
                self.flush()
                self.pre += 1
            elif tag == 'br' and self.pre:
                self.buffer.append('\n')
            elif not self.pre and (tag in self.blocks or tag == 'br'):
                self.flush()

    def handle_endtag(self, tag):
        if tag in {'script', 'style', 'noscript', 'svg'} and self.skip:
            self.skip -= 1
        elif not self.skip:
            if tag == 'pre' and self.pre:
                self.flush()
                self.pre -= 1
            elif not self.pre and tag in self.blocks:
                self.flush()

    def handle_data(self, data):
        if not self.skip:
            self.buffer.append(data)


def extract_html_text(raw):
    parser = _Text()
    parser.feed(raw)
    parser.close()
    parser.flush()
    return '\n\n'.join(parser.parts)


def fetch_public_source(url,*,start=0,revision=None):
    """Pin a public address; no redirects, proxy, credentials or cookies."""
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        if parsed.scheme != 'https' or not host or parsed.username or parsed.password or parsed.port not in (None, 443):
            raise SourceError('Only public HTTPS sources are supported')
        addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
            raise SourceError('Source must resolve only to public addresses')
        pinned = addresses[0][4][0]

        class PinnedHTTPS(http.client.HTTPSConnection):
            def connect(self):
                self.sock = self._context.wrap_socket(socket.create_connection((pinned, 443), self.timeout), server_hostname=host)

        connection = PinnedHTTPS(host, timeout=15, context=ssl.create_default_context())
        try:
            connection.request('GET', (parsed.path or '/') + ('?' + parsed.query if parsed.query else ''), headers={
                'User-Agent': 'ContextBridge-Contest/1.0', 'Accept': 'text/html,text/plain,text/markdown', 'Accept-Encoding': 'identity'})
            response = connection.getresponse()
            content_type = response.getheader('Content-Type', '').split(';')[0].lower()
            if response.status != 200 or content_type not in {'text/html', 'text/plain', 'text/markdown'}:
                raise SourceError('Source did not return supported text; redirects are not followed')
            raw = response.read(512 * 1024 + 1)
            current=response.getheader('ETag') or response.getheader('Last-Modified')
            if len(raw) > 512 * 1024:
                raise SourceTooLarge(current)
            if response.getheader('Content-Encoding', 'identity') != 'identity':
                raise SourceError('Unsupported source encoding')
            text = raw.decode('utf-8', errors='replace')
            if content_type == 'text/html':
                text = extract_html_text(text)
            if not text.strip():
                raise SourceError('Source has no readable text')
            from otari_evidence import bounded_document
            if (start and not revision) or (revision is not None and current!=revision):
                raise SourceError('Continuation requires the original web revision')
            return {'url':url, 'title':host + (parsed.path or '/'),
                    **bounded_document(text,url,revision=current,start=start)}
        finally:
            connection.close()
    except SourceTooLarge:
        raise
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise SourceError('Public source could not be materialized') from exc
