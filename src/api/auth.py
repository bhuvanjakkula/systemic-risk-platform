"""Local mobile/password accounts and revocable, opaque sessions."""
import base64
from contextlib import contextmanager
from email.message import EmailMessage
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import smtplib
import sqlite3
import time

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, SecretStr, field_validator
from starlette.concurrency import run_in_threadpool

router = APIRouter(prefix='/auth', tags=['Accounts'])
COOKIE = 'srp_session'
SESSION_SECONDS = 8 * 60 * 60
RESET_TOKEN_SECONDS = 60 * 60
SUPPORT_EMAIL = 'contact@apolloaiglobalcompany.com'
ROOT = Path(__file__).resolve().parents[2]

@contextmanager
def database():
    path = Path(os.environ.get('SRP_AUTH_DB', str(ROOT / 'data' / 'accounts.sqlite3')))
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.executescript('''
        CREATE TABLE IF NOT EXISTS users (
          id INTEGER PRIMARY KEY, mobile TEXT UNIQUE NOT NULL,
          password_hash TEXT NOT NULL, created_at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS sessions (
          token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires_at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS owner_access (
          user_id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL,
          setup_hash TEXT, setup_expires INTEGER);
        CREATE TABLE IF NOT EXISTS plan_preferences (
          user_id INTEGER PRIMARY KEY, plan_id TEXT NOT NULL CHECK(plan_id IN ('professional','bank','enterprise')),
          selected_at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS attempts (
          bucket TEXT PRIMARY KEY, started_at INTEGER NOT NULL, count INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS password_resets (
          token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL,
          email TEXT NOT NULL, expires_at INTEGER NOT NULL, used_at INTEGER);
        ''')
        # Seed owner account if in Vercel or cloud/production environment
        if os.environ.get('VERCEL') or os.environ.get('AWS_LAMBDA_FUNCTION_NAME') or os.environ.get('SEED_OWNER'):
            from src.api.owner import OWNER_EMAIL
            owner_row = db.execute('SELECT 1 FROM owner_access WHERE email=?', (OWNER_EMAIL,)).fetchone()
            if not owner_row:
                existing = db.execute('SELECT id FROM users WHERE mobile=?', (OWNER_EMAIL,)).fetchone()
                if not existing:
                    uid = db.execute(
                        'INSERT INTO users(mobile, password_hash, created_at) VALUES (?, ?, ?)',
                        (OWNER_EMAIL, 'scrypt$16384$8$5$4772ffdafeaddab791ec9d70d95e8aec$69de6fbcd281026ee097b6344a6ec38b20bf6b47376edded791dd73e76f77de5', 1790341417)
                    ).lastrowid
                else:
                    uid = existing['id']
                db.execute('INSERT OR IGNORE INTO owner_access(user_id, email) VALUES (?, ?)', (uid, OWNER_EMAIL))
                db.commit()
        schema = db.execute("SELECT sql FROM sqlite_master WHERE name='plan_preferences'").fetchone()[0]
        if "'enterprise'" not in schema:
            db.execute('BEGIN IMMEDIATE')
            schema = db.execute("SELECT sql FROM sqlite_master WHERE name='plan_preferences'").fetchone()[0]
            if "'enterprise'" not in schema:
                db.execute("CREATE TABLE plan_preferences_new (user_id INTEGER PRIMARY KEY, plan_id TEXT NOT NULL CHECK(plan_id IN ('professional','bank','enterprise')), selected_at INTEGER NOT NULL)")
                db.execute('INSERT INTO plan_preferences_new SELECT * FROM plan_preferences')
                db.execute('DROP TABLE plan_preferences')
                db.execute('ALTER TABLE plan_preferences_new RENAME TO plan_preferences')
            db.commit()
        yield db
        db.commit()
    finally:
        db.close()


def password_hash(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode('utf-8'), salt=salt, n=16384, r=8, p=5, dklen=32)
    return 'scrypt$16384$8$5$' + salt.hex() + '$' + digest.hex()


def password_matches(password, encoded):
    salt = bytes.fromhex(encoded.split('$')[4])
    return hmac.compare_digest(password_hash(password, salt), encoded)


