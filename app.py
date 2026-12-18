"""
Movie Magic: Smart Movie Ticket Booking System
==============================================
A beginner-friendly, production-ready Flask web application integrated with:
  1. Amazon DynamoDB (via Boto3) - NoSQL persistence for Users, Movies, Showtimes, Bookings
  2. Amazon SNS (via Boto3)      - Real-time booking & cancellation notifications
  3. AWS IAM                     - Automatic credential discovery via IAM Roles / env vars
  4. Amazon EC2                  - Deployment-ready with Gunicorn & health checks

Supports automatic fallback to local JSON storage ("local_demo_db.json") if AWS
credentials or DynamoDB tables are not yet configured, so you can run and test
the full website immediately on any machine.
"""

import json
import os
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from functools import wraps
from urllib.parse import quote

import boto3
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError
from dotenv import load_dotenv
from flask import (
    Flask,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
if os.path.isdir(os.path.join(CURRENT_DIR, "templates")):
    TEMPLATE_DIR = os.path.join(CURRENT_DIR, "templates")
    ENV_PATH = os.path.join(CURRENT_DIR, ".env")
else:
    PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
    TEMPLATE_DIR = os.path.join(PROJECT_ROOT, "frontend", "templates")
    ENV_PATH = os.path.join(PROJECT_ROOT, ".env")

# Load variables from .env if present
load_dotenv(ENV_PATH)
load_dotenv()

app = Flask(__name__, template_folder=TEMPLATE_DIR)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "movie-magic-dev-secret-key-2026")

# ------------------------------------------------------------------------------
# AWS Configuration
# ------------------------------------------------------------------------------
AWS_REGION = os.getenv("AWS_REGION", "ap-south-1")
STORAGE_MODE = os.getenv("STORAGE_MODE", "auto").lower()  # "auto", "aws", "local"
SNS_TOPIC_ARN = os.getenv("SNS_TOPIC_ARN", "").strip()

USERS_TABLE_NAME = os.getenv("DYNAMODB_USERS_TABLE", "MovieMagic_Users")
MOVIES_TABLE_NAME = os.getenv("DYNAMODB_MOVIES_TABLE", "MovieMagic_Movies")
SHOWTIMES_TABLE_NAME = os.getenv("DYNAMODB_SHOWTIMES_TABLE", "MovieMagic_Showtimes")
BOOKINGS_TABLE_NAME = os.getenv("DYNAMODB_BOOKINGS_TABLE", "MovieMagic_Bookings")

LOCAL_DB_PATH = os.path.join(CURRENT_DIR, "local_demo_db.json")

# Theater seating layout configuration (6 rows x 10 columns = 60 seats)
SEAT_ROWS = ["A", "B", "C", "D", "E", "F"]
SEAT_COLS = list(range(1, 11))
ROW_TIERS = {
    "A": ("Standard", "price_standard"),
    "B": ("Standard", "price_standard"),
    "C": ("Premium", "price_premium"),
    "D": ("Premium", "price_premium"),
    "E": ("Recliner VIP", "price_recliner"),
    "F": ("Recliner VIP", "price_recliner"),
}
CONVENIENCE_FEE_PER_TICKET = 25


# ------------------------------------------------------------------------------
# Helper Utilities (DynamoDB Decimal Serialization & Custom SVG Posters)
# ------------------------------------------------------------------------------
def to_dynamo(value):
    """Recursively convert floats to Decimal for DynamoDB compatibility."""
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {k: to_dynamo(v) for k, v in value.items()}
    if isinstance(value, list):
        return [to_dynamo(v) for v in value]
    return value


def from_dynamo(value):
    """Recursively convert DynamoDB Decimals back to int/float for Python/JSON."""
    if isinstance(value, Decimal):
        return int(value) if value % 1 == 0 else float(value)
    if isinstance(value, dict):
        return {k: from_dynamo(v) for k, v in value.items()}
    if isinstance(value, list):
        return [from_dynamo(v) for v in value]
    return value


def make_svg_poster(title, genre, accent1, accent2, tag):
    """Generate a crisp inline SVG data-URI movie poster that works offline too."""
    safe_title = title.replace("&", "&amp;").replace("<", "&lt;")
    safe_genre = genre.replace("&", "&amp;")
    safe_tag = tag.replace("&", "&amp;")
    words = safe_title.split()
    line1 = " ".join(words[:2])
    line2 = " ".join(words[2:4]) if len(words) > 2 else ""

    svg = f"""<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 400 560'>
      <defs>
        <linearGradient id='bg' x1='0' y1='0' x2='1' y2='1'>
          <stop offset='0%' stop-color='{accent1}'/>
          <stop offset='100%' stop-color='{accent2}'/>
        </linearGradient>
        <radialGradient id='glow' cx='50%' cy='35%' r='55%'>
          <stop offset='0%' stop-color='#ffffff' stop-opacity='0.24'/>
          <stop offset='100%' stop-color='#000000' stop-opacity='0.55'/>
        </radialGradient>
      </defs>
      <rect width='400' height='560' fill='url(#bg)'/>
      <rect width='400' height='560' fill='url(#glow)'/>
      <circle cx='200' cy='190' r='92' fill='none' stroke='rgba(255,255,255,0.28)' stroke-width='2'/>
      <circle cx='200' cy='190' r='64' fill='rgba(255,255,255,0.10)'/>
      <polygon points='182,160 182,220 232,190' fill='rgba(255,255,255,0.88)'/>
      <rect x='28' y='28' width='126' height='32' rx='16' fill='rgba(15,23,42,0.72)'/>
      <text x='91' y='49' font-family='Segoe UI,Arial,sans-serif' font-size='13' font-weight='700' fill='#f8fafc' text-anchor='middle'>{safe_tag}</text>
      <text x='200' y='370' font-family='Segoe UI,Arial,sans-serif' font-size='14' font-weight='600' letter-spacing='3' fill='rgba(255,255,255,0.85)' text-anchor='middle'>{safe_genre.upper()}</text>
      <text x='200' y='422' font-family='Segoe UI,Arial,sans-serif' font-size='32' font-weight='800' fill='#ffffff' text-anchor='middle'>{line1}</text>
      <text x='200' y='462' font-family='Segoe UI,Arial,sans-serif' font-size='30' font-weight='800' fill='#fde68a' text-anchor='middle'>{line2}</text>
      <line x1='70' y1='492' x2='330' y2='492' stroke='rgba(255,255,255,0.28)' stroke-width='1.5'/>
      <text x='200' y='524' font-family='Segoe UI,Arial,sans-serif' font-size='13' font-weight='600' fill='rgba(255,255,255,0.8)' text-anchor='middle'>MOVIE MAGIC CINEMAS</text>
    </svg>"""
    return "data:image/svg+xml;utf8," + quote(svg)


