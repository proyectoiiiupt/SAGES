import hashlib
import ipaddress
from flask import request, has_request_context, current_app, session
from flask_login import current_user


def _extract_client_ip() -> str:
    """
    Obtiene la IP del cliente de forma segura.
    Solo confía en X-Forwarded-For cuando la conexión directa proviene de un proxy
    explícitamente configurado en TRUSTED_PROXIES.
    """
    remote_ip = request.remote_addr or '127.0.0.1'
    trusted_proxies = set(current_app.config.get('TRUSTED_PROXIES') or ())

    if remote_ip in trusted_proxies:
        cf_ip = (request.headers.get("CF-Connecting-IP") or "").strip()
        if cf_ip:
            try:
                ipaddress.ip_address(cf_ip)
                if cf_ip not in trusted_proxies:
                    return cf_ip
            except ValueError:
                pass

        forwarded_headers = request.headers.getlist("X-Forwarded-For")
        if forwarded_headers:
            candidates = [
                ip.strip()
                for header in forwarded_headers
                for ip in header.split(',')
                if ip.strip()
            ]
            for candidate in reversed(candidates):
                try:
                    ipaddress.ip_address(candidate)
                except ValueError:
                    continue
                if candidate not in trusted_proxies:
                    return candidate

    return remote_ip


def get_audit_context() -> dict:
    """
    Extrae el contexto de auditoría (IP, User Agent, ID del usuario actual, etc.)
    de forma segura, validando si existe un contexto de Request activo.
    Esto permite que la auditoría funcione incluso en tareas en segundo plano
    (CLI, scripts, celery, etc).
    """
    context = {
        'ip_address': '127.0.0.1',
        'user_agent': 'SYSTEM_WORKER',
        'user_id': None,
        'session_id': None
    }

    if has_request_context():
        context['ip_address'] = _extract_client_ip()

        ua = (request.headers.get('User-Agent') or (request.user_agent.string if request.user_agent else '') or '').strip()
        if ua:
            context['user_agent'] = ua

        # Extraer el usuario logueado si Flask-Login está configurado y el usuario autenticado
        if current_user and current_user.is_authenticated:
            context['user_id'] = current_user.id

        # Correlación forense segura: hash SHA-256 truncado del token de sesión (nunca en texto plano)
        raw_token = session.get('session_token') or request.cookies.get('sages_session_token')
        if raw_token and str(raw_token).strip():
            context['session_id'] = hashlib.sha256(str(raw_token).strip().encode('utf-8')).hexdigest()[:32]

    return context