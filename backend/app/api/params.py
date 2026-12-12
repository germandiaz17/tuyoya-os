"""Shared path/query parameter types for the panel API.

Why: Postgres integer columns are 32-bit and LIMIT cannot be negative, so an unbounded `int`
from the URL turns into a 500. Bounded types answer 422 instead.
"""

from typing import Annotated

from fastapi import Path, Query

INT32_MAX = 2_147_483_647

# A database row id in the URL (orders.id, tasks.id are 32-bit serials).
RowId = Annotated[int, Path(ge=1, le=INT32_MAX)]
# A list size: 1..200.
ListLimit = Annotated[int, Query(ge=1, le=200)]
