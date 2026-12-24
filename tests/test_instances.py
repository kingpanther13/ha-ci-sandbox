import importlib.util
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import urllib.error


SOURCE = Path(__file__).resolve().parents[1] / 'ha_ci_sandbox/instances.py'
spec = importlib.util.spec_from_file_location('instances', SOURCE)
instances = importlib.util.module_from_spec(spec) if SOURCE.exists() else None
if instances:
    spec.loader.exec_module(instances)


class InstanceProfiles(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(instances, 'Instance profile support is missing')

    def test_existing_options_keep_all_legacy_paths(self):
        plans = instances.resolve({'instances': 2})
        self.assertEqual([(p['data_dir'], p['work_dir'], p['cache_dir']) for p in plans], [
            ('/data/hub', '/data/work', '/data/bundle'),
            ('/data/hub-2', '/data/work-2', '/data/bundle')])

    def test_versions_select_separate_bundles_and_persistent_databases(self):
        plans = instances.resolve({'instances': 2, 'instance_profiles': [
            {'instance': 1, 'profile': 'v1', 'bundle_dir': '/share/app-v1'},
            {'instance': 2, 'profile': 'v2', 'bundle_dir': '/share/app-v2'}]})
        self.assertEqual(plans[0]['data_dir'], '/data/profiles/v1/instance-1/hub')
        self.assertEqual(plans[1]['data_dir'], '/data/profiles/v2/instance-2/hub')
        self.assertEqual(plans[1]['bundle_dir'], '/share/app-v2')
        self.assertNotEqual(plans[1]['cache_dir'], '/data/bundle')
        self.assertEqual(instances.resolve({'instance_profiles': [
            {'instance': 1, 'profile': 'v1'}]})[0]['data_dir'], plans[0]['data_dir'])

    def test_same_profile_never_shares_database_between_instances(self):
        plans = instances.resolve({'instances': 2, 'instance_profiles': [
            {'instance': n, 'profile': 'preview'} for n in (1, 2)]})
        self.assertNotEqual(plans[0]['data_dir'], plans[1]['data_dir'])

    def test_custom_directory_does_not_inherit_shared_url(self):
        plan = instances.resolve({'bundle_url': 'https://example.com/stable.tgz',
            'instance_profiles': [{'instance': 1, 'profile': 'preview',
                                   'bundle_dir': '/share/preview'}]})[0]
        self.assertEqual(plan['bundle_url'], '')

    def test_url_only_override_does_not_select_shared_directory(self):
        plan = instances.resolve({'instance_profiles': [{'instance': 1, 'profile': 'preview',
            'bundle_url': 'https://example.com/preview.tgz'}]})[0]
        self.assertEqual(plan['bundle_dir'], '')

    def test_invalid_and_duplicate_profiles_are_rejected(self):
        for rows in ([{'instance': 1, 'profile': '../other'}],
                     [{'instance': 1, 'profile': 'x'}, {'instance': 1, 'profile': 'y'}],
                     [{'instance': 2, 'profile': 'x'}],
                     [{'instance': True, 'profile': 'x'}],
                     [{'instance': 1, 'profile': 'x', 'bundle_sha256': 'bad'}]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                instances.resolve({'instance_profiles': rows})

    def test_plain_http_needs_a_checksum_and_a_redirect_may_not_leave_https(self):
        with self.assertRaises(ValueError):
            instances.resolve({'bundle_url': 'http://example.com/a.tgz'})
        instances.resolve({'bundle_url': 'http://example.com/a.tgz', 'bundle_sha256': 'a' * 64})
        request = instances.urllib.request.Request('https://example.com/a.tgz')
        with self.assertRaises(ValueError):
            instances.HttpsOnly().redirect_request(request, None, 302, 'Found', {}, 'http://example.com/a.tgz')
        self.assertIsNotNone(instances.HttpsOnly().redirect_request(request, None, 302, 'Found', {}, 'https://example.com/b.tgz'))

    def test_an_instance_can_need_another_enabled_one(self):
        row = {'instance': 3, 'profile': 'front', 'needs': 2}
        self.assertEqual([p['needs'] for p in instances.resolve({'instances': 3, 'instance_profiles': [row]})], [None, None, 2])
        for needs in (3, 4, 0, '2', True):
            with self.assertRaises(ValueError):
                instances.resolve({'instances': 3, 'instance_profiles': [row | {'needs': needs}]})
        with self.assertRaises(ValueError):  # no chains
            instances.resolve({'instances': 3, 'instance_profiles': [row, {'instance': 2, 'profile': 'b', 'needs': 1}]})

    def test_the_shared_network_lists_enabled_instances_once(self):
        for shared in ([], [1, 2]):
            instances.check_network({'instances': 2, 'shared_network': shared})
        for shared in ([3], [1, 1], ['1']):
            with self.assertRaises(ValueError):
                instances.check_network({'instances': 2, 'shared_network': shared})

    def test_changing_download_source_uses_a_new_cache(self):
        def plan(url):
            return instances.resolve({'instance_profiles': [{'instance': 1,
                'profile': 'preview', 'bundle_url': url}]})[0]
        self.assertNotEqual(plan('https://example.com/a.tgz')['cache_dir'],
                            plan('https://example.com/b.tgz')['cache_dir'])

    def test_null_optional_bundle_options_are_accepted(self):
        plan = instances.resolve({'bundle_url': None, 'bundle_sha256': None,
            'instance_profiles': [{'instance': 1, 'profile': 'preview',
                                   'bundle_sha256': None}]})[0]
        self.assertEqual(plan['bundle_sha256'], '')
        self.assertEqual(plan['bundle_url'], '')

    def test_null_profile_checksum_preserves_inherited_verification(self):
        checksum = 'a' * 64
        plans = instances.resolve({'instances': 2, 'bundle_sha256': checksum,
            'bundle_url': 'https://example.com/shared.tgz', 'instance_profiles': [
                {'instance': 1, 'profile': 'inherited', 'bundle_sha256': None},
                {'instance': 2, 'profile': 'custom', 'bundle_sha256': None,
                 'bundle_url': 'https://example.com/custom.tgz'}]})
        self.assertEqual(plans[0]['bundle_sha256'], checksum)
        self.assertEqual(plans[1]['bundle_sha256'], '')

    def test_download_failure_keeps_other_instances_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plans = instances.resolve({'instances': 2, 'instance_profiles': [
                {'instance': 2, 'profile': 'preview', 'bundle_url': 'https://example.com/missing.tgz'}]})
            for plan in plans:
                for key in ('data_dir', 'work_dir', 'cache_dir'):
                    plan[key] = str(root / str(plan['instance']) / key)
                plan['bundle_dir'] = ''
            with patch.object(instances.urllib.request.OpenerDirector, 'open', side_effect=urllib.error.URLError('offline')):
                instances.prepare_instances(plans, root / 'instances.json')
            self.assertEqual(len(json.loads((root / 'instances.json').read_text())), 2)
            self.assertNotIn('https://example.com/missing.tgz', (root / 'instances.json').read_text())
            self.assertTrue(Path(plans[0]['data_dir']).is_dir())
            self.assertFalse(instances.has_bundle(plans[1]['cache_dir']))

    def test_valid_bundle_recovers_incomplete_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); destination = root / 'bundle'; destination.mkdir()
            (destination / 'partial').write_text('interrupted download')
            instances.extract_bundle(self.archive(root), destination)
            self.assertTrue(instances.has_bundle(destination))
            self.assertFalse((destination / 'partial').exists())

    def test_a_cached_bundle_with_another_checksum_is_never_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); data = self.archive(root).read_bytes(); cached = root / 'cache/bundle'
            (cached / 'launcher').mkdir(parents=True)
            for name in ('app.jar', 'launcher/start.sh'):
                (cached / name).write_text('old')
            plan = {'bundle_dir': '', 'cache_dir': str(cached), 'bundle_url': 'http://example.com/a.tgz',
                    'bundle_sha256': instances.hashlib.sha256(data).hexdigest()}
            with patch.object(instances.urllib.request, 'urlopen', side_effect=OSError('offline')), self.assertRaises(OSError):
                instances.prepare_bundle(plan)
            self.assertFalse(instances.has_bundle(cached))
            for _ in range(2):  # the second time there is nothing left to do
                with patch.object(instances.urllib.request, 'urlopen', side_effect=lambda *_a, **_k: io.BytesIO(data)) as fetch:
                    instances.prepare_bundle(plan)
                self.assertEqual((cached / 'app.jar').read_bytes(), b'application')
            fetch.assert_not_called()

    def archive(self, root, unsafe=False):
        path = root / 'bundle.tar.gz'
        with tarfile.open(path, 'w:gz') as archive:
            for name, body in [('wrapper/app.jar', b'application'),
                               ('wrapper/launcher/start.sh', b'#!/bin/sh\nexit 0\n')]:
                info = tarfile.TarInfo(name); info.size = len(body)
                archive.addfile(info, io.BytesIO(body))
            if unsafe:
                info = tarfile.TarInfo('../escaped'); info.size = 1
                archive.addfile(info, io.BytesIO(b'x'))
        return path

    def test_bundle_extraction_accepts_wrapper_and_preserves_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); database = root / 'hub.db'; database.write_text('retained')
            instances.extract_bundle(self.archive(root), root / 'bundle')
            self.assertEqual((root / 'bundle/app.jar').read_bytes(), b'application')
            self.assertEqual(database.read_text(), 'retained')

    def test_traversal_archive_never_writes_outside_staging(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ValueError):
                instances.extract_bundle(self.archive(root, unsafe=True), root / 'bundle')
            self.assertFalse((root / 'escaped').exists())
            self.assertFalse((root / 'bundle').exists())

    def test_app_jar_inherits_like_the_bundle_and_never_changes_data_paths(self):
        sha = 'b' * 64
        plans = instances.resolve({'instances': 4, 'app_jar_url': 'https://example.com/app.jar',
            'app_jar_sha256': sha.upper(), 'instance_profiles': [
                {'instance': 2, 'profile': 'beta', 'bundle_dir': '/share/beta'},
                {'instance': 3, 'profile': 'beta2', 'bundle_dir': '/share/beta',
                 'app_jar_url': 'https://example.com/other.jar', 'app_jar_sha256': 'c' * 64}]})
        self.assertEqual(plans[0]['app_jar'], f'/data/jars/{sha}.jar')
        self.assertEqual(plans[0]['data_dir'], '/data/hub')
        self.assertEqual(plans[1]['app_jar'], '')
        self.assertEqual(plans[2]['app_jar'], '/data/jars/' + 'c' * 64 + '.jar')
        self.assertEqual(plans[3]['app_jar'], f'/data/jars/{sha}.jar')
        self.assertEqual(plans[3]['data_dir'], '/data/hub-4')

    def test_app_jar_url_requires_a_checksum_and_http(self):
        for options in ({'app_jar_url': 'https://example.com/app.jar'},
                        {'app_jar_url': 'https://example.com/app.jar', 'app_jar_sha256': 'bad'},
                        {'app_jar_url': 'file:///etc/passwd', 'app_jar_sha256': 'a' * 64},
                        {'app_jar_url': 'https://example.com/app.jar', 'app_jar_sha256': 'a' * 64,
                         'instance_profiles': [{'instance': 1, 'profile': 'p', 'app_jar_sha256': 'b' * 64}]}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                instances.resolve(options)

    def app_jar_plan(self, root, body):
        import hashlib
        sha = hashlib.sha256(body).hexdigest()
        return dict(instance=1, app_jar_url='https://example.com/app.jar', app_jar_sha256=sha,
                    app_jar=str(root / 'jars' / f'{sha}.jar'))

    def test_app_jar_download_is_verified_and_cached(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); plan = self.app_jar_plan(root, b'new application')
            with patch.object(instances.urllib.request, 'urlopen', return_value=io.BytesIO(b'new application')) as fetch:
                instances.prepare_app_jar(plan)
                instances.prepare_app_jar(plan)
            self.assertEqual(Path(plan['app_jar']).read_bytes(), b'new application')
            self.assertEqual(fetch.call_count, 1)

    def test_damaged_cached_app_jar_is_downloaded_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); plan = self.app_jar_plan(root, b'new application')
            Path(plan['app_jar']).parent.mkdir(parents=True)
            Path(plan['app_jar']).write_bytes(b'damaged')
            with patch.object(instances.urllib.request, 'urlopen', return_value=io.BytesIO(b'new application')) as fetch:
                instances.prepare_app_jar(plan)
            self.assertEqual(Path(plan['app_jar']).read_bytes(), b'new application')
            self.assertEqual(fetch.call_count, 1)

    def test_app_jar_checksum_mismatch_leaves_nothing_behind(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); plan = self.app_jar_plan(root, b'expected')
            with patch.object(instances.urllib.request, 'urlopen', return_value=io.BytesIO(b'tampered')),                     self.assertRaises(ValueError):
                instances.prepare_app_jar(plan)
            self.assertEqual(list((root / 'jars').iterdir()), [])

    def test_unused_app_jars_are_pruned(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('keep.jar', 'old.jar'):
                (root / name).write_text(name)
            instances.prune_app_jars([{'app_jar': str(root / 'keep.jar')}, {'app_jar': ''}], root)
            self.assertEqual(sorted(p.name for p in root.iterdir()), ['keep.jar'])


if __name__ == '__main__':
    unittest.main()
