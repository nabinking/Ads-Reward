import os
import json
import hmac
import hashlib
import time
import ssl
import re
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qsl, urlparse, unquote

import pg8000
from aiohttp import web
from dotenv import load_dotenv

load_dotenv(".env")

BOT_TOKEN = os.getenv("BOT_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")
POSTBACK_SECRET = os.getenv("POSTBACK_SECRET")

CLEANADS_CALLBACK_SECRET = os.getenv("CLEANADS_CALLBACK_SECRET")
CLEANADS_PLACEMENT_ID = "pl_ggc8txWHuaJC"

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN .env मा भेटिएन")

if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL .env मा भेटिएन")


def get_db_connection():
    url = urlparse(DATABASE_URL)

    return pg8000.dbapi.connect(
        user=unquote(url.username),
        password=unquote(url.password),
        host=url.hostname,
        port=url.port or 5432,
        database=url.path.lstrip("/"),
        ssl_context=ssl.create_default_context(),
        timeout=15
    )


def verify_telegram_data(init_data):
    try:
        data = dict(parse_qsl(init_data, keep_blank_values=True))

        received_hash = data.pop("hash", None)
        if not received_hash:
            return None

        check_string = "\n".join(
            f"{key}={value}" for key, value in sorted(data.items())
        )

        secret_key = hmac.new(
            b"WebAppData",
            BOT_TOKEN.encode(),
            hashlib.sha256
        ).digest()

        calculated_hash = hmac.new(
            secret_key,
            check_string.encode(),
            hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(calculated_hash, received_hash):
            return None

        auth_date = int(data.get("auth_date", "0"))

        if auth_date > time.time() + 60:
            return None

        if time.time() - auth_date > 86400:
            return None

        user = json.loads(data.get("user", "{}"))
        if not user.get("id"):
            return None

        return user

    except (ValueError, TypeError, json.JSONDecodeError):
        return None


async def health(request):
    return web.json_response({
        "status": "ok",
        "service": "Ads Reward API",
        "database": "Neon PostgreSQL"
    })


async def get_me(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response(
            {"error": "Invalid request"},
            status=400
        )

    init_data = body.get("initData", "")

    if not init_data:
        return web.json_response(
            {"error": "Telegram authentication required"},
            status=401
        )

    user = verify_telegram_data(init_data)

    if not user:
        return web.json_response(
            {"error": "Invalid or expired Telegram authentication"},
            status=401
        )

    user_id = int(user["id"])
    conn = None

    try:
        conn = get_db_connection()
        cur = conn.cursor()

        cur.execute(
            """
            SELECT u.user_id, u.username, u.points, u.pending_points,
                   pp.country
            FROM users u
            LEFT JOIN payout_profiles pp ON pp.user_id = u.user_id
            WHERE u.user_id = %s
            """,
            (user_id,)
        )

        row = cur.fetchone()
        cur.close()

        if not row:
            return web.json_response(
                {"error": "User not registered. Start the bot first."},
                status=404
            )

        return web.json_response({
            "success": True,
            "user": {
                "id": int(row[0]),
                "username": row[1],
                "points": str(row[2]) if row[2] is not None else "0",
                "pending_points": str(row[3]) if row[3] is not None else "0",
                "country": row[4]
            }
        })

    except Exception as e:
        import traceback
        print("DATABASE ERROR TYPE:", type(e).__name__, flush=True)
        traceback.print_exc()
        return web.json_response(
            {"error": "Database error"},
            status=500
        )

    finally:
        if conn:
            conn.close()




async def monetag_postback(request):
    params = request.rel_url.query

    supplied_secret = params.get("secret", "")
    if not POSTBACK_SECRET or not hmac.compare_digest(
        supplied_secret, POSTBACK_SECRET
    ):
        return web.Response(text="Unauthorized", status=403)

    if params.get("reward_event_type") != "valued":
        return web.Response(text="Ignored", status=200)

    try:
        user_id = int(params.get("telegram_id", ""))
        zone_id = int(params.get("zone_id", ""))
        sub_raw = params.get("sub_zone_id", "")
        sub_zone_id = int(sub_raw) if sub_raw else None
        event_type = params.get("event_type", "")
        ymid = params.get("ymid", "")
        price = Decimal(params.get("estimated_price", "0"))

        if not (0 < user_id <= 9223372036854775807):
            raise ValueError("Invalid user ID")
        if zone_id != 12424697:
            raise ValueError("Invalid zone")
        if event_type != "impression":
            raise ValueError("Invalid event type")
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", ymid):
            raise ValueError("Invalid ymid")
        if not price.is_finite() or price < 0:
            raise ValueError("Invalid price")

    except (ValueError, InvalidOperation):
        return web.Response(text="Invalid data", status=200)

    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor()

        cur.execute(
            "SELECT 1 FROM users WHERE user_id = %s",
            (user_id,)
        )
        if not cur.fetchone():
            conn.commit()
            return web.Response(text="User not registered", status=200)

        cur.execute(
            """
            INSERT INTO monetag_reward_events
            (ymid, user_id, zone_id, sub_zone_id, event_type,
             reward_event_type, estimated_price)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (ymid) DO NOTHING
            RETURNING ymid
            """,
            (ymid, user_id, zone_id, sub_zone_id,
             event_type, "valued", price)
        )

        if not cur.fetchone():
            conn.commit()
            return web.Response(text="Duplicate event", status=200)

        price = price.quantize(Decimal("0.0000001"))
        points = price * Decimal("350")

        cur.execute(
            """
            UPDATE users
            SET points = COALESCE(points, 0) + %s
            WHERE user_id = %s
            """,
            (points, user_id)
        )

        cur.execute(
            """
            INSERT INTO transactions (user_id, points, reason)
            VALUES (%s, %s, %s)
            """,
            (user_id, points, "Monetag verified valued ad")
        )

        conn.commit()
        print("Monetag reward credited:", user_id, ymid, flush=True)
        return web.Response(text="OK", status=200)

    except Exception as e:
        if conn:
            conn.rollback()
        print("POSTBACK ERROR:", type(e).__name__, flush=True)
        return web.Response(text="Temporary error", status=500)

    finally:
        if conn:
            conn.close()


async def cleanads_reward(request):
    if not CLEANADS_CALLBACK_SECRET:
        print("CleanAds callback secret is not configured", flush=True)
        return web.Response(text="Not configured", status=503)

    params = request.rel_url.query
    imp_id = params.get("imp_id", "")
    placement_id = params.get("placement_id", "")
    user_verified = params.get("user_verified", "")
    supplied_sig = params.get("sig", "")

    try:
        user_id = int(params.get("user_id", ""))
        ts = int(params.get("ts", ""))

        if not (0 < user_id <= 9223372036854775807):
            raise ValueError("Invalid user ID")

        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", imp_id):
            raise ValueError("Invalid impression ID")

        if placement_id != CLEANADS_PLACEMENT_ID:
            raise ValueError("Invalid placement")

        if user_verified != "1":
            raise ValueError("User is not verified")

        if abs(time.time() - ts) > 3600:
            raise ValueError("Expired callback")

        if not re.fullmatch(r"[0-9a-fA-F]{64}", supplied_sig):
            raise ValueError("Invalid signature format")

    except (ValueError, TypeError):
        return web.Response(text="Invalid callback data", status=400)

    message = f"{imp_id}:{user_id}:{ts}".encode()
    expected_sig = hmac.new(
        CLEANADS_CALLBACK_SECRET.encode(),
        message,
        hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(expected_sig, supplied_sig.lower()):
        return web.Response(text="Invalid signature", status=403)

    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor()

        cur.execute(
            "SELECT 1 FROM users WHERE user_id = %s",
            (user_id,)
        )
        if not cur.fetchone():
            conn.rollback()
            return web.Response(text="User not registered", status=200)

        cur.execute(
            """
            INSERT INTO cleanads_reward_events
                (imp_id, user_id, placement_id, user_verified, callback_ts)
            VALUES (%s, %s, %s, TRUE, %s)
            ON CONFLICT (imp_id) DO NOTHING
            RETURNING imp_id
            """,
            (imp_id, user_id, placement_id, ts)
        )

        inserted = cur.fetchone()
        conn.commit()
        cur.close()

        if not inserted:
            return web.Response(text="Duplicate event", status=200)

        print("CleanAds pending completion recorded:", imp_id, flush=True)
        return web.Response(text="OK", status=200)

    except Exception as e:
        if conn:
            conn.rollback()
        print("CLEANADS CALLBACK ERROR:", type(e).__name__, flush=True)
        return web.Response(text="Temporary error", status=500)

    finally:
        if conn:
            conn.close()


ALLOWED_ORIGINS = {"https://nabinking.github.io"}


@web.middleware
async def cors_middleware(request, handler):
    origin = request.headers.get("Origin")

    if request.method == "OPTIONS":
        response = web.Response(status=204)
    else:
        response = await handler(request)

    if origin in ALLOWED_ORIGINS:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"

    return response


app = web.Application(
    client_max_size=16384,
    middlewares=[cors_middleware]
)


app.router.add_get("/health", health)
app.router.add_post("/api/me", get_me)
app.router.add_get("/postback", monetag_postback)
app.router.add_get("/cleanads/reward", cleanads_reward)


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8080"))
    print(f"Ads Reward API running on port {port}...")
    web.run_app(app, host="0.0.0.0", port=port)
