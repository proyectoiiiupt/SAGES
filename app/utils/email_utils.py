import atexit
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import os
import smtplib
import logging
import time
from email.message import EmailMessage
from flask import current_app, has_app_context, url_for
from typing import Optional

from app.binnacle.types import AuditAction, AuditModule, AuditStatus

logger = logging.getLogger(__name__)

# Pool acotado para evitar saturar conexiones SMTP y esperar entregas en curso al cerrar limpiamente
_email_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix='sages-mail')
atexit.register(_email_executor.shutdown, wait=True)


def _parse_bool(val, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    raw = str(val).strip().lower()
    if not raw:
        return default
    return raw in ('1', 'true', 'yes', 'on', 'si', 'sí')


def _parse_int(val, default: int, minimum: Optional[int] = None) -> int:
    if val is None or (isinstance(val, str) and not val.strip()):
        return default
    try:
        parsed = int(val)
        if minimum is not None and parsed < minimum:
            return default
        return parsed
    except (ValueError, TypeError):
        return default


def _get_smtp_config(flask_app=None) -> dict:
    """Lee parámetros SMTP desde app.config con fallback a variables de entorno."""
    cfg = {}
    if flask_app is not None:
        cfg = flask_app.config
    elif has_app_context():
        cfg = current_app.config

    smtp_user = (cfg.get('SMTP_USER') or os.getenv('SMTP_USER') or os.getenv('EMAIL_USER') or '').strip()
    smtp_pass = (cfg.get('SMTP_PASS') or os.getenv('SMTP_PASS') or '').strip()
    smtp_from = (cfg.get('SMTP_FROM') or os.getenv('SMTP_FROM') or smtp_user).strip()
    smtp_host = (cfg.get('SMTP_HOST') or os.getenv('SMTP_HOST') or 'smtp.gmail.com').strip()
    smtp_port = _parse_int(cfg['SMTP_PORT'] if 'SMTP_PORT' in cfg else os.getenv('SMTP_PORT'), 587, minimum=1)
    use_tls = _parse_bool(cfg['SMTP_USE_TLS'] if 'SMTP_USE_TLS' in cfg else os.getenv('SMTP_USE_TLS'), True)
    use_ssl = _parse_bool(cfg['SMTP_USE_SSL'] if 'SMTP_USE_SSL' in cfg else os.getenv('SMTP_USE_SSL'), False)
    timeout = _parse_int(cfg['SMTP_TIMEOUT'] if 'SMTP_TIMEOUT' in cfg else os.getenv('SMTP_TIMEOUT'), 15, minimum=1)
    max_retries = _parse_int(cfg['SMTP_MAX_RETRIES'] if 'SMTP_MAX_RETRIES' in cfg else os.getenv('SMTP_MAX_RETRIES'), 3, minimum=1)

    explicit_suppress = cfg.get('SMTP_SUPPRESS_SEND')
    if explicit_suppress is None:
        env_suppress = os.getenv('SMTP_SUPPRESS_SEND')
        if env_suppress is not None and env_suppress.strip():
            suppress_send = _parse_bool(env_suppress, False)
        else:
            suppress_send = bool(cfg.get('TESTING', False))
    else:
        suppress_send = _parse_bool(explicit_suppress, False)

    return {
        'host': smtp_host,
        'port': smtp_port,
        'use_tls': use_tls,
        'use_ssl': use_ssl,
        'timeout': timeout,
        'user': smtp_user,
        'password': smtp_pass,
        'from_addr': smtp_from,
        'max_retries': max_retries,
        'suppress_send': suppress_send,
    }


def _is_transient_smtp_error(exc: Exception) -> bool:
    """Distingue fallos temporales de red/SMTP (4xx, desconexión, timeout) de errores permanentes (5xx, auth)."""
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return False

    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        codes = [
            info[0] for info in (exc.recipients or {}).values()
            if isinstance(info, tuple) and len(info) > 0 and isinstance(info[0], int)
        ]
        return not (codes and all(500 <= c < 600 for c in codes))

    if isinstance(exc, smtplib.SMTPResponseException):
        code = getattr(exc, 'smtp_code', None)
        if isinstance(code, int) and 500 <= code < 600:
            return False
        if isinstance(code, int) and 400 <= code < 500:
            return True

    return isinstance(
        exc,
        (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, smtplib.SMTPHeloError, TimeoutError, OSError),
    ) or True


def _log_critical_email_failure(
    app_obj,
    to_email: str,
    subject: str,
    error_msg: str,
    audit_module: Optional[str],
    audit_action: Optional[str],
) -> None:
    """Registra en sages.binnacle el fallo definitivo de un correo crítico sin propagar excepciones."""
    if not audit_action:
        return
    try:
        from app.binnacle.services import BinnacleService

        module_val = audit_module or AuditModule.USERS.value
        desc = f"Fallo definitivo enviando correo crítico '{subject}' a {to_email}: {error_msg}"[:500]
        if app_obj is not None and not has_app_context():
            with app_obj.app_context():
                BinnacleService.log_security_event(
                    action_type=audit_action,
                    description=desc,
                    module=module_val,
                    status=AuditStatus.FALLIDO.value,
                    user_identifier=to_email,
                )
        else:
            BinnacleService.log_security_event(
                action_type=audit_action,
                description=desc,
                module=module_val,
                status=AuditStatus.FALLIDO.value,
                user_identifier=to_email,
            )
    except Exception as audit_err:
        logger.warning(f"No se pudo registrar fallo SMTP en bitácora para {to_email}: {audit_err}")


def send_email(
    to_email: str,
    subject: str,
    html_content: str,
    text_content: str,
    attachments: Optional[list] = None,
    _flask_app=None,
    *,
    max_retries: Optional[int] = None,
    retry_backoff_base: float = 2.0,
    audit_module: Optional[str] = None,
    audit_action: Optional[str] = None,
) -> bool:
    """Utilidad global para el envío de correos con reintentos ante fallos SMTP transitorios.

    Parámetro interno ``_flask_app``: permite abrir contexto de Flask cuando se ejecuta
    dentro del ThreadPoolExecutor en segundo plano.
    """
    app_obj = _flask_app
    if app_obj is None and has_app_context():
        app_obj = current_app._get_current_object()

    smtp_cfg = _get_smtp_config(app_obj)
    app_logger = app_obj.logger if app_obj is not None else logger

    if smtp_cfg['suppress_send']:
        app_logger.info(f"[SMTP SUPPRESSED] Envío omitido en modo pruebas para '{subject}' -> {to_email}")
        return True

    smtp_user = smtp_cfg['user']
    smtp_pass = smtp_cfg['password']
    from_addr = smtp_cfg['from_addr']

    if not from_addr or (smtp_cfg['host'] == 'smtp.gmail.com' and (not smtp_user or not smtp_pass)):
        err_msg = "SMTP no configurado: falta SMTP_USER o SMTP_PASS en el archivo .env"
        logger.error(err_msg)
        _log_critical_email_failure(app_obj, to_email, subject, err_msg, audit_module, audit_action)
        return False

    msg = EmailMessage()
    msg['Subject'] = subject
    msg['From'] = from_addr
    msg['To'] = to_email

    msg.set_content(text_content)

    if html_content:
        msg.add_alternative(html_content, subtype='html')

        # Adjuntar logo siempre que esté disponible
        logo_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'static', 'img', 'logo_corpoelec.png')
        if os.path.exists(logo_path):
            try:
                with open(logo_path, 'rb') as f:
                    msg.get_payload()[1].add_related(f.read(), 'image', 'png', cid='logo_corpoelec')
            except Exception as e:
                logger.warning(f"Error al adjuntar imagen inline: {e}")

    # Procesar archivos adjuntos si existen
    if attachments:
        for att in attachments:
            msg.add_attachment(
                att['content'],
                maintype=att.get('maintype', 'application'),
                subtype=att.get('subtype', 'octet-stream'),
                filename=att['filename'],
            )

    total_attempts = max(1, int(max_retries if max_retries is not None else smtp_cfg['max_retries']))

    def _do_send(target_logger) -> bool:
        last_error = ''
        for attempt in range(1, total_attempts + 1):
            try:
                if smtp_cfg['use_ssl']:
                    with smtplib.SMTP_SSL(smtp_cfg['host'], smtp_cfg['port'], timeout=smtp_cfg['timeout']) as smtp:
                        smtp.ehlo()
                        if smtp_user and smtp_pass:
                            smtp.login(smtp_user, smtp_pass)
                        smtp.send_message(msg)
                else:
                    with smtplib.SMTP(smtp_cfg['host'], smtp_cfg['port'], timeout=smtp_cfg['timeout']) as smtp:
                        smtp.ehlo()
                        if smtp_cfg['use_tls']:
                            smtp.starttls()
                            smtp.ehlo()
                        if smtp_user and smtp_pass:
                            smtp.login(smtp_user, smtp_pass)
                        smtp.send_message(msg)
                target_logger.info(f"[SMTP] Correo '{subject}' enviado exitosamente a {to_email} (intento {attempt}/{total_attempts})")
                return True
            except Exception as exc:
                last_error = str(exc) or exc.__class__.__name__
                transient = _is_transient_smtp_error(exc)
                if transient and attempt < total_attempts:
                    delay = float(retry_backoff_base) * (2 ** (attempt - 1))
                    target_logger.warning(
                        f"[SMTP RETRY] Error transitorio enviando '{subject}' a {to_email} "
                        f"(intento {attempt}/{total_attempts}), reintentando en {delay:.1f}s: {last_error}"
                    )
                    if delay > 0:
                        time.sleep(delay)
                    continue
                target_logger.error(
                    f"[SMTP FALLO DEFINITIVO] Asunto='{subject}' Destinatario='{to_email}' "
                    f"Intentos={attempt}/{total_attempts} Transitorio={transient} Error={last_error}",
                    exc_info=True,
                )
                _log_critical_email_failure(app_obj, to_email, subject, last_error, audit_module, audit_action)
                return False
        return False

    if app_obj is not None and not has_app_context():
        with app_obj.app_context():
            return _do_send(app_obj.logger)
    elif app_obj is not None:
        return _do_send(app_obj.logger)
    return _do_send(logger)


def dispatch_email(
    to_email: str,
    subject: str,
    html_content: str,
    text_content: str,
    attachments: Optional[list] = None,
    *,
    audit_module: Optional[str] = None,
    audit_action: Optional[str] = None,
) -> bool:
    """Despacha un correo de forma asíncrona a través del ThreadPoolExecutor acotado."""
    flask_app = current_app._get_current_object() if has_app_context() else None
    smtp_cfg = _get_smtp_config(flask_app)

    if smtp_cfg['suppress_send']:
        app_logger = flask_app.logger if flask_app is not None else logger
        app_logger.info(f"[SMTP SUPPRESSED] Despacho asíncrono omitido en modo pruebas para '{subject}' -> {to_email}")
        return True

    _email_executor.submit(
        send_email,
        to_email,
        subject,
        html_content,
        text_content,
        attachments,
        flask_app,
        audit_module=audit_module,
        audit_action=audit_action,
    )
    return True


