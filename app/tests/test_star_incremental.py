import ast
import hashlib
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
from star_discovery import DiscoveryQueue
from star_library import SourceLibrary
from star_runtime import StarRuntime
from star_stashbox import SCENE_CHANGES, SCHEMA_VERSION, StashBox
from star_store import StarStore


def server_functions(*names, **scope):
    tree = ast.parse((APP/'server.py').read_text(encoding='utf-8'))
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    if len(functions) != len(names):
        raise AssertionError('The fixture must load precisely the named functions')
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(APP/'server.py'), 'exec'), scope)
    return scope


class IncrementalModelTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = StarStore(self.root)
        self.addCleanup(self.store.close)
        self.runtime = StarRuntime(self.store)
        app = SimpleNamespace(star_index=lambda: {'cards': []}, _star_people_cards=list, _star_trend_cards=list)
        sources = SimpleNamespace(catalog=list, models=SimpleNamespace(catalog=list))
        self.service = SimpleNamespace(runtime=self.runtime, app=app, sources=sources,
                                       filters=SimpleNamespace(invalidate=Mock()),
                                       enrich_sources=Mock(), expand_images=Mock(return_value=False))
        self.service.boxes = StashBox(self.service)
        self.library = self.service.library = SourceLibrary(self.service)
        self.library._identity_index = lambda: ({}, {})

    def test_description_jobs_skip_saved_and_distinguish_missing_from_temporary(self):
        records = {'saved': {'ok': True, 'at': 1}, 'missing': {'reason': 'missing', 'at': 1},
                   'retry': {'reason': 'timeout', 'at': 1}, 'waiting': {'reason': 'timeout', 'at': time.time()}}
        functions = server_functions('_babe_library_pending', '_star_extra_stale', _star_extra_get=records.get,
                                     _star_runtime=self.runtime, time=time)
        pending = functions['_babe_library_pending']
        self.assertEqual([key for key in ('saved', 'missing', 'retry', 'waiting', 'new') if pending(key)], ['retry', 'new'])

    def test_translation_reuses_old_matching_text_and_selects_changed_or_new(self):
        state = {'profiles': {}, 'lang': {}}
        rows = [{'id':'same', 'name':'Same', 'bio':'Same text'}, {'id':'edited', 'name':'Edited', 'bio':'New text'},
                {'id':'new', 'name':'New', 'bio':'A new text'}]
        service = SimpleNamespace(library=SimpleNamespace(translation_targets=lambda: iter([('src:test:1', 'Source name', 'Source biography')])),
                                  translation_targets=lambda: iter([('secondary', 'Secondary source', True)]))
        funcs = server_functions('_star_lang_targets', '_star_lang_blob', '_star_lang_stamp',
                                 '_star_source_bio', '_star_lang_get', '_star_lang_fresh',
                                 _star_extra_load=lambda: state, _star_service=lambda: service,
                                 star_index=lambda: {'rows': rows}, hashlib=hashlib, time=time)
        stamp = funcs['_star_lang_stamp']
        state['lang'] = {key: {'ok':True, 'stamp':stamp({'bio':text}), 'at':1}
                         for key,text in [('same', 'Same text'), ('edited', 'Original text')]}
        pending, ready = funcs['_star_lang_targets']()
        self.assertEqual(ready, 1)
        self.assertEqual({key for key, _ in pending}, {'edited', 'new', 'secondary', 'src:test:1'})
        self.assertTrue(funcs['_star_lang_fresh'](state['lang']['same'], stamp({'bio':'Same text'})))

    def test_discovery_resumes_and_only_queues_new_or_modified_urls(self):
        source = self.root/'sitemap.xml'
        def write(entries):
            source.write_text('<urlset>'+''.join(f'<url><loc>https://www.babepedia.com/babe/{name}</loc><lastmod>{date}</lastmod></url>'
                                               for name, date in entries)+'</urlset>', encoding='utf-8')
        queue = DiscoveryQueue(self.store)
        write([('Completed', '2026-01-01'), ('Interrupted', '2026-01-01')])
        self.assertEqual(queue.seed(source, 'test'), 2)
        while (url := queue.claim()) and not url.endswith('/Interrupted'):
            queue.complete(url)
        self.assertTrue(url.endswith('/Interrupted'))
        after_restart = DiscoveryQueue(self.store)
        self.assertEqual(after_restart.claim(), url)
        after_restart.complete(url)
        while url := after_restart.claim():
            after_restart.complete(url)
        write([('Completed', '2026-01-01'), ('Interrupted', '2026-02-01'), ('New', '2026-02-01')])
        after_restart.seed(source, 'test')
        claimed = set()
        while url := after_restart.claim():
            claimed.add(url.rsplit('/',1)[1])
            after_restart.complete(url)
        self.assertEqual(claimed, {'Interrupted', 'New'})
        self.assertEqual(after_restart.status()['done'], 3)

    def test_catalogue_keeps_known_details_and_enrichment_claims_only_pending(self):
        first = {'id':'a', 'name':'Model A', 'birth_date':'1970-01-01'}
        with self.store.lock,self.store.db:
            self.library.upsert('data18', first, 'first')
            self.store.db.execute("UPDATE source_enrichment SET state='done'")
            self.assertFalse(self.library.upsert('data18', {**first, 'name':'Changed in listing'}, 'next'))
            self.library.upsert('data18', {**first, 'id':'b', 'name':'Model B'}, 'next')
        self.assertEqual(self.library.profile('src:data18:a')['name'], 'Model A')
        self.assertTrue(self.library.enrich_step())
        self.service.enrich_sources.assert_called_once_with('src:data18:b', 'Model B')
        self.assertFalse(self.library.enrich_step())

    def test_completed_catalogue_uses_only_recent_entries_for_timestamp_source(self):
        baseline = '2026-01-02T00:00:00Z'
        with self.store.lock,self.store.db:
            self.library.upsert('stashdb', {'id':'known', 'name':'Known', 'updated':baseline}, 'initial')
        self.store.cache('source-catalog-state', 'stashdb', {'complete': True, 'sort_version': 1}, 10000)
        self.service.boxes.graphql = Mock(return_value={'queryPerformers': {'count':3, 'performers':[
            {'id':'new', 'name':'New', 'updated':'2026-01-03T00:00:00Z'},
            {'id':'known', 'name':'Known', 'updated':baseline},
            {'id':'older', 'name':'Older', 'updated':'2026-01-01T00:00:00Z'},
        ]}})
        self.assertFalse(self.library.step('stashdb'))
        self.assertTrue(self.library.recent_step('stashdb'))
        self.service.boxes.graphql.assert_called_once()
        self.assertEqual(self.service.boxes.graphql.call_args.args[2]['input']['sort'], 'UPDATED_AT')
        self.assertEqual({row[0] for row in self.store.read_rows('SELECT entity FROM source_catalog')}, {'new', 'known'})

    def test_scene_change_feed_queues_only_changed_profiles_and_keeps_old_scenes(self):
        box = self.service.boxes
        old = '2026-01-01T00:00:00Z'
        new = '2026-01-03T00:00:00Z'
        profile = 'src:stashdb:performer-a'
        with self.store.lock,self.store.db:
            self.store.db.executemany("INSERT INTO box_queue(source,profile,name,state) VALUES('stashdb',?,?,'done')",
                                     [(profile, 'Model A'), ('src:stashdb:performer-b', 'Model B')])
            self.store.db.execute('INSERT INTO box_scenes VALUES(?,?,?,?,?)', ('stashdb',profile,'old',self.store.encode({'id':'old','updated':old}),'first'))
        self.store.cache('box-state', 'stashdb:'+profile, {'entity':'performer-a', 'performer':{'id':'performer-a'},
            'complete':True, 'schema_version':SCHEMA_VERSION, 'run':'first', 'total':1}, 10000)
        updated = {'id':'new', 'title':'New scene', 'updated':new,
                   'performers':[{'performer':{'id':'performer-a', 'name':'Model A'}}]}
        previous = {**updated, 'id':'old', 'updated':old}
        box.graphql = Mock(return_value={'queryScenes': {'count':2, 'scenes':[updated, previous]}})
        box.summarize = Mock()
        box.recent_scenes('stashdb')
        self.assertEqual(box.graphql.call_args.args[1], SCENE_CHANGES)
        due = dict(self.store.read_rows('SELECT profile,state FROM box_queue'))
        self.assertEqual(due, {profile:'pending', 'src:stashdb:performer-b':'done'})
        self.assertTrue(box.ingest('stashdb', profile, 'Model A', recent=True))
        self.assertEqual(box.graphql.call_args.args[2]['input']['sort'], 'UPDATED_AT')
        self.assertEqual({row[0] for row in self.store.read_rows('SELECT id FROM box_scenes')}, {'old', 'new'})
        self.assertEqual(self.store.read_rows("SELECT run FROM box_scenes WHERE id='old'"), [('first',)])
        self.assertTrue(box.ingest('stashdb', profile, 'Model A'))
        self.assertEqual(box.graphql.call_count, 2)


if __name__ == '__main__':
    unittest.main()