def normalize_identifier(value):
    value = value.strip().lower()
    if '@' in value:
        if not re.fullmatch(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+", value):
            raise ValueError('Enter a valid email address')
        if len(value.split('@')[0]) > 64:
            raise ValueError('Email address is too long')
        return value
    return Credentials.normalize_mobile(value)


class Credentials(BaseModel):
    model_config = ConfigDict(extra='forbid')
    mobile: str = Field(min_length=3, max_length=254, validation_alias=AliasChoices('mobile', 'email'))
    password: SecretStr = Field(min_length=12, max_length=128)

    @field_validator('mobile')
    @classmethod
    def normalize_signup(cls, value):
        value = normalize_identifier(value)
        from src.api.owner import OWNER_EMAIL
        if value == OWNER_EMAIL:
            raise ValueError('Use the owner setup flow for this reserved account')
        return value

    @classmethod
    def normalize_mobile(cls, value):
        value = re.sub(r'[\s()-]', '', value)
        if not re.fullmatch(r'\+[1-9][0-9]{7,14}', value):
            raise ValueError('Use your country code, for example +919876543210')
        return value


def fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest()


def throttle(request, mobile):
    now = int(time.time())
    ip = request.client.host if request.client else 'local'
    blocked = False
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('DELETE FROM attempts WHERE started_at < ?', (now-900,))
        for key, limit in [('ip:'+ip, 40), ('mobile:'+mobile, 10)]:
            bucket = fingerprint(key)
            row = db.execute('SELECT count FROM attempts WHERE bucket=?', (bucket,)).fetchone()
            if row and row['count'] >= limit:
                blocked = True
            db.execute('INSERT INTO attempts VALUES (?, ?, 1) ON CONFLICT(bucket) DO UPDATE SET count=count+1', (bucket, now))
    if blocked:
        raise HTTPException(429, 'Too many attempts. Please try again in 15 minutes.', headers={'Retry-After': '900'})


def current_user(request):
    token = request.cookies.get(COOKIE, '')
    if not token or len(token) > 128:
        return None
    with database() as db:
        row = db.execute('SELECT u.id, u.mobile, o.email AS owner_email FROM sessions s JOIN users u ON u.id=s.user_id LEFT JOIN owner_access o ON o.user_id=u.id WHERE s.token_hash=? AND s.expires_at>?', (fingerprint(token), int(time.time()))).fetchone()
    return dict(row) if row else None


def issue_session(request, response, user_id):
    token = secrets.token_urlsafe(32)
    with database() as db:
        db.execute('DELETE FROM sessions WHERE expires_at <= ?', (int(time.time()),))
        old = request.cookies.get(COOKIE)
        if old:
            db.execute('DELETE FROM sessions WHERE token_hash=?', (fingerprint(old),))
        db.execute('INSERT INTO sessions VALUES (?,?,?)', (fingerprint(token), user_id, int(time.time())+SESSION_SECONDS))
    secure = request.url.scheme == 'https' or bool(request.headers.get('x-forwarded-proto') == 'https')
    response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, httponly=True, secure=secure, samesite='strict', path='/')
    with database() as db:
        owner = db.execute('SELECT 1 FROM owner_access WHERE user_id=?', (user_id,)).fetchone()
    return {'ok': True, 'redirect': '/dashboard' if owner else '/plans'}


@router.post('/signup', status_code=201)
def signup(body: Credentials, request: Request, response: Response):
    throttle(request, body.mobile)
    encoded = password_hash(body.password.get_secret_value())
    try:
        with database() as db:
            cursor = db.execute('INSERT INTO users(mobile,password_hash,created_at) VALUES (?,?,?)', (body.mobile, encoded, int(time.time())))
            uid = cursor.lastrowid
    except sqlite3.IntegrityError:
        raise HTTPException(409, 'Unable to create this account. Try signing in or use another email or mobile number.')
    return issue_session(request, response, uid)


