"""Client CRUD, deposits, and investments routes (WM-scoped)."""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth.dependencies import require_wm
from auth.jwt_handler import hash_password
from web import state

router = APIRouter()


class ClientCreate(BaseModel):
    name: str
    email: str
    password: str
    phone: str = ""
    pan: str = ""
    risk_profile: str = "moderate"
    joined_date: str = ""
    notes: str = ""


class ClientUpdate(BaseModel):
    name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    pan: Optional[str] = None
    risk_profile: Optional[str] = None
    joined_date: Optional[str] = None
    notes: Optional[str] = None


class DepositCreate(BaseModel):
    client_id: int
    amount: float
    note: str = ""
    deposited_at: str = ""


class InvestmentCreate(BaseModel):
    client_id: int
    asset_type: str          # stock | crypto | gold | etf | mutual_fund | forex
    asset_name: str
    symbol: str
    quantity: float
    buy_price: float
    buy_date: str = ""
    notes: str = ""


class CloseInvestment(BaseModel):
    sell_price: float
    sell_date: str = ""


# ── Clients ───────────────────────────────────────────────────────────────

@router.get("/api/clients")
async def list_clients(wm=Depends(require_wm)):
    wm_id = int(wm["sub"])
    return await state.db.get_clients_with_totals(wm_id)


@router.post("/api/clients", status_code=201)
async def create_client(body: ClientCreate, wm=Depends(require_wm)):
    wm_id = int(wm["sub"])
    existing = await state.db.get_client_by_email(body.email)
    if existing:
        raise HTTPException(400, "Email already exists")
    client_id = await state.db.create_client(wm_id, {
        **body.dict(),
        "password_hash": hash_password(body.password),
        "joined_date": body.joined_date or datetime.utcnow().date().isoformat(),
    })
    return {"id": client_id, "message": "Client created"}


@router.put("/api/clients/{client_id}")
async def update_client(client_id: int, body: ClientUpdate, wm=Depends(require_wm)):
    wm_id = int(wm["sub"])
    await state.verify_client_ownership(client_id, wm)
    updated = await state.db.update_client(client_id, wm_id, body.dict(exclude_none=True))
    if not updated:
        raise HTTPException(404, "Client not found")
    return {"message": "Updated"}


@router.delete("/api/clients/{client_id}")
async def delete_client(client_id: int, wm=Depends(require_wm)):
    wm_id = int(wm["sub"])
    await state.verify_client_ownership(client_id, wm)
    await state.db.delete_client(client_id, wm_id)
    return {"message": "Deleted"}


# ── Deposits ──────────────────────────────────────────────────────────────

@router.get("/api/clients/{client_id}/deposits")
async def get_deposits(client_id: int, wm=Depends(require_wm)):
    await state.verify_client_ownership(client_id, wm)
    return await state.db.get_deposits(client_id)


@router.post("/api/deposits", status_code=201)
async def add_deposit(body: DepositCreate, wm=Depends(require_wm)):
    await state.verify_client_ownership(body.client_id, wm)
    dep_id = await state.db.create_deposit(
        client_id=body.client_id,
        amount=body.amount,
        note=body.note,
        deposited_at=body.deposited_at or datetime.utcnow().date().isoformat(),
    )
    return {"id": dep_id, "message": "Deposit recorded"}


@router.delete("/api/deposits/{deposit_id}")
async def delete_deposit(deposit_id: int, client_id: int, wm=Depends(require_wm)):
    await state.verify_client_ownership(client_id, wm)
    await state.db.delete_deposit(deposit_id, client_id)
    return {"message": "Deleted"}


# ── Investments ───────────────────────────────────────────────────────────

@router.get("/api/clients/{client_id}/investments")
async def get_investments(client_id: int, wm=Depends(require_wm)):
    await state.verify_client_ownership(client_id, wm)
    return await state.db.get_investments(client_id)


@router.post("/api/investments", status_code=201)
async def add_investment(body: InvestmentCreate, wm=Depends(require_wm)):
    await state.verify_client_ownership(body.client_id, wm)
    inv_id = await state.db.create_investment(body.client_id, {
        **body.dict(),
        "buy_date": body.buy_date or datetime.utcnow().date().isoformat(),
    })
    return {"id": inv_id, "message": "Investment recorded"}


@router.post("/api/investments/{inv_id}/close")
async def close_investment(inv_id: int, body: CloseInvestment, client_id: int, wm=Depends(require_wm)):
    await state.verify_client_ownership(client_id, wm)
    await state.db.close_investment(
        inv_id, client_id,
        sell_price=body.sell_price,
        sell_date=body.sell_date or datetime.utcnow().date().isoformat(),
    )
    return {"message": "Investment closed"}


@router.delete("/api/investments/{inv_id}")
async def delete_investment(inv_id: int, client_id: int, wm=Depends(require_wm)):
    await state.verify_client_ownership(client_id, wm)
    await state.db.delete_investment(inv_id, client_id)
    return {"message": "Deleted"}
