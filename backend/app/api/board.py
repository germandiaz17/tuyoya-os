"""Board API for the panel (the owner). Agents use the same board through app.agent_mcp."""

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.services import board
from app.services.board import OWNER, BoardError

router = APIRouter(prefix="/api/board", tags=["board"])


class TaskIn(BaseModel):
    title: str
    description: str = ""
    department: str = ""
    assignee: str = ""
    gate: int = 0
    product: str = ""
    due_date: datetime | None = None


class TaskPatch(BaseModel):
    status: str | None = None
    comment: str = ""
    title: str | None = None
    description: str | None = None
    department: str | None = None
    assignee: str | None = None
    gate: int | None = None
    deliverable: str | None = None
    due_date: datetime | None = None


class ProductIn(BaseModel):
    name: str
    stage: str | None = None
    dropi_product_id: int | None = None
    shopify_handle: str | None = None
    vault_path: str | None = None
    notes: str | None = None


def _fail(exc: Exception) -> HTTPException:
    return HTTPException(status_code=422, detail=str(exc))


@router.get("/tasks")
async def tasks(
    status: str | None = None,
    assignee: str | None = None,
    product: str | None = None,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    try:
        items = await board.list_tasks(session, status, assignee, product)
    except ValueError as exc:
        raise _fail(exc) from exc
    return {
        "counts": await board.board_counts(session),
        "items": [board.task_dict(t) for t in items],
    }


@router.post("/tasks")
async def create(body: TaskIn, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    try:
        task = await board.create_task(session, OWNER, **body.model_dump())
    except BoardError as exc:
        raise _fail(exc) from exc
    await session.commit()
    task = await board.get_task(session, task.id)
    return board.task_dict(task, with_comments=True)


@router.get("/tasks/{task_id}")
async def detail(task_id: int, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    try:
        task = await board.get_task(session, task_id)
    except BoardError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return board.task_dict(task, with_comments=True)


@router.patch("/tasks/{task_id}")
async def patch(
    task_id: int, body: TaskPatch, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    try:
        task = await board.get_task(session, task_id)
        data = body.model_dump(exclude_unset=True)
        await board.update_task(
            session, task, OWNER, data.pop("status", None), data.pop("comment", ""), **data
        )
    except BoardError as exc:
        raise _fail(exc) from exc
    except ValueError as exc:
        raise _fail(exc) from exc
    await session.commit()
    task = await board.get_task(session, task_id)
    return board.task_dict(task, with_comments=True)


@router.get("/products")
async def products(session: AsyncSession = Depends(get_session)) -> list[dict[str, Any]]:
    return [board.product_dict(p) for p in await board.list_products(session)]


@router.put("/products")
async def save_product(
    body: ProductIn, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    data = body.model_dump()
    try:
        product = await board.set_product(session, data.pop("name"), **data)
    except BoardError as exc:
        raise _fail(exc) from exc
    await session.commit()
    return board.product_dict(product)