# ------------------------------------------------------------------------------
# Default Seed Data (Movies, Showtimes, Demo Accounts)
# ------------------------------------------------------------------------------
def get_seed_data():
    today = datetime.now()
    date_1 = today.strftime("%Y-%m-%d")
    date_2 = (today + timedelta(days=1)).strftime("%Y-%m-%d")
    date_3 = (today + timedelta(days=2)).strftime("%Y-%m-%d")

    movies = [
        {
            "movie_id": "mov-001",
            "title": "Stellar Horizon",
            "genre": "Sci-Fi",
            "language": "English",
            "duration_mins": 148,
            "rating": "UA",
            "imdb_score": "8.9",
            "release_date": "2026-12-04",
            "director": "Elena Vance",
            "cast": ["Liam Mercer", "Anya Kapoor", "Devon Brooks"],
            "synopsis": "When a deep-space relay picks up an impossible signal from beyond Saturn, a small crew races against solar storms to unlock humanity's next chapter.",
            "trailer_badge": "IMAX 3D",
            "is_featured": True,
            "poster_url": make_svg_poster("Stellar Horizon", "Sci-Fi Adventure", "#0f172a", "#4f46e5", "IMAX 3D"),
        },
        {
            "movie_id": "mov-002",
            "title": "Midnight Monsoon",
            "genre": "Thriller",
            "language": "Hindi",
            "duration_mins": 134,
            "rating": "UA",
            "imdb_score": "8.5",
            "release_date": "2026-11-27",
            "director": "Rohan Deshmukh",
            "cast": ["Vikram Sen", "Meera Nair", "Kabir Roy"],
            "synopsis": "During a relentless Mumbai downpour, an ethical hacker uncovers a live heist unfolding across the city's smart-grid traffic network.",
            "trailer_badge": "Dolby Atmos",
            "is_featured": True,
            "poster_url": make_svg_poster("Midnight Monsoon", "Crime Thriller", "#111827", "#be123c", "DOLBY ATMOS"),
        },
        {
            "movie_id": "mov-003",
            "title": "Neon Samurai",
            "genre": "Action",
            "language": "English",
            "duration_mins": 142,
            "rating": "A",
            "imdb_score": "8.7",
            "release_date": "2026-12-11",
            "director": "Kenji Takahashi",
            "cast": ["Hiroshi Sato", "Maya Lin", "Lucas Thorne"],
            "synopsis": "In a cybernetic metropolis, a retired blade-smith steps out of the shadows to protect a young AI architect from corporate syndicates.",
            "trailer_badge": "4DX",
            "is_featured": True,
            "poster_url": make_svg_poster("Neon Samurai", "Cyber Action", "#1e1b4b", "#db2777", "4DX EXPERIENCE"),
        },
        {
            "movie_id": "mov-004",
            "title": "The Grand Symphony",
            "genre": "Drama",
            "language": "English",
            "duration_mins": 126,
            "rating": "U",
            "imdb_score": "8.3",
            "release_date": "2026-11-18",
            "director": "Clara Moreau",
            "cast": ["Julian Vance", "Nora Sterling", "Arjun Rao"],
            "synopsis": "A prodigy cellist and a street percussionist unite to save a century-old concert hall with one unforgettable benefit performance.",
            "trailer_badge": "2D Laser",
            "is_featured": False,
            "poster_url": make_svg_poster("The Grand Symphony", "Musical Drama", "#1e293b", "#d97706", "LASER 2D"),
        },
        {
            "movie_id": "mov-005",
            "title": "Deccan Express",
            "genre": "Comedy",
            "language": "Telugu",
            "duration_mins": 138,
            "rating": "U",
            "imdb_score": "8.4",
            "release_date": "2026-12-01",
            "director": "Sai Kiran",
            "cast": ["Karthik Reddy", "Divya Sharma", "Brahmanand Rao"],
            "synopsis": "Three childhood friends board an overnight train with the wrong wedding suitcase, sparking hilarious chaos from Hyderabad to Bengaluru.",
            "trailer_badge": "Dolby 7.1",
            "is_featured": False,
            "poster_url": make_svg_poster("Deccan Express", "Family Comedy", "#064e3b", "#059669", "DOLBY 7.1"),
        },
        {
            "movie_id": "mov-006",
            "title": "Chrono Vault",
            "genre": "Mystery",
            "language": "Tamil",
            "duration_mins": 150,
            "rating": "UA",
            "imdb_score": "8.6",
            "release_date": "2026-12-08",
            "director": "Aravind Krishnan",
            "cast": ["Siddharth Menon", "Keerthi Rajan", "Prakash Verma"],
            "synopsis": "An archivist discovers blueprints inside an ancient temple vault that predict modern-day events down to the exact minute.",
            "trailer_badge": "IMAX 2D",
            "is_featured": False,
            "poster_url": make_svg_poster("Chrono Vault", "Sci-Fi Mystery", "#311042", "#7c3aed", "IMAX 2D"),
        },
    ]

    showtimes = [
        {
            "showtime_id": "show-101",
            "movie_id": "mov-001",
            "theater_name": "PVR ICON: Orion Mall",
            "screen_name": "Screen 1 - IMAX",
            "city": "Bengaluru",
            "show_date": date_1,
            "show_time": "06:30 PM",
            "format": "IMAX 3D",
            "price_standard": 280,
            "price_premium": 450,
            "price_recliner": 700,
            "booked_seats": ["C4", "C5", "D5", "D6"],
            "total_seats": 60,
        },
        {
            "showtime_id": "show-102",
            "movie_id": "mov-001",
            "theater_name": "INOX Laserplex",
            "screen_name": "Audi 2 - Laser",
            "city": "Mumbai",
            "show_date": date_1,
            "show_time": "09:15 PM",
            "format": "IMAX 3D",
            "price_standard": 300,
            "price_premium": 480,
            "price_recliner": 750,
            "booked_seats": ["A3", "A4", "E5"],
            "total_seats": 60,
        },
        {
            "showtime_id": "show-103",
            "movie_id": "mov-001",
            "theater_name": "AMB Cinemas",
            "screen_name": "Screen 4 - Dolby",
            "city": "Hyderabad",
            "show_date": date_2,
            "show_time": "04:00 PM",
            "format": "2D",
            "price_standard": 220,
            "price_premium": 360,
            "price_recliner": 600,
            "booked_seats": ["B2", "B3"],
            "total_seats": 60,
        },
        {
            "showtime_id": "show-201",
            "movie_id": "mov-002",
            "theater_name": "PVR Phoenix Marketcity",
            "screen_name": "Screen 3 - Atmos",
            "city": "Mumbai",
            "show_date": date_1,
            "show_time": "07:00 PM",
            "format": "Dolby Atmos",
            "price_standard": 250,
            "price_premium": 400,
            "price_recliner": 650,
            "booked_seats": ["D4", "D5", "D6"],
            "total_seats": 60,
        },
        {
            "showtime_id": "show-202",
            "movie_id": "mov-002",
            "theater_name": "Cinepolis Nexus",
            "screen_name": "Audi 1",
            "city": "Bengaluru",
            "show_date": date_2,
            "show_time": "08:30 PM",
            "format": "2D",
            "price_standard": 240,
            "price_premium": 380,
            "price_recliner": 620,
            "booked_seats": ["C1", "C2"],
            "total_seats": 60,
        },
        {
            "showtime_id": "show-301",
            "movie_id": "mov-003",
            "theater_name": "PVR 4DX Vega City",
            "screen_name": "4DX Motion Screen",
            "city": "Bengaluru",
            "show_date": date_1,
            "show_time": "08:00 PM",
            "format": "4DX",
            "price_standard": 350,
            "price_premium": 520,
            "price_recliner": 780,
            "booked_seats": ["D3", "D4", "E4", "E5"],
            "total_seats": 60,
        },
        {
            "showtime_id": "show-401",
            "movie_id": "mov-004",
            "theater_name": "INOX Garuda Mall",
            "screen_name": "Screen 2",
            "city": "Bengaluru",
            "show_date": date_2,
            "show_time": "05:15 PM",
            "format": "2D",
            "price_standard": 200,
            "price_premium": 340,
            "price_recliner": 550,
            "booked_seats": ["B5", "B6"],
            "total_seats": 60,
        },
        {
            "showtime_id": "show-501",
            "movie_id": "mov-005",
            "theater_name": "Prasads Multiplex",
            "screen_name": "Screen 5 - PCX",
            "city": "Hyderabad",
            "show_date": date_1,
            "show_time": "07:45 PM",
            "format": "2D",
            "price_standard": 210,
            "price_premium": 350,
            "price_recliner": 580,
            "booked_seats": ["C6", "C7"],
            "total_seats": 60,
        },
        {
            "showtime_id": "show-601",
            "movie_id": "mov-006",
            "theater_name": "Sathyam Cinemas",
            "screen_name": "Main Screen - IMAX",
            "city": "Chennai",
            "show_date": date_3,
            "show_time": "06:45 PM",
            "format": "IMAX 2D",
            "price_standard": 240,
            "price_premium": 390,
            "price_recliner": 640,
            "booked_seats": ["D5", "D6"],
            "total_seats": 60,
        },
    ]

    users = [
        {
            "email": "demo@moviemagic.com",
            "user_id": "usr-demo-001",
            "full_name": "Aarav Sharma",
            "phone": "+919876543210",
            "password_hash": generate_password_hash("demo123"),
            "role": "customer",
            "created_at": today.isoformat(),
        },
        {
            "email": "admin@moviemagic.com",
            "user_id": "usr-admin-001",
            "full_name": "Theater Admin",
            "phone": "+919999900000",
            "password_hash": generate_password_hash("admin123"),
            "role": "admin",
            "created_at": today.isoformat(),
        },
    ]

    return {
        "users": users,
        "movies": movies,
        "showtimes": showtimes,
        "bookings": [],
    }


