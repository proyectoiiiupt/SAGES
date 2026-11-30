import re
from app.extensions import bcrypt
from app.models.user_model import User
from app.models.person_model import Person
from typing import Optional, Tuple

CEDULA_REGEX = re.compile(r'^\d{7,8}$')


def is_valid_cedula(identifier: Optional[str]) -> bool:
    """Valida que el identificador sea una cédula numérica de 7 u 8 dígitos."""
    return bool(isinstance(identifier, str) and CEDULA_REGEX.fullmatch(identifier.strip()))


def has_status_code(entity, code: str) -> bool:
    """Verifica el status_code de una entidad (User, Staff, etc.) sin depender de IDs."""
    return bool(entity and getattr(entity, 'status', None) and entity.status.status_code == code)


def is_user_active(user: Optional[User]) -> bool:
    """Retorna True únicamente si el usuario existe y su estatus es Activo (STAT-001)."""
    return has_status_code(user, 'STAT-001')


def authenticate_user(identifier: str, password: str) -> Tuple[bool, Optional[User], str]:
    clean_identifier = identifier.strip() if isinstance(identifier, str) else ""
    if not is_valid_cedula(clean_identifier) or not isinstance(password, str) or not password:
        return False, None, "Usuario y/o Contraseña inválidos."

    person = Person.query.filter_by(identification_number=clean_identifier).first()
    
    if person and person.user:
        user = person.user
    else:
        user = User.query.filter_by(user_name=clean_identifier).first()

    if not user:
        return False, None, "Usuario y/o Contraseña inválidos."

    # Verificación directa exclusivamente con Flask-Bcrypt
    try:
        if not bcrypt.check_password_hash(user.password, password):
            return False, None, "Usuario y/o Contraseña inválidos."
    except Exception:
        return False, None, "Usuario y/o Contraseña inválidos."

    if not is_user_active(user):
        import logging
        logging.warning(f"Login denegado: user_id={user.id}, estado={getattr(user.status, 'status_name', 'SIN ESTADO')}")
        return False, None, "Usuario y/o Contraseña inválidos."

    return True, user, "Autenticación exitosa."


def mask_email(email: str) -> str:
    """Enmascara un correo electrónico para mostrarlo de forma segura en la UI."""
    if not email or "@" not in email:
        return ""
    username, domain = email.split("@", 1)
    if len(username) > 2:
        masked_username = username[0] + "*" * (len(username) - 2) + username[-1]
    else:
        masked_username = "*" * len(username)
    return f"{masked_username}@{domain}"


def get_reset_remaining_seconds(email: str) -> int:
    """Devuelve los segundos restantes del OTP (real o simulado en sesión decoy)."""
    import time
    from flask import session
    from app.auth.token_store import get_remaining_seconds

    if session.get('pw_reset_decoy'):
        expires_at = session.get('pw_reset_decoy_expires_at', 0)
        return max(0, int(expires_at - time.time()))
    return get_remaining_seconds(email) if email else 0


def build_rate_limit_response():
    """Construye la respuesta HTTP 429 preservando el flujo actual del usuario."""
    from flask import flash, jsonify, redirect, render_template, request, session, url_for
    from markupsafe import escape

    if request.is_json or (
        request.accept_mimetypes.accept_json and not request.accept_mimetypes.accept_html
    ):
        return jsonify({"error": "Demasiados intentos. Intente más tarde."}), 429

    session.pop('_flashes', None)
    flash("Demasiados intentos. Por favor espere antes de continuar.", 'danger')
    endpoint = request.endpoint

    if endpoint == 'auth.password':
        step = 2 if (request.form.get('email') or session.get('pw_reset_id_card')) else 1
        return render_template('auth/password.html', step=step), 429

    if endpoint in ('verify_code', 'auth.verify_code', 'auth.resend_code'):
        raw_email = (session.get('pw_reset_pending_email') or '').strip()
        if not raw_email:
            return render_template('auth/password.html', step=1), 429
        remaining = get_reset_remaining_seconds(raw_email)
        safe_masked_email = str(escape(mask_email(raw_email)))
        return render_template('auth/verify_code.html', email=safe_masked_email, remaining=remaining), 429

    if endpoint in ('new_password', 'auth.new_password'):
        return render_template('auth/new_password.html'), 429

    if endpoint == 'auth.activate_account':
        token = (request.view_args or {}).get('token')
        if request.method == 'POST' and token:
            return redirect(url_for('auth.activate_account', token=token))
        return render_template('auth/login.html'), 429

    if endpoint == 'auth.resend_activation_from_token':
        token = (request.view_args or {}).get('token')
        if token:
            return redirect(url_for('auth.activate_account', token=token))

    if endpoint != 'auth.login' and request.referrer:
        return redirect(request.referrer)

    return render_template('auth/login.html'), 429