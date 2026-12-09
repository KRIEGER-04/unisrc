"""Original live tweet acquisition; transport, media storage and rendering are injected."""
from __future__ import annotations

import datetime as dt
import json
import re
import time
import urllib.error
import urllib.request
from typing import Callable
from urllib.parse import urlparse

from .tweet_identity import live_status_id, live_node_id, live_date_fields, normalize_twitter_author_key, twitter_key_from_url


LIVE_TWEET_SETTINGS = {
    'translateToLanguage': 'en', 'includeTweetDate': True,
    'mediaMode': 'all', 'mediaWidth': 600, 'imageSize': 'medium',
    'downloadMediaLocally': True, 'mediaAttachmentsFolder': 'reference/tweets/assets',
    'includeCommunityNote': True, 'includeMetrics': False,
    'includeAuthorBio': False, 'metadataAtTop': False,
}
LIVE_JSON_LIMIT = 32 * 1024 * 1024
LIVE_MEDIA_LIMIT = 256 * 1024 * 1024


def live_check_http_url(url, media=False):
    p = urlparse(url)
    host = p.hostname or ''
    allowed = (host == 'twimg.com' or host.endswith('.twimg.com')) if media else host in ('api.fxtwitter.com', 'publish.twitter.com')
    if p.scheme != 'https' or not allowed or p.username or p.password or p.port not in (None, 443):
        raise ValueError('unexpected tweet API/media URL')


def live_http(url, *, media=False, retries=2):
    # Validate redirects too. Never retrieve arbitrary media hosts from API JSON.
    class CheckedRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            live_check_http_url(newurl, media)
            return super().redirect_request(req, fp, code, msg, headers, newurl)
    live_check_http_url(url, media)
    opener = urllib.request.build_opener(CheckedRedirect())
    limit = LIVE_MEDIA_LIMIT if media else LIVE_JSON_LIMIT
    timeout = 60 if media else 15
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'ingest-source/1.0 (local tweet archive)', 'Accept': '*/*' if media else 'application/json'})
            with opener.open(req, timeout=timeout) as response:
                live_check_http_url(response.geturl(), media)
                if response.status != 200:
                    raise ValueError(f'HTTP {response.status}')
                size = response.headers.get('Content-Length')
                if size and int(size) > limit:
                    raise ValueError('tweet response exceeds archive size limit')
                chunks = []
                total = 0
                started = time.monotonic()
                while True:
                    block = response.read(min(256 * 1024, limit + 1 - total))
                    if not block:
                        break
                    chunks.append(block)
                    total += len(block)
                    if total > limit or time.monotonic() - started > timeout * 3:
                        raise ValueError('tweet response exceeds size/time limit')
                if size and total != int(size):
                    raise ValueError('incomplete tweet response')
                return b''.join(chunks)
        except urllib.error.HTTPError as exc:
            # A missing translation/thread is normal; do not retry 404s.
            if exc.code not in (408, 429, 500, 502, 503, 504) or attempt + 1 == retries:
                raise
            if exc.code == 429:
                # Avoid repeatedly hammering a rate-limited endpoint.
                raise
        except (OSError, TimeoutError) as exc:
            if attempt + 1 == retries:
                raise
        time.sleep(1)


def live_media_extension(b):
    if b.startswith(b'\xff\xd8\xff'): return 'jpg'
    if b.startswith(b'\x89PNG\r\n\x1a\n'): return 'png'
    if b.startswith((b'GIF87a', b'GIF89a')): return 'gif'
    if b.startswith(b'RIFF') and b[8:12] == b'WEBP': return 'webp'
    if len(b) >= 12 and b[4:8] == b'ftyp':
        brand = b[8:12]
        if brand in (b'avif', b'avis'): return 'avif'
        if brand in (b'heic', b'heix', b'mif1', b'msf1'): return 'heic'
        return 'mov' if brand == b'qt  ' else 'mp4'
    if b.startswith(b'\x1a\x45\xdf\xa3'): return 'webm'
    raise ValueError('unsupported or invalid image/video response')


