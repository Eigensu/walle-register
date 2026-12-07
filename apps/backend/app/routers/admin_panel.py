"""API for the standalone admin panel (apps/admin).

Event-agnostic on purpose: players are returned with whatever fields they were stored with, so a
new event's form can add or rename fields without changes here. Every route except /login needs
an `Authorization: Bearer <token>` header from /login.
"""

import asyncio
import csv
import io
import json
import logging
import re
import zipfile
from datetime import datetime, timezone
from typing import Any

from beanie.odm.fields import PydanticObjectId
from fastapi import APIRouter, HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from pymongo.errors import DuplicateKeyError

from app.models.admin import Admin
from app.models.config import AppConfig
from app.models.payment import Payment, PaymentStatus
from app.models.player import Player
from app.services.admin_auth import (
    AdminIdentity,
    CurrentAdmin,
    authenticate,
    finish_login_attempt,
    hash_password,
    issue_token,
    start_login_attempt,
)
from app.services.invoice import format_invoice_date, invoice_pdf

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/admin-panel", tags=["admin-panel"])

# Fields never sent to the panel's player list (heavy or sensitive); the detail view shows them.
_LIST_FIELDS = {
    "first_name": 1,
    "last_name": 1,
    "email": 1,
    "phone": 1,
    "registration_status": 1,
    "created_at": 1,
}


# ---------- helpers ----------


async def _config() -> AppConfig:
    cfg = await AppConfig.find_one({})
    if cfg is None:
        cfg = AppConfig()
        await cfg.insert()
    return cfg


def _jsonable(value: Any) -> Any:
    if isinstance(value, datetime):
        # Mongo hands back naive datetimes that are UTC; mark them so browsers don't read them as local time.
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()
    if isinstance(value, PydanticObjectId) or type(value).__name__ == "ObjectId":
        return str(value)
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    return value


# Which payment represents a player when they have several attempts: a captured one wins, then one
# that needs a manual check (money may have been taken), then the most recent attempt.
_PAYMENT_RANK = {PaymentStatus.CAPTURED.value: 2, PaymentStatus.NEEDS_REVIEW.value: 1}


def _payment_summary(payments: list[dict]) -> dict | None:
    """The captured payment if any, else one needing review, else the most recent attempt."""
    if not payments:
        return None
    newest_first = sorted(payments, key=lambda d: d.get("created_at") or datetime.min, reverse=True)
    # max() keeps the first of equal ranks, which is the newest.
    chosen = max(newest_first, key=lambda d: _PAYMENT_RANK.get(d.get("status"), 0))
    return {
        "status": chosen.get("status"),
        "gateway": chosen.get("gateway", "razorpay"),
        "amount": chosen.get("amount"),
        "currency": chosen.get("currency"),
        "created_at": _jsonable(chosen.get("created_at")),
    }


async def _payments_by_player(player_ids: list) -> dict:
    if not player_ids:
        return {}
    docs = await Payment.get_motor_collection().find({"player_id": {"$in": player_ids}}).to_list(None)
    grouped: dict = {}
    for doc in docs:
        grouped.setdefault(doc.get("player_id"), []).append(doc)
    return {pid: _payment_summary(items) for pid, items in grouped.items()}


# Players type these values into a public form, and the CSV gets opened in Excel or Sheets, where a
# cell starting with one of these characters can run as a formula (e.g. =HYPERLINK(...)).
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
# Phone numbers like "+91 98765-43210" start with "+" but can't hold a formula, so leave them alone.
_PLAIN_NUMBER = re.compile(r"[+\-]?[\d\s().\-]+")


def _csv_cell(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, str) and value.startswith(_FORMULA_PREFIXES) and not _PLAIN_NUMBER.fullmatch(value):
        return "'" + value
    return value


def _player_query(search: str | None, registration_status: str | None) -> dict:
    query: dict = {}
    if registration_status:
        query["registration_status"] = registration_status
    if search and search.strip():
        pattern = {"$regex": re.escape(search.strip()), "$options": "i"}
        query["$or"] = [
            {"first_name": pattern},
            {"last_name": pattern},
            {"email": pattern},
            {"phone": pattern},
            {"firm_name": pattern},
        ]
    return query


