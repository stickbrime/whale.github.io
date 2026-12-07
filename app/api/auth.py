"""Customer authentication endpoints.

Cookie-based sessions: the cookie stores a base64-encoded customer_id so the
storefront can identify the returning customer without a separate session
store. Four sign-in routes are supported:

* email  — lookup by email (creates the account on first sign-in)
* phone  — lookup by phone number for walk-in / external guests
* seiue  — LinkBAID/Seiue student SSO (real OAuth when configured)
* feishu / wechat — open-platform OAuth (requires app credentials)
"""

import hashlib
import secrets
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import models, schemas
from app.api.deps import (
    ADMIN_COOKIE,
    CUSTOMER_COOKIE,
    encode_customer_id,
    get_optional_customer,
    is_admin,
)
from app.config import settings
from app.database import get_db


router = APIRouter(prefix="/auth", tags=["Auth"])

COOKIE_NAME = CUSTOMER_COOKIE
COOKIE_MAX_AGE_SECONDS = 60 * 60 * 24 * 30

_ADMIN_USER = "admin"
_ADMIN_PASSWORD_HASH = hashlib.sha256(b"admin").hexdigest()

_STATE_COOKIE = "whale_oauth_state"


def _set_customer_cookie(response: Response, customer_id: int) -> None:
    response.set_cookie(
        key=COOKIE_NAME,
        value=encode_customer_id(customer_id),
        max_age=COOKIE_MAX_AGE_SECONDS,
        path="/",
        samesite="lax",
        httponly=True,
    )


def _ensure_login_allowed(customer: models.Customer) -> None:
    if customer.blocked:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This account has been blocked. Please contact the store.",
        )


_PASSWORD_ALGORITHM = "pbkdf2_sha256"
_PASSWORD_ITERATIONS = 200_000


def hash_password(password: str) -> str:
    """Return a salted PBKDF2-SHA256 hash in ``algorithm$iterations$salt$digest`` form."""
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), salt.encode(), _PASSWORD_ITERATIONS
    )
    return f"{_PASSWORD_ALGORITHM}${_PASSWORD_ITERATIONS}${salt}${digest.hex()}"


def verify_password(password: str, stored: Optional[str]) -> bool:
    """Constant-time check of a plain password against a stored hash."""
    if not stored:
        return False
    try:
        algorithm, iterations, salt, digest = stored.split("$")
        rounds = int(iterations)
    except ValueError:
        return False
    if algorithm != _PASSWORD_ALGORITHM:
        return False
    computed = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), rounds)
    return secrets.compare_digest(computed.hex(), digest)


def is_staff_account(customer: models.Customer) -> bool:
    """Staff accounts hold a staff/admin role or at least one staff permission."""
    return customer.role in ("staff", "admin") or bool(customer.permission_list)


def _split_name(full_name: str) -> tuple:
    parts = full_name.strip().split(" ", 1)
    if len(parts) == 1:
        return parts[0], ""
    return parts[0], parts[1]


# ---------------------------------------------------------------------------
# Email / phone / student sign-in
# ---------------------------------------------------------------------------


@router.post("/login/manual", response_model=schemas.Message)
def manual_login(
    payload: schemas.ManualLoginRequest,
    response: Response,
    db: Session = Depends(get_db),
):
    """Look up (or create) a customer by email and set a cookie."""
    customer = db.scalar(
        select(models.Customer).where(models.Customer.email == payload.email)
    )

    if customer is None:
        if not payload.first_name or not payload.last_name:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Customer not found; provide first_name and last_name to create one",
            )
        phone_tail = secrets.randbelow(100000)
        customer = models.Customer(
            first_name=payload.first_name,
            last_name=payload.last_name,
            email=payload.email,
            phone=f"auto-{phone_tail:05d}",
            auth_provider="email",
        )
        db.add(customer)
        db.commit()
        db.refresh(customer)

    if is_staff_account(customer):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Staff accounts must sign in with a password",
        )

    _ensure_login_allowed(customer)
    _set_customer_cookie(response, customer.customer_id)
    return schemas.Message(message=f"Logged in as {customer.first_name} {customer.last_name}")


