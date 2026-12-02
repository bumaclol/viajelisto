from __future__ import annotations

"""Servidor de TravelEquality: cuentas, listas y viaje."""

# ==========================================
# 1. IMPORTACIONES Y CONFIGURACIÓN INICIAL
# ==========================================
import hashlib
import json
import os
import secrets
import smtplib
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from fastapi import BackgroundTasks, FastAPI, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from db import connect, iniciar_supabase, usa_supabase

GOOGLE_CLIENT_ID = "798614168486-2f1rh7quro0s2ea52hd6gf9aptotsfp0.apps.googleusercontent.com"
ROOT = Path(__file__).resolve().parent
WEB_DIR = ROOT / "publico"
_LOCK = threading.Lock()

app = FastAPI(title="TravelEquality")
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"https?://(localhost|127\.0\.0\.1)(:\d+)?$",
    allow_methods=["*"],
    allow_headers=["*"],
)

_ATTEMPTS: dict[str, list[datetime]] = {}
_WINDOW = timedelta(minutes=10)
_MAX_ATTEMPTS = 8
_MISMO_AVISO = "Si el correo está registrado, el código queda listo."


def client_key(request: Request, action: str) -> str:
    forwarded = request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for") or ""
    ip = forwarded.split(",")[0].strip()
    if not ip and request.client is not None:
        ip = request.client.host
    return f"{action}:{ip or 'local'}"


def _recent(request: Request, action: str) -> tuple[str, list[datetime]]:
    key = client_key(request, action)
    moment = now()
    recent = [item for item in _ATTEMPTS.get(key, []) if moment - item < _WINDOW]
    return key, recent


def blocked(request: Request, action: str) -> bool:
    key, recent = _recent(request, action)
    _ATTEMPTS[key] = recent
    return len(recent) >= _MAX_ATTEMPTS


def note_attempt(request: Request, action: str) -> None:
    key, recent = _recent(request, action)
    recent.append(now())
    _ATTEMPTS[key] = recent


def limited(request: Request, action: str) -> bool:
    if blocked(request, action):
        return True
    note_attempt(request, action)
    return False


# ==========================================
# 2. UTILIDADES DE TIEMPO Y FECHAS
# ==========================================
def now() -> datetime:
    return datetime.now(timezone.utc)


def stamp(moment: datetime) -> str:
    return moment.isoformat()


# ==========================================
# 3. CONEXIÓN E INICIALIZACIÓN DE LA BASE DE DATOS
# ==========================================
def _cuando(value) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def init_db() -> None:
    with _LOCK, connect() as connection:
        iniciar_supabase(connection)


# ==========================================
# 4. UTILIDADES DE SEGURIDAD Y VALIDACIONES
# ==========================================
def fail(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def looks_like_email(email: str) -> bool:
    if "@" not in email or " " in email:
        return False
    name, _, domain = email.partition("@")
    return bool(name) and "." in domain and not domain.startswith(".") and not domain.endswith(".")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 100_000)
    return f"{salt.hex()}:{digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    salt_hex, _, digest_hex = stored.partition(":")
    if not salt_hex or not digest_hex:
        return False
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), 100_000)
    return secrets.compare_digest(digest.hex(), digest_hex)


def public_user(row) -> dict:
    return {
        "name": row["name"],
        "email": row["email"],
        "phone": row["phone"] or "",
        "photo": row["photo"],
    }


# ==========================================
# 5. GESTIÓN DE TOKENS DE SESIÓN
# ==========================================
def issue_token(connection, user_id: int, kind: str, hours: int) -> str:
    connection.execute("DELETE FROM tokens WHERE user_id = ? AND kind = ?", (user_id, kind))
    token = secrets.token_urlsafe(9)
    expires = stamp(now() + timedelta(hours=hours))
    connection.execute(
        "INSERT INTO tokens (token, user_id, kind, expires_at) VALUES (?, ?, ?, ?)",
        (token, user_id, kind, expires),
    )
    return token


