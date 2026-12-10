"""Black-box adoption of existing profiles using the compiled Java installer."""
import hashlib,json,os
from pathlib import Path
import shutil,subprocess,tempfile,unittest,zipfile

SOURCE=Path(__file__).parent/'updater/src'
TMP=Path(os.environ.get('TMPDIR', str(Path.home()/'.cache/codex-tmp')))

class AdoptionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        java=os.environ.get('JAVA21');installer=os.environ.get('PACKWIZ_JAR')
        if not java or not installer:raise unittest.SkipTest('Set JAVA21 and PACKWIZ_JAR for actual Java adoption tests')
        TMP.mkdir(parents=True,exist_ok=True)
        cls.java=Path(java);cls.installer=Path(installer)
        cls.temp=tempfile.TemporaryDirectory(prefix='adoption java ',dir=TMP)
        cls.build=Path(cls.temp.name);classes=cls.build/'classes';classes.mkdir()
        subprocess.run([str(cls.java.with_name('javac')),'--release','21','-encoding','UTF-8','-d',str(classes),str(SOURCE/'FamilyUpdater.java'),str(SOURCE/'InstallUpdater.java')],check=True,capture_output=True)
        cls.jar=cls.build/'updater.jar'
        subprocess.run([str(cls.java.with_name('jar')),'--create','--file',str(cls.jar),'--main-class','FamilyUpdater','-C',str(classes),'.'],check=True,capture_output=True)
    @classmethod
    def tearDownClass(cls):cls.temp.cleanup()
    def fixture(self,p,extra=''):
        game=p/'old family bundle с пробелами/Data/instances/CodexAethernum/minecraft';game.mkdir(parents=True)
        (game/'mods').mkdir();(game/'mods/existing.jar').write_bytes(b'existing client jar')
        cfg=game.parent/'instance.cfg';cfg.write_bytes(('[General]\r\nname=Our existing game\r\nJavaPath=C:/My Java/javaw.exe\r\nMaxMemAlloc=10240\r\n'+extra+'customSetting=keep exactly\r\n').encode())
        (game/'options.txt').write_bytes(b'key_attack:custom\n');accounts=game.parents[2]/'accounts.json';accounts.write_bytes(b'KEEP EXISTING ACCOUNT AND UUID')
        payload=p/'Update-CodexAethernum';payload.mkdir()
        shutil.copyfile(self.jar,payload/'updater.jar');shutil.copyfile(self.installer,payload/'installer.jar')
        (payload/'baseline.tsv').write_text('mods/existing.jar\t19\t'+hashlib.sha256(b'existing client jar').hexdigest()+'\tmanaged\n')
        (payload/'updater.properties').write_text('base.url=http://127.0.0.1:9/\ninstaller.sha256='+hashlib.sha256(self.installer.read_bytes()).hexdigest()+'\n')
        return game,cfg,accounts,payload
    def run_install(self,game,payload,crash=None):
        options=[] if crash is None else ['-Daethernum.test.installCrashAfterWrites='+str(crash)]
        return subprocess.run([str(self.java),*options,'-cp',str(payload/'updater.jar'),'InstallUpdater',str(game),str(payload)],cwd=game,text=True,capture_output=True,timeout=20)
    def test_existing_profile_adopted_idempotently_without_replacing_preferences(self):
        with tempfile.TemporaryDirectory(prefix='adoption scenario ',dir=TMP) as t:
            game,cfg,accounts,payload=self.fixture(Path(t));before=cfg.read_bytes();account=accounts.read_bytes()
            result=self.run_install(game,payload);self.assertEqual(result.returncode,0,result.stderr)
            new=cfg.read_bytes();self.assertIn(b'MaxMemAlloc=10240\r\n',new);self.assertIn(b'customSetting=keep exactly\r\n',new)
            self.assertEqual((game/'options.txt').read_bytes(),b'key_attack:custom\n');self.assertEqual(accounts.read_bytes(),account)
            backups=list((game/'.aethernum').glob('installation-backup-*/instance.cfg'));self.assertEqual(backups[0].read_bytes(),before)
            result=self.run_install(game,payload);self.assertEqual(result.returncode,0,result.stderr);self.assertEqual(cfg.read_bytes(),new)
    def test_custom_launch_command_is_preserved_and_refused(self):
        with tempfile.TemporaryDirectory(dir=TMP) as t:
            game,cfg,_,payload=self.fixture(Path(t),'PreLaunchCommand=my personal task\r\n');before=cfg.read_bytes()
            self.assertNotEqual(self.run_install(game,payload).returncode,0);self.assertEqual(cfg.read_bytes(),before)
    def test_corrupted_payload_never_changes_existing_settings(self):
        with tempfile.TemporaryDirectory() as t:
            game,cfg,_,payload=self.fixture(Path(t));before=cfg.read_bytes();(payload/'installer.jar').write_bytes(b'corrupt')
            self.assertNotEqual(self.run_install(game,payload).returncode,0);self.assertEqual(cfg.read_bytes(),before)
    def test_unknown_wrapper_is_preserved(self):
        with tempfile.TemporaryDirectory() as t:
            game,cfg,_,payload=self.fixture(Path(t),'WrapperCommand=personal-overlay --special\r\n');before=cfg.read_bytes()
            self.assertNotEqual(self.run_install(game,payload).returncode,0);self.assertEqual(cfg.read_bytes(),before)
    def test_existing_linux_env_wrapper_is_recognized_only_with_unchanged_behavior(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t);wrapper=p/'linux-java-wrapper.sh';wrapper.write_text('#!/bin/bash\n# original family wrapper\nunset LD_LIBRARY_PATH LD_PRELOAD QT_PLUGIN_PATH QT_QPA_PLATFORM_PLUGIN_PATH\nexec "$@"\n')
            game,cfg,_,payload=self.fixture(p,'WrapperCommand='+str(wrapper)+'\r\n')
            self.assertEqual(self.run_install(game,payload).returncode,0)
            original=cfg.read_bytes();wrapper.write_text(wrapper.read_text()+'echo personal action\n')
            cfg.write_bytes(original.replace(b'WrapperCommand=',b'OldWrapperCommand='))
            text=cfg.read_text();text+='WrapperCommand='+str(wrapper)+'\n';cfg.write_text(text)
            before=cfg.read_bytes();self.assertNotEqual(self.run_install(game,payload).returncode,0);self.assertEqual(cfg.read_bytes(),before)

    def upgraded_payload(self,payload):
        with zipfile.ZipFile(payload/'updater.jar','a') as archive:
            archive.comment=b'new installation generation'
        with (payload/'baseline.tsv').open('a') as stream:stream.write('# next checked baseline\n')
        with (payload/'updater.properties').open('a') as stream:stream.write('fixture.generation=next\n')
    def run_installed(self,game,mode='sync',args=()):
        env=dict(os.environ);env.pop('INST_MC_DIR',None)
        return subprocess.run([str(self.java),'-jar',str(game/'.aethernum/updater.jar'),mode,*map(str,args)],
            cwd=game,env=env,text=True,capture_output=True,timeout=10)
    def test_interruption_after_each_payload_or_cfg_write_recovers_on_retry_or_normal_sync(self):
        for resume in ('retry','sync'):
            for write in range(1,6):
                with self.subTest(resume=resume,write=write),tempfile.TemporaryDirectory(dir=TMP) as t:
                    game,cfg,accounts,payload=self.fixture(Path(t))
                    self.assertEqual(self.run_install(game,payload).returncode,0)
                    home=game/'.aethernum';names=('updater.jar','installer.jar','updater.properties','baseline.tsv')
                    old={name:(home/name).read_bytes() for name in names};cfg_before=cfg.read_bytes();account=accounts.read_bytes()
                    self.upgraded_payload(payload)
                    self.assertEqual(self.run_install(game,payload,crash=write).returncode,88)
                    self.assertTrue((home/'installation-pending/journal.properties').exists())
                    if resume=='sync':
                        # Endpoint is deliberately offline: recovery happens before config/network.
                        self.assertEqual(self.run_installed(game).returncode,1)
                        self.assertFalse((home/'installation-pending').exists())
                        self.assertEqual(old,{name:(home/name).read_bytes() for name in names})
                        self.assertEqual(cfg.read_bytes(),cfg_before)
                        self.assertEqual(self.run_installed(game).returncode,1)
                    self.assertEqual(self.run_install(game,payload).returncode,0)
                    self.assertFalse((home/'installation-pending').exists())
                    self.assertEqual({name:(payload/name).read_bytes() for name in names},
                        {name:(home/name).read_bytes() for name in names})
                    self.assertEqual(cfg.read_bytes(),cfg_before);self.assertEqual(accounts.read_bytes(),account)
                    self.assertEqual((game/'options.txt').read_bytes(),b'key_attack:custom\n')
    def test_initial_adoption_interruption_requires_successful_kit_retry_and_preserves_old_game(self):
        # Until the first successful install the old shortcut is still legacy;
        # no game files are changed by an interrupted setup. Retry the small kit.
        for write in range(1,6):
            with self.subTest(write=write),tempfile.TemporaryDirectory(dir=TMP) as t:
                game,cfg,accounts,payload=self.fixture(Path(t))
                old_cfg=cfg.read_bytes();account=accounts.read_bytes()
                personal={str(p.relative_to(game)):p.read_bytes() for p in game.rglob('*') if p.is_file()}
                self.assertEqual(self.run_install(game,payload,crash=write).returncode,88)
                if write<5:self.assertEqual(cfg.read_bytes(),old_cfg)
                self.assertEqual(personal,{str(p.relative_to(game)):p.read_bytes() for p in game.rglob('*')
                    if p.is_file() and '.aethernum' not in p.relative_to(game).parts})
                self.assertEqual(accounts.read_bytes(),account)
                result=self.run_install(game,payload);self.assertEqual(result.returncode,0,result.stderr)
                self.assertFalse((game/'.aethernum/installation-pending').exists())
                self.assertIn(b'PreLaunchCommand=',cfg.read_bytes())
                self.assertEqual(accounts.read_bytes(),account)
    def test_changed_personal_cfg_or_corrupt_backup_refuses_recovery_without_touching_any_bytes(self):
        for damage in ('personal_cfg','backup','new_bytes','live_payload'):
            with self.subTest(damage=damage),tempfile.TemporaryDirectory(dir=TMP) as t:
                game,cfg,accounts,payload=self.fixture(Path(t));self.assertEqual(self.run_install(game,payload).returncode,0)
                self.upgraded_payload(payload);self.assertEqual(self.run_install(game,payload,crash=2).returncode,88)
                home=game/'.aethernum';pending=home/'installation-pending'
                if damage=='personal_cfg':cfg.write_bytes(cfg.read_bytes()+b'PersonalAfterCrash=keep exactly\r\n')
                elif damage=='backup':(pending/'updater.properties').write_bytes(b'corrupted preimage')
                elif damage=='new_bytes':(pending/'next/baseline.tsv').write_bytes(b'corrupted new bytes')
                else:(home/'baseline.tsv').write_bytes(b'personal change after crash')
                def snapshot():
                    return {str(p.relative_to(game.parent)):p.read_bytes() for p in game.parent.rglob('*') if p.is_file()}
                before=snapshot();account=accounts.read_bytes()
                for attempt in (lambda:self.run_installed(game),lambda:self.run_install(game,payload),
                        lambda:self.run_installed(game,'run',(self.java,'-version'))):
                    result=attempt();self.assertEqual(result.returncode,1,result.stdout+result.stderr)
                    self.assertNotIn('openjdk version',result.stderr.lower())
                    self.assertTrue((pending/'journal.properties').exists());self.assertEqual(snapshot(),before)
                    self.assertEqual(accounts.read_bytes(),account)

if __name__=='__main__':unittest.main()
