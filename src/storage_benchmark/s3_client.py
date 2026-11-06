from __future__ import annotations

from functools import cached_property
from typing import Any, BinaryIO, Protocol

import boto3
from botocore.config import Config

from storage_benchmark.config import S3Settings


class S3Client(Protocol):
    bucket: str

    def put_object(self, key: str, body: bytes | BinaryIO, content_length: int | None = None) -> None:
        ...

    def create_multipart_upload(self, key: str) -> str:
        ...

    def upload_part(self, key: str, upload_id: str, part_number: int, body: bytes) -> str:
        ...

    def complete_multipart_upload(self, key: str, upload_id: str, parts: list[dict[str, str | int]]) -> None:
        ...

    def abort_multipart_upload(self, key: str, upload_id: str) -> str:
        ...

    def get_object_stream(self, key: str) -> BinaryIO:
        ...

    def delete_object(self, key: str) -> None:
        ...

    def list_keys(self, prefix: str) -> list[str]:
        ...

    def head_object(self, key: str) -> dict[str, Any]:
        ...

    def get_object_range(self, key: str, start: int, end: int) -> dict[str, Any]:
        ...


class BotoS3Client:
    def __init__(self, settings: S3Settings) -> None:
        self.bucket = settings.bucket
        self._settings = settings
        self._client = self._connect()

    def _connect(self, **options: Any) -> Any:
        settings = self._settings
        return boto3.client(
            "s3",
            endpoint_url=settings.endpoint_url,
            aws_access_key_id=settings.access_key_id,
            aws_secret_access_key=settings.secret_access_key,
            region_name=settings.region,
            use_ssl=settings.use_ssl,
            config=Config(signature_version="s3v4", s3={"addressing_style": "path"}, **options),
        )

    @cached_property
    def _multipart_initiator(self) -> Any:
        # Retrying a lost create response could leave an extra upload with an unknown ID.
        return self._connect(retries={"total_max_attempts": 1})

    def put_object(self, key: str, body: bytes | BinaryIO, content_length: int | None = None) -> None:
        kwargs = {"Bucket": self.bucket, "Key": key, "Body": body}
        if content_length is not None:
            kwargs["ContentLength"] = content_length
        self._client.put_object(**kwargs)

    def create_multipart_upload(self, key: str) -> str:
        response = self._multipart_initiator.create_multipart_upload(Bucket=self.bucket, Key=key)
        upload_id = response["UploadId"]
        if not upload_id:
            raise ValueError("S3 did not return a multipart upload ID")
        return upload_id

    def upload_part(self, key: str, upload_id: str, part_number: int, body: bytes) -> str:
        response = self._client.upload_part(
            Bucket=self.bucket, Key=key, UploadId=upload_id, PartNumber=part_number,
            Body=body, ContentLength=len(body),
        )
        return response["ETag"]

    def complete_multipart_upload(self, key: str, upload_id: str, parts: list[dict[str, str | int]]) -> None:
        self._client.complete_multipart_upload(
            Bucket=self.bucket, Key=key, UploadId=upload_id, MultipartUpload={"Parts": parts},
        )

    def abort_multipart_upload(self, key: str, upload_id: str) -> str:
        try:
            self._client.abort_multipart_upload(Bucket=self.bucket, Key=key, UploadId=upload_id)
        except self._client.exceptions.NoSuchUpload:
            return "not_found"
        return "aborted"

    def get_object_stream(self, key: str) -> BinaryIO:
        response = self._client.get_object(Bucket=self.bucket, Key=key)
        return response["Body"]

    def delete_object(self, key: str) -> None:
        self._client.delete_object(Bucket=self.bucket, Key=key)

    def head_object(self, key: str) -> dict[str, Any]:
        return self._client.head_object(Bucket=self.bucket, Key=key)

    def get_object_range(self, key: str, start: int, end: int) -> dict[str, Any]:
        return self._client.get_object(Bucket=self.bucket, Key=key, Range=f"bytes={start}-{end}")

    def connection_options(self) -> dict[str, Any]:
        config = self._client.meta.config
        return {"connect_timeout": config.connect_timeout, "read_timeout": config.read_timeout,
                "retries": config.retries, "signature_version": config.signature_version,
                "addressing_style": config.s3.get("addressing_style")}

    def list_keys(self, prefix: str) -> list[str]:
        keys: list[str] = []
        paginator = self._client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix):
            keys.extend(item["Key"] for item in page.get("Contents", []))
        return keys
