"""Chunked, resumable upload of client-side encrypted attachments. The server never sees plaintext or keys."""
from datetime import timedelta

from fastapi import APIRouter, Depends, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from ..config import settings
from ..deps import Ctx, auth
from ..logic import member_row
from ..models import ChatAttachment, Upload, UploadChunk
from ..storage import store
from ..util import ApiError, iso, limiter, new_id, now

router = APIRouter(prefix="/api/v1", tags=["uploads"])
TAG = 16  # AES-GCM tag per chunk


class UploadInit(BaseModel):
    size: int = Field(gt=0)  # total encrypted size
    chunk_size: int = Field(ge=64 * 1024, le=8 * 1024 * 1024)  # plaintext chunk size
    chunk_count: int = Field(ge=1, le=70000)


def _dict(u: Upload, received: list[int] | None = None) -> dict:
    d = {"id": u.id, "size": u.size, "chunk_size": u.chunk_size, "chunk_count": u.chunk_count,
         "received_bytes": u.received_bytes, "complete": u.completed_at is not None, "expires_at": iso(u.expires_at)}
    if received is not None:
        d["received"] = received
    return d


@router.post("/uploads")
def init(body: UploadInit, ctx: Ctx = Depends(auth)):
    db = ctx.db
    limiter.hit(f"upload-init:{ctx.user.id}", 200, 3600)
    plain_max = body.chunk_size * body.chunk_count
    expect_enc = body.size - body.chunk_count * TAG
    if expect_enc > settings.max_attachment_plain or expect_enc <= 0 or expect_enc > plain_max \
            or expect_enc <= body.chunk_size * (body.chunk_count - 1):
        raise ApiError(413, "too_large", "Файл больше 4 ГБ или параметры загрузки некорректны")
    used = db.execute(select(func.coalesce(func.sum(Upload.size), 0)).where(Upload.owner_id == ctx.user.id)).scalar_one()
    if used + body.size > settings.user_storage_quota:
        raise ApiError(507, "quota_exceeded", "Превышена квота хранилища. Удалите старые вложения")
    day = db.execute(select(func.coalesce(func.sum(Upload.size), 0)).where(
        Upload.owner_id == ctx.user.id, Upload.created_at > now() - timedelta(days=1))).scalar_one()
    if day + body.size > settings.user_daily_upload:
        raise ApiError(429, "traffic_limit", "Превышен суточный лимит загрузки")
    t = now()
    up = Upload(id=new_id(), owner_id=ctx.user.id, size=body.size, chunk_size=body.chunk_size, chunk_count=body.chunk_count,
                received_bytes=0, created_at=t, expires_at=t + timedelta(hours=settings.upload_ttl_hours))
    db.add(up)
    db.commit()
    return {"upload": _dict(up, [])}


def _own(ctx: Ctx, upload_id: str) -> Upload:
    up = ctx.db.get(Upload, upload_id)
    if not up or up.owner_id != ctx.user.id:
        raise ApiError(404, "not_found", "Загрузка не найдена")
    return up


@router.get("/uploads/{upload_id}")
def status(upload_id: str, ctx: Ctx = Depends(auth)):
    up = _own(ctx, upload_id)
    got = list(ctx.db.execute(select(UploadChunk.idx).where(UploadChunk.upload_id == up.id).order_by(UploadChunk.idx)).scalars())
    return {"upload": _dict(up, got)}


def _chunk_target(ctx: Ctx, upload_id: str, idx: int) -> tuple[str, int, int, int]:
    up = _own(ctx, upload_id)
    if up.completed_at:
        raise ApiError(409, "completed", "Загрузка уже завершена")
    if idx < 0 or idx >= up.chunk_count:
        raise ApiError(400, "bad_chunk", "Неверный номер части")
    meta = (up.id, up.chunk_size, up.size, up.chunk_count)
    ctx.db.commit()  # do not hold a database transaction (on SQLite: the write lock) while the body streams in
    return meta


