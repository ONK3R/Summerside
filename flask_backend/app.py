# app.py — Flask backend with SQLite storage for traders + existing endpoints
import os
import re
import json
import datetime
from flask import Flask, jsonify, request
from flask_cors import CORS
from flask_sqlalchemy import SQLAlchemy
import secrets

# ---------------- App & Config ----------------
app = Flask(__name__)

ALLOWED_ORIGINS = os.environ.get("ALLOWED_ORIGINS", "").split(",")
CORS(app, origins=ALLOWED_ORIGINS if ALLOWED_ORIGINS != [""] else "*")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "storage", "site.db")

app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{DB_PATH}"
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

db = SQLAlchemy(app)

SECRET_KEY = os.environ.get("SECRET_KEY")
if not SECRET_KEY:
    raise RuntimeError("SECRET_KEY environment variable must be set")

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

os.makedirs(os.path.join(BASE_DIR, "storage"), exist_ok=True)
with app.app_context():
    db.create_all()

# --------------- Utility ---------------------
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

ADMIN_API_KEY = os.environ.get("ADMIN_API_KEY", "")

def require_api_key():
    if not ADMIN_API_KEY:
        return None
    key = request.headers.get("X-Api-Key", "")
    if not secrets.compare_digest(key, ADMIN_API_KEY):
        return jsonify({"error": "Unauthorized"}), 401
    return None

def norm_email(val: str | None) -> str | None:
    if not val:
        return None
    e = val.strip().lower()
    return e if EMAIL_RE.match(e) else None

def clean_text(s):
    return s.strip() if isinstance(s, str) else s

# --------------- Health ----------------------
@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({"ok": True, "time": datetime.datetime.utcnow().isoformat(), "db": os.path.exists(DB_PATH)})

# --------------- Traders API -----------------
# GET /api/traders?town=London
@app.route("/api/traders", methods=["GET"])
def list_traders():
    town = request.args.get("town", "").strip()
    q = Trader.query
    if town:
        q = q.filter(Trader.town == town)
    items = q.order_by(Trader.created_at.desc()).all()
    return jsonify([t.to_dict() for t in items])

# POST /api/traders  (upsert by email id)
# body: { id(email), town, name, address, postcode, landline, mobile, trade }
@app.route("/api/traders", methods=["POST"])
def upsert_trader():
    err = require_api_key()
    if err:
        return err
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

# DELETE /api/traders/<email>
@app.route("/api/traders/<path:email>", methods=["DELETE"])
def delete_trader(email):
    err = require_api_key()
    if err:
        return err
    e = norm_email(email)
    if not e:
        return jsonify({"error": "Invalid email"}), 400
    t = Trader.query.get(e)
    if not t:
        return jsonify({"ok": True, "deleted": 0})
    db.session.delete(t)
    db.session.commit()
    return jsonify({"ok": True, "deleted": 1})

# Optional: export snapshot to JSON file in storage/
@app.route("/api/traders/export", methods=["GET"])
def export_traders():
    items = Trader.query.order_by(Trader.created_at.desc()).all()
    payload = [t.to_dict() for t in items]
    stamp = datetime.datetime.utcnow().strftime("%Y%m%d-%H%M%S")
    out_path = os.path.join(BASE_DIR, "storage", f"traders-{stamp}.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return jsonify({"ok": True, "count": len(payload), "file": os.path.basename(out_path)})

# --------------- (Keep your existing endpoints) ---------------
# If you already had admin login or Twilio calls, leave them below unchanged.
# Example Twilio list route (fixing `from_` attr):
# (Only include this if you were using it previously.)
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
        limit = min(int(request.args.get("limit", "50")), 500)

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
    # Twilio not installed/used — ignore
    pass

# ---------------- Main -----------------------
if __name__ == "__main__":
    # run dev server
    app.run(host="0.0.0.0", port=5000)