def issue_code(connection, user_id: int, kind: str, minutes: int) -> str:
    connection.execute("DELETE FROM tokens WHERE user_id = ? AND kind = ?", (user_id, kind))
    while True:
        code = f"{secrets.randbelow(1_000_000):06d}"
        exists = connection.execute("SELECT 1 FROM tokens WHERE token = ?", (code,)).fetchone()
        if exists is None:
            break
    connection.execute(
        "INSERT INTO tokens (token, user_id, kind, expires_at) VALUES (?, ?, ?, ?)",
        (code, user_id, kind, stamp(now() + timedelta(minutes=minutes))),
    )
    return code


def enviar_confirmacion_en_segundo_plano(email: str, user_id: int, code: str) -> None:
    if enviar_codigo(email, code, minutos=15):
        return
    print("correo_confirmacion_no_enviado")
    with _LOCK, connect() as connection:
        connection.execute("DELETE FROM tokens WHERE user_id = ? AND kind = ?", (user_id, "verify"))


def take_token(connection, token: str, kind: str):
    row = connection.execute(
        """
        SELECT tokens.token, tokens.expires_at, users.id, users.email
        FROM tokens
        JOIN users ON users.id = tokens.user_id
        WHERE tokens.token = ? AND tokens.kind = ?
        """,
        (token, kind),
    ).fetchone()
    if row is None:
        return None
    if _cuando(row["expires_at"]) < now():
        connection.execute("DELETE FROM tokens WHERE token = ?", (token,))
        return None
    return row


def user_from_header(authorization: str | None):
    if not authorization or not authorization.startswith("Bearer "):
        return None
    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        return None
    with _LOCK, connect() as connection:
        row = take_token(connection, token, "session")
        if row is None:
            return None
        found = connection.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
        return None if found is None else dict(found)


# ==========================================
# 6. MODELOS DE PYDANTIC (ESQUEMAS DE ENTRADA)
# ==========================================
class RegistroIn(BaseModel):
    name: str
    email: str
    password: str


class SocialIn(BaseModel):
    provider: str


class GoogleIn(BaseModel):
    id_token: str


class EntrarIn(BaseModel):
    email: str
    password: str


class TokenIn(BaseModel):
    token: str


class RestablecerIn(BaseModel):
    token: str
    password: str


class CambiarIn(BaseModel):
    actual: str
    nueva: str


class PerfilIn(BaseModel):
    name: str | None = None
    phone: str | None = None


class FotoIn(BaseModel):
    photo: str | None = None


class CorreoIn(BaseModel):
    email: str = ""
    correo: str = ""

    def direccion(self) -> str:
        return (self.correo or self.email).strip().lower()


class DatosIn(BaseModel):
    listas: list
    viajes: list


# ==========================================
# 7. EVENTO DE INICIO Y RUTA DE SALUD
# ==========================================
def asegurar_cuenta_presentacion() -> None:
    email = "jose@viajelisto.cl"
    with _LOCK, connect() as connection:
        row = connection.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
        if row is not None:
            return
        connection.execute(
            "INSERT INTO users (name, email, password_hash, verified) VALUES (?, ?, ?, 1)",
            ("Jose Tomas", email, hash_password("viaje123")),
        )


@app.on_event("startup")
def startup() -> None:
    init_db()
    asegurar_cuenta_presentacion()


def archivo_web(ruta: str) -> Path | None:
    raiz = WEB_DIR.resolve()
    limpio = ruta.strip("/")
    destino = raiz / limpio if limpio else raiz / "index.html"
    destino = destino.resolve()
    try:
        destino.relative_to(raiz)
    except ValueError:
        return None
    if destino.is_dir():
        destino = destino / "index.html"
    if destino.is_file():
        return destino
    return None


