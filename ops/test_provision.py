import json,os,subprocess,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import provision

class InstallationTests(unittest.TestCase):
    def test_backup_and_installed_entrypoints_work_without_the_checkout(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);installed=root/'installed';units=root/'units';state=root/'state'
            for path in (installed,units,state):path.mkdir()
            (installed/'old.py').write_bytes(b'old handler bytes')
            (units/'homelab-aethernum-deploy.service').write_bytes(b'old unit bytes')
            for name in ('state.json','target.json'):(state/name).write_text(json.dumps({'preserve':name}))
            site=root/'deployment.json';site.write_text('{}')
            backup=root/'backup'
            provision.backup_installation(backup,installed,units,state,site)
            provision.copy_handlers(Path(provision.__file__).parent,installed)
            self.assertEqual((backup/'handlers/old.py').read_bytes(),b'old handler bytes')
            self.assertEqual((backup/'units/homelab-aethernum-deploy.service').read_bytes(),b'old unit bytes')
            for name in ('state.json','target.json'):
                self.assertEqual((backup/name).read_bytes(),(state/name).read_bytes())
            environment=dict(os.environ);environment.pop('AETHERNUM_SITE_CONFIG',None)
            program='import sys; sys.path.insert(0,sys.argv[1]); import deploy, validation_worker; print(deploy.__file__); print(validation_worker.__file__)'
            command=[sys.executable,'-I','-B','-c',program,str(installed)]
            result=subprocess.run(command,cwd=root,env=environment,capture_output=True,text=True,timeout=20)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertIn(str(installed/'deploy.py'),result.stdout)
            (installed/'deployment_settings.py').unlink()
            result=subprocess.run(command,cwd=root,env=environment,capture_output=True,text=True,timeout=20)
            self.assertNotEqual(result.returncode,0)
            self.assertIn('deployment_settings',result.stderr)

    def test_external_legacy_identity_is_required_and_missing_identity_never_matches_none(self):
        service='aethernum00000000'
        with patch.dict(os.environ,{},clear=False):
            os.environ.pop('AETHERNUM_SITE_CONFIG',None)
            with self.assertRaises(RuntimeError):provision.validate_target({'service':service})
            with self.assertRaises(RuntimeError):provision.validate_target({'service':service,'repository':'old-owner/old-pack'})
            provision.validate_target({'service':service,'repository':'codex-aethernum/pack'})
        with tempfile.TemporaryDirectory() as temporary:
            site=Path(temporary)/'installation.local.json'
            value=json.loads(Path(provision.__file__).with_name('deployment.example.json').read_text())
            site.write_text(json.dumps(value))
            with patch.dict(os.environ,{'AETHERNUM_SITE_CONFIG':str(site)}):
                provision.validate_target({'service':service,'repository':value['legacy_repository']})
                with self.assertRaises(RuntimeError):provision.validate_target({'service':service,'repository':'unrelated/project'})