async def _stats() -> dict:
    players = Player.get_motor_collection()
    by_status = await players.aggregate(
        [{"$group": {"_id": "$registration_status", "count": {"$sum": 1}}}]
    ).to_list(None)
    counts = {row["_id"] or "UNKNOWN": row["count"] for row in by_status}
    return {"total": sum(counts.values()), "by_status": counts}


# ---------- auth ----------


class LoginRequest(BaseModel):
    username: str
    password: str


@router.post("/login")
async def login(payload: LoginRequest, request: Request):
    settings = request.app.state.settings  # type: ignore[attr-defined]
    # Behind a proxy, run uvicorn with FORWARDED_ALLOW_IPS set so this is the real client IP.
    client_ip = request.client.host if request.client else "unknown"
    attempt = start_login_attempt(client_ip, payload.username)
    identity = await authenticate(payload.username, payload.password, settings)
    if identity is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Wrong username or password")
    finish_login_attempt(client_ip, payload.username, attempt)
    return {
        "token": issue_token(identity, settings),
        "username": identity.username,
        "is_owner": identity.is_owner,
    }


@router.get("/me")
async def me(admin: AdminIdentity = CurrentAdmin):
    return {"username": admin.username, "is_owner": admin.is_owner}


# ---------- overview & registration controls ----------


class ConfigUpdate(BaseModel):
    registration_open: bool | None = None
    registration_cap: int | None = Field(default=None, ge=0, le=1_000_000)


async def _config_response() -> dict:
    cfg = await _config()
    stats = await _stats()
    return {
        "registration_open": cfg.registration_open,
        "registration_cap": cfg.registration_cap,
        # The cap counts every saved registration, paid or not (same rule as POST /api/register).
        "current_registrations": stats["total"],
        "registration_cap_reached": stats["total"] >= cfg.registration_cap,
        "by_status": stats["by_status"],
    }


@router.get("/overview")
async def overview(admin: AdminIdentity = CurrentAdmin):
    return await _config_response()


@router.patch("/config")
async def update_config(payload: ConfigUpdate, admin: AdminIdentity = CurrentAdmin):
    cfg = await _config()
    if payload.registration_open is not None:
        cfg.registration_open = payload.registration_open
    if payload.registration_cap is not None:
        cfg.registration_cap = payload.registration_cap
    await cfg.save()
    return await _config_response()


# ---------- players ----------


@router.get("/players")
async def list_players(
    page: int = 1,
    limit: int = 50,
    search: str | None = None,
    registration_status: str | None = None,
    admin: AdminIdentity = CurrentAdmin,
):
    page = max(page, 1)
    limit = min(max(limit, 1), 200)
    query = _player_query(search, registration_status)
    collection = Player.get_motor_collection()

    total = await collection.count_documents(query)
    docs = (
        await collection.find(query, _LIST_FIELDS)
        .sort("created_at", -1)
        .skip((page - 1) * limit)
        .limit(limit)
        .to_list(None)
    )
    payments = await _payments_by_player([d["_id"] for d in docs])

    players = []
    for doc in docs:
        item = _jsonable(doc)
        item["id"] = item.pop("_id")
        item["payment"] = payments.get(doc["_id"])
        players.append(item)
    return {"players": players, "total": total, "page": page, "limit": limit}


