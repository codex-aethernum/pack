"""Exercise the Java transaction boundary with real packwiz and real HTTP.

Parent verification must provide JAVA21 and the pinned PACKWIZ_JAR. Tests build
their own disposable profiles, including paths with spaces; they never inspect
or launch the installed family client or server.
"""
import collections
import contextlib
import hashlib
import http.server
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile


SOURCE = Path(__file__).parent / 'updater/src/FamilyUpdater.java'
TMP = Path(os.environ.get('TMPDIR', str(Path.home() / '.cache/codex-tmp')))
JAVA21 = os.environ.get('JAVA21')
PACKWIZ = os.environ.get('PACKWIZ_JAR')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def data_jar(marker):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as archive:
        info = zipfile.ZipInfo('META-INF/neoforge.mods.toml', date_time=(2024, 1, 1, 0, 0, 0))
        archive.writestr(info, 'modLoader="lowcodefml"\nloaderVersion="[1,)"\nlicense="MIT"\n')
        archive.writestr('data/family/marker.txt', marker)
    return stream.getvalue()


def records_tsv(records):
    return ''.join(f'{path}\t{len(content)}\t{sha(content)}\t{mode}\n'
                   for path, (content, mode) in records.items()).encode()


class ReleaseHTTP:
    def __init__(self, root):
        self.root = root
        self.requests = collections.Counter()
        self.corrupt = set()
        self.interrupt = set()
        self.stall = set()
        self.release_stalls = threading.Event()
        self.callbacks = {}
        owner = self

        class Handler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=str(owner.root), **kwargs)

            def log_message(self, *args):
                pass

            def do_GET(self):
                owner.requests[self.path] += 1
                callback = owner.callbacks.pop(self.path, None)
                if callback:
                    callback()
                if self.path in owner.stall:
                    self.send_response(200)
                    self.send_header('Content-Length', '65536')
                    self.end_headers()
                    self.wfile.flush()
                    owner.release_stalls.wait(15)
                    self.close_connection = True
                elif self.path in owner.corrupt:
                    payload = b'corrupt transport payload'
                    self.send_response(200)
                    self.send_header('Content-Length', str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                elif self.path in owner.interrupt:
                    payload = (owner.root / self.path.lstrip('/')).read_bytes()
                    self.send_response(200)
                    self.send_header('Content-Length', str(len(payload)))
                    self.send_header('Connection', 'close')
                    self.end_headers()
                    self.wfile.write(payload[:max(1, len(payload) // 3)])
                    self.wfile.flush()
                    self.close_connection = True
                else:
                    super().do_GET()

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f'http://127.0.0.1:{self.server.server_port}/'

    def stop(self):
        self.release_stalls.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def publish(self, revision, records, *, promote=True):
        release = self.root / 'releases' / revision
        release.mkdir(parents=True)
        tsv = records_tsv(records)
        (release / 'files.tsv').write_bytes(tsv)
        index_lines = ['hash-format = "sha256"\n']
        for path, (content, mode) in records.items():
            wire = ('managed/' if mode == 'managed' else 'defaults/') + path
            target = release / wire
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            index_lines.append('\n[[files]]\nfile = ' + json.dumps(wire)
                               + '\nhash = "' + sha(content) + '"\n')
        index = ''.join(index_lines).encode()
        (release / 'index.toml').write_bytes(index)
        pack = ('name = "Family transaction fixture"\nauthor = "family"\nversion = "' + revision
                + '"\npack-format = "packwiz:1.1.0"\n\n[index]\nfile = "index.toml"\n'
                + 'hash-format = "sha256"\nhash = "' + sha(index)
                + '"\n\n[versions]\nminecraft = "1.21.1"\nneoforge = "21.1.251"\n').encode()
        (release / 'pack.toml').write_bytes(pack)
        pointer = ('format.version=1\nrelease=' + revision + '\npack.sha256=' + sha(pack)
                   + '\nfiles.sha256=' + sha(tsv) + '\n').encode()
        if promote:
            self.promote(pointer)
        return pointer

    def promote(self, pointer):
        temporary = self.root / 'current.properties.new'
        temporary.write_bytes(pointer)
        temporary.replace(self.root / 'current.properties')


@unittest.skipUnless(JAVA21 and PACKWIZ, 'Requires JAVA21 and the pinned PACKWIZ_JAR for real integration tests')
class ClientUpdaterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        TMP.mkdir(parents=True, exist_ok=True)
        cls.build_temp = tempfile.TemporaryDirectory(prefix='aethernum-updater-build-', dir=TMP)
        cls.build = Path(cls.build_temp.name)
        cls.java = Path(JAVA21)
        if cls.java.is_dir():
            cls.java = cls.java / ('java.exe' if os.name == 'nt' else 'java')
        cls.java = cls.java.resolve()
        cls.installer = Path(PACKWIZ).resolve()
        if not cls.java.is_file() or not cls.installer.is_file():
            raise RuntimeError('JAVA21/PACKWIZ_JAR do not identify installed verification artifacts')
        suffix = '.exe' if os.name == 'nt' else ''
        cls.javac = cls.java.with_name('javac' + suffix)
        cls.jar_tool = cls.java.with_name('jar' + suffix)
        cls.classes = cls.build / 'classes'
        cls.classes.mkdir()
        cls.holder_source = cls.build / 'HoldGame.java'
        cls.holder_source.write_text('''
import java.nio.file.*;
public class HoldGame {
 public static void main(String[] args) throws Exception {
  if(args[0].equals("--echo")) {
   Files.write(Path.of(args[1]),System.in.readAllBytes()); return;
  }
  if(args[0].equals("--exit")) { System.exit(Integer.parseInt(args[1])); }
  Path started=Path.of(args[0]), finish=Path.of(args[1]);
  Files.writeString(started,"started");
  long deadline=System.nanoTime()+20_000_000_000L;
  while(!Files.exists(finish) && System.nanoTime()<deadline) Thread.sleep(25);
 }
}
''')
        subprocess.run([str(cls.javac), '--release', '21', '-encoding', 'UTF-8', '-d', str(cls.classes),
                        str(SOURCE), str(SOURCE.with_name('InstallUpdater.java')), str(cls.holder_source)], check=True, timeout=60, capture_output=True)
        cls.updater = cls.build / 'updater.jar'
        subprocess.run([str(cls.jar_tool), '--create', '--file', str(cls.updater), '--main-class', 'FamilyUpdater',
                        '-C', str(cls.classes), '.'], check=True, timeout=30, capture_output=True)

    @classmethod
    def tearDownClass(cls):
        cls.build_temp.cleanup()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='family profile with spaces ', dir=TMP)
        self.root = Path(self.temp.name)
        self.web = self.root / 'published family releases'
        self.web.mkdir()
        self.http = ReleaseHTTP(self.web)
        self.game = self.root / 'Existing Prism Profile/minecraft'
        self.game.mkdir(parents=True)
        self.home = self.game / '.aethernum'
        self.home.mkdir()
        shutil.copyfile(self.updater, self.home / 'updater.jar')
        shutil.copyfile(self.installer, self.home / 'installer.jar')
        (self.home / 'updater.properties').write_text(
            'base.url=' + self.http.url + '\ninstaller.sha256=' + sha(self.installer.read_bytes()) + '\n')
        self.a = collections.OrderedDict([
            ('mods/replace-1.jar', (data_jar('version one'), 'managed')),
            ('mods/removed.jar', (data_jar('remove on next release'), 'managed')),
            ('kubejs/server_scripts/family.js', (b'// original accepted script\n', 'managed')),
            ('config/sol_valheim_reforged-common.toml', (b'base_health = 6.0\n', 'managed')),
            ('config/example-client.toml', (b'initial = true\n', 'default')),
        ])
        for path, (content, _) in self.a.items():
            target = self.game / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        (self.home / 'baseline.tsv').write_bytes(records_tsv(self.a))
        self.personal = {
            'options.txt': b'key_key.forward:key.keyboard.u\nrenderDistance:9\n',
            'screenshots/family.png': b'personal screenshot',
            'saves/Local family world/level.dat': b'existing local save',
            'XaeroWaypoints/Multiplayer_family/points.txt': b'our home',
            'XaeroWorldMap/Multiplayer_family/region.zip': b'already explored',
            'blueprints/Ilusha/house.nbt': b'personal build',
            'schematics/factory.nbt': b'personal factory',
            'config/example-client.toml': b'initial = false\nmy_key = "R4"\n',
            'config/unrelated-client.toml': b'hud = "my layout"\n',
            'kubejs/config/client.json': b'{"showStartupErrors": false}',
        }
        for path, data in self.personal.items():
            target = self.game / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        self.instance = self.game.parent / 'instance.cfg'
        self.instance.write_bytes(b'[General]\nname=Our existing game\nCustom=personal\n')
        self.accounts = self.game.parents[2] / 'accounts.json'
        self.accounts.write_bytes(b'{"profile":"existing-offline-uuid"}')
        self.account_before = self.accounts.read_bytes()
        self.instance_before = self.instance.read_bytes()
        self.http.publish('a' * 40, self.a)

    def tearDown(self):
        self.http.stop()
        self.temp.cleanup()

    def command(self, mode='sync', *, property=None, args=(), expected=0, timeout=180, input=None):
        command = [str(self.java)]
        if property:
            command.append('-D' + property)
        command += ['-jar', str(self.home / 'updater.jar'), mode, *map(str, args)]
        env = dict(os.environ)
        env.pop('INST_MC_DIR', None)
        result = subprocess.run(command, cwd=self.game, env=env, text=True, capture_output=True,
                                timeout=timeout, encoding='utf-8', errors='replace', input=input)
        if expected is not None:
            self.assertEqual(result.returncode, expected, (result.stdout + result.stderr)[-6000:])
        return result

    def assert_personal(self):
        for path, content in self.personal.items():
            self.assertEqual((self.game / path).read_bytes(), content, path)
        self.assertEqual(self.accounts.read_bytes(), self.account_before)
        self.assertEqual(self.instance.read_bytes(), self.instance_before)

    def assert_release(self, records):
        expected = set()
        for path, (content, mode) in records.items():
            if mode == 'managed':
                self.assertEqual((self.game / path).read_bytes(), content, path)
                if path.startswith('mods/'):
                    expected.add(path)
        self.assertEqual({p.relative_to(self.game).as_posix() for p in (self.game / 'mods').rglob('*.jar')}, expected)
        self.assert_personal()

    def b_release(self):
        return collections.OrderedDict([
            ('mods/replace-2.jar', (data_jar('version two'), 'managed')),
            ('mods/added.jar', (data_jar('new mod'), 'managed')),
            ('kubejs/server_scripts/family.js', (b'// next accepted script\n', 'managed')),
            ('config/sol_valheim_reforged-common.toml', (b'base_health = 6.0\n// updated rule explanation\n', 'managed')),
            ('config/example-client.toml', (b'new_default = true\n', 'default')),
            ('config/new-client.toml', (b'initial_profile = true\n', 'default')),
        ])

    def test_plain_http_requires_explicit_exact_private_host(self):
        path=self.home/'updater.properties'
        installer_hash=sha(self.installer.read_bytes())
        for host,allowed,enabled,expected in (
                ('10.23.45.67','10.23.45.67',True,0),
                ('172.20.1.2','172.20.1.2',True,0),
                ('192.168.42.8','192.168.42.8',True,0),
                ('10.23.45.67','10.23.45.68',True,1),
                ('10.23.45.67','10.23.45.67',False,1),
                ('8.8.8.8','8.8.8.8',True,1),
                ('192.168.42.999','192.168.42.999',True,1)):
            path.write_text('base.url=http://'+host+':1234/\ninstaller.sha256='+installer_hash
                +'\nallow.lan.http='+str(enabled).lower()+'\nlan.http.host='+allowed+'\n')
            with self.subTest(host=host,allowed=allowed,enabled=enabled):
                self.command('status',expected=expected)

    def test_existing_adoption_and_noop_have_no_jar_redownload(self):
        self.command()
        self.assert_release(self.a)
        self.assertFalse(any('/managed/mods/' in path for path in self.http.requests), self.http.requests)
        state = (self.home / 'installed.properties').read_bytes()
        before = self.http.requests.copy()
        self.command()
        delta = self.http.requests - before
        self.assertEqual(dict(delta), {'/current.properties': 1})
        self.assertEqual((self.home / 'installed.properties').read_bytes(), state)
        self.assert_personal()

    def test_real_publisher_manifest_is_accepted_by_actual_java_parser(self):
        # Exercise the cross-language contract on every real locked mod/config,
        # without downloading JARs or inspecting a family's installed profile.
        source_root = SOURCE.resolve().parents[3]
        sys.path.insert(0, str(source_root/'ops'))
        try:
            from client_release import records, tsv
            manifest = self.root/'actual-source-manifest.tsv'
            manifest.write_bytes(tsv(records(source_root)))
        finally:
            sys.path.pop(0)
        probe = self.root/'ManifestPolicyProbe.java'
        probe.write_text('''
import java.nio.file.*;
public class ManifestPolicyProbe {
 public static void main(String[] args) throws Exception {
  var method=FamilyUpdater.class.getDeclaredMethod("parseManifest", byte[].class);
  method.setAccessible(true);
  method.invoke(null,(Object)Files.readAllBytes(Path.of(args[0])));
 }
}
''')
        subprocess.run([str(self.javac),'--release','21','-cp',str(self.classes),'-d',str(self.root),str(probe)],
                       check=True,timeout=30,capture_output=True)
        result=subprocess.run([str(self.java),'-cp',str(self.root)+os.pathsep+str(self.classes),
                               'ManifestPolicyProbe',str(manifest)],capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)

    def test_map_mod_jars_update_while_personal_map_data_is_preserved(self):
        records=collections.OrderedDict(self.a)
        for name in ('xaerominimap-neoforge.jar','xaeroworldmap-neoforge.jar','xaerolib-neoforge.jar'):
            records['mods/'+name]=(data_jar(name),'managed')
        self.http.publish('e'*40,records)
        self.command()
        self.assert_release(records)
        self.assert_personal()

    def test_next_release_replaces_removes_adds_and_preserves_personal(self):
        self.command()
        b = self.b_release()
        self.http.publish('b' * 40, b)
        self.command()
        self.assert_release(b)
        self.assertFalse((self.game / 'mods/replace-1.jar').exists())
        self.assertFalse((self.game / 'mods/removed.jar').exists())
        self.assertEqual((self.game / 'config/new-client.toml').read_bytes(), b['config/new-client.toml'][0])
        self.assertGreater(self.http.requests['/releases/' + 'b' * 40 + '/managed/mods/added.jar'], 0)
        self.assertTrue(list((self.home / 'history').iterdir()))
        # A player-deleted initialized default is not resurrected by later releases.
        (self.game / 'config/new-client.toml').unlink()
        c = collections.OrderedDict(b)
        c['config/new-client.toml'] = (b'changed_default = true\n', 'default')
        self.http.publish('c' * 40, c)
        self.command()
        self.assertFalse((self.game / 'config/new-client.toml').exists())
        self.assert_personal()

    def test_corrupt_and_interrupted_download_never_change_live_release(self):
        self.command()
        b = self.b_release()
        self.http.publish('b' * 40, b)
        bad_path = '/releases/' + 'b' * 40 + '/managed/mods/added.jar'
        state = (self.home / 'installed.properties').read_bytes()
        for mode in ('corrupt', 'interrupt'):
            with self.subTest(mode=mode):
                getattr(self.http, mode).add(bad_path)
                self.command(expected=1)
                self.assert_release(self.a)
                self.assertEqual((self.home / 'installed.properties').read_bytes(), state)
                self.assertFalse((self.home / 'transaction').exists())
                getattr(self.http, mode).clear()
        self.assertGreaterEqual(self.http.requests[bad_path], 2)
        self.command()
        self.assert_release(b)

    def test_offline_endpoint_leaves_installed_pack_intact(self):
        self.command()
        state = (self.home / 'installed.properties').read_bytes()
        with socket.socket() as reserve:
            reserve.bind(('127.0.0.1', 0))
            closed_port = reserve.getsockname()[1]
        (self.home / 'updater.properties').write_text('base.url=http://127.0.0.1:' + str(closed_port)
            + '/\ninstaller.sha256=' + sha(self.installer.read_bytes()) + '\n')
        result = self.command(expected=1)
        self.assertIn('недоступен', result.stderr)
        self.assert_release(self.a)
        self.assertEqual((self.home / 'installed.properties').read_bytes(), state)

    def test_crash_mid_activation_recovers_prior_complete_set_before_network(self):
        self.command()
        state = (self.home / 'installed.properties').read_bytes()
        b = self.b_release()
        self.http.publish('b' * 40, b)
        self.command(property='aethernum.test.crashAfterWrites=1', expected=87)
        self.assertTrue((self.home / 'transaction/journal.properties').exists())
        result = self.command('run', args=(self.java, '-version'), expected=1)
        self.assertIn('незавершённое', result.stderr)
        # Recovery itself does not need the endpoint to be reachable.
        self.command('recover')
        self.assert_release(self.a)
        self.assertEqual((self.home / 'installed.properties').read_bytes(), state)
        self.command('recover')
        self.command()
        self.assert_release(b)

    def test_headers_without_body_have_deadline_release_lock_and_never_start_game(self):
        self.command()
        state = (self.home / 'installed.properties').read_bytes()
        marker = self.root / 'must never launch'
        self.http.stall.add('/current.properties')
        for mode in ('sync', 'run'):
            with self.subTest(mode=mode):
                started = time.monotonic()
                self.command(mode, property='aethernum.test.httpTimeoutMillis=350',
                    args=() if mode == 'sync' else (self.java, '-cp', self.classes, 'HoldGame', '--echo', marker),
                    expected=1, timeout=5)
                self.assertLess(time.monotonic() - started, 5)
                self.assertFalse(marker.exists())
                self.assert_release(self.a)
                self.assertEqual((self.home / 'installed.properties').read_bytes(), state)
                self.command('recover', timeout=5)  # process exited and released update.lock
        self.http.stall.clear()
        self.command()

    def test_body_size_limit_still_applies_with_complete_body_deadline(self):
        self.command()
        (self.web / 'current.properties').write_bytes(b'x' * 65537)
        self.command(expected=1, timeout=5)
        self.assert_release(self.a)
        self.command('recover', timeout=5)

    def test_recovery_refuses_corrupt_backup_and_later_live_edit_without_any_writes(self):
        self.command()
        self.http.publish('b' * 40, self.b_release())
        self.command(property='aethernum.test.crashAfterWrites=1', expected=87)
        transaction = self.home / 'transaction'
        backup = next((transaction / 'before').rglob('*.jar'))
        original = backup.read_bytes()
        marker = self.root / 'must never launch'
        for damage in ('backup', 'live'):
            with self.subTest(damage=damage):
                backup.write_bytes(b'broken backup' if damage == 'backup' else original)
                if damage == 'live':
                    (self.game / 'kubejs/server_scripts/family.js').write_bytes(b'personal edit after crash')
                snapshot = {p.relative_to(self.game): p.read_bytes() for p in self.game.rglob('*') if p.is_file()}
                self.command('recover', expected=1)
                self.command('run', args=(self.java, '-cp', self.classes, 'HoldGame', '--echo', marker), expected=1)
                self.assertFalse(marker.exists())
                self.assertTrue((transaction / 'journal.properties').exists())
                self.assertEqual(snapshot, {p.relative_to(self.game): p.read_bytes()
                    for p in self.game.rglob('*') if p.is_file()})
                self.assert_personal()

    def test_known_file_corruption_is_repaired_not_accepted_from_cache_metadata(self):
        self.command()
        (self.game / 'mods/replace-1.jar').write_bytes(b'local corruption')
        self.command()
        self.assert_release(self.a)

    def test_unknown_or_modified_legacy_jar_is_preserved_and_adoption_blocked(self):
        unknown = self.game / 'mods/my-private-addon.jar'
        unknown.write_bytes(data_jar('not part of family release'))
        before = unknown.read_bytes()
        result = self.command(expected=1)
        self.assertIn('неизвестные JAR', result.stderr)
        self.assertEqual(unknown.read_bytes(), before)
        self.assertFalse((self.home / 'installed.properties').exists())
        unknown.unlink()
        changed = self.game / 'mods/replace-1.jar'
        changed.write_bytes(data_jar('private modified version'))
        before = changed.read_bytes()
        result = self.command(expected=1)
        self.assertIn('изменён', result.stderr)
        self.assertEqual(changed.read_bytes(), before)
        self.assert_personal()

    def test_pointer_and_manifest_are_verified_before_live_writes(self):
        self.command()
        b = self.b_release()
        pointer = self.http.publish('b' * 40, b)
        bad = pointer.replace(b'files.sha256=', b'files.sha256=0')
        self.http.promote(bad)
        self.command(expected=1)
        self.assert_release(self.a)
        self.http.promote(pointer)
        (self.web / 'releases' / ('b' * 40) / 'files.tsv').write_bytes(b'not the authenticated manifest')
        self.command(expected=1)
        self.assert_release(self.a)

    def test_maintenance_pointer_blocks_sync_and_game_start(self):
        self.command()
        pointer = (self.web / 'current.properties').read_bytes()
        self.http.promote(pointer + b'status=maintenance\n')
        result = self.command(expected=1)
        self.assertIn('ещё проверяет выпуск', result.stderr)
        self.command('run', args=(self.java, '-version'), expected=1)
        self.assert_release(self.a)
        self.http.promote(pointer)
        self.command()

    def test_pointer_promotion_during_download_does_not_mix_releases(self):
        self.command()
        b = self.b_release()
        c = self.b_release()
        c['mods/added.jar'] = (data_jar('third accepted generation'), 'managed')
        c['kubejs/server_scripts/family.js'] = (b'// third generation\n', 'managed')
        c_pointer = self.http.publish('c' * 40, c, promote=False)
        self.http.publish('b' * 40, b)
        download = '/releases/' + 'b' * 40 + '/managed/mods/added.jar'
        self.http.callbacks[download] = lambda: self.http.promote(c_pointer)
        self.command()
        self.assert_release(b)
        # run rechecks the accepted pointer; a newly superseded client cannot launch.
        self.command('run', args=(self.java, '-version'), expected=1)
        self.command()
        self.assert_release(c)

    def test_protected_paths_and_windows_case_collisions_are_rejected(self):
        self.command()
        for number, (path, mode) in enumerate([
                ('options.txt', 'default'), ('blueprints/Ilusha/house.nbt', 'managed'),
                ('config/xaero/waypoints.txt', 'default'), ('../escaped.jar', 'managed'),
                ('kubejs/config/client.json', 'managed'), ('resourcepacks/MyPersonalPack/a.txt', 'managed')]):
            with self.subTest(path=path):
                records = collections.OrderedDict(self.a)
                records[path] = (b'forbidden overwrite', mode)
                self.http.publish(f'{number + 1:040x}', records)
                self.command(expected=1)
                self.assert_release(self.a)
        records = collections.OrderedDict(self.a)
        records['mods/REPLACE-1.jar'] = (data_jar('ambiguous on Windows'), 'managed')
        self.http.publish('d' * 40, records)
        self.command(expected=1)
        self.assert_release(self.a)

    def test_symlink_in_managed_path_is_not_followed(self):
        self.command()
        target = self.game / 'mods/replace-1.jar'
        external = self.root / 'outside.jar'
        external.write_bytes(data_jar('must stay outside'))
        target.unlink()
        try:
            target.symlink_to(external)
        except OSError as error:
            self.skipTest('Host cannot create symlinks: ' + str(error))
        content = external.read_bytes()
        self.command(expected=1)
        self.assertEqual(external.read_bytes(), content)
        self.assertTrue(target.is_symlink())
        self.assert_personal()

    def test_run_holds_exclusive_lock_until_child_game_exits(self):
        self.command()
        started = self.root / 'game started'
        finish = self.root / 'game finish'
        command = [str(self.java), '-jar', str(self.home / 'updater.jar'), 'run', str(self.java),
                   '-cp', str(self.classes), 'HoldGame', str(started), str(finish)]
        env = dict(os.environ)
        env.pop('INST_MC_DIR', None)
        child = subprocess.Popen(command, cwd=self.game, env=env, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 10
            while not started.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(.025)
            self.assertTrue(started.exists(), 'Wrapped Java child did not start')
            result = self.command(expected=1)
            self.assertIn('уже запущен или обновляется', result.stderr)
            self.assert_release(self.a)
        finally:
            finish.write_text('exit')
            stdout, stderr = child.communicate(timeout=10)
        self.assertEqual(child.returncode, 0, stdout + stderr)
        self.command()

    def test_run_forwards_launcher_stdin_and_returns_child_exit_code(self):
        self.command()
        output = self.root / 'launcher input arrived'
        payload = 'launch protocol test\nsecond line\n'
        self.command('run', args=(self.java, '-cp', self.classes, 'HoldGame', '--echo', output), input=payload)
        self.assertEqual(output.read_text(), payload)
        self.command('run', args=(self.java, '-cp', self.classes, 'HoldGame', '--exit', '42'), expected=42)


if __name__ == '__main__':
    unittest.main(verbosity=2)
