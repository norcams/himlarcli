"""Download and verify images described by S3 channel manifests."""

import hashlib
import json
import os
import posixpath
import re
import tempfile


def _object_key(prefix, path):
    """Resolve a manifest path relative to the configured artifact root."""
    if not isinstance(path, str) or not path or path.startswith('/'):
        raise ValueError('S3 object path must be relative')
    if any(part in ('', '.', '..') for part in path.split('/')):
        raise ValueError('Invalid S3 object path')
    return posixpath.join(prefix.strip('/'), path)


def download_s3_image(source, credentials, logger, directory):
    """Return a verified local artifact path, or None on failure.

    Both the manifest and artifact paths are relative to source['prefix'].
    The caller owns the returned file and is responsible for its cleanup.
    """
    path = None
    try:
        # Keep boto3 optional for commands that do not use S3 images.
        import boto3
        from boto3.exceptions import Boto3Error
        from botocore.exceptions import BotoCoreError, ClientError
    except ImportError:
        logger.error('S3 image support requires boto3 (install requirements.txt)')
        return None

    try:
        bucket = source['bucket']
        prefix = source.get('prefix', '')
        manifest_key = _object_key(prefix, source['manifest'])
        client = boto3.client('s3', endpoint_url=credentials['endpoint_url'],
                              region_name=credentials['region'],
                              aws_access_key_id=credentials['aws_access_key_id'],
                              aws_secret_access_key=credentials['aws_secret_access_key'])
        response = client.get_object(Bucket=bucket, Key=manifest_key)
        body = response['Body']
        try:
            manifest = json.loads(body.read())
        finally:
            body.close()
        if not isinstance(manifest, dict):
            raise ValueError('S3 image manifest must be an object')
        artifact_key = _object_key(prefix, manifest['artifact'])
        expected = manifest['sha256']
        if not isinstance(expected, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', expected):
            raise ValueError('Invalid SHA-256 in S3 image manifest')
        expected_size = manifest.get('size')
        if expected_size is not None and (type(expected_size) is not int or expected_size <= 0):
            raise ValueError('Invalid size in S3 image manifest')
        fd, path = tempfile.mkstemp(prefix='s3-image-', suffix='.qcow2', dir=directory)
        os.close(fd)
        client.download_file(bucket, artifact_key, path)
        if expected_size is not None and os.path.getsize(path) != expected_size:
            raise ValueError('S3 image size does not match manifest')
        digest = hashlib.sha256()
        with open(path, 'rb') as artifact:
            for chunk in iter(lambda: artifact.read(1024 * 1024), b''):
                digest.update(chunk)
        if digest.hexdigest() != expected.lower():
            raise ValueError('S3 image SHA-256 does not match manifest')
        logger.debug('Verified S3 image s3://%s/%s', bucket, artifact_key)
        return path
    except (Boto3Error, BotoCoreError, ClientError, OSError,
            ValueError, KeyError, TypeError) as exc:
        logger.error('Could not download or verify S3 image: %s', exc)
        if path and os.path.exists(path):
            os.remove(path)
        return None
