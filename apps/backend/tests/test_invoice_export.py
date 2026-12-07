import csv
import io
import zipfile
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.routers import admin_panel
from app.services.admin_auth import AdminIdentity, require_admin

PAID_AT = datetime(2026, 11, 19, 19, 0)  # 00:30 IST on 20 Nov


def _payment(number, player_id, **extra):
    return {
        "invoice_number": number, "player_id": player_id, "gateway": "razorpay", "amount": 720000,
        "paid_at": PAID_AT, "razorpay_payment_id": "pay_1", **extra,
    }


def _player(oid, **extra):
    return {"_id": oid, "first_name": "Asha", "last_name": "Rao", "email": "asha@example.com", "gst_number": "", **extra}


def _read(blob):
    zf = zipfile.ZipFile(io.BytesIO(blob))
    return zf, list(csv.DictReader(io.StringIO(zf.read("invoices.csv").decode())))


def test_archive_holds_one_pdf_per_invoice_and_an_index():
    players = {"p1": _player("p1"), "p2": _player("p2", first_name="Ben", last_name="Shah", gst_number="27ABCDE1234F1Z5")}
    payments = [
        _payment("INV-000001", "p1"),
        _payment("INV-000002", "p2", gateway="cashfree", cashfree_payment_id="cf_9", razorpay_payment_id=None),
    ]
    zf, rows = _read(admin_panel.build_invoice_archive(payments, players))

    assert sorted(zf.namelist()) == ["INV-000001.pdf", "INV-000002.pdf", "README.txt", "invoices.csv"]
    assert all(zf.read(n).startswith(b"%PDF-") for n in ("INV-000001.pdf", "INV-000002.pdf"))
    assert rows[0] == {
        "invoice_number": "INV-000001", "invoice_date": "20 Nov 2026", "name": "Asha Rao", "email": "asha@example.com",
        "customer_gstin": "", "amount_inr": "7200", "gateway": "razorpay", "payment_reference": "pay_1",
        "file": "INV-000001.pdf",
    }
    assert rows[1]["payment_reference"] == "cf_9" and rows[1]["customer_gstin"] == "27ABCDE1234F1Z5"


def test_pdf_is_built_from_the_same_values_the_email_used():
    pdf = MagicMock(return_value=b"%PDF-fake")
    with patch.object(admin_panel, "invoice_pdf", pdf):
        admin_panel.build_invoice_archive(
            [_payment("INV-000007", "p1", amount=720000)], {"p1": _player("p1", gst_number="27ABCDE1234F1Z5")}
        )
    assert pdf.call_args.kwargs == dict(
        invoice_number="INV-000007", invoice_date="20 Nov 2026", name="Asha Rao", email="asha@example.com",
        player_id="p1", amount=7200, payment_id="pay_1", buyer_gstin="27ABCDE1234F1Z5",
    )


def test_invoices_that_cannot_be_rebuilt_are_listed_not_dropped_silently():
    players = {"p1": _player("p1"), "p3": _player("p3")}
    payments = [
        _payment("INV-000001", "p1"),
        _payment("INV-000002", "gone"),  # player deleted since
        _payment("INV-000003", "p3"),
    ]
    real = admin_panel.invoice_pdf

    def flaky(**kw):
        if kw["invoice_number"] == "INV-000003":
            raise ValueError("boom")
        return real(**kw)

    with patch.object(admin_panel, "invoice_pdf", flaky):
        zf, rows = _read(admin_panel.build_invoice_archive(payments, players))

    assert [r["invoice_number"] for r in rows] == ["INV-000001"]
    note = zf.read("NOT-INCLUDED.txt").decode()
    assert "INV-000002" in note and "INV-000003" in note and "INV-000001" not in note


def test_duplicate_invoice_numbers_never_overwrite_each_other():
    players = {"p1": _player("p1"), "p2": _player("p2")}
    zf, rows = _read(admin_panel.build_invoice_archive(
        [_payment("INV-000001", "p1"), _payment("INV-000001", "p2")], players
    ))
    assert zf.namelist().count("INV-000001.pdf") == 1 and len(rows) == 1
    assert "INV-000001" in zf.read("NOT-INCLUDED.txt").decode()