def responder_archivo(path: Path) -> FileResponse:
    tipos = {
        ".js": "application/javascript",
        ".mjs": "application/javascript",
        ".json": "application/json",
        ".wasm": "application/wasm",
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".html": "text/html; charset=utf-8",
    }
    media = tipos.get(path.suffix.lower())
    if media is None:
        return FileResponse(path)
    return FileResponse(path, media_type=media)


@app.get("/")
def inicio():
    pagina = archivo_web("")
    if pagina is not None:
        return responder_archivo(pagina)
    return {
        "ok": True,
        "mensaje": "Servidor de TravelEquality en marcha.",
        "salud": "/salud",
        "docs": "/docs",
    }


@app.get("/salud")
def salud() -> dict:
    return {"ok": True, "base": "supabase" if usa_supabase() else "sqlite"}


# ==========================================
# 8. RUTAS DE AUTENTICACIÓN Y GESTIÓN DE CUENTAS
# ==========================================
@app.post("/auth/registro")
def registro(body: RegistroIn, request: Request, background_tasks: BackgroundTasks):
    if limited(request, "registro"):
        return fail(429, "Demasiados intentos. Espera unos minutos.")
    name = body.name.strip()
    email = body.email.strip().lower()
    if not name:
        return fail(400, "Escribe tu nombre.")
    if not looks_like_email(email):
        return fail(400, "Escribe un correo válido.")
    if len(body.password) < 6:
        return fail(400, "La contraseña necesita al menos 6 caracteres.")
    if not correo_disponible():
        with _LOCK, connect() as connection:
            existing = connection.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
            if existing is not None:
                return fail(400, "Ese correo ya tiene una cuenta.")
            cursor = connection.execute(
                "INSERT INTO users (name, email, password_hash, verified) VALUES (?, ?, ?, 1)",
                (name, email, hash_password(body.password)),
            )
            row = connection.execute("SELECT * FROM users WHERE id = ?", (cursor.lastrowid,)).fetchone()
            session = issue_token(connection, row["id"], "session", 24 * 30)
        return {
            "ok": True,
            "token": session,
            "mensaje": "La cuenta quedó creada. No se pudo enviar el correo de confirmación.",
            **public_user(row),
        }

    with _LOCK, connect() as connection:
        existing = connection.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
        if existing is not None:
            return fail(400, "Ese correo ya tiene una cuenta.")
        cursor = connection.execute(
            "INSERT INTO users (name, email, password_hash, verified) VALUES (?, ?, ?, 0)",
            (name, email, hash_password(body.password)),
        )
        user_id = cursor.lastrowid
        code = issue_code(connection, user_id, "verify", 15)
    background_tasks.add_task(enviar_confirmacion_en_segundo_plano, email, user_id, code)
    return {"ok": True, "mensaje": "La cuenta se creó. Revisa tu correo para confirmar."}


@app.post("/auth/social")
def social(body: SocialIn, request: Request):
    if limited(request, "social"):
        return fail(429, "Demasiados intentos. Espera unos minutos.")
    provider = body.provider.strip().lower()
    if provider not in ("google", "apple"):
        return fail(400, "Esa opción no está disponible.")
    email = f"{provider}@viajelisto.cl"
    name = "Google" if provider == "google" else "Apple"
    with _LOCK, connect() as connection:
        row = connection.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if row is None:
            cursor = connection.execute(
                "INSERT INTO users (name, email, password_hash, verified) VALUES (?, ?, ?, 1)",
                (name, email, hash_password(secrets.token_urlsafe(18))),
            )
            row = connection.execute("SELECT * FROM users WHERE id = ?", (cursor.lastrowid,)).fetchone()
        elif not row["verified"]:
            connection.execute("UPDATE users SET verified = 1 WHERE id = ?", (row["id"],))
            row = connection.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
        session = issue_token(connection, row["id"], "session", 24 * 30)
    return {"ok": True, "token": session, **public_user(row)}