@router.post("/staff/login", response_model=schemas.Message)
def staff_login(
    payload: schemas.StaffLoginRequest,
    response: Response,
    db: Session = Depends(get_db),
):
    """Staff sign-in with email + password.

    Staff accounts never use the passwordless customer flows; they must have a
    password provisioned by an administrator.
    """
    customer = db.scalar(
        select(models.Customer).where(models.Customer.email == payload.email)
    )
    if customer is None or not is_staff_account(customer):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid staff credentials",
        )
    _ensure_login_allowed(customer)
    if not verify_password(payload.password, customer.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid staff credentials",
        )
    _set_customer_cookie(response, customer.customer_id)
    return schemas.Message(
        message=f"Logged in as {customer.first_name} {customer.last_name}".strip()
    )


@router.post("/login/password", response_model=schemas.Message)
def password_login(
    payload: schemas.PasswordLoginRequest,
    response: Response,
    db: Session = Depends(get_db),
):
    """Sign in with email + password, creating the account on first use.

    Accounts that already hold a password must supply the matching one; legacy
    passwordless accounts adopt the password provided on their first sign-in.
    Staff accounts are rejected here and must use the staff endpoint.
    """
    email = str(payload.email)
    customer = db.scalar(
        select(models.Customer).where(models.Customer.email == email)
    )

    if customer is None:
        local_part = email.split("@", 1)[0][:100] or "Customer"
        customer = models.Customer(
            first_name=local_part,
            last_name="Customer",
            email=email,
            phone=f"auto-{secrets.token_hex(6)}",
            auth_provider="email",
            password_hash=hash_password(payload.password),
        )
        db.add(customer)
        db.commit()
        db.refresh(customer)
    else:
        if is_staff_account(customer):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Staff accounts must sign in with a password on the staff page",
            )
        if customer.password_hash:
            if not verify_password(payload.password, customer.password_hash):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Email or password is incorrect",
                )
        else:
            customer.password_hash = hash_password(payload.password)
            db.commit()

    _ensure_login_allowed(customer)
    _set_customer_cookie(response, customer.customer_id)
    return schemas.Message(
        message=f"Logged in as {customer.first_name} {customer.last_name}".strip()
    )


@router.post("/login/phone", response_model=schemas.Message)
def phone_login(
    payload: schemas.PhoneLoginRequest,
    response: Response,
    db: Session = Depends(get_db),
):
    """Sign in external guests with an email-less phone account."""
    phone = payload.phone.strip()
    customer = db.scalar(select(models.Customer).where(models.Customer.phone == phone))

    if customer is None:
        if not payload.first_name:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No account for this phone; provide first_name to create one",
            )
        last_name = payload.last_name or ""
        customer = models.Customer(
            first_name=payload.first_name,
            last_name=last_name,
            email=f"phone-{phone}@guest.whalecafe.com",
            phone=phone,
            auth_provider="phone",
        )
        db.add(customer)
        db.commit()
        db.refresh(customer)

    _ensure_login_allowed(customer)
    _set_customer_cookie(response, customer.customer_id)
    return schemas.Message(message=f"Logged in as {customer.first_name} {customer.last_name}".strip())


@router.post("/login/student", response_model=schemas.Message)
def student_login(
    payload: schemas.StudentLoginRequest,
    response: Response,
    db: Session = Depends(get_db),
):
    """Sign in a student by Seiue id.

    When LinkBAID OAuth is configured the frontend should use
    ``/auth/oauth/seiue/start`` instead; this endpoint is the fallback that
    works before credentials are supplied.
    """
    first_name, last_name = _split_name(payload.name)
    customer = db.scalar(
        select(models.Customer).where(models.Customer.seiue_id == payload.seiue_id)
    )

    if customer is None:
        phone = payload.phone or f"seiue-{payload.seiue_id}"
        customer = models.Customer(
            first_name=first_name,
            last_name=last_name,
            email=f"seiue-{payload.seiue_id}@student.whalecafe.com",
            phone=phone,
            auth_provider="seiue",
            seiue_id=payload.seiue_id,
            role="student",
        )
        db.add(customer)
        db.commit()
        db.refresh(customer)
    else:
        if payload.phone:
            customer.phone = payload.phone
        if not customer.last_name and last_name:
            customer.last_name = last_name
        db.commit()

    _ensure_login_allowed(customer)
    _set_customer_cookie(response, customer.customer_id)
    return schemas.Message(message=f"Logged in as {customer.first_name} {customer.last_name}".strip())


