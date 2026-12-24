"""
Blissful Abodes Hotel Booking System
Single-file Flask Backend Application

Logical Architecture (Consolidated in app.py):
  1. Configuration & AWS Mode Detection (default credential provider chain; zero hardcoded keys)
  2. Query Telemetry & Latency Tracker (DynamoDB / Local JSON performance breakdown)
  3. Database Layer (BlissfulAbodesDB: Amazon DynamoDB via Boto3 + persistent Local JSON fallback)
  4. SNS Notification Layer (SNSNotifier: Amazon SNS via Boto3 + local simulation gateway)
  5. Authentication, Session & RBAC Helpers (Guest, Staff, Admin roles centralized in DB)
  6. Business Logic & Validation (Live availability, overbooking prevention, pricing, analytics)
  7. Jinja2 Page Routes
  8. RESTful API Endpoints
  9. Error Handlers & Entry Point
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import logging
import os
import re
import threading
import time
import uuid
from collections import deque
from decimal import Decimal
from functools import wraps
from pathlib import Path
from typing import Any, Callable

from flask import (
    Flask,
    abort,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

try:
    import boto3
    from boto3.dynamodb.conditions import Attr, Key
    from botocore.config import Config as BotoConfig
    from botocore.exceptions import (
        BotoCoreError,
        ClientError,
        EndpointConnectionError,
        NoCredentialsError,
        PartialCredentialsError,
    )

    BOTO3_AVAILABLE = True
except ImportError:
    boto3 = None
    Attr = Key = BotoConfig = None
    BotoCoreError = ClientError = EndpointConnectionError = Exception
    NoCredentialsError = PartialCredentialsError = Exception
    BOTO3_AVAILABLE = False


# ---------------------------------------------------------------------------
# 1. CONFIGURATION & LOGGING
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
INSTANCE_DIR = BASE_DIR / "instance"
INSTANCE_DIR.mkdir(parents=True, exist_ok=True)
DEMO_DATA_PATH = INSTANCE_DIR / "demo_data.json"

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
)
logger = logging.getLogger("blissful_abodes")

APP_MODE_REQUESTED = os.environ.get("APP_MODE", "auto").strip().lower()
AWS_REGION = os.environ.get("AWS_REGION", os.environ.get("AWS_DEFAULT_REGION", "us-east-1")).strip()
SNS_TOPIC_ARN = os.environ.get("SNS_TOPIC_ARN", "").strip()

TABLE_CONFIG = {
    "rooms": os.environ.get("DYNAMODB_ROOMS_TABLE", "BlissfulAbodesRooms").strip(),
    "users": os.environ.get("DYNAMODB_USERS_TABLE", "BlissfulAbodesUsers").strip(),
    "bookings": os.environ.get("DYNAMODB_BOOKINGS_TABLE", "BlissfulAbodesBookings").strip(),
    "notifications": os.environ.get("DYNAMODB_NOTIFICATIONS_TABLE", "BlissfulAbodesNotifications").strip(),
    "reviews": os.environ.get("DYNAMODB_REVIEWS_TABLE", "BlissfulAbodesReviews").strip(),
}

TAX_RATE = Decimal("0.12")  # 12% hospitality tax / GST
VALID_ROLES = {"guest", "staff", "admin"}
VALID_ROOM_STATUSES = {"available", "occupied", "reserved", "cleaning", "maintenance"}
VALID_BOOKING_STATUSES = {"confirmed", "checked_in", "checked_out", "cancelled"}
ROOM_TYPES = [
    "Deluxe King",
    "Garden Twin",
    "Executive Suite",
    "Pool Villa",
    "Presidential Penthouse",
]
ACTIVE_BOOKING_STATUSES = {"confirmed", "checked_in"}
EMAIL_REGEX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_REGEX = re.compile(r"^\+?[0-9\-\s()]{7,20}$")

# Allowed state transitions for reservation lifecycle
BOOKING_TRANSITIONS = {
    "confirmed": {"checked_in", "cancelled"},
    "checked_in": {"checked_out"},
    "checked_out": set(),
    "cancelled": set(),
}

# Create Flask app
app = Flask(__name__, instance_path=str(INSTANCE_DIR))
app.config["SECRET_KEY"] = os.environ.get(
    "SECRET_KEY", "blissful-abodes-dev-session-key-change-in-production"
)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["JSON_SORT_KEYS"] = False


# ---------------------------------------------------------------------------
# 2. SERIALIZATION & TELEMETRY HELPERS
# ---------------------------------------------------------------------------


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def today_iso() -> str:
    return dt.date.today().isoformat()


def to_decimal(value: Any) -> Any:
    """Recursively convert floats/ints inside nested structures to Decimal for DynamoDB."""
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return Decimal(str(round(value, 2)))
    if isinstance(value, dict):
        return {k: to_decimal(v) for k, v in value.items()}
    if isinstance(value, list):
        return [to_decimal(v) for v in value]
    return value


def from_decimal(value: Any) -> Any:
    """Recursively convert DynamoDB Decimal values to JSON-serializable int/float."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: from_decimal(v) for k, v in value.items()}
    if isinstance(value, list):
        return [from_decimal(v) for v in value]
    return value


def safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return default


def safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class QueryTelemetry:
    """Tracks recent database and SNS operation latencies for performance analysis."""

    def __init__(self, maxlen: int = 120) -> None:
        self._lock = threading.Lock()
        self._events: deque[dict[str, Any]] = deque(maxlen=maxlen)

    def record(
        self,
        service: str,
        operation: str,
        target: str,
        duration_ms: float,
        success: bool = True,
        detail: str = "",
    ) -> None:
        entry = {
            "id": str(uuid.uuid4())[:8],
            "timestamp": utc_now_iso(),
            "service": service,
            "operation": operation,
            "target": target,
            "duration_ms": round(duration_ms, 2),
            "success": success,
            "detail": detail[:140],
        }
        with self._lock:
            self._events.appendleft(entry)

    def summary(self) -> dict[str, Any]:
        with self._lock:
            events = list(self._events)
        if not events:
            return {
                "total_operations": 0,
                "avg_latency_ms": 0.0,
                "p95_latency_ms": 0.0,
                "max_latency_ms": 0.0,
                "error_count": 0,
                "by_operation": {},
                "recent": [],
            }

        durations = sorted(e["duration_ms"] for e in events)
        p95_idx = min(len(durations) - 1, int(len(durations) * 0.95))
        by_op: dict[str, list[float]] = {}
        for ev in events:
            key = f"{ev['service']}.{ev['operation']}"
            by_op.setdefault(key, []).append(ev["duration_ms"])

        op_stats = {
            op: {
                "count": len(vals),
                "avg_ms": round(sum(vals) / len(vals), 2),
                "max_ms": round(max(vals), 2),
            }
            for op, vals in sorted(by_op.items())
        }

        return {
            "total_operations": len(events),
            "avg_latency_ms": round(sum(durations) / len(durations), 2),
            "p95_latency_ms": round(durations[p95_idx], 2),
            "max_latency_ms": round(max(durations), 2),
            "error_count": sum(1 for e in events if not e["success"]),
            "by_operation": op_stats,
            "recent": events[:30],
        }


telemetry = QueryTelemetry()


# ---------------------------------------------------------------------------
# 3. REALISTIC SEED DATA FOR BLISSFUL ABODES (LOCAL DEMO MODE)
# ---------------------------------------------------------------------------