# ------------------------------------------------------------------------------
# AWS Boto3 Service Layer (DynamoDB + SNS + IAM/STS) with Local Demo Fallback
# ------------------------------------------------------------------------------
class CloudBackend:
    """
    Unified data & notification layer.
    Uses Amazon DynamoDB and Amazon SNS via Boto3 when available,
    or seamlessly falls back to local JSON storage for offline testing.
    """

    def __init__(self):
        self.mode = "local"
        self.aws_error = None
        self.dynamodb = None
        self.sns = None
        self.tables = {}
        self._init_backend()

    def _init_backend(self):
        if STORAGE_MODE == "local":
            self.mode = "local"
            self.aws_error = "Running in forced local demo mode (STORAGE_MODE=local)."
            self._ensure_local_db()
            return

        try:
            self.dynamodb = boto3.resource("dynamodb", region_name=AWS_REGION)
            self.sns = boto3.client("sns", region_name=AWS_REGION)

            table_map = {
                "users": USERS_TABLE_NAME,
                "movies": MOVIES_TABLE_NAME,
                "showtimes": SHOWTIMES_TABLE_NAME,
                "bookings": BOOKINGS_TABLE_NAME,
            }
            for key, name in table_map.items():
                table = self.dynamodb.Table(name)
                # Verify table exists and IAM role/user has DescribeTable permission
                table.load()
                self.tables[key] = table

            self.mode = "aws"
            self.aws_error = None
            self._seed_aws_if_empty()
        except (NoCredentialsError, ClientError, BotoCoreError, Exception) as exc:
            if STORAGE_MODE == "aws":
                raise RuntimeError(f"AWS DynamoDB initialization failed: {exc}") from exc
            self.mode = "local"
            self.aws_error = str(exc)
            self._ensure_local_db()

    # -- Local JSON Fallback Helpers ------------------------------------------
    def _ensure_local_db(self):
        if not os.path.exists(LOCAL_DB_PATH):
            with open(LOCAL_DB_PATH, "w", encoding="utf-8") as f:
                json.dump(get_seed_data(), f, indent=2)

    def _read_local(self):
        self._ensure_local_db()
        with open(LOCAL_DB_PATH, "r", encoding="utf-8") as f:
            return json.load(f)

    def _write_local(self, data):
        with open(LOCAL_DB_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)

    def _seed_aws_if_empty(self):
        """Populate initial movies, showtimes, and demo users into DynamoDB if empty."""
        seed = get_seed_data()
        movies_scan = self.tables["movies"].scan(Limit=1)
        if not movies_scan.get("Items"):
            for movie in seed["movies"]:
                self.tables["movies"].put_item(Item=to_dynamo(movie))
        showtimes_scan = self.tables["showtimes"].scan(Limit=1)
        if not showtimes_scan.get("Items"):
            for show in seed["showtimes"]:
                self.tables["showtimes"].put_item(Item=to_dynamo(show))
        users_scan = self.tables["users"].scan(Limit=1)
        if not users_scan.get("Items"):
            for usr in seed["users"]:
                self.tables["users"].put_item(Item=to_dynamo(usr))

    # -- Users Operations (Partition Key: email) ------------------------------
    def get_user(self, email):
        email = email.strip().lower()
        if self.mode == "aws":
            resp = self.tables["users"].get_item(Key={"email": email})
            item = resp.get("Item")
            return from_dynamo(item) if item else None
        db = self._read_local()
        return next((u for u in db["users"] if u["email"] == email), None)

    def create_user(self, user_item):
        user_item["email"] = user_item["email"].strip().lower()
        if self.mode == "aws":
            self.tables["users"].put_item(
                Item=to_dynamo(user_item),
                ConditionExpression="attribute_not_exists(email)",
            )
            return user_item
        db = self._read_local()
        if any(u["email"] == user_item["email"] for u in db["users"]):
            raise ValueError("An account with this email already exists.")
        db["users"].append(user_item)
        self._write_local(db)
        return user_item

    # -- Movies Operations (Partition Key: movie_id) --------------------------
    def list_movies(self):
        if self.mode == "aws":
            resp = self.tables["movies"].scan()
            items = [from_dynamo(i) for i in resp.get("Items", [])]
        else:
            items = self._read_local()["movies"]
        return sorted(items, key=lambda m: (not m.get("is_featured", False), m.get("title", "")))

    def get_movie(self, movie_id):
        if self.mode == "aws":
            resp = self.tables["movies"].get_item(Key={"movie_id": movie_id})
            item = resp.get("Item")
            return from_dynamo(item) if item else None
        db = self._read_local()
        return next((m for m in db["movies"] if m["movie_id"] == movie_id), None)

    def add_movie(self, movie_item):
        if self.mode == "aws":
            self.tables["movies"].put_item(Item=to_dynamo(movie_item))
            return movie_item
        db = self._read_local()
        db["movies"].append(movie_item)
        self._write_local(db)
        return movie_item

    # -- Showtimes Operations (Partition Key: showtime_id) --------------------
    def list_showtimes(self, movie_id=None):
        if self.mode == "aws":
            resp = self.tables["showtimes"].scan()
            items = [from_dynamo(i) for i in resp.get("Items", [])]
        else:
            items = self._read_local()["showtimes"]
        if movie_id:
            items = [s for s in items if s.get("movie_id") == movie_id]
        return sorted(items, key=lambda s: (s.get("show_date", ""), s.get("city", ""), s.get("show_time", "")))

    def get_showtime(self, showtime_id):
        if self.mode == "aws":
            resp = self.tables["showtimes"].get_item(Key={"showtime_id": showtime_id})
            item = resp.get("Item")
            return from_dynamo(item) if item else None
        db = self._read_local()
        return next((s for s in db["showtimes"] if s["showtime_id"] == showtime_id), None)

    def add_showtime(self, showtime_item):
        if self.mode == "aws":
            self.tables["showtimes"].put_item(Item=to_dynamo(showtime_item))
            return showtime_item
        db = self._read_local()
        db["showtimes"].append(showtime_item)
        self._write_local(db)
        return showtime_item

    def reserve_seats(self, showtime_id, requested_seats):
        """Reserve seats safely, preventing double booking."""
        show = self.get_showtime(showtime_id)
        if not show:
            raise ValueError("Showtime not found.")

        existing_booked = set(show.get("booked_seats", []))
        conflict = existing_booked.intersection(set(requested_seats))
        if conflict:
            raise ValueError(f"Sorry! Seat(s) {', '.join(sorted(conflict))} were just booked by someone else.")

        updated_seats = sorted(list(existing_booked.union(set(requested_seats))))

        if self.mode == "aws":
            # Optimistic concurrency guard: update only if booked_seats hasn't changed
            self.tables["showtimes"].update_item(
                Key={"showtime_id": showtime_id},
                UpdateExpression="SET booked_seats = :seats",
                ConditionExpression="booked_seats = :expected",
                ExpressionAttributeValues=to_dynamo({
                    ":seats": updated_seats,
                    ":expected": show.get("booked_seats", []),
                }),
            )
        else:
            db = self._read_local()
            for s in db["showtimes"]:
                if s["showtime_id"] == showtime_id:
                    s["booked_seats"] = updated_seats
                    break
            self._write_local(db)
        return updated_seats

    def release_seats(self, showtime_id, seats_to_free):
        """Release seats back when a booking is cancelled."""
        show = self.get_showtime(showtime_id)
        if not show:
            return
        remaining = sorted(list(set(show.get("booked_seats", [])) - set(seats_to_free)))
        if self.mode == "aws":
            self.tables["showtimes"].update_item(
                Key={"showtime_id": showtime_id},
                UpdateExpression="SET booked_seats = :seats",
                ExpressionAttributeValues=to_dynamo({":seats": remaining}),
            )
        else:
            db = self._read_local()
            for s in db["showtimes"]:
                if s["showtime_id"] == showtime_id:
                    s["booked_seats"] = remaining
                    break
            self._write_local(db)

    # -- Bookings Operations (Partition Key: booking_id) ----------------------
    def create_booking(self, booking_item):
        if self.mode == "aws":
            self.tables["bookings"].put_item(Item=to_dynamo(booking_item))
            return booking_item
        db = self._read_local()
        db["bookings"].append(booking_item)
        self._write_local(db)
        return booking_item

    def get_booking(self, booking_id):
        if self.mode == "aws":
            resp = self.tables["bookings"].get_item(Key={"booking_id": booking_id})
            item = resp.get("Item")
            return from_dynamo(item) if item else None
        db = self._read_local()
        return next((b for b in db["bookings"] if b["booking_id"] == booking_id), None)

    def list_bookings(self, user_email=None):
        if self.mode == "aws":
            resp = self.tables["bookings"].scan()
            items = [from_dynamo(i) for i in resp.get("Items", [])]
        else:
            items = self._read_local()["bookings"]
        if user_email:
            items = [b for b in items if b.get("user_email") == user_email.lower()]
        return sorted(items, key=lambda b: b.get("booked_at", ""), reverse=True)

    def cancel_booking(self, booking_id):
        if self.mode == "aws":
            self.tables["bookings"].update_item(
                Key={"booking_id": booking_id},
                UpdateExpression="SET booking_status = :st",
                ExpressionAttributeValues={":st": "CANCELLED"},
            )
        else:
            db = self._read_local()
            for b in db["bookings"]:
                if b["booking_id"] == booking_id:
                    b["booking_status"] = "CANCELLED"
                    break
            self._write_local(db)

    # -- Amazon SNS Notification Operations -----------------------------------
    def send_sns_notification(self, subject, message):
        """
        Publish an alert to Amazon SNS Topic when SNS_TOPIC_ARN is configured.
        Returns a tuple (sent: bool, info: str).
        """
        if not SNS_TOPIC_ARN:
            return False, "SNS_TOPIC_ARN not configured (simulated locally)"

        try:
            sns_client = self.sns or boto3.client("sns", region_name=AWS_REGION)
            response = sns_client.publish(
                TopicArn=SNS_TOPIC_ARN,
                Subject=subject[:100],
                Message=message,
            )
            return True, response.get("MessageId", "sent")
        except (NoCredentialsError, ClientError, BotoCoreError, Exception) as exc:
            return False, f"SNS Error: {exc}"

    def subscribe_email_to_sns(self, email):
        """Subscribe an email address to the Movie Magic Amazon SNS Topic."""
        if not SNS_TOPIC_ARN:
            return False, "SNS_TOPIC_ARN is not configured in .env."
        try:
            sns_client = self.sns or boto3.client("sns", region_name=AWS_REGION)
            resp = sns_client.subscribe(
                TopicArn=SNS_TOPIC_ARN,
                Protocol="email",
                Endpoint=email.strip(),
            )
            return True, resp.get("SubscriptionArn", "pending confirmation")
        except (NoCredentialsError, ClientError, BotoCoreError, Exception) as exc:
            return False, str(exc)

    def get_aws_health(self):
        """Inspect live AWS IAM, DynamoDB, and SNS status for the Admin panel."""
        status = {
            "storage_mode": self.mode,
            "aws_region": AWS_REGION,
            "aws_error": self.aws_error,
            "sns_topic_configured": bool(SNS_TOPIC_ARN),
            "sns_topic_arn": SNS_TOPIC_ARN or "Not set",
            "iam_identity": "Not connected (Local Demo Mode)",
            "tables": {
                USERS_TABLE_NAME: "Local Fallback",
                MOVIES_TABLE_NAME: "Local Fallback",
                SHOWTIMES_TABLE_NAME: "Local Fallback",
                BOOKINGS_TABLE_NAME: "Local Fallback",
            },
        }
        if self.mode == "aws":
            try:
                sts = boto3.client("sts", region_name=AWS_REGION)
                ident = sts.get_caller_identity()
                status["iam_identity"] = ident.get("Arn", "Connected")
            except Exception as exc:
                status["iam_identity"] = f"Unavailable ({exc})"

            for key, tbl in self.tables.items():
                status["tables"][tbl.table_name] = tbl.table_status or "ACTIVE"
        return status