def verify_google_token(id_token: str) -> dict | None:
    if not id_token or len(id_token) > 4000:
        return None
    url = "https://oauth2.googleapis.com/tokeninfo?id_token=" + urllib.parse.quote(id_token)
    try:
        with urllib.request.urlopen(url, timeout=15) as response:
            payload = json.loads(response.read().decode())
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ValueError):
        return None
    if payload.get("aud") != GOOGLE_CLIENT_ID:
        return None
    if str(payload.get("email_verified", "")).lower() not in ("true", "1"):
        return None
    email = str(payload.get("email") or "").strip().lower()
    if not looks_like_email(email):
        return None
    return payload


@app.post("/auth/google")
def google_login(body: GoogleIn, request: Request):
    if limited(request, "social"):
        return fail(429, "Demasiados intentos. Espera unos minutos.")
    info = verify_google_token(body.id_token.strip())
    if info is None:
        return fail(400, "Google no confirmó esa cuenta.")
    email = str(info["email"]).strip().lower()
    name = str(info.get("name") or email.split("@", 1)[0]).strip() or email
    with _LOCK, connect() as connection:
        row = connection.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if row is None:
            cursor = connection.execute(
                "INSERT INTO users (name, email, password_hash, verified) VALUES (?, ?, ?, 1)",
                (name, email, hash_password(secrets.token_urlsafe(18))),
            )
            row = connection.execute("SELECT * FROM users WHERE id = ?", (cursor.lastrowid,)).fetchone()
        elif not row["verified"]:
            connection.execute("UPDATE users SET verified = 1 WHERE id = ?", (row["id"],))
            row = connection.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
        session = issue_token(connection, row["id"], "session", 24 * 30)
    return {"ok": True, "token": session, **public_user(row)}


@app.post("/auth/confirmar")
def confirmar(body: TokenIn, request: Request):
    if limited(request, "confirmar"):
        return fail(429, "Demasiados intentos. Espera unos minutos.")
    with _LOCK, connect() as connection:
        row = take_token(connection, body.token.strip(), "verify")
        if row is None:
            return fail(400, "Ese código ya no sirve. Crea la cuenta de nuevo.")
        connection.execute("UPDATE users SET verified = 1 WHERE id = ?", (row["id"],))
        connection.execute("DELETE FROM tokens WHERE token = ?", (body.token.strip(),))
    return {"ok": True}


@app.post("/auth/reenviar-confirmacion")
def reenviar_confirmacion(body: CorreoIn, request: Request):
    if limited(request, "reenviar_confirmacion"):
        return fail(429, "Demasiados intentos. Espera unos minutos.")
    email = body.direccion()
    if not looks_like_email(email):
        return fail(400, "Escribe un correo válido.")
    if not correo_disponible():
        return fail(503, "El servidor no tiene un proveedor de correo conectado para enviar el código.")

    code = None
    user_id = None
    with _LOCK, connect() as connection:
        row = connection.execute(
            "SELECT id, verified FROM users WHERE email = ?",
            (email,),
        ).fetchone()
        if row is not None and not row["verified"]:
            user_id = row["id"]
            code = issue_code(connection, user_id, "verify", 15)
    if code is not None and not enviar_codigo(email, code, minutos=15):
        with _LOCK, connect() as connection:
            connection.execute("DELETE FROM tokens WHERE user_id = ? AND kind = ?", (user_id, "verify"))
        return fail(503, "No se pudo enviar el correo. Inténtalo más tarde.")
    return {"ok": True, "mensaje": "Si la cuenta requiere confirmación, enviaremos un nuevo código."}


