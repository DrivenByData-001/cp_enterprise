"""Bounded public-web retrieval. DNS is validated and pinned for every redirect."""
import http.client
import ipaddress
import json
import re
import socket
import ssl
import time
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit


def canonical_url(url: str | None) -> str:
    if not url:
        return ''
    try:
        p = urlsplit(url.strip())
    except ValueError:
        return ''
    query = [(k, v) for k, v in parse_qsl(p.query) if not k.lower().startswith('utm_') and k.lower() not in ('fbclid', 'gclid')]
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip('/'), urlencode(sorted(query)), ''))


class PageText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hidden = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style', 'noscript', 'svg'):
            self.hidden += 1
        if tag in ('p', 'div', 'li', 'br', 'h1', 'h2', 'h3') and not self.hidden:
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if tag in ('script', 'style', 'noscript', 'svg'):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def html_text(html: str) -> str:
    parser = PageText()
    parser.feed(html)
    return '\n'.join(line.strip() for line in ''.join(parser.parts).splitlines() if line.strip())


def posting_text(html: str) -> str:
    # Prefer structured job content over cookie notices and navigation.
    for script in re.findall(r'<script\b[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html, re.I | re.S):
        try:
            queue = [json.loads(script)]
        except (ValueError, TypeError):
            continue
        while queue:
            item = queue.pop()
            if isinstance(item, list):
                queue.extend(item)
            elif isinstance(item, dict):
                if 'JobPosting' in str(item.get('@type', '')) and item.get('description'):
                    org = item.get('hiringOrganization', {})
                    extra = [f'{key}: {json.dumps(item[key], ensure_ascii=False)}' for key in
                             ('validThrough', 'jobLocation', 'employmentType', 'baseSalary', 'qualifications', 'skills', 'responsibilities', 'experienceRequirements') if item.get(key)]
                    return '\n'.join(str(x) for x in [item.get('title', ''), org.get('name', '') if isinstance(org, dict) else org,
                        'Posting date: ' + str(item.get('datePosted', 'unknown')), html_text(str(item['description'])), *extra] if x)
                queue.extend(v for v in item.values() if isinstance(v, (list, dict)))
    return html_text(html)


def public_address(url: str):
    p = urlsplit(url)
    if p.scheme not in ('http', 'https') or not p.hostname or p.username or p.password:
        raise ValueError('Use a public HTTP or HTTPS posting URL.')
    port = p.port or (443 if p.scheme == 'https' else 80)
    if port not in (80, 443):
        raise ValueError('Posting URLs must use standard web ports.')
    addresses = socket.getaddrinfo(p.hostname, port, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
        raise ValueError('This address is not a public posting website.')
    return p, port, addresses[0][4][0]


def fetch_posting(url: str) -> str:
    deadline = time.monotonic() + 25
    for _ in range(4):
        p, port, address = public_address(url)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError('The website took too long. Paste the posting text instead.')
        connection = http.client.HTTPConnection(p.hostname, port, timeout=min(8, remaining))
        # Connect to the validated address, preserving Host and TLS hostname verification.
        sock = socket.create_connection((address, port), timeout=min(8, remaining))
        try:
            connection.sock = ssl.create_default_context().wrap_socket(sock, server_hostname=p.hostname) if p.scheme == 'https' else sock
            connection.request('GET', urlunsplit(('', '', p.path or '/', p.query, '')),
                               headers={'User-Agent': 'CareerNavigator/1.0', 'Accept-Encoding': 'identity'})
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader('Location')
                if not location:
                    raise ValueError('The website returned an invalid redirect.')
                url = urljoin(url, location)
                continue
            if response.status != 200:
                raise ValueError('The website did not allow reading this posting. Paste its text instead.')
            if not any(t in response.getheader('Content-Type', '') for t in ('text/html', 'text/plain')):
                raise ValueError('This link is not a readable web page. Upload the document instead.')
            chunks, size = [], 0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError('The website took too long. Paste the posting text instead.')
                connection.sock.settimeout(min(8, remaining)) if connection.sock else None
                chunk = response.read1(65536)
                if not chunk:
                    break
                size += len(chunk)
                if size > 2_000_000:
                    raise ValueError('This page is too large. Paste the posting text instead.')
                chunks.append(chunk)
            text = posting_text(b''.join(chunks).decode('utf-8', errors='replace'))
            if len(text) < 120 or len(text) > 80000:
                raise ValueError('No usable job specification was found. Paste the posting text instead.')
            return text
        finally:
            connection.close()
            sock.close()
    raise ValueError('Too many website redirects. Paste the posting text instead.')