backend = CloudBackend()


# ------------------------------------------------------------------------------
# Smart Seat Pricing & Seat Recommendation Engine
# ------------------------------------------------------------------------------
def get_seat_price(seat_code, showtime):
    row_letter = seat_code[0].upper()
    tier_name, price_key = ROW_TIERS.get(row_letter, ("Standard", "price_standard"))
    return tier_name, int(showtime.get(price_key, 250))


def recommend_best_seats(showtime, count=2):
    """
    Smart Seat Recommendation Algorithm:
    Scores available seats by proximity to the optimal theater viewing zone
    (Center rows D and C, center columns 4-7) and finds contiguous blocks first.
    """
    count = max(1, min(int(count), 6))
    booked = set(showtime.get("booked_seats", []))
    row_priority = ["D", "C", "E", "B", "F", "A"]  # Center Premium -> Recliner -> Front

    best_block = None
    best_score = -1

    for row_idx, row in enumerate(row_priority):
        row_weight = (len(row_priority) - row_idx) * 20
        for start_col in range(1, 11 - count + 1):
            block = [f"{row}{c}" for c in range(start_col, start_col + count)]
            if any(seat in booked for seat in block):
                continue
            # Distance from ideal center column (5.5)
            center_col = sum(range(start_col, start_col + count)) / count
            center_bonus = 30 - abs(center_col - 5.5) * 6
            score = row_weight + center_bonus
            if score > best_score:
                best_score = score
                best_block = block

    if best_block:
        return best_block

    # Fallback: pick any available individual seats if no contiguous block exists
    fallback = []
    for row in row_priority:
        for col in [5, 6, 4, 7, 3, 8, 2, 9, 1, 10]:
            code = f"{row}{col}"
            if code not in booked:
                fallback.append(code)
                if len(fallback) == count:
                    return fallback
    return fallback