class LoginCredentials(BaseModel):
    model_config = ConfigDict(extra='forbid')
    mobile: str = Field(min_length=3, max_length=254, validation_alias=AliasChoices('mobile', 'email'))
    password: SecretStr = Field(min_length=12, max_length=128)

    @field_validator('mobile')
    @classmethod
    def normalize_identifier(cls, value):
        return normalize_identifier(value)


@router.post('/signin')
def signin(body: LoginCredentials, request: Request, response: Response):
    throttle(request, body.mobile)
    with database() as db:
        row = db.execute('SELECT id,password_hash FROM users WHERE mobile=?', (body.mobile,)).fetchone()
    # Equal-cost hash work for unknown numbers and wrong passwords.
    encoded = row['password_hash'] if row and row['password_hash'] else 'scrypt$16384$8$5$' + ('00'*16) + '$' + ('00'*32)
    valid = password_matches(body.password.get_secret_value(), encoded)
    if not row or not valid:
        raise HTTPException(401, 'Email, mobile number, or password is incorrect.')
    return issue_session(request, response, row['id'])


@router.post('/signout')
def signout(request: Request, response: Response):
    token = request.cookies.get(COOKIE, '')
    with database() as db:
        db.execute('DELETE FROM sessions WHERE token_hash=?', (fingerprint(token),))
    response.delete_cookie(COOKIE, path='/', httponly=True, samesite='strict')
    return {'ok': True}


@router.get('/me')
def me(request: Request):
    if request.state.user.get('owner_email'):
        return {'email':request.state.user['owner_email'], 'role':'owner', 'billing_exempt':True}
    identifier = request.state.user['mobile']
    if '@' in identifier:
        return {'email': identifier, 'email_verified': False}
    return {'mobile': identifier, 'mobile_verified': False}


class ForgotPasswordRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    email: str = Field(min_length=5, max_length=254)

    @field_validator('email')
    @classmethod
    def validate_email(cls, value):
        value = value.strip().lower()
        if '@' not in value:
            raise ValueError('Enter your registered email address')
        return normalize_identifier(value)


class ResetPasswordRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    token: SecretStr = Field(min_length=20, max_length=512)
    new_password: SecretStr = Field(min_length=12, max_length=128)
    confirm_password: SecretStr = Field(min_length=12, max_length=128)


def _is_ephemeral_cloud() -> bool:
    return bool(os.environ.get('VERCEL') or os.environ.get('AWS_LAMBDA_FUNCTION_NAME'))


def _reset_signing_key() -> bytes:
    seed = os.environ.get('SRP_SECRET_KEY') or os.environ.get('VERCEL_PROJECT_ID') or 'srp-reset-v1-signing-key'
    return hashlib.sha256(seed.encode('utf-8')).digest()


def _issue_signed_reset_token(email: str, expires_at: int) -> str:
    payload = json.dumps({'e': email, 'x': expires_at, 'n': secrets.token_hex(8)}, separators=(',', ':')).encode('utf-8')
    b64 = base64.urlsafe_b64encode(payload).decode('ascii').rstrip('=')
    sig = hmac.new(_reset_signing_key(), b64.encode('ascii'), hashlib.sha256).hexdigest()[:32]
    return f'{b64}.{sig}'


def _verify_signed_reset_token(token: str):
    if '.' not in token:
        return None
    b64, sig = token.rsplit('.', 1)
    expected = hmac.new(_reset_signing_key(), b64.encode('ascii'), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        padded = b64 + '=' * (-len(b64) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode('ascii')).decode('utf-8'))
        email = str(data.get('e', '')).strip().lower()
        exp = int(data.get('x', 0))
        if not email or '@' not in email or exp <= int(time.time()):
            return None
        return {'email': email, 'expires_at': exp}
    except Exception:
        return None


