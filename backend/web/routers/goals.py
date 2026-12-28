"""Financial goals routes for both wealth managers and client portal."""
from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from auth.dependencies import require_client, require_wm
from web import state

router = APIRouter()


class GoalCreate(BaseModel):
    title: str
    target: float
    current: float = 0.0
    target_date: str = ""
    note: str = ""


@router.get("/api/clients/{client_id}/goals")
async def get_client_goals(client_id: int, wm=Depends(require_wm)):
    """List all financial goals for a client."""
    await state.verify_client_ownership(client_id, wm)
    return await state.db.get_goals(client_id)


@router.post("/api/clients/{client_id}/goals", status_code=201)
async def create_client_goal(client_id: int, body: GoalCreate, wm=Depends(require_wm)):
    """Create a financial goal for a client."""
    await state.verify_client_ownership(client_id, wm)
    goal_id = await state.db.create_goal(client_id, body.dict())
    return {"id": goal_id, "message": "Goal created"}


@router.delete("/api/clients/{client_id}/goals/{goal_id}")
async def delete_client_goal(client_id: int, goal_id: int, wm=Depends(require_wm)):
    """Delete a financial goal."""
    await state.verify_client_ownership(client_id, wm)
    await state.db.delete_goal(goal_id, client_id)
    return {"message": "Goal deleted"}


@router.patch("/api/clients/{client_id}/goals/{goal_id}")
async def update_goal_progress(client_id: int, goal_id: int, current: float, wm=Depends(require_wm)):
    """Update the current saved amount for a goal."""
    await state.verify_client_ownership(client_id, wm)
    await state.db.update_goal_current(goal_id, client_id, current)
    return {"message": "Goal updated"}


@router.get("/api/client/me/goals")
async def my_goals(cl=Depends(require_client)):
    """Client portal: get own goals."""
    client_id = int(cl["sub"])
    return await state.db.get_goals(client_id)


@router.post("/api/client/me/goals", status_code=201)
async def add_my_goal(body: GoalCreate, cl=Depends(require_client)):
    """Client portal: add a goal."""
    client_id = int(cl["sub"])
    goal_id = await state.db.create_goal(client_id, body.dict())
    return {"id": goal_id, "message": "Goal created"}


@router.delete("/api/client/me/goals/{goal_id}")
async def delete_my_goal(goal_id: int, cl=Depends(require_client)):
    """Client portal: delete a goal."""
    client_id = int(cl["sub"])
    await state.db.delete_goal(goal_id, client_id)
    return {"message": "Goal deleted"}
