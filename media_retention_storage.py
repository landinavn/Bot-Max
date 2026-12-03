"""Delete and confirm an exact immutable version in a separately authorized bucket."""
from botocore.exceptions import ClientError


def version_remover(client, bucket):
    if not isinstance(bucket, str) or not bucket or bucket == "vision-board-bot-images":
        raise ValueError("Historical bucket is excluded from automatic deletion")

    def exists(key, version):
        try:
            head = client.head_object(Bucket=bucket, Key=key, VersionId=version)
        except ClientError as error:
            status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            code = error.response.get("Error", {}).get("Code")
            if status == 404 and code in {"404", "NotFound", "NoSuchKey", "NoSuchVersion"}:
                return False
            raise
        if head.get("VersionId") != version or head.get("DeleteMarker"):
            raise ValueError("Storage did not confirm the registered object version")
        return True

    def remove(key, version):
        if not key or not version or version.lower() == "null":
            raise ValueError("An exact versioned object is required")
        if not exists(key, version):
            return True
        client.delete_object(Bucket=bucket, Key=key, VersionId=version)
        return not exists(key, version)

    return remove


def _not_found(error):
    return (error.response.get('ResponseMetadata', {}).get('HTTPStatusCode') == 404
            and error.response.get('Error', {}).get('Code') in {'404', 'NotFound', 'NoSuchKey', 'NoSuchVersion'})


def exact_s3_remover(client, bucket, *, conditional_verified=False, exclusive_policy=None, evidence=False):
    """Use version identity or an attested, server-enforced If-Match precondition."""
    from media_lifecycle_runtime import _exclusive, version_identity
    import hashlib
    import json

    def verified_fence():
        if not exclusive_policy or not _exclusive.get():
            return False
        raw = json.loads(client.get_bucket_policy(Bucket=bucket)['Policy'])
        canonical = json.dumps(raw, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()
        return hashlib.sha256(canonical).hexdigest() == exclusive_policy

    def remove(key, expected):
        version = expected.get('version')
        if version and version.lower() == 'null':
            return False
        if not version and not conditional_verified and not verified_fence():
            return False
        args = {'Bucket': bucket, 'Key': key}
        if version:
            args['VersionId'] = version
            # Deleting one of multiple revisions could make an older object readable again.
            for page in client.get_paginator('list_object_versions').paginate(Bucket=bucket, Prefix=key):
                if any(item['Key'] == key and item['VersionId'] != version
                       for item in page.get('Versions', ())):
                    return False
        try:
            current = client.head_object(**args)
        except ClientError as error:
            if _not_found(error):
                return 'absence_verified' if evidence else True
            raise
        if version_identity(current) != expected:
            return False
        if not version and conditional_verified:
            args_to_delete = {**args, 'IfMatch': expected['etag']}
        else:
            args_to_delete = args
        client.delete_object(**args_to_delete)
        try:
            client.head_object(**args)
        except ClientError as error:
            if _not_found(error):
                return 'deleted_and_verified' if evidence else True
            raise
        return False

    return remove


def exact_local_remover(root, *, evidence=False):
    """Remove an exact immutable local inode in a directory exclusively held by the service UID."""
    from contextlib import ExitStack
    import hashlib
    import os
    from pathlib import Path
    import stat
    from media_lifecycle_runtime import local_identity

    root = Path(root)
    if not root.is_absolute() or root.resolve() != root:
        raise ValueError('Canonical studio root required')

    def verify_directory(fd):
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError('Unexpected local media writer')

    def remove(locator, expected):
        parts = locator.split('/')
        if not all(name and name not in {'.', '..'} and '\\' not in name for name in parts):
            return False
        directory_flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
        with ExitStack() as stack:
            dir_fd = os.open(root, directory_flags)
            stack.callback(os.close, dir_fd)
            verify_directory(dir_fd)
            try:
                for name in parts[:-1]:
                    dir_fd = os.open(name, directory_flags, dir_fd=dir_fd)
                    stack.callback(os.close, dir_fd)
                    verify_directory(dir_fd)
                file = os.open(parts[-1], os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDONLY, dir_fd=dir_fd)
            except FileNotFoundError:
                return 'absence_verified' if evidence else True
            with os.fdopen(file, 'rb') as stream:
                initial = os.fstat(stream.fileno())
                if not stat.S_ISREG(initial.st_mode) or initial.st_uid != os.getuid() or initial.st_nlink != 1:
                    return False
                checksum = hashlib.file_digest(stream, 'sha256').hexdigest()
            info = os.stat(parts[-1], dir_fd=dir_fd, follow_symlinks=False)
            if local_identity(info, checksum) != expected or local_identity(initial, checksum) != expected:
                return False
            os.unlink(parts[-1], dir_fd=dir_fd)
            os.fsync(dir_fd)
            return 'deleted_and_verified' if evidence else True

    return remove
