import hashlib,io,json,pathlib,sys,tempfile,unittest,zipfile
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parent))
import stage,deploy
from compose import JAVA_IMAGE
class RecoveryTests(unittest.TestCase):
 def test_partial_source_is_replaced_atomically(self):
  with tempfile.TemporaryDirectory() as t:
   target=pathlib.Path(t)/('1'*40);target.mkdir();(target/'old.txt').write_text('partial')
   stream=io.BytesIO()
   with zipfile.ZipFile(stream,'w') as archive:archive.writestr('repo/release.json','{}')
   deploy.cache_source(stream.getvalue(),target)
   self.assertEqual((target/'release.json').read_text(),'{}');self.assertFalse((target/'old.txt').exists())
   self.assertTrue((target/'.source-ready').is_file())
 def stage_fixture(self,base,count):
  source=base/'source';root=base/'runtime';(source/'distribution').mkdir(parents=True);(source/'minecraft/config').mkdir(parents=True);(source/'minecraft/config/current.txt').write_text('current')
  (source/'ops').mkdir();(source/'ops/start-server.sh').write_text('#!/bin/sh\necho candidate\n')
  release={'minecraft':'1.21.1','neoforge':'21.1.251','java_image':JAVA_IMAGE,'heap_mib':4096,'port':25565,'whitelist':['TestPlayer'],'view_distance':6,'simulation_distance':4,'motd':'test'}
  (source/'release.json').write_text(json.dumps(release))
  stream=io.BytesIO()
  with zipfile.ZipFile(stream,'w') as archive:archive.writestr('META-INF/neoforge.mods.toml','modLoader="lowcodefml"')
  data=stream.getvalue();digest=hashlib.sha256(data).hexdigest();(root/'cache').mkdir(parents=True);(root/'cache'/(digest+'.jar')).write_bytes(data)
  mods=[{'filename':f'mod{i}.jar','sha256':digest,'size':len(data),'server':i<count-1,'slug':'fixture','source_url':'https://example.invalid/no-network.jar'} for i in range(count)]
  (source/'distribution/playable-mods.lock.json').write_text(json.dumps({'client_count':count,'server_count':count-1,'mods':mods}))
  (source/'distribution/server-libraries.lock.json').write_text(json.dumps({'files':[]}));(root/'world/world').mkdir(parents=True)
  (root/'world/world/level.dat').write_bytes(b'existing world')
  return source,root
 def test_interrupted_build_can_be_recreated(self):
  with tempfile.TemporaryDirectory() as t:
   source,root=self.stage_fixture(pathlib.Path(t),218)
   partial=root/'releases'/('2'*40+'.building');partial.mkdir(parents=True);(partial/'libraries').symlink_to('/base/libraries');(partial/'obsolete.txt').write_text('partial')
   # Match the historical count to reach the symlink interruption independently.
   lock=json.loads((source/'distribution/playable-mods.lock.json').read_text());lock['server_count']=202
   for i,mod in enumerate(lock['mods']):mod['server']=i<202
   (source/'distribution/playable-mods.lock.json').write_text(json.dumps(lock))
   result=stage.stage(source,root,'2'*40)
   self.assertTrue((result/'release-ready.json').is_file());self.assertFalse((result/'obsolete.txt').exists())
 def test_consistent_changed_pack_and_current_entrypoint_are_staged(self):
  with tempfile.TemporaryDirectory() as t:
   source,root=self.stage_fixture(pathlib.Path(t),2)
   result=stage.stage(source,root,'3'*40)
   self.assertEqual(len(list((result/'mods').glob('*.jar'))),1)
   self.assertEqual((result/'start-server.sh').read_text(),'#!/bin/sh\necho candidate\n')
 def test_server_archive_cannot_escape_source_directory(self):
  with tempfile.TemporaryDirectory() as t:
   destination=pathlib.Path(t)/'source';destination.mkdir();stream=io.BytesIO()
   with zipfile.ZipFile(stream,'w') as archive:archive.writestr('repo/../../escaped','no')
   with self.assertRaises((AssertionError,ValueError)):deploy.unpack(stream.getvalue(),destination)
   self.assertFalse((pathlib.Path(t)/'escaped').exists())
 def test_missing_world_refuses_release_instead_of_creating_one(self):
  with tempfile.TemporaryDirectory() as t:
   source,root=self.stage_fixture(pathlib.Path(t),2)
   (root/'world/world/level.dat').unlink()
   with self.assertRaises(RuntimeError):stage.stage(source,root,'4'*40)
   self.assertFalse((root/'releases'/('4'*40)).exists())
 def test_public_release_preserves_existing_player_names_and_uuid_bytes(self):
  with tempfile.TemporaryDirectory() as t:
   source,root=self.stage_fixture(pathlib.Path(t),2)
   release=json.loads((source/'release.json').read_text());release.pop('whitelist')
   (source/'release.json').write_text(json.dumps(release))
   old=root/'releases'/('a'*40);old.mkdir(parents=True)
   raw=b'[ { "uuid": "11111111-2222-3333-8444-555555555555", "name": "Player_One" } ]\n'
   (old/'whitelist.json').write_bytes(raw)
   new=stage.stage(source,root,'c'*40,previous='a'*40)
   self.assertEqual((new/'whitelist.json').read_bytes(),raw)
   self.assertEqual((old/'whitelist.json').read_bytes(),raw)
   self.assertEqual((root/'world/world/level.dat').read_bytes(),b'existing world')
 def test_missing_player_identity_refuses_instead_of_creating_new_profiles(self):
  with tempfile.TemporaryDirectory() as t:
   source,root=self.stage_fixture(pathlib.Path(t),2)
   release=json.loads((source/'release.json').read_text());release.pop('whitelist')
   (source/'release.json').write_text(json.dumps(release))
   with self.assertRaises(RuntimeError):stage.stage(source,root,'c'*40)
   self.assertFalse((root/'releases'/('c'*40)).exists())
 def test_user_blueprints_and_generated_configs_survive_staging(self):
  with tempfile.TemporaryDirectory() as t:
   source,root=self.stage_fixture(pathlib.Path(t),2)
   old=root/'releases'/('a'*40)
   (old/'blueprints/Ilusha').mkdir(parents=True);(old/'blueprints/Ilusha/house.nbt').write_bytes(b'building')
   (old/'config').mkdir();(old/'config/current.txt').write_text('personal setting')
   (old/'mod-data').mkdir();(old/'mod-data/progress.json').write_text('kept')
   (old/'kubejs/config').mkdir(parents=True);(old/'kubejs/config/common.json').write_text('personal kubejs')
   (old/'kubejs/private-data').mkdir();(old/'kubejs/private-data/progress.json').write_text('local progress')
   (source/'minecraft/kubejs/config').mkdir(parents=True);(source/'minecraft/kubejs/config/common.json').write_text('default kubejs')
   before=stage.retained_fingerprint(old)
   (old/'kubejs/private-data/progress.json').write_text('latest local progress')
   self.assertNotEqual(before,stage.retained_fingerprint(old))
   new=stage.stage(source,root,'5'*40,previous='a'*40)
   self.assertEqual((new/'config/current.txt').read_text(),'personal setting')
   self.assertEqual((new/'blueprints/Ilusha/house.nbt').read_bytes(),b'building')
   self.assertEqual((new/'mod-data/progress.json').read_text(),'kept')
   self.assertEqual((new/'kubejs/config/common.json').read_text(),'personal kubejs')
   self.assertEqual((new/'kubejs/private-data/progress.json').read_text(),'latest local progress')
 def test_queued_side_data_is_refreshed_without_overwriting_started_release(self):
  with tempfile.TemporaryDirectory() as t:
   source,root=self.stage_fixture(pathlib.Path(t),2);old=root/'releases'/('a'*40)
   (old/'blueprints').mkdir(parents=True);(old/'blueprints/new.nbt').write_bytes(b'first')
   new=stage.stage(source,root,'6'*40,previous='a'*40)
   (old/'blueprints/new.nbt').write_bytes(b'latest building')
   stage.stage(source,root,'6'*40,previous='a'*40,refresh_previous=True)
   self.assertEqual((new/'blueprints/new.nbt').read_bytes(),b'latest building')
   marker=json.loads((new/'release-ready.json').read_text())
   self.assertEqual(marker['inherited_fingerprint'],stage.retained_fingerprint(old))
   self.assertEqual(len(list((root/'prepared-history').iterdir())),1)
   (new/'.ever-started').touch()
   with self.assertRaises(RuntimeError):stage.stage(source,root,'6'*40,previous='a'*40,refresh_previous=True)
 def test_obsolete_owned_script_removed_but_unknown_script_retained(self):
  with tempfile.TemporaryDirectory() as t:
   source,root=self.stage_fixture(pathlib.Path(t),2);old=root/'releases'/('a'*40)
   prior=root/'sources'/('a'*40)/'minecraft/kubejs/server_scripts';prior.mkdir(parents=True)
   (prior/'retired.js').write_text('known previous script')
   scripts=old/'kubejs/server_scripts';scripts.mkdir(parents=True)
   (scripts/'retired.js').write_text('known previous script');(scripts/'personal.js').write_text('personal extension')
   new=stage.stage(source,root,'7'*40,previous='a'*40)
   self.assertFalse((new/'kubejs/server_scripts/retired.js').exists())
   self.assertEqual((new/'kubejs/server_scripts/personal.js').read_text(),'personal extension')
   (scripts/'retired.js').write_text('local edit must survive')
   with self.assertRaises(RuntimeError):stage.stage(source,root,'8'*40,previous='a'*40)
   self.assertEqual((scripts/'retired.js').read_text(),'local edit must survive')
 def test_only_exact_spark_temporary_recordings_do_not_change_retained_identity(self):
  with tempfile.TemporaryDirectory() as t:
   old=pathlib.Path(t)/'previous';temp=old/'config/spark/tmp-client';temp.mkdir(parents=True)
   config=old/'config/spark/config.json';config.write_text('{"setting":1}')
   first=temp/'spark-a2e03b51b36d-profile-data.jfr.tmp';first.write_bytes(b'profiler session1')
   before=stage.retained_fingerprint(old)
   first.unlink();(temp/'spark-a35df5d1b7ef-profile-data.jfr.tmp').write_bytes(b'profiler session2')
   self.assertEqual(before,stage.retained_fingerprint(old))
   config.write_text('{"setting":2}');self.assertNotEqual(before,stage.retained_fingerprint(old))
 def test_staging_omits_spark_recordings_but_retains_configuration_and_unknown_data(self):
  with tempfile.TemporaryDirectory() as t:
   source,root=self.stage_fixture(pathlib.Path(t),2);old=root/'releases'/('a'*40)
   temp=old/'config/spark/tmp-client';temp.mkdir(parents=True)
   recording=temp/'spark-a2e03b51b36d-profile-data.jfr.tmp';recording.write_bytes(b'transient profiling')
   for name in ('about.txt','keep.json','permanent-profile.jfr'):(temp/name).write_text('keep')
   config=old/'config/spark/config.json';config.write_text('personal configuration')
   outside=old/'mod-data/spark-a2e03b51b36d-profile-data.jfr.tmp';outside.parent.mkdir();outside.write_bytes(b'unknown data')
   source_temp=source/'minecraft/config/spark/tmp';source_temp.mkdir(parents=True)
   (source_temp/'spark-f01-profile-data.jfr.tmp').write_bytes(b'not a default')
   new=stage.stage(source,root,'9'*40,previous='a'*40)
   self.assertTrue(recording.exists());self.assertFalse((new/recording.relative_to(old)).exists())
   self.assertFalse((new/'config/spark/tmp/spark-f01-profile-data.jfr.tmp').exists())
   self.assertEqual((new/'config/spark/config.json').read_text(),'personal configuration')
   for name in ('about.txt','keep.json','permanent-profile.jfr'):self.assertEqual((new/'config/spark/tmp-client'/name).read_text(),'keep')
   self.assertEqual((new/outside.relative_to(old)).read_bytes(),b'unknown data')
if __name__=='__main__':unittest.main(verbosity=2)