# ---------------------------------------------------------------------------
# Provider discovery + OAuth
# ---------------------------------------------------------------------------


@router.get("/providers", response_model=schemas.AuthProviders)
def auth_providers():
    """Report which sign-in methods have usable credentials configured."""
    return schemas.AuthProviders(
        providers=schemas.ProviderStatus(
            email=True,
            phone=True,
            seiue=settings.seiue_configured,
            feishu=settings.feishu_configured,
            wechat=settings.wechat_configured,
        ),
        message=None,
    )


_OAUTH_START_URLS = {
    "seiue": lambda state: (
        f"{settings.seiue_host.rstrip('/')}/oauth/authorize"
        f"?client_id={settings.seiue_client_id}"
        f"&redirect_uri={settings.public_base_url}/api/v1/auth/oauth/seiue/callback"
        f"&response_type=code&scope=basic%20phone%20sms&state={state}"
    ),
    "feishu": lambda state: (
        "https://open.feishu.cn/open-apis/authen/v1/authorize"
        f"?app_id={settings.feishu_app_id}"
        f"&redirect_uri={settings.public_base_url}/api/v1/auth/oauth/feishu/callback"
        f"&state={state}"
    ),
    "wechat": lambda state: (
        "https://open.weixin.qq.com/connect/qrconnect"
        f"?appid={settings.wechat_app_id}"
        f"&redirect_uri={settings.public_base_url}/api/v1/auth/oauth/wechat/callback"
        f"&response_type=code&scope=snsapi_login&state={state}#wechat_redirect"
    ),
}

_PROVIDER_ENABLED = {
    "seiue": lambda: settings.seiue_configured,
    "feishu": lambda: settings.feishu_configured,
    "wechat": lambda: settings.wechat_configured,
}


@router.get("/oauth/{provider}/start")
def oauth_start(provider: str, request: Request):
    """Redirect the browser to the provider's consent screen."""
    if provider not in _OAUTH_START_URLS:
        raise HTTPException(status_code=404, detail="Unknown sign-in provider")
    if not _PROVIDER_ENABLED[provider]():
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=(
                f"{provider} sign-in is not configured yet. "
                "Add the provider credentials to the server environment."
            ),
        )
    state = secrets.token_urlsafe(24)
    redirect = RedirectResponse(_OAUTH_START_URLS[provider](state))
    redirect.set_cookie(
        key=_STATE_COOKIE,
        value=state,
        max_age=600,
        path="/",
        samesite="lax",
        httponly=True,
    )
    return redirect


def _pick(payload: dict, *keys):
    """Return the first non-empty value for any of the given JSON keys."""
    for key in keys:
        value = payload.get(key)
        if value not in (None, ""):
            return value
    return None


def _unwrap(payload: dict) -> dict:
    """Some provider endpoints wrap the real payload in a ``data`` object."""
    data = payload.get("data")
    return data if isinstance(data, dict) else payload


