"""S3 media copy for the tester migration: list, copy, re-tag, verify."""

from dataclasses import dataclass, field
from typing import Any, Iterable, List, Mapping

from botocore.exceptions import ClientError

from .transform import rewrite


@dataclass(frozen=True)
class MediaObject:
    key: str
    size: int


@dataclass
class MediaResult:
    copied: int = 0
    verified: int = 0
    mismatched: List[str] = field(default_factory=list)


def list_objects(s3: Any, bucket: str, prefixes: Iterable[str]) -> List[MediaObject]:
    found: List[MediaObject] = []
    paginator = s3.get_paginator("list_objects_v2")
    for prefix in prefixes:
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            found += [
                MediaObject(o["Key"], int(o["Size"])) for o in page.get("Contents", [])
            ]
    return found


def copy_objects(
    s3: Any,
    source_bucket: str,
    target_bucket: str,
    objects: Iterable[MediaObject],
    replacements: Mapping[str, str],
) -> MediaResult:
    """Copy each object unless already present, then check every target size.

    An existing target object is kept (re-runs are no-ops) but still verified:
    a size mismatch is reported, never silently accepted.
    """
    result = MediaResult()
    for obj in objects:
        new_key = rewrite(obj.key, replacements)
        if _size(s3, target_bucket, new_key) is None:
            s3.copy({"Bucket": source_bucket, "Key": obj.key}, target_bucket, new_key)
            _copy_tags(s3, source_bucket, obj.key, target_bucket, new_key, replacements)
            result.copied += 1
        if _size(s3, target_bucket, new_key) == obj.size:
            result.verified += 1
        else:
            result.mismatched.append(new_key)
    return result


def _copy_tags(s3, source_bucket, key, target_bucket, new_key, replacements) -> None:
    # Multipart copies drop tags and single-part ones keep the old user id;
    # set them explicitly with ids rewritten (uploads are tagged user_id=<sub>).
    tags = s3.get_object_tagging(Bucket=source_bucket, Key=key)["TagSet"]
    if tags:
        s3.put_object_tagging(
            Bucket=target_bucket,
            Key=new_key,
            Tagging={"TagSet": rewrite(tags, replacements)},
        )


def _size(s3: Any, bucket: str, key: str):
    try:
        return int(s3.head_object(Bucket=bucket, Key=key)["ContentLength"])
    except ClientError as exc:
        if exc.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
            return None
        raise