def get_logo_html() -> str:
    logo_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'static', 'img', 'logo_corpoelec.png')
    if os.path.exists(logo_path):
        return '<img src="cid:logo_corpoelec" alt="CORPOELEC" style="max-width: 220px; height: auto; display: block; border: 0;">'
    return '<span style="font-size: 24px; font-weight: 800; color: #1c3d73; letter-spacing: 1px;">(⚡) CORPOELEC</span>'


def send_recovery_email(to_email: str, code: str) -> bool:
    import html
    safe_code = html.escape(str(code))
    
    subject = 'Código de recuperación'
    text_content = f"Hola,\n\nSu código de recuperación es: {safe_code}\n\nEste código expira en 5 minutos.\n\nSi no solicitó esto, ignore este mensaje."
    
    logo_html = get_logo_html()
    html_content = f"""<!DOCTYPE html>
    <html lang="es">
    <head>
        <meta charset="UTF-8">
        <title>{subject}</title>
    </head>
    <body style="margin: 0; padding: 0; font-family: Arial, sans-serif; background-color: #f9fafb; color: #1f2937;">
        <table align="center" border="0" cellpadding="0" cellspacing="0" width="100%" style="max-width: 600px; margin: 20px auto; background-color: #ffffff; border-radius: 16px; box-shadow: 0 4px 12px rgba(0, 0, 0, 0.05); border: 1px solid #e5e7eb; overflow: hidden;">
            <tr>
                <td style="height: 6px; background: linear-gradient(90deg, #1c3d73 0%, #1fcab0 100%);"></td>
            </tr>
            <tr>
                <td align="center" style="padding: 40px 20px 20px 20px;">
                    {logo_html}
                    <h1 style="font-size: 15px; color: #4b5563; margin: 0 0 25px 0; line-height: 1.5;">Sistema de Gestión de Solicitudes de Formación</h1>
                </td>
            </tr>
            <tr>
                <td align="center" style="padding: 0 40px;">
                    <h2 style="font-size: 22px; font-weight: 700; color: #1f2937; margin: 10px 0 20px 0; text-transform: uppercase; letter-spacing: 0.5px;">CÓDIGO DE VERIFICACIÓN</h2>
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 25px 0; line-height: 1.5;">Su código de seguridad es:</p>
                </td>
            </tr>
            <tr>
                <td align="center" style="padding: 0 40px;">
                    <div style="background-color: #f3f4f6; border-radius: 12px; padding: 20px 30px; display: inline-block; min-width: 200px; text-align: center; border: 1px solid #e5e7eb;">
                        <span style="font-size: 36px; font-weight: 800; color: #1c3d73; letter-spacing: 6px; font-family: monospace;">{safe_code}</span>
                    </div>
                </td>
            </tr>
            <tr>
                <td align="center" style="padding: 30px 40px 40px 40px;">
                    <hr style="border: 0; border-top: 1px solid #e5e7eb; margin-bottom: 25px;">
                    <p style="font-size: 12px; color: #9ca3af; line-height: 1.6; margin: 0; text-align: justify;">
                        Este es un código de seguridad autorizado únicamente para el consumo del receptor, el cual debe permanecer privado y no deberá ser compartido por ningún medio.
                    </p>
                </td>
            </tr>
            <tr>
                <td align="center" style="background-color: #f9fafb; padding: 20px; font-size: 11px; color: #9ca3af; border-top: 1px solid #e5e7eb;">
                    &copy; {datetime.now().year} SAGES. Todos los derechos reservados.
                </td>
            </tr>
        </table>
    </body>
    </html>
    """

    return dispatch_email(
        to_email,
        subject,
        html_content,
        text_content,
        audit_module=AuditModule.AUTH.value,
        audit_action=AuditAction.RECUPERACION_SOLICITADA.value,
    )


def send_preregistration_email(to_email: str, full_name: str, institution_name: str) -> bool:
    import html
    safe_name = html.escape(full_name)
    safe_institution = html.escape(institution_name)
    
    subject = "Confirmación de Registro - Sistema UREE"
    text_content = f"""Estimado/a {safe_name},

Hemos recibido exitosamente su solicitud de registro como Representante Institucional en el Sistema para la Gestión de Solicitudes de Formación Comunitaria de Uso Racional y Eficiente de la Energía (UREE).

Actualmente, su perfil y la documentación se encuentran en fase de Revisión. Este proceso de validación institucional es estrictamente necesario para aprobar su vinculación con {safe_institution}.

Le notificaremos por esta vía una vez que su cuenta sea verificada y activada. A partir de ese momento, podrá iniciar sesión en la plataforma.

Por favor, no responda a este correo automatizado."""

    logo_html = get_logo_html()
    html_content = f"""<!DOCTYPE html>
    <html lang="es">
    <head>
        <meta charset="UTF-8">
        <title>{subject}</title>
    </head>
    <body style="margin: 0; padding: 0; font-family: Arial, sans-serif; background-color: #f9fafb; color: #1f2937;">
        <table align="center" border="0" cellpadding="0" cellspacing="0" width="100%" style="max-width: 600px; margin: 20px auto; background-color: #ffffff; border-radius: 16px; box-shadow: 0 4px 12px rgba(0, 0, 0, 0.05); border: 1px solid #e5e7eb; overflow: hidden;">
            <tr>
                <td style="height: 6px; background: linear-gradient(90deg, #1c3d73 0%, #1fcab0 100%);"></td>
            </tr>
            <tr>
                <td align="center" style="padding: 40px 20px 20px 20px;">
                    {logo_html}
                    <h1 style="font-size: 15px; color: #4b5563; margin: 0 0 25px 0; line-height: 1.5;">Sistema de Gestión de Solicitudes de Formación</h1>
                </td>
            </tr>
            <tr>
                <td style="padding: 0 40px;">
                    <h2 style="font-size: 20px; font-weight: 700; color: #1f2937; margin: 10px 0 20px 0;">Estimado/a {safe_name},</h2>
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 15px 0; line-height: 1.6;">
                        Hemos recibido exitosamente su solicitud de registro como Representante Institucional en el Sistema para la Gestión de Solicitudes de Formación Comunitaria de Uso Racional y Eficiente de la Energía (UREE).
                    </p>
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 15px 0; line-height: 1.6;">
                        Actualmente, su perfil y la documentación se encuentran en fase de <strong>Revisión</strong>. Este proceso de validación institucional es estrictamente necesario para aprobar su vinculación con <strong>{safe_institution}</strong>.
                    </p>
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 25px 0; line-height: 1.6;">
                        Le notificaremos por esta vía una vez que su cuenta sea verificada y activada. A partir de ese momento, podrá iniciar sesión en la plataforma.
                    </p>
                </td>
            </tr>
            <tr>
                <td align="center" style="padding: 10px 40px 40px 40px;">
                    <hr style="border: 0; border-top: 1px solid #e5e7eb; margin-bottom: 25px;">
                    <p style="font-size: 12px; color: #9ca3af; line-height: 1.6; margin: 0; text-align: justify;">
                        Por favor, no responda a este correo automatizado.
                    </p>
                </td>
            </tr>
            <tr>
                <td align="center" style="background-color: #f9fafb; padding: 20px; font-size: 11px; color: #9ca3af; border-top: 1px solid #e5e7eb;">
                    &copy; {datetime.now().year} SAGES. Todos los derechos reservados.
                </td>
            </tr>
        </table>
    </body>
    </html>
    """
    return dispatch_email(
        to_email,
        subject,
        html_content,
        text_content,
    )


def send_invitation_email(to_email: str, link: str, institution_name: str) -> bool:
    """Envía un correo con el enlace de invitación para colaborador de una institución."""
    import html
    safe_institution = html.escape(institution_name)
    
    subject = "Invitación de Colaborador"
    text_content = (
        f"Hola,\n\n"
        f"Has sido invitado a colaborar en {institution_name}.\n\n"
        f"Para completar tu registro, haz clic en el siguiente enlace:\n{link}\n\n"
        f"Este enlace expira en 48 horas.\n\n"
        f"Si no solicitaste esto, ignora este mensaje."
    )

    logo_html = get_logo_html()
    html_content = f"""<!DOCTYPE html>
    <html lang="es">
    <head>
        <meta charset="UTF-8">
        <title>{subject}</title>
    </head>
    <body style="margin: 0; padding: 0; font-family: Arial, sans-serif; background-color: #f9fafb; color: #1f2937;">
        <table align="center" border="0" cellpadding="0" cellspacing="0" width="100%" style="max-width: 600px; margin: 20px auto; background-color: #ffffff; border-radius: 16px; box-shadow: 0 4px 12px rgba(0, 0, 0, 0.05); border: 1px solid #e5e7eb; overflow: hidden;">
            <tr>
                <td style="height: 6px; background: linear-gradient(90deg, #1c3d73 0%, #1fcab0 100%);"></td>
            </tr>
            <tr>
                <td align="center" style="padding: 40px 20px 20px 20px;">
                    {logo_html}
                    <h1 style="font-size: 15px; color: #4b5563; margin: 0 0 25px 0; line-height: 1.5;">Sistema de Gestión de Solicitudes de Formación</h1>
                </td>
            </tr>
            <tr>
                <td align="center" style="padding: 0 40px;">
                    <h2 style="font-size: 22px; font-weight: 700; color: #1f2937; margin: 10px 0 20px 0; text-transform: uppercase; letter-spacing: 0.5px;">INVITACIÓN DE COLABORADOR</h2>
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 10px 0; line-height: 1.5;">Has sido invitado a colaborar en:</p>
                    <p style="font-size: 18px; font-weight: 600; color: #1c3d73; margin: 0 0 25px 0; line-height: 1.5;">{safe_institution}</p>
                </td>
            </tr>
            <tr>
                <td align="center" style="padding: 0 40px;">
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 25px 0; line-height: 1.5;">Para completar tu registro, haz clic en el siguiente botón:</p>
                    <a href="{link}" style="display: inline-block; background: linear-gradient(90deg, #1c3d73 0%, #1fcab0 100%); color: white; padding: 15px 40px; text-decoration: none; border-radius: 8px; font-weight: 600; font-size: 16px; margin: 10px 0;">Completar Registro</a>
                </td>
            </tr>
            <tr>
                <td align="center" style="padding: 30px 40px 40px 40px;">
                    <hr style="border: 0; border-top: 1px solid #e5e7eb; margin-bottom: 25px;">
                    <p style="font-size: 12px; color: #9ca3af; line-height: 1.6; margin: 0; text-align: justify;">
                        Este enlace de invitación es válido únicamente por 48 horas. Si no utilizas el enlace dentro de este período, deberás solicitar una nueva invitación.
                    </p>
                </td>
            </tr>
            <tr>
                <td align="center" style="background-color: #f9fafb; padding: 20px; font-size: 11px; color: #9ca3af; border-top: 1px solid #e5e7eb;">
                    &copy; {datetime.now().year} SAGES. Todos los derechos reservados.
                </td>
            </tr>
        </table>
    </body>
    </html>
    """
    return dispatch_email(
        to_email,
        subject,
        html_content,
        text_content,
    )

