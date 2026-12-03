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