# ------------------------------------------------------------------------------
# Auth Decorators & Template Context
# ------------------------------------------------------------------------------
@app.context_processor
def inject_globals():
    return {
        "current_user": session.get("user"),
        "storage_mode": backend.mode,
        "aws_region": AWS_REGION,
    }


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if "user" not in session:
            flash("Please sign in to continue.", "warning")
            return redirect(url_for("login", next=request.path))
        return fn(*args, **kwargs)
    return wrapper


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = session.get("user")
        if not user:
            flash("Please sign in as an administrator.", "warning")
            return redirect(url_for("login", next=request.path))
        if user.get("role") != "admin":
            flash("Administrator privileges are required to access that page.", "danger")
            return redirect(url_for("index"))
        return fn(*args, **kwargs)
    return wrapper


# ------------------------------------------------------------------------------
# Web Routes
# ------------------------------------------------------------------------------
@app.route("/")
def index():
    movies = backend.list_movies()
    showtimes = backend.list_showtimes()
    featured_movies = [m for m in movies if m.get("is_featured")] or movies[:3]
    genres = sorted({m["genre"] for m in movies})
    languages = sorted({m["language"] for m in movies})
    cities = sorted({s["city"] for s in showtimes})

    return render_template(
        "index.html",
        movies=movies,
        featured_movies=featured_movies,
        genres=genres,
        languages=languages,
        cities=cities,
        showtimes_count=len(showtimes),
    )


