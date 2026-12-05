"""Public catalogue history. Coverage is stored with every observation."""

from collections import defaultdict
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import threading
import time

HOUR = 3_600_000
DAY = 24 * HOUR


def nonnegative(value):
    return max(0, min(100_000_000, value)) if type(value) is int else 0


def profile_sample(row, instant, groups=None):
    seconds = nonnegative(row.get('seconds'))
    return {'at': instant, 'viewers': nonnegative(row.get('viewers')), 'followers': nonnegative(row['followers']) if type(row.get('followers')) is int else None,
            'start': instant-seconds*1000 if seconds else 0, 'source': 'Adult Client', **(groups or {})}


def aggregate(rows, instant, coverage):
    totals = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    viewers = []
    bands = [0, 0, 0, 0]
    for row in rows:
        count = nonnegative(row.get('viewers'))
        viewers.append(count)
        bands[0 if count<50 else 1 if count<200 else 2 if count<1000 else 3] += 1
        fields = {'countries': [row.get('country') or 'Unbekannt'], 'categories': [row.get('gender') or 'Unbekannt'],
                  'tags': row.get('tags') or [], 'languages': row.get('languages') or []}
        for field, names in fields.items():
            for name in set(names):
                if isinstance(name, str) and name:
                    result = totals[field][name[:80]]
                    result[0] += 1
                    result[1] += count
    result = {'at':instant, 'hour':instant//HOUR*HOUR, 'coverage':coverage, 'source':'Adult Client', 'rooms':len(rows),
              'viewers':sum(viewers), 'top10Viewers':sum(sorted(viewers,reverse=True)[:10]), 'bands':bands,
              'newMarked':sum(bool(row.get('new') or 'NEW' in (row.get('badges') or [])) for row in rows)}
    for field in ('countries','categories','tags','languages'):
        ordered = sorted(totals[field].items(), key=lambda item:(-item[1][0],item[0]))[:350]
        result[field] = [{'name':name,'rooms':counts[0],'viewers':counts[1]} for name,counts in ordered]
    return result


