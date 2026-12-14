import os
import re
import time
import hmac
import hashlib
import secrets
import logging
import sqlite3
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import wraps

from flask import (
    Flask, render_template, request, redirect, url_for,
    session, flash, abort
)
from werkzeug.security import generate_password_hash, check_password_hash
from dotenv import load_dotenv

# Load environment variables before importing mail.py.
load_dotenv()

from mail import send_email

# Load values from the project .env file when python-dotenv is installed.
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


# ==========================================================
# Flask configuration
# ==========================================================

app = Flask(__name__)

# Set SECRET_KEY in your .env file. The fallback is for local testing only.
app.secret_key = os.environ.get("SECRET_KEY", "change-this-development-key")

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "0") == "1",
    PERMANENT_SESSION_LIFETIME=30 * 60,
    MAX_CONTENT_LENGTH=2 * 1024 * 1024,
)

DATABASE = os.environ.get(
    "DATABASE_PATH",
    os.path.join(app.root_path, "atm.db")
)

OTP_EXPIRY_SECONDS = 300
OTP_MAX_ATTEMPTS = 5
OTP_VERIFIED_SECONDS = 600
MIN_PIN_LENGTH = 4
MAX_PIN_LENGTH = 4
CENT = Decimal("0.01")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
logger = logging.getLogger(__name__)


# ==========================================================
# Database helpers
# ==========================================================

