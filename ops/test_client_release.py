import io,json,hashlib
from pathlib import Path
import tempfile,unittest,zipfile
from client_release import build,policy,promote,verify_release

class PublisherTests(unittest.TestCase):
    def fixture(self,p):
        source=p/'src';(source/'distribution').mkdir(parents=True)
        (source/'release.json').write_text(json.dumps({'minecraft':'1.21.1','neoforge':'21.1.251'}))
        stream=io.BytesIO()
        with zipfile.ZipFile(stream,'w') as jar:jar.writestr('metadata.txt','client version1')
        raw=stream.getvalue();h=hashlib.sha256(raw).hexdigest();(p/'cache').mkdir();(p/'cache'/(h+'.jar')).write_bytes(raw)
        (source/'distribution/playable-mods.lock.json').write_text(json.dumps({'client_count':1,'mods':[{'slug':'fixture','filename':'client.jar','server':False,'sha256':h,'size':len(raw),'source_url':'https://example.invalid/no-network.jar'}]}))
        for file in ['kubejs/server_scripts/rule.js','config/coldsweat/main.toml','config/appleskin-client.toml','config/xaero/world-map/player.cfg','blueprints/personal.json','accounts.json','options.txt']:
            path=source/'minecraft'/file;path.parent.mkdir(parents=True,exist_ok=True);path.write_text('fixture')
        return source
    def test_policy_and_real_bytes_are_published_but_personal_data_is_not(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t);s=self.fixture(p);r=build(s,p,'a'*40);rows=verify_release(r);names={x[0] for x in rows}
            self.assertFalse((p/'client-published/releases'/('a'*40)).exists())
            self.assertIn('mods/client.jar',names);self.assertIn('config/appleskin-client.toml',names)
            self.assertNotIn('options.txt',names);self.assertNotIn('blueprints/personal.json',names)
            self.assertFalse(any('xaero' in x for x in names))
            self.assertEqual(build(s,p,'a'*40),r)
            with self.assertRaises(RuntimeError):promote(p,'a'*40,{'phase':'starting','revision':'a'*40})
            promote(p,'a'*40,{'phase':'ready','revision':'a'*40,'verified':123})
            r=p/'client-published/releases'/('a'*40)
            self.assertIn('release='+'a'*40,(p/'client-published/current.properties').read_text())
            (r/'managed/mods/client.jar').write_bytes(b'corrupted')
            with self.assertRaises(ValueError):verify_release(r)
    def test_metadata_corruption_never_reenters_published_pointer(self):
        for name in ('pack.toml','index.toml'):
            with self.subTest(name=name),tempfile.TemporaryDirectory() as t:
                p=Path(t);s=self.fixture(p);r=build(s,p,'a'*40)
                (r/name).write_bytes(b'changed metadata')
                with self.assertRaises(ValueError):build(s,p,'a'*40)
                with self.assertRaises(ValueError):promote(p,'a'*40,{'phase':'ready','revision':'a'*40,'verified':123})
                self.assertFalse((p/'client-published/current.properties').exists())
                self.assertFalse((p/'client-published/releases'/('a'*40)).exists())
    def test_almostunified_publishes_json_rules_only_in_release_and_adoption_baseline(self):
        from client_release import records,tsv
        with tempfile.TemporaryDirectory() as t:
            p=Path(t);s=self.fixture(p)
            for name in ('.gitignore','README.md','rules.json','tags.json'):
                path=s/'minecraft/config/almostunified'/name
                path.parent.mkdir(parents=True,exist_ok=True);path.write_text('{}')
            names={r[0] for r in verify_release(build(s,p,'a'*40))}
            self.assertIn('config/almostunified/rules.json',names)
            self.assertIn('config/almostunified/tags.json',names)
            for name in ('.gitignore','README.md'):
                self.assertIsNone(policy('config/almostunified/'+name))
                self.assertNotIn('config/almostunified/'+name,names)
                self.assertNotIn(name.encode(),tsv(records(s)))
    def test_protected_and_escape_paths_cannot_be_managed(self):
        for name in ['../options.txt','mods/../../accounts.json','C:/saves/x','mods\\x.jar']:
            with self.assertRaises(ValueError):policy(name)
        for name in ['options.txt','accounts.json','screenshots/a.png','saves/level.dat','blueprints/a.json','config/xaero/a.cfg']:
            self.assertIsNone(policy(name))

if __name__=='__main__':unittest.main()