def send_applicant_activation_email(to_email: str, token: str, full_name: str = "", institution_name: str = "") -> bool:
    """Envía el enlace de activación al solicitante tras aprobar su registro (US-10)."""
    import html
    activation_url = url_for('auth.activate_account', token=token, _external=True)
    subject = "Solicitud Aprobada — Active su Cuenta en SAGES"
    
    clean_to_email = to_email.strip().lower() if to_email else ""
    safe_name = html.escape(full_name).strip() if full_name else ""
    safe_institution = html.escape(institution_name).strip() if institution_name else ""

    # Saludo y destinatario personalizado
    if safe_name:
        greeting_text = f"Estimado/a {safe_name},"
        greeting_html = f"Estimado/a <strong>{safe_name}</strong>,"
    else:
        greeting_text = "Estimado/a representante,"
        greeting_html = "Estimado/a representante,"

    inst_text = f" con la institución educativa {safe_institution}" if safe_institution else " con la institución educativa"
    inst_html = f" con la institución educativa <strong>{safe_institution}</strong>" if safe_institution else " con la institución educativa"
    
    text_content = (
        f"{greeting_text}\n\n"
        f"Le informamos que su comprobante de vinculación{inst_text} ha sido revisado y validado satisfactoriamente por la Coordinación de UREE.\n\n"
        f"Para habilitar su acceso y comenzar la carga de solicitudes, defina su contraseña de acceso seguro haciendo clic en el siguiente enlace:\n{activation_url}\n\n"
        f"Este enlace tiene una caducidad estricta de 48 horas.\n"
    )

    logo_html = get_logo_html()
    html_content = f"""<!DOCTYPE html>
    <html lang="es">
    <head><meta charset="UTF-8"><title>{subject}</title></head>
    <body style="margin: 0; padding: 0; font-family: Arial, sans-serif; background-color: #f9fafb; color: #1f2937;">
        <table align="center" border="0" cellpadding="0" cellspacing="0" width="100%" style="max-width: 600px; margin: 20px auto; background-color: #ffffff; border-radius: 16px; box-shadow: 0 4px 12px rgba(0, 0, 0, 0.05); border: 1px solid #e5e7eb; overflow: hidden;">
            <tr><td style="height: 6px; background: linear-gradient(90deg, #1c3d73 0%, #1fcab0 100%);"></td></tr>
            <tr>
                <td align="center" style="padding: 40px 20px 20px 20px;">
                    {logo_html}
                    <h1 style="font-size: 15px; color: #4b5563; margin: 0 0 25px 0; line-height: 1.5;">Sistema de Gestión de Solicitudes de Formación</h1>
                </td>
            </tr>
            <tr>
                <td align="center" style="padding: 0 40px;">
                    <h2 style="font-size: 22px; font-weight: 700; color: #1f2937; margin: 10px 0 20px 0; text-transform: uppercase; letter-spacing: 0.5px;">VALIDACIÓN DE CUENTA EXITOSA</h2>
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 15px 0; line-height: 1.6; text-align: left;">
                        {greeting_html} le informamos que su comprobante de vinculación{inst_html} ha sido revisado y <strong>validado satisfactoriamente</strong> por la Coordinación de UREE.
                    </p>
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 25px 0; line-height: 1.6; text-align: left;">
                        Para habilitar su acceso y comenzar la carga de solicitudes, defina su contraseña de acceso seguro haciendo clic en el siguiente botón:
                    </p>
                    <a href="{activation_url}" style="display: inline-block; background: linear-gradient(90deg, #1c3d73 0%, #1fcab0 100%); color: white; padding: 15px 40px; text-decoration: none; border-radius: 8px; font-weight: 600; font-size: 16px; margin: 10px 0;">Activar Cuenta y Definir Contraseña</a>
                </td>
            </tr>
            <tr>
                <td align="center" style="padding: 30px 40px 40px 40px;">
                    <hr style="border: 0; border-top: 1px solid #e5e7eb; margin-bottom: 25px;">
                    <p style="font-size: 12px; color: #9ca3af; line-height: 1.6; margin: 0; text-align: justify;">
                        * Este enlace tiene una caducidad estricta de 48 horas por políticas de seguridad. Si no ha solicitado este registro, ignore este mensaje.
                    </p>
                </td>
            </tr>
            <tr>
                <td align="center" style="background-color: #f9fafb; padding: 20px; font-size: 11px; color: #9ca3af; border-top: 1px solid #e5e7eb;">
                    &copy; {datetime.now().year} SAGES. Todos los derechos reservados.
                </td>
            </tr>
        </table>
    </body>
    </html>
    """
    # Despacho asíncrono acotado para no bloquear el request de aprobación
    return dispatch_email(
        clean_to_email,
        subject,
        html_content,
        text_content,
        audit_module=AuditModule.USERS.value,
        audit_action=AuditAction.ACTIVACION_CUENTA.value,
    )


def send_applicant_rejection_email(to_email: str, full_name: str = "", institution_name: str = "", reason: str = "") -> bool:
    """Envía notificación institucional por correo al solicitante cuando su registro ha sido rechazado."""
    import html
    subject = "Estado de su Solicitud de Registro — SAGES CORPOELEC"
    
    clean_to_email = to_email.strip().lower() if to_email else ""
    safe_name = html.escape(full_name).strip() if full_name else ""
    safe_institution = html.escape(institution_name).strip() if institution_name else ""
    safe_reason = html.escape(reason).strip() if reason else ""

    # Saludo y destinatario personalizado
    if safe_name:
        greeting_text = f"Estimado/a {safe_name},"
        greeting_html = f"Estimado/a <strong>{safe_name}</strong>,"
    else:
        greeting_text = "Estimado/a solicitante,"
        greeting_html = "Estimado/a solicitante,"

    inst_text = f" para la institución educativa {safe_institution}" if safe_institution else " para la institución educativa"
    inst_html = f" para la institución educativa <strong>{safe_institution}</strong>" if safe_institution else " para la institución educativa"

    reason_text_block = f"\n\nMotivo del rechazo:\n{reason}\n" if reason else ""
    reason_html_block = f"""
                    <div style="background-color: #fef2f2; border-left: 4px solid #ef4444; border-radius: 6px; padding: 16px 20px; margin: 20px 0; text-align: left;">
                        <span style="font-size: 13px; font-weight: 700; color: #991b1b; text-transform: uppercase; letter-spacing: 0.5px; display: block; margin-bottom: 6px;">Motivo del Rechazo:</span>
                        <p style="font-size: 14px; color: #b91c1c; margin: 0; line-height: 1.5; white-space: pre-wrap;">{safe_reason}</p>
                    </div>
    """ if safe_reason else ""

    text_content = (
        f"{greeting_text}\n\n"
        f"Le informamos que, tras la revisión correspondiente por parte de la Coordinación de UREE / CORPOELEC, "
        f"su solicitud de registro y vinculación{inst_text} no ha sido aprobada."
        f"{reason_text_block}\n"
        f"Si considera que se trata de un error o requiere mayor información sobre los recaudos solicitados, "
        f"puede comunicarse con la coordinación o realizar un nuevo proceso de registro a través de la plataforma subsanando las observaciones indicadas.\n\n"
        f"Atentamente,\n"
        f"Coordinación de Uso Racional y Eficiente de la Energía (UREE)\n"
        f"CORPOELEC — SAGES\n"
    )

    logo_html = get_logo_html()
    html_content = f"""<!DOCTYPE html>
    <html lang="es">
    <head><meta charset="UTF-8"><title>{subject}</title></head>
    <body style="margin: 0; padding: 0; font-family: Arial, sans-serif; background-color: #f9fafb; color: #1f2937;">
        <table align="center" border="0" cellpadding="0" cellspacing="0" width="100%" style="max-width: 600px; margin: 20px auto; background-color: #ffffff; border-radius: 16px; box-shadow: 0 4px 12px rgba(0, 0, 0, 0.05); border: 1px solid #e5e7eb; overflow: hidden;">
            <tr><td style="height: 6px; background: linear-gradient(90deg, #dc2626 0%, #f97316 100%);"></td></tr>
            <tr>
                <td align="center" style="padding: 40px 20px 20px 20px;">
                    {logo_html}
                    <h1 style="font-size: 15px; color: #4b5563; margin: 0 0 25px 0; line-height: 1.5;">Sistema de Gestión de Solicitudes de Formación</h1>
                </td>
            </tr>
            <tr>
                <td align="center" style="padding: 0 40px;">
                    <h2 style="font-size: 22px; font-weight: 700; color: #dc2626; margin: 10px 0 20px 0; text-transform: uppercase; letter-spacing: 0.5px;">SOLICITUD DE REGISTRO NO APROBADA</h2>
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 15px 0; line-height: 1.6; text-align: left;">
                        {greeting_html} le informamos que, tras la revisión correspondiente por parte de la Coordinación de UREE / CORPOELEC, su solicitud de registro y vinculación{inst_html} <strong>no ha sido aprobada</strong>.
                    </p>
                    {reason_html_block}
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 25px 0; line-height: 1.6; text-align: left;">
                        Si considera que se trata de un error o requiere mayor información sobre los recaudos solicitados, puede comunicarse con la coordinación o iniciar un nuevo proceso de registro a través de la plataforma subsanando las observaciones indicadas.
                    </p>
                </td>
            </tr>
            <tr>
                <td align="center" style="padding: 30px 40px 40px 40px;">
                    <hr style="border: 0; border-top: 1px solid #e5e7eb; margin-bottom: 25px;">
                    <p style="font-size: 12px; color: #9ca3af; line-height: 1.6; margin: 0; text-align: justify;">
                        Por favor, no responda a este correo automatizado. Para consultas institucionales diríjase a los canales oficiales de CORPOELEC UREE.
                    </p>
                </td>
            </tr>
            <tr>
                <td align="center" style="background-color: #f9fafb; padding: 20px; font-size: 11px; color: #9ca3af; border-top: 1px solid #e5e7eb;">
                    &copy; {datetime.now().year} SAGES. Todos los derechos reservados.
                </td>
            </tr>
        </table>
    </body>
    </html>
    """
    # Despacho asíncrono acotado para no bloquear el request de rechazo
    return dispatch_email(
        clean_to_email,
        subject,
        html_content,
        text_content,
        audit_module=AuditModule.USERS.value,
        audit_action=AuditAction.RECHAZO_SOLICITUD_REGISTRO.value,
    )