@app.route("/movies")
def movies_catalog():
    movies = backend.list_movies()
    showtimes = backend.list_showtimes()

    q = request.args.get("q", "").strip().lower()
    genre = request.args.get("genre", "").strip()
    language = request.args.get("language", "").strip()
    city = request.args.get("city", "").strip()

    city_movie_ids = None
    if city:
        city_movie_ids = {s["movie_id"] for s in showtimes if s["city"].lower() == city.lower()}

    filtered = []
    for m in movies:
        if q:
            haystack = f"{m['title']} {m['genre']} {m['director']} {' '.join(m.get('cast', []))}".lower()
            if q not in haystack:
                continue
        if genre and m["genre"].lower() != genre.lower():
            continue
        if language and m["language"].lower() != language.lower():
            continue
        if city_movie_ids is not None and m["movie_id"] not in city_movie_ids:
            continue
        filtered.append(m)

    all_genres = sorted({m["genre"] for m in movies})
    all_languages = sorted({m["language"] for m in movies})
    all_cities = sorted({s["city"] for s in showtimes})

    return render_template(
        "movies.html",
        movies=filtered,
        genres=all_genres,
        languages=all_languages,
        cities=all_cities,
        selected={"q": q, "genre": genre, "language": language, "city": city},
    )


@app.route("/movie/<movie_id>")
def movie_detail(movie_id):
    movie = backend.get_movie(movie_id)
    if not movie:
        flash("Movie not found.", "danger")
        return redirect(url_for("movies_catalog"))

    showtimes = backend.list_showtimes(movie_id=movie_id)
    selected_city = request.args.get("city", "").strip()
    cities = sorted({s["city"] for s in showtimes})

    if selected_city:
        showtimes = [s for s in showtimes if s["city"].lower() == selected_city.lower()]

    for s in showtimes:
        booked_count = len(s.get("booked_seats", []))
        s["available_seats"] = max(0, int(s.get("total_seats", 60)) - booked_count)

    return render_template(
        "movie_detail.html",
        movie=movie,
        showtimes=showtimes,
        cities=cities,
        selected_city=selected_city,
    )


@app.route("/book/<showtime_id>", methods=["GET", "POST"])
@login_required
def seat_selection(showtime_id):
    showtime = backend.get_showtime(showtime_id)
    if not showtime:
        flash("Showtime not found.", "danger")
        return redirect(url_for("movies_catalog"))

    movie = backend.get_movie(showtime["movie_id"])

    if request.method == "POST":
        raw_seats = request.form.get("selected_seats", "").strip()
        payment_method = request.form.get("payment_method", "UPI").strip()
        seats = sorted({s.strip().upper() for s in raw_seats.split(",") if s.strip()})

        if not seats:
            flash("Please select at least 1 seat before confirming your booking.", "warning")
            return redirect(url_for("seat_selection", showtime_id=showtime_id))

        if len(seats) > 6:
            flash("You can book up to 6 seats per transaction.", "warning")
            return redirect(url_for("seat_selection", showtime_id=showtime_id))

        # Validate seat codes
        valid_codes = {f"{r}{c}" for r in SEAT_ROWS for c in SEAT_COLS}
        if not all(s in valid_codes for s in seats):
            flash("Invalid seat selection detected.", "danger")
            return redirect(url_for("seat_selection", showtime_id=showtime_id))

        try:
            backend.reserve_seats(showtime_id, seats)
        except ValueError as err:
            flash(str(err), "danger")
            return redirect(url_for("seat_selection", showtime_id=showtime_id))

        ticket_subtotal = sum(get_seat_price(s, showtime)[1] for s in seats)
        convenience_fee = CONVENIENCE_FEE_PER_TICKET * len(seats)
        grand_total = ticket_subtotal + convenience_fee

        booking_id = f"MM-{datetime.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"
        user = session["user"]

        sns_subject = f"Movie Magic Ticket Confirmed: {movie['title']} ({booking_id})"
        sns_body = (
            f"Hello {user['full_name']},\n\n"
            f"Your Movie Magic booking is CONFIRMED!\n"
            f"Booking ID: {booking_id}\n"
            f"Movie: {movie['title']} ({showtime['format']})\n"
            f"Theater: {showtime['theater_name']} - {showtime['screen_name']} ({showtime['city']})\n"
            f"Showtime: {showtime['show_date']} at {showtime['show_time']}\n"
            f"Seats: {', '.join(seats)}\n"
            f"Total Paid: INR {grand_total} via {payment_method}\n\n"
            f"Enjoy the show with Movie Magic!"
        )
        sns_sent, sns_info = backend.send_sns_notification(sns_subject, sns_body)

        booking_item = {
            "booking_id": booking_id,
            "user_email": user["email"],
            "user_name": user["full_name"],
            "movie_id": movie["movie_id"],
            "movie_title": movie["title"],
            "showtime_id": showtime_id,
            "theater_name": showtime["theater_name"],
            "screen_name": showtime["screen_name"],
            "city": showtime["city"],
            "show_date": showtime["show_date"],
            "show_time": showtime["show_time"],
            "seats": seats,
            "seat_count": len(seats),
            "total_amount": ticket_subtotal,
            "convenience_fee": convenience_fee,
            "grand_total": grand_total,
            "payment_method": payment_method,
            "booking_status": "CONFIRMED",
            "qr_token": uuid.uuid4().hex[:12].upper(),
            "sns_notified": sns_sent,
            "sns_message_id": sns_info,
            "booked_at": datetime.now().isoformat(),
        }
        backend.create_booking(booking_item)
        flash(f"Booking {booking_id} confirmed! Enjoy your movie.", "success")
        return redirect(url_for("booking_confirmation", booking_id=booking_id))

    recommended = recommend_best_seats(showtime, count=2)
    return render_template(
        "seat_selection.html",
        movie=movie,
        showtime=showtime,
        seat_rows=SEAT_ROWS,
        seat_cols=SEAT_COLS,
        row_tiers=ROW_TIERS,
        convenience_fee=CONVENIENCE_FEE_PER_TICKET,
        recommended_seats=recommended,
    )