def build_seed_data() -> dict[str, Any]:
    today = dt.date.today()

    def d(offset_days: int) -> str:
        return (today + dt.timedelta(days=offset_days)).isoformat()

    users = [
        {
            "user_id": "usr-admin-01",
            "name": "Elena Vance",
            "email": "admin@blissfulabodes.com",
            "phone": "+1-555-0101",
            "role": "admin",
            "status": "active",
            "department": "General Management",
            "password_hash": generate_password_hash("Admin@123", method="pbkdf2:sha256"),
            "created_at": d(-120) + "T09:00:00Z",
            "last_login": d(-1) + "T14:22:00Z",
        },
        {
            "user_id": "usr-staff-01",
            "name": "Marcus Sterling",
            "email": "staff@blissfulabodes.com",
            "phone": "+1-555-0102",
            "role": "staff",
            "status": "active",
            "department": "Front Desk & Concierge",
            "password_hash": generate_password_hash("Staff@123", method="pbkdf2:sha256"),
            "created_at": d(-95) + "T10:30:00Z",
            "last_login": d(0) + "T08:15:00Z",
        },
        {
            "user_id": "usr-staff-02",
            "name": "Priya Nair",
            "email": "concierge@blissfulabodes.com",
            "phone": "+1-555-0103",
            "role": "staff",
            "status": "active",
            "department": "Housekeeping & Guest Experience",
            "password_hash": generate_password_hash("Staff@123", method="pbkdf2:sha256"),
            "created_at": d(-80) + "T11:00:00Z",
            "last_login": d(-2) + "T17:45:00Z",
        },
        {
            "user_id": "usr-guest-01",
            "name": "Sophia Mercer",
            "email": "guest@blissfulabodes.com",
            "phone": "+1-555-0148",
            "role": "guest",
            "status": "active",
            "department": "Loyalty Member - Gold",
            "password_hash": generate_password_hash("Guest@123", method="pbkdf2:sha256"),
            "created_at": d(-60) + "T16:10:00Z",
            "last_login": d(-1) + "T19:05:00Z",
        },
        {
            "user_id": "usr-guest-02",
            "name": "Aarav Mehta",
            "email": "aarav.mehta@example.com",
            "phone": "+1-555-0192",
            "role": "guest",
            "status": "active",
            "department": "Loyalty Member - Silver",
            "password_hash": generate_password_hash("Guest@123", method="pbkdf2:sha256"),
            "created_at": d(-45) + "T12:00:00Z",
            "last_login": d(-3) + "T11:30:00Z",
        },
        {
            "user_id": "usr-guest-03",
            "name": "Claire Beaumont",
            "email": "claire.beaumont@example.com",
            "phone": "+1-555-0177",
            "role": "guest",
            "status": "active",
            "department": "Guest",
            "password_hash": generate_password_hash("Guest@123", method="pbkdf2:sha256"),
            "created_at": d(-28) + "T15:20:00Z",
            "last_login": d(-4) + "T09:50:00Z",
        },
    ]

    rooms = [
        {
            "room_id": "rm-101",
            "room_number": "101",
            "name": "Botanical Deluxe King",
            "room_type": "Deluxe King",
            "floor": 1,
            "capacity": 2,
            "bed_type": "1 King Bed",
            "area_sqft": 420,
            "price_per_night": 185,
            "status": "available",
            "image": "room-deluxe.svg",
            "rating": 4.8,
            "featured": True,
            "amenities": [
                "Garden Courtyard View",
                "High-Speed Wi-Fi",
                "Rain Shower",
                "Artisan Espresso Bar",
                "Smart Climate Control",
                "Complimentary Breakfast",
            ],
            "description": (
                "Sun-drenched sanctuary on the quiet garden wing featuring walnut millwork, "
                "Belgian linen bedding, and direct access to our courtyard terrace."
            ),
            "housekeeping_notes": "Fresh linen service completed this morning.",
            "updated_at": utc_now_iso(),
        },
        {
            "room_id": "rm-102",
            "room_number": "102",
            "name": "Sunlit Garden Twin",
            "room_type": "Garden Twin",
            "floor": 1,
            "capacity": 4,
            "bed_type": "2 Queen Beds",
            "area_sqft": 490,
            "price_per_night": 215,
            "status": "available",
            "image": "room-twin.jpg",
            "rating": 4.7,
            "featured": False,
            "amenities": [
                "Twin Queen Beds",
                "Garden View",
                "High-Speed Wi-Fi",
                "Work Lounge Desk",
                "Organic Bath Amenities",
                "Complimentary Breakfast",
            ],
            "description": (
                "Ideal for families or companions, styled in pale oak and sage accents with "
                "generous daylight streaming through tall French windows."
            ),
            "housekeeping_notes": "Ready for early check-in.",
            "updated_at": utc_now_iso(),
        },
        {
            "room_id": "rm-201",
            "room_number": "201",
            "name": "Atelier Deluxe King",
            "room_type": "Deluxe King",
            "floor": 2,
            "capacity": 2,
            "bed_type": "1 King Bed",
            "area_sqft": 435,
            "price_per_night": 205,
            "status": "occupied",
            "image": "room-deluxe.svg",
            "rating": 4.9,
            "featured": False,
            "amenities": [
                "Juliet Balcony",
                "High-Speed Wi-Fi",
                "Marble Walk-In Shower",
                "Curated Minibar",
                "Soundproof Windows",
                "24/7 Room Service",
            ],
            "description": (
                "Elevated second-floor retreat designed with soft brass sconces, acoustic "
                "paneling, and bespoke bedside reading lights for tranquil nights."
            ),
            "housekeeping_notes": "Occupied — evening turndown requested at 7:00 PM.",
            "updated_at": utc_now_iso(),
        },
        {
            "room_id": "rm-202",
            "room_number": "202",
            "name": "Veranda Garden Twin",
            "room_type": "Garden Twin",
            "floor": 2,
            "capacity": 4,
            "bed_type": "2 Queen Beds",
            "area_sqft": 510,
            "price_per_night": 230,
            "status": "cleaning",
            "image": "room-twin.jpg",
            "rating": 4.6,
            "featured": False,
            "amenities": [
                "Private Veranda",
                "Two Queen Beds",
                "High-Speed Wi-Fi",
                "Tea & Espresso Station",
                "In-Room Safe",
                "Smart TV",
            ],
            "description": (
                "Generous double-queen room overlooking the palm promenade, featuring an airy "
                "seating alcove and private morning coffee veranda."
            ),
            "housekeeping_notes": "Housekeeping in progress; ETA 45 minutes.",
            "updated_at": utc_now_iso(),
        },
        {
            "room_id": "rm-301",
            "room_number": "301",
            "name": "Skyline Executive Suite",
            "room_type": "Executive Suite",
            "floor": 3,
            "capacity": 3,
            "bed_type": "1 King Bed + Lounge Sofa",
            "area_sqft": 740,
            "price_per_night": 340,
            "status": "occupied",
            "image": "room-suite.svg",
            "rating": 4.9,
            "featured": True,
            "amenities": [
                "Panoramic City Views",
                "Separate Living Lounge",
                "Executive Club Access",
                "Soaking Tub & Rain Shower",
                "Dedicated Work Desk",
                "Priority Airport Transfer",
            ],
            "description": (
                "Sophisticated corner suite pairing a velvet-dressed living salon with a "
                "serene slatted-wood sleeping chamber framed by floor-to-ceiling dusk views."
            ),
            "housekeeping_notes": "VIP guest in-house; complimentary fruit platter delivered.",
            "updated_at": utc_now_iso(),
        },
        {
            "room_id": "rm-302",
            "room_number": "302",
            "name": "Amber Executive Suite",
            "room_type": "Executive Suite",
            "floor": 3,
            "capacity": 3,
            "bed_type": "1 King Bed + Daybed",
            "area_sqft": 720,
            "price_per_night": 325,
            "status": "available",
            "image": "room-suite.svg",
            "rating": 4.8,
            "featured": False,
            "amenities": [
                "Separate Living Lounge",
                "High-Speed Wi-Fi",
                "Executive Lounge Access",
                "Deep Soaking Tub",
                "Pillow Menu",
                "Complimentary Breakfast",
            ],
            "description": (
                "Warm bronze lighting, bespoke walnut cabinetry, and an expansive lounge area "
                "tailored for discerning business and leisure travelers."
            ),
            "housekeeping_notes": "Inspected and ready for immediate check-in.",
            "updated_at": utc_now_iso(),
        },
        {
            "room_id": "rm-401",
            "room_number": "401",
            "name": "Serenity Plunge Pool Villa",
            "room_type": "Pool Villa",
            "floor": 4,
            "capacity": 4,
            "bed_type": "1 Canopy King + Daybed",
            "area_sqft": 980,
            "price_per_night": 480,
            "status": "available",
            "image": "room-villa.svg",
            "rating": 5.0,
            "featured": True,
            "amenities": [
                "Private Plunge Pool",
                "Sunlit Stone Terrace",
                "Personal Butler Service",
                "Outdoor Rain Shower",
                "Bose Sound System",
                "All-Day Breakfast",
            ],
            "description": (
                "Secluded sanctuary opening directly onto a private limestone pool terrace "
                "framed by tropical palms, canopy linens, and whispered coastal calm."
            ),
            "housekeeping_notes": "Pool temperature balanced at 29°C; ready for arrival.",
            "updated_at": utc_now_iso(),
        },
        {
            "room_id": "rm-402",
            "room_number": "402",
            "name": "Solstice Courtyard Villa",
            "room_type": "Pool Villa",
            "floor": 4,
            "capacity": 4,
            "bed_type": "1 Canopy King + 2 Daybeds",
            "area_sqft": 1020,
            "price_per_night": 510,
            "status": "maintenance",
            "image": "room-villa.svg",
            "rating": 4.9,
            "featured": False,
            "amenities": [
                "Heated Plunge Pool",
                "Private Courtyard Dining",
                "Butler Call Service",
                "Freestanding Tub",
                "Wine Cooler",
                "Complimentary Spa Credit",
            ],
            "description": (
                "Expansive poolside villa offering shaded daybed lounging, handcrafted "
                "terracotta finishes, and private evening dining service."
            ),
            "housekeeping_notes": "Scheduled pool deck resealing until tomorrow afternoon.",
            "updated_at": utc_now_iso(),
        },
        {
            "room_id": "rm-501",
            "room_number": "501",
            "name": "Aurelia Presidential Penthouse",
            "room_type": "Presidential Penthouse",
            "floor": 5,
            "capacity": 6,
            "bed_type": "2 King Suites + Salon",
            "area_sqft": 1680,
            "price_per_night": 860,
            "status": "available",
            "image": "room-penthouse.svg",
            "rating": 5.0,
            "featured": True,
            "amenities": [
                "360° Sunset Terrace",
                "Marble Fireplace",
                "Glass-Walled Bath Suite",
                "Private Dining Room",
                "Dedicated Concierge",
                "Chauffeur Transfer",
            ],
            "description": (
                "Our crowning residence spanning the entire fifth floor with a sculpted marble "
                "hearth, sunset infinity terrace, and private chef-catered dining pavilion."
            ),
            "housekeeping_notes": "White-glove inspection passed.",
            "updated_at": utc_now_iso(),
        },
        {
            "room_id": "rm-502",
            "room_number": "502",
            "name": "Horizon Deluxe King",
            "room_type": "Deluxe King",
            "floor": 5,
            "capacity": 2,
            "bed_type": "1 King Bed",
            "area_sqft": 455,
            "price_per_night": 225,
            "status": "reserved",
            "image": "room-deluxe.svg",
            "rating": 4.8,
            "featured": False,
            "amenities": [
                "Upper-Floor Skyline View",
                "High-Speed Wi-Fi",
                "Rain Shower",
                "Nespresso Machine",
                "Blackout Drapery",
                "Complimentary Breakfast",
            ],
            "description": (
                "Upper-floor king sanctuary with sweeping horizon light, serene neutral "
                "textures, and effortless proximity to the rooftop wellness deck."
            ),
            "housekeeping_notes": "Assigned to incoming reservation tonight.",
            "updated_at": utc_now_iso(),
        },
    ]

    bookings = [
        {
            "booking_id": "BA-2026-1001",
            "user_id": "usr-guest-01",
            "guest_name": "Sophia Mercer",
            "guest_email": "guest@blissfulabodes.com",
            "guest_phone": "+1-555-0148",
            "room_id": "rm-301",
            "room_number": "301",
            "room_name": "Skyline Executive Suite",
            "room_type": "Executive Suite",
            "check_in": d(-1),
            "check_out": d(2),
            "nights": 3,
            "guests_count": 2,
            "price_per_night": 340,
            "subtotal": 1020,
            "tax_amount": 122.4,
            "total_amount": 1142.4,
            "status": "checked_in",
            "special_requests": "Hypoallergenic pillows and late evening tea service.",
            "booking_source": "web",
            "created_at": d(-10) + "T14:30:00Z",
            "updated_at": d(-1) + "T15:05:00Z",
        },
        {
            "booking_id": "BA-2026-1002",
            "user_id": "usr-guest-02",
            "guest_name": "Aarav Mehta",
            "guest_email": "aarav.mehta@example.com",
            "guest_phone": "+1-555-0192",
            "room_id": "rm-201",
            "room_number": "201",
            "room_name": "Atelier Deluxe King",
            "room_type": "Deluxe King",
            "check_in": d(-2),
            "check_out": d(1),
            "nights": 3,
            "guests_count": 2,
            "price_per_night": 205,
            "subtotal": 615,
            "tax_amount": 73.8,
            "total_amount": 688.8,
            "status": "checked_in",
            "special_requests": "Quiet corner room away from elevator.",
            "booking_source": "web",
            "created_at": d(-14) + "T09:12:00Z",
            "updated_at": d(-2) + "T14:40:00Z",
        },
        {
            "booking_id": "BA-2026-1003",
            "user_id": "usr-guest-03",
            "guest_name": "Claire Beaumont",
            "guest_email": "claire.beaumont@example.com",
            "guest_phone": "+1-555-0177",
            "room_id": "rm-502",
            "room_number": "502",
            "room_name": "Horizon Deluxe King",
            "room_type": "Deluxe King",
            "check_in": d(0),
            "check_out": d(3),
            "nights": 3,
            "guests_count": 2,
            "price_per_night": 225,
            "subtotal": 675,
            "tax_amount": 81,
            "total_amount": 756,
            "status": "confirmed",
            "special_requests": "Arriving around 6:30 PM; airport taxi requested.",
            "booking_source": "web",
            "created_at": d(-5) + "T18:20:00Z",
            "updated_at": d(-5) + "T18:20:00Z",
        },
        {
            "booking_id": "BA-2026-1004",
            "user_id": "usr-guest-01",
            "guest_name": "Sophia Mercer",
            "guest_email": "guest@blissfulabodes.com",
            "guest_phone": "+1-555-0148",
            "room_id": "rm-401",
            "room_number": "401",
            "room_name": "Serenity Plunge Pool Villa",
            "room_type": "Pool Villa",
            "check_in": d(7),
            "check_out": d(10),
            "nights": 3,
            "guests_count": 2,
            "price_per_night": 480,
            "subtotal": 1440,
            "tax_amount": 172.8,
            "total_amount": 1612.8,
            "status": "confirmed",
            "special_requests": "Anniversary floral arrangement on arrival.",
            "booking_source": "web",
            "created_at": d(-3) + "T11:45:00Z",
            "updated_at": d(-3) + "T11:45:00Z",
        },
        {
            "booking_id": "BA-2026-1005",
            "user_id": "usr-guest-02",
            "guest_name": "Aarav Mehta",
            "guest_email": "aarav.mehta@example.com",
            "guest_phone": "+1-555-0192",
            "room_id": "rm-101",
            "room_number": "101",
            "room_name": "Botanical Deluxe King",
            "room_type": "Deluxe King",
            "check_in": d(-12),
            "check_out": d(-9),
            "nights": 3,
            "guests_count": 2,
            "price_per_night": 185,
            "subtotal": 555,
            "tax_amount": 66.6,
            "total_amount": 621.6,
            "status": "checked_out",
            "special_requests": "Early breakfast box on checkout morning.",
            "booking_source": "web",
            "created_at": d(-25) + "T13:10:00Z",
            "updated_at": d(-9) + "T11:02:00Z",
        },
        {
            "booking_id": "BA-2026-1006",
            "user_id": "usr-guest-03",
            "guest_name": "Claire Beaumont",
            "guest_email": "claire.beaumont@example.com",
            "guest_phone": "+1-555-0177",
            "room_id": "rm-501",
            "room_number": "501",
            "room_name": "Aurelia Presidential Penthouse",
            "room_type": "Presidential Penthouse",
            "check_in": d(-20),
            "check_out": d(-18),
            "nights": 2,
            "guests_count": 4,
            "price_per_night": 860,
            "subtotal": 1720,
            "tax_amount": 206.4,
            "total_amount": 1926.4,
            "status": "checked_out",
            "special_requests": "Private chef dinner setup on sunset terrace.",
            "booking_source": "walk_in",
            "created_at": d(-22) + "T16:00:00Z",
            "updated_at": d(-18) + "T11:15:00Z",
        },
        {
            "booking_id": "BA-2026-1007",
            "user_id": "usr-guest-01",
            "guest_name": "Sophia Mercer",
            "guest_email": "guest@blissfulabodes.com",
            "guest_phone": "+1-555-0148",
            "room_id": "rm-102",
            "room_number": "102",
            "room_name": "Sunlit Garden Twin",
            "room_type": "Garden Twin",
            "check_in": d(-6),
            "check_out": d(-4),
            "nights": 2,
            "guests_count": 3,
            "price_per_night": 215,
            "subtotal": 430,
            "tax_amount": 51.6,
            "total_amount": 481.6,
            "status": "cancelled",
            "special_requests": "Travel itinerary rescheduled.",
            "booking_source": "web",
            "created_at": d(-18) + "T08:40:00Z",
            "updated_at": d(-8) + "T10:20:00Z",
        },
    ]

    reviews = [
        {
            "review_id": "rev-001",
            "room_id": "rm-401",
            "user_id": "usr-guest-01",
            "guest_name": "Sophia Mercer",
            "rating": 5,
            "comment": (
                "The private plunge pool terrace feels completely secluded. Instant booking "
                "confirmation and effortless concierge service from arrival to checkout."
            ),
            "created_at": d(-15) + "T10:00:00Z",
        },
        {
            "review_id": "rev-002",
            "room_id": "rm-301",
            "user_id": "usr-guest-02",
            "guest_name": "Aarav Mehta",
            "rating": 5,
            "comment": (
                "Dusk skyline views from the living salon were unforgettable. Every detail—"
                "from quiet acoustics to warm brass lighting—felt thoughtfully curated."
            ),
            "created_at": d(-11) + "T14:20:00Z",
        },
        {
            "review_id": "rev-003",
            "room_id": "rm-501",
            "user_id": "usr-guest-03",
            "guest_name": "Claire Beaumont",
            "rating": 5,
            "comment": (
                "Hosted an intimate family celebration in the Aurelia Penthouse. Seamless "
                "check-in, impeccable housekeeping, and breathtaking sunset terrace."
            ),
            "created_at": d(-17) + "T18:10:00Z",
        },
        {
            "review_id": "rev-004",
            "room_id": "rm-101",
            "user_id": "usr-guest-02",
            "guest_name": "Aarav Mehta",
            "rating": 5,
            "comment": (
                "Spotless garden room with genuinely restorative beds and the best morning "
                "espresso bar we have experienced at a boutique property."
            ),
            "created_at": d(-8) + "T09:30:00Z",
        },
        {
            "review_id": "rev-005",
            "room_id": "rm-102",
            "user_id": "usr-guest-01",
            "guest_name": "Sophia Mercer",
            "rating": 4,
            "comment": (
                "Bright, spacious twin queen layout perfect for family stays. Lovely garden "
                "light and responsive front-desk team."
            ),
            "created_at": d(-21) + "T16:45:00Z",
        },
    ]

    notifications = [
        {
            "notification_id": "sns-sim-9001",
            "event_type": "BOOKING_CONFIRMED",
            "channel": "SIMULATED_SNS",
            "subject": "Blissful Abodes Booking Confirmed: BA-2026-1004",
            "message": (
                "Dear Sophia Mercer, your reservation for Serenity Plunge Pool Villa (Room 401) "
                f"from {d(7)} to {d(10)} is confirmed. Total: $1,612.80."
            ),
            "recipient": "guest@blissfulabodes.com",
            "booking_id": "BA-2026-1004",
            "topic_arn": SNS_TOPIC_ARN or "local-demo://blissful-abodes-booking-alerts",
            "status": "SIMULATED",
            "created_at": d(-3) + "T11:45:02Z",
        },
        {
            "notification_id": "sns-sim-9002",
            "event_type": "CHECK_IN_ALERT",
            "channel": "SIMULATED_SNS",
            "subject": "Guest Checked In: BA-2026-1001 (Room 301)",
            "message": (
                "Sophia Mercer has checked into Skyline Executive Suite (Room 301). "
                "Live room status updated to OCCUPIED."
            ),
            "recipient": "guest@blissfulabodes.com",
            "booking_id": "BA-2026-1001",
            "topic_arn": SNS_TOPIC_ARN or "local-demo://blissful-abodes-booking-alerts",
            "status": "SIMULATED",
            "created_at": d(-1) + "T15:05:01Z",
        },
        {
            "notification_id": "sns-sim-9003",
            "event_type": "BOOKING_CANCELLED",
            "channel": "SIMULATED_SNS",
            "subject": "Booking Cancelled: BA-2026-1007",
            "message": (
                "Reservation BA-2026-1007 for Sunlit Garden Twin (Room 102) has been cancelled. "
                "Room inventory released immediately."
            ),
            "recipient": "guest@blissfulabodes.com",
            "booking_id": "BA-2026-1007",
            "topic_arn": SNS_TOPIC_ARN or "local-demo://blissful-abodes-booking-alerts",
            "status": "SIMULATED",
            "created_at": d(-8) + "T10:20:03Z",
        },
        {
            "notification_id": "sns-sim-9004",
            "event_type": "BOOKING_CONFIRMED",
            "channel": "SIMULATED_SNS",
            "subject": "Blissful Abodes Booking Confirmed: BA-2026-1003",
            "message": (
                "Dear Claire Beaumont, your reservation for Horizon Deluxe King (Room 502) "
                f"from {d(0)} to {d(3)} is confirmed. Total: $756.00."
            ),
            "recipient": "claire.beaumont@example.com",
            "booking_id": "BA-2026-1003",
            "topic_arn": SNS_TOPIC_ARN or "local-demo://blissful-abodes-booking-alerts",
            "status": "SIMULATED",
            "created_at": d(-5) + "T18:20:02Z",
        },
    ]

    return {
        "meta": {
            "app": "Blissful Abodes Hotel Booking System",
            "schema_version": 1,
            "seeded_at": utc_now_iso(),
        },
        "users": users,
        "rooms": rooms,
        "bookings": bookings,
        "reviews": reviews,
        "notifications": notifications,
    }