class TrendsArchive:
    def __init__(self, profile):
        self.path = Path(profile) / 'cam_trends.sqlite3'
        self.lock = threading.RLock()
        self.sweep = {}
        self.next_offset = None
        self.sweep_at = 0
        self.pruned = 0
        with closing(self.connect()) as db, db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS hours(hour INTEGER PRIMARY KEY, payload TEXT NOT NULL, members TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS samples(id TEXT NOT NULL, hour INTEGER NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(id,hour));
                CREATE INDEX IF NOT EXISTS sample_hours ON samples(hour);
                CREATE TABLE IF NOT EXISTS seen(id TEXT PRIMARY KEY, first INTEGER NOT NULL, last INTEGER NOT NULL);
            ''')

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.execute('PRAGMA busy_timeout=5000')
        return db

    def sample(self, db, rows, instant, tracked, stats=None):
        hour = instant//HOUR*HOUR
        countries = {row['name']:row for row in (stats or {}).get('countries',[])}
        categories = {row['name']:row for row in (stats or {}).get('categories',[])}
        values = []
        for row in rows:
            identity = row['name'].lower()
            if identity not in tracked:
                continue
            data={}
            for prefix,group in [('country',countries.get(row.get('country'))),('category',categories.get(row.get('gender')))]:
                if group and group['rooms']:
                    data[prefix+'Total']=group['viewers'];data[prefix+'Rooms']=group['rooms']
            values.append((identity,hour,json.dumps(profile_sample(row,instant,data),separators=(',',':'))))
        db.executemany('''INSERT INTO samples VALUES(?,?,?) ON CONFLICT(id,hour) DO UPDATE SET
            payload=json_patch(samples.payload, json_object(
                'countryTotal',coalesce(json_extract(excluded.payload,'$.countryTotal'),json_extract(samples.payload,'$.countryTotal')),
                'countryRooms',coalesce(json_extract(excluded.payload,'$.countryRooms'),json_extract(samples.payload,'$.countryRooms')),
                'categoryTotal',coalesce(json_extract(excluded.payload,'$.categoryTotal'),json_extract(samples.payload,'$.categoryTotal')),
                'categoryRooms',coalesce(json_extract(excluded.payload,'$.categoryRooms'),json_extract(samples.payload,'$.categoryRooms'))))
            WHERE json_type(excluded.payload,'$.countryRooms') IS NOT NULL OR json_type(excluded.payload,'$.categoryRooms') IS NOT NULL''',values)

    def page(self, offset, rows, count, tracked, instant=None):
        """Record consecutive affiliate pages without generating additional provider calls."""
        instant = instant or int(time.time()*1000)
        hour = instant//HOUR*HOUR
        live = [row for row in rows if row.get('name') and row.get('online') is True]
        with self.lock:
            if offset==0:
                self.sweep={};self.next_offset=0;self.sweep_at=instant
            contiguous = self.next_offset==offset and instant-self.sweep_at<30*60_000
            if contiguous:
                self.sweep.update({row['name'].lower():row for row in live})
                self.next_offset=offset+60
            else:
                self.sweep={};self.next_offset=None
            finished=contiguous and count<60
            bounded=contiguous and offset+60>5000
            with closing(self.connect()) as db, db:
                existing=db.execute('SELECT payload FROM hours WHERE hour=?',(hour,)).fetchone()
                current=json.loads(existing[0]) if existing else None
                if finished or bounded:
                    coverage='complete' if finished else 'partial'
                    report=aggregate(list(self.sweep.values()),instant,coverage)
                    report['from']=self.sweep_at
                    members=set(self.sweep)
                    if finished and current and current['coverage']=='complete':
                        self.sample(db,live,instant,tracked)
                    elif current is None or current['coverage']!='complete':
                        report.update(self.changes(db,members,instant) if finished else {})
                        self.write_hour(db,report,members)
                        self.sample(db,list(self.sweep.values()),instant,tracked,report)
                    self.sweep={};self.next_offset=None
                else:
                    self.sample(db,live,instant,tracked)
                    if current is None and offset==0 and live:
                        self.write_hour(db,aggregate(live,instant,'partial'),set())
                if hour-self.pruned>=DAY:
                    db.execute('DELETE FROM hours WHERE hour<?',(hour-366*DAY,))
                    db.execute('DELETE FROM samples WHERE hour<?',(hour-100*DAY,))
                    self.pruned=hour

    @staticmethod
    def write_hour(db, report, members):
        db.execute('INSERT OR REPLACE INTO hours VALUES(?,?,?)',(report['hour'],json.dumps(report,separators=(',',':')),json.dumps(sorted(members))))

    @staticmethod
    def changes(db, members, instant):
        previous=db.execute("SELECT members FROM hours WHERE json_extract(payload,'$.coverage')='complete' ORDER BY hour DESC LIMIT 1").fetchone()
        prior=set(json.loads(previous[0])) if previous else None
        seen=dict(db.execute('SELECT id,last FROM seen'))
        first=sum(identity not in seen for identity in members)
        returned=sum(instant-seen[identity]>=14*DAY for identity in members if identity in seen)
        db.executemany('INSERT INTO seen VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET last=excluded.last',
                       ((identity,instant,instant) for identity in members))
        return {'first':first,'returned':returned,'arrived':len(members-prior) if prior is not None else None,
                'left':len(prior-members) if prior is not None else None}

    def catalogue(self, days):
        after=int(time.time()*1000)-days*DAY
        with self.lock, closing(self.connect()) as db:
            return [json.loads(row[0]) for row in db.execute('SELECT payload FROM hours WHERE hour>=? ORDER BY hour',(after,))]

    def model(self, name):
        after=int(time.time()*1000)-90*DAY
        with self.lock, closing(self.connect()) as db:
            return [json.loads(row[0]) for row in db.execute('SELECT payload FROM samples WHERE id=? AND hour>=? ORDER BY hour',(name.lower(),after))]