def _send_reset_email(to_email: str, reset_link: str) -> bool:
    host = os.environ.get('SMTP_HOST', '').strip()
    user = os.environ.get('SMTP_USER', '').strip()
    password = os.environ.get('SMTP_PASS', '').strip()
    if not host or not user or not password:
        return False
    port = int(os.environ.get('SMTP_PORT', '587'))
    sender = os.environ.get('SMTP_FROM', SUPPORT_EMAIL).strip() or SUPPORT_EMAIL
    msg = EmailMessage()
    msg['Subject'] = 'Systemic Risk Platform — Update Your Password'
    msg['From'] = sender
    msg['To'] = to_email
    msg.set_content(
        f"Hello,\n\nWe received a request to update the password for your Systemic Risk Platform account ({to_email}).\n\n"
        f"Use the link below to set your new password (valid for 60 minutes):\n{reset_link}\n\n"
        f"If you did not request this, you can safely ignore this message or contact {SUPPORT_EMAIL}.\n"
    )
    try:
        with smtplib.SMTP(host, port, timeout=10) as server:
            server.starttls()
            server.login(user, password)
            server.send_message(msg)
        return True
    except Exception:
        return False


@router.post('/forgot-password')
def forgot_password(body: ForgotPasswordRequest, request: Request):
    throttle(request, 'reset:' + body.email)
    with database() as db:
        row = db.execute('SELECT id, mobile FROM users WHERE LOWER(mobile)=?', (body.email,)).fetchone()
    if not row and not _is_ephemeral_cloud():
        raise HTTPException(404, 'No registered account was found for that email address. Please check the email or create an account.')
    now = int(time.time())
    expires_at = now + RESET_TOKEN_SECONDS
    token = _issue_signed_reset_token(body.email, expires_at)
    uid = row['id'] if row else 0
    with database() as db:
        if uid:
            db.execute('DELETE FROM password_resets WHERE user_id=? OR expires_at <= ?', (uid, now))
        else:
            db.execute('DELETE FROM password_resets WHERE email=? OR expires_at <= ?', (body.email, now))
        db.execute(
            'INSERT INTO password_resets(token_hash, user_id, email, expires_at, used_at) VALUES (?, ?, ?, ?, NULL)',
            (fingerprint(token), uid, body.email, expires_at),
        )
    proto = request.headers.get('x-forwarded-proto') or request.url.scheme
    host = request.headers.get('x-forwarded-host') or request.url.netloc
    reset_link = f'{proto}://{host}/reset-password?token={token}'
    email_sent = _send_reset_email(body.email, reset_link)
    return {
        'ok': True,
        'email': body.email,
        'email_sent': email_sent,
        'reset_link': reset_link,
        'expires_in_minutes': RESET_TOKEN_SECONDS // 60,
        'support_email': SUPPORT_EMAIL,
        'message': (
            f'A password update link has been sent to {body.email}. You can also open it directly below.'
            if email_sent
            else f'Your password update link for {body.email} is ready below (valid for 60 minutes).'
        ),
    }


@router.get('/reset-password/verify')
def verify_reset_token(token: str):
    if not token or len(token) < 20 or len(token) > 512:
        raise HTTPException(400, 'This password update link is invalid or incomplete.')
    token_hash = fingerprint(token)
    with database() as db:
        row = db.execute(
            'SELECT email, expires_at, used_at FROM password_resets WHERE token_hash=?',
            (token_hash,),
        ).fetchone()
    if row:
        if row['used_at'] is not None or row['expires_at'] <= int(time.time()):
            raise HTTPException(400, 'This password update link is invalid, expired, or already used.')
        return {'valid': True, 'email': row['email']}
    signed = _verify_signed_reset_token(token)
    if signed:
        return {'valid': True, 'email': signed['email']}
    raise HTTPException(400, 'This password update link is invalid, expired, or already used.')


