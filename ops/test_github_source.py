import io,json,os,tempfile,unittest,urllib.request
from pathlib import Path
from unittest.mock import patch
import github_source
import deployment_settings

class GithubSourceTests(unittest.TestCase):
    def test_head_is_exact_main_revision_without_credentials_or_other_refs(self):
        value=('a'*40+'\trefs/heads/main\n').encode()
        with patch.object(github_source.subprocess,'check_output',return_value=value) as read:
            self.assertEqual(github_source.head(),'a'*40)
        command=read.call_args.args[0]
        self.assertIn('https://github.com/codex-aethernum/pack.git',command)
        self.assertIn('credential.helper=',command)
        for value in (b'bad',('a'*40+'\trefs/heads/other\n').encode(),value+value):
            with patch.object(github_source.subprocess,'check_output',return_value=value),self.assertRaises(ValueError):
                github_source.head()

    def test_archive_has_no_authorization_and_is_pinned_and_bounded(self):
        class Reply(io.BytesIO):pass
        class Client:
            def open(self,request,timeout):
                self.request=request;return Reply(b'archive')
        client=Client()
        with patch.object(github_source.urllib.request,'build_opener',return_value=client):
            self.assertEqual(github_source.archive('a'*40),b'archive')
        self.assertEqual(client.request.full_url,'https://codeload.github.com/codex-aethernum/pack/zip/'+'a'*40)
        self.assertNotIn('Authorization',client.request.headers)
        for value in ('main','../secret','a'*39):
            with self.assertRaises(ValueError):github_source.archive(value)
        with patch.object(github_source,'MAX_ARCHIVE',3),patch.object(github_source.urllib.request,'build_opener',return_value=client),self.assertRaises(ValueError):
            github_source.archive('a'*40)

    def test_site_settings_are_external_and_urls_reject_credentials_and_redirect_shapes(self):
        with tempfile.TemporaryDirectory() as temporary:
            p=Path(temporary)/'installation.local.json'
            p.write_text(json.dumps({'updates_url':'https://updates.example.invalid/family/','bind_address':'127.0.0.1'}))
            with patch.dict(os.environ,{'AETHERNUM_SITE_CONFIG':str(p)}):
                self.assertEqual(deployment_settings.setting('bind_address','missing'),'127.0.0.1')
                self.assertEqual(deployment_settings.updates_url(),'https://updates.example.invalid/family/')
                for value in ('https://user:secret@example.invalid/','https://example.invalid/?token=x','https://example.invalid/#fragment','http://example.invalid/'):
                    p.write_text(json.dumps({'updates_url':value}))
                    with self.subTest(value=value),self.assertRaises(ValueError):deployment_settings.updates_url()
                p.write_text(json.dumps({'unexpected_parameter':True}))
                with self.assertRaises(ValueError):deployment_settings.setting('bind_address','127.0.0.1')
