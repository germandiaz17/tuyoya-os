"""Shared work board (TuyoYa AI): tasks, comments and products.

One set of functions used by the panel API (Germán) and by the agents' MCP server, so both
see and change exactly the same thing. Every change by an agent leaves a comment, so the
board doubles as the agents' activity log.
"""

from datetime import datetime
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import Product, Task, TaskComment, TaskStatus

OWNER = "german"
GATE_NAMES = {0: "", 1: "Puerta 1: producto", 2: "Puerta 2: creativos", 3: "Puerta 3: presupuesto"}
EDITABLE = ("title", "description", "department", "assignee", "gate", "deliverable", "due_date")


class BoardError(ToolError, ValueError):
    """Invalid board operation (bad id, bad status, a gate the agent cannot pass).

    A ToolError, so the agents see the message instead of a generic tool failure.
    """


def parse_status(value: str) -> TaskStatus:
    try:
        return TaskStatus(value)
    except ValueError as exc:
        options = ", ".join(s.value for s in TaskStatus)
        raise BoardError(f"estado inválido '{value}': usa {options}") from exc


def task_dict(task: Task, with_comments: bool = False) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": task.id,
        "title": task.title,
        "description": task.description,
        "department": task.department,
        "assignee": task.assignee,
        "status": task.status.value,
        "gate": task.gate,
        "gate_name": GATE_NAMES.get(task.gate, ""),
        "product": task.product.name if task.product else None,
        "product_id": task.product_id,
        "deliverable": task.deliverable,
        "due_date": task.due_date.isoformat() if task.due_date else None,
        "created_by": task.created_by,
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "updated_at": task.updated_at.isoformat() if task.updated_at else None,
    }
    if with_comments:
        data["comments"] = [
            {"author": c.author, "body": c.body, "created_at": c.created_at.isoformat()}
            for c in task.comments
        ]
    return data


def product_dict(product: Product) -> dict[str, Any]:
    return {
        "id": product.id,
        "name": product.name,
        "stage": product.stage,
        "dropi_product_id": product.dropi_product_id,
        "shopify_handle": product.shopify_handle,
        "vault_path": product.vault_path,
        "notes": product.notes,
    }


async def get_task(session: AsyncSession, task_id: int) -> Task:
    query = select(Task).where(Task.id == task_id).options(selectinload(Task.comments))
    task = (await session.execute(query)).scalar_one_or_none()
    if task is None:
        raise BoardError(f"no existe la tarea {task_id}")
    return task


async def product_by_name(session: AsyncSession, name: str, create: bool = True) -> Product | None:
    name = name.strip()
    if not name:
        return None
    query = select(Product).where(func.lower(Product.name) == name.lower())
    product = (await session.execute(query)).scalar_one_or_none()
    if product is None and create:
        product = Product(name=name)
        session.add(product)
        await session.flush()
    return product


async def list_tasks(
    session: AsyncSession,
    status: str | None = None,
    assignee: str | None = None,
    product: str | None = None,
    limit: int = 100,
) -> list[Task]:
    query = select(Task).order_by(Task.updated_at.desc()).limit(max(1, min(limit, 200)))
    if status:
        query = query.where(Task.status == parse_status(status))
    if assignee:
        query = query.where(func.lower(Task.assignee) == assignee.lower())
    if product:
        found = await product_by_name(session, product, create=False)
        if found is None:
            return []
        query = query.where(Task.product_id == found.id)
    return list((await session.execute(query)).scalars())


async def create_task(
    session: AsyncSession,
    author: str,
    title: str,
    description: str = "",
    department: str = "",
    assignee: str = "",
    gate: int = 0,
    product: str = "",
    due_date: datetime | None = None,
) -> Task:
    if not title.strip():
        raise BoardError("la tarea necesita un título")
    if gate not in GATE_NAMES:
        raise BoardError("puerta inválida: 0, 1, 2 o 3")
    found = await product_by_name(session, product) if product else None
    task = Task(
        title=title.strip()[:200],
        description=description,
        department=department,
        assignee=assignee,
        gate=gate,
        product_id=found.id if found else None,
        due_date=due_date,
        created_by=author,
        comments=[],
    )
    session.add(task)
    await session.flush()
    await session.refresh(task, ["product"])
    return task


async def add_comment(session: AsyncSession, task: Task, author: str, body: str) -> None:
    if body.strip():
        task.comments.append(TaskComment(author=author, body=body.strip()))


async def update_task(
    session: AsyncSession,
    task: Task,
    author: str,
    status: str | None = None,
    comment: str = "",
    **fields: Any,
) -> Task:
    """Change a task. Only the owner may close a task that sits behind a gate."""
    for key, value in fields.items():
        if key not in EDITABLE or value is None:
            continue
        if key == "gate" and value not in GATE_NAMES:
            raise BoardError("puerta inválida: 0, 1, 2 o 3")
        setattr(task, key, value)
    if status:
        new = parse_status(status)
        if new == TaskStatus.DONE and task.gate and author != OWNER:
            raise BoardError(
                f"esta tarea pasa por {GATE_NAMES[task.gate]}: déjala en 'review' "
                "para que Germán la apruebe"
            )
        if new != task.status:
            await add_comment(
                session, task, author, f"estado: {task.status.value} → {new.value}"
            )
            task.status = new
    await add_comment(session, task, author, comment)
    return task


async def set_product(session: AsyncSession, name: str, **fields: Any) -> Product:
    product = await product_by_name(session, name)
    if product is None:
        raise BoardError("el producto necesita un nombre")
    for key in ("stage", "dropi_product_id", "shopify_handle", "vault_path", "notes"):
        if fields.get(key) is not None:
            setattr(product, key, fields[key])
    return product


async def list_products(session: AsyncSession) -> list[Product]:
    return list((await session.execute(select(Product).order_by(Product.name))).scalars())


async def board_counts(session: AsyncSession) -> dict[str, int]:
    rows = await session.execute(select(Task.status, func.count()).group_by(Task.status))
    return {status.value: count for status, count in rows.all()}