@app.route("/api/recommend-seats/<showtime_id>")
def api_recommend_seats(showtime_id):
    showtime = backend.get_showtime(showtime_id)
    if not showtime:
        return jsonify({"error": "Showtime not found"}), 404
    count = request.args.get("count", 2, type=int)
    seats = recommend_best_seats(showtime, count=count)
    return jsonify({"recommended_seats": seats, "count": len(seats)})


@app.route("/api/showtimes/<showtime_id>/seats")
def api_showtime_seats(showtime_id):
    showtime = backend.get_showtime(showtime_id)
    if not showtime:
        return jsonify({"error": "Showtime not found"}), 404
    return jsonify({
        "showtime_id": showtime_id,
        "booked_seats": showtime.get("booked_seats", []),
        "available_count": int(showtime.get("total_seats", 60)) - len(showtime.get("booked_seats", [])),
    })


@app.route("/booking/<booking_id>")
@login_required
def booking_confirmation(booking_id):
    booking = backend.get_booking(booking_id)
    if not booking:
        flash("Booking not found.", "danger")
        return redirect(url_for("my_bookings"))

    user = session["user"]
    if booking["user_email"] != user["email"] and user.get("role") != "admin":
        flash("You do not have permission to view that ticket.", "danger")
        return redirect(url_for("my_bookings"))

    return render_template("booking_confirmation.html", booking=booking)


@app.route("/booking/<booking_id>/cancel", methods=["POST"])
@login_required
def cancel_booking(booking_id):
    booking = backend.get_booking(booking_id)
    if not booking:
        flash("Booking not found.", "danger")
        return redirect(url_for("my_bookings"))

    user = session["user"]
    if booking["user_email"] != user["email"] and user.get("role") != "admin":
        flash("Unauthorized action.", "danger")
        return redirect(url_for("my_bookings"))

    if booking["booking_status"] == "CANCELLED":
        flash("This booking is already cancelled.", "info")
        return redirect(url_for("booking_confirmation", booking_id=booking_id))

    backend.cancel_booking(booking_id)
    backend.release_seats(booking["showtime_id"], booking.get("seats", []))

    sns_subject = f"Movie Magic Booking Cancelled: {booking_id}"
    sns_body = (
        f"Hello {booking['user_name']},\n\n"
        f"Your booking {booking_id} for {booking['movie_title']} on "
        f"{booking['show_date']} at {booking['show_time']} has been CANCELLED.\n"
        f"Released Seats: {', '.join(booking.get('seats', []))}\n"
        f"Refund of INR {booking['grand_total']} will be processed to {booking['payment_method']}."
    )
    backend.send_sns_notification(sns_subject, sns_body)
    flash(f"Booking {booking_id} cancelled and seats released.", "info")
    return redirect(url_for("booking_confirmation", booking_id=booking_id))


@app.route("/my-bookings")
@login_required
def my_bookings():
    user = session["user"]
    bookings = backend.list_bookings(user_email=user["email"])
    return render_template("my_bookings.html", bookings=bookings)


# ------------------------------------------------------------------------------
# Authentication Routes
# ------------------------------------------------------------------------------
@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        phone = request.form.get("phone", "").strip()
        password = request.form.get("password", "")
        subscribe_sns = request.form.get("subscribe_sns") == "on"

        if not full_name or not email or len(password) < 6:
            flash("Please provide your name, a valid email, and a password of at least 6 characters.", "warning")
            return render_template("register.html")

        user_item = {
            "email": email,
            "user_id": f"usr-{uuid.uuid4().hex[:8]}",
            "full_name": full_name,
            "phone": phone or "+910000000000",
            "password_hash": generate_password_hash(password),
            "role": "customer",
            "created_at": datetime.now().isoformat(),
        }
        try:
            backend.create_user(user_item)
        except (ValueError, ClientError):
            flash("An account with this email already exists. Please sign in.", "danger")
            return render_template("register.html")

        if subscribe_sns and SNS_TOPIC_ARN:
            ok, info = backend.subscribe_email_to_sns(email)
            if ok:
                flash("Account created! Check your email to confirm Amazon SNS ticket alerts.", "success")
            else:
                flash(f"Account created! (SNS subscription note: {info})", "info")
        else:
            flash("Account created successfully! Welcome to Movie Magic.", "success")

        session["user"] = {
            "email": user_item["email"],
            "user_id": user_item["user_id"],
            "full_name": user_item["full_name"],
            "role": user_item["role"],
        }
        return redirect(url_for("index"))

    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        next_url = request.form.get("next") or url_for("index")

        user = backend.get_user(email)
        if not user or not check_password_hash(user["password_hash"], password):
            flash("Invalid email or password. Please try again.", "danger")
            return render_template("login.html", next_url=next_url)

        session["user"] = {
            "email": user["email"],
            "user_id": user["user_id"],
            "full_name": user["full_name"],
            "role": user.get("role", "customer"),
        }
        flash(f"Welcome back, {user['full_name']}!", "success")
        return redirect(next_url)

    return render_template("login.html", next_url=request.args.get("next", ""))