@router.post('/reset-password')
def reset_password(body: ResetPasswordRequest, request: Request):
    throttle(request, 'reset-confirm')
    new_pw = body.new_password.get_secret_value()
    confirm_pw = body.confirm_password.get_secret_value()
    if not hmac.compare_digest(new_pw, confirm_pw):
        raise HTTPException(422, 'New password and confirmation password do not match.')
    raw_token = body.token.get_secret_value()
    token_hash = fingerprint(raw_token)
    now = int(time.time())
    encoded = password_hash(new_pw)
    signed = _verify_signed_reset_token(raw_token)
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute(
            'SELECT user_id, email, expires_at, used_at FROM password_resets WHERE token_hash=?',
            (token_hash,),
        ).fetchone()
        if row:
            if row['used_at'] is not None or row['expires_at'] <= now:
                raise HTTPException(400, 'This password update link is invalid, expired, or already used.')
            consumed = db.execute(
                'UPDATE password_resets SET used_at=? WHERE token_hash=? AND used_at IS NULL AND expires_at>?',
                (now, token_hash, now),
            )
            if consumed.rowcount != 1:
                raise HTTPException(400, 'This password update link is invalid, expired, or already used.')
            email = row['email']
        elif signed:
            email = signed['email']
            db.execute(
                'INSERT INTO password_resets(token_hash, user_id, email, expires_at, used_at) VALUES (?, 0, ?, ?, ?)',
                (token_hash, email, signed['expires_at'], now),
            )
        else:
            raise HTTPException(400, 'This password update link is invalid, expired, or already used.')

        user_row = db.execute('SELECT id FROM users WHERE LOWER(mobile)=?', (email,)).fetchone()
        if user_row:
            uid = user_row['id']
            db.execute('UPDATE users SET password_hash=? WHERE id=?', (encoded, uid))
            db.execute('DELETE FROM sessions WHERE user_id=?', (uid,))
        elif _is_ephemeral_cloud():
            db.execute(
                'INSERT INTO users(mobile, password_hash, created_at) VALUES (?, ?, ?)',
                (email, encoded, now),
            )
        else:
            raise HTTPException(404, 'No registered account was found for that email address.')
    return {
        'ok': True,
        'email': email,
        'message': 'Your password has been updated. Please sign in with your new password.',
        'redirect': '/signin',
    }


async def protect(request: Request, call_next):
    path = request.url.path
    # Non-simple custom header blocks browser cross-site form requests; no CORS is enabled.
    if request.method not in ('GET', 'HEAD', 'OPTIONS'):
        origin = request.headers.get('origin')
        proto = request.headers.get('x-forwarded-proto') or request.url.scheme
        host = request.headers.get('x-forwarded-host') or request.url.netloc
        valid_origins = {f'{request.url.scheme}://{request.url.netloc}', f'{proto}://{host}'}
        if request.headers.get('x-srp-request') != '1' or (origin and origin not in valid_origins) or request.headers.get('sec-fetch-site') == 'cross-site':
            return JSONResponse({'detail': 'Request origin could not be verified.'}, status_code=403)
    public = path in (
        '/', '/signin', '/health', '/auth/signup', '/auth/signin', '/favicon.ico',
        '/plans', '/plans/catalog', '/owner/setup', '/auth/owner/setup',
        '/reset-password', '/auth/forgot-password', '/auth/reset-password', '/auth/reset-password/verify',
    )
    request.state.user = await run_in_threadpool(current_user, request)
    if not public and not request.state.user:
        if path in ('/dashboard', '/docs', '/redoc'):
            return RedirectResponse('/signin', status_code=303)
        return JSONResponse({'detail': 'Please sign in to continue.'}, status_code=401, headers={'Cache-Control':'no-store'})
    if request.state.user and not request.state.user.get('owner_email') and not public and path not in ('/auth/me', '/auth/signout', '/plans/current', '/plans/select'):
        from src.api.plans import selected_plan
        if not await run_in_threadpool(selected_plan, request.state.user['id']):
            if path in ('/dashboard', '/docs', '/redoc'):
                return RedirectResponse('/plans', status_code=303)
            return JSONResponse({'detail':'Choose a customer plan to continue.', 'code':'plan_required', 'redirect':'/plans'}, status_code=403, headers={'Cache-Control':'no-store'})
    response = await call_next(request)
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Referrer-Policy'] = 'same-origin'
    response.headers['Content-Security-Policy'] = "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
    if path in ('/docs', '/redoc'):
        response.headers['Content-Security-Policy'] = response.headers['Content-Security-Policy'].replace("script-src 'self'", "script-src https://cdn.jsdelivr.net 'self'").replace("style-src 'self'", "style-src https://cdn.jsdelivr.net 'self'")
    return response