def send_administrative_activation_email(to_email: str, token: str, role_display: str, place_name: str, full_name: str) -> bool:
    """Envía el enlace de activación a personal administrativo tras su registro (US-13)."""
    import html
    safe_role = html.escape(role_display)
    safe_name = html.escape(full_name)
    safe_place = html.escape(place_name)
    
    activation_url = url_for('auth.activate_account', token=token, _external=True)
    subject = "Credenciales de Acceso Administrativo — SAGES CORPOELEC"
    
    text_content = (
        f"Alta Corporativa Exitosa\n\n"
        f"Estimado {safe_name}, usted ha sido registrado en el Sistema de Gestión de Solicitudes de Formación de La Corporación Eléctrica Nacional (CORPOELEC) con un perfil administrativo.\n\n"
        f"Para activar su cuenta, haga clic en el siguiente enlace:\n{activation_url}\n\n"
        f"Este enlace tiene una caducidad estricta de 48 horas.\n"
    )

    logo_html = get_logo_html()
    html_content = f"""<!DOCTYPE html>
    <html lang="es">
    <head><meta charset="UTF-8"><title>{subject}</title></head>
    <body style="margin: 0; padding: 0; font-family: Arial, sans-serif; background-color: #f9fafb; color: #1f2937;">
        <table align="center" border="0" cellpadding="0" cellspacing="0" width="100%" style="max-width: 600px; margin: 20px auto; background-color: #ffffff; border-radius: 16px; box-shadow: 0 4px 12px rgba(0, 0, 0, 0.05); border: 1px solid #e5e7eb; overflow: hidden;">
            <tr><td style="height: 6px; background: linear-gradient(90deg, #1c3d73 0%, #1fcab0 100%);"></td></tr>
            <tr>
                <td align="center" style="padding: 40px 20px 20px 20px;">
                    {logo_html}
                    <h1 style="font-size: 15px; color: #4b5563; margin: 0 0 25px 0; line-height: 1.5;">Sistema de Gestión de Solicitudes de Formación</h1>
                </td>
            </tr>
            <tr>
                <td align="center" style="padding: 0 40px;">
                    <h2 style="font-size: 22px; font-weight: 700; color: #1f2937; margin: 10px 0 20px 0; text-transform: uppercase; letter-spacing: 0.5px;">REGISTRO CORPORATIVO CORPOELEC</h2>
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 15px 0; line-height: 1.6; text-align: left;">
                        Estimado <strong>{safe_name}</strong>, usted ha sido registrado en el Sistema de Gestión de Solicitudes de Formación de La Corporación Eléctrica Nacional (CORPOELEC) con un perfil administrativo.
                    </p>
                    <div style="background-color: #f3f4f6; border-radius: 8px; padding: 15px; margin-bottom: 20px; text-align: left;">
                        <p style="margin: 0 0 10px 0; font-size: 14px;"><strong>Tipo de Usuario:</strong> <span style="color: #1c3d73;">{safe_role}</span></p>
                        <p style="margin: 0; font-size: 14px;"><strong>Sede de Adscripción:</strong> <span style="color: #1c3d73;">{safe_place}</span></p>
                    </div>
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 25px 0; line-height: 1.6; text-align: left;">
                        Para habilitar su acceso al panel de control, defina su contraseña haciendo clic en el siguiente botón:
                    </p>
                    <a href="{activation_url}" style="display: inline-block; background: linear-gradient(90deg, #1c3d73 0%, #1fcab0 100%); color: white; padding: 15px 40px; text-decoration: none; border-radius: 8px; font-weight: 600; font-size: 16px; margin: 10px 0;">Establecer Contraseña</a>
                </td>
            </tr>
            <tr>
                <td align="center" style="padding: 30px 40px 40px 40px;">
                    <hr style="border: 0; border-top: 1px solid #e5e7eb; margin-bottom: 25px;">
                    <p style="font-size: 12px; color: #9ca3af; line-height: 1.6; margin: 0; text-align: justify;">
                        * Este enlace es personal e intransferible, con caducidad estricta de 48 horas. Si usted no es el destinatario de este mensaje, por favor notifique al administrador del sistema.
                    </p>
                </td>
            </tr>
            <tr>
                <td align="center" style="background-color: #f9fafb; padding: 20px; font-size: 11px; color: #9ca3af; border-top: 1px solid #e5e7eb;">
                    &copy; {datetime.now().year} SAGES. Todos los derechos reservados.
                </td>
            </tr>
        </table>
    </body>
    </html>
    """
    
    # Despacho asíncrono acotado
    return dispatch_email(
        to_email,
        subject,
        html_content,
        text_content,
        audit_module=AuditModule.USERS.value,
        audit_action=AuditAction.ACTIVACION_CUENTA.value,
    )

def send_request_receipt_email(to_email: str, full_name: str, institution_name: str, request_code: str, pdf_bytes: bytes) -> bool:
    """Orquesta el contenido visual del correo de recibo y lanza el hilo asíncrono usando el estándar global."""
    import html
    safe_name = html.escape(full_name)
    safe_institution = html.escape(institution_name)
    
    subject = f"Comprobante de Solicitud {request_code} — SAGES UREE"
    text_content = (
        f"Estimado/a {safe_name},\n\n"
        f"Se ha registrado exitosamente una solicitud de formación para {safe_institution} bajo el código {request_code}.\n"
        f"Adjunto a este correo encontrará el Comprobante Digital Oficial en formato PDF.\n\n"
        f"Conserve este documento para el seguimiento de su trámite."
    )

    logo_html = get_logo_html()
    html_content = f"""<!DOCTYPE html>
    <html lang="es">
    <head><meta charset="UTF-8"><title>{subject}</title></head>
    <body style="margin: 0; padding: 0; font-family: Arial, sans-serif; background-color: #f9fafb; color: #1f2937;">
        <table align="center" border="0" cellpadding="0" cellspacing="0" width="100%" style="max-width: 600px; margin: 20px auto; background-color: #ffffff; border-radius: 16px; box-shadow: 0 4px 12px rgba(0, 0, 0, 0.05); border: 1px solid #e5e7eb; overflow: hidden;">
            <tr><td style="height: 6px; background: linear-gradient(90deg, #1c3d73 0%, #1fcab0 100%);"></td></tr>
            <tr>
                <td align="center" style="padding: 40px 20px 20px 20px;">
                    {logo_html}
                    <h1 style="font-size: 15px; color: #4b5563; margin: 0 0 25px 0; line-height: 1.5;">Sistema de Gestión de Solicitudes de Formación</h1>
                </td>
            </tr>
            <tr>
                <td align="center" style="padding: 0 40px;">
                    <h2 style="font-size: 22px; font-weight: 700; color: #1f2937; margin: 10px 0 20px 0; text-transform: uppercase; letter-spacing: 0.5px;">SOLICITUD RADICADA</h2>
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 15px 0; line-height: 1.6; text-align: left;">
                        Estimado/a <strong>{safe_name}</strong>, le informamos que se ha registrado exitosamente una nueva solicitud de formación para <strong>{safe_institution}</strong>.
                    </p>
                    <div style="background-color: #f3f4f6; border-radius: 8px; padding: 15px; margin-bottom: 20px; text-align: center;">
                        <p style="margin: 0; font-size: 16px;">Código de Solicitud: <span style="color: #1c3d73; font-weight: bold;">{request_code}</span></p>
                    </div>
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 25px 0; line-height: 1.6; text-align: left;">
                        <strong>Adjunto a este correo electrónico</strong> encontrará su Comprobante Digital Oficial con Código QR en formato PDF. Por favor, descárguelo y consérvelo para efectos de seguimiento.
                    </p>
                </td>
            </tr>
            <tr>
                <td align="center" style="padding: 30px 40px 40px 40px;">
                    <hr style="border: 0; border-top: 1px solid #e5e7eb; margin-bottom: 25px;">
                    <p style="font-size: 12px; color: #9ca3af; line-height: 1.6; margin: 0; text-align: justify;">
                        * Este mensaje fue generado de forma automática. No responda a este correo.
                    </p>
                </td>
            </tr>
            <tr>
                <td align="center" style="background-color: #f9fafb; padding: 20px; font-size: 11px; color: #9ca3af; border-top: 1px solid #e5e7eb;">
                    &copy; {datetime.now().year} SAGES. Todos los derechos reservados.
                </td>
            </tr>
        </table>
    </body>
    </html>
    """
    
    # Preparamos el archivo adjunto usando el estándar
    attachments = [{
        'filename': f"Comprobante_{request_code}.pdf",
        'maintype': 'application',
        'subtype': 'pdf',
        'content': pdf_bytes
    }]
    
    # Despachamos al pool acotado pasando los adjuntos
    return dispatch_email(
        to_email,
        subject,
        html_content,
        text_content,
        attachments=attachments,
    )


