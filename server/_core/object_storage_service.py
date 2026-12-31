"""Shared object storage for model artifacts."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Optional

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from dotenv import load_dotenv

logger = logging.getLogger(__name__)


class ObjectStorageService:
    """Thin wrapper around an S3-compatible bucket for model artifacts."""

    def __init__(self) -> None:
        self._loaded_env = False
        self._client = None
        self._bucket_name: Optional[str] = None
        self._key_prefix = "models"

    def _load_env(self) -> None:
        if self._loaded_env:
            return

        project_root = Path(__file__).resolve().parents[2]
        for env_file in (".dbenv", ".env"):
            env_path = project_root / env_file
            if env_path.exists():
                load_dotenv(dotenv_path=env_path)
                break

        self._loaded_env = True

    def is_configured(self) -> bool:
        self._load_env()
        return bool(os.getenv("MODEL_ARTIFACT_BUCKET"))

    def _normalize_prefix(self, value: str) -> str:
        prefix = value.strip().strip("/")
        return prefix or "models"

    def _build_client(self):
        self._load_env()
        if self._client is not None:
            return self._client

        bucket_name = os.getenv("MODEL_ARTIFACT_BUCKET", "").strip()
        if not bucket_name:
            raise RuntimeError("MODEL_ARTIFACT_BUCKET is not configured")

        region = os.getenv("MODEL_ARTIFACT_REGION", "us-east-1").strip()
        endpoint_url = (os.getenv("MODEL_ARTIFACT_ENDPOINT_URL") or "").strip() or None
        access_key_id = (os.getenv("MODEL_ARTIFACT_ACCESS_KEY_ID") or "").strip() or None
        secret_access_key = (os.getenv("MODEL_ARTIFACT_SECRET_ACCESS_KEY") or "").strip() or None
        self._key_prefix = self._normalize_prefix(os.getenv("MODEL_ARTIFACT_KEY_PREFIX", "models"))

        session = boto3.session.Session()
        self._client = session.client(
            "s3",
            region_name=region,
            endpoint_url=endpoint_url,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            config=Config(signature_version="s3v4"),
        )
        self._bucket_name = bucket_name
        return self._client

    def build_artifact_key(self, filename: str) -> str:
        safe_filename = Path(filename).name
        return f"{self._key_prefix}/{safe_filename}"

    def upload_bytes(self, data: bytes, object_key: str, content_type: str = "application/octet-stream") -> str:
        client = self._build_client()
        try:
            client.put_object(
                Bucket=self._bucket_name,
                Key=object_key,
                Body=data,
                ContentType=content_type,
            )
        except (BotoCoreError, ClientError) as exc:
            raise RuntimeError(f"Failed to upload artifact to object storage: {exc}") from exc
        return object_key

    def download_to_path(self, object_key: str, destination: Path) -> Path:
        client = self._build_client()
        destination.parent.mkdir(parents=True, exist_ok=True)
        temp_path = destination.with_suffix(f"{destination.suffix}.tmp")

        try:
            client.download_file(self._bucket_name, object_key, str(temp_path))
        except (BotoCoreError, ClientError) as exc:
            if temp_path.exists():
                temp_path.unlink(missing_ok=True)
            raise RuntimeError(f"Failed to download artifact from object storage: {exc}") from exc

        temp_path.replace(destination)
        return destination

    def delete_object(self, object_key: str) -> None:
        client = self._build_client()
        try:
            client.delete_object(Bucket=self._bucket_name, Key=object_key)
        except (BotoCoreError, ClientError) as exc:
            raise RuntimeError(f"Failed to delete artifact from object storage: {exc}") from exc


object_storage_service = ObjectStorageService()
