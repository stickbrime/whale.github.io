"""WeChat Pay (via YunGouOS) — native QR payments and async callbacks."""

import hashlib
import hmac
import random
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Dict, Optional
from urllib.parse import parse_qsl

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import PlainTextResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import models
from app.api.common import get_or_404
from app.config import settings
from app.database import get_db


router = APIRouter(prefix="/payments", tags=["Payments"])

# Out trade numbers are "CS" + 8-digit order id + 14-digit timestamp + 4 random digits.
# Embedding the order id lets any previously issued QR code settle the same order.
_OUT_TRADE_NO_RE = re.compile(r"^CS(\d{8})\d{18}$")

# YunGouOS request signing: only the required parameters participate.
_REQUEST_SIGN_FIELDS = ("out_trade_no", "total_fee", "mch_id", "body")
# YunGouOS callback signing: the fields marked "参与签名" in the notify docs.
_CALLBACK_SIGN_FIELDS = ("code", "orderNo", "outTradeNo", "payNo", "money", "mchId")


def _sign(params: Dict[str, str], key: str) -> str:
    """ASCII-sort parameters, append the merchant key, and return an uppercase MD5."""
    payload = "&".join(
        f"{name}={params[name]}" for name in sorted(params) if params.get(name)
    )
    return hashlib.md5(f"{payload}&key={key}".encode("utf-8")).hexdigest().upper()


def _to_https(url: str) -> str:
    """YunGouOS returns QR images over plain HTTP; the storefront is served via HTTPS."""
    if url.startswith("http://"):
        return "https://" + url[len("http://") :]
    return url


def _find_order(db: Session, out_trade_no: str) -> Optional[models.Order]:
    match = _OUT_TRADE_NO_RE.match(out_trade_no)
    if match:
        order = db.get(models.Order, int(match.group(1)))
        if order is not None:
            return order
    return db.scalar(
        select(models.Order).where(models.Order.payment_out_trade_no == out_trade_no)
    )


@router.post("/wechat/orders/{order_id}")
def create_wechat_payment(order_id: int, db: Session = Depends(get_db)):
    """Create (or refresh) the WeChat native QR code for a pending order."""
    if not settings.yungouos_configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="WeChat Pay is not configured on the server",
        )

    order = get_or_404(db, models.Order, order_id, "Order")
    if order.payment_status == "paid":
        return {"order_id": order_id, "paid": True, "qr_url": None}
    if order.payment_method != "wechat":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This order was not created for WeChat Pay",
        )
    if order.payment_status != "pending":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot pay an order in status '{order.payment_status}'",
        )

    out_trade_no = (
        f"CS{order.order_id:08d}{datetime.now():%Y%m%d%H%M%S}{random.randint(1000, 9999)}"
    )
    payload = {
        "out_trade_no": out_trade_no,
        "total_fee": f"{order.total_amount:.2f}",
        "mch_id": settings.yungouos_wx_mch_id,
        "body": f"鲸鱼咖啡订单 #{order.order_id}",
        "type": "2",
        "notify_url": settings.yungouos_notify_url,
        "attach": str(order.order_id),
    }
    payload["sign"] = _sign(
        {name: payload[name] for name in _REQUEST_SIGN_FIELDS},
        settings.yungouos_wx_key,
    )

    try:
        response = httpx.post(
            settings.yungouos_native_pay_url, data=payload, timeout=15.0
        )
        response.raise_for_status()
        result = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="WeChat Pay gateway is unreachable",
        ) from exc

    if result.get("code") != 0:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(result.get("msg") or "WeChat Pay rejected the order"),
        )

    order.payment_out_trade_no = out_trade_no
    db.commit()

    return {
        "order_id": order_id,
        "paid": False,
        "out_trade_no": out_trade_no,
        "qr_url": _to_https(str(result.get("data") or "")),
    }


@router.post("/wechat/notify", include_in_schema=False)
async def wechat_notify(request: Request, db: Session = Depends(get_db)):
    """Verify a YunGouOS callback and mark the matching order as paid.

    Must answer the literal string ``SUCCESS`` or the gateway keeps retrying.
    """
    # Parse the urlencoded body directly; avoids the python-multipart dependency.
    body = (await request.body()).decode("utf-8", errors="replace")
    data = dict(parse_qsl(body, keep_blank_values=True))

    if not settings.yungouos_configured:
        return PlainTextResponse("FAIL")

    received_sign = data.get("sign", "")
    expected_sign = _sign(
        {name: data.get(name, "") for name in _CALLBACK_SIGN_FIELDS},
        settings.yungouos_wx_key,
    )
    if not received_sign or not hmac.compare_digest(
        received_sign.upper(), expected_sign
    ):
        return PlainTextResponse("FAIL")
    if data.get("mchId") != settings.yungouos_wx_mch_id:
        return PlainTextResponse("FAIL")

    # code=0 means the payment failed; acknowledge so retries stop.
    if data.get("code") != "1":
        return PlainTextResponse("SUCCESS")

    order = _find_order(db, data.get("outTradeNo", ""))
    if order is None:
        return PlainTextResponse("FAIL")

    try:
        paid_amount = Decimal(data.get("money", "0"))
    except InvalidOperation:
        return PlainTextResponse("FAIL")
    if paid_amount != order.total_amount:
        return PlainTextResponse("FAIL")

    if order.payment_status == "pending":
        order.payment_status = "paid"
        order.payment_trade_no = data.get("payNo") or order.payment_trade_no
        order.payment_out_trade_no = data.get("outTradeNo") or order.payment_out_trade_no
        db.commit()
    elif order.payment_status != "paid":
        return PlainTextResponse("FAIL")

    return PlainTextResponse("SUCCESS")