def send_delay_demand_email(
    to_email: str,
    recipient_name: str,
    request_code: str,
    institution_name: str,
    delay_info: str,
    phase_name: str
) -> bool:
    """
    Despacha un correo formal de intimación institucional por vencimiento de plazos normativos ANS (SLA).
    Se ejecuta de forma asíncrona mediante el ThreadPoolExecutor centralizado.
    """
    import html
    clean_to_email = to_email.strip().lower() if to_email else ""
    safe_recipient = html.escape(str(recipient_name or ''))
    safe_code = html.escape(str(request_code or ''))
    safe_institution = html.escape(str(institution_name or ''))
    safe_phase = html.escape(str(phase_name or ''))
    safe_delay = html.escape(str(delay_info or ''))

    subject = f"[URGENTE] Exigencia de Respuesta ANS - Trámite {request_code}"
    safe_subject = html.escape(subject)
    logo_html = get_logo_html()

    text_content = (
        f"SAGES - CORPOELEC\n"
        f"SISTEMA AUTOMATIZADO DE GESTIÓN PARA LA EFICIENCIA SOCIAL\n\n"
        f"REQUERIMIENTO FORMAL DE RESPUESTA ANS\n"
        f"EXIGENCIA FORMAL DE JUSTIFICACIÓN DE RETRASO\n\n"
        f"Estimado/a {recipient_name},\n\n"
        f"La Gerencia General (Super Administrador), en ejercicio de sus funciones de fiscalización y auditoría del Acuerdo de Nivel de Servicio (ANS / SLA), ha detectado que el siguiente expediente formativo requiere justificación operativa inmediata:\n\n"
        f"- Expediente: {request_code}\n"
        f"- Plantel Educativo: {institution_name}\n"
        f"- Fase en Mora: {phase_name}\n"
        f"- Demora Acumulada: {delay_info}\n\n"
        f"Instrucción Inmediata: Debe ingresar a la consola de gestión de solicitudes en SAGES y consignar el motivo oficial del retraso o programar la acción operativa pendiente.\n\n"
        f"* Este requerimiento ha quedado registrado en la bitácora de trazabilidad del expediente y en la bitácora de auditoría institucional. No responda a este correo.\n\n"
        f"© {datetime.now().year} SAGES — CORPOELEC. Todos los derechos reservados."
    )

    html_content = f"""<!DOCTYPE html>
    <html lang="es">
    <head>
        <meta charset="UTF-8">
        <title>{safe_subject}</title>
    </head>
    <body style="margin: 0; padding: 0; font-family: Arial, sans-serif; background-color: #f9fafb; color: #1f2937;">
        <table align="center" border="0" cellpadding="0" cellspacing="0" width="100%" style="max-width: 600px; margin: 20px auto; background-color: #ffffff; border-radius: 16px; box-shadow: 0 4px 12px rgba(0, 0, 0, 0.05); border: 1px solid #e5e7eb; overflow: hidden;">
            <tr>
                <td style="height: 6px; background: linear-gradient(90deg, #dc2626 0%, #f97316 100%);"></td>
            </tr>
            <tr>
                <td align="center" style="padding: 40px 20px 20px 20px;">
                    {logo_html}
                    <h1 style="font-size: 15px; color: #4b5563; margin: 0 0 25px 0; line-height: 1.5;">Sistema de Gestión de Solicitudes de Formación</h1>
                </td>
            </tr>
            <tr>
                <td style="padding: 0 40px;">
                    <h2 style="font-size: 22px; font-weight: 700; color: #dc2626; margin: 10px 0 20px 0; text-transform: uppercase; letter-spacing: 0.5px; text-align: center;">REQUERIMIENTO FORMAL DE RESPUESTA ANS</h2>

                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 12px 0; line-height: 1.5; text-align: left;">
                        Estimado/a <strong>{safe_recipient}</strong>,
                    </p>
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 20px 0; line-height: 1.6; text-align: left;">
                        La Gerencia General, mediante el módulo de fiscalización de solicitudes de <strong>SAGES</strong>, ha emitido una <strong style="color: #991b1b;">exigencia formal e inmediata de justificación operativa</strong> debido al vencimiento de los plazos reglamentarios de atención (ANS / SLA) para el siguiente trámite:
                    </p>

                    <!-- Tarjeta con Resumen del Trámite (Estilo Homogéneo) -->
                    <div style="background-color: #f3f4f6; border-radius: 8px; padding: 16px 20px; margin: 0 0 20px 0; text-align: left;">
                        <table width="100%" cellpadding="4" cellspacing="0" style="font-size: 14px;">
                            <tr>
                                <td style="color: #4b5563; font-weight: 600; width: 38%;">Expediente:</td>
                                <td style="color: #1c3d73; font-weight: 700;">{safe_code}</td>
                            </tr>
                            <tr>
                                <td style="color: #4b5563; font-weight: 600;">Plantel Educativo:</td>
                                <td style="color: #1f2937;">{safe_institution}</td>
                            </tr>
                            <tr>
                                <td style="color: #4b5563; font-weight: 600;">Fase en Mora:</td>
                                <td style="color: #1f2937;">{safe_phase}</td>
                            </tr>
                            <tr>
                                <td style="color: #4b5563; font-weight: 600;">Demora Acumulada:</td>
                                <td style="color: #dc2626; font-weight: 700;">{safe_delay}</td>
                            </tr>
                        </table>
                    </div>

                    <!-- Recuadro Destacado de Instrucción Inmediata -->
                    <div style="background-color: #fef2f2; border-left: 4px solid #ef4444; border-radius: 4px; padding: 12px 16px; margin: 0 0 20px 0; text-align: left;">
                        <strong style="color: #991b1b; font-size: 13px;">Instrucción Inmediata:</strong>
                        <p style="margin: 6px 0 0 0; color: #7f1d1d; font-size: 14px; line-height: 1.5;">
                            Debe ingresar a la consola de gestión de solicitudes en SAGES y consignar el motivo oficial del retraso o programar la acción operativa pendiente.
                        </p>
                    </div>

                    <hr style="border: 0; border-top: 1px solid #e5e7eb; margin: 25px 0 20px 0;">

                    <p style="font-size: 12px; color: #9ca3af; line-height: 1.6; margin: 0 0 30px 0; text-align: left;">
                        * Este requerimiento ha quedado registrado con severidad crítica en la bitácora de trazabilidad del expediente y en la bitácora de auditoría institucional. No responda a este correo.
                    </p>
                </td>
            </tr>
            <tr>
                <td align="center" style="background-color: #f9fafb; padding: 20px; font-size: 11px; color: #9ca3af; border-top: 1px solid #e5e7eb;">
                    &copy; {datetime.now().year} SAGES &mdash; CORPOELEC. Todos los derechos reservados.
                </td>
            </tr>
        </table>
    </body>
    </html>
    """

    return dispatch_email(
        clean_to_email,
        subject,
        html_content,
        text_content,
        audit_module=AuditModule.REQUESTS.value,
        audit_action=AuditAction.EXIGENCIA_RESPUESTA_ANS.value,
    )


def send_request_claimed_email(to_email: str, full_name: str, institution_name: str, request_code: str, admin_name: str) -> bool:
    import html
    safe_name = html.escape(full_name)
    safe_institution = html.escape(institution_name)
    safe_code = html.escape(request_code)
    safe_admin = html.escape(admin_name)
    
    subject = f"Su Solicitud {safe_code} ha sido Asignada"
    text_content = f"""Estimado/a {safe_name},

Su solicitud ({safe_code}) para {safe_institution} ha sido aceptada y asignada al Administrador Estadal {safe_admin}.

El administrador se pondrá en contacto directo con usted para coordinar requerimientos logísticos, espacio, cantidad de participantes y confirmar la fecha definitiva de la jornada.

Gracias por usar el sistema SAGES.
"""
    logo_html = get_logo_html()
    html_content = f"""<!DOCTYPE html>
    <html lang="es">
    <head>
        <meta charset="UTF-8">
        <title>{subject}</title>
    </head>
    <body style="margin: 0; padding: 0; font-family: Arial, sans-serif; background-color: #f9fafb; color: #1f2937;">
        <table align="center" border="0" cellpadding="0" cellspacing="0" width="100%" style="max-width: 600px; margin: 20px auto; background-color: #ffffff; border-radius: 16px; box-shadow: 0 4px 12px rgba(0, 0, 0, 0.05); border: 1px solid #e5e7eb; overflow: hidden;">
            <tr>
                <td style="height: 6px; background: linear-gradient(90deg, #1c3d73 0%, #1fcab0 100%);"></td>
            </tr>
            <tr>
                <td align="center" style="padding: 40px 20px 20px 20px;">
                    {logo_html}
                    <h1 style="font-size: 15px; color: #4b5563; margin: 0 0 25px 0; line-height: 1.5;">Sistema de Gestión de Solicitudes de Formación</h1>
                </td>
            </tr>
            <tr>
                <td align="center" style="padding: 0 40px;">
                    <h2 style="font-size: 22px; font-weight: 700; color: #1f2937; margin: 10px 0 20px 0; text-transform: uppercase; letter-spacing: 0.5px;">NOTIFICACIÓN DE ASIGNACIÓN</h2>
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 10px 0; line-height: 1.5; text-align: left;">Estimado/a <strong>{safe_name}</strong>,</p>
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 10px 0; line-height: 1.5; text-align: left;">
                        Nos complace informarle que su solicitud <strong>{safe_code}</strong> ha sido aceptada y está ahora bajo la responsabilidad del Administrador Estadal <strong>{safe_admin}</strong>.
                    </p>
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 25px 0; line-height: 1.5; text-align: left;">
                        El administrador asignado se contactará con usted próximamente para iniciar las coordinaciones pertinentes.
                    </p>
                </td>
            </tr>
            <tr>
                <td align="center" style="padding: 30px 40px 40px 40px;">
                    <hr style="border: 0; border-top: 1px solid #e5e7eb; margin-bottom: 25px;">
                    <p style="font-size: 12px; color: #9ca3af; line-height: 1.6; margin: 0; text-align: justify;">
                        Por favor, no responda a este correo automatizado.
                    </p>
                </td>
            </tr>
            <tr>
                <td align="center" style="background-color: #f9fafb; padding: 20px; font-size: 11px; color: #9ca3af; border-top: 1px solid #e5e7eb;">
                    &copy; {datetime.now().year} SAGES. Todos los derechos reservados.
                </td>
            </tr>
        </table>
    </body>
    </html>
    """

    return dispatch_email(
        to_email,
        subject,
        html_content,
        text_content,
    )


def send_request_planned_email(to_email: str, full_name: str, institution_name: str, request_code: str, planned_date: str, notes: str = None) -> bool:
    """Envía notificación por correo cuando se agenda la fecha de una jornada formativa (US-41)."""
    import html
    safe_name = html.escape(full_name)
    safe_institution = html.escape(institution_name)
    safe_code = html.escape(request_code)
    safe_date = html.escape(planned_date)
    safe_notes = html.escape(notes.strip()) if notes else ""
    
    subject = f"Fecha de Jornada Formativa Agendada - Solicitud {safe_code}"
    
    notes_text = f"\n\nObservaciones del administrador:\n{safe_notes}" if safe_notes else ""
    text_content = f"""Estimado/a {safe_name},

Le informamos que su solicitud de formación ({safe_code}) para la institución {safe_institution} ha sido agendada formalmente.

Fecha de la Jornada Formativa: {safe_date}{notes_text}

Por favor, tenga en cuenta esta fecha para las coordinaciones y logística correspondientes en su institución.

Gracias por usar el sistema SAGES.
"""
    logo_html = get_logo_html()
    notes_html = f"""
    <div style="background-color: #f1f5f9; border-left: 4px solid #0ea5e9; padding: 12px 16px; margin: 20px 0; border-radius: 4px; text-align: left;">
        <strong style="color: #0f172a; font-size: 13px;">Observaciones del Coordinador:</strong>
        <p style="margin: 6px 0 0 0; color: #475569; font-size: 14px;">{safe_notes}</p>
    </div>
    """ if safe_notes else ""

    html_content = f"""<!DOCTYPE html>
    <html lang="es">
    <head>
        <meta charset="UTF-8">
        <title>{subject}</title>
    </head>
    <body style="margin: 0; padding: 0; font-family: Arial, sans-serif; background-color: #f9fafb; color: #1f2937;">
        <table align="center" border="0" cellpadding="0" cellspacing="0" width="100%" style="max-width: 600px; margin: 20px auto; background-color: #ffffff; border-radius: 16px; box-shadow: 0 4px 12px rgba(0, 0, 0, 0.05); border: 1px solid #e5e7eb; overflow: hidden;">
            <tr>
                <td style="height: 6px; background: linear-gradient(90deg, #1c3d73 0%, #0ea5e9 100%);"></td>
            </tr>
            <tr>
                <td align="center" style="padding: 40px 20px 20px 20px;">
                    {logo_html}
                    <h1 style="font-size: 15px; color: #4b5563; margin: 0 0 25px 0; line-height: 1.5;">Sistema de Gestión de Solicitudes de Formación</h1>
                </td>
            </tr>
            <tr>
                <td align="center" style="padding: 0 40px;">
                    <h2 style="font-size: 22px; font-weight: 700; color: #1f2937; margin: 10px 0 20px 0; text-transform: uppercase; letter-spacing: 0.5px;">JORNADA FORMATIVA AGENDADA</h2>
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 10px 0; line-height: 1.5; text-align: left;">Estimado/a <strong>{safe_name}</strong>,</p>
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 16px 0; line-height: 1.5; text-align: left;">
                        Nos complace informarle que su solicitud <strong>{safe_code}</strong> para la institución <strong>{safe_institution}</strong> ha sido agendada con éxito.
                    </p>
                    <div style="background-color: #f0fdf4; border: 1px solid #bbf7d0; border-radius: 8px; padding: 16px; margin: 20px 0; text-align: center;">
                        <span style="display: block; font-size: 13px; color: #166534; font-weight: 600; text-transform: uppercase;">Fecha Oficial Agendada</span>
                        <strong style="display: block; font-size: 22px; color: #15803d; margin-top: 4px;">{safe_date}</strong>
                    </div>
                    {notes_html}
                    <p style="font-size: 14px; color: #64748b; margin: 20px 0 25px 0; line-height: 1.5; text-align: left;">
                        Agradecemos tomar las previsiones pertinentes de espacio y participantes para el óptimo desarrollo de la actividad formativa.
                    </p>
                </td>
            </tr>
            <tr>
                <td align="center" style="padding: 30px 40px 40px 40px;">
                    <hr style="border: 0; border-top: 1px solid #e5e7eb; margin-bottom: 25px;">
                    <p style="font-size: 12px; color: #9ca3af; line-height: 1.6; margin: 0; text-align: justify;">
                        Por favor, no responda a este correo automatizado.
                    </p>
                </td>
            </tr>
            <tr>
                <td align="center" style="background-color: #f9fafb; padding: 20px; font-size: 11px; color: #9ca3af; border-top: 1px solid #e5e7eb;">
                    &copy; {datetime.now().year} SAGES. Todos los derechos reservados.
                </td>
            </tr>
        </table>
    </body>
    </html>
    """

    return dispatch_email(
        to_email,
        subject,
        html_content,
        text_content,
    )