def _store_chunk(ctx: Ctx, up_id: str, idx: int, data: bytes) -> dict:
    db = ctx.db
    try:
        store().put(up_id, idx, data, db)
        if not db.get(UploadChunk, (up_id, idx)):
            db.add(UploadChunk(upload_id=up_id, idx=idx, size=len(data)))
            db.flush()
            db.execute(update(Upload).where(Upload.id == up_id).values(received_bytes=Upload.received_bytes + len(data)))
        db.commit()
    except IntegrityError:  # the same chunk was retried concurrently: the other request stored it
        db.rollback()
    received = db.execute(select(Upload.received_bytes).where(Upload.id == up_id)).scalar_one()
    db.commit()
    return {"ok": True, "received_bytes": received}


@router.put("/uploads/{upload_id}/chunks/{idx}")
async def put_chunk(upload_id: str, idx: int, request: Request, ctx: Ctx = Depends(auth)):
    # database work runs in the thread pool: a blocking call here would stall the event loop for every client
    up_id, chunk_size, size, chunk_count = await run_in_threadpool(_chunk_target, ctx, upload_id, idx)
    data = bytearray()
    async for part in request.stream():
        data += part
        if len(data) > chunk_size + TAG:
            raise ApiError(413, "chunk_too_large", "Часть больше допустимого размера")
    last = idx == chunk_count - 1
    expected = (size - (chunk_count - 1) * (chunk_size + TAG)) if last else chunk_size + TAG
    if len(data) != expected:
        raise ApiError(400, "bad_chunk_size", "Неверный размер части")
    return await run_in_threadpool(_store_chunk, ctx, up_id, idx, bytes(data))


@router.post("/uploads/{upload_id}/complete")
def complete(upload_id: str, ctx: Ctx = Depends(auth)):
    up = _own(ctx, upload_id)
    n = ctx.db.execute(select(func.count()).select_from(UploadChunk).where(UploadChunk.upload_id == up.id)).scalar_one()
    if n != up.chunk_count or up.received_bytes != up.size:
        raise ApiError(409, "incomplete", "Загружены не все части", received=n)
    if not up.completed_at:
        up.completed_at = now()
        up.expires_at = now() + timedelta(hours=settings.upload_ttl_hours)  # cleared once referenced by a message
    ctx.db.commit()
    return {"upload": _dict(up)}


@router.delete("/uploads/{upload_id}")
def cancel(upload_id: str, ctx: Ctx = Depends(auth)):
    up = _own(ctx, upload_id)
    if ctx.db.execute(select(ChatAttachment).where(ChatAttachment.attachment_id == up.id)).first():
        raise ApiError(409, "in_use", "Вложение уже отправлено")
    store().delete_upload(upload_id, ctx.db)
    ctx.db.delete(up)
    ctx.db.commit()
    return {"ok": True}


@router.get("/attachments/{aid}/chunks/{idx}")
def get_chunk(aid: str, idx: int, ctx: Ctx = Depends(auth)):
    up = ctx.db.get(Upload, aid)
    if not up or not up.completed_at:
        raise ApiError(404, "not_found", "Вложение не найдено")
    if up.owner_id != ctx.user.id:
        chats = ctx.db.execute(select(ChatAttachment.chat_id).where(ChatAttachment.attachment_id == aid)).scalars().all()
        if not any(member_row(ctx.db, c, ctx.user.id) for c in chats):
            raise ApiError(404, "not_found", "Вложение не найдено")
    if idx < 0 or idx >= up.chunk_count:
        raise ApiError(400, "bad_chunk", "Неверный номер части")
    data = store().get(aid, idx, ctx.db)
    if data is None:
        raise ApiError(404, "not_found", "Часть не найдена")
    return Response(data, media_type="application/octet-stream", headers={"Cache-Control": "no-store"})