@app.route("/logout")
def logout():
    session.pop("user", None)
    flash("You have been signed out.", "info")
    return redirect(url_for("index"))


# ------------------------------------------------------------------------------
# Admin & AWS Integration Dashboard
# ------------------------------------------------------------------------------
@app.route("/admin")
@admin_required
def admin_dashboard():
    movies = backend.list_movies()
    showtimes = backend.list_showtimes()
    bookings = backend.list_bookings()
    aws_health = backend.get_aws_health()

    confirmed_bookings = [b for b in bookings if b.get("booking_status") == "CONFIRMED"]
    total_revenue = sum(int(b.get("grand_total", 0)) for b in confirmed_bookings)
    total_tickets = sum(int(b.get("seat_count", 0)) for b in confirmed_bookings)

    return render_template(
        "admin.html",
        movies=movies,
        showtimes=showtimes,
        bookings=bookings[:20],
        aws_health=aws_health,
        stats={
            "movies_count": len(movies),
            "showtimes_count": len(showtimes),
            "bookings_count": len(confirmed_bookings),
            "total_tickets": total_tickets,
            "total_revenue": total_revenue,
        },
    )


@app.route("/admin/add-movie", methods=["POST"])
@admin_required
def admin_add_movie():
    title = request.form.get("title", "").strip()
    genre = request.form.get("genre", "Action").strip()
    language = request.form.get("language", "English").strip()
    duration_mins = request.form.get("duration_mins", 130, type=int)
    rating = request.form.get("rating", "UA").strip()
    imdb_score = request.form.get("imdb_score", "8.2").strip()
    director = request.form.get("director", "Movie Magic Studios").strip()
    cast_raw = request.form.get("cast", "Lead Actor, Supporting Cast").strip()
    synopsis = request.form.get("synopsis", "").strip()
    trailer_badge = request.form.get("trailer_badge", "2D").strip()
    is_featured = request.form.get("is_featured") == "on"

    if not title or not synopsis:
        flash("Movie title and synopsis are required.", "warning")
        return redirect(url_for("admin_dashboard"))

    movie_id = f"mov-{uuid.uuid4().hex[:6]}"
    movie_item = {
        "movie_id": movie_id,
        "title": title,
        "genre": genre,
        "language": language,
        "duration_mins": duration_mins,
        "rating": rating,
        "imdb_score": imdb_score,
        "release_date": datetime.now().strftime("%Y-%m-%d"),
        "director": director,
        "cast": [c.strip() for c in cast_raw.split(",") if c.strip()],
        "synopsis": synopsis,
        "trailer_badge": trailer_badge,
        "is_featured": is_featured,
        "poster_url": make_svg_poster(title, genre, "#0f172a", "#0284c7", trailer_badge.upper()),
    }
    backend.add_movie(movie_item)
    flash(f"Added movie '{title}' ({movie_id})!", "success")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/add-showtime", methods=["POST"])
@admin_required
def admin_add_showtime():
    movie_id = request.form.get("movie_id", "").strip()
    theater_name = request.form.get("theater_name", "").strip()
    screen_name = request.form.get("screen_name", "Screen 1").strip()
    city = request.form.get("city", "Bengaluru").strip()
    show_date = request.form.get("show_date", datetime.now().strftime("%Y-%m-%d")).strip()
    show_time = request.form.get("show_time", "07:00 PM").strip()
    fmt = request.form.get("format", "2D").strip()
    price_standard = request.form.get("price_standard", 250, type=int)
    price_premium = request.form.get("price_premium", 400, type=int)
    price_recliner = request.form.get("price_recliner", 650, type=int)

    if not movie_id or not theater_name:
        flash("Movie and theater name are required.", "warning")
        return redirect(url_for("admin_dashboard"))

    showtime_id = f"show-{uuid.uuid4().hex[:6]}"
    showtime_item = {
        "showtime_id": showtime_id,
        "movie_id": movie_id,
        "theater_name": theater_name,
        "screen_name": screen_name,
        "city": city,
        "show_date": show_date,
        "show_time": show_time,
        "format": fmt,
        "price_standard": price_standard,
        "price_premium": price_premium,
        "price_recliner": price_recliner,
        "booked_seats": [],
        "total_seats": 60,
    }
    backend.add_showtime(showtime_item)
    flash(f"Scheduled showtime '{showtime_id}' at {theater_name}!", "success")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/test-sns", methods=["POST"])
@admin_required
def admin_test_sns():
    subject = "Movie Magic - Amazon SNS Test Alert"
    message = (
        f"This is a test notification from Movie Magic Smart Movie Ticket Booking System.\n"
        f"Timestamp: {datetime.now().isoformat()}\n"
        f"Storage Mode: {backend.mode.upper()}\n"
        f"Region: {AWS_REGION}"
    )
    ok, info = backend.send_sns_notification(subject, message)
    if ok:
        flash(f"Amazon SNS notification sent! MessageId: {info}", "success")
    else:
        flash(f"SNS test result: {info}", "warning")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/subscribe-sns", methods=["POST"])
@admin_required
def admin_subscribe_sns():
    email = request.form.get("sns_email", "").strip()
    if not email:
        flash("Enter an email address to subscribe.", "warning")
        return redirect(url_for("admin_dashboard"))
    ok, info = backend.subscribe_email_to_sns(email)
    if ok:
        flash(f"Subscription request sent to {email} ({info}). Check inbox to confirm!", "success")
    else:
        flash(f"Could not subscribe email: {info}", "warning")
    return redirect(url_for("admin_dashboard"))


# Health check endpoint for AWS EC2 / Application Load Balancer
@app.route("/health")
def health_check():
    return jsonify({
        "status": "healthy",
        "app": "Movie Magic",
        "storage_mode": backend.mode,
        "region": AWS_REGION,
    })


if __name__ == "__main__":
    port = int(os.getenv("PORT", 5000))
    debug = os.getenv("FLASK_DEBUG", "true").lower() == "true"
    app.run(host="0.0.0.0", port=port, debug=debug)