# ---------------------------------------------------------------------------
# 4. DATABASE LAYER (AMAZON DYNAMODB + PERSISTENT LOCAL JSON DEMO STORE)
# ---------------------------------------------------------------------------


class DatabaseError(Exception):
    """Unified application error for database failures."""

    def __init__(self, message: str, status_code: int = 500, code: str = "DB_ERROR") -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


class BlissfulAbodesDB:
    """
    Unified persistence layer supporting:
      - AWS Mode: Amazon DynamoDB via Boto3 default credential provider chain (IAM Role / Instance Profile).
      - Local Demo Mode: Persistent thread-safe JSON store at instance/demo_data.json.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.mode = "local"
        self.aws_status = "Local Demo Mode (instance/demo_data.json)"
        self.aws_error: str | None = None
        self._boto_session = None
        self._dynamodb = None
        self._tables: dict[str, Any] = {}
        self._ensure_local_store()
        self._initialize_backend()

    def _initialize_backend(self) -> None:
        if APP_MODE_REQUESTED == "local":
            self.mode = "local"
            self.aws_status = "Local Demo Mode (APP_MODE=local)"
            logger.info("Running in LOCAL DEMO MODE (explicitly configured via APP_MODE=local).")
            return

        if not BOTO3_AVAILABLE:
            self.mode = "local"
            self.aws_status = "Local Demo Mode (boto3 not installed)"
            self.aws_error = "boto3 package is unavailable."
            logger.warning("boto3 not installed; falling back to local demo mode.")
            return

        # In auto mode, only probe AWS when explicitly configured via env or EC2 metadata hint
        should_probe = APP_MODE_REQUESTED == "aws" or bool(
            os.environ.get("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI")
            or os.environ.get("AWS_EXECUTION_ENV")
            or os.environ.get("AWS_ROLE_ARN")
            or os.environ.get("FORCE_AWS_PROBE", "").lower() == "true"
        )
        if not should_probe:
            self.mode = "local"
            self.aws_status = (
                "Local Demo Mode (no AWS runtime profile detected; set APP_MODE=aws on EC2)"
            )
            logger.info(
                "No EC2/IAM runtime detected in APP_MODE=auto. Starting cleanly in LOCAL DEMO MODE."
            )
            return

        try:
            boto_cfg = BotoConfig(
                region_name=AWS_REGION,
                connect_timeout=3,
                read_timeout=5,
                retries={"max_attempts": 2, "mode": "standard"},
            )
            # Strict security: default credential provider chain ONLY (no hardcoded keys!)
            self._boto_session = boto3.session.Session(region_name=AWS_REGION)
            self._dynamodb = self._boto_session.resource("dynamodb", config=boto_cfg)

            for alias, table_name in TABLE_CONFIG.items():
                tbl = self._dynamodb.Table(table_name)
                tbl.load()  # Verifies table existence and IAM DescribeTable permission
                self._tables[alias] = tbl

            self.mode = "aws"
            self.aws_status = f"AWS Connected (DynamoDB in {AWS_REGION} via IAM chain)"
            self.aws_error = None
            logger.info("Connected to Amazon DynamoDB tables in region %s.", AWS_REGION)
        except (NoCredentialsError, PartialCredentialsError) as exc:
            self.aws_error = f"AWS credentials not available via default chain: {exc}"
            if APP_MODE_REQUESTED == "aws":
                logger.error("APP_MODE=aws requested, but %s", self.aws_error)
            self.mode = "local"
            self.aws_status = "Local Demo Mode (IAM credentials unavailable; fallback active)"
        except ClientError as exc:
            err_code = exc.response.get("Error", {}).get("Code", "ClientError")
            err_msg = exc.response.get("Error", {}).get("Message", str(exc))
            self.aws_error = f"{err_code}: {err_msg}"
            logger.warning("DynamoDB connection failed (%s); falling back to local demo mode.", err_code)
            self.mode = "local"
            self.aws_status = f"Local Demo Mode (DynamoDB fallback: {err_code})"
        except (EndpointConnectionError, BotoCoreError, Exception) as exc:
            self.aws_error = str(exc)
            logger.warning("AWS probe failed (%s); falling back to local demo mode.", exc)
            self.mode = "local"
            self.aws_status = "Local Demo Mode (AWS endpoint unreachable; fallback active)"

    def _ensure_local_store(self) -> None:
        with self._lock:
            if not DEMO_DATA_PATH.exists():
                seed = build_seed_data()
                self._write_local_unlocked(seed)
                logger.info("Seeded local demo database at %s", DEMO_DATA_PATH)
            else:
                try:
                    data = json.loads(DEMO_DATA_PATH.read_text(encoding="utf-8"))
                    required_keys = {"users", "rooms", "bookings", "reviews", "notifications"}
                    if not required_keys.issubset(data.keys()):
                        raise ValueError("Missing collection keys in demo_data.json")
                except Exception as exc:
                    logger.warning("Corrupt demo_data.json (%s); rebuilding seed data.", exc)
                    self._write_local_unlocked(build_seed_data())

    def _read_local_unlocked(self) -> dict[str, Any]:
        return json.loads(DEMO_DATA_PATH.read_text(encoding="utf-8"))

    def _write_local_unlocked(self, data: dict[str, Any]) -> None:
        tmp_path = DEMO_DATA_PATH.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp_path.replace(DEMO_DATA_PATH)

    def _handle_dynamo_error(self, exc: Exception, operation: str, target: str) -> None:
        if isinstance(exc, ClientError):
            code = exc.response.get("Error", {}).get("Code", "ClientError")
            msg = exc.response.get("Error", {}).get("Message", "DynamoDB operation failed.")
            if code in {"AccessDeniedException", "UnrecognizedClientException"}:
                raise DatabaseError(
                    f"AWS IAM permission denied for {operation} on {target}: {msg}",
                    status_code=403,
                    code=code,
                )
            if code == "ConditionalCheckFailedException":
                raise DatabaseError(
                    "Record conflict detected (item already exists or state changed).",
                    status_code=409,
                    code=code,
                )
            if code == "ResourceNotFoundException":
                raise DatabaseError(
                    f"DynamoDB table '{target}' not found.",
                    status_code=503,
                    code=code,
                )
            raise DatabaseError(f"DynamoDB {code}: {msg}", status_code=502, code=code)
        raise DatabaseError(f"Database error during {operation}: {exc}", status_code=500)

    def _scan_all_dynamo(self, table_alias: str) -> list[dict[str, Any]]:
        table = self._tables[table_alias]
        items: list[dict[str, Any]] = []
        response = table.scan()
        items.extend(response.get("Items", []))
        while "LastEvaluatedKey" in response:
            response = table.scan(ExclusiveStartKey=response["LastEvaluatedKey"])
            items.extend(response.get("Items", []))
        return [from_decimal(i) for i in items]

    def _timed(
        self,
        operation: str,
        target: str,
        fn: Callable[[], Any],
    ) -> Any:
        service = "dynamodb" if self.mode == "aws" else "local_json"
        start = time.perf_counter()
        try:
            result = fn()
            elapsed = (time.perf_counter() - start) * 1000.0
            telemetry.record(service, operation, target, elapsed, success=True)
            return result
        except Exception as exc:
            elapsed = (time.perf_counter() - start) * 1000.0
            telemetry.record(service, operation, target, elapsed, success=False, detail=str(exc))
            raise

    # --- ROOMS CRUD ---

    def list_rooms(self) -> list[dict[str, Any]]:
        def _op() -> list[dict[str, Any]]:
            if self.mode == "aws":
                try:
                    items = self._scan_all_dynamo("rooms")
                except Exception as exc:
                    self._handle_dynamo_error(exc, "scan", TABLE_CONFIG["rooms"])
            else:
                with self._lock:
                    items = copy.deepcopy(self._read_local_unlocked().get("rooms", []))
            items.sort(key=lambda r: (safe_int(r.get("floor"), 0), str(r.get("room_number", ""))))
            return items

        return self._timed("list_rooms", TABLE_CONFIG["rooms"], _op)

    def get_room(self, room_id: str) -> dict[str, Any] | None:
        def _op() -> dict[str, Any] | None:
            if self.mode == "aws":
                try:
                    resp = self._tables["rooms"].get_item(Key={"room_id": room_id})
                    item = resp.get("Item")
                    return from_decimal(item) if item else None
                except Exception as exc:
                    self._handle_dynamo_error(exc, "get_item", TABLE_CONFIG["rooms"])
            else:
                with self._lock:
                    for room in self._read_local_unlocked().get("rooms", []):
                        if room.get("room_id") == room_id:
                            return copy.deepcopy(room)
                    return None

        return self._timed("get_room", TABLE_CONFIG["rooms"], _op)

    def create_room(self, room: dict[str, Any]) -> dict[str, Any]:
        def _op() -> dict[str, Any]:
            if self.mode == "aws":
                try:
                    self._tables["rooms"].put_item(
                        Item=to_decimal(room),
                        ConditionExpression="attribute_not_exists(room_id)",
                    )
                except Exception as exc:
                    self._handle_dynamo_error(exc, "put_item", TABLE_CONFIG["rooms"])
            else:
                with self._lock:
                    data = self._read_local_unlocked()
                    if any(r.get("room_id") == room["room_id"] for r in data["rooms"]):
                        raise DatabaseError("Room ID already exists.", 409, "CONFLICT")
                    if any(str(r.get("room_number")) == str(room["room_number"]) for r in data["rooms"]):
                        raise DatabaseError("Room number already exists.", 409, "CONFLICT")
                    data["rooms"].append(copy.deepcopy(room))
                    self._write_local_unlocked(data)
            return room

        return self._timed("create_room", TABLE_CONFIG["rooms"], _op)

    def update_room(self, room_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        def _op() -> dict[str, Any]:
            updates_copy = dict(updates)
            updates_copy["updated_at"] = utc_now_iso()
            if self.mode == "aws":
                existing = self.get_room(room_id)
                if not existing:
                    raise DatabaseError("Room not found.", 404, "NOT_FOUND")
                existing.update(updates_copy)
                try:
                    self._tables["rooms"].put_item(Item=to_decimal(existing))
                except Exception as exc:
                    self._handle_dynamo_error(exc, "update_item", TABLE_CONFIG["rooms"])
                return existing
            else:
                with self._lock:
                    data = self._read_local_unlocked()
                    for idx, room in enumerate(data["rooms"]):
                        if room.get("room_id") == room_id:
                            if "room_number" in updates_copy:
                                new_num = str(updates_copy["room_number"])
                                if any(
                                    r.get("room_id") != room_id and str(r.get("room_number")) == new_num
                                    for r in data["rooms"]
                                ):
                                    raise DatabaseError("Room number already in use.", 409, "CONFLICT")
                            updated = {**room, **updates_copy}
                            data["rooms"][idx] = updated
                            self._write_local_unlocked(data)
                            return copy.deepcopy(updated)
                    raise DatabaseError("Room not found.", 404, "NOT_FOUND")

        return self._timed("update_room", TABLE_CONFIG["rooms"], _op)

    def delete_room(self, room_id: str) -> bool:
        def _op() -> bool:
            if self.mode == "aws":
                try:
                    self._tables["rooms"].delete_item(
                        Key={"room_id": room_id},
                        ConditionExpression="attribute_exists(room_id)",
                    )
                    return True
                except Exception as exc:
                    self._handle_dynamo_error(exc, "delete_item", TABLE_CONFIG["rooms"])
            else:
                with self._lock:
                    data = self._read_local_unlocked()
                    orig_len = len(data["rooms"])
                    data["rooms"] = [r for r in data["rooms"] if r.get("room_id") != room_id]
                    if len(data["rooms"]) == orig_len:
                        raise DatabaseError("Room not found.", 404, "NOT_FOUND")
                    self._write_local_unlocked(data)
                    return True

        return self._timed("delete_room", TABLE_CONFIG["rooms"], _op)

    # --- USERS CRUD & RBAC ---

    def list_users(self) -> list[dict[str, Any]]:
        def _op() -> list[dict[str, Any]]:
            if self.mode == "aws":
                try:
                    items = self._scan_all_dynamo("users")
                except Exception as exc:
                    self._handle_dynamo_error(exc, "scan", TABLE_CONFIG["users"])
            else:
                with self._lock:
                    items = copy.deepcopy(self._read_local_unlocked().get("users", []))
            items.sort(key=lambda u: str(u.get("created_at", "")), reverse=True)
            return items

        return self._timed("list_users", TABLE_CONFIG["users"], _op)

    def get_user(self, user_id: str) -> dict[str, Any] | None:
        def _op() -> dict[str, Any] | None:
            if self.mode == "aws":
                try:
                    resp = self._tables["users"].get_item(Key={"user_id": user_id})
                    item = resp.get("Item")
                    return from_decimal(item) if item else None
                except Exception as exc:
                    self._handle_dynamo_error(exc, "get_item", TABLE_CONFIG["users"])
            else:
                with self._lock:
                    for user in self._read_local_unlocked().get("users", []):
                        if user.get("user_id") == user_id:
                            return copy.deepcopy(user)
                    return None

        return self._timed("get_user", TABLE_CONFIG["users"], _op)

    def get_user_by_email(self, email: str) -> dict[str, Any] | None:
        normalized = email.strip().lower()

        def _op() -> dict[str, Any] | None:
            if self.mode == "aws":
                try:
                    # Prefer GSI email-index when available; gracefully fall back to filtered scan
                    try:
                        resp = self._tables["users"].query(
                            IndexName="email-index",
                            KeyConditionExpression=Key("email").eq(normalized),
                            Limit=1,
                        )
                        items = resp.get("Items", [])
                    except ClientError:
                        resp = self._tables["users"].scan(
                            FilterExpression=Attr("email").eq(normalized)
                        )
                        items = resp.get("Items", [])
                    return from_decimal(items[0]) if items else None
                except Exception as exc:
                    self._handle_dynamo_error(exc, "query_by_email", TABLE_CONFIG["users"])
            else:
                with self._lock:
                    for user in self._read_local_unlocked().get("users", []):
                        if str(user.get("email", "")).strip().lower() == normalized:
                            return copy.deepcopy(user)
                    return None

        return self._timed("get_user_by_email", TABLE_CONFIG["users"], _op)

    def create_user(self, user: dict[str, Any]) -> dict[str, Any]:
        def _op() -> dict[str, Any]:
            if self.mode == "aws":
                try:
                    self._tables["users"].put_item(
                        Item=to_decimal(user),
                        ConditionExpression="attribute_not_exists(user_id)",
                    )
                except Exception as exc:
                    self._handle_dynamo_error(exc, "put_item", TABLE_CONFIG["users"])
            else:
                with self._lock:
                    data = self._read_local_unlocked()
                    email_norm = user["email"].strip().lower()
                    if any(u.get("email", "").strip().lower() == email_norm for u in data["users"]):
                        raise DatabaseError("An account with this email already exists.", 409, "CONFLICT")
                    data["users"].append(copy.deepcopy(user))
                    self._write_local_unlocked(data)
            return user

        return self._timed("create_user", TABLE_CONFIG["users"], _op)

    def update_user(self, user_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        def _op() -> dict[str, Any]:
            if self.mode == "aws":
                existing = self.get_user(user_id)
                if not existing:
                    raise DatabaseError("User not found.", 404, "NOT_FOUND")
                existing.update(updates)
                try:
                    self._tables["users"].put_item(Item=to_decimal(existing))
                except Exception as exc:
                    self._handle_dynamo_error(exc, "update_item", TABLE_CONFIG["users"])
                return existing
            else:
                with self._lock:
                    data = self._read_local_unlocked()
                    for idx, user in enumerate(data["users"]):
                        if user.get("user_id") == user_id:
                            updated = {**user, **updates}
                            data["users"][idx] = updated
                            self._write_local_unlocked(data)
                            return copy.deepcopy(updated)
                    raise DatabaseError("User not found.", 404, "NOT_FOUND")

        return self._timed("update_user", TABLE_CONFIG["users"], _op)

    # --- BOOKINGS CRUD ---

    def list_bookings(self, user_id: str | None = None, room_id: str | None = None) -> list[dict[str, Any]]:
        def _op() -> list[dict[str, Any]]:
            if self.mode == "aws":
                try:
                    if user_id:
                        try:
                            resp = self._tables["bookings"].query(
                                IndexName="user_id-index",
                                KeyConditionExpression=Key("user_id").eq(user_id),
                            )
                            items = [from_decimal(i) for i in resp.get("Items", [])]
                        except ClientError:
                            items = [
                                b for b in self._scan_all_dynamo("bookings") if b.get("user_id") == user_id
                            ]
                    elif room_id:
                        try:
                            resp = self._tables["bookings"].query(
                                IndexName="room_id-index",
                                KeyConditionExpression=Key("room_id").eq(room_id),
                            )
                            items = [from_decimal(i) for i in resp.get("Items", [])]
                        except ClientError:
                            items = [
                                b for b in self._scan_all_dynamo("bookings") if b.get("room_id") == room_id
                            ]
                    else:
                        items = self._scan_all_dynamo("bookings")
                except Exception as exc:
                    self._handle_dynamo_error(exc, "query_bookings", TABLE_CONFIG["bookings"])
            else:
                with self._lock:
                    items = copy.deepcopy(self._read_local_unlocked().get("bookings", []))
                    if user_id:
                        items = [b for b in items if b.get("user_id") == user_id]
                    if room_id:
                        items = [b for b in items if b.get("room_id") == room_id]
            items.sort(key=lambda b: str(b.get("created_at", "")), reverse=True)
            return items

        return self._timed("list_bookings", TABLE_CONFIG["bookings"], _op)

    def get_booking(self, booking_id: str) -> dict[str, Any] | None:
        def _op() -> dict[str, Any] | None:
            if self.mode == "aws":
                try:
                    resp = self._tables["bookings"].get_item(Key={"booking_id": booking_id})
                    item = resp.get("Item")
                    return from_decimal(item) if item else None
                except Exception as exc:
                    self._handle_dynamo_error(exc, "get_item", TABLE_CONFIG["bookings"])
            else:
                with self._lock:
                    for b in self._read_local_unlocked().get("bookings", []):
                        if b.get("booking_id") == booking_id:
                            return copy.deepcopy(b)
                    return None

        return self._timed("get_booking", TABLE_CONFIG["bookings"], _op)

    def create_booking(self, booking: dict[str, Any]) -> dict[str, Any]:
        def _op() -> dict[str, Any]:
            if self.mode == "aws":
                try:
                    self._tables["bookings"].put_item(
                        Item=to_decimal(booking),
                        ConditionExpression="attribute_not_exists(booking_id)",
                    )
                except Exception as exc:
                    self._handle_dynamo_error(exc, "put_item", TABLE_CONFIG["bookings"])
            else:
                with self._lock:
                    data = self._read_local_unlocked()
                    # Re-check overlap inside lock to guarantee atomic overbooking prevention
                    for existing in data["bookings"]:
                        if (
                            existing.get("room_id") == booking["room_id"]
                            and existing.get("status") in ACTIVE_BOOKING_STATUSES
                            and dates_overlap(
                                booking["check_in"],
                                booking["check_out"],
                                existing["check_in"],
                                existing["check_out"],
                            )
                        ):
                            raise DatabaseError(
                                "This room is already booked for the selected dates.",
                                status_code=409,
                                code="OVERBOOKING_PREVENTED",
                            )
                    data["bookings"].append(copy.deepcopy(booking))
                    self._write_local_unlocked(data)
            return booking

        return self._timed("create_booking", TABLE_CONFIG["bookings"], _op)

    def update_booking(self, booking_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        def _op() -> dict[str, Any]:
            updates_copy = dict(updates)
            updates_copy["updated_at"] = utc_now_iso()
            if self.mode == "aws":
                existing = self.get_booking(booking_id)
                if not existing:
                    raise DatabaseError("Booking not found.", 404, "NOT_FOUND")
                existing.update(updates_copy)
                try:
                    self._tables["bookings"].put_item(Item=to_decimal(existing))
                except Exception as exc:
                    self._handle_dynamo_error(exc, "update_item", TABLE_CONFIG["bookings"])
                return existing
            else:
                with self._lock:
                    data = self._read_local_unlocked()
                    for idx, b in enumerate(data["bookings"]):
                        if b.get("booking_id") == booking_id:
                            updated = {**b, **updates_copy}
                            data["bookings"][idx] = updated
                            self._write_local_unlocked(data)
                            return copy.deepcopy(updated)
                    raise DatabaseError("Booking not found.", 404, "NOT_FOUND")

        return self._timed("update_booking", TABLE_CONFIG["bookings"], _op)

    def delete_booking(self, booking_id: str) -> bool:
        def _op() -> bool:
            if self.mode == "aws":
                try:
                    self._tables["bookings"].delete_item(
                        Key={"booking_id": booking_id},
                        ConditionExpression="attribute_exists(booking_id)",
                    )
                    return True
                except Exception as exc:
                    self._handle_dynamo_error(exc, "delete_item", TABLE_CONFIG["bookings"])
            else:
                with self._lock:
                    data = self._read_local_unlocked()
                    orig_len = len(data["bookings"])
                    data["bookings"] = [b for b in data["bookings"] if b.get("booking_id") != booking_id]
                    if len(data["bookings"]) == orig_len:
                        raise DatabaseError("Booking not found.", 404, "NOT_FOUND")
                    self._write_local_unlocked(data)
                    return True

        return self._timed("delete_booking", TABLE_CONFIG["bookings"], _op)

    # --- REVIEWS ---

    def list_reviews(self, room_id: str | None = None) -> list[dict[str, Any]]:
        def _op() -> list[dict[str, Any]]:
            if self.mode == "aws":
                try:
                    if room_id:
                        resp = self._tables["reviews"].query(
                            KeyConditionExpression=Key("room_id").eq(room_id)
                        )
                        items = [from_decimal(i) for i in resp.get("Items", [])]
                    else:
                        items = self._scan_all_dynamo("reviews")
                except Exception as exc:
                    self._handle_dynamo_error(exc, "query_reviews", TABLE_CONFIG["reviews"])
            else:
                with self._lock:
                    items = copy.deepcopy(self._read_local_unlocked().get("reviews", []))
                    if room_id:
                        items = [r for r in items if r.get("room_id") == room_id]
            items.sort(key=lambda r: str(r.get("created_at", "")), reverse=True)
            return items

        return self._timed("list_reviews", TABLE_CONFIG["reviews"], _op)

    def create_review(self, review: dict[str, Any]) -> dict[str, Any]:
        def _op() -> dict[str, Any]:
            if self.mode == "aws":
                try:
                    self._tables["reviews"].put_item(Item=to_decimal(review))
                except Exception as exc:
                    self._handle_dynamo_error(exc, "put_item", TABLE_CONFIG["reviews"])
            else:
                with self._lock:
                    data = self._read_local_unlocked()
                    data["reviews"].append(copy.deepcopy(review))
                    self._write_local_unlocked(data)
            return review

        return self._timed("create_review", TABLE_CONFIG["reviews"], _op)

    # --- NOTIFICATIONS LOG ---

    def list_notifications(self, booking_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        def _op() -> list[dict[str, Any]]:
            if self.mode == "aws":
                try:
                    items = self._scan_all_dynamo("notifications")
                    if booking_id:
                        items = [n for n in items if n.get("booking_id") == booking_id]
                except Exception as exc:
                    self._handle_dynamo_error(exc, "scan", TABLE_CONFIG["notifications"])
            else:
                with self._lock:
                    items = copy.deepcopy(self._read_local_unlocked().get("notifications", []))
                    if booking_id:
                        items = [n for n in items if n.get("booking_id") == booking_id]
            items.sort(key=lambda n: str(n.get("created_at", "")), reverse=True)
            return items[:limit]

        return self._timed("list_notifications", TABLE_CONFIG["notifications"], _op)

    def save_notification(self, notification: dict[str, Any]) -> dict[str, Any]:
        def _op() -> dict[str, Any]:
            if self.mode == "aws":
                try:
                    self._tables["notifications"].put_item(Item=to_decimal(notification))
                except Exception as exc:
                    logger.warning("Failed to persist SNS notification record to DynamoDB: %s", exc)
            else:
                with self._lock:
                    data = self._read_local_unlocked()
                    data["notifications"].append(copy.deepcopy(notification))
                    # Keep local log bounded cleanly
                    if len(data["notifications"]) > 300:
                        data["notifications"] = data["notifications"][-300:]
                    self._write_local_unlocked(data)
            return notification

        return self._timed("save_notification", TABLE_CONFIG["notifications"], _op)


# ---------------------------------------------------------------------------
# 5. SNS NOTIFICATION LAYER (AMAZON SNS + LOCAL SIMULATION GATEWAY)
# ---------------------------------------------------------------------------


class SNSNotifier:
    """Publishes booking, check-in, check-out, cancellation, and admin alerts via Amazon SNS."""

    def __init__(self, database: BlissfulAbodesDB) -> None:
        self.db = database
        self.topic_arn = SNS_TOPIC_ARN
        self._client = None
        self.mode = "simulated"
        self.status = "Local SNS Simulation Gateway"
        self._init_client()

    def _init_client(self) -> None:
        if self.db.mode == "aws" and self.topic_arn and BOTO3_AVAILABLE:
            try:
                boto_cfg = BotoConfig(
                    region_name=AWS_REGION,
                    connect_timeout=3,
                    read_timeout=5,
                    retries={"max_attempts": 2, "mode": "standard"},
                )
                session_obj = self.db._boto_session or boto3.session.Session(region_name=AWS_REGION)
                self._client = session_obj.client("sns", config=boto_cfg)
                self.mode = "aws"
                self.status = f"Amazon SNS Connected ({self.topic_arn.split(':')[-1]})"
            except Exception as exc:
                self.mode = "simulated"
                self.status = f"Local SNS Simulation (init fallback: {exc})"
                logger.warning("Could not initialize SNS client: %s", exc)
        elif self.topic_arn and self.db.mode == "local":
            self.mode = "simulated"
            self.status = "Local SNS Simulation (Topic ARN configured; running locally)"
        else:
            self.mode = "simulated"
            self.status = "Local SNS Simulation Gateway (no SNS_TOPIC_ARN set)"

    def publish(
        self,
        event_type: str,
        subject: str,
        message: str,
        recipient: str = "all-subscribers",
        booking_id: str | None = None,
    ) -> dict[str, Any]:
        start = time.perf_counter()
        notif_id = f"sns-{uuid.uuid4().hex[:12]}"
        created_at = utc_now_iso()
        channel = "AMAZON_SNS" if self.mode == "aws" else "SIMULATED_SNS"
        status = "SENT"
        error_detail = ""
        provider_message_id = notif_id

        if self.mode == "aws" and self._client and self.topic_arn:
            try:
                attrs = {
                    "event_type": {"DataType": "String", "StringValue": event_type},
                    "recipient": {"DataType": "String", "StringValue": recipient or "system"},
                }
                if booking_id:
                    attrs["booking_id"] = {"DataType": "String", "StringValue": booking_id}
                resp = self._client.publish(
                    TopicArn=self.topic_arn,
                    Subject=subject[:100],
                    Message=message,
                    MessageAttributes=attrs,
                )
                provider_message_id = resp.get("MessageId", notif_id)
                status = "DELIVERED"
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code", "ClientError")
                error_detail = exc.response.get("Error", {}).get("Message", str(exc))
                status = f"FAILED ({code})"
                logger.error("SNS publish error [%s]: %s", code, error_detail)
            except Exception as exc:
                error_detail = str(exc)
                status = "FAILED"
                logger.error("SNS publish unexpected failure: %s", exc)
        else:
            status = "SIMULATED"
            logger.info(
                "[SNS SIMULATED] Event=%s | Recipient=%s | Booking=%s | Subject=%s | Message=%s",
                event_type,
                recipient,
                booking_id or "-",
                subject,
                message,
            )

        elapsed = (time.perf_counter() - start) * 1000.0
        telemetry.record(
            "sns" if self.mode == "aws" else "sns_sim",
            "publish",
            event_type,
            elapsed,
            success=not status.startswith("FAILED"),
            detail=error_detail,
        )

        record = {
            "notification_id": provider_message_id,
            "event_type": event_type,
            "channel": channel,
            "subject": subject,
            "message": message,
            "recipient": recipient,
            "booking_id": booking_id or "",
            "topic_arn": self.topic_arn or "local-demo://blissful-abodes-booking-alerts",
            "status": status,
            "error": error_detail,
            "created_at": created_at,
        }
        self.db.save_notification(record)
        return record


# Initialize singleton services
db = BlissfulAbodesDB()
notifier = SNSNotifier(db)


# ---------------------------------------------------------------------------
# 6. AUTHENTICATION, RBAC & BUSINESS LOGIC HELPERS
# ---------------------------------------------------------------------------


def sanitize_user(user: dict[str, Any] | None) -> dict[str, Any] | None:
    if not user:
        return None
    clean = dict(user)
    clean.pop("password_hash", None)
    return clean


def current_user() -> dict[str, Any] | None:
    if hasattr(g, "_current_user"):
        return g._current_user
    uid = session.get("user_id")
    if not uid:
        g._current_user = None
        return None
    user = db.get_user(uid)
    if not user or user.get("status", "active") != "active":
        session.clear()
        g._current_user = None
        return None
    g._current_user = user
    return user


@app.context_processor
def inject_template_globals() -> dict[str, Any]:
    user = current_user()
    return {
        "current_user": sanitize_user(user),
        "app_mode": db.mode,
        "app_mode_label": "AWS Connected" if db.mode == "aws" else "Local Demo Mode",
        "aws_region": AWS_REGION,
        "room_types": ROOM_TYPES,
        "today_date": today_iso(),
        "tomorrow_date": (dt.date.today() + dt.timedelta(days=1)).isoformat(),
        "sns_mode": notifier.mode,
    }


def _is_api_request() -> bool:
    return request.path.startswith("/api/") or request.accept_mimetypes.best == "application/json"


def login_required(fn: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if not current_user():
            if _is_api_request():
                return jsonify({"error": "Authentication required. Please sign in."}), 401
            return redirect(url_for("login_page", next=request.path))
        return fn(*args, **kwargs)

    return wrapper


def role_required(*roles: str) -> Callable[..., Any]:
    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            user = current_user()
            if not user:
                if _is_api_request():
                    return jsonify({"error": "Authentication required. Please sign in."}), 401
                return redirect(url_for("login_page", next=request.path))
            if user.get("role") not in roles:
                if _is_api_request():
                    return (
                        jsonify(
                            {
                                "error": "Access denied. Insufficient role privileges.",
                                "required_roles": list(roles),
                                "your_role": user.get("role"),
                            }
                        ),
                        403,
                    )
                abort(403)
            return fn(*args, **kwargs)

        return wrapper

    return decorator


def parse_iso_date(value: str | None) -> dt.date | None:
    if not value:
        return None
    try:
        return dt.date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        return None


def dates_overlap(start_a: str, end_a: str, start_b: str, end_b: str) -> bool:
    """Return True if date ranges [start_a, end_a) and [start_b, end_b) intersect."""
    return start_a < end_b and end_a > start_b


def compute_pricing(price_per_night: float, check_in: dt.date, check_out: dt.date) -> dict[str, Any]:
    nights = (check_out - check_in).days
    rate = Decimal(str(round(float(price_per_night), 2)))
    subtotal = (rate * nights).quantize(Decimal("0.01"))
    tax_amount = (subtotal * TAX_RATE).quantize(Decimal("0.01"))
    total_amount = (subtotal + tax_amount).quantize(Decimal("0.01"))
    return {
        "nights": nights,
        "price_per_night": float(rate),
        "subtotal": float(subtotal),
        "tax_rate": float(TAX_RATE),
        "tax_amount": float(tax_amount),
        "total_amount": float(total_amount),
    }


def is_room_available_for_dates(
    room: dict[str, Any],
    check_in: str,
    check_out: str,
    bookings: list[dict[str, Any]] | None = None,
    ignore_booking_id: str | None = None,
) -> tuple[bool, str]:
    if room.get("status") == "maintenance":
        return False, "Room is currently under maintenance."
    all_bookings = bookings if bookings is not None else db.list_bookings(room_id=room["room_id"])
    for b in all_bookings:
        if ignore_booking_id and b.get("booking_id") == ignore_booking_id:
            continue
        if b.get("room_id") != room["room_id"]:
            continue
        if b.get("status") in ACTIVE_BOOKING_STATUSES and dates_overlap(
            check_in, check_out, b["check_in"], b["check_out"]
        ):
            return False, f"Reserved from {b['check_in']} to {b['check_out']}."
    return True, "Available for selected dates."


def enrich_room(
    room: dict[str, Any],
    check_in: str | None = None,
    check_out: str | None = None,
    bookings: list[dict[str, Any]] | None = None,
    reviews: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    out = dict(room)
    if check_in and check_out:
        avail, reason = is_room_available_for_dates(room, check_in, check_out, bookings=bookings)
        out["available_for_dates"] = avail
        out["availability_note"] = reason
    else:
        avail = room.get("status") not in {"maintenance", "occupied"}
        out["available_for_dates"] = avail
        out["availability_note"] = (
            "Ready to book" if room.get("status") == "available" else f"Current status: {room.get('status', '').title()}"
        )

    if reviews is not None:
        rm_reviews = [r for r in reviews if r.get("room_id") == room.get("room_id")]
        out["review_count"] = len(rm_reviews)
        if rm_reviews:
            out["rating"] = round(sum(safe_float(r.get("rating"), 5) for r in rm_reviews) / len(rm_reviews), 1)
    return out


def compute_analytics() -> dict[str, Any]:
    rooms = db.list_rooms()
    bookings = db.list_bookings()
    users = db.list_users()
    notifications = db.list_notifications(limit=200)

    total_rooms = len(rooms)
    room_status_counts = {s: 0 for s in sorted(VALID_ROOM_STATUSES)}
    for r in rooms:
        st = r.get("status", "available")
        room_status_counts[st] = room_status_counts.get(st, 0) + 1

    occupied_count = room_status_counts.get("occupied", 0)
    reserved_count = room_status_counts.get("reserved", 0)
    maintenance_count = room_status_counts.get("maintenance", 0)
    sellable_rooms = max(1, total_rooms - maintenance_count)
    occupancy_rate = round((occupied_count / sellable_rooms) * 100, 1) if total_rooms else 0.0
    committed_rate = round(((occupied_count + reserved_count) / sellable_rooms) * 100, 1) if total_rooms else 0.0

    booking_status_counts = {s: 0 for s in sorted(VALID_BOOKING_STATUSES)}
    total_revenue = 0.0
    recognized_revenue = 0.0
    revenue_by_type: dict[str, float] = {rt: 0.0 for rt in ROOM_TYPES}
    bookings_by_type: dict[str, int] = {rt: 0 for rt in ROOM_TYPES}

    for b in bookings:
        st = b.get("status", "confirmed")
        booking_status_counts[st] = booking_status_counts.get(st, 0) + 1
        rt = b.get("room_type", "Other")
        amt = safe_float(b.get("total_amount"), 0.0)
        if st != "cancelled":
            total_revenue += amt
            revenue_by_type[rt] = round(revenue_by_type.get(rt, 0.0) + amt, 2)
            bookings_by_type[rt] = bookings_by_type.get(rt, 0) + 1
        if st in {"checked_in", "checked_out"}:
            recognized_revenue += amt

    non_cancelled = sum(1 for b in bookings if b.get("status") != "cancelled")
    avg_booking_value = round(total_revenue / non_cancelled, 2) if non_cancelled else 0.0

    roles_breakdown = {"guest": 0, "staff": 0, "admin": 0}
    for u in users:
        role = u.get("role", "guest")
        roles_breakdown[role] = roles_breakdown.get(role, 0) + 1

    today = today_iso()
    arrivals_today = sum(
        1 for b in bookings if b.get("check_in") == today and b.get("status") in {"confirmed", "checked_in"}
    )
    departures_today = sum(
        1 for b in bookings if b.get("check_out") == today and b.get("status") == "checked_in"
    )

    return {
        "total_rooms": total_rooms,
        "available_rooms": room_status_counts.get("available", 0),
        "occupied_rooms": occupied_count,
        "reserved_rooms": reserved_count,
        "cleaning_rooms": room_status_counts.get("cleaning", 0),
        "maintenance_rooms": maintenance_count,
        "occupancy_rate": occupancy_rate,
        "committed_rate": committed_rate,
        "arrivals_today": arrivals_today,
        "departures_today": departures_today,
        "total_bookings": len(bookings),
        "active_bookings": booking_status_counts.get("confirmed", 0) + booking_status_counts.get("checked_in", 0),
        "booking_status_counts": booking_status_counts,
        "room_status_counts": room_status_counts,
        "total_revenue": round(total_revenue, 2),
        "recognized_revenue": round(recognized_revenue, 2),
        "avg_booking_value": avg_booking_value,
        "revenue_by_type": revenue_by_type,
        "bookings_by_type": bookings_by_type,
        "total_users": len(users),
        "roles_breakdown": roles_breakdown,
        "notifications_count": len(notifications),
    }


def generate_booking_id() -> str:
    year = dt.date.today().year
    token = uuid.uuid4().hex[:5].upper()
    return f"BA-{year}-{token}"


def validate_room_payload(payload: dict[str, Any], is_update: bool = False) -> tuple[dict[str, Any], str | None]:
    cleaned: dict[str, Any] = {}
    if not is_update or "room_number" in payload:
        rn = str(payload.get("room_number", "")).strip()
        if not rn or len(rn) > 10:
            return {}, "Room number is required (max 10 characters)."
        cleaned["room_number"] = rn

    if not is_update or "name" in payload:
        name = str(payload.get("name", "")).strip()
        if len(name) < 3 or len(name) > 80:
            return {}, "Room name must be between 3 and 80 characters."
        cleaned["name"] = name

    if not is_update or "room_type" in payload:
        rt = str(payload.get("room_type", "")).strip()
        if rt not in ROOM_TYPES:
            return {}, f"Room type must be one of: {', '.join(ROOM_TYPES)}."
        cleaned["room_type"] = rt

    if not is_update or "floor" in payload:
        floor = safe_int(payload.get("floor"), -1)
        if floor < 1 or floor > 50:
            return {}, "Floor must be a number between 1 and 50."
        cleaned["floor"] = floor

    if not is_update or "capacity" in payload:
        cap = safe_int(payload.get("capacity"), -1)
        if cap < 1 or cap > 12:
            return {}, "Guest capacity must be between 1 and 12."
        cleaned["capacity"] = cap

    if not is_update or "price_per_night" in payload:
        price = safe_float(payload.get("price_per_night"), -1)
        if price < 20 or price > 25000:
            return {}, "Nightly rate must be between $20 and $25,000."
        cleaned["price_per_night"] = price

    if not is_update or "area_sqft" in payload:
        area = safe_int(payload.get("area_sqft"), 420)
        if area < 150 or area > 10000:
            return {}, "Area must be between 150 and 10,000 sq ft."
        cleaned["area_sqft"] = area

    if not is_update or "bed_type" in payload:
        cleaned["bed_type"] = str(payload.get("bed_type", "1 King Bed")).strip()[:50] or "1 King Bed"

    if not is_update or "status" in payload:
        st = str(payload.get("status", "available")).strip().lower()
        if st not in VALID_ROOM_STATUSES:
            return {}, f"Status must be one of: {', '.join(sorted(VALID_ROOM_STATUSES))}."
        cleaned["status"] = st

    if "image" in payload or not is_update:
        allowed_images = {
            "room-deluxe.svg",
            "room-twin.jpg",
            "room-suite.svg",
            "room-villa.svg",
            "room-penthouse.svg",
        }
        img = str(payload.get("image", "room-deluxe.svg")).strip()
        if img not in allowed_images:
            type_to_img = {
                "Deluxe King": "room-deluxe.svg",
                "Garden Twin": "room-twin.jpg",
                "Executive Suite": "room-suite.svg",
                "Pool Villa": "room-villa.svg",
                "Presidential Penthouse": "room-penthouse.svg",
            }
            img = type_to_img.get(cleaned.get("room_type", ""), "room-deluxe.svg")
        cleaned["image"] = img

    if "amenities" in payload or not is_update:
        raw = payload.get("amenities", [])
        if isinstance(raw, str):
            amenities = [a.strip() for a in raw.split(",") if a.strip()]
        elif isinstance(raw, list):
            amenities = [str(a).strip() for a in raw if str(a).strip()]
        else:
            amenities = []
        cleaned["amenities"] = amenities[:12]

    if "description" in payload or not is_update:
        cleaned["description"] = str(payload.get("description", "")).strip()[:500]

    if "housekeeping_notes" in payload or not is_update:
        cleaned["housekeeping_notes"] = str(payload.get("housekeeping_notes", "")).strip()[:240]

    if "featured" in payload or not is_update:
        cleaned["featured"] = bool(payload.get("featured", False))

    return cleaned, None


# ---------------------------------------------------------------------------
# 7. JINJA2 FRONTEND PAGE ROUTES
# ---------------------------------------------------------------------------


@app.route("/")
def index():
    rooms = db.list_rooms()
    reviews = db.list_reviews()
    bookings = db.list_bookings()
    enriched = [enrich_room(r, bookings=bookings, reviews=reviews) for r in rooms]
    featured_rooms = [r for r in enriched if r.get("featured")][:4]
    if len(featured_rooms) < 4:
        featured_rooms = enriched[:4]
    analytics = compute_analytics()
    return render_template(
        "index.html",
        featured_rooms=featured_rooms,
        all_rooms_count=len(rooms),
        available_count=analytics["available_rooms"],
        occupancy_rate=analytics["occupancy_rate"],
        reviews=reviews[:3],
    )


@app.route("/rooms")
def rooms_page():
    return render_template("rooms.html")


@app.route("/rooms/<room_id>")
def room_detail_page(room_id: str):
    room = db.get_room(room_id)
    if not room:
        abort(404)
    reviews = db.list_reviews(room_id=room_id)
    bookings = db.list_bookings(room_id=room_id)
    active_ranges = [
        {"check_in": b["check_in"], "check_out": b["check_out"], "status": b["status"]}
        for b in bookings
        if b.get("status") in ACTIVE_BOOKING_STATUSES
    ]
    enriched = enrich_room(room, bookings=bookings, reviews=reviews)
    related = [r for r in db.list_rooms() if r["room_id"] != room_id][:3]
    return render_template(
        "room_detail.html",
        room=enriched,
        reviews=reviews,
        active_ranges=active_ranges,
        related_rooms=related,
    )


@app.route("/login")
def login_page():
    if current_user():
        role = current_user().get("role")
        if role == "admin":
            return redirect(url_for("admin_dashboard"))
        if role == "staff":
            return redirect(url_for("staff_dashboard"))
        return redirect(url_for("my_bookings_page"))
    return render_template("login.html")


@app.route("/register")
def register_page():
    if current_user():
        return redirect(url_for("my_bookings_page"))
    return render_template("register.html")


@app.route("/logout")
def logout_page():
    session.clear()
    return redirect(url_for("index"))


@app.route("/my-bookings")
@login_required
def my_bookings_page():
    return render_template("my_bookings.html")


@app.route("/staff")
@role_required("staff", "admin")
def staff_dashboard():
    return render_template("staff_dashboard.html")


@app.route("/admin")
@role_required("admin")
def admin_dashboard():
    return render_template("admin_dashboard.html")


# ---------------------------------------------------------------------------
# 8. REST API ENDPOINTS
# ---------------------------------------------------------------------------


@app.route("/api/health", methods=["GET"])
def api_health():
    return jsonify(
        {
            "status": "ok",
            "app": "Blissful Abodes Hotel Booking System",
            "mode": db.mode,
            "aws_status": db.aws_status,
            "aws_error": db.aws_error,
            "aws_region": AWS_REGION,
            "credential_source": (
                "Boto3 Default Provider Chain (IAM Role / Instance Profile)"
                if db.mode == "aws"
                else "Local Demo Mode (no AWS credentials required)"
            ),
            "tables": TABLE_CONFIG,
            "sns": {
                "mode": notifier.mode,
                "status": notifier.status,
                "topic_arn_configured": bool(SNS_TOPIC_ARN),
                "topic_arn": SNS_TOPIC_ARN or "local-demo://blissful-abodes-booking-alerts",
            },
            "storage_path": str(DEMO_DATA_PATH.relative_to(BASE_DIR)) if db.mode == "local" else "Amazon DynamoDB",
            "telemetry_summary": telemetry.summary(),
        }
    )


# --- Auth Endpoints ---


@app.route("/api/auth/register", methods=["POST"])
def api_register():
    payload = request.get_json(silent=True) or {}
    name = str(payload.get("name", "")).strip()
    email = str(payload.get("email", "")).strip().lower()
    phone = str(payload.get("phone", "")).strip()
    password = str(payload.get("password", ""))

    if len(name) < 2 or len(name) > 80:
        return jsonify({"error": "Please enter your full name (2-80 characters)."}), 400
    if not EMAIL_REGEX.match(email):
        return jsonify({"error": "Please provide a valid email address."}), 400
    if phone and not PHONE_REGEX.match(phone):
        return jsonify({"error": "Please enter a valid phone number."}), 400
    if len(password) < 6:
        return jsonify({"error": "Password must be at least 6 characters long."}), 400

    if db.get_user_by_email(email):
        return jsonify({"error": "An account with this email already exists."}), 409

    user = {
        "user_id": f"usr-{uuid.uuid4().hex[:10]}",
        "name": name,
        "email": email,
        "phone": phone,
        "role": "guest",
        "status": "active",
        "department": "Guest",
        "password_hash": generate_password_hash(password, method="pbkdf2:sha256"),
        "created_at": utc_now_iso(),
        "last_login": utc_now_iso(),
    }
    db.create_user(user)

    session["user_id"] = user["user_id"]
    session["role"] = user["role"]
    session["name"] = user["name"]
    session["login_at"] = utc_now_iso()

    notif = notifier.publish(
        event_type="GUEST_WELCOME",
        subject="Welcome to Blissful Abodes!",
        message=f"Welcome {name}! Your Blissful Abodes guest account ({email}) is active and ready for reservations.",
        recipient=email,
    )

    return (
        jsonify(
            {
                "message": "Account created successfully.",
                "user": sanitize_user(user),
                "notification": notif,
                "redirect": url_for("my_bookings_page"),
            }
        ),
        201,
    )


@app.route("/api/auth/login", methods=["POST"])
def api_login():
    payload = request.get_json(silent=True) or {}
    email = str(payload.get("email", "")).strip().lower()
    password = str(payload.get("password", ""))

    if not email or not password:
        return jsonify({"error": "Email and password are required."}), 400

    user = db.get_user_by_email(email)
    if not user or not check_password_hash(user.get("password_hash", ""), password):
        return jsonify({"error": "Invalid email or password."}), 401

    if user.get("status", "active") != "active":
        return jsonify({"error": "This account has been deactivated. Contact the administrator."}), 403

    db.update_user(user["user_id"], {"last_login": utc_now_iso()})
    user["last_login"] = utc_now_iso()

    session.clear()
    session["user_id"] = user["user_id"]
    session["role"] = user["role"]
    session["name"] = user["name"]
    session["login_at"] = utc_now_iso()

    role_redirect = {
        "admin": url_for("admin_dashboard"),
        "staff": url_for("staff_dashboard"),
        "guest": url_for("my_bookings_page"),
    }.get(user["role"], url_for("index"))

    return jsonify(
        {
            "message": f"Welcome back, {user['name']}!",
            "user": sanitize_user(user),
            "redirect": role_redirect,
        }
    )


@app.route("/api/auth/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify({"message": "Signed out successfully.", "redirect": url_for("index")})


@app.route("/api/auth/me", methods=["GET"])
def api_me():
    user = current_user()
    if not user:
        return jsonify({"authenticated": False, "user": None}), 200
    return jsonify(
        {
            "authenticated": True,
            "user": sanitize_user(user),
            "session": {
                "role": session.get("role"),
                "login_at": session.get("login_at"),
            },
        }
    )


@app.route("/api/profile", methods=["GET", "PUT"])
@login_required
def api_profile():
    user = current_user()
    if request.method == "GET":
        return jsonify({"user": sanitize_user(user)})

    payload = request.get_json(silent=True) or {}
    updates: dict[str, Any] = {}
    if "name" in payload:
        name = str(payload.get("name", "")).strip()
        if len(name) < 2 or len(name) > 80:
            return jsonify({"error": "Name must be between 2 and 80 characters."}), 400
        updates["name"] = name
    if "phone" in payload:
        phone = str(payload.get("phone", "")).strip()
        if phone and not PHONE_REGEX.match(phone):
            return jsonify({"error": "Please provide a valid phone number."}), 400
        updates["phone"] = phone

    if not updates:
        return jsonify({"error": "No valid profile fields provided."}), 400

    updated = db.update_user(user["user_id"], updates)
    session["name"] = updated["name"]
    return jsonify({"message": "Profile updated successfully.", "user": sanitize_user(updated)})


# --- Rooms Endpoints ---


@app.route("/api/rooms", methods=["GET"])
def api_list_rooms():
    check_in_raw = request.args.get("check_in", "").strip()
    check_out_raw = request.args.get("check_out", "").strip()
    check_in_str = check_out_str = None

    if check_in_raw or check_out_raw:
        ci = parse_iso_date(check_in_raw)
        co = parse_iso_date(check_out_raw)
        if not ci or not co or co <= ci:
            return jsonify({"error": "Check-out date must be after check-in date."}), 400
        check_in_str, check_out_str = ci.isoformat(), co.isoformat()

    room_type = request.args.get("room_type", "").strip()
    status_filter = request.args.get("status", "").strip().lower()
    guests = safe_int(request.args.get("guests"), 0)
    max_price = safe_float(request.args.get("max_price"), 0)
    available_only = request.args.get("available_only", "").lower() in {"1", "true", "yes"}
    search_q = request.args.get("q", "").strip().lower()
    sort_by = request.args.get("sort", "recommended").strip().lower()

    rooms = db.list_rooms()
    bookings = db.list_bookings()
    reviews = db.list_reviews()
    enriched = [
        enrich_room(r, check_in=check_in_str, check_out=check_out_str, bookings=bookings, reviews=reviews)
        for r in rooms
    ]

    filtered: list[dict[str, Any]] = []
    for r in enriched:
        if room_type and room_type.lower() != "all" and r.get("room_type") != room_type:
            continue
        if status_filter and status_filter != "all" and r.get("status") != status_filter:
            continue
        if guests > 0 and safe_int(r.get("capacity"), 0) < guests:
            continue
        if max_price > 0 and safe_float(r.get("price_per_night"), 0) > max_price:
            continue
        if available_only and not r.get("available_for_dates"):
            continue
        if search_q:
            haystack = " ".join(
                [
                    str(r.get("name", "")),
                    str(r.get("room_number", "")),
                    str(r.get("room_type", "")),
                    str(r.get("description", "")),
                    " ".join(r.get("amenities", [])),
                ]
            ).lower()
            if search_q not in haystack:
                continue
        filtered.append(r)

    if sort_by == "price_asc":
        filtered.sort(key=lambda r: safe_float(r.get("price_per_night")))
    elif sort_by == "price_desc":
        filtered.sort(key=lambda r: safe_float(r.get("price_per_night")), reverse=True)
    elif sort_by == "rating":
        filtered.sort(key=lambda r: safe_float(r.get("rating")), reverse=True)
    elif sort_by == "capacity":
        filtered.sort(key=lambda r: safe_int(r.get("capacity")), reverse=True)
    else:
        filtered.sort(
            key=lambda r: (
                not r.get("available_for_dates", False),
                not r.get("featured", False),
                safe_int(r.get("floor"), 0),
                str(r.get("room_number", "")),
            )
        )

    return jsonify({"rooms": filtered, "count": len(filtered)})


@app.route("/api/rooms/<room_id>", methods=["GET"])
def api_get_room(room_id: str):
    room = db.get_room(room_id)
    if not room:
        return jsonify({"error": "Room not found."}), 404
    check_in_raw = request.args.get("check_in", "").strip()
    check_out_raw = request.args.get("check_out", "").strip()
    ci = parse_iso_date(check_in_raw)
    co = parse_iso_date(check_out_raw)
    bookings = db.list_bookings(room_id=room_id)
    reviews = db.list_reviews(room_id=room_id)
    enriched = enrich_room(
        room,
        check_in=ci.isoformat() if ci and co and co > ci else None,
        check_out=co.isoformat() if ci and co and co > ci else None,
        bookings=bookings,
        reviews=reviews,
    )
    active_ranges = [
        {"check_in": b["check_in"], "check_out": b["check_out"], "status": b["status"]}
        for b in bookings
        if b.get("status") in ACTIVE_BOOKING_STATUSES
    ]
    return jsonify({"room": enriched, "reviews": reviews, "booked_ranges": active_ranges})


@app.route("/api/rooms", methods=["POST"])
@role_required("admin")
def api_create_room():
    payload = request.get_json(silent=True) or {}
    cleaned, err = validate_room_payload(payload, is_update=False)
    if err:
        return jsonify({"error": err}), 400

    room_id = f"rm-{cleaned['room_number'].lower().replace(' ', '-')}"
    room = {
        "room_id": room_id,
        **cleaned,
        "rating": 5.0,
        "updated_at": utc_now_iso(),
    }
    created = db.create_room(room)
    notifier.publish(
        event_type="ROOM_CREATED",
        subject=f"New Room Added: {created['name']} (Room {created['room_number']})",
        message=(
            f"Admin added {created['name']} ({created['room_type']}, Room {created['room_number']}) "
            f"at ${created['price_per_night']}/night."
        ),
        recipient="staff-operations",
    )
    return jsonify({"message": "Room created successfully.", "room": created}), 201


@app.route("/api/rooms/<room_id>", methods=["PUT"])
@role_required("admin")
def api_update_room(room_id: str):
    payload = request.get_json(silent=True) or {}
    cleaned, err = validate_room_payload(payload, is_update=True)
    if err:
        return jsonify({"error": err}), 400
    if not cleaned:
        return jsonify({"error": "No fields provided to update."}), 400
    updated = db.update_room(room_id, cleaned)
    return jsonify({"message": "Room updated successfully.", "room": updated})


@app.route("/api/rooms/<room_id>/status", methods=["PATCH"])
@role_required("staff", "admin")
def api_update_room_status(room_id: str):
    payload = request.get_json(silent=True) or {}
    new_status = str(payload.get("status", "")).strip().lower()
    if new_status not in VALID_ROOM_STATUSES:
        return jsonify({"error": f"Invalid status. Choose from: {', '.join(sorted(VALID_ROOM_STATUSES))}."}), 400

    updates: dict[str, Any] = {"status": new_status}
    if "housekeeping_notes" in payload:
        updates["housekeeping_notes"] = str(payload.get("housekeeping_notes", "")).strip()[:240]

    room = db.update_room(room_id, updates)
    actor = current_user()
    if new_status == "maintenance":
        notifier.publish(
            event_type="ROOM_MAINTENANCE",
            subject=f"Room {room['room_number']} Placed in Maintenance",
            message=(
                f"{room['name']} (Room {room['room_number']}) marked MAINTENANCE by {actor['name']}. "
                f"Note: {room.get('housekeeping_notes') or 'No notes provided.'}"
            ),
            recipient="staff-operations",
        )
    return jsonify({"message": f"Room {room['room_number']} status updated to {new_status.upper()}.", "room": room})


@app.route("/api/rooms/<room_id>", methods=["DELETE"])
@role_required("admin")
def api_delete_room(room_id: str):
    active = [
        b
        for b in db.list_bookings(room_id=room_id)
        if b.get("status") in ACTIVE_BOOKING_STATUSES
    ]
    if active:
        return (
            jsonify(
                {
                    "error": f"Cannot delete room with {len(active)} active reservation(s). Cancel or check them out first."
                }
            ),
            409,
        )
    db.delete_room(room_id)
    return jsonify({"message": "Room deleted successfully."})


# --- Bookings Endpoints ---


@app.route("/api/bookings", methods=["GET"])
@login_required
def api_list_bookings():
    user = current_user()
    status_filter = request.args.get("status", "").strip().lower()
    search_q = request.args.get("q", "").strip().lower()

    if user["role"] in {"staff", "admin"}:
        bookings = db.list_bookings()
    else:
        bookings = db.list_bookings(user_id=user["user_id"])

    if status_filter and status_filter != "all":
        bookings = [b for b in bookings if b.get("status") == status_filter]
    if search_q:
        bookings = [
            b
            for b in bookings
            if search_q
            in " ".join(
                [
                    str(b.get("booking_id", "")),
                    str(b.get("guest_name", "")),
                    str(b.get("guest_email", "")),
                    str(b.get("room_number", "")),
                    str(b.get("room_name", "")),
                ]
            ).lower()
        ]
    return jsonify({"bookings": bookings, "count": len(bookings)})


@app.route("/api/bookings/<booking_id>", methods=["GET"])
@login_required
def api_get_booking(booking_id: str):
    user = current_user()
    booking = db.get_booking(booking_id)
    if not booking:
        return jsonify({"error": "Booking not found."}), 404
    if user["role"] == "guest" and booking.get("user_id") != user["user_id"]:
        return jsonify({"error": "Access denied."}), 403
    room = db.get_room(booking["room_id"])
    notifs = db.list_notifications(booking_id=booking_id, limit=10)
    return jsonify({"booking": booking, "room": room, "notifications": notifs})


@app.route("/api/bookings", methods=["POST"])
@login_required
def api_create_booking():
    user = current_user()
    payload = request.get_json(silent=True) or {}

    room_id = str(payload.get("room_id", "")).strip()
    check_in = parse_iso_date(payload.get("check_in"))
    check_out = parse_iso_date(payload.get("check_out"))
    guests_count = safe_int(payload.get("guests_count"), 1)
    special_requests = str(payload.get("special_requests", "")).strip()[:400]

    if not room_id:
        return jsonify({"error": "Please select a room."}), 400
    if not check_in or not check_out:
        return jsonify({"error": "Valid check-in and check-out dates are required."}), 400
    if check_in < dt.date.today():
        return jsonify({"error": "Check-in date cannot be in the past."}), 400
    if check_out <= check_in:
        return jsonify({"error": "Check-out date must be at least one night after check-in."}), 400
    if (check_out - check_in).days > 30:
        return jsonify({"error": "Online reservations are limited to 30 nights. Contact concierge for extended stays."}), 400

    room = db.get_room(room_id)
    if not room:
        return jsonify({"error": "Selected room does not exist."}), 404
    if guests_count < 1 or guests_count > safe_int(room.get("capacity"), 2):
        return jsonify({"error": f"Guest count must be between 1 and {room['capacity']} for this room."}), 400

    # Staff/Admin can create walk-in bookings on behalf of a guest
    is_staff_walkin = user["role"] in {"staff", "admin"} and payload.get("booking_source") == "walk_in"
    guest_name = str(payload.get("guest_name") or user["name"]).strip()
    guest_email = str(payload.get("guest_email") or user["email"]).strip().lower()
    guest_phone = str(payload.get("guest_phone") or user.get("phone", "")).strip()

    if len(guest_name) < 2:
        return jsonify({"error": "Guest name is required."}), 400
    if not EMAIL_REGEX.match(guest_email):
        return jsonify({"error": "A valid guest email is required for confirmation alerts."}), 400

    avail, reason = is_room_available_for_dates(room, check_in.isoformat(), check_out.isoformat())
    if not avail:
        return jsonify({"error": f"Room unavailable: {reason}"}), 409

    pricing = compute_pricing(room["price_per_night"], check_in, check_out)
    booking = {
        "booking_id": generate_booking_id(),
        "user_id": user["user_id"] if not is_staff_walkin else f"walkin-{uuid.uuid4().hex[:8]}",
        "guest_name": guest_name,
        "guest_email": guest_email,
        "guest_phone": guest_phone,
        "room_id": room["room_id"],
        "room_number": room["room_number"],
        "room_name": room["name"],
        "room_type": room["room_type"],
        "check_in": check_in.isoformat(),
        "check_out": check_out.isoformat(),
        "nights": pricing["nights"],
        "guests_count": guests_count,
        "price_per_night": pricing["price_per_night"],
        "subtotal": pricing["subtotal"],
        "tax_amount": pricing["tax_amount"],
        "total_amount": pricing["total_amount"],
        "status": "confirmed",
        "special_requests": special_requests,
        "booking_source": "walk_in" if is_staff_walkin else "web",
        "created_at": utc_now_iso(),
        "updated_at": utc_now_iso(),
    }

    created = db.create_booking(booking)

    # Reflect near-term arrivals on live room board
    if check_in == dt.date.today() and room.get("status") == "available":
        db.update_room(room["room_id"], {"status": "reserved"})

    notif = notifier.publish(
        event_type="BOOKING_CONFIRMED",
        subject=f"Blissful Abodes Booking Confirmed: {created['booking_id']}",
        message=(
            f"Dear {guest_name}, your stay in {room['name']} (Room {room['room_number']}) "
            f"from {created['check_in']} to {created['check_out']} ({pricing['nights']} night(s), "
            f"{guests_count} guest(s)) is CONFIRMED. Total incl. taxes: ${pricing['total_amount']:.2f}. "
            f"Confirmation ID: {created['booking_id']}."
        ),
        recipient=guest_email,
        booking_id=created["booking_id"],
    )

    return (
        jsonify(
            {
                "message": f"Booking {created['booking_id']} confirmed! Confirmation alert dispatched.",
                "booking": created,
                "notification": notif,
            }
        ),
        201,
    )


@app.route("/api/bookings/<booking_id>/status", methods=["PATCH"])
@role_required("staff", "admin")
def api_update_booking_status(booking_id: str):
    payload = request.get_json(silent=True) or {}
    new_status = str(payload.get("status", "")).strip().lower()
    if new_status not in VALID_BOOKING_STATUSES:
        return jsonify({"error": f"Invalid status. Allowed: {', '.join(sorted(VALID_BOOKING_STATUSES))}."}), 400

    booking = db.get_booking(booking_id)
    if not booking:
        return jsonify({"error": "Booking not found."}), 404

    current_status = booking.get("status", "confirmed")
    if new_status == current_status:
        return jsonify({"message": "Booking is already in that status.", "booking": booking})

    allowed_next = BOOKING_TRANSITIONS.get(current_status, set())
    if new_status not in allowed_next:
        return (
            jsonify(
                {
                    "error": f"Invalid transition from '{current_status}' to '{new_status}'."
                }
            ),
            400,
        )

    updated = db.update_booking(booking_id, {"status": new_status})

    # Keep live room occupancy status synchronized automatically!
    room_id = booking["room_id"]
    if new_status == "checked_in":
        db.update_room(
            room_id,
            {
                "status": "occupied",
                "housekeeping_notes": f"Occupied by {booking['guest_name']} ({booking_id}).",
            },
        )
        event_type = "CHECK_IN_ALERT"
        subj = f"Checked In: {booking_id} (Room {booking['room_number']})"
        msg = (
            f"Welcome to Blissful Abodes, {booking['guest_name']}! Check-in completed for "
            f"{booking['room_name']} (Room {booking['room_number']}). Checkout date: {booking['check_out']}."
        )
    elif new_status == "checked_out":
        db.update_room(
            room_id,
            {
                "status": "cleaning",
                "housekeeping_notes": f"Post-checkout turnaround needed after {booking['guest_name']}.",
            },
        )
        event_type = "CHECK_OUT_ALERT"
        subj = f"Checked Out: {booking_id} (Room {booking['room_number']})"
        msg = (
            f"Thank you for staying with Blissful Abodes, {booking['guest_name']}! "
            f"Check-out complete for Room {booking['room_number']}. Housekeeping notified for room turnaround."
        )
    else:  # cancelled
        room = db.get_room(room_id)
        if room and room.get("status") == "reserved":
            db.update_room(room_id, {"status": "available"})
        event_type = "BOOKING_CANCELLED"
        subj = f"Booking Cancelled: {booking_id}"
        msg = (
            f"Reservation {booking_id} for {booking['room_name']} (Room {booking['room_number']}) "
            f"has been cancelled by hotel staff. Room availability updated immediately."
        )

    notif = notifier.publish(
        event_type=event_type,
        subject=subj,
        message=msg,
        recipient=booking["guest_email"],
        booking_id=booking_id,
    )

    return jsonify(
        {
            "message": f"Booking {booking_id} updated to {new_status.replace('_', ' ').title()}.",
            "booking": updated,
            "notification": notif,
        }
    )


@app.route("/api/bookings/<booking_id>/cancel", methods=["POST"])
@login_required
def api_cancel_booking(booking_id: str):
    user = current_user()
    booking = db.get_booking(booking_id)
    if not booking:
        return jsonify({"error": "Booking not found."}), 404
    if user["role"] == "guest" and booking.get("user_id") != user["user_id"]:
        return jsonify({"error": "You may only cancel your own reservations."}), 403
    if booking.get("status") != "confirmed":
        return jsonify({"error": "Only confirmed upcoming bookings can be cancelled."}), 400

    updated = db.update_booking(booking_id, {"status": "cancelled"})
    room = db.get_room(booking["room_id"])
    if room and room.get("status") == "reserved":
        db.update_room(room["room_id"], {"status": "available"})

    notif = notifier.publish(
        event_type="BOOKING_CANCELLED",
        subject=f"Booking Cancelled: {booking_id}",
        message=(
            f"Dear {booking['guest_name']}, your booking {booking_id} for {booking['room_name']} "
            f"({booking['check_in']} to {booking['check_out']}) has been cancelled. "
            "Room inventory has been released."
        ),
        recipient=booking["guest_email"],
        booking_id=booking_id,
    )
    return jsonify(
        {
            "message": f"Reservation {booking_id} cancelled.",
            "booking": updated,
            "notification": notif,
        }
    )


@app.route("/api/bookings/<booking_id>/notify", methods=["POST"])
@role_required("staff", "admin")
def api_resend_booking_notification(booking_id: str):
    booking = db.get_booking(booking_id)
    if not booking:
        return jsonify({"error": "Booking not found."}), 404
    notif = notifier.publish(
        event_type="BOOKING_REMINDER",
        subject=f"Reservation Reminder: {booking_id} — Blissful Abodes",
        message=(
            f"Dear {booking['guest_name']}, this is a reminder for your reservation "
            f"{booking_id} ({booking['room_name']}, Room {booking['room_number']}) "
            f"from {booking['check_in']} to {booking['check_out']}. Status: {booking['status'].upper()}."
        ),
        recipient=booking["guest_email"],
        booking_id=booking_id,
    )
    return jsonify({"message": "SNS reminder notification dispatched.", "notification": notif})


@app.route("/api/bookings/<booking_id>", methods=["DELETE"])
@role_required("admin")
def api_delete_booking(booking_id: str):
    db.delete_booking(booking_id)
    return jsonify({"message": "Booking record removed."})


# --- Reviews Endpoints ---


@app.route("/api/reviews", methods=["GET"])
def api_list_reviews():
    room_id = request.args.get("room_id", "").strip() or None
    reviews = db.list_reviews(room_id=room_id)
    return jsonify({"reviews": reviews, "count": len(reviews)})


@app.route("/api/rooms/<room_id>/reviews", methods=["POST"])
@login_required
def api_create_review(room_id: str):
    user = current_user()
    room = db.get_room(room_id)
    if not room:
        return jsonify({"error": "Room not found."}), 404

    payload = request.get_json(silent=True) or {}
    rating = safe_int(payload.get("rating"), 0)
    comment = str(payload.get("comment", "")).strip()
    if rating < 1 or rating > 5:
        return jsonify({"error": "Rating must be between 1 and 5 stars."}), 400
    if len(comment) < 8 or len(comment) > 600:
        return jsonify({"error": "Review comment must be between 8 and 600 characters."}), 400

    review = {
        "review_id": f"rev-{uuid.uuid4().hex[:8]}",
        "room_id": room_id,
        "user_id": user["user_id"],
        "guest_name": user["name"],
        "rating": rating,
        "comment": comment,
        "created_at": utc_now_iso(),
    }
    created = db.create_review(review)

    # Refresh room average rating
    all_room_reviews = db.list_reviews(room_id=room_id)
    avg_rating = round(sum(safe_float(r.get("rating"), 5) for r in all_room_reviews) / len(all_room_reviews), 1)
    db.update_room(room_id, {"rating": avg_rating})

    return jsonify({"message": "Thank you for your review!", "review": created, "new_rating": avg_rating}), 201


# --- Admin User & Role Management Endpoints ---


@app.route("/api/admin/users", methods=["GET"])
@role_required("admin")
def api_admin_list_users():
    users = [sanitize_user(u) for u in db.list_users()]
    return jsonify({"users": users, "count": len(users)})


@app.route("/api/admin/users", methods=["POST"])
@role_required("admin")
def api_admin_create_user():
    payload = request.get_json(silent=True) or {}
    name = str(payload.get("name", "")).strip()
    email = str(payload.get("email", "")).strip().lower()
    phone = str(payload.get("phone", "")).strip()
    role = str(payload.get("role", "staff")).strip().lower()
    department = str(payload.get("department", "Operations")).strip()[:60]
    password = str(payload.get("password", ""))

    if len(name) < 2:
        return jsonify({"error": "Name is required."}), 400
    if not EMAIL_REGEX.match(email):
        return jsonify({"error": "Valid email address is required."}), 400
    if role not in VALID_ROLES:
        return jsonify({"error": "Role must be guest, staff, or admin."}), 400
    if len(password) < 6:
        return jsonify({"error": "Temporary password must be at least 6 characters."}), 400

    user = {
        "user_id": f"usr-{role[:4]}-{uuid.uuid4().hex[:6]}",
        "name": name,
        "email": email,
        "phone": phone,
        "role": role,
        "status": "active",
        "department": department,
        "password_hash": generate_password_hash(password, method="pbkdf2:sha256"),
        "created_at": utc_now_iso(),
        "last_login": "",
    }
    db.create_user(user)
    notifier.publish(
        event_type="ROLE_ASSIGNED",
        subject=f"Account Created with {role.upper()} Role",
        message=f"Administrator provisioned account {email} with role {role.upper()} ({department}).",
        recipient=email,
    )
    return jsonify({"message": f"User {name} created as {role.upper()}.", "user": sanitize_user(user)}), 201


@app.route("/api/admin/users/<user_id>/role", methods=["PATCH"])
@role_required("admin")
def api_admin_update_role(user_id: str):
    payload = request.get_json(silent=True) or {}
    new_role = str(payload.get("role", "")).strip().lower()
    if new_role not in VALID_ROLES:
        return jsonify({"error": "Role must be guest, staff, or admin."}), 400

    actor = current_user()
    if user_id == actor["user_id"] and new_role != "admin":
        return jsonify({"error": "You cannot revoke your own administrator privileges."}), 400

    updated = db.update_user(user_id, {"role": new_role})
    notifier.publish(
        event_type="ROLE_UPDATED",
        subject=f"Role Updated: {updated['email']}",
        message=f"{actor['name']} changed role for {updated['name']} ({updated['email']}) to {new_role.upper()}.",
        recipient=updated["email"],
    )
    return jsonify({"message": f"Updated {updated['name']}'s role to {new_role.upper()}.", "user": sanitize_user(updated)})


@app.route("/api/admin/users/<user_id>/status", methods=["PATCH"])
@role_required("admin")
def api_admin_update_user_status(user_id: str):
    payload = request.get_json(silent=True) or {}
    new_status = str(payload.get("status", "")).strip().lower()
    if new_status not in {"active", "inactive"}:
        return jsonify({"error": "Status must be 'active' or 'inactive'."}), 400

    actor = current_user()
    if user_id == actor["user_id"] and new_status == "inactive":
        return jsonify({"error": "You cannot deactivate your own active admin account."}), 400

    updated = db.update_user(user_id, {"status": new_status})
    return jsonify({"message": f"Account status set to {new_status.upper()}.", "user": sanitize_user(updated)})


# --- Notifications, Analytics & Telemetry Endpoints ---


@app.route("/api/notifications", methods=["GET"])
@login_required
def api_list_notifications():
    user = current_user()
    booking_id = request.args.get("booking_id", "").strip() or None
    if user["role"] == "guest":
        if not booking_id:
            return jsonify({"error": "Insufficient permissions."}), 403
        booking = db.get_booking(booking_id)
        if not booking or booking.get("user_id") != user["user_id"]:
            return jsonify({"error": "Access denied."}), 403
    items = db.list_notifications(booking_id=booking_id, limit=100)
    return jsonify({"notifications": items, "count": len(items), "sns_mode": notifier.mode, "sns_status": notifier.status})


@app.route("/api/notifications/test", methods=["POST"])
@role_required("admin")
def api_test_notification():
    actor = current_user()
    payload = request.get_json(silent=True) or {}
    custom_msg = str(payload.get("message", "")).strip() or (
        f"Test notification triggered by {actor['name']} from Blissful Abodes Admin Console."
    )
    notif = notifier.publish(
        event_type="SYSTEM_TEST",
        subject="Blissful Abodes SNS Gateway Test Alert",
        message=custom_msg,
        recipient=actor["email"],
    )
    return jsonify({"message": "Test notification processed.", "notification": notif})


@app.route("/api/analytics", methods=["GET"])
@role_required("staff", "admin")
def api_analytics():
    return jsonify({"analytics": compute_analytics()})


@app.route("/api/telemetry", methods=["GET"])
@role_required("admin")
def api_telemetry():
    return jsonify(
        {
            "mode": db.mode,
            "aws_region": AWS_REGION,
            "tables": TABLE_CONFIG,
            "telemetry": telemetry.summary(),
        }
    )


# ---------------------------------------------------------------------------
# 9. ERROR HANDLERS & SERVER ENTRYPOINT
# ---------------------------------------------------------------------------


@app.errorhandler(DatabaseError)
def handle_database_error(exc: DatabaseError):
    if _is_api_request():
        return jsonify({"error": exc.message, "code": exc.code}), exc.status_code
    return render_template("error.html", code=exc.status_code, title="Database Error", message=exc.message), exc.status_code


@app.errorhandler(403)
def handle_403(_exc):
    if _is_api_request():
        return jsonify({"error": "Access forbidden."}), 403
    return (
        render_template(
            "error.html",
            code=403,
            title="Access Restricted",
            message="Your current account role does not have permission to view this page.",
        ),
        403,
    )


@app.errorhandler(404)
def handle_404(_exc):
    if _is_api_request():
        return jsonify({"error": "Requested resource was not found."}), 404
    return (
        render_template(
            "error.html",
            code=404,
            title="Page Not Found",
            message="The suite or page you are looking for could not be found.",
        ),
        404,
    )


@app.errorhandler(500)
def handle_500(exc):
    logger.exception("Unhandled server error: %s", exc)
    if _is_api_request():
        return jsonify({"error": "An unexpected server error occurred."}), 500
    return (
        render_template(
            "error.html",
            code=500,
            title="Unexpected Error",
            message="Something went wrong on our end. Please try again shortly.",
        ),
        500,
    )


if __name__ == "__main__":
    host = os.environ.get("FLASK_HOST", "127.0.0.1")
    port = safe_int(os.environ.get("FLASK_PORT"), 5000)
    debug = os.environ.get("FLASK_DEBUG", "false").lower() in {"1", "true", "yes"}
    logger.info("Starting Blissful Abodes on http://%s:%d | Mode: %s | SNS: %s", host, port, db.mode, notifier.mode)
    app.run(host=host, port=port, debug=debug, threaded=True)