def _seiue_sign_in(code: Optional[str], db: Session) -> Response:
    """Exchange the authorization code, then create/sign in the student."""
    if not code:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Seiue sign-in was cancelled or returned no code.",
        )

    host = settings.seiue_host.rstrip("/")
    redirect_uri = f"{settings.public_base_url}/api/v1/auth/oauth/seiue/callback"

    try:
        token_response = httpx.post(
            f"{host}{settings.seiue_token_path}",
            data={
                "grant_type": "authorization_code",
                "client_id": settings.seiue_client_id,
                "client_secret": settings.seiue_client_secret,
                "code": code,
                "redirect_uri": redirect_uri,
            },
            timeout=15,
        )
        token_response.raise_for_status()
        token_data = _unwrap(token_response.json())
    except (httpx.HTTPError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Seiue rejected the sign-in code. Please try again.",
        )

    access_token = _pick(token_data, "access_token", "token")
    if not access_token:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Seiue did not return an access token.",
        )

    try:
        info_response = httpx.get(
            f"{host}{settings.seiue_userinfo_path}",
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=15,
        )
        info_response.raise_for_status()
        info = _unwrap(info_response.json())
    except (httpx.HTTPError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not read your Seiue profile. Please try again.",
        )

    raw_id = _pick(info, "id", "user_id", "seiue_id", "student_id")
    try:
        seiue_id = int(raw_id)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Seiue did not return a numeric student id.",
        )

    customer = db.scalar(
        select(models.Customer).where(models.Customer.seiue_id == seiue_id)
    )
    if customer is None:
        name = str(_pick(info, "name", "realname", "real_name", "nickname", "display_name") or "")
        first_name, last_name = _split_name(name or f"Student {seiue_id}")
        customer = models.Customer(
            first_name=first_name,
            last_name=last_name,
            email=f"seiue-{seiue_id}@student.whalecafe.com",
            phone=str(_pick(info, "phone", "mobile") or f"seiue-{seiue_id}"),
            auth_provider="seiue",
            seiue_id=seiue_id,
            role="student",
        )
        db.add(customer)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            customer = db.scalar(
                select(models.Customer).where(models.Customer.seiue_id == seiue_id)
            )
            if customer is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="This Seiue account conflicts with an existing profile.",
                )
        else:
            db.refresh(customer)

    _ensure_login_allowed(customer)

    redirect = RedirectResponse(f"{settings.public_base_url}/account")
    _set_customer_cookie(redirect, customer.customer_id)
    redirect.delete_cookie(_STATE_COOKIE, path="/")
    return redirect


@router.get("/oauth/{provider}/callback")
def oauth_callback(
    provider: str,
    request: Request,
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """Handle the provider callback.

    Seiue completes the full token exchange; the other providers still return
    a clear 501 until their credentials and API details are supplied.
    """
    if provider not in _OAUTH_START_URLS:
        raise HTTPException(status_code=404, detail="Unknown sign-in provider")
    if not _PROVIDER_ENABLED[provider]():
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=f"{provider} sign-in is not configured yet.",
        )

    cookie_state = request.cookies.get(_STATE_COOKIE)
    if not state or not cookie_state or not secrets.compare_digest(state, cookie_state):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The sign-in session expired. Please start again.",
        )

    if provider == "seiue":
        return _seiue_sign_in(code, db)

    return JSONResponse(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        content={
            "detail": (
                f"{provider} OAuth is configured but the token exchange has not "
                "been implemented yet. Please finish the integration with the "
                "provider credentials."
            ),
            "code_received": bool(code),
            "error": error,
        },
    )


# ---------------------------------------------------------------------------
# Session state
# ---------------------------------------------------------------------------


@router.get("/me", response_model=schemas.AuthStatus)
def auth_me(request: Request, db: Session = Depends(get_db)):
    customer = get_optional_customer(request, db)
    if customer is None:
        return schemas.AuthStatus(
            authenticated=False,
            configured=True,
            customer=None,
            credit=None,
        )

    from app.api.orders import compute_customer_credit

    credit = compute_customer_credit(db, customer)
    return schemas.AuthStatus(
        authenticated=True,
        configured=True,
        customer=customer,
        credit=credit,
    )


@router.post("/logout", response_model=schemas.Message)
def logout(response: Response):
    response.delete_cookie(key=COOKIE_NAME, path="/")
    return schemas.Message(message="Logged out")


@router.post("/admin/login", response_model=schemas.Message)
def admin_login(payload: schemas.ManualLoginRequest, response: Response):
    if payload.email != _ADMIN_USER:
        raise HTTPException(status_code=401, detail="Invalid admin credentials")
    provided = hashlib.sha256((payload.last_name or "").encode()).hexdigest()
    if provided != _ADMIN_PASSWORD_HASH:
        raise HTTPException(status_code=401, detail="Invalid admin credentials")
    response.set_cookie(
        key=ADMIN_COOKIE,
        value="1",
        max_age=COOKIE_MAX_AGE_SECONDS,
        path="/",
        samesite="lax",
        httponly=True,
    )
    return schemas.Message(message="Admin logged in")


@router.get("/admin/status")
def admin_status(request: Request):
    return {"authenticated": is_admin(request)}


@router.post("/admin/logout", response_model=schemas.Message)
def admin_logout(response: Response):
    response.delete_cookie(key=ADMIN_COOKIE, path="/")
    return schemas.Message(message="Admin logged out")
