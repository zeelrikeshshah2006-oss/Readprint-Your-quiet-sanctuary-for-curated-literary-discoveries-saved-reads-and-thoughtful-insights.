import os
import re
import json
import hmac
import hashlib
import secrets
import random
import smtplib
from email.message import EmailMessage
import requests
import numpy as np
import anthropic

from fastapi import FastAPI, HTTPException, Header
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
from pathlib import Path
from typing import Optional, List
from dotenv import load_dotenv
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

load_dotenv()

def _clean_api_key(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    v = value.strip()
    lower = v.lower()
    if (
        not v
        or "paste" in lower
        or "your_key" in lower
        or "your-key" in lower
        or "placeholder" in lower
        or "replace_me" in lower
    ):
        return None
    return v


GOOGLE_BOOKS_API_KEY = _clean_api_key(os.getenv("GOOGLE_BOOKS_API_KEY"))
RAPIDAPI_KEY = _clean_api_key(os.getenv("RAPIDAPI_KEY"))
ANTHROPIC_API_KEY = _clean_api_key(os.getenv("ANTHROPIC_API_KEY"))

SMTP_HOST = (os.getenv("SMTP_HOST") or "smtp.gmail.com").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT") or 587)
SMTP_USER = _clean_api_key(os.getenv("SMTP_USER"))
_raw_smtp_pw = _clean_api_key(os.getenv("SMTP_PASSWORD"))
SMTP_PASSWORD = _raw_smtp_pw.replace(" ", "") if _raw_smtp_pw else None
OWNER_EMAIL = _clean_api_key(os.getenv("OWNER_EMAIL")) or SMTP_USER


def _smtp_configured() -> bool:
    return bool(SMTP_HOST and SMTP_USER and SMTP_PASSWORD)


def _send_email(to_email: str, subject: str, body_text: str, body_html: Optional[str] = None) -> tuple[bool, str]:
    """Send an email via SMTP. Returns (sent, status_code)."""
    if not _smtp_configured():
        return False, "not_configured"
    if not to_email:
        return False, "missing_recipient"
    try:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = f"ReadPrint <{SMTP_USER}>"
        msg["To"] = to_email
        msg.set_content(body_text)
        if body_html:
            msg.add_alternative(body_html, subtype="html")

        if SMTP_PORT == 465:
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=10) as server:
                server.login(SMTP_USER, SMTP_PASSWORD)
                server.send_message(msg)
        else:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=10) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                server.login(SMTP_USER, SMTP_PASSWORD)
                server.send_message(msg)
        return True, "sent"
    except Exception as e:
        print(f"Email send error to {to_email}: {e}")
        return False, "failed"

app = FastAPI(title="ReadPrint API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def disable_static_cache(request, call_next):
    response = await call_next(request)
    path = request.url.path
    if (
        path in ("/", "/explore", "/genre", "/saved", "/read", "/details", "/login")
        or path.endswith((".html", ".js", ".css"))
    ):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    return response

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

# Serve HTML/CSS/JS from the static folder
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# Lazy-load SentenceTransformer ONLY when explicitly enabled (USE_SENTENCE_TRANSFORMERS=1)
# Default uses lightweight scikit-learn TF-IDF so the app runs easily under 512MB RAM on Render Free tier.
_USE_ST = os.getenv("USE_SENTENCE_TRANSFORMERS", "").strip() == "1"
_embedding_model = None


def _get_embedding_model():
    global _embedding_model
    if _USE_ST and _embedding_model is None:
        try:
            from sentence_transformers import SentenceTransformer
            print("Loading sentence transformer model...")
            _embedding_model = SentenceTransformer("all-MiniLM-L6-v2")
            print("Model ready")
        except Exception as e:
            print(f"SentenceTransformer unavailable ({e}); using TF-IDF.")
            return None
    return _embedding_model


def _compute_similarity_scores(rated_texts: List[str], weights: np.ndarray, candidate_texts: List[str]) -> np.ndarray:
    model = _get_embedding_model()
    if model is not None:
        rated_embeddings = model.encode(rated_texts)
        taste_vector = np.average(rated_embeddings, axis=0, weights=weights)
        candidate_embeddings = model.encode(candidate_texts)
        return cosine_similarity([taste_vector], candidate_embeddings)[0]

    vectorizer = TfidfVectorizer(stop_words="english", max_features=5000, ngram_range=(1, 2))
    matrix = vectorizer.fit_transform(rated_texts + candidate_texts)
    n_rated = len(rated_texts)
    rated_vecs = matrix[:n_rated].toarray()
    candidate_vecs = matrix[n_rated:].toarray()
    taste_vector = np.average(rated_vecs, axis=0, weights=weights)
    return cosine_similarity([taste_vector], candidate_vecs)[0]

claude_client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY) if ANTHROPIC_API_KEY else None

book_cache = {}
ACCOUNTS_FILE = BASE_DIR / "accounts.json"


# ───────────── Local Auth Helpers ─────────────

