"""Resolve public profile videos without account credentials."""

import html
from html.parser import HTMLParser
import json
import re
from urllib.parse import parse_qs, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


PROVIDERS = {
    'camwhores': ('www.camwhores.tv', ('camwhores.tv', 'wpnrtnmrewunrtok.xyz', 'woopeedoopcmwhrs.xyz')),
    'leakgallery': ('leakgallery.com', ('cdn.leakgallery.com',)),
    'pornhub': ('www.pornhub.com', ('phncdn.com',)),
    'xvideos': ('www.xvideos.com', ('xvideos.com', 'xvideos-cdn.com', 'xvideos-cdn.net')),
    'hotleak': ('hotleak.vip', ('hotleak.vip',)),
    'leakedzone': ('leakedzone.com', ('leakedzone.com',)),
}
PAGE_HOSTS = {key: (host.removeprefix('www.'), 'www.'+host.removeprefix('www.'))
              for key, (host, _) in PROVIDERS.items()}
PAGE_HOSTS['xvideos'] += ('de.xvideos.com',)
MEDIA_MIME = {'video/mp4': 'mp4', 'video/webm': 'webm', 'application/vnd.apple.mpegurl': 'hls',
              'application/x-mpegurl': 'hls', 'audio/mpegurl': 'hls'}


def hostname(url):
    if not isinstance(url, str) or not url or len(url)>4096 or re.search(r'[\x00-\x20\\|]',url):
        return ''
    try:
        parts=urlsplit(url)
        if parts.scheme=='https' and parts.port in (None,443) and parts.username is None and parts.password is None:
            return parts.hostname or ''
    except ValueError:
        pass
    return ''


def belongs(provider, url, media=False):
    host=hostname(url)
    if not host or provider not in PROVIDERS:
        return False
    if not media:
        return host in PAGE_HOSTS[provider]
    return any(host==suffix or host.endswith('.'+suffix) for suffix in PROVIDERS[provider][1])


def kind(url, mime=''):
    path=urlsplit(url).path.lower()
    return MEDIA_MIME.get(mime.split(';',1)[0].strip().lower()) or next(
        (type_ for suffix,type_ in (('.mp4','mp4'),('.webm','webm'),('.m3u8','hls')) if path.endswith(suffix)), '')


def headers(provider):
    return {'User-Agent':'Mozilla/5.0', 'Referer':'https://'+PROVIDERS[provider][0]+'/'}


class RestrictedRedirect(HTTPRedirectHandler):
    def __init__(self, provider, media):
        self.provider=provider
        self.media=media

    def redirect_request(self, req, fp, code, message, response_headers, newurl):
        if not belongs(self.provider,newurl,self.media):
            fp.close()
            raise ValueError('Weiterleitung verlässt die öffentliche Videoquelle.')
        return super().redirect_request(req, fp, code, message, response_headers, newurl)


def open_source(provider, url, media=False, byte_range=''):
    if not belongs(provider,url,media):
        raise ValueError('Ungültige Adresse der öffentlichen Videoquelle.')
    request_headers=headers(provider)
    if media and re.fullmatch(r'bytes=\d*-\d*',byte_range):
        request_headers['Range']=byte_range
    return build_opener(RestrictedRedirect(provider,media)).open(Request(url,headers=request_headers),timeout=12)


class VideoDeclaration(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.urls=[]
        self.in_video=False

    def handle_starttag(self, name, attributes):
        values=dict(attributes)
        if name=='video':
            self.in_video=True
        if name=='video' or name=='source' and self.in_video:
            self.urls.append((values.get('src') or '', values.get('type') or ''))

    def handle_endtag(self,name):
        if name=='video':
            self.in_video=False


def declarations(provider, document):
    parser=VideoDeclaration()
    parser.feed(document)
    yield from parser.urls
    for data in re.findall(r'''<script\b[^>]*type=["']application/ld\+json["'][^>]*>(.*?)</script\s*>''', document, re.I|re.S):
        try:
            data=json.loads(data)
        except ValueError:
            continue
        for item in (data if isinstance(data,list) else [data]):
            if isinstance(item,dict) and item.get('@type')=='VideoObject' and isinstance(item.get('contentUrl'),str):
                yield item['contentUrl'],''
    fields={
        'camwhores': [(r"\bvideo_url\s*:\s*'([^']+)'", '')],
        'pornhub': [(r'"format"\s*:\s*"hls"\s*,\s*"videoUrl"\s*:\s*"([^"]+)"','application/vnd.apple.mpegurl')],
        'xvideos': [(r"setVideoHLS\('([^']+)'\)",'application/vnd.apple.mpegurl'),(r"setVideoUrlHigh\('([^']+)'\)",'video/mp4')],
    }
    for expression,mime in fields.get(provider,[]):
        for value in re.findall(expression,document):
            yield value.replace(r'\/', '/'),mime


def resolve(link, file=''):
    provider=next((key for key in PROVIDERS if belongs(key,link)),None)
    if not provider:
        return None
    if belongs(provider,file,True) and kind(file):
        return {'provider':provider,'url':file,'kind':kind(file)}
    page=link
    if provider=='pornhub':
        parsed=urlsplit(link)
        key=parse_qs(parsed.query).get('viewkey',[''])[0] or parsed.path.removeprefix('/embed/')
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}',key):
            return None
        page='https://www.pornhub.com/embed/'+key
    with open_source(provider,page) as response:
        document=response.read(2_000_000).decode('utf-8','replace')
        page=response.geturl()
    for value,mime in declarations(provider,document):
        if not value:
            continue
        url=urljoin(page,html.unescape(value))
        if belongs(provider,url,True) and kind(url,mime):
            return {'provider':provider,'url':url,'kind':kind(url,mime)}
    return None