@app.post("/auth/entrar")
def entrar(body: EntrarIn, request: Request):
    if blocked(request, "entrar"):
        return fail(429, "Demasiados intentos. Espera unos minutos.")
    email = body.email.strip().lower()
    if not looks_like_email(email):
        return fail(400, "Escribe un correo válido.")
    with _LOCK, connect() as connection:
        row = connection.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if row is None or not check_password(body.password, row["password_hash"]):
            note_attempt(request, "entrar")
            return fail(400, "Correo o contraseña incorrectos.")
        if not row["verified"]:
            return fail(400, "Confirma tu correo antes de entrar.")
        token = issue_token(connection, row["id"], "session", 24 * 30)
    return {"token": token, **public_user(row)}


@app.get("/auth/yo")
def yo(authorization: str | None = Header(default=None)):
    row = user_from_header(authorization)
    if row is None:
        return fail(401, "La sesión expiró.")
    return public_user(row)


@app.patch("/auth/perfil")
def perfil(body: PerfilIn, authorization: str | None = Header(default=None)):
    row = user_from_header(authorization)
    if row is None:
        return fail(401, "La sesión expiró.")
    fields = body.model_fields_set
    name = row["name"]
    phone = row["phone"]
    if "name" in fields:
        name = (body.name or "").strip()
        if not name:
            return fail(400, "Escribe tu nombre.")
    if "phone" in fields:
        phone = (body.phone or "").strip()
        digits = "".join(char for char in phone if char.isdigit())
        if phone and len(digits) < 8:
            return fail(400, "Escribe un teléfono válido.")
        phone = phone or None
    with _LOCK, connect() as connection:
        connection.execute(
            "UPDATE users SET name = ?, phone = ? WHERE id = ?",
            (name, phone, row["id"]),
        )
        updated = connection.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
    return public_user(updated)


@app.put("/auth/foto")
def foto(body: FotoIn, authorization: str | None = Header(default=None)):
    row = user_from_header(authorization)
    if row is None:
        return fail(401, "La sesión expiró.")
    photo = body.photo
    if photo is not None and len(photo) > 1_600_000:
        return fail(400, "Esa foto es muy pesada. Elige una más pequeña.")
    if photo == "":
        photo = None
    with _LOCK, connect() as connection:
        connection.execute("UPDATE users SET photo = ? WHERE id = ?", (photo, row["id"]))
    return {"ok": True}


@app.post("/auth/cambiar")
def cambiar(body: CambiarIn, authorization: str | None = Header(default=None)):
    row = user_from_header(authorization)
    if row is None:
        return fail(401, "La sesión expiró.")
    if len(body.nueva) < 6:
        return fail(400, "La contraseña necesita al menos 6 caracteres.")
    if not check_password(body.actual, row["password_hash"]):
        return fail(400, "La contraseña actual no es correcta.")
    with _LOCK, connect() as connection:
        connection.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (hash_password(body.nueva), row["id"]),
        )
    return {"ok": True}


@app.post("/auth/recuperar")
def recuperar(body: CorreoIn, request: Request):
    if limited(request, "recuperar"):
        return fail(429, "Demasiados intentos. Espera unos minutos.")
    email = body.direccion()
    if not looks_like_email(email):
        return fail(400, "Escribe un correo válido.")
    if not correo_disponible():
        return fail(503, "El servidor no tiene un correo conectado, así que no puede enviar el código.")
    token = None
    with _LOCK, connect() as connection:
        row = connection.execute("SELECT id, verified FROM users WHERE email = ?", (email,)).fetchone()
        if row is not None and row["verified"]:
            token = issue_token(connection, row["id"], "reset", 1)
    if token is not None and not enviar_codigo(email, token, minutos=60):
        with _LOCK, connect() as connection:
            connection.execute("DELETE FROM tokens WHERE token = ?", (token,))
        return fail(503, "No se pudo enviar el correo. Inténtalo más tarde.")
    return {"ok": True, "mensaje": _MISMO_AVISO}