def _load_json_file(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _save_json_file(path: Path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def _hash_password(password: str, salt_hex: Optional[str] = None):
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1)
    return salt.hex(), dk.hex()


def _verify_password(password: str, salt_hex: str, hash_hex: str) -> bool:
    _, candidate = _hash_password(password, salt_hex)
    return hmac.compare_digest(candidate, hash_hex)


def _get_session_account(authorization: Optional[str]):
    if not authorization or not authorization.lower().startswith("bearer "):
        return None, None
    token = authorization.split(" ", 1)[1].strip()
    if not token:
        return None, None
    store = _load_json_file(ACCOUNTS_FILE, {"users": {}, "sessions": {}})
    email = store.get("sessions", {}).get(token)
    if not email or email not in store.get("users", {}):
        return None, None
    return store, email


# ───────────── Models ─────────────

class RatingItem(BaseModel):
    title: str
    author: str
    description: str
    rating: int  # 1 to 5


class RecommendRequest(BaseModel):
    ratings: List[RatingItem]
    max_results: Optional[int] = 8


class RegisterRequest(BaseModel):
    name: str
    email: str
    password: str


class LoginRequest(BaseModel):
    email: str
    password: str


class LibrarySyncRequest(BaseModel):
    saved_books: list = []
    read_books: list = []


class InsightsRequest(BaseModel):
    title: str
    author: str = "Unknown Author"
    description: str = ""
    categories: List[str] = []
    page_count: Optional[int] = None
    published_date: str = ""
    previous_angle: Optional[str] = None


class SavedNotifyRequest(BaseModel):
    action: str = "saved"  # saved | read | removed_saved | removed_read
    title: str
    author: str = ""
    page_count: str = ""


# ───────────── Pages ─────────────

@app.get("/")
def page_landing():
    return FileResponse(STATIC_DIR / "Landingpage.html")


@app.get("/explore")
def page_explore():
    return FileResponse(STATIC_DIR / "explore.html")


@app.get("/genre")
def page_genre():
    return FileResponse(STATIC_DIR / "genre.html")


@app.get("/saved")
def page_saved():
    return FileResponse(STATIC_DIR / "saved books.html")


@app.get("/read")
def page_read():
    return FileResponse(STATIC_DIR / "saved books.html")


@app.get("/details")
def page_details():
    return FileResponse(STATIC_DIR / "details.html")


@app.get("/login")
def page_login():
    return FileResponse(STATIC_DIR / "login.html")


@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "model": "all-MiniLM-L6-v2" if (_USE_ST and _embedding_model is not None) else "tfidf-cosine",
    }


# ───────────── API ─────────────

@app.get("/api/search")
def search_books(q: str, max_results: int = 10):
    if not q.strip():
        raise HTTPException(status_code=400, detail="Query cannot be empty.")
    key = f"search:{q.strip().lower()}:{max_results}"
    if key in book_cache:
        return book_cache[key]
    books = _google_books_search(q.strip(), max_results, require_description=False)
    result = {"books": books, "total": len(books)}
    if books:
        book_cache[key] = result
    return result


@app.get("/api/book/{book_id}")
def get_book_detail(book_id: str):
    key = f"book:{book_id}"
    if key in book_cache:
        return book_cache[key]

    if book_id.startswith("ol-"):
        work_key = "/works/" + book_id[3:]
        book = _fetch_open_library_work(work_key)
        if not book:
            raise HTTPException(status_code=404, detail="Book not found.")
        author = book["authors"][0] if book["authors"] else ""
        book["prices"] = {**book["prices"], **_fetch_all_prices(book["title"], author)}
        book_cache[key] = book
        return book

    params = {}
    if GOOGLE_BOOKS_API_KEY:
        params["key"] = GOOGLE_BOOKS_API_KEY

    response = requests.get(
        f"https://www.googleapis.com/books/v1/volumes/{book_id}",
        params=params,
        timeout=8,
    )
    if response.status_code != 200 and GOOGLE_BOOKS_API_KEY:
        response = requests.get(
            f"https://www.googleapis.com/books/v1/volumes/{book_id}",
            timeout=8,
        )
    if response.status_code != 200:
        raise HTTPException(status_code=404, detail="Book not found.")

    book = _parse_google_book(response.json(), require_description=False)
    if not book:
        raise HTTPException(status_code=404, detail="Book not found.")

    author = book["authors"][0] if book["authors"] else ""
    if not book.get("pageCount") or not book.get("publishedDate") or not book.get("isbn"):
        _enrich_missing_metadata(book)
    book["prices"] = {**book["prices"], **_fetch_all_prices(book["title"], author)}

    book_cache[key] = book
    return book


@app.post("/api/recommend")
def recommend_books(request: RecommendRequest):
    if not request.ratings:
        raise HTTPException(status_code=400, detail="Provide at least one rated book.")

    # 1. Validate rating weights
    weights = np.array([r.rating for r in request.ratings], dtype=float)
    if weights.sum() == 0:
        raise HTTPException(status_code=400, detail="Ratings must be 1-5.")
    weights = weights / weights.sum()

    # 2. Candidate pool from Google Books / Open Library
    candidates = []
    seen = {r.title.lower() for r in request.ratings}
    for query in _build_candidate_queries(request.ratings):
        for book in _google_books_search(query, 10):
            k = book["title"].lower()
            if k not in seen:
                seen.add(k)
                candidates.append(book)
        if len(candidates) >= 50:
            break

    if not candidates:
        raise HTTPException(status_code=404, detail="Could not find candidate books.")

    # 3. Compute taste-vector similarity (lightweight TF-IDF by default, or MiniLM if enabled)
    rated_texts = [f"{r.title} {r.author} {r.description}" for r in request.ratings]
    candidate_texts = [f"{c['title']} {' '.join(c.get('authors') or [])} {c['description']}" for c in candidates]
    scores = _compute_similarity_scores(rated_texts, weights, candidate_texts)
    top_indices = np.argsort(scores)[::-1][: request.max_results]

    top_books = []
    for idx in top_indices:
        book = candidates[idx].copy()
        book["match_score"] = round(float(scores[idx]), 4)
        book["match_percent"] = round(float(scores[idx]) * 100)
        top_books.append(book)

    # 6. Claude review + teaser
    for book in top_books:
        author = book["authors"][0] if book["authors"] else "Unknown"
        ai = _generate_ai_review(book["title"], author, book["description"], request.ratings)
        book["ai_review"] = ai["review"]
        book["ai_plot_teaser"] = ai["teaser"]

    # 7. Live prices for top 3 only (keeps it fast)
    for book in top_books[:3]:
        author = book["authors"][0] if book["authors"] else ""
        book["prices"] = {**book["prices"], **_fetch_all_prices(book["title"], author)}

    return {
        "recommendations": top_books,
        "total": len(top_books),
        "taste_summary": _build_taste_summary(request.ratings),
    }