class LiveTweetFetcher:
    def __init__(self, settings: dict, *, transport: Callable[..., bytes],
                 archive_media: Callable[[bytes, str], str],
                 embed_local: Callable[[str, str], str],
                 clock: Callable[[], str],
                 warn: Callable[[str], None],
                 escape_text: Callable[[str], str] = lambda value: value,
                 remote_embed: Callable[[str, str], str] | None = None):
        self.settings = settings
        self.transport = transport
        self.archive_media = archive_media
        self.embed_local = embed_local
        self.clock = clock
        self.warn = warn
        self.escape_text = escape_text
        self.remote_embed = remote_embed
        self.downloads: dict[str, str] = {}
        self.failed_downloads: set[str] = set()
        self.responses: list[dict] = []
        self.raw_responses: list[tuple[str, bytes]] = []
        self.media: list[dict] = []

    def request_json(self, url, retries=2):
        raw = self.transport(url, retries=retries)
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            raise ValueError('invalid tweet API response')
        # Immutable evidence: clone before adding translations to API objects.
        self.responses.append({'url': url, 'response': json.loads(json.dumps(obj))})
        self.raw_responses.append((url, raw))
        return obj

    def fx_json(self, endpoint, *, translated=True):
        lang = self.settings['translateToLanguage'] if translated else ''
        for suffix in (('/' + lang, '') if lang else ('',)):
            try:
                result = self.request_json('https://api.fxtwitter.com' + endpoint + suffix)
                if result.get('code') == 200:
                    return result
            except Exception as exc:
                if isinstance(exc, urllib.error.HTTPError) and exc.code == 429:
                    raise  # no translation/fallback loop while rate limited
        return None

    @staticmethod
    def text(node):
        translated = node.get('translation') or {}
        return str(translated.get('text') or node.get('text') or '')

    def translate(self, node):
        lang = self.settings['translateToLanguage']
        if not lang:
            return
        for t in (node, node.get('quote')):
            if not isinstance(t, dict) or not live_node_id(t) or t.get('translation') or str(t.get('lang') or '').lower() == lang:
                continue
            try:
                response = self.request_json('https://api.fxtwitter.com/i/status/' + live_node_id(t) + '/' + lang)
                item = response.get('tweet') or {}
                if response.get('code') == 200 and live_node_id(item) == live_node_id(t) and item.get('translation'):
                    t['translation'] = item['translation']
            except Exception:
                pass  # translation is best effort; retain original text

    def media_urls(self, node):
        mode = self.settings['mediaMode']
        media = node.get('media') or {}
        if mode == 'none' or not isinstance(media, dict):
            return []
        photos = media.get('photos') or []
        videos = media.get('videos') or []
        items = photos if mode == 'images' else (photos + videos or media.get('all') or [])
        return list(dict.fromkeys(m['url'] for m in items if isinstance(m, dict) and isinstance(m.get('url'), str) and m['url']))

    def download(self, url: str) -> str:
        if url in self.downloads:
            return self.downloads[url]
        if url in self.failed_downloads:
            raise ValueError('media request already failed in this capture')
        try:
            live_check_http_url(url, True)
            data = self.transport(url, media=True)
            self.downloads[url] = self.archive_media(data, live_media_extension(data))
        except Exception:
            self.failed_downloads.add(url)
            raise
        return self.downloads[url]

    def media_embed(self, url):
        from urllib.parse import parse_qsl, urlencode, urlunparse
        sized = url
        p = urlparse(url)
        if p.hostname == 'pbs.twimg.com':
            q = dict(parse_qsl(p.query, keep_blank_values=True)); q['name'] = self.settings['imageSize']
            sized = urlunparse(p._replace(query=urlencode(q)))
        width = int(self.settings['mediaWidth'])
        suffix = f'|{width}' if width else ''
        record = {'url': url, 'requested_url': sized}
        self.media.append(record)
        if self.settings['downloadMediaLocally']:
            for attempt in dict.fromkeys((sized, url)):
                try:
                    local = self.download(attempt)
                    record.update(requested_url=attempt, local_path=local)
                    record.pop('error', None)
                    return self.embed_local(local, suffix)
                except Exception as exc:
                    record['error'] = str(exc)
        if self.remote_embed is not None:
            return self.remote_embed(sized, suffix)
        return f'![Embedded Media{suffix}]({sized})'

    def render(self, node, depth=0):
        result = self.escape_text(self.text(node))
        for url in self.media_urls(node):
            result += '\n\n' + self.media_embed(url)
        quote = node.get('quote')
        if isinstance(quote, dict) and depth < 12:
            author = quote.get('author') or {}
            who = self.escape_text(str(author.get('screen_name') or author.get('name') or 'Unknown'))
            result += f'\n\n> [!quote] Quoting @{who}\n> ' + self.render(quote, depth+1).replace('\n', '\n> ')
        if self.settings['includeCommunityNote'] and isinstance(node.get('community_note'), str) and node['community_note']:
            result += '\n\n> [!warning] Community Note:\n> ' + self.escape_text(node['community_note']).replace('\n', '\n> ')
        return result

    @staticmethod
    def parent(node):
        reply = node.get('replying_to')
        if isinstance(reply, dict):
            return str(reply.get('post') or ''), str(reply.get('screen_name') or '').lower()
        return str(node.get('replying_to_status') or ''), str(reply or '').lower()

    def fx_data(self, url, sid):
        # Prefer the un-translated thread endpoint: it preserves long posts.
        thread_response = self.fx_json('/2/thread/' + sid, translated=False)
        focal = (thread_response or {}).get('status')
        if isinstance(focal, dict) and live_node_id(focal) == sid:
            author = focal.get('author') or thread_response.get('author') or {}
            thread = [t for t in (thread_response.get('thread') or []) if isinstance(t, dict)]
            # De-duplicate repeated statuses but preserve source order; ensure
            # the focal status is actually included even on odd API responses.
            seen = set(); unique = []
            for t in thread or [focal]:
                tid = live_node_id(t)
                if tid and tid in seen: continue
                if tid: seen.add(tid)
                unique.append(t)
            if sid not in seen: unique.append(focal)
            thread = unique
        else:
            response = self.fx_json('/i/status/' + sid)
            focal = (response or {}).get('tweet')
            if not isinstance(focal, dict) or live_node_id(focal) != sid:
                raise ValueError('FxTwitter did not return the requested status')
            author = focal.get('author') or {}
            thread = [focal]; seen = {sid}
            who = normalize_twitter_author_key(author.get('screen_name'))
            current = focal
            while who and len(thread) < 50:
                parent, handle = self.parent(current)
                if handle != who or not re.fullmatch(r'\d{1,25}', parent) or parent in seen:
                    break
                result = self.fx_json('/i/status/' + parent)
                node = (result or {}).get('tweet')
                if not isinstance(node, dict) or live_node_id(node) != parent or normalize_twitter_author_key((node.get('author') or {}).get('screen_name')) != who:
                    break
                seen.add(parent); thread.insert(0, node); current = node
                time.sleep(.5)
        for t in thread:
            self.translate(t)
        rendered_focal = next((t for t in thread if live_node_id(t) == sid), focal)
        handle = str(author.get('screen_name') or '')
        if not normalize_twitter_author_key(handle):
            handle = ''
        canonical_url = focal.get('url') or url
        if live_status_id(canonical_url) != sid:
            raise ValueError('FxTwitter returned a different status URL')
        date, iso = live_date_fields(focal.get('created_at'), self.settings['includeTweetDate'])
        return dict(url=canonical_url, author_name=author.get('name') or handle or 'Unknown',
                    author_screen_name=handle, author_url='https://x.com/'+handle if handle else '',
                    tweet_text=self.text(rendered_focal), thread_texts=[self.render(t) for t in thread],
                    tweet_date=date, tweet_date_iso=iso, media_urls=[], community_note=None,
                    metrics={k: focal.get(k) or 0 for k in ('likes','reposts','replies','views','bookmarks')},
                    author_bio={k: author.get(k) or default for k, default in (('description',''),('location',''),('followers',0))})

    def oembed_data(self, url, sid):
        from html.parser import HTMLParser
        from urllib.parse import urlencode
        # Parse only the actual tweet paragraph and anchors in its blockquote.
        class TweetHTML(HTMLParser):
            def __init__(self):
                super().__init__(convert_charrefs=True)
                self.inside = self.paragraph = self.anchor = False
                self.body = []; self.links = []; self.current = []
            def handle_starttag(self, tag, attrs):
                if tag == 'blockquote' and 'twitter-tweet' in dict(attrs).get('class','').split(): self.inside = True
                if self.inside:
                    if tag == 'p': self.paragraph = True
                    if tag == 'br' and self.paragraph: self.body.append('\n')
                    if tag == 'a': self.anchor = True; self.current = []
            def handle_endtag(self, tag):
                if tag == 'p': self.paragraph = False
                if tag == 'a' and self.anchor: self.links.append(''.join(self.current)); self.anchor = False
                if tag == 'blockquote': self.inside = False
            def handle_data(self, value):
                if self.inside and self.paragraph: self.body.append(value)
                if self.inside and self.anchor: self.current.append(value)
        obj = self.request_json('https://publish.twitter.com/oembed?' + urlencode({'url':url,'omit_script':'true'}), retries=3)
        actual = obj.get('url') or url
        if live_status_id(actual) != sid: raise ValueError('oEmbed returned a different status URL')
        parser = TweetHTML(); parser.feed(obj.get('html') or '')
        text = re.sub(r'(?:\s*https://t\.co/\w+)+\s*$', '', ''.join(parser.body)).strip()
        if not text: raise ValueError('oEmbed returned no tweet text')
        date = None; iso = None
        for link in reversed(parser.links):
            for fmt in ('%B %d, %Y','%b %d, %Y'):
                try:
                    iso = dt.datetime.strptime(link.strip(),fmt).date().isoformat(); date = link.strip(); break
                except ValueError: pass
            if iso: break
        author_url = obj.get('author_url') or ''
        return dict(url=actual, author_name=obj.get('author_name') or 'Unknown', author_url=author_url,
                    author_screen_name=twitter_key_from_url(author_url), tweet_text=text, thread_texts=[text],
                    tweet_date=date, tweet_date_iso=iso)

    def fetch(self, url):
        sid = live_status_id(url)
        capture = dict(schema_version=1, fetched_at=self.clock(), requested_url=url, provider='fxtwitter',
                       responses=self.responses, media=self.media, media_inventory='available')
        try:
            result = self.fx_data(url, sid)
        except Exception as exc:
            if isinstance(exc, urllib.error.HTTPError) and exc.code == 429:
                raise ValueError('FxTwitter rate limited; retry later') from exc
            self.warn(f'warning: FxTwitter failed ({exc}); trying partial oEmbed capture')
            capture.update(provider='oembed', media_inventory='unavailable')
            result = self.oembed_data(url, sid)
        if not result.get('tweet_text') and not self.media and not any(result.get('thread_texts') or []):
            raise ValueError('API returned neither tweet text nor media')
        result['capture'] = capture
        if any(m.get('error') for m in self.media):
            self.warn('warning: some tweet media could not be archived; remote links retained')
        return result
