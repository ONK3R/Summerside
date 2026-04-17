# app.py — Flask backend with SQLite storage for traders + Stripe billing integration
import os
import re
import json
import uuid
import logging
import datetime
from flask import Flask, jsonify, request
from flask_cors import CORS
from flask_sqlalchemy import SQLAlchemy

try:
    import stripe
    STRIPE_AVAILABLE = True
except ImportError:
    stripe = None
    STRIPE_AVAILABLE = False

# ---------------- App & Config ----------------
app = Flask(__name__)
CORS(app)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "storage", "site.db")

app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{DB_PATH}"
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

db = SQLAlchemy(app)

SECRET_KEY = "SuperSecretAdminKey"

STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY", "")
if STRIPE_AVAILABLE and STRIPE_SECRET_KEY:
    stripe.api_key = STRIPE_SECRET_KEY

LEAD_AMOUNT_PENCE = 500       # £5
ACCEPTANCE_AMOUNT_PENCE = 2000  # £20

logger = logging.getLogger(__name__)

# --------------- Models ----------------------

class Trader(db.Model):
    __tablename__ = "traders"
    id = db.Column(db.String(255), primary_key=True)  # email (lowercased)
    town = db.Column(db.String(120), nullable=True)
    name = db.Column(db.String(255), nullable=True)
    address = db.Column(db.String(500), nullable=True)
    postcode = db.Column(db.String(50), nullable=True)
    landline = db.Column(db.String(50), nullable=True)
    mobile = db.Column(db.String(50), nullable=True)
    trade = db.Column(db.String(200), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

    def to_dict(self):
        return {
            "id": self.id,
            "town": self.town,
            "name": self.name,
            "address": self.address,
            "postcode": self.postcode,
            "landline": self.landline,
            "mobile": self.mobile,
            "trade": self.trade,
            "created_at": (self.created_at.isoformat() if self.created_at else None),
        }


class TraderBilling(db.Model):
    """Stores Stripe customer ID per trader, avoiding a schema change on the Trader table."""
    __tablename__ = "trader_billing"
    trader_email = db.Column(db.String(255), db.ForeignKey("traders.id"), primary_key=True)
    stripe_customer_id = db.Column(db.String(255), nullable=True)


class Lead(db.Model):
    __tablename__ = "leads"
    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    trader_email = db.Column(db.String(255), db.ForeignKey("traders.id"), nullable=False)
    description = db.Column(db.String(500), nullable=True)
    stripe_item_id = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

    def to_dict(self):
        return {
            "id": self.id,
            "trader_email": self.trader_email,
            "description": self.description,
            "stripe_item_id": self.stripe_item_id,
            "amount_gbp": LEAD_AMOUNT_PENCE / 100,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class AcceptanceStatus(db.Model):
    __tablename__ = "acceptance_statuses"
    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    lead_id = db.Column(db.String(36), db.ForeignKey("leads.id"), nullable=False)
    trader_email = db.Column(db.String(255), db.ForeignKey("traders.id"), nullable=False)
    stripe_item_id = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

    def to_dict(self):
        return {
            "id": self.id,
            "lead_id": self.lead_id,
            "trader_email": self.trader_email,
            "stripe_item_id": self.stripe_item_id,
            "amount_gbp": ACCEPTANCE_AMOUNT_PENCE / 100,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


os.makedirs(os.path.join(BASE_DIR, "storage"), exist_ok=True)
with app.app_context():
    db.create_all()

# --------------- Utility ---------------------

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def norm_email(val):
    if not val:
        return None
    e = val.strip().lower()
    return e if EMAIL_RE.match(e) else None


def clean_text(s):
    return s.strip() if isinstance(s, str) else s


def _stripe_enabled():
    return STRIPE_AVAILABLE and bool(STRIPE_SECRET_KEY)


# --------------- Stripe Helpers ---------------

def _get_or_create_stripe_customer(trader_email):
    """Return the Stripe customer ID for a trader, creating one if needed."""
    if not _stripe_enabled():
        return None
    billing = TraderBilling.query.get(trader_email)
    if billing and billing.stripe_customer_id:
        return billing.stripe_customer_id

    trader = Trader.query.get(trader_email)
    customer = stripe.Customer.create(
        email=trader_email,
        name=(trader.name if trader else trader_email),
    )
    if billing:
        billing.stripe_customer_id = customer.id
    else:
        billing = TraderBilling(trader_email=trader_email, stripe_customer_id=customer.id)
    db.session.add(billing)
    # Caller is responsible for commit
    return customer.id


def _create_stripe_item_for_lead(lead):
    """Create a £5 Stripe pending invoice item for a lead. Returns the Stripe item ID."""
    if not _stripe_enabled():
        return None
    customer_id = _get_or_create_stripe_customer(lead.trader_email)
    if not customer_id:
        return None
    item = stripe.InvoiceItem.create(
        customer=customer_id,
        amount=LEAD_AMOUNT_PENCE,
        currency="gbp",
        description=f"Lead: {lead.description or lead.id}",
    )
    return item.id


def _create_stripe_item_for_acceptance(acceptance):
    """Create a £20 Stripe pending invoice item for an acceptance status. Returns the Stripe item ID."""
    if not _stripe_enabled():
        return None
    customer_id = _get_or_create_stripe_customer(acceptance.trader_email)
    if not customer_id:
        return None
    item = stripe.InvoiceItem.create(
        customer=customer_id,
        amount=ACCEPTANCE_AMOUNT_PENCE,
        currency="gbp",
        description=f"Acceptance status: Lead {acceptance.lead_id}",
    )
    return item.id


def _delete_stripe_item_for_transaction(stripe_item_id):
    """Delete a Stripe pending invoice item. Safe to call even if already deleted."""
    if not stripe_item_id or not _stripe_enabled():
        return
    try:
        stripe.InvoiceItem.delete(stripe_item_id)
    except stripe.error.InvalidRequestError as exc:
        # Already deleted or does not exist — not an error
        logger.warning("Stripe item %s could not be deleted: %s", stripe_item_id, exc)


# --------------- Health ----------------------

@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({
        "ok": True,
        "time": datetime.datetime.utcnow().isoformat(),
        "db": os.path.exists(DB_PATH),
        "stripe_configured": _stripe_enabled(),
    })


# --------------- Traders API -----------------

@app.route("/api/traders", methods=["GET"])
def list_traders():
    town = request.args.get("town", "").strip()
    q = Trader.query
    if town:
        q = q.filter(Trader.town == town)
    items = q.order_by(Trader.created_at.desc()).all()
    return jsonify([t.to_dict() for t in items])


@app.route("/api/traders", methods=["POST"])
def upsert_trader():
    data = request.get_json(force=True, silent=True) or {}
    email = norm_email(data.get("id") or data.get("email"))
    if not email:
        return jsonify({"error": "Valid email required in 'id' (or 'email')"}), 400

    t = Trader.query.get(email) or Trader(id=email)
    t.town = clean_text(data.get("town") or t.town)
    t.name = clean_text(data.get("name") or t.name)
    t.address = clean_text(data.get("address") or t.address)
    t.postcode = clean_text(data.get("postcode") or t.postcode)
    t.landline = clean_text(data.get("landline") or t.landline)
    t.mobile = clean_text(data.get("mobile") or t.mobile)
    t.trade = clean_text(data.get("trade") or t.trade)

    db.session.add(t)
    db.session.commit()
    return jsonify({"ok": True, "trader": t.to_dict()})


@app.route("/api/traders/<path:email>", methods=["DELETE"])
def delete_trader(email):
    e = norm_email(email)
    if not e:
        return jsonify({"error": "Invalid email"}), 400
    t = Trader.query.get(e)
    if not t:
        return jsonify({"ok": True, "deleted": 0})
    db.session.delete(t)
    db.session.commit()
    return jsonify({"ok": True, "deleted": 1})


@app.route("/api/traders/export", methods=["GET"])
def export_traders():
    items = Trader.query.order_by(Trader.created_at.desc()).all()
    payload = [t.to_dict() for t in items]
    stamp = datetime.datetime.utcnow().strftime("%Y%m%d-%H%M%S")
    out_path = os.path.join(BASE_DIR, "storage", f"traders-{stamp}.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return jsonify({"ok": True, "count": len(payload), "file": out_path})


# --------------- Leads API -------------------

@app.route("/api/leads", methods=["GET"])
def list_leads():
    trader_email = norm_email(request.args.get("trader_email", ""))
    q = Lead.query
    if trader_email:
        q = q.filter_by(trader_email=trader_email)
    leads = q.order_by(Lead.created_at.desc()).all()
    return jsonify([l.to_dict() for l in leads])


@app.route("/api/leads", methods=["POST"])
def create_lead():
    data = request.get_json(force=True, silent=True) or {}
    trader_email = norm_email(data.get("trader_email"))
    if not trader_email:
        return jsonify({"error": "Valid trader_email required"}), 400
    if not Trader.query.get(trader_email):
        return jsonify({"error": "Trader not found"}), 404

    lead = Lead(
        trader_email=trader_email,
        description=clean_text(data.get("description", "")),
    )
    db.session.add(lead)
    db.session.flush()  # assign UUID before Stripe call

    stripe_item_id = _create_stripe_item_for_lead(lead)
    if stripe_item_id:
        lead.stripe_item_id = stripe_item_id

    db.session.commit()
    return jsonify({"ok": True, "lead": lead.to_dict()}), 201


@app.route("/api/leads/<lead_id>", methods=["DELETE"])
def delete_lead(lead_id):
    lead = Lead.query.get(lead_id)
    if not lead:
        return jsonify({"ok": True, "deleted": 0})

    # Delete the lead's Stripe invoice item
    _delete_stripe_item_for_transaction(lead.stripe_item_id)

    # Cascade: delete acceptance statuses and their Stripe items
    acceptances = AcceptanceStatus.query.filter_by(lead_id=lead_id).all()
    for acc in acceptances:
        _delete_stripe_item_for_transaction(acc.stripe_item_id)
        db.session.delete(acc)

    db.session.delete(lead)
    db.session.commit()
    return jsonify({"ok": True, "deleted": 1})


# --------------- Acceptance Status API -------

@app.route("/api/leads/<lead_id>/accept", methods=["POST"])
def accept_lead(lead_id):
    lead = Lead.query.get(lead_id)
    if not lead:
        return jsonify({"error": "Lead not found"}), 404

    if AcceptanceStatus.query.filter_by(lead_id=lead_id).first():
        return jsonify({"error": "Lead already accepted"}), 409

    acceptance = AcceptanceStatus(
        lead_id=lead_id,
        trader_email=lead.trader_email,
    )
    db.session.add(acceptance)
    db.session.flush()

    stripe_item_id = _create_stripe_item_for_acceptance(acceptance)
    if stripe_item_id:
        acceptance.stripe_item_id = stripe_item_id

    db.session.commit()
    return jsonify({"ok": True, "acceptance": acceptance.to_dict()}), 201


# --------------- Dashboard Summary -----------

@app.route("/api/traders/<path:email>/summary", methods=["GET"])
def trader_summary(email):
    e = norm_email(email)
    if not e:
        return jsonify({"error": "Invalid email"}), 400

    leads = Lead.query.filter_by(trader_email=e).all()
    acceptances = AcceptanceStatus.query.filter_by(trader_email=e).all()

    lead_total = len(leads) * (LEAD_AMOUNT_PENCE / 100)
    acceptance_total = len(acceptances) * (ACCEPTANCE_AMOUNT_PENCE / 100)

    return jsonify({
        "trader_email": e,
        "leads": len(leads),
        "acceptances": len(acceptances),
        "lead_charges_gbp": lead_total,
        "acceptance_charges_gbp": acceptance_total,
        "total_outstanding_gbp": lead_total + acceptance_total,
    })


# --------------- Admin: Rebuild Stripe Items --

@app.route("/api/admin/rebuild-stripe/<path:trader_email>", methods=["POST"])
def rebuild_stripe_for_trader(trader_email):
    """
    Deletes all pending Stripe invoice items for a trader then recreates them
    from the current DB state (leads + acceptance statuses).

    POST /api/admin/rebuild-stripe/onkar_sanghera@hotmail.com
    Header: X-Admin-Key: <SECRET_KEY>
    """
    if request.headers.get("X-Admin-Key") != SECRET_KEY:
        return jsonify({"error": "Unauthorized"}), 401

    if not _stripe_enabled():
        return jsonify({"error": "Stripe not configured — set STRIPE_SECRET_KEY"}), 503

    e = norm_email(trader_email)
    if not e:
        return jsonify({"error": "Invalid email"}), 400

    if not Trader.query.get(e):
        return jsonify({"error": "Trader not found"}), 404

    # ── 1. Delete all existing Stripe pending items for this customer ──────────
    deleted_count = 0
    billing = TraderBilling.query.get(e)
    if billing and billing.stripe_customer_id:
        for item in stripe.InvoiceItem.list(
            customer=billing.stripe_customer_id, pending=True, limit=100
        ).auto_paging_iter():
            try:
                stripe.InvoiceItem.delete(item.id)
                deleted_count += 1
            except stripe.error.InvalidRequestError as exc:
                logger.warning("Could not delete Stripe item %s: %s", item.id, exc)

    # ── 2. Ensure Stripe customer exists ──────────────────────────────────────
    customer_id = _get_or_create_stripe_customer(e)

    # ── 3. Recreate from current DB state ─────────────────────────────────────
    created_items = []

    leads = Lead.query.filter_by(trader_email=e).all()
    for lead in leads:
        item = stripe.InvoiceItem.create(
            customer=customer_id,
            amount=LEAD_AMOUNT_PENCE,
            currency="gbp",
            description=f"Lead: {lead.description or lead.id}",
        )
        lead.stripe_item_id = item.id
        created_items.append({
            "type": "lead",
            "db_id": lead.id,
            "stripe_item_id": item.id,
            "amount_gbp": LEAD_AMOUNT_PENCE / 100,
        })

    acceptances = AcceptanceStatus.query.filter_by(trader_email=e).all()
    for acc in acceptances:
        item = stripe.InvoiceItem.create(
            customer=customer_id,
            amount=ACCEPTANCE_AMOUNT_PENCE,
            currency="gbp",
            description=f"Acceptance status: Lead {acc.lead_id}",
        )
        acc.stripe_item_id = item.id
        created_items.append({
            "type": "acceptance",
            "db_id": acc.id,
            "stripe_item_id": item.id,
            "amount_gbp": ACCEPTANCE_AMOUNT_PENCE / 100,
        })

    db.session.commit()

    total_gbp = sum(i["amount_gbp"] for i in created_items)
    return jsonify({
        "ok": True,
        "trader_email": e,
        "deleted_from_stripe": deleted_count,
        "created_in_stripe": len(created_items),
        "total_outstanding_gbp": total_gbp,
        "items": created_items,
    })


# --------------- Twilio (existing) -----------

try:
    from twilio.rest import Client
    import os as _os

    @app.route("/api/twilio-calls", methods=["GET"])
    def get_twilio_calls():
        account_sid = _os.environ.get("TWILIO_ACCOUNT_SID")
        auth_token = _os.environ.get("TWILIO_AUTH_TOKEN")
        if not account_sid or not auth_token:
            return jsonify({"error": "Twilio credentials not set"}), 500

        client = Client(account_sid, auth_token)

        start_date = request.args.get("start_date")
        end_date = request.args.get("end_date")
        from_filter = request.args.get("from")
        to_filter = request.args.get("to")
        limit = int(request.args.get("limit", "50"))

        kwargs = {}
        if start_date:
            kwargs["start_time_after"] = datetime.datetime.fromisoformat(start_date)
        if end_date:
            kwargs["start_time_before"] = datetime.datetime.fromisoformat(end_date)
        if from_filter:
            kwargs["_from"] = from_filter
        if to_filter:
            kwargs["to"] = to_filter

        calls = client.calls.list(limit=limit, **kwargs)
        out = []
        for call in calls:
            out.append({
                "sid": call.sid,
                "start_time": (call.start_time.isoformat() if call.start_time else None),
                "status": call.status,
                "direction": call.direction,
                "from": getattr(call, "_from", None),
                "to": call.to,
                "duration": call.duration,
            })
        return jsonify(out)

except Exception:
    pass


# ---------------- Main -----------------------

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
