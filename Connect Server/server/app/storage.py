"""Blob storage for encrypted attachment chunks: local directory, the SQL database itself, or S3-compatible object storage.

The server only ever sees ciphertext chunks; keys stay inside E2EE messages."""
import os
import shutil

from .config import settings


class LocalStore:
    def __init__(self, root: str):
        self.root = os.path.abspath(root)
        os.makedirs(self.root, exist_ok=True)

    def _path(self, upload_id: str, idx: int) -> str:
        return os.path.join(self.root, upload_id[:2], upload_id, f"{idx:06d}")

    def put(self, upload_id: str, idx: int, data: bytes, db=None) -> None:
        p = self._path(upload_id, idx)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".part"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, p)

    def get(self, upload_id: str, idx: int, db=None) -> bytes | None:
        try:
            with open(self._path(upload_id, idx), "rb") as f:
                return f.read()
        except FileNotFoundError:
            return None

    def delete_upload(self, upload_id: str, db=None) -> None:
        shutil.rmtree(os.path.join(self.root, upload_id[:2], upload_id), ignore_errors=True)


class S3Store:
    def __init__(self):
        import boto3
        self.bucket = settings.s3_bucket
        self.s3 = boto3.client("s3", endpoint_url=settings.s3_endpoint, region_name=settings.s3_region,
                               aws_access_key_id=settings.s3_access_key, aws_secret_access_key=settings.s3_secret_key)

    def put(self, upload_id, idx, data, db=None):
        self.s3.put_object(Bucket=self.bucket, Key=f"u/{upload_id}/{idx:06d}", Body=data)

    def get(self, upload_id, idx, db=None):
        try:
            return self.s3.get_object(Bucket=self.bucket, Key=f"u/{upload_id}/{idx:06d}")["Body"].read()
        except self.s3.exceptions.NoSuchKey:
            return None

    def delete_upload(self, upload_id, db=None):
        resp = self.s3.list_objects_v2(Bucket=self.bucket, Prefix=f"u/{upload_id}/")
        keys = [{"Key": o["Key"]} for o in resp.get("Contents", [])]
        if keys:
            self.s3.delete_objects(Bucket=self.bucket, Delete={"Objects": keys})


class DbStore:
    """Chunks in the main database (BLOB_BACKEND=db). Suits free hosting without a persistent disk (e.g. Render + Neon),
    but database storage is small there; use S3-compatible storage for real volumes.
    When the caller passes its session, the work joins the caller's transaction (the caller commits)."""

    @staticmethod
    def _run(db, fn, write: bool):
        if db is not None:
            return fn(db)
        from . import db as dbmod
        with dbmod.SessionLocal() as own:
            result = fn(own)
            if write:
                own.commit()
            return result

    def put(self, upload_id, idx, data, db=None):
        from sqlalchemy import delete
        from .models import BlobData

        def work(s):
            s.execute(delete(BlobData).where(BlobData.upload_id == upload_id, BlobData.idx == idx))
            s.add(BlobData(upload_id=upload_id, idx=idx, data=data))
            s.flush()
        self._run(db, work, True)

    def get(self, upload_id, idx, db=None):
        from sqlalchemy import select
        from .models import BlobData
        return self._run(db, lambda s: s.execute(select(BlobData.data).where(BlobData.upload_id == upload_id,
                                                                           BlobData.idx == idx)).scalar_one_or_none(), False)

    def delete_upload(self, upload_id, db=None):
        from sqlalchemy import delete
        from .models import BlobData
        self._run(db, lambda s: s.execute(delete(BlobData).where(BlobData.upload_id == upload_id)), True)


_store = None


def store():
    global _store
    if _store is None:
        backend = settings.blob_backend
        _store = S3Store() if backend == "s3" else DbStore() if backend == "db" else LocalStore(settings.blob_dir)
    return _store


def reset_store(root: str | None = None, backend: str | None = None):
    global _store
    _store = DbStore() if backend == "db" else LocalStore(root) if root else None
