import os
from datetime import timedelta
from typing import Optional
from urllib.parse import quote
from dotenv import load_dotenv

# Cargar variables de entorno desde el archivo .env
load_dotenv()


def _env_bool(name: str, default: Optional[bool]) -> Optional[bool]:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ('1', 'true', 'yes', 'on', 'si', 'sí')


def _env_int(name: str, default: int, minimum: Optional[int] = None) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw.strip())
        if minimum is not None and val < minimum:
            return default
        return val
    except (ValueError, TypeError):
        return default


def _resolve_cookie_secure() -> bool:
    """Resuelve Secure para cookies: usa COOKIE_SECURE si está definido, o FLASK_ENV=production."""
    explicit = _env_bool('COOKIE_SECURE', None)
    if explicit is not None:
        return explicit
    return os.environ.get('FLASK_ENV', '').strip().lower() == 'production'


class Config:
    """Configuración base de la aplicación."""
    # Seguridad
    SECRET_KEY = os.environ.get('SECRET_KEY')
    if not SECRET_KEY:
        raise RuntimeError("SECRET_KEY no está configurada. Defínela en tu archivo .env antes de arrancar.")
    
    # CSRF Protection para Flask-WTF
    WTF_CSRF_ENABLED = True

    # Cookies de sesión y recordarme más seguras
    REMEMBER_COOKIE_HTTPONLY  = True
    REMEMBER_COOKIE_SAMESITE  = 'Lax'
    SESSION_COOKIE_HTTPONLY   = True
    SESSION_COOKIE_SAMESITE   = 'Lax'
    
    # Cookies Secure: explícito vía COOKIE_SECURE (true en HTTPS), con respaldo a FLASK_ENV=production
    SESSION_COOKIE_SECURE = _resolve_cookie_secure()
    REMEMBER_COOKIE_SECURE = SESSION_COOKIE_SECURE
    
    # Base de Datos
    DB_USER = os.environ.get('DB_USER', 'postgres')
    DB_PASSWORD = os.environ.get('DB_PASSWORD', '')
    DB_HOST = os.environ.get('DB_HOST', 'localhost')
    DB_PORT = os.environ.get('DB_PORT', '5432')
    DB_NAME = os.environ.get('DB_NAME', 'postgres')
    
    APP_BASE_URL = os.environ.get('APP_BASE_URL', 'http://127.0.0.1:5000').rstrip('/')
    
    # Cadena de conexión a PostgreSQL (codificación RFC 3986 segura para caracteres especiales)
    SQLALCHEMY_DATABASE_URI = (
        f"postgresql+pg8000://{quote(DB_USER, safe='')}:{quote(DB_PASSWORD, safe='')}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
    )
    
    # Desactivar el trackeo de modificaciones para ahorrar memoria
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    # 1. Tiempo de expiración de la sesión estándar (de sesión activa)
    PERMANENT_SESSION_LIFETIME = timedelta(minutes=30)
    
    # 2. Tiempo de expiración de la cookie "Recordarme" (remember=True)
    REMEMBER_COOKIE_DURATION = timedelta(hours=1)

    # Configuración de subida de archivos (Comprobantes)
    UPLOAD_FOLDER      = os.environ.get('UPLOAD_FOLDER', os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'uploads'))
    MAX_CONTENT_LENGTH = _env_int('MAX_CONTENT_LENGTH', 16 * 1024 * 1024, minimum=1)  # 16 MB

    # Configuración SMTP (retrocompatible con Gmail 587 STARTTLS)
    SMTP_HOST          = (os.environ.get('SMTP_HOST') or 'smtp.gmail.com').strip()
    SMTP_PORT          = _env_int('SMTP_PORT', 587, minimum=1)
    SMTP_USE_TLS       = _env_bool('SMTP_USE_TLS', True)
    SMTP_USE_SSL       = _env_bool('SMTP_USE_SSL', False)
    SMTP_TIMEOUT       = _env_int('SMTP_TIMEOUT', 15, minimum=1)
    SMTP_USER          = (os.environ.get('SMTP_USER') or os.environ.get('EMAIL_USER') or '').strip()
    SMTP_PASS          = (os.environ.get('SMTP_PASS') or '').strip()
    SMTP_FROM          = (os.environ.get('SMTP_FROM') or SMTP_USER).strip()
    SMTP_MAX_RETRIES   = _env_int('SMTP_MAX_RETRIES', 3, minimum=1)
    SMTP_SUPPRESS_SEND = _env_bool('SMTP_SUPPRESS_SEND', None)

    # Proxies de confianza para extracción segura de IP detrás de túnel cloudflared / Nginx local
    TRUSTED_PROXIES = tuple(
        ip.strip()
        for ip in os.environ.get('TRUSTED_PROXIES', '127.0.0.1,::1').split(',')
        if ip.strip()
    )