@app.get("/api/trending")
def trending_books(genre: str = "bestseller fiction", max_results: int = 12):
    key = f"trending:{genre}:{max_results}"
    if key in book_cache:
        return book_cache[key]
    books = _google_books_search(genre, max_results, require_description=False)
    result = {"books": books}
    if books:
        book_cache[key] = result
    return result


@app.get("/api/genre/{genre_name}")
def books_by_genre(genre_name: str, max_results: int = 12):
    key = f"genre:{genre_name}:{max_results}"
    if key in book_cache:
        return book_cache[key]
    books = _google_books_search(f"subject:{genre_name}", max_results, require_description=False)
    result = {
        "genre": genre_name,
        "books": books,
    }
    if books:
        book_cache[key] = result
    return result


# ───────────── Newsletter, Auth & Book Insights ─────────────

@app.get("/api/email/status")
def email_status():
    return {
        "configured": _smtp_configured(),
        "smtp_host": SMTP_HOST if _smtp_configured() else None,
        "owner_email_set": bool(OWNER_EMAIL),
    }


@app.post("/api/notify/saved")
def notify_saved_book(request: SavedNotifyRequest, authorization: Optional[str] = Header(default=None)):
    title = request.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="Book title is required.")

    store, account_email = _get_session_account(authorization)
    recipient = account_email or OWNER_EMAIL
    action = request.action.strip().lower()

    if action == "read":
        subject = f'ReadPrint: Marked "{title}" as Already Read'
        summary = f'You marked "{title}"' + (f" by {request.author}" if request.author else "") + " as Already Read on ReadPrint."
    elif action.startswith("removed"):
        subject = f'ReadPrint: Removed "{title}" from your bookshelf'
        summary = f'You removed "{title}" from your ReadPrint bookshelf.'
    else:
        subject = f'ReadPrint: Added "{title}" to Saved Books'
        summary = f'You added "{title}"' + (f" by {request.author}" if request.author else "") + " to your Saved Books on ReadPrint."

    if request.page_count:
        summary += f"\nLength: {request.page_count} pages"

    sent, status = _send_email(recipient, subject, summary + "\n\nVisit your bookshelf anytime on ReadPrint.")
    return {
        "notified": True,
        "action": action,
        "title": title,
        "email_sent": sent,
        "email_status": status,
        "recipient": recipient if sent else None,
    }


