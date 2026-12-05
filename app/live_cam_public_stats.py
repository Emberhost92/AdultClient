"""Read and validate public, account-independent Chaturbate statistics."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import html
from http.cookiejar import CookieJar
import json
from pathlib import Path
import re
import threading
import time
from urllib.parse import parse_qs, quote, urljoin, urlsplit

HOUR=3_600_000
DAY=24*HOUR
LINK=re.compile(r'''\bhref\s*=\s*["']([^"']+)["']''',re.I)


def plain(value):
    return ' '.join(html.unescape(re.sub(r'<[^>]+>', ' ', value or '')).split())


def tag(value, name):
    found=re.search(rf'<{name}\b[^>]*>(.*?)</{name}\s*>',value,re.I|re.S)
    return plain(found[1]) if found else ''


def value_number(value):
    if type(value) in (float,int) and 0<=value<=100_000_000:
        return value
    val=value.strip().replace(',','') if isinstance(value,str) else ''
    if re.fullmatch(r'\d{1,9}(?:\.\d{1,3})?',val):
        return float(val) if '.' in val else int(val)
    return None


def date_ms(value):
    try:
        dt=datetime.fromisoformat(value.replace('Z','+00:00'))
        return int(dt.replace(tzinfo=dt.tzinfo or timezone.utc).timestamp()*1000)
    except (AttributeError,TypeError,ValueError,OverflowError,OSError):
        return 0


def tables(document):
    for table in re.finditer(r'<table\b[^>]*>.*?</table\s*>',document,re.I|re.S):
        header=re.search(r'<thead\b[^>]*>(.*?)</thead\s*>',table[0],re.I|re.S)
        body=re.search(r'<tbody\b[^>]*>(.*?)</tbody\s*>',table[0],re.I|re.S)
        if not header or not body:
            continue
        headings=[plain(cell) for cell in re.findall(r'<th\b[^>]*>(.*?)</th\s*>',header[1],re.I|re.S)]
        rows=[re.findall(r'<t[dh]\b[^>]*>(.*?)</t[dh]\s*>',row,re.I|re.S)
              for row in re.findall(r'<tr\b[^>]*>(.*?)</tr\s*>',body[1],re.I|re.S)]
        yield table.start(),headings,rows


def cbmetrics(document, name, url):
    dataset=None
    for script in re.findall(r'''<script\b[^>]*type\s*=\s*["']application/ld\+json["'][^>]*>(.*?)</script\s*>''',document,re.I|re.S):
        try:
            graph=json.loads(script).get('@graph')
        except (ValueError,AttributeError):
            continue
        if not isinstance(graph,list):
            continue
        graph=[item for item in graph if isinstance(item,dict) and item.get('url')==url]
        profile=next((x for x in graph if x.get('@type')=='ProfilePage'),{})
        if not isinstance(profile.get('mainEntity'),dict) or profile['mainEntity'].get('identifier','').casefold()!=name.casefold():
            continue
        dataset=next((x for x in graph if x.get('@type')=='Dataset' and isinstance(x.get('creator'),dict) and x['creator'].get('name')=='CBMetrics'),None)
        if dataset:
            break
    source=date_ms(dataset.get('dateModified')) if dataset else 0
    if not source or not isinstance(dataset.get('variableMeasured'),list):
        return None
    labels={'Peak concurrent viewers':'Zuschauerspitze','Tracked hours, last 30 days':'Erfasste Stunden · 30 Tage','Tracked days, last 30 days':'Erfasste Tage · 30 Tage'}
    metrics=[]
    for item in dataset['variableMeasured']:
        if isinstance(item,dict) and item.get('name') in labels and value_number(item.get('value')) is not None:
            metrics.append([labels[item['name']],item['value']])
    daily={}
    def row_for(key,limit):
        stamp=date_ms(key)
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}',key or '') and 0<stamp<=source and source-stamp<=limit*DAY:
            return daily.setdefault(key,{'day':key})
        return None
    for _,head,rows in tables(document):
        if head[:4]==['Day','Peak viewers','Average','Hours tracked']:
            for row in rows:
                if len(row)<4:
                    continue
                when=re.search(r'''\bdatetime=["']([^"']+)["']''',row[0],re.I)
                target=row_for(when[1] if when else '',31)
                if target is None:
                    continue
                peak,average,hours=(value_number(plain(val)) for val in row[1:4])
                target.update(peak=peak,average=average if peak is None or average is None or average<=peak else None,
                              hours=hours if hours is not None and 0<=hours<=24 else None)
        elif head==['Date','Measured followers']:
            for day,count,*_ in (row for row in rows if len(row)>=2):
                target=row_for(plain(day),60)
                if target is not None:
                    target['followers']=value_number(plain(count))
    return {'at':source,'metrics':metrics,'daily':[daily[key] for key in sorted(daily,reverse=True)]}


def camrankings(document, name, url):
    if tag(document,'h1').casefold()!=name.casefold():
        return None
    heads=list(re.finditer(r'<h2\b[^>]*>(.*?)</h2\s*>',document,re.I|re.S))
    index=next((i for i,h in enumerate(heads) if plain(h[1]).casefold()==name.casefold()+' on chaturbate'),None)
    if index is None:
        return None
    end=heads[index+1].start() if index+1<len(heads) else len(document)
    for _,header,rows in tables(document[heads[index].end():end]):
        if header!=['Month','Avg Viewers','Hours','Peak','Days Active']:
            continue
        monthly=[]
        for month,avg,hours,peak,days,*_ in (row for row in rows if len(row)>=5):
            month=plain(month)
            values=[value_number(plain(avg)),value_number(plain(hours).rstrip('h')),value_number(plain(peak)),value_number(plain(days))]
            if re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])',month) and all(value is not None for value in values) and values[0]<=values[2] and values[1]<=744 and values[3]<=31:
                monthly.append([month,*values])
        return {'months':sorted(monthly,reverse=True)[:24]}
    return None


def official_link(document,name,url,chaturgram_redirect=False):
    for link in LINK.findall(document):
        target=urlsplit(urljoin(url,html.unescape(link)))
        if chaturgram_redirect and target.hostname in ('chaturgram.com','www.chaturgram.com') and target.path=='/go.php':
            target=urlsplit(parse_qs(target.query).get('url',[''])[0])
        if target.scheme=='https' and target.hostname=='chaturbate.com' and target.path.strip('/').casefold()==name.casefold():
            return True
        if chaturgram_redirect and target.scheme=='https' and target.hostname=='chaturbate.com' and target.path=='/in/':
            expected={name.casefold(),'fanclub/join/'+name.casefold()}
            if any(value.strip('/').casefold() in expected for value in parse_qs(target.query).get('next',[])):
                return True
    return False


def chaturgram(document,name,url):
    if tag(document,'h1').casefold()!=name.casefold() or not official_link(document,name,url,True):
        return None
    schedule=[]
    names=dict(zip(('Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday'),
                   ('Montag','Dienstag','Mittwoch','Donnerstag','Freitag','Samstag','Sonntag')))
    for slot,raw in re.findall(r'''<li\b[^>]*data-day\s*=\s*["']([^"']+)["'][^>]*>(.*?)</li\s*>''',document,re.I|re.S):
        detail=tag(raw,'b')[:100]
        if slot in names and detail:
            schedule.append([names[slot],detail])
    metric=re.search(r'<[^>]+class=["\'][^"\']*cgp-note[^"\']*["\'][^>]*>.*?<strong\b[^>]*>(.*?)</strong\s*>',document,re.I|re.S)
    fields=[['Zeitzone der Quelle',plain(metric[1])[:100]]] if metric and schedule else []
    return {'schedule':list(dict((key,value) for key,value in schedule).items()),'metrics':fields}


def livecamdata(document,name,url):
    if tag(document,'h1').casefold()!=name.casefold() or not official_link(document,name,url):
        return None
    match=re.search(r'\bDays Tracked\b.{0,220}?stat-value[^>]*>([\d,.]+)',document,re.I|re.S)
    days=value_number(match[1]) if match else None
    return {'metrics':[['Erfasste Tage',days]]} if days is not None else None


class PublicStatistics:
    def __init__(self, backend):
        self.b=backend
        self.folder=Path(backend['PROFILE'])/'cam_public_statistics'
        self.lock=threading.RLock()
        self.active=set()
        self.backoff={}

    def model(self,name,update=False):
        canonical=quote(name,safe='');lower=canonical.lower()
        sources=[('CBMetrics',f'https://cbmetrics.net/c/{lower}',cbmetrics),
                 ('Chaturgram',f'https://www.chaturgram.com/m/{canonical}',chaturgram),
                 ('CamRankings',f'https://camrankings.com/model/{lower}/',camrankings),
                 ('LiveCamData',f'https://livecamdata.com/model/{lower}/',livecamdata)]
        path=self.folder/(name.casefold()+'.json')
        with self.lock:
            cache=self.b['_cam_json_read'](path)
            if not update or name.casefold() in self.active:
                return [cache.get(title,{'title':title,'url':url}) for title,url,_ in sources]
            self.active.add(name.casefold())
        def read(source):
            title,url,parse=source
            old=cache.get(title,{})
            now=int(time.time()*1000)
            if now-old.get('fetchedAt',0)<HOUR or now<self.backoff.get((name.casefold(),title),0):
                return old or {'title':title,'url':url}
            try:
                def same_profile(address):
                    link=urlsplit(address)
                    return (link.scheme=='https' and link.hostname in ('www.chaturgram.com','chaturgram.com') and
                            link.port in (None,443) and link.username is None and link.path.casefold()==('/m/'+lower) and not link.query)
                status,body=self.b['_cam_exchange'](url,{'User-Agent':self.b['_CAM_UA'],'Accept':'text/html'},None,7,2_000_000,CookieJar(),
                    allow_redirects=False,redirect_check=same_profile if title=='Chaturgram' else None)
                result=parse(body.decode('utf-8','replace'),name,url) if status==200 else None
                if result and result.get('at',now)<old.get('at',0):
                    return old
                if result:
                    return {'title':title,'url':url,'at':now,'fetchedAt':now,**result}
                failure='Anbieter drosselt die Anfragen.' if status==429 else 'Keine zugeordneten Daten von der Quelle bestätigt.'
            except (OSError,ValueError,TypeError,AttributeError,KeyError):
                failure='Quelle vorübergehend nicht verfügbar.'
            with self.lock:
                self.backoff[name.casefold(),title]=now+600_000
                if len(self.backoff)>2000:self.backoff={key:expiry for key,expiry in self.backoff.items() if expiry>now}
            return {**old,'title':title,'url':url,'warning':failure}
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                result=list(pool.map(read,sources))
            self.b['_cam_json_write'](str(path),{item['title']:item for item in result})
            return result
        finally:
            with self.lock:
                self.active.discard(name.casefold())
