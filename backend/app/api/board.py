"""Board API for the panel (the owner). Agents use the same board through app.agent_mcp."""

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.params import RowId
from app.db import get_session
from app.services import board
from app.services.board import OWNER, BoardError

router = APIRouter(prefix="/api/board", tags=["board"])


class TaskIn(BaseModel):
    """New board task as the owner creates it from the panel."""
    title: str
    description: str = ""
    department: str = ""
    assignee: str = ""
    gate: int = 0
    product: str = ""
    due_date: datetime | None = None


class TaskPatch(BaseModel):
    """Partial update of a board task; only the fields sent are changed."""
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
    """Board product to create or update (keyed by name)."""
    name: str
    stage: str | None = None
    dropi_product_id: int | None = None
    shopify_handle: str | None = None
    vault_path: str | None = None
    notes: str | None = None


def _fail(exc: Exception) -> HTTPException:
    return HTTPException(status_code=422, detail=str(exc))


@router.get(
    "/tasks",
    summary="List board tasks",
    responses={
        401: {"description": "Missing, invalid or expired panel token"},
        422: {"description": "Unknown status or filter value"},
    },
)
async def tasks(
    status: str | None = None,
    assignee: str | None = None,
    product: str | None = None,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Tasks filtered by status, assignee or product, plus counts per status.

    Same board the agents use through the MCP endpoint (app.agent_mcp).
    """
    try:
        items = await board.list_tasks(session, status, assignee, product)
    except ValueError as exc:
        raise _fail(exc) from exc
    return {
        "counts": await board.board_counts(session),
        "items": [board.task_dict(t) for t in items],
    }


@router.post(
    "/tasks",
    summary="Create a board task",
    responses={
        401: {"description": "Missing, invalid or expired panel token"},
        422: {"description": "Invalid task data"},
    },
)
async def create(body: TaskIn, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    """Create a task signed by the owner and return it with its comments."""
    try:
        task = await board.create_task(session, OWNER, **body.model_dump())
    except BoardError as exc:
        raise _fail(exc) from exc
    await session.commit()
    task = await board.get_task(session, task.id)
    return board.task_dict(task, with_comments=True)


@router.get(
    "/tasks/{task_id}",
    summary="Get a board task",
    responses={
        401: {"description": "Missing, invalid or expired panel token"},
        404: {"description": "Task not found"},
    },
)
async def detail(task_id: RowId, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    """One task with its comments."""
    try:
        task = await board.get_task(session, task_id)
    except BoardError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return board.task_dict(task, with_comments=True)


@router.patch(
    "/tasks/{task_id}",
    summary="Update a board task",
    responses={
        401: {"description": "Missing, invalid or expired panel token"},
        422: {"description": "Invalid status or data"},
    },
)
async def patch(
    task_id: RowId, body: TaskPatch, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """Change the status or fields of a task as the owner, optionally adding a comment.

    Returns the task with its comments.
    """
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


@router.get(
    "/products",
    summary="List board products",
    responses={401: {"description": "Missing, invalid or expired panel token"}},
)
async def products(session: AsyncSession = Depends(get_session)) -> list[dict[str, Any]]:
    """Products tracked on the board."""
    return [board.product_dict(p) for p in await board.list_products(session)]


@router.put(
    "/products",
    summary="Create or update a product",
    responses={
        401: {"description": "Missing, invalid or expired panel token"},
        422: {"description": "Invalid product data"},
    },
)
async def save_product(
    body: ProductIn, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """Upsert a board product by name and return it."""
    data = body.model_dump()
    try:
        product = await board.set_product(session, data.pop("name"), **data)
    except BoardError as exc:
        raise _fail(exc) from exc
    await session.commit()
    return board.product_dict(product)