@app.post("/api/auth/register")
def register_account(request: RegisterRequest):
    name = request.name.strip()
    email = request.email.strip().lower()
    password = request.password
    if not name:
        raise HTTPException(status_code=400, detail="Please enter your name.")
    if not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email):
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")
    if len(password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters.")

    store = _load_json_file(ACCOUNTS_FILE, {"users": {}, "sessions": {}})
    if email in store["users"]:
        raise HTTPException(status_code=409, detail="An account with this email already exists.")

    salt, pw_hash = _hash_password(password)
    store["users"][email] = {
        "name": name,
        "email": email,
        "salt": salt,
        "password_hash": pw_hash,
        "saved_books": [],
        "read_books": [],
    }
    token = secrets.token_urlsafe(32)
    store["sessions"][token] = email
    _save_json_file(ACCOUNTS_FILE, store)

    welcome_sent, welcome_status = _send_email(
        email,
        "Welcome to your ReadPrint Account",
        f"Hi {name},\n\nYour ReadPrint account is ready! Your Saved Books and Already Read list will now stay saved to your account.\n\nHappy reading,\nReadPrint",
        (
            "<div style='font-family:Georgia,serif;background:#fff8f2;padding:28px;color:#2b211a;border-radius:12px;'>"
            f"<h2 style='color:#b15f00;margin-top:0;'>Welcome to ReadPrint, {name}!</h2>"
            "<p>Your personal account has been created successfully.</p>"
            "<p>Your <strong>Saved Books</strong> and <strong>Already Read</strong> shelf will now stay saved to your account.</p>"
            "<p style='margin-top:20px;color:#7c6756;'>Happy reading,<br><strong>The ReadPrint Sanctuary</strong></p>"
            "</div>"
        ),
    )
    if OWNER_EMAIL and OWNER_EMAIL.lower() != email:
        _send_email(OWNER_EMAIL, f"New ReadPrint Account: {name}", f"{name} ({email}) just created an account on ReadPrint.")

    return {
        "token": token,
        "user": {"name": name, "email": email},
        "saved_books": [],
        "read_books": [],
        "email_sent": welcome_sent,
        "email_status": welcome_status,
    }


@app.post("/api/auth/login")
def login_account(request: LoginRequest):
    email = request.email.strip().lower()
    password = request.password
    store = _load_json_file(ACCOUNTS_FILE, {"users": {}, "sessions": {}})
    user = store.get("users", {}).get(email)
    if not user or not _verify_password(password, user["salt"], user["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid email or password.")

    token = secrets.token_urlsafe(32)
    store.setdefault("sessions", {})[token] = email
    _save_json_file(ACCOUNTS_FILE, store)

    return {
        "token": token,
        "user": {"name": user["name"], "email": user["email"]},
        "saved_books": user.get("saved_books", []),
        "read_books": user.get("read_books", []),
    }


@app.post("/api/auth/logout")
def logout_account(authorization: Optional[str] = Header(default=None)):
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
        store = _load_json_file(ACCOUNTS_FILE, {"users": {}, "sessions": {}})
        if token in store.get("sessions", {}):
            store["sessions"].pop(token, None)
            _save_json_file(ACCOUNTS_FILE, store)
    return {"status": "signed_out"}


@app.get("/api/auth/me")
def get_me(authorization: Optional[str] = Header(default=None)):
    store, email = _get_session_account(authorization)
    if not email:
        raise HTTPException(status_code=401, detail="Not signed in.")
    user = store["users"][email]
    return {
        "user": {"name": user["name"], "email": user["email"]},
        "saved_books": user.get("saved_books", []),
        "read_books": user.get("read_books", []),
    }


@app.put("/api/auth/library")
def sync_library(request: LibrarySyncRequest, authorization: Optional[str] = Header(default=None)):
    store, email = _get_session_account(authorization)
    if not email:
        raise HTTPException(status_code=401, detail="Not signed in.")
    store["users"][email]["saved_books"] = request.saved_books
    store["users"][email]["read_books"] = request.read_books
    _save_json_file(ACCOUNTS_FILE, store)
    return {"status": "synced", "saved_count": len(request.saved_books), "read_count": len(request.read_books)}


@app.get("/api/rating")
def get_book_rating(title: str, author: str = ""):
    title_clean = title.strip()
    if not title_clean:
        raise HTTPException(status_code=400, detail="Title is required.")
    cache_key = f"rating:{title_clean.lower()}:{author.strip().lower()}"
    if cache_key in book_cache:
        return book_cache[cache_key]

    avg = None
    count = None

    # 1. Try Google Books
    q_parts = [f"intitle:{title_clean}"]
    if author.strip() and author.strip().lower() not in ("unknown author", "see open library"):
        q_parts.append(f"inauthor:{author.strip()}")
    params = {"q": " ".join(q_parts), "maxResults": 5}
    if GOOGLE_BOOKS_API_KEY:
        params["key"] = GOOGLE_BOOKS_API_KEY
    try:
        res = requests.get("https://www.googleapis.com/books/v1/volumes", params=params, timeout=6)
        if res.status_code != 200 and GOOGLE_BOOKS_API_KEY:
            params.pop("key", None)
            res = requests.get("https://www.googleapis.com/books/v1/volumes", params=params, timeout=6)
        if res.status_code == 200:
            for item in res.json().get("items", []):
                vi = item.get("volumeInfo", {})
                if vi.get("averageRating") is not None:
                    avg = round(float(vi["averageRating"]), 1)
                    count = vi.get("ratingsCount")
                    break
    except Exception as e:
        print(f"Google rating lookup error: {e}")

    # 2. Fallback to Open Library search (ratings_average & ratings_count)
    if avg is None:
        try:
            ol_params = {
                "title": title_clean,
                "fields": "title,author_name,ratings_average,ratings_count",
                "limit": 3,
            }
            if author.strip() and author.strip().lower() not in ("unknown author", "see open library"):
                ol_params["author"] = author.strip()
            res = requests.get("https://openlibrary.org/search.json", params=ol_params, timeout=6)
            if res.status_code == 200:
                for doc in res.json().get("docs", []):
                    if doc.get("ratings_average") is not None:
                        avg = round(float(doc["ratings_average"]), 1)
                        count = doc.get("ratings_count")
                        break
        except Exception as e:
            print(f"Open Library rating lookup error: {e}")

    result = {"averageRating": avg, "ratingsCount": count}
    if avg is not None:
        book_cache[cache_key] = result
    return result


def _enrich_missing_metadata(book: dict):
    """Fill missing pageCount, publishedDate, ISBN, author, or rating from Open Library."""
    title = book.get("title") or ""
    author = (book.get("authors") or [""])[0]
    isbn = book.get("isbn")
    try:
        query = f"isbn:{isbn}" if isbn else f"{title} {author}".strip()
        if not query:
            return
        res = requests.get(
            "https://openlibrary.org/search.json",
            params={
                "q": query,
                "fields": "title,author_name,number_of_pages_median,first_publish_year,isbn,ratings_average,ratings_count",
                "limit": 3,
            },
            timeout=6,
        )
        if res.status_code != 200:
            return
        for doc in res.json().get("docs", []):
            if (not book.get("authors") or book["authors"][0].lower() in ("unknown author", "see open library")) and doc.get("author_name"):
                book["authors"] = doc["author_name"][:2]
            if not book.get("pageCount") and doc.get("number_of_pages_median"):
                book["pageCount"] = int(doc["number_of_pages_median"])
            if not book.get("publishedDate") and doc.get("first_publish_year"):
                book["publishedDate"] = str(doc["first_publish_year"])
            if not book.get("isbn"):
                isbns = doc.get("isbn") or []
                if isbns:
                    book["isbn"] = next((x for x in isbns if len(x) == 13), isbns[0])
            if book.get("averageRating") is None and doc.get("ratings_average") is not None:
                book["averageRating"] = round(float(doc["ratings_average"]), 1)
                book["ratingsCount"] = doc.get("ratings_count")
            if (
                book.get("pageCount")
                and book.get("publishedDate")
                and book.get("isbn")
                and book.get("averageRating") is not None
            ):
                break
    except Exception:
        pass


_INSIGHT_ANGLES = [
    ("atmosphere", "Atmosphere & Mood"),
    ("character", "Character & Stakes"),
    ("themes", "Themes & Resonance"),
    ("craft", "Style & Pacing"),
    ("discovery", "Reader's Takeaway"),
    ("curiosity", "Plot Hook"),
]


def _estimate_reading_time(page_count: Optional[int]) -> str:
    if not page_count or page_count <= 0:
        return ""
    hours = max(1, round(page_count / 45))
    if hours <= 3:
        pace = "a crisp weekend read"
    elif hours <= 7:
        pace = "an immersive multi-evening read"
    elif hours <= 12:
        pace = "a rich, lingering journey"
    else:
        pace = "a sprawling epic to savor slowly"
    return f"At {page_count} pages (roughly {hours} hours), it shapes up as {pace}."


def _extract_keywords(text: str, limit: int = 3) -> List[str]:
    stop = {
        "the", "and", "for", "with", "that", "this", "from", "into", "their", "about",
        "when", "where", "which", "while", "after", "before", "through", "between",
        "story", "novel", "book", "books", "world", "lives", "life", "years", "time",
        "will", "have", "been", "more", "than", "over", "only", "even", "most", "some",
        "they", "them", "she", "her", "his", "him", "who", "what", "one", "two", "new",
        "bestselling", "author", "york", "times", "acclaimed", "international", "edition",
        "among", "every", "these", "those", "there", "never", "would", "could", "should",
        "first", "still", "becomes", "begins", "tells", "faces", "makes", "takes", "gives",
        "comes", "under", "being", "other", "against", "without", "within", "across",
        "around", "behind", "during", "young", "great", "small", "whole", "three", "along",
        "until", "again", "often", "always", "because", "before", "itself", "himself",
        "herself", "themselves", "something", "nothing", "everything", "anyone", "everyone",
        "someone", "things", "people", "place", "heart", "might", "cannot", "since",
        "whose", "found", "called", "known", "based", "named", "tries", "must", "turns",
    }
    words = re.findall(r"[a-zA-Z]{5,}", text.lower())
    freq = {}
    for w in words:
        if w not in stop:
            freq[w] = freq.get(w, 0) + 1
    ranked = sorted(freq.items(), key=lambda kv: (-kv[1], kv[0]))
    return [w for w, _ in ranked[:limit]]


def _generate_dynamic_local_insight(request: InsightsRequest, angle_key: str, angle_label: str) -> dict:
    title = request.title.strip()
    author = (request.author or "Unknown Author").strip()
    raw_desc = re.sub(r"<[^>]+>", " ", request.description or "")
    clean_desc = re.sub(r"\s+", " ", raw_desc).strip()
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", clean_desc) if len(s.strip()) > 22]

    categories = [c.strip() for c in (request.categories or []) if c and c.strip()]
    genre_label = categories[0] if categories else "literary fiction"
    second_genre = categories[1] if len(categories) > 1 else ""
    keywords = _extract_keywords(clean_desc, 3)
    kw_phrase = (
        ", ".join(keywords[:-1]) + " and " + keywords[-1]
        if len(keywords) >= 2
        else (keywords[0] if keywords else "human connection and turning points")
    )

    year_match = re.search(r"\b(1[5-9]\d{2}|20\d{2})\b", request.published_date or "")
    year_num = int(year_match.group(1)) if year_match else None
    era_phrase = ""
    if year_num:
        if year_num < 1970:
            era_phrase = f" First appearing in {year_num}, it carries the enduring poise of a classic."
        elif year_num < 2010:
            era_phrase = f" Published in {year_num}, it has already stood the test of eager readers."
        else:
            era_phrase = f" Released in {year_num}, it speaks freshly to contemporary readers."

    read_time = _estimate_reading_time(request.page_count)

    # Pick varied synopsis slice so each open feels genuinely fresh
    if len(sentences) >= 3:
        teaser_choices = [
            " ".join(sentences[:2]),
            sentences[0] + " " + sentences[2],
            sentences[1] + (" " + sentences[2] if len(sentences) > 2 else ""),
            " ".join(sentences[-2:]),
        ]
        teaser_core = random.choice(teaser_choices)
    elif sentences:
        teaser_core = " ".join(sentences)
    else:
        teaser_core = (
            f'"{title}" by {author} opens a door onto an intriguing corner of {genre_label.lower()}, '
            "inviting you to step past the familiar and uncover what drives the story forward."
        )

    if len(teaser_core) > 310:
        teaser_core = teaser_core[:307].rsplit(" ", 1)[0] + "..."

    teaser_intros = {
        "atmosphere": f"Step inside the world of {title}: ",
        "character": f"At the heart of {title} lies a compelling dilemma — ",
        "themes": f"Beneath its surface, {title} quietly explores {kw_phrase}. ",
        "craft": f"{author} pulls readers straight into motion here: ",
        "discovery": f"Here's what waits behind the cover of {title}: ",
        "curiosity": f"One decision sets everything turning in {title}. ",
    }
    teaser = (teaser_intros.get(angle_key, "") + teaser_core).strip()

    why_templates = {
        "atmosphere": (
            f'Readers who savor mood-driven {genre_label.lower()} will feel right at home with {author}\'s voice in "{title}".'
            f' It leans into {kw_phrase} in a way that rewards unhurried reading.'
            f'{era_phrase} {read_time}'
        ),
        "character": (
            f'"{title}" shines brightest when you want a story anchored in choices, tension, and emotional stakes.'
            f' {author} pairs {genre_label.lower()}'
            + (f" with {second_genre.lower()}" if second_genre else "")
            + f' to keep every chapter feeling personal. {read_time}'
        ),
        "themes": (
            f'If you like books that stay with you after the final page, "{title}" weaves {kw_phrase} into a memorable arc.'
            f'{era_phrase} {read_time}'
        ),
        "craft": (
            f'Pick up "{title}" for sharp narrative momentum from {author}.'
            f' Positioned neatly in {genre_label.lower()}, it balances vivid setup with satisfying curiosity about what comes next.'
            f' {read_time}'
        ),
        "discovery": (
            f'A standout pick in {genre_label.lower()}, "{title}" offers the kind of focused premise that sparks lively book-club conversations.'
            f' Themes of {kw_phrase} give it extra texture.{era_phrase} {read_time}'
        ),
        "curiosity": (
            f'Sometimes the best next read is one built around a hook you cannot quite shake — and "{title}" delivers exactly that.'
            f' {author} blends {genre_label.lower()} with threads of {kw_phrase}. {read_time}'
        ),
    }
    why_read = re.sub(r"\s+", " ", why_templates.get(angle_key, why_templates["discovery"])).strip()

    return {
        "teaser": teaser,
        "why_read": why_read,
        "angle": angle_key,
        "angle_label": angle_label,
        "ai_generated": False,
    }


@app.post("/api/insights")
def book_insights(request: InsightsRequest):
    # Choose a different angle on every open so insights always feel fresh
    candidates = [a for a in _INSIGHT_ANGLES if a[0] != request.previous_angle]
    angle_key, angle_label = random.choice(candidates or _INSIGHT_ANGLES)

    desc = (request.description or "").strip()
    if claude_client and desc:
        try:
            prompt = f"""You are a warm, perceptive literary critic writing for ReadPrint.
Focus lens for this visit: {angle_label}.

Book: "{request.title}" by {request.author}
Genre: {", ".join(request.categories[:3]) or "General"}
Pages: {request.page_count or "Unknown"}
Published: {request.published_date or "Unknown"}
Synopsis: {desc[:700]}

Write a fresh, distinct take from the lens above with exactly two lines:
REVIEW: A warm, specific 2-sentence note on why a reader should pick this book up.
TEASER: One intriguing spoiler-free sentence teasing the plot.

No extra text or preamble."""
            message = claude_client.messages.create(
                model="claude-sonnet-4-6",
                max_tokens=300,
                temperature=0.9,
                messages=[{"role": "user", "content": prompt}],
            )
            review, teaser = "", ""
            for line in message.content[0].text.strip().splitlines():
                if line.startswith("REVIEW:"):
                    review = line.replace("REVIEW:", "").strip()
                elif line.startswith("TEASER:"):
                    teaser = line.replace("TEASER:", "").strip()
            if review or teaser:
                return {
                    "teaser": teaser,
                    "why_read": review,
                    "angle": angle_key,
                    "angle_label": angle_label,
                    "ai_generated": True,
                }
        except Exception as e:
            print(f"Claude error for '{request.title}': {e}")

    return _generate_dynamic_local_insight(request, angle_key, angle_label)


# ───────────── Helpers ─────────────

def _format_price(amount, currency: Optional[str]) -> str:
    symbols = {"INR": "₹", "USD": "$", "GBP": "£", "EUR": "€"}
    sym = symbols.get((currency or "").upper(), f"{currency} " if currency else "₹")
    try:
        num = float(amount)
        return f"{sym}{int(num)}" if num.is_integer() else f"{sym}{num:.2f}"
    except Exception:
        return f"{sym}{amount}"


def _store_search_links(title: str, author: str) -> dict:
    from urllib.parse import quote_plus
    q = quote_plus(f"{title} {author}".strip())
    return {
        "amazon": {"price": None, "link": f"https://www.amazon.in/s?k={q}&i=stripbooks"},
        "kindle": {"price": None, "link": f"https://www.amazon.in/s?k={q}&i=digital-text"},
        "audible": {"price": "See price", "link": f"https://www.audible.in/search?keywords={q}"},
        "open_library": {"price": "Check", "link": f"https://openlibrary.org/search?q={q}", "free": False},
    }


def _parse_google_book(item: dict, require_description: bool = True):
    info = item.get("volumeInfo", {})
    sale = item.get("saleInfo", {})

    description = (info.get("description") or "").strip()
    if require_description and len(description) < 30:
        return None
    if not description:
        description = "No description available for this edition."

    title = info.get("title", "Unknown Title")
    authors = info.get("authors", ["Unknown Author"])
    primary_author = authors[0] if authors else ""

    retail = sale.get("retailPrice", {}) or sale.get("listPrice", {})
    google_price = retail.get("amount")
    currency = retail.get("currencyCode")
    is_free = sale.get("saleability") == "FREE"
    thumbnail = (info.get("imageLinks", {}).get("thumbnail", "") or "").replace("http://", "https://")

    defaults = _store_search_links(title, primary_author)

    return {
        "id": item.get("id"),
        "title": title,
        "authors": authors,
        "description": description,
        "categories": info.get("categories", []),
        "thumbnail": thumbnail,
        "averageRating": info.get("averageRating"),
        "ratingsCount": info.get("ratingsCount"),
        "pageCount": info.get("pageCount"),
        "publishedDate": info.get("publishedDate", ""),
        "isbn": next(
            (i["identifier"] for i in info.get("industryIdentifiers", [])
             if i.get("type") == "ISBN_13"),
            None,
        ),
        "prices": {
            "google_play": {
                "price": _format_price(google_price, currency) if google_price is not None else ("Free" if is_free else None),
                "link": sale.get("buyLink") or info.get("infoLink"),
                "free": is_free,
            },
            **defaults,
        },
    }


def _open_library_search(query: str, max_results: int = 10) -> list:
    try:
        response = requests.get(
            "https://openlibrary.org/search.json",
            params={"q": query, "limit": min(max_results, 20)},
            timeout=8,
        )
        if response.status_code != 200:
            return []
        docs = response.json().get("docs", [])
        results = []
        for d in docs:
            title = d.get("title") or "Unknown Title"
            authors = d.get("author_name") or ["Unknown Author"]
            primary_author = authors[0] if authors else ""
            cover_id = d.get("cover_i")
            thumbnail = f"https://covers.openlibrary.org/b/id/{cover_id}-L.jpg" if cover_id else ""
            work_key = d.get("key", "")
            book_id = ("ol-" + work_key.split("/")[-1]) if work_key else ""
            isbn_list = d.get("isbn") or []
            isbn_13 = next((x for x in isbn_list if len(x) == 13), isbn_list[0] if isbn_list else None)
            avail = d.get("availability", {}) or {}
            borrowable = avail.get("status") == "borrow_available"
            prices = _store_search_links(title, primary_author)
            prices["google_play"] = {"price": None, "link": f"https://books.google.com/books?q={title}+{primary_author}", "free": False}
            if work_key:
                prices["open_library"] = {
                    "price": "Free" if borrowable else "Check",
                    "link": f"https://openlibrary.org{work_key}",
                    "free": borrowable,
                }
            results.append({
                "id": book_id,
                "title": title,
                "authors": authors,
                "description": (d.get("first_sentence") or [""])[0] if isinstance(d.get("first_sentence"), list) else (d.get("first_sentence") or f"Published by {', '.join((d.get('publisher') or [])[:1]) or 'Open Library'}."),
                "categories": (d.get("subject") or [])[:3],
                "thumbnail": thumbnail,
                "averageRating": round(float(d["ratings_average"]), 1) if d.get("ratings_average") else None,
                "ratingsCount": d.get("ratings_count"),
                "pageCount": d.get("number_of_pages_median"),
                "publishedDate": str(d.get("first_publish_year", "") or ""),
                "isbn": isbn_13,
                "prices": prices,
            })
        return results
    except Exception as e:
        print(f"Open Library search error: {e}")
        return []


def _fetch_open_library_work(work_key: str):
    try:
        res = requests.get(f"https://openlibrary.org{work_key}.json", timeout=8)
        if res.status_code != 200:
            return None
        w = res.json()
        title = w.get("title") or "Unknown Title"
        desc_raw = w.get("description")
        desc = desc_raw.get("value") if isinstance(desc_raw, dict) else (desc_raw or "No description available.")
        covers = w.get("covers") or []
        thumb = f"https://covers.openlibrary.org/b/id/{covers[0]}-L.jpg" if covers else ""
        published = str(w.get("first_publish_date", "") or "")
        page_count = None
        isbn = None
        authors = []

        # Enrich authors
        for a_ref in (w.get("authors") or [])[:2]:
            a_key = (a_ref.get("author") or {}).get("key")
            if a_key:
                try:
                    ar = requests.get(f"https://openlibrary.org{a_key}.json", timeout=5)
                    if ar.status_code == 200 and ar.json().get("name"):
                        authors.append(ar.json()["name"])
                except Exception:
                    pass
        if not authors:
            authors = ["Unknown Author"]

        # Enrich page count, publish date & ISBN from first edition with metadata
        try:
            ed_res = requests.get(f"https://openlibrary.org{work_key}/editions.json", params={"limit": 10}, timeout=6)
            if ed_res.status_code == 200:
                for ed in ed_res.json().get("entries", []):
                    if not page_count and ed.get("number_of_pages"):
                        page_count = ed.get("number_of_pages")
                    if not published and ed.get("publish_date"):
                        published = str(ed.get("publish_date"))
                    if not isbn:
                        isbns = ed.get("isbn_13") or ed.get("isbn_10") or []
                        if isbns:
                            isbn = isbns[0]
                    if page_count and published and isbn:
                        break
        except Exception:
            pass

        avg_rating = None
        ratings_count = None
        try:
            rt_res = requests.get(f"https://openlibrary.org{work_key}/ratings.json", timeout=5)
            if rt_res.status_code == 200:
                summary = rt_res.json().get("summary", {}) or {}
                if summary.get("average") is not None:
                    avg_rating = round(float(summary["average"]), 1)
                    ratings_count = summary.get("count")
        except Exception:
            pass

        book_id = "ol-" + work_key.split("/")[-1]
        return {
            "id": book_id,
            "title": title,
            "authors": authors,
            "description": desc,
            "categories": (w.get("subjects") or [])[:3],
            "thumbnail": thumb,
            "averageRating": avg_rating,
            "ratingsCount": ratings_count,
            "pageCount": page_count,
            "publishedDate": published,
            "isbn": isbn,
            "prices": {
                "google_play": {"price": None, "link": f"https://books.google.com/books?q={title}", "free": False},
                **_store_search_links(title, authors[0] if authors else ""),
            },
        }
    except Exception as e:
        print(f"Open Library work error: {e}")
        return None


def _google_books_search(query: str, max_results: int = 10, require_description: bool = True) -> list:
    params = {
        "q": query,
        "maxResults": min(max_results, 40),
        "langRestrict": "en",
        "printType": "books",
        "orderBy": "relevance",
    }
    if GOOGLE_BOOKS_API_KEY:
        params["key"] = GOOGLE_BOOKS_API_KEY

    try:
        response = requests.get(
            "https://www.googleapis.com/books/v1/volumes",
            params=params,
            timeout=8,
        )
        if response.status_code != 200 and GOOGLE_BOOKS_API_KEY:
            print(f"Google Books returned {response.status_code} with key; retrying without key...")
            params.pop("key", None)
            response = requests.get(
                "https://www.googleapis.com/books/v1/volumes",
                params=params,
                timeout=8,
            )
        if response.status_code == 200:
            items = response.json().get("items", [])
            books = [_parse_google_book(i, require_description=require_description) for i in items]
            books = [b for b in books if b]
            if books:
                return books
        else:
            print(f"Google Books error {response.status_code}: {response.text[:200]}")
    except Exception as e:
        print(f"Google Books error: {e}")

    # Fallback to Open Library (no API key required)
    return _open_library_search(query, max_results)


def _build_candidate_queries(ratings: List[RatingItem]) -> list:
    queries = [f"books similar to {r.title}" for r in ratings if r.rating >= 4]
    queries += [
        "bestselling literary fiction",
        "acclaimed science fiction novels",
        "popular fantasy books",
        "bestselling thriller mystery",
        "award winning nonfiction",
    ]
    return queries[:6]


def _fetch_all_prices(title: str, author: str) -> dict:
    q = f"{title} {author}".replace(" ", "+")
    return {
        "amazon": _fetch_amazon_price(title, author, kindle=False),
        "kindle": _fetch_amazon_price(title, author, kindle=True),
        "audible": {
            "price": "See price",
            "link": f"https://www.audible.in/search?keywords={q}",
        },
        "open_library": _fetch_open_library(title, author),
    }


def _fetch_amazon_price(title: str, author: str, kindle: bool = False) -> dict:
    from urllib.parse import quote_plus
    q = quote_plus(f"{title} {author}".strip())
    fallback_link = f"https://www.amazon.in/s?k={q}&i={'digital-text' if kindle else 'stripbooks'}"
    if not RAPIDAPI_KEY:
        return {"price": None, "link": fallback_link}
    try:
        response = requests.get(
            "https://real-time-amazon-data.p.rapidapi.com/search",
            headers={
                "X-RapidAPI-Key": RAPIDAPI_KEY,
                "X-RapidAPI-Host": "real-time-amazon-data.p.rapidapi.com",
            },
            params={
                "query": f"{title} {author} {'Kindle Edition' if kindle else 'book'}",
                "country": "IN",
                "category": "Kindle Store" if kindle else "Books",
            },
            timeout=5,
        )
        products = response.json().get("data", {}).get("products", [])
        if products:
            p = products[0]
            return {"price": p.get("product_price"), "link": p.get("product_url") or fallback_link}
    except Exception as e:
        print(f"Amazon price error: {e}")
    return {"price": None, "link": fallback_link}


def _fetch_open_library(title: str, author: str) -> dict:
    try:
        response = requests.get(
            "https://openlibrary.org/search.json",
            params={"q": f"{title} {author}", "limit": 1},
            timeout=5,
        )
        docs = response.json().get("docs", [])
        if docs:
            key = docs[0].get("key", "")
            status = docs[0].get("availability", {}).get("status", "")
            return {
                "price": "Free" if status == "borrow_available" else "Check",
                "link": f"https://openlibrary.org{key}",
                "free": status == "borrow_available",
            }
    except Exception as e:
        print(f"Open Library error: {e}")
    q = f"{title} {author}".replace(" ", "+")
    return {"price": "Check", "link": f"https://openlibrary.org/search?q={q}", "free": False}


def _generate_ai_review(title, author, description, ratings: List[RatingItem]) -> dict:
    if not claude_client:
        return {"review": "", "teaser": ""}
    liked = [r.title for r in ratings if r.rating >= 4]
    hint = f"The reader loved: {', '.join(liked)}." if liked else ""

    prompt = f"""You are a warm literary critic writing for a book discovery app called ReadPrint.

Book: "{title}" by {author}
Synopsis: {description[:600]}
{hint}

Write exactly two things:
REVIEW: A 2-sentence personal review explaining why this book suits the reader's taste. Be specific and warm.
TEASER: One sentence teasing the plot without spoiling the ending.

No extra text or preamble."""

    try:
        message = claude_client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=300,
            messages=[{"role": "user", "content": prompt}],
        )
        review, teaser = "", ""
        for line in message.content[0].text.strip().splitlines():
            if line.startswith("REVIEW:"):
                review = line.replace("REVIEW:", "").strip()
            elif line.startswith("TEASER:"):
                teaser = line.replace("TEASER:", "").strip()
        return {"review": review, "teaser": teaser}
    except Exception as e:
        print(f"Claude error for '{title}': {e}")
        return {"review": "", "teaser": ""}


def _build_taste_summary(ratings: List[RatingItem]) -> str:
    loved = [r.title for r in ratings if r.rating >= 4]
    disliked = [r.title for r in ratings if r.rating <= 2]
    parts = []
    if loved:
        parts.append(f"loved {', '.join(loved)}")
    if disliked:
        parts.append(f"didn't enjoy {', '.join(disliked)}")
    return "You " + " and ".join(parts) + "." if parts else "No strong preferences yet."


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", 8000))
    host = os.getenv("HOST", "127.0.0.1")
    uvicorn.run("main:app", host=host, port=port, reload=False)