def send_request_cancelled_email(
    to_email: str,
    recipient_name: str,
    institution_name: str,
    request_code: str,
    training_name: str,
    reason_name: str,
    justification: str,
    is_admin_cancellation: bool = True
) -> bool:
    """Envía notificación institucional por correo cuando se cancela una solicitud de formación (US-44)."""
    import html
    safe_name = html.escape(recipient_name or "Usuario")
    safe_institution = html.escape(institution_name or "Plantel Educativo")
    safe_code = html.escape(request_code or "")
    safe_training = html.escape(training_name or "Formación Solicitada")
    safe_reason = html.escape(reason_name or "Cancelación de trámite")
    safe_justification = html.escape(justification.strip() if justification else "Sin justificación registrada.")

    logo_html = get_logo_html()

    if is_admin_cancellation:
        subject = f"Aviso de Cancelación Institucional: Solicitud {safe_code} — SAGES UREE"
        banner_title = "SOLICITUD DE FORMACIÓN CANCELADA"
        intro_text = (
            f"Le informamos que la solicitud de formación <strong>'{safe_training}'</strong> vinculada al plantel "
            f"<strong>{safe_institution}</strong> ha sido <strong>cancelada administrativamente</strong> por la Coordinación de CORPOELEC."
        )
        text_content = (
            f"Estimado/a {safe_name},\n\n"
            f"Le informamos que la solicitud de formación '{safe_training}' ({safe_code}) para la institución "
            f"{safe_institution} ha sido cancelada administrativamente por la Coordinación de CORPOELEC.\n\n"
            f"Motivo Oficial: {safe_reason}\n"
            f"Justificación Consignada:\n{safe_justification}\n\n"
            f"El expediente ha sido archivado formalmente en el sistema.\n\n"
            f"* Este mensaje fue generado de forma automática por el sistema SAGES. No responda a este correo.\n\n"
            f"© {datetime.now().year} SAGES — CORPOELEC. Todos los derechos reservados."
        )
    else:
        subject = f"Aviso de Desistimiento: Solicitud {safe_code} — {safe_institution}"
        banner_title = "DESISTIMIENTO DE SOLICITUD REGISTRADO"
        intro_text = (
            f"Le notificamos que el representante institucional del plantel <strong>{safe_institution}</strong> "
            f"ha <strong>desistido formalmente</strong> de la solicitud de formación <strong>'{safe_training}'</strong>."
        )
        text_content = (
            f"Estimado Administrador ({safe_name}),\n\n"
            f"Le notificamos que el representante institucional del plantel educativo {safe_institution} "
            f"ha desistido formalmente de la solicitud de formación '{safe_training}' ({safe_code}).\n\n"
            f"Motivo Oficial: {safe_reason}\n"
            f"Justificación Consignada:\n{safe_justification}\n\n"
            f"El expediente ha sido trasladado al archivo histórico del sistema.\n\n"
            f"* Este mensaje fue generado de forma automática por el sistema SAGES. No responda a este correo.\n\n"
            f"© {datetime.now().year} SAGES — CORPOELEC. Todos los derechos reservados."
        )

    html_content = f"""<!DOCTYPE html>
    <html lang="es">
    <head>
        <meta charset="UTF-8">
        <title>{subject}</title>
    </head>
    <body style="margin: 0; padding: 0; font-family: Arial, sans-serif; background-color: #f9fafb; color: #1f2937;">
        <table align="center" border="0" cellpadding="0" cellspacing="0" width="100%" style="max-width: 600px; margin: 20px auto; background-color: #ffffff; border-radius: 16px; box-shadow: 0 4px 12px rgba(0, 0, 0, 0.05); border: 1px solid #e5e7eb; overflow: hidden;">
            <tr>
                <td style="height: 6px; background: linear-gradient(90deg, #1c3d73 0%, #1fcab0 100%);"></td>
            </tr>
            <tr>
                <td align="center" style="padding: 40px 20px 20px 20px;">
                    {logo_html}
                    <h1 style="font-size: 15px; color: #4b5563; margin: 0 0 25px 0; line-height: 1.5;">Sistema de Gestión de Solicitudes de Formación</h1>
                </td>
            </tr>
            <tr>
                <td style="padding: 0 40px;">
                    <h2 style="font-size: 22px; font-weight: 700; color: #1f2937; margin: 10px 0 20px 0; text-transform: uppercase; letter-spacing: 0.5px; text-align: center;">{banner_title}</h2>
                    
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 10px 0; line-height: 1.5; text-align: left;">
                        Estimado/a <strong>{safe_name}</strong>,
                    </p>
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 20px 0; line-height: 1.6; text-align: left;">
                        {intro_text}
                    </p>

                    <!-- Tarjeta con Resumen del Trámite (Estilo Homogéneo) -->
                    <div style="background-color: #f3f4f6; border-radius: 8px; padding: 16px 20px; margin: 0 0 20px 0; text-align: left;">
                        <table width="100%" cellpadding="4" cellspacing="0" style="font-size: 14px;">
                            <tr>
                                <td style="color: #4b5563; font-weight: 600; width: 30%;">Solicitud:</td>
                                <td style="color: #1c3d73; font-weight: 700;">{safe_code}</td>
                            </tr>
                            <tr>
                                <td style="color: #4b5563; font-weight: 600;">Plantel:</td>
                                <td style="color: #1f2937;">{safe_institution}</td>
                            </tr>
                            <tr>
                                <td style="color: #4b5563; font-weight: 600;">Formación:</td>
                                <td style="color: #1f2937;">{safe_training}</td>
                            </tr>
                            <tr>
                                <td style="color: #4b5563; font-weight: 600;">Motivo:</td>
                                <td style="color: #1f2937; font-weight: 600;">{safe_reason}</td>
                            </tr>
                        </table>
                    </div>

                    <!-- Recuadro Destacado de Justificación Consignada -->
                    <div style="background-color: #fef2f2; border-left: 4px solid #ef4444; border-radius: 4px; padding: 12px 16px; margin: 0 0 20px 0; text-align: left;">
                        <strong style="color: #991b1b; font-size: 13px;">Justificación Consignada:</strong>
                        <p style="margin: 6px 0 0 0; color: #475569; font-size: 14px; line-height: 1.5; white-space: pre-line;">{safe_justification}</p>
                    </div>

                    <hr style="border: 0; border-top: 1px solid #e5e7eb; margin: 25px 0 20px 0;">
                    
                    <p style="font-size: 12px; color: #9ca3af; line-height: 1.6; margin: 0 0 30px 0; text-align: left;">
                        * Este mensaje fue generado de forma automática por el sistema SAGES. No responda a este correo.
                    </p>
                </td>
            </tr>
            <tr>
                <td align="center" style="background-color: #f9fafb; padding: 20px; font-size: 11px; color: #9ca3af; border-top: 1px solid #e5e7eb;">
                    &copy; {datetime.now().year} SAGES &mdash; CORPOELEC. Todos los derechos reservados.
                </td>
            </tr>
        </table>
    </body>
    </html>
    """

    return dispatch_email(
        to_email,
        subject,
        html_content,
        text_content,
    )


def send_request_rescheduled_email(
    to_email: str,
    full_name: str,
    institution_name: str,
    request_code: str,
    new_planned_date: str,
    reason_name: str,
    justification: str = None
) -> bool:
    """
    Envía notificación formal por correo electrónico cuando la fecha de una jornada formativa
    es reprogramada por causa mayor o imprevistos de fuerza mayor (US-42 / SR-F-022).
    """
    import html
    safe_name = html.escape(full_name)
    safe_institution = html.escape(institution_name)
    safe_code = html.escape(request_code)
    safe_new_date = html.escape(new_planned_date)
    safe_reason = html.escape(reason_name)
    safe_justification = html.escape(justification.strip()) if justification else ""

    subject = f"Reprogramación de Fecha: Jornada Formativa - Solicitud {safe_code}"

    text_content = f"""Estimado/a {safe_name},

Le informamos que la jornada formativa de su solicitud {safe_code} para la institución {safe_institution} ha sido REPROGRAMADA formalmente ante imprevistos sobrevenidos o de fuerza mayor.

Nueva Fecha Pautada: {safe_new_date}
Motivo Oficial: {safe_reason}
Justificación Técnica: {safe_justification}

Agradecemos actualizar su agenda institucional y coordinar la logística correspondiente para recibir al equipo facilitador en esta nueva fecha.

Sistema de Gestión de Solicitudes SAGES - CORPOELEC.
"""

    logo_html = get_logo_html()

    html_content = f"""<!DOCTYPE html>
    <html lang="es">
    <head>
        <meta charset="UTF-8">
        <title>{subject}</title>
    </head>
    <body style="margin: 0; padding: 0; font-family: Arial, sans-serif; background-color: #f9fafb; color: #1f2937;">
        <table align="center" border="0" cellpadding="0" cellspacing="0" width="100%" style="max-width: 600px; margin: 20px auto; background-color: #ffffff; border-radius: 16px; box-shadow: 0 4px 12px rgba(0, 0, 0, 0.05); border: 1px solid #e5e7eb; overflow: hidden;">
            <tr>
                <td style="height: 6px; background: linear-gradient(90deg, #1c3d73 0%, #1fcab0 100%);"></td>
            </tr>
            <tr>
                <td align="center" style="padding: 40px 20px 20px 20px;">
                    {logo_html}
                    <h1 style="font-size: 15px; color: #4b5563; margin: 0 0 25px 0; line-height: 1.5;">Sistema de Gestión de Solicitudes de Formación</h1>
                </td>
            </tr>
            <tr>
                <td align="center" style="padding: 0 40px;">
                    <h2 style="font-size: 20px; font-weight: 700; color: #b45309; margin: 10px 0 20px 0; text-transform: uppercase; letter-spacing: 0.5px;">AVISO DE REPROGRAMACIÓN DE JORNADA</h2>
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 10px 0; line-height: 1.5; text-align: left;">Estimado/a <strong>{safe_name}</strong>,</p>
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 16px 0; line-height: 1.5; text-align: left;">
                        Le notificamos que la jornada formativa correspondiente a la solicitud <strong>{safe_code}</strong> para el plantel <strong>{safe_institution}</strong> ha sido reprogramada formalmente en nuestro cronograma institucional.
                    </p>

                    <!-- Banner de Nueva Fecha -->
                    <div style="background-color: #fefce8; border: 1px solid #fef08a; border-radius: 8px; padding: 18px; margin: 20px 0; text-align: center;">
                        <span style="display: block; font-size: 13px; color: #854d0e; font-weight: 700; text-transform: uppercase; letter-spacing: 0.5px;">Nueva Fecha Fijada para la Visita</span>
                        <strong style="display: block; font-size: 24px; color: #a16207; margin-top: 6px;">{safe_new_date}</strong>
                    </div>

                    <!-- Ficha del Motivo Oficial -->
                    <div style="background-color: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; padding: 14px 18px; margin: 0 0 16px 0; text-align: left;">
                        <span style="display: block; font-size: 12px; color: #64748b; font-weight: 600; text-transform: uppercase;">Causa de Contingencia:</span>
                        <strong style="display: block; font-size: 14px; color: #1e293b; margin-top: 2px;">{safe_reason}</strong>
                    </div>

                    <!-- Recuadro de Justificación Técnica -->
                    {f'''
                    <div style="background-color: #fffbeb; border-left: 4px solid #f59e0b; border-radius: 4px; padding: 12px 16px; margin: 0 0 20px 0; text-align: left;">
                        <strong style="color: #92400e; font-size: 13px;">Explicación Técnica Circunstanciada:</strong>
                        <p style="margin: 6px 0 0 0; color: #475569; font-size: 14px; line-height: 1.5; white-space: pre-line;">{safe_justification}</p>
                    </div>
                    ''' if safe_justification else ''}

                    <p style="font-size: 14px; color: #64748b; margin: 20px 0 25px 0; line-height: 1.5; text-align: left;">
                        Agradecemos realizar los ajustes correspondientes en la disponibilidad de sus instalaciones y la convocatoria de los participantes.
                    </p>
                </td>
            </tr>
            <tr>
                <td align="center" style="padding: 20px 40px 30px 40px;">
                    <hr style="border: 0; border-top: 1px solid #e5e7eb; margin-bottom: 20px;">
                    <p style="font-size: 12px; color: #9ca3af; line-height: 1.6; margin: 0; text-align: justify;">
                        Por favor, no responda a este correo automatizado. Para consultas operativas, contacte a su coordinación estadal de CORPOELEC.
                    </p>
                </td>
            </tr>
            <tr>
                <td align="center" style="background-color: #f9fafb; padding: 20px; font-size: 11px; color: #9ca3af; border-top: 1px solid #e5e7eb;">
                    &copy; {datetime.now().year} SAGES &mdash; CORPOELEC. Todos los derechos reservados.
                </td>
            </tr>
        </table>
    </body>
    </html>
    """

    return dispatch_email(
        to_email,
        subject,
        html_content,
        text_content,
    )