def test_a_malformed_payment_is_listed_and_does_not_break_the_download():
    players = {"p1": _player("p1"), "p2": _player("p2")}
    broken = _payment("INV-000002", "p2")
    del broken["amount"]
    payments = [_payment("INV-000001", "p1"), broken, {"invoice_number": "INV-000003"}]  # last has no player_id
    zf, rows = _read(admin_panel.build_invoice_archive(payments, players))
    assert [r["invoice_number"] for r in rows] == ["INV-000001"]
    note = zf.read("NOT-INCLUDED.txt").decode()
    assert "INV-000002" in note and "INV-000003" in note


def test_names_that_clash_after_cleaning_are_reported_as_a_file_name_clash():
    players = {"p1": _player("p1"), "p2": _player("p2")}
    zf, rows = _read(admin_panel.build_invoice_archive(
        [_payment("INV/1", "p1"), _payment("INV_1", "p2")], players
    ))
    assert len(rows) == 1
    note = zf.read("NOT-INCLUDED.txt").decode()
    assert "INV_1" in note and "file name" in note and "invoice number" not in note


def test_readme_says_these_are_rebuilt_copies():
    zf, _ = _read(admin_panel.build_invoice_archive([_payment("INV-000001", "p1")], {"p1": _player("p1")}))
    readme = zf.read("README.txt").decode()
    assert "rebuilt" in readme and "can differ" in readme


def test_filenames_and_cells_are_safe():
    players = {"p1": _player("p1", first_name="=HYPERLINK(\"http://x\")")}
    zf, rows = _read(admin_panel.build_invoice_archive([_payment("../../evil", "p1")], players))
    assert sorted(zf.namelist()) == [".._.._evil.pdf", "README.txt", "invoices.csv"]  # no path separators survive
    assert rows[0]["name"].startswith("'=")  # can't run as a formula when the index is opened in Excel/Sheets


def test_no_skipped_file_when_everything_was_built():
    zf, _ = _read(admin_panel.build_invoice_archive([_payment("INV-000001", "p1")], {"p1": _player("p1")}))
    assert "NOT-INCLUDED.txt" not in zf.namelist()


# ---------- route ----------


class _Cursor:
    def __init__(self, docs):
        self.docs = docs

    def sort(self, *_):
        return self

    async def to_list(self, _):
        return self.docs


def _collection(docs, seen):
    coll = MagicMock()
    coll.find.side_effect = lambda *a: (seen.append(a), _Cursor(docs))[1]
    return coll


@pytest.fixture
def client():
    app = FastAPI()
    app.state.settings = get_settings()
    app.include_router(admin_panel.router)
    yield TestClient(app)


@pytest.fixture
def signed_in(client):
    client.app.dependency_overrides[require_admin] = lambda: AdminIdentity(username="admin", is_owner=True)


def test_download_needs_an_admin_login(client):
    assert client.get("/api/admin-panel/invoices/export.zip").status_code == 401


def test_download_says_so_when_no_invoice_has_been_issued(client, signed_in):
    with patch.object(admin_panel.Payment, "get_motor_collection", return_value=_collection([], [])):
        res = client.get("/api/admin-panel/invoices/export.zip")
    assert res.status_code == 404 and "No invoices" in res.json()["detail"]


def test_download_returns_a_zip_of_captured_invoices_only(client, signed_in):
    queries = []
    pays = _collection([_payment("INV-000001", "p1")], queries)
    people = _collection([_player("p1")], [])
    with patch.object(admin_panel.Payment, "get_motor_collection", return_value=pays), \
         patch.object(admin_panel.Player, "get_motor_collection", return_value=people):
        res = client.get("/api/admin-panel/invoices/export.zip")

    assert res.status_code == 200 and res.headers["content-type"] == "application/zip"
    assert res.headers["content-disposition"].startswith('attachment; filename="invoices-')
    # Streamed like the players CSV (no fixed length), and proxies are asked not to re-encode it.
    assert "content-length" not in res.headers
    assert "no-transform" in res.headers["cache-control"]
    assert zipfile.ZipFile(io.BytesIO(res.content)).namelist() == ["INV-000001.pdf", "invoices.csv", "README.txt"]
    flt = queries[0][0]
    assert flt["status"] == "CAPTURED" and None in flt["invoice_number"]["$nin"] and "" in flt["invoice_number"]["$nin"]