@app.post("/auth/restablecer")
def restablecer(body: RestablecerIn):
    if len(body.password) < 6:
        return fail(400, "La contraseña necesita al menos 6 caracteres.")
    with _LOCK, connect() as connection:
        row = take_token(connection, body.token.strip(), "reset")
        if row is None:
            return fail(400, "Ese código ya no sirve. Pide uno nuevo.")
        connection.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (hash_password(body.password), row["id"]),
        )
        connection.execute("DELETE FROM tokens WHERE token = ?", (body.token.strip(),))
    return {"ok": True}


class VerificarIngresoIn(BaseModel):
    correo: str
    codigo: str


def _clave(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value or "tu_clave" in value or "tu_correo" in value:
        return ""
    return value


def mail_listo() -> bool:
    user = os.environ.get("MAIL_USERNAME", "").strip()
    password = os.environ.get("MAIL_PASSWORD", "").strip()
    return bool(user and password and "tu_correo" not in user)


def correo_https() -> bool:
    return bool(_clave("BREVO_API_KEY") or _clave("RESEND_API_KEY"))


def correo_disponible() -> bool:
    return mail_listo() or correo_https()


def _post_json(url: str, payload: dict, headers: dict) -> bool:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "TravelEquality", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return 200 <= response.status < 300
    except Exception as error:
        print(f"correo_https {type(error).__name__}")
        return False


def _enviar_https(destinatario: str, texto: str) -> bool | None:
    asunto = "Tu código de TravelEquality"
    brevo = _clave("BREVO_API_KEY")
    if brevo:
        remitente = os.environ.get("MAIL_FROM", "").strip() or "noreply@viajelisto.cl"
        return _post_json(
            "https://api.brevo.com/v3/smtp/email",
            {
                "sender": {"name": "TravelEquality", "email": remitente},
                "to": [{"email": destinatario}],
                "subject": asunto,
                "textContent": texto,
            },
            {"api-key": brevo},
        )
    resend = _clave("RESEND_API_KEY")
    if resend:
        remitente = os.environ.get("MAIL_FROM", "").strip() or "TravelEquality <onboarding@resend.dev>"
        return _post_json(
            "https://api.resend.com/emails",
            {"from": remitente, "to": [destinatario], "subject": asunto, "text": texto},
            {"Authorization": f"Bearer {resend}"},
        )
    return None


def enviar_codigo(destinatario: str, codigo: str, minutos: int = 15) -> bool:
    texto = f"Tu código de un solo uso es {codigo}. Vence en {minutos} minutos."
    https = _enviar_https(destinatario, texto)
    if https is not None:
        return https
    if not mail_listo():
        print("correo_sin_clave")
        return False
    message = EmailMessage()
    message["Subject"] = "Tu código de TravelEquality"
    message["From"] = os.environ["MAIL_USERNAME"].strip()
    message["To"] = destinatario
    message.set_content(texto)
    user = os.environ["MAIL_USERNAME"].strip()
    password = os.environ["MAIL_PASSWORD"].strip().replace(" ", "")
    host = os.environ.get("MAIL_SERVER", "smtp.gmail.com")
    try:
        with smtplib.SMTP(host, 587, timeout=20) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(user, password)
            server.send_message(message)
        return True
    except (OSError, smtplib.SMTPException) as error:
        print(f"correo_587 {type(error).__name__}: {error}")
    try:
        with smtplib.SMTP_SSL(host, 465, timeout=20) as server:
            server.login(user, password)
            server.send_message(message)
        return True
    except (OSError, smtplib.SMTPException) as error:
        print(f"correo_465 {type(error).__name__}: {error}")
        return False


@app.post("/api/solicitar-codigo")
def solicitar_codigo(body: CorreoIn, request: Request):
    if limited(request, "codigo"):
        return fail(429, "Demasiados intentos. Espera unos minutos.")
    email = body.direccion()
    if not looks_like_email(email):
        return fail(400, "Escribe un correo válido.")
    if not correo_disponible():
        return fail(503, "El servidor no tiene un correo conectado, así que no puede enviar el código.")
    code = None
    user_id = None
    with _LOCK, connect() as connection:
        row = connection.execute("SELECT id, verified FROM users WHERE email = ?", (email,)).fetchone()
        if row is not None and row["verified"]:
            user_id = row["id"]
            code = issue_code(connection, user_id, "login", 15)
    if code is not None and not enviar_codigo(email, code):
        with _LOCK, connect() as connection:
            connection.execute("DELETE FROM tokens WHERE user_id = ? AND kind = ?", (user_id, "login"))
        return fail(503, "No se pudo enviar el correo. Inténtalo más tarde.")
    return {"ok": True, "mensaje": _MISMO_AVISO}


@app.post("/api/verificar-ingreso")
def verificar_ingreso(body: VerificarIngresoIn, request: Request):
    if blocked(request, "verificar_ingreso"):
        return fail(429, "Demasiados intentos. Espera unos minutos.")
    email = body.correo.strip().lower()
    code = body.codigo.strip()
    if (
        not looks_like_email(email)
        or len(code) != 6
        or any(digit not in "0123456789" for digit in code)
    ):
        note_attempt(request, "verificar_ingreso")
        return fail(400, "Código inválido.")
    with _LOCK, connect() as connection:
        row = connection.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if row is None or not row["verified"]:
            note_attempt(request, "verificar_ingreso")
            return fail(400, "Código inválido.")
        saved = connection.execute(
            "SELECT expires_at FROM tokens WHERE user_id = ? AND kind = ? AND token = ?",
            (row["id"], "login", code),
        ).fetchone()
        if saved is None or _cuando(saved["expires_at"]) < now():
            note_attempt(request, "verificar_ingreso")
            return fail(400, "Código inválido.")
        connection.execute("DELETE FROM tokens WHERE user_id = ? AND kind = ?", (row["id"], "login"))
        token = issue_token(connection, row["id"], "session", 24 * 30)
        user = public_user(row)
    _ATTEMPTS.pop(client_key(request, "verificar_ingreso"), None)
    return {"success": True, "token": token, **user}


# ==========================================
# 9. RUTAS DE SINCRONIZACIÓN DE DATOS (LISTAS Y VIAJES)
# ==========================================
@app.get("/datos")
def leer_datos(authorization: str | None = Header(default=None)):
    row = user_from_header(authorization)
    if row is None:
        return fail(401, "La sesión expiró.")
    with _LOCK, connect() as connection:
        saved = connection.execute(
            "SELECT lists_json, trips_json FROM user_data WHERE user_id = ?",
            (row["id"],),
        ).fetchone()
    if saved is None:
        return {"sincronizado": False, "listas": [], "viajes": []}
    return {
        "sincronizado": True,
        "listas": json.loads(saved["lists_json"]),
        "viajes": json.loads(saved["trips_json"]),
    }


@app.put("/datos")
def guardar_datos(body: DatosIn, authorization: str | None = Header(default=None)):
    row = user_from_header(authorization)
    if row is None:
        return fail(401, "La sesión expiró.")
    lists_json = json.dumps(body.listas)
    trips_json = json.dumps(body.viajes)
    with _LOCK, connect() as connection:
        connection.execute(
            """
            INSERT INTO user_data (user_id, lists_json, trips_json)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
              lists_json = excluded.lists_json,
              trips_json = excluded.trips_json
            """,
            (row["id"], lists_json, trips_json),
        )
    return {"ok": True}


@app.get("/{asset_path:path}")
def pagina(asset_path: str):
    encontrado = archivo_web(asset_path)
    if encontrado is not None:
        return responder_archivo(encontrado)
    indice = WEB_DIR / "index.html"
    if indice.is_file() and "." not in Path(asset_path).name:
        return responder_archivo(indice)
    return fail(404, "No encontrado.")


# ==========================================
# 10. EJECUCIÓN DEL SERVIDOR
# ==========================================
if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", "8088"))
    uvicorn.run("app:app", host="0.0.0.0", port=port, reload=False)