def send_training_completed_survey_email(
    to_email: str,
    full_name: str,
    institution_name: str,
    request_code: str,
    survey_url: str,
    training_name: str = None
) -> bool:
    """
    Envía notificación institucional por correo al solicitante tras culminar la formación (US-48 / SR-F-019).
    Agradece la participación, suministra el enlace directo a la Encuesta de Satisfacción (US-51)
    e informa sobre la disponibilidad del Informe Técnico Final en el panel institucional.
    """
    import html
    safe_name = html.escape(full_name or "Representante Institucional")
    safe_institution = html.escape(institution_name or "Plantel Educativo")
    safe_code = html.escape(request_code or "")
    safe_survey_url = html.escape(survey_url or "#")
    safe_training = html.escape(training_name or "Formación Comunitaria UREE")

    subject = f"Jornada de Formación Culminada — Encuesta de Satisfacción: Solicitud {safe_code}"

    text_content = (
        f"Estimado/a {safe_name},\n\n"
        f"Le informamos que la jornada formativa '{safe_training}' para el plantel educativo "
        f"{safe_institution} ha sido ejecutada y formalmente completada por nuestro equipo facilitador (Solicitud: {safe_code}).\n\n"
        f"En la Gerencia de Uso Racional y Eficiente de la Energía (UREE) de CORPOELEC valoramos enormemente su opinión y "
        f"compromiso con la cultura energética. Para nosotros es fundamental conocer su experiencia y nivel de satisfacción.\n\n"
        f"Por favor, tómese un minuto para evaluar la jornada ingresando en el siguiente enlace:\n"
        f"{survey_url}\n\n"
        f"Asimismo, le notificamos que el Informe Técnico Final certificado con Código QR ya se encuentra "
        f"disponible para consulta y descarga en su panel de autogestión.\n\n"
        f"* Este mensaje fue generado de forma automática por el sistema SAGES. No responda a este correo.\n\n"
        f"© {datetime.now().year} SAGES — CORPOELEC. Todos los derechos reservados."
    )

    logo_html = get_logo_html()

    html_content = f"""<!DOCTYPE html>
    <html lang="es">
    <head>
        <meta charset="UTF-8">
        <title>{subject}</title>
    </head>
    <body style="margin: 0; padding: 0; font-family: Arial, sans-serif; background-color: #f9fafb; color: #1f2937;">
        <table align="center" border="0" cellpadding="0" cellspacing="0" width="100%" style="max-width: 600px; margin: 20px auto; background-color: #ffffff; border-radius: 16px; box-shadow: 0 4px 12px rgba(0, 0, 0, 0.05); border: 1px solid #e5e7eb; overflow: hidden;">
            <tr>
                <td style="height: 6px; background: linear-gradient(90deg, #1c3d73 0%, #019577 50%, #1fcab0 100%);"></td>
            </tr>
            <tr>
                <td align="center" style="padding: 40px 20px 20px 20px;">
                    {logo_html}
                    <h1 style="font-size: 15px; color: #4b5563; margin: 0 0 25px 0; line-height: 1.5;">Sistema de Gestión de Solicitudes de Formación</h1>
                </td>
            </tr>
            <tr>
                <td style="padding: 0 40px;">
                    <h2 style="font-size: 22px; font-weight: 700; color: #019577; margin: 10px 0 20px 0; text-transform: uppercase; letter-spacing: 0.5px; text-align: center;">¡JORNADA FORMATIVA CULMINADA!</h2>
                    
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 10px 0; line-height: 1.5; text-align: left;">
                        Estimado/a <strong>{safe_name}</strong>,
                    </p>
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 20px 0; line-height: 1.6; text-align: left;">
                        Le informamos que la capacitación <strong>'{safe_training}'</strong> solicitada para la institución <strong>{safe_institution}</strong> ha sido ejecutada y formalizada exitosamente por la Coordinación de CORPOELEC.
                    </p>

                    <!-- Tarjeta Resumen del Trámite -->
                    <div style="background-color: #f0fdf4; border: 1px solid #bbf7d0; border-radius: 8px; padding: 16px 20px; margin: 0 0 25px 0; text-align: left;">
                        <table width="100%" cellpadding="4" cellspacing="0" style="font-size: 14px;">
                            <tr>
                                <td style="color: #166534; font-weight: 600; width: 32%;">Código Trámite:</td>
                                <td style="color: #1c3d73; font-weight: 700;">{safe_code}</td>
                            </tr>
                            <tr>
                                <td style="color: #166534; font-weight: 600;">Plantel:</td>
                                <td style="color: #1f2937;">{safe_institution}</td>
                            </tr>
                            <tr>
                                <td style="color: #166534; font-weight: 600;">Formación:</td>
                                <td style="color: #1f2937;">{safe_training}</td>
                            </tr>
                            <tr>
                                <td style="color: #166534; font-weight: 600;">Estatus Final:</td>
                                <td style="color: #019577; font-weight: 700;">Completado (Archivado)</td>
                            </tr>
                        </table>
                    </div>

                    <!-- Llamado a la Acción: Encuesta de Satisfacción -->
                    <div style="background-color: #f8fafc; border: 1px solid #e2e8f0; border-radius: 12px; padding: 25px 20px; margin: 0 0 25px 0; text-align: center;">
                        <h3 style="margin: 0 0 10px 0; font-size: 17px; color: #1e293b; font-weight: 700;">
                            Su opinión es clave para la mejora continua
                        </h3>
                        <p style="font-size: 14px; color: #64748b; line-height: 1.5; margin: 0 0 20px 0;">
                            Para la Gerencia de Uso Racional y Eficiente de la Energía (UREE) es de vital importancia conocer la calidad del taller y el desempeño del facilitador.
                        </p>
                        <a href="{safe_survey_url}" 
                           style="display: inline-block; background: linear-gradient(90deg, #019577 0%, #1fcab0 100%); color: #ffffff; padding: 14px 32px; text-decoration: none; border-radius: 8px; font-weight: bold; font-size: 15px; letter-spacing: 0.5px; box-shadow: 0 4px 6px rgba(1, 149, 119, 0.25);">
                            Evaluar Jornada de Formación
                        </a>
                    </div>

                    <!-- Aviso de Informe Técnico con QR -->
                    <div style="background-color: #f1f5f9; border-left: 4px solid #1c3d73; border-radius: 4px; padding: 12px 16px; margin: 0 0 25px 0; text-align: left;">
                        <strong style="color: #1c3d73; font-size: 13px;">Informe Técnico Final Certificado:</strong>
                        <p style="margin: 4px 0 0 0; color: #475569; font-size: 13px; line-height: 1.5;">
                            El expediente digital y el Informe Técnico Oficial provisto con Código QR de verificación criptográfica ya se encuentran habilitados para consulta y descarga en su panel de solicitudes.
                        </p>
                    </div>

                    <hr style="border: 0; border-top: 1px solid #e5e7eb; margin: 25px 0 20px 0;">
                    
                    <p style="font-size: 12px; color: #9ca3af; line-height: 1.6; margin: 0 0 30px 0; text-align: left;">
                        * Este mensaje fue generado de forma automática por el sistema SAGES. No responda a este correo.
                    </p>
                </td>
            </tr>
            <tr>
                <td align="center" style="background-color: #f9fafb; padding: 20px; font-size: 11px; color: #9ca3af; border-top: 1px solid #e5e7eb;">
                    &copy; {datetime.now().year} SAGES &mdash; CORPOELEC. Todos los derechos reservados.
                </td>
            </tr>
        </table>
    </body>
    </html>
    """

    return dispatch_email(
        to_email,
        subject,
        html_content,
        text_content,
    )