def get_db():
    """Return a new SQLite connection."""
    conn = sqlite3.connect(DATABASE, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


def ensure_security_tables():
    """
    Create only the OTP table used by this version of app.py.
    The main users, transactions and admin tables remain managed by create_db.py.
    """
    conn = get_db()
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS otp_resets (
                account_no TEXT PRIMARY KEY,
                otp_hash TEXT NOT NULL,
                expires_at INTEGER NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                verified_until INTEGER
            )
        """)
        conn.commit()
    finally:
        conn.close()


ensure_security_tables()


def fetch_user(account_no):
    conn = get_db()
    try:
        return conn.execute(
            "SELECT * FROM users WHERE account_no = ?",
            (account_no,)
        ).fetchone()
    finally:
        conn.close()


def account_exists(account_no):
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT 1 FROM users WHERE account_no = ?",
            (account_no,)
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def email_exists(email):
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT 1 FROM users WHERE email = ?",
            (email,)
        ).fetchone()
        return row is not None
    finally:
        conn.close()


# ==========================================================
# Validation helpers
# ==========================================================

def valid_email(email):
    if not email:
        return False
    pattern = r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$"
    return re.fullmatch(pattern, email) is not None


def valid_pin(pin):
    return (
        isinstance(pin, str)
        and len(pin) == MAX_PIN_LENGTH
        and pin.isdigit()
    )


def parse_amount(raw_amount, allow_zero=False):
    """
    Return a Decimal rounded to two decimal places, or None.
    Reject zero, negative, NaN, infinity and malformed input.
    """
    try:
        amount = Decimal(str(raw_amount).strip())
        if not amount.is_finite() or amount < 0 or (amount == 0 and not allow_zero):
            return None
        amount = amount.quantize(CENT, rounding=ROUND_HALF_UP)
        if amount < 0 or (amount == 0 and not allow_zero):
            return None
        return amount
    except (InvalidOperation, ValueError, TypeError):
        return None


def money_to_db(amount):
    return float(amount.quantize(CENT, rounding=ROUND_HALF_UP))


# ==========================================================
# Authentication decorators
# ==========================================================

def login_required(function):
    @wraps(function)
    def wrapper(*args, **kwargs):
        if "account_no" not in session:
            flash("Please login first.", "warning")
            return redirect(url_for("login"))
        return function(*args, **kwargs)
    return wrapper


def admin_required(function):
    @wraps(function)
    def wrapper(*args, **kwargs):
        if "admin" not in session:
            flash("Admin login required.", "warning")
            return redirect(url_for("admin"))
        return function(*args, **kwargs)
    return wrapper


# ==========================================================
# Email helper
# ==========================================================

def send_transaction_email(email, subject, body):
    """Send an email without exposing SMTP details to the user."""
    try:
        result = send_email(email, subject, body)
        return result is not False
    except Exception:
        logger.exception("Could not send email to %s", email)
        return False


# ==========================================================
# OTP helpers
# ==========================================================

def make_otp_hash(account_no, otp):
    # Bind the OTP hash to the account number and application secret.
    message = f"{account_no}:{otp}".encode("utf-8")
    return hmac.new(
        app.secret_key.encode("utf-8"),
        message,
        hashlib.sha256
    ).hexdigest()


def create_otp(account_no):
    otp = f"{secrets.randbelow(900000) + 100000}"
    conn = get_db()
    try:
        conn.execute("""
            INSERT INTO otp_resets
                (account_no, otp_hash, expires_at, attempts, verified_until)
            VALUES (?, ?, ?, 0, NULL)
            ON CONFLICT(account_no) DO UPDATE SET
                otp_hash = excluded.otp_hash,
                expires_at = excluded.expires_at,
                attempts = 0,
                verified_until = NULL
        """, (
            account_no,
            make_otp_hash(account_no, otp),
            int(time.time()) + OTP_EXPIRY_SECONDS
        ))
        conn.commit()
    finally:
        conn.close()
    return otp


def get_otp_record(account_no):
    conn = get_db()
    try:
        return conn.execute(
            "SELECT * FROM otp_resets WHERE account_no = ?",
            (account_no,)
        ).fetchone()
    finally:
        conn.close()


def delete_otp(account_no):
    conn = get_db()
    try:
        conn.execute(
            "DELETE FROM otp_resets WHERE account_no = ?",
            (account_no,)
        )
        conn.commit()
    finally:
        conn.close()


def clear_otp_session():
    # Clear legacy session keys if an older version of the app created them.
    session.pop("otp", None)
    session.pop("otp_account", None)
    session.pop("otp_time", None)
    session.pop("otp_verified", None)


# ==========================================================
# Transaction helper
# ==========================================================

def record_transaction(conn, account_no, transaction_type, amount, balance):
    conn.execute("""
        INSERT INTO transactions
            (account_no, transaction_type, amount, balance)
        VALUES (?, ?, ?, ?)
    """, (
        account_no,
        transaction_type,
        money_to_db(amount),
        money_to_db(balance)
    ))


def complete_balance_transaction(account_no, transaction_type, amount):
    """
    Update the balance and insert its transaction record in one SQLite
    transaction. This prevents a balance change without a matching record.
    """
    conn = get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")

        user = conn.execute(
            "SELECT balance FROM users WHERE account_no = ?",
            (account_no,)
        ).fetchone()

        if user is None:
            conn.rollback()
            return None, "Account not found."

        current_balance = Decimal(str(user["balance"])).quantize(CENT)

        if transaction_type == "Deposit":
            new_balance = current_balance + amount
        elif transaction_type == "Withdrawal":
            if amount > current_balance:
                conn.rollback()
                return None, "Insufficient balance."
            new_balance = current_balance - amount
        else:
            conn.rollback()
            return None, "Invalid transaction type."

        conn.execute(
            "UPDATE users SET balance = ? WHERE account_no = ?",
            (money_to_db(new_balance), account_no)
        )
        record_transaction(
            conn, account_no, transaction_type, amount, new_balance
        )
        conn.commit()
        return new_balance, None

    except Exception:
        conn.rollback()
        logger.exception("Failed to complete %s for account %s",
                          transaction_type, account_no)
        return None, "Transaction could not be completed. Please try again."
    finally:
        conn.close()


# ==========================================================
# Error pages
# ==========================================================

@app.errorhandler(404)
def page_not_found(error):
    return render_template(
        "notification.html",
        msg="Page Not Found."
    ), 404


@app.errorhandler(500)
def internal_error(error):
    logger.exception("Unhandled application error")
    return render_template(
        "notification.html",
        msg="Something went wrong. Please try again."
    ), 500


@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    return response


# ==========================================================
# Login page
# ==========================================================

@app.route("/")
def login():
    if "account_no" in session:
        return redirect(url_for("dashboard"))
    if "admin" in session:
        return redirect(url_for("admin_dashboard"))
    return render_template("login.html")


@app.route("/login", methods=["POST"])
def login_post():
    account_no = request.form.get("account_no", "").strip()
    pin = request.form.get("pin", "").strip()

    if not account_no or not pin:
        flash("Please enter Account Number and PIN.", "danger")
        return redirect(url_for("login"))

    user = fetch_user(account_no)
    if user is None:
        flash("Account does not exist.", "danger")
        return redirect(url_for("login"))

    try:
        pin_matches = check_password_hash(user["pin"], pin)
    except (ValueError, TypeError):
        logger.exception("Invalid stored PIN hash for account %s", account_no)
        pin_matches = False

    if not pin_matches:
        flash("Invalid PIN.", "danger")
        return redirect(url_for("login"))

    session.clear()
    session.permanent = True
    session["account_no"] = user["account_no"]
    session["name"] = user["name"]

    flash(f"Welcome {user['name']}!", "success")
    return redirect(url_for("dashboard"))


# ==========================================================
# User registration
# ==========================================================

@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "GET":
        return render_template("register.html")

    account_no = request.form.get("account_no", "").strip()
    name = request.form.get("name", "").strip()
    email = request.form.get("email", "").strip().lower()
    pin = request.form.get("pin", "").strip()
    confirm_pin = request.form.get("confirm_pin", "").strip()

    if not account_no or not name:
        flash("Account Number and Full Name are required.", "danger")
        return redirect(url_for("register"))

    if not valid_email(email):
        flash("Enter a valid Email Address.", "danger")
        return redirect(url_for("register"))

    if account_exists(account_no):
        flash("Account Number already exists.", "danger")
        return redirect(url_for("register"))

    if email_exists(email):
        flash("Email is already registered.", "danger")
        return redirect(url_for("register"))

    if not valid_pin(pin):
        flash("PIN must be exactly 4 digits.", "danger")
        return redirect(url_for("register"))

    if pin != confirm_pin:
        flash("PIN and Confirm PIN do not match.", "danger")
        return redirect(url_for("register"))

    conn = get_db()
    try:
        conn.execute("""
            INSERT INTO users (account_no, name, email, pin, balance)
            VALUES (?, ?, ?, ?, ?)
        """, (
            account_no,
            name,
            email,
            generate_password_hash(pin),
            0.0
        ))
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        flash("Account Number or Email already exists.", "danger")
        return redirect(url_for("register"))
    finally:
        conn.close()

    send_transaction_email(
        email,
        "Welcome to ATM Management System",
        f"""Hello {name},

Your account has been created successfully.

Account Number: {account_no}

Thank you for registering.

ATM Management System"""
    )

    flash("Registration Successful. Please Login.", "success")
    return redirect(url_for("login"))


# ==========================================================
# User logout
# ==========================================================

@app.route("/logout")
def logout():
    session.clear()
    flash("Logged out successfully.", "success")
    return redirect(url_for("login"))


# ==========================================================
# User dashboard
# ==========================================================

@app.route("/dashboard")
@login_required
def dashboard():
    user = fetch_user(session["account_no"])
    if user is None:
        session.clear()
        flash("Your account could not be found. Please login again.", "warning")
        return redirect(url_for("login"))

    conn = get_db()
    try:
        recent_transactions = conn.execute("""
            SELECT *
            FROM transactions
            WHERE account_no = ?
            ORDER BY id DESC
            LIMIT 5
        """, (session["account_no"],)).fetchall()
    finally:
        conn.close()

    return render_template(
        "dashboard.html",
        user=user,
        recent_transactions=recent_transactions
    )


# ==========================================================
# Deposit
# ==========================================================

@app.route("/deposit", methods=["GET", "POST"])
@login_required
def deposit():
    if request.method == "GET":
        return render_template("deposit.html")

    amount = parse_amount(request.form.get("amount", ""))
    if amount is None:
        flash("Enter a valid amount greater than zero.", "danger")
        return redirect(url_for("deposit"))

    session["deposit_amount"] = str(amount)
    return redirect(url_for("deposit_pin"))


@app.route("/deposit_pin", methods=["GET", "POST"])
@login_required
def deposit_pin():
    if "deposit_amount" not in session:
        flash("Deposit session expired.", "warning")
        return redirect(url_for("deposit"))

    if request.method == "GET":
        return render_template("deposit_pin.html")

    pin = request.form.get("pin", "").strip()
    user = fetch_user(session["account_no"])

    if user is None or not check_password_hash(user["pin"], pin):
        flash("Incorrect PIN.", "danger")
        return redirect(url_for("deposit_pin"))

    amount = parse_amount(session.get("deposit_amount"))
    if amount is None:
        session.pop("deposit_amount", None)
        flash("Invalid deposit amount. Please start again.", "danger")
        return redirect(url_for("deposit"))

    new_balance, error = complete_balance_transaction(
        session["account_no"], "Deposit", amount
    )
    if error:
        flash(error, "danger")
        return redirect(url_for("dashboard"))

    session.pop("deposit_amount", None)

    send_transaction_email(
        user["email"],
        "Deposit Successful",
        f"""₹{amount:.2f} has been deposited successfully.

Available Balance: ₹{new_balance:.2f}

Thank you."""
    )

    flash(f"₹{amount:.2f} deposited successfully.", "success")
    return redirect(url_for("dashboard"))


# ==========================================================
# Withdrawal
# ==========================================================

@app.route("/withdrawal", methods=["GET", "POST"])
@login_required
def withdrawal():
    if request.method == "GET":
        return render_template("withdrawal.html")

    amount = parse_amount(request.form.get("amount", ""))
    if amount is None:
        flash("Enter a valid amount greater than zero.", "danger")
        return redirect(url_for("withdrawal"))

    user = fetch_user(session["account_no"])
    if user is None:
        session.clear()
        flash("Account not found. Please login again.", "warning")
        return redirect(url_for("login"))

    if amount > Decimal(str(user["balance"])).quantize(CENT):
        flash("Insufficient balance.", "danger")
        return redirect(url_for("withdrawal"))

    session["withdraw_amount"] = str(amount)
    return redirect(url_for("withdrawal_pin"))


@app.route("/withdrawal_pin", methods=["GET", "POST"])
@login_required
def withdrawal_pin():
    if "withdraw_amount" not in session:
        flash("Withdrawal session expired.", "warning")
        return redirect(url_for("withdrawal"))

    if request.method == "GET":
        return render_template("withdrawal_pin.html")

    pin = request.form.get("pin", "").strip()
    user = fetch_user(session["account_no"])

    if user is None or not check_password_hash(user["pin"], pin):
        flash("Incorrect PIN.", "danger")
        return redirect(url_for("withdrawal_pin"))

    amount = parse_amount(session.get("withdraw_amount"))
    if amount is None:
        session.pop("withdraw_amount", None)
        flash("Invalid withdrawal amount. Please start again.", "danger")
        return redirect(url_for("withdrawal"))

    new_balance, error = complete_balance_transaction(
        session["account_no"], "Withdrawal", amount
    )
    if error:
        session.pop("withdraw_amount", None)
        flash(error, "danger")
        return redirect(url_for("dashboard"))

    session.pop("withdraw_amount", None)

    send_transaction_email(
        user["email"],
        "Withdrawal Successful",
        f"""₹{amount:.2f} has been withdrawn successfully.

Remaining Balance: ₹{new_balance:.2f}"""
    )

    flash(f"₹{amount:.2f} withdrawn successfully.", "success")
    return redirect(url_for("dashboard"))


# ==========================================================
# Transaction history
# ==========================================================

@app.route("/transactions")
@login_required
def transactions():
    conn = get_db()
    try:
        records = conn.execute("""
            SELECT *
            FROM transactions
            WHERE account_no = ?
            ORDER BY transaction_date DESC, id DESC
        """, (session["account_no"],)).fetchall()
    finally:
        conn.close()

    return render_template("transactions.html", records=records)



# ==========================================================
# UPDATE PIN - EMAIL OTP VERIFICATION
# ==========================================================

@app.route("/update_pin", methods=["GET", "POST"])
@login_required
def update_pin():

    account_no = session.get("account_no")
    user = fetch_user(account_no)

    if user is None:
        session.clear()
        flash("Account not found. Please login again.", "warning")
        return redirect(url_for("login"))

    if request.method == "GET":
        return render_template(
            "update_pin.html",
            email=user["email"]
        )

    email = request.form.get("email", "").strip().lower()

    if email != user["email"].strip().lower():
        flash("Please enter your registered email address.", "danger")
        return redirect(url_for("update_pin"))

    # Generate and save OTP
    clear_otp_session()
    delete_otp(account_no)

    otp = create_otp(account_no)

    sent = send_transaction_email(
        email,
        "ATM PIN Change - OTP Verification",
        f"""Your OTP to change your ATM PIN is: {otp}

This OTP will expire in 5 minutes.

Do not share this OTP with anyone."""
    )

    if not sent:
        delete_otp(account_no)
        flash("OTP could not be sent. Please check your email configuration.", "danger")
        return redirect(url_for("update_pin"))

    session["reset_account"] = account_no

    flash("OTP sent successfully to your registered email.", "success")

    return redirect(url_for("verify_otp"))



# ==========================================================
# Forgot PIN
# ==========================================================

@app.route("/forgot_pin", methods=["GET", "POST"])
def forgot_pin():
    if request.method == "GET":
        return render_template("forgot_pin.html")

    account_no = request.form.get("account_no", "").strip()
    email = request.form.get("email", "").strip().lower()

    if not account_no or not valid_email(email):
        flash("Enter a valid Account Number and Email Address.", "danger")
        return redirect(url_for("forgot_pin"))

    conn = get_db()
    try:
        user = conn.execute("""
            SELECT account_no, email
            FROM users
            WHERE account_no = ? AND email = ?
        """, (account_no, email)).fetchone()
    finally:
        conn.close()

    if user is None:
        flash("Account Number and Email do not match.", "danger")
        return redirect(url_for("forgot_pin"))

    clear_otp_session()
    otp = create_otp(account_no)

    sent = send_transaction_email(
        email,
        "ATM OTP Verification",
        f"""Your OTP is: {otp}

This OTP will expire in 5 minutes.
Do not share this OTP with anyone."""
    )

    if not sent:
        delete_otp(account_no)
        flash("OTP email could not be sent. Check your email configuration and try again.", "danger")
        return redirect(url_for("forgot_pin"))

    session["reset_account"] = account_no
    flash("OTP has been sent to your email.", "success")
    return redirect(url_for("verify_otp"))


# ==========================================================
# Verify OTP
# ==========================================================

@app.route("/verify_otp", methods=["GET", "POST"])
def verify_otp():
    account_no = session.get("reset_account")
    if not account_no:
        flash("Please request an OTP first.", "warning")
        return redirect(url_for("forgot_pin"))

    if request.method == "GET":
        return render_template("verify_otp.html")

    entered_otp = request.form.get("otp", "").strip()
    if not re.fullmatch(r"\d{6}", entered_otp):
        flash("Enter the 6-digit OTP.", "danger")
        return redirect(url_for("verify_otp"))

    record = get_otp_record(account_no)
    now = int(time.time())

    if record is None or record["expires_at"] < now:
        delete_otp(account_no)
        session.pop("reset_account", None)
        flash("OTP expired. Please request a new OTP.", "warning")
        return redirect(url_for("forgot_pin"))

    if record["attempts"] >= OTP_MAX_ATTEMPTS:
        delete_otp(account_no)
        session.pop("reset_account", None)
        flash("Too many incorrect OTP attempts. Please request a new OTP.", "danger")
        return redirect(url_for("forgot_pin"))

    expected_hash = record["otp_hash"]
    entered_hash = make_otp_hash(account_no, entered_otp)

    if not hmac.compare_digest(expected_hash, entered_hash):
        conn = get_db()
        try:
            conn.execute(
                "UPDATE otp_resets SET attempts = attempts + 1 WHERE account_no = ?",
                (account_no,)
            )
            conn.commit()
        finally:
            conn.close()
        flash("Invalid OTP.", "danger")
        return redirect(url_for("verify_otp"))

    conn = get_db()
    try:
        conn.execute("""
            UPDATE otp_resets
            SET verified_until = ?
            WHERE account_no = ?
        """, (now + OTP_VERIFIED_SECONDS, account_no))
        conn.commit()
    finally:
        conn.close()

    flash("OTP verified successfully.", "success")
    return redirect(url_for("reset_pin"))


# ==========================================================
# Reset PIN
# ==========================================================

@app.route("/reset_pin", methods=["GET", "POST"])
def reset_pin():
    account_no = session.get("reset_account")
    if not account_no:
        flash("Please verify OTP first.", "warning")
        return redirect(url_for("forgot_pin"))

    record = get_otp_record(account_no)
    now = int(time.time())

    if (
        record is None
        or record["verified_until"] is None
        or record["verified_until"] < now
    ):
        delete_otp(account_no)
        session.pop("reset_account", None)
        flash("OTP verification expired. Please request a new OTP.", "warning")
        return redirect(url_for("forgot_pin"))

    if request.method == "GET":
        return render_template("reset_pin.html")

    new_pin = request.form.get("new_pin", "").strip()
    confirm_pin = request.form.get("confirm_pin", "").strip()

    if not valid_pin(new_pin):
        flash("PIN must contain exactly 4 digits.", "danger")
        return redirect(url_for("reset_pin"))

    if new_pin != confirm_pin:
        flash("PINs do not match.", "danger")
        return redirect(url_for("reset_pin"))

    conn = get_db()
    try:
        user = conn.execute(
            "SELECT email FROM users WHERE account_no = ?",
            (account_no,)
        ).fetchone()

        if user is None:
            conn.rollback()
            delete_otp(account_no)
            session.pop("reset_account", None)
            flash("Account not found.", "danger")
            return redirect(url_for("forgot_pin"))

        conn.execute(
            "UPDATE users SET pin = ? WHERE account_no = ?",
            (generate_password_hash(new_pin), account_no)
        )
        conn.execute(
            "DELETE FROM otp_resets WHERE account_no = ?",
            (account_no,)
        )
        conn.commit()
    except Exception:
        conn.rollback()
        logger.exception("PIN reset failed for account %s", account_no)
        flash("PIN could not be reset. Please try again.", "danger")
        return redirect(url_for("reset_pin"))
    finally:
        conn.close()

    session.clear()

    send_transaction_email(
        user["email"],
        "PIN Reset Successful",
        """Your ATM PIN has been reset successfully.

If you did not perform this action, please contact support immediately."""
    )

    flash("PIN reset successful. Please login.", "success")
    return redirect(url_for("login"))


# ==========================================================
# Admin login
# ==========================================================

@app.route("/admin", methods=["GET", "POST"])
def admin():
    if request.method == "GET":
        if "admin" in session:
            return redirect(url_for("admin_dashboard"))
        return render_template("admin_login.html")

    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")

    if not username or not password:
        flash("Enter Username and Password.", "danger")
        return redirect(url_for("admin"))

    conn = get_db()
    try:
        admin_user = conn.execute(
            "SELECT * FROM admin WHERE username = ?",
            (username,)
        ).fetchone()
    finally:
        conn.close()

    if admin_user is None:
        flash("Invalid Username or Password.", "danger")
        return redirect(url_for("admin"))

    try:
        password_matches = check_password_hash(admin_user["password"], password)
    except (ValueError, TypeError):
        logger.exception("Invalid stored admin password hash")
        password_matches = False

    if not password_matches:
        flash("Invalid Username or Password.", "danger")
        return redirect(url_for("admin"))

    session.clear()
    session.permanent = True
    session["admin"] = username

    flash("Welcome Admin.", "success")
    return redirect(url_for("admin_dashboard"))


# ==========================================================
# Admin dashboard
# ==========================================================

@app.route("/admin_dashboard")
@admin_required
def admin_dashboard():
    conn = get_db()
    try:
        total_users = conn.execute(
            "SELECT COUNT(*) FROM users"
        ).fetchone()[0]

        total_transactions = conn.execute(
            "SELECT COUNT(*) FROM transactions"
        ).fetchone()[0]

        total_balance = conn.execute(
            "SELECT IFNULL(SUM(balance), 0) FROM users"
        ).fetchone()[0]
    finally:
        conn.close()

    return render_template(
        "admin_dashboard.html",
        total_users=total_users,
        total_transactions=total_transactions,
        total_balance=total_balance
    )


# ==========================================================
# Add user (admin)
# ==========================================================

@app.route("/add_user", methods=["GET", "POST"])
@admin_required
def add_user():
    if request.method == "GET":
        return render_template("add_user.html")

    account_no = request.form.get("account_no", "").strip()
    name = request.form.get("name", "").strip()
    email = request.form.get("email", "").strip().lower()
    pin = request.form.get("pin", "").strip()
    balance = parse_amount(request.form.get("balance", ""), allow_zero=True)

    if not account_no or not name:
        flash("Account Number and Name are required.", "danger")
        return redirect(url_for("add_user"))

    if not valid_email(email):
        flash("Enter a valid Email Address.", "danger")
        return redirect(url_for("add_user"))

    if not valid_pin(pin):
        flash("PIN must contain exactly 4 digits.", "danger")
        return redirect(url_for("add_user"))

    if balance is None:
        flash("Enter a valid balance (zero or greater).", "danger")
        return redirect(url_for("add_user"))

    conn = get_db()
    try:
        conn.execute("""
            INSERT INTO users (account_no, name, email, pin, balance)
            VALUES (?, ?, ?, ?, ?)
        """, (
            account_no,
            name,
            email,
            generate_password_hash(pin),
            money_to_db(balance)
        ))
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        flash("Account Number or Email already exists.", "danger")
        return redirect(url_for("add_user"))
    finally:
        conn.close()

    flash("User added successfully.", "success")
    return redirect(url_for("view_users"))


# ==========================================================
# View users
# ==========================================================

@app.route("/view_users")
@admin_required
def view_users():
    search = request.args.get("search", "").strip()
    conn = get_db()
    try:
        if search:
            pattern = f"%{search}%"
            users = conn.execute("""
                SELECT *
                FROM users
                WHERE account_no LIKE ?
                   OR name LIKE ?
                   OR email LIKE ?
                ORDER BY id DESC
            """, (pattern, pattern, pattern)).fetchall()
        else:
            users = conn.execute(
                "SELECT * FROM users ORDER BY id DESC"
            ).fetchall()
    finally:
        conn.close()

    return render_template(
        "view_users.html",
        users=users,
        search=search
    )


# ==========================================================
# Delete user
# ==========================================================

@app.route("/delete_user/<account_no>")
@admin_required
def delete_user(account_no):
    conn = get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        exists = conn.execute(
            "SELECT 1 FROM users WHERE account_no = ?",
            (account_no,)
        ).fetchone()

        if exists is None:
            conn.rollback()
            flash("User account not found.", "warning")
            return redirect(url_for("view_users"))

        conn.execute(
            "DELETE FROM transactions WHERE account_no = ?",
            (account_no,)
        )
        conn.execute(
            "DELETE FROM users WHERE account_no = ?",
            (account_no,)
        )
        conn.commit()
    except Exception:
        conn.rollback()
        logger.exception("Could not delete account %s", account_no)
        flash("User could not be deleted.", "danger")
        return redirect(url_for("view_users"))
    finally:
        conn.close()

    delete_otp(account_no)
    flash("User deleted successfully.", "success")
    return redirect(url_for("view_users"))


# ==========================================================
# View transactions (admin)
# ==========================================================

@app.route("/view_transactions")
@admin_required
def view_transactions():
    search = request.args.get("search", "").strip()
    conn = get_db()
    try:
        if search:
            records = conn.execute("""
                SELECT *
                FROM transactions
                WHERE account_no LIKE ?
                ORDER BY transaction_date DESC, id DESC
            """, (f"%{search}%",)).fetchall()
        else:
            records = conn.execute("""
                SELECT *
                FROM transactions
                ORDER BY transaction_date DESC, id DESC
            """).fetchall()
    finally:
        conn.close()

    return render_template(
        "view_transactions.html",
        records=records,
        search=search
    )


# ==========================================================
# Admin logout
# ==========================================================

@app.route("/admin_logout")
@admin_required
def admin_logout():
    session.clear()
    flash("Admin logged out successfully.", "success")
    return redirect(url_for("admin"))


# ==========================================================
# Application start
# ==========================================================

if __name__ == "__main__":
    # Local development only. Do not use Flask's development server in production.
    app.run(
        host="127.0.0.1",
        port=int(os.environ.get("PORT", 5000)),
        debug=os.environ.get("FLASK_DEBUG", "0") == "1"
    )
