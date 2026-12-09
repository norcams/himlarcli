import ast
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest import mock

from himlarcli.s3_images import download_s3_image


class S3ImageTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.content = b'test image data'
        self.manifest = {
            'artifact': 'artifacts/sha256/image.qcow2',
            'sha256': hashlib.sha256(self.content).hexdigest(),
            'size': len(self.content),
        }
        self.source = {'bucket': 'images', 'prefix': 'osp-forge/dev',
                       'manifest': 'channels/rhel9/stable.json'}
        self.credentials = {'endpoint_url': 'https://s3.example', 'region': 'oslo',
                            'aws_access_key_id': 'key', 'aws_secret_access_key': 'secret'}
        self.client = mock.Mock()
        self.client.get_object.side_effect = lambda **kwargs: {
            'Body': io.BytesIO(json.dumps(self.manifest).encode())}
        self.client.download_file.side_effect = self.download
        boto3 = types.ModuleType('boto3')
        boto3.client = mock.Mock(return_value=self.client)
        boto3_exceptions = types.ModuleType('boto3.exceptions')
        boto3_exceptions.Boto3Error = type('Boto3Error', (Exception,), {})
        botocore = types.ModuleType('botocore')
        exceptions = types.ModuleType('botocore.exceptions')
        exceptions.BotoCoreError = type('BotoCoreError', (Exception,), {})
        exceptions.ClientError = type('ClientError', (Exception,), {})
        self.modules = mock.patch.dict(sys.modules, {'boto3': boto3,
                                                     'boto3.exceptions': boto3_exceptions,
                                                     'botocore': botocore,
                                                     'botocore.exceptions': exceptions})
        self.modules.start()
        self.addCleanup(self.modules.stop)
        self.boto3 = boto3

    def download(self, bucket, key, path):
        with open(path, 'wb') as target:
            target.write(self.content)

    def run_download(self):
        return download_s3_image(self.source, self.credentials, logging.getLogger(__name__),
                                 self.tempdir.name)

    def test_download_and_verify(self):
        path = self.run_download()
        self.assertEqual(Path(path).read_bytes(), self.content)
        self.boto3.client.assert_called_once_with('s3', endpoint_url='https://s3.example',
                                                region_name='oslo', aws_access_key_id='key',
                                                aws_secret_access_key='secret')
        self.client.get_object.assert_called_once_with(
            Bucket='images', Key='osp-forge/dev/channels/rhel9/stable.json')
        self.assertEqual(self.client.download_file.call_args.args[:2],
                         ('images', 'osp-forge/dev/artifacts/sha256/image.qcow2'))

    def test_checksum_mismatch_removes_download(self):
        self.manifest['sha256'] = '0' * 64
        self.assertIsNone(self.run_download())
        self.assertEqual(os.listdir(self.tempdir.name), [])

    def test_size_mismatch_removes_download(self):
        self.manifest['size'] += 1
        self.assertIsNone(self.run_download())
        self.assertEqual(os.listdir(self.tempdir.name), [])

    def test_invalid_manifest_does_not_download(self):
        for artifact in ('../image.qcow2', '/image.qcow2', 'artifacts/../image'):
            with self.subTest(artifact=artifact):
                self.manifest['artifact'] = artifact
                self.assertIsNone(self.run_download())
        self.client.download_file.assert_not_called()

    def test_download_failure_removes_partial_file(self):
        def fail(bucket, key, path):
            Path(path).write_bytes(b'partial')
            raise OSError('download failed')
        self.client.download_file.side_effect = fail
        self.assertIsNone(self.run_download())
        self.assertEqual(os.listdir(self.tempdir.name), [])


class UpdateImageTests(unittest.TestCase):
    def setUp(self):
        # Load only the action helper; importing image.py runs the CLI.
        source = Path(__file__).resolve().parents[1].joinpath('image.py').read_text()
        tree = ast.parse(source)
        function = next(node for node in tree.body
                        if isinstance(node, ast.FunctionDef) and node.name == 'update_image')
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.path = os.path.join(self.tempdir.name, 'image.qcow2')
        Path(self.path).write_bytes(b'image')
        self.kc = mock.Mock()
        self.gc = mock.Mock()
        self.utils = mock.Mock()
        self.utils.get_abs_path.return_value = self.tempdir.name
        self.utils.checksum_file.return_value = 'new-md5'
        self.options = types.SimpleNamespace(dry_run=False, skip_cleanup=False)
        self.download = mock.Mock(return_value=self.path)
        self.create = mock.Mock(return_value=types.SimpleNamespace(id='new'))
        from datetime import datetime
        namespace = {'kc': self.kc, 'gc': self.gc, 'utils': self.utils,
                     'logger': mock.Mock(), 'options': self.options, 'os': os,
                     'datetime': datetime, 'download_s3_image': self.download,
                     'create_image': self.create}
        exec(compile(ast.Module(body=[function], type_ignores=[]), 'image.py', 'exec'), namespace)
        self.update = namespace['update_image']
        self.data = {'s3': {'config': 'uio_s3_images'}, 'depricated': 'old'}
        self.old = {'id': 'old', 'checksum': 'old-md5', 'visibility': 'private'}
        self.gc.find_image.return_value = [self.old]

    def test_s3_replacement_and_cleanup(self):
        self.update('rhel9', self.data, 'uio')
        self.create.assert_called_once()
        self.gc.deactivate.assert_called_once_with(image_id='old')
        self.assertFalse(os.path.exists(self.path))

    def test_identical_image_and_skip_cleanup(self):
        self.utils.checksum_file.return_value = 'old-md5'
        self.options.skip_cleanup = True
        self.update('rhel9', self.data, 'uio')
        self.create.assert_not_called()
        self.gc.deactivate.assert_not_called()
        self.assertTrue(os.path.exists(self.path))

    def test_failed_download_never_publishes(self):
        self.download.return_value = None
        self.update('rhel9', self.data, 'uio')
        self.gc.find_image.assert_not_called()
        self.create.assert_not_called()

    def test_failed_create_preserves_old_image(self):
        self.create.return_value = None
        self.update('rhel9', self.data, 'uio')
        self.gc.deactivate.assert_not_called()
        self.gc.update_image.assert_not_called()

    def test_shared_members_are_granted_access_to_replacement(self):
        self.old['visibility'] = 'shared'
        self.gc.get_image_access.return_value = [types.SimpleNamespace(member_id='project')]
        self.update('rhel9', self.data, 'uio')
        self.gc.set_image_access.assert_called_once_with(project_id='project',
                                                         image_id='new', action='grant')

    def test_dry_run_does_not_grant_shared_access(self):
        self.options.dry_run = True
        self.old['visibility'] = 'shared'
        self.create.return_value = None
        self.gc.get_image_access.return_value = [types.SimpleNamespace(member_id='project')]
        self.update('rhel9', self.data, 'uio')
        self.gc.set_image_access.assert_not_called()

    def test_http_still_uses_download_file(self):
        self.utils.download_file.return_value = self.path
        self.utils.checksum_file.return_value = 'old-md5'
        self.update('image', {'url': 'https://example/', 'latest': 'image.qcow2'}, 'type')
        self.utils.download_file.assert_called_once_with(
            'image.qcow2', 'https://example/image.qcow2', mock.ANY, None, None, 10000)
        self.download.assert_not_called()


if __name__ == '__main__':
    unittest.main()