def send_institution_inactivated_email(
    to_email: str,
    full_name: str,
    institution_name: str,
    institution_code: str
) -> bool:
    """
    Envía 1 solo correo al representante/director de una institución cuando
    ésta es marcada como Inactiva. Las cuentas de los usuarios permanecen
    activas pero en modo solo lectura hasta que la institución sea reactivada.
    Se despacha en hilo secundario para no bloquear la respuesta HTTP.
    """
    import html as _html
    safe_name = _html.escape(full_name or "Representante")
    safe_institution = _html.escape(institution_name or "")
    safe_code = _html.escape(institution_code or "")

    subject = f"Institución {safe_code} marcada como Inactiva — SAGES UREE"

    text_content = (
        f"Estimado/a {safe_name},\n\n"
        f"Le informamos que la institución {safe_institution} ({safe_code}) ha sido marcada como INACTIVA "
        f"en el Sistema SAGES.\n\n"
        f"Sus credenciales de acceso permanecen activas, sin embargo, mientras la institución se encuentre "
        f"inactiva no podrá registrar nuevas solicitudes de formación. Las solicitudes en curso conservan su estado.\n\n"
        f"Si tiene alguna consulta, comuníquese con la Coordinación UREE de CORPOELEC.\n\n"
        f"Este mensaje fue generado automáticamente. Por favor no responda a este correo."
    )

    logo_html = get_logo_html()
    html_content = f"""<!DOCTYPE html>
<html lang="es">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"></head>
<body style="margin:0;padding:0;background-color:#f3f4f6;font-family:Arial,Helvetica,sans-serif;">
    <table width="100%" cellpadding="0" cellspacing="0" style="background-color:#f3f4f6;padding:30px 0;">
        <tr>
            <td align="center">
                <table width="600" cellpadding="0" cellspacing="0"
                       style="background-color:#ffffff;border-radius:10px;overflow:hidden;box-shadow:0 2px 8px rgba(0,0,0,0.08);max-width:600px;width:100%;">
                    <!-- Cabecera -->
                    <tr>
                        <td align="center" style="background-color:#1c3d73;padding:28px 40px;">
                            {logo_html}
                        </td>
                    </tr>
                    <!-- Banda de alerta -->
                    <tr>
                        <td style="background-color:#dc2626;padding:12px 40px;">
                            <p style="margin:0;color:#ffffff;font-size:13px;font-weight:700;text-transform:uppercase;letter-spacing:0.5px;">
                                ⚠ Institución Marcada como Inactiva
                            </p>
                        </td>
                    </tr>
                    <!-- Cuerpo -->
                    <tr>
                        <td style="padding:32px 40px;">
                            <h2 style="font-size:20px;font-weight:700;color:#1f2937;margin:0 0 20px 0;text-transform:uppercase;letter-spacing:0.5px;">
                                Aviso de Inactivación Institucional
                            </h2>
                            <p style="font-size:15px;color:#4b5563;margin:0 0 16px 0;line-height:1.6;">
                                Estimado/a <strong>{safe_name}</strong>,
                            </p>
                            <p style="font-size:15px;color:#4b5563;margin:0 0 16px 0;line-height:1.6;">
                                Le informamos que la institución <strong>{safe_institution}</strong>
                                (Código: <strong>{safe_code}</strong>) ha sido marcada como
                                <strong style="color:#dc2626;">INACTIVA</strong> en el Sistema SAGES.
                            </p>
                            <!-- Recuadro informativo -->
                            <div style="background-color:#fef2f2;border:1px solid #fecaca;border-radius:8px;padding:16px 20px;margin:20px 0;">
                                <p style="margin:0 0 8px 0;font-size:14px;font-weight:700;color:#991b1b;">
                                    ¿Qué significa esto para usted?
                                </p>
                                <ul style="margin:0;padding-left:20px;color:#7f1d1d;font-size:14px;line-height:1.8;">
                                    <li>Su cuenta permanece <strong>activa</strong>; puede iniciar sesión con normalidad.</li>
                                    <li>Mientras la institución esté inactiva, <strong>no podrá registrar nuevas solicitudes</strong> de formación.</li>
                                    <li>Las solicitudes en curso conservan su estado y seguimiento.</li>
                                    <li>Verá un aviso prominente en su panel de inicio.</li>
                                </ul>
                            </div>
                            <p style="font-size:15px;color:#4b5563;margin:0 0 24px 0;line-height:1.6;">
                                Si tiene alguna consulta o considera que se trata de un error, comuníquese con la
                                Coordinación UREE de CORPOELEC.
                            </p>
                            <hr style="border:0;border-top:1px solid #e5e7eb;margin:24px 0 20px 0;">
                            <p style="font-size:12px;color:#9ca3af;line-height:1.6;margin:0;">
                                * Este mensaje fue generado de forma automática por el sistema SAGES. No responda a este correo.
                            </p>
                        </td>
                    </tr>
                    <!-- Pie -->
                    <tr>
                        <td align="center" style="background-color:#f9fafb;padding:20px;font-size:11px;color:#9ca3af;border-top:1px solid #e5e7eb;">
                            &copy; {datetime.now().year} SAGES &mdash; CORPOELEC. Todos los derechos reservados.
                        </td>
                    </tr>
                </table>
            </td>
        </tr>
    </table>
</body>
</html>"""

    return dispatch_email(
        to_email,
        subject,
        html_content,
        text_content,
    )


def send_user_deactivation_email(to_email: str, full_name: str = "", username: str = "") -> bool:
    """
    Envía notificación institucional por correo al usuario cuando su cuenta individual
    es inactivada manualmente por un administrador (STAT-002).
    Se despacha de forma asíncrona mediante el ThreadPoolExecutor centralizado.
    """
    import html
    clean_to_email = to_email.strip().lower() if to_email else ""
    safe_name = html.escape(full_name).strip() if full_name else ""
    safe_username = html.escape(username).strip() if username else ""
    support_email = os.getenv('SUPPORT_EMAIL') or os.getenv('SMTP_USER') or os.getenv('EMAIL_USER') or 'soporte.sages@corpoelec.gob.ve'

    subject = "Desactivación de Cuenta de Usuario — SAGES CORPOELEC"

    greeting_text = f"Estimado/a {safe_name}," if safe_name else "Estimado/a usuario,"
    greeting_html = f"Estimado/a <strong>{safe_name}</strong>," if safe_name else "Estimado/a usuario,"

    user_info_text = f" (Identificador / Cédula: {safe_username})" if safe_username else ""
    user_info_html = f"""
    <div style="background-color: #f3f4f6; border-radius: 8px; padding: 15px; margin: 20px 0; text-align: left;">
        <p style="margin: 0 0 8px 0; font-size: 14px;"><strong>Identificador / Cédula:</strong> <span style="color: #1c3d73;">{safe_username}</span></p>
        <p style="margin: 0; font-size: 14px;"><strong>Estatus de la Cuenta:</strong> <span style="color: #dc2626; font-weight: 700;">Inactivo (Desactivado)</span></p>
    </div>
    """ if safe_username else """
    <div style="background-color: #f3f4f6; border-radius: 8px; padding: 15px; margin: 20px 0; text-align: left;">
        <p style="margin: 0; font-size: 14px;"><strong>Estatus de la Cuenta:</strong> <span style="color: #dc2626; font-weight: 700;">Inactivo (Desactivado)</span></p>
    </div>
    """

    text_content = (
        f"{greeting_text}\n\n"
        f"Le informamos que su cuenta de usuario{user_info_text} en el Sistema Automatizado de Gestión para la Eficiencia Social (SAGES) de CORPOELEC ha sido desactivada por la administración.\n\n"
        f"A partir de este momento, sus credenciales no permitirán el inicio de sesión en la plataforma mientras la cuenta permanezca en este estatus.\n\n"
        f"Si considera que esto se debe a un error administrativo o requiere la reactivación de su perfil, por favor comuníquese con el canal de soporte técnico a través del correo: {support_email} o acuda a la Coordinación de Uso Racional y Eficiente de la Energía (UREE) de CORPOELEC.\n\n"
        f"Atentamente,\n"
        f"Coordinación de Uso Racional y Eficiente de la Energía (UREE)\n"
        f"CORPOELEC — SAGES\n"
    )

    logo_html = get_logo_html()
    html_content = f"""<!DOCTYPE html>
    <html lang="es">
    <head><meta charset="UTF-8"><title>{subject}</title></head>
    <body style="margin: 0; padding: 0; font-family: Arial, sans-serif; background-color: #f9fafb; color: #1f2937;">
        <table align="center" border="0" cellpadding="0" cellspacing="0" width="100%" style="max-width: 600px; margin: 20px auto; background-color: #ffffff; border-radius: 16px; box-shadow: 0 4px 12px rgba(0, 0, 0, 0.05); border: 1px solid #e5e7eb; overflow: hidden;">
            <tr><td style="height: 6px; background: linear-gradient(90deg, #dc2626 0%, #f97316 100%);"></td></tr>
            <tr>
                <td align="center" style="padding: 40px 20px 20px 20px;">
                    {logo_html}
                    <h1 style="font-size: 15px; color: #4b5563; margin: 0 0 25px 0; line-height: 1.5;">Sistema de Gestión de Solicitudes de Formación</h1>
                </td>
            </tr>
            <tr>
                <td align="center" style="padding: 0 40px;">
                    <h2 style="font-size: 22px; font-weight: 700; color: #dc2626; margin: 10px 0 20px 0; text-transform: uppercase; letter-spacing: 0.5px;">CUENTA DE USUARIO DESACTIVADA</h2>
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 15px 0; line-height: 1.6; text-align: left;">
                        {greeting_html} le informamos que su cuenta de acceso individual en el <strong>Sistema SAGES</strong> de CORPOELEC ha sido desactivada por la administración central.
                    </p>
                    {user_info_html}
                    <p style="font-size: 15px; color: #4b5563; margin: 0 0 15px 0; line-height: 1.6; text-align: left;">
                        A partir de este momento, sus credenciales no permitirán el inicio de sesión en la plataforma mientras la cuenta permanezca en este estatus.
                    </p>
                    <div style="background-color: #fef2f2; border: 1px solid #fecaca; border-radius: 8px; padding: 16px 20px; margin: 20px 0; text-align: left;">
                        <p style="margin: 0 0 8px 0; font-size: 14px; font-weight: 700; color: #991b1b;">
                            ¿Necesita ayuda o reactivar su acceso?
                        </p>
                        <p style="margin: 0; font-size: 13px; color: #7f1d1d; line-height: 1.5;">
                            Si considera que esto corresponde a un error o necesita reactivar su perfil, puede comunicarse con el canal oficial de soporte técnico escribiendo a:
                            <br>
                            <a href="mailto:{support_email}" style="color: #b91c1c; font-weight: 700; text-decoration: underline;">{support_email}</a>
                            <br><br>
                            O acudir directamente a la <strong>Coordinación de Uso Racional y Eficiente de la Energía (UREE)</strong> de CORPOELEC en su jurisdicción.
                        </p>
                    </div>
                </td>
            </tr>
            <tr>
                <td align="center" style="padding: 30px 40px 40px 40px;">
                    <hr style="border: 0; border-top: 1px solid #e5e7eb; margin-bottom: 25px;">
                    <p style="font-size: 12px; color: #9ca3af; line-height: 1.6; margin: 0; text-align: justify;">
                        * Por favor, no responda a este correo automatizado. Para consultas institucionales diríjase a los canales oficiales autorizados de CORPOELEC UREE.
                    </p>
                </td>
            </tr>
            <tr>
                <td align="center" style="background-color: #f9fafb; padding: 20px; font-size: 11px; color: #9ca3af; border-top: 1px solid #e5e7eb;">
                    &copy; {datetime.now().year} SAGES &mdash; CORPOELEC. Todos los derechos reservados.
                </td>
            </tr>
        </table>
    </body>
    </html>
    """

    return dispatch_email(
        clean_to_email,
        subject,
        html_content,
        text_content,
    )