@router.get("/players/export.csv")
async def export_players(
    search: str | None = None,
    registration_status: str | None = None,
    admin: AdminIdentity = CurrentAdmin,
):
    docs = (
        await Player.get_motor_collection()
        .find(_player_query(search, registration_status))
        .sort("created_at", -1)
        .to_list(None)
    )
    payments = await _payments_by_player([d["_id"] for d in docs])

    rows = []
    columns: list[str] = []
    for doc in docs:
        row = _jsonable(doc)
        row["id"] = row.pop("_id")
        row.pop("revision_id", None)
        payment = payments.get(doc["_id"]) or {}
        row["payment_status"] = payment.get("status", "")
        row["payment_gateway"] = payment.get("gateway", "")
        for key in row:
            if key not in columns:
                columns.append(key)
        rows.append(row)
    # Put id first; keep every other field in the order it first appears.
    columns = ["id"] + [c for c in columns if c != "id"]

    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: _csv_cell(row.get(k)) for k in columns})
    filename = f"players-{datetime.now().strftime('%Y-%m-%d')}.csv"
    return StreamingResponse(
        iter([out.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------- invoices ----------

_ZIP_CHUNK = 64 * 1024

_INVOICE_INDEX_COLUMNS = [
    "invoice_number", "invoice_date", "name", "email", "customer_gstin",
    "amount_inr", "gateway", "payment_reference", "file",
]


def _payment_reference(payment: dict) -> str | None:
    """The gateway's payment id, the same one the confirmation email showed as the reference."""
    if payment.get("gateway") == "cashfree":
        return payment.get("cashfree_payment_id")
    return payment.get("razorpay_payment_id")


_ARCHIVE_README = """These invoices were rebuilt from the records stored today, not copied from the emails.

The invoice number, date, amount and payment reference are exactly as issued. The buyer's name,
email and GSTIN come from the player's record now, and the organiser name, address, GSTIN, GST rate
and SAC code from the server's settings now. If any of those changed after an invoice was emailed,
the PDF here can differ from the copy the player received. invoices.csv lists what each PDF used.
"""


def build_invoice_archive(payments: list[dict], players: dict) -> bytes:
    """Zip every issued invoice as `<invoice number>.pdf`, plus an `invoices.csv` index.

    Each PDF is rebuilt from the stored invoice number, date, amount and payment reference with
    the same code the confirmation email uses. Nothing is written to the database. An invoice that
    can't be rebuilt (its player was deleted, the record is malformed, or the PDF fails) is left out
    and listed in `NOT-INCLUDED.txt` instead of failing the download.
    """
    index: list[list[Any]] = []
    skipped: list[str] = []
    used: set[str] = set()
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for payment in payments:
            number = str(payment["invoice_number"])
            filename = re.sub(r"[^A-Za-z0-9._-]", "_", number) + ".pdf"
            player = players.get(payment.get("player_id"))
            if player is None:
                skipped.append(f"{number}: the player record no longer exists")
                continue
            if filename in used:
                skipped.append(f"{number}: another invoice would be saved under the same file name ({filename})")
                continue
            name = f"{player.get('first_name', '')} {player.get('last_name', '')}"
            try:
                amount = payment["amount"] // 100  # stored in paise
                date = format_invoice_date(payment["paid_at"]) if payment.get("paid_at") else None
                reference = _payment_reference(payment)
                pdf = invoice_pdf(
                    invoice_number=number,
                    invoice_date=date,
                    name=name,
                    email=player.get("email"),
                    player_id=str(player["_id"]),
                    amount=amount,
                    payment_id=reference,
                    buyer_gstin=player.get("gst_number") or "",
                )
            except Exception:
                logger.exception("Could not rebuild invoice %s", number)
                skipped.append(f"{number}: the PDF could not be built")
                continue
            used.add(filename)
            archive.writestr(filename, pdf)
            index.append([
                number, date or "", name, player.get("email") or "", player.get("gst_number") or "",
                amount, payment.get("gateway") or "razorpay", reference or "", filename,
            ])

        table = io.StringIO()
        writer = csv.writer(table)
        writer.writerow(_INVOICE_INDEX_COLUMNS)
        for row in index:
            writer.writerow([_csv_cell(v) for v in row])
        archive.writestr("invoices.csv", table.getvalue())
        archive.writestr("README.txt", _ARCHIVE_README)
        if skipped:
            archive.writestr("NOT-INCLUDED.txt", "These invoices are not in the zip:\n" + "\n".join(skipped) + "\n")
    return out.getvalue()


@router.get("/invoices/export.zip")
async def export_invoices(admin: AdminIdentity = CurrentAdmin):
    """Download every invoice issued so far (one PDF per paid registration) as a zip."""
    payments = (
        await Payment.get_motor_collection()
        .find({"status": PaymentStatus.CAPTURED.value, "invoice_number": {"$exists": True, "$nin": [None, ""]}})
        .sort("invoice_number", 1)
        .to_list(None)
    )
    if not payments:
        raise HTTPException(status_code=404, detail="No invoices have been issued yet.")
    docs = (
        await Player.get_motor_collection()
        .find(
            {"_id": {"$in": list({p["player_id"] for p in payments if p.get("player_id")})}},
            {"first_name": 1, "last_name": 1, "email": 1, "gst_number": 1},
        )
        .to_list(None)
    )
    # Building PDFs is CPU-bound, so keep it off the event loop.
    archive = await run_in_threadpool(build_invoice_archive, payments, {d["_id"]: d for d in docs})
    filename = f"invoices-{datetime.now().strftime('%Y-%m-%d')}.zip"
    # Sent as a stream with no Content-Length, the same way as the players CSV, which downloads fine
    # through the admin site's proxy. Sent in one piece with a Content-Length, the zip reached the
    # browser broken ("Failed to fetch" while reading the body). no-transform asks proxies not to
    # re-encode the bytes.
    return StreamingResponse(
        (archive[i : i + _ZIP_CHUNK] for i in range(0, len(archive), _ZIP_CHUNK)),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store, no-transform",
        },
    )


@router.get("/players/{player_id}")
async def get_player(player_id: str, admin: AdminIdentity = CurrentAdmin):
    try:
        oid = PydanticObjectId(player_id)
    except Exception:
        raise HTTPException(status_code=404, detail="Player not found")
    doc = await Player.get_motor_collection().find_one({"_id": oid})
    if doc is None:
        raise HTTPException(status_code=404, detail="Player not found")
    payments = await Payment.get_motor_collection().find({"player_id": oid}).sort("created_at", -1).to_list(None)

    player = _jsonable(doc)
    player["id"] = player.pop("_id")
    player.pop("revision_id", None)
    return {
        "player": player,
        "payment": _payment_summary(payments),
        "payments": [
            {k: v for k, v in _jsonable(p).items() if k not in {"_id", "player_id", "revision_id"}}
            for p in payments
        ],
    }


# ---------- admins ----------


class AdminCreate(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=8, max_length=128)

    @field_validator("username")
    @classmethod
    def clean_username(cls, value: str) -> str:
        value = value.strip()
        if not re.fullmatch(r"[A-Za-z0-9._@-]+", value):
            raise ValueError("Use letters, numbers, dots, dashes, underscores or @ only")
        return value

    @field_validator("password")
    @classmethod
    def check_password_bytes(cls, value: str) -> str:
        # bcrypt only uses the first 72 bytes (and newer versions refuse longer input outright).
        if len(value.encode()) > 72:
            raise ValueError("Password can be at most 72 bytes (about 72 characters)")
        return value


@router.get("/admins")
async def list_admins(request: Request, admin: AdminIdentity = CurrentAdmin):
    settings = request.app.state.settings  # type: ignore[attr-defined]
    stored = await Admin.find_all().sort("+created_at").to_list()
    return {
        "admins": [
            {"username": settings.admin_username, "is_owner": True, "created_by": None, "created_at": None},
            *[
                {
                    "username": a.username,
                    "is_owner": False,
                    "created_by": a.created_by,
                    "created_at": _jsonable(a.created_at),
                }
                for a in stored
            ],
        ]
    }


@router.post("/admins", status_code=status.HTTP_201_CREATED)
async def create_admin(payload: AdminCreate, request: Request, admin: AdminIdentity = CurrentAdmin):
    settings = request.app.state.settings  # type: ignore[attr-defined]
    if payload.username.lower() == settings.admin_username.lower() or await Admin.find_one(
        {"username": {"$regex": f"^{re.escape(payload.username)}$", "$options": "i"}}
    ):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="That username is already taken")
    new_admin = Admin(
        username=payload.username,
        password_hash=await asyncio.to_thread(hash_password, payload.password),
        created_by=admin.username,
    )
    try:
        await new_admin.insert()
    except DuplicateKeyError:
        # Two requests for the same username at once: the unique index let only one through.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="That username is already taken")
    return {"username": new_admin.username, "is_owner": False, "created_by": admin.username, "created_at": _jsonable(new_admin.created_at)}


@router.delete("/admins/{username}")
async def delete_admin(username: str, request: Request, admin: AdminIdentity = CurrentAdmin):
    settings = request.app.state.settings  # type: ignore[attr-defined]
    if username == settings.admin_username:
        raise HTTPException(status_code=400, detail="The owner admin comes from ADMIN_USERNAME and can't be removed here")
    if username == admin.username:
        raise HTTPException(status_code=400, detail="You can't remove yourself")
    target = await Admin.find_one(Admin.username == username)
    if target is None:
        raise HTTPException(status_code=404, detail="Admin not found")
    await target.delete()
    return {"deleted": username}
