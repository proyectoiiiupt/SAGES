from datetime import datetime, timezone
from flask import Flask, redirect, url_for, request, flash, render_template, session, jsonify, g
from flask_limiter.errors import RateLimitExceeded
from app.config import Config
from app.extensions import db, migrate, login_manager, csrf, limiter, bcrypt
from app.binnacle.services import BinnacleService
from app.binnacle.types import AuditAction, AuditStatus, AuditModule

def create_app(config_class=Config) -> Flask:

    app = Flask(__name__)
    app.config.from_object(config_class)

    db.init_app(app)
    migrate.init_app(app, db)
    login_manager.init_app(app)
    csrf.init_app(app)          # Activa protección CSRF global; exige X-CSRFToken en POSTs
    limiter.init_app(app)       # Activa Rate Limiting global
    bcrypt.init_app(app)        # Activa hashing seguro de contraseñas con Flask-Bcrypt


    with app.app_context():
        from app import models
        from app.binnacle.listeners import register_audit_listeners
        register_audit_listeners(db)

    @login_manager.user_loader
    def load_user(user_id):
        from app.models.user_model import User
        from app.models.status_model import Status
        from app.models.role_user_model import RoleUser
        from app.models.role_model import Role
        from app.models.permission_role_model import PermissionRole
        from app.models.person_model import Person
        from app.models.institutional_staff_model import InstitutionalStaff
        from app.models.company_staff_model import CompanyStaff
        from app.models.place_model import Place
        from app.models.parish_model import Parish
        from app.models.municipality_model import Municipality
        from sqlalchemy.orm import joinedload, selectinload
        try:
            uid = int(user_id)
        except (ValueError, TypeError):
            return None
        return db.session.get(
            User,
            uid,
            options=[
                joinedload(User.status),
                joinedload(User.roles_assoc).joinedload(RoleUser.role).joinedload(Role.permissions_assoc).joinedload(PermissionRole.permission),
                joinedload(User.person).selectinload(Person.institutional_staff).joinedload(InstitutionalStaff.position),
                joinedload(User.person).selectinload(Person.institutional_staff).joinedload(InstitutionalStaff.institution),
                joinedload(User.person).selectinload(Person.company_staff).joinedload(CompanyStaff.place).joinedload(Place.parish).joinedload(Parish.municipality).joinedload(Municipality.state)
            ]
        )

    from app.auth import auth_bp
    app.register_blueprint(auth_bp, url_prefix='/auth')

    @app.context_processor
    def inject_user_role():
        from flask_login import current_user
        def get_user_role():
            if current_user and getattr(current_user, 'is_authenticated', False) and getattr(current_user, 'roles_assoc', None):
                return current_user.roles_assoc[0].role.name
            return 'applicant'
        return dict(user_role=get_user_role(), current_year=datetime.now().year)

    # Registro del blueprint de Instituciones
    from app.institutions import institutions_bp
    app.register_blueprint(institutions_bp, url_prefix='/institutions')

    # Registro del blueprint del sprint de Usuarios
    from app.users.routes import users_bp
    app.register_blueprint(users_bp, url_prefix='/users')

    # Registro del blueprint de Pre Registro
    from app.pre_registration import pre_registration_bp
    app.register_blueprint(pre_registration_bp, url_prefix='/pre-registration')

    # Registro del blueprint de Notificaciones
    from app.notifications import notifications_bp
    app.register_blueprint(notifications_bp)

    # Registro del blueprint del Dashboard (Panel Administrativo)
    from app.dashboard import dashboard_bp
    app.register_blueprint(dashboard_bp, url_prefix='/dashboard')

    # Registro del blueprint de Formación (Módulos Rectores y Temas)
    from app.trainings import trainings_bp
    app.register_blueprint(trainings_bp, url_prefix='/training')
    
    # Registro del blueprint de Auditoría / Bitácora
    from app.binnacle.routes import binnacle_bp
    app.register_blueprint(binnacle_bp, url_prefix='/binnacle')

    # Registro del blueprint de Solicitudes (UREE)
    from app.requests import requests_bp
    app.register_blueprint(requests_bp, url_prefix='/requests')

    # Registro del blueprint de Analítica y Estadísticas
    from app.analytics import analytics_bp
    app.register_blueprint(analytics_bp, url_prefix='/analytics')

    # Registro del blueprint de Configuraciones
    from app.configurations import configurations_bp
    app.register_blueprint(configurations_bp, url_prefix='/configurations')

    @app.route('/')
    def index():
        return render_template('public/index.html')

    from flask_login import login_required, current_user
    from app.decorators import check_permissions, role_required

    @app.route('/home/super_admin')
    @login_required
    @role_required('super_admin')
    @check_permissions('view_home')
    def home_super_admin():
        return render_template('home.html')

    @app.route('/home/state_admin')
    @login_required
    @role_required('state_admin')
    @check_permissions('view_home')
    def home_state_admin():
        return render_template('home.html')

    @app.route('/home/applicant')
    @login_required
    @role_required('applicant')
    @check_permissions('view_home')
    def home_applicant():
        from app.models.user_model import User as _User
        institution_active = True
        try:
            _u = _User.query.get(current_user.id)
            if _u and _u.person and _u.person.institutional_staff:
                _inst = _u.person.institutional_staff[0].institution
                if _inst and _inst.status:
                    institution_active = (_inst.status.status_code != 'STAT-002')
        except Exception:
            pass
        return render_template('home.html', institution_active=institution_active)


    
    @app.errorhandler(RateLimitExceeded)
    def handle_rate_limit(e):
        if request.is_json or (request.accept_mimetypes.accept_json and not request.accept_mimetypes.accept_html):
            return jsonify({"error": "Demasiados intentos. Intente más tarde."}), 429
        flash("Demasiados intentos. Por favor espere antes de continuar.", 'danger')
        return render_template('auth/login.html'), 429

    from flask_wtf.csrf import CSRFError
    @app.errorhandler(CSRFError)
    def handle_csrf_error(e):
        if (request.is_json or 
            request.headers.get('X-Requested-With') == 'XMLHttpRequest' or 
            (request.accept_mimetypes.accept_json and not request.accept_mimetypes.accept_html)):
            return jsonify({
                "success": False,
                "message": "Token de seguridad (CSRF) inválido o expirado. Por favor recargue la página."
            }), 400
        flash("La sesión de seguridad o el token ha expirado. Por favor, intente de nuevo.", "warning")
        return redirect(request.referrer or url_for('auth.login'))

    @app.route('/verify-code', methods=['GET', 'POST'])
    @limiter.limit("10 per 5 minutes", methods=["POST"])
    def verify_code():
        # Si el código ya fue verificado con éxito, evitar volver atrás; avanzar a nueva contraseña
        if session.get('pw_reset_verified'):
            return redirect(url_for('new_password'))

        import re
        import time
        # Recibe 'email' desde la sesión y un código por POST; valida expiración
        email = session.get('pw_reset_pending_email', '').strip()
        
        if request.method == 'GET' and not email:
            # Evitar duplicar alertas si ya viene un mensaje neutro desde /auth/password
            if not session.get('_flashes'):
                flash('No hay un proceso de recuperación activo.', 'warning')
            return redirect(url_for('auth.password'))
            
        initiated_at = session.get('pw_reset_initiated_at', 0)
        if time.time() - initiated_at > 600:  # 10 minutos máximo
            session.clear()
            flash('La sesión de recuperación ha expirado. Inicie el proceso de nuevo.', 'danger')
            return redirect(url_for('auth.password'))

        EMAIL_RE = re.compile(r'^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$')
        if not email or not EMAIL_RE.match(email):
            flash('Sesión de recuperación inválida o expirada.', 'danger')
            return redirect(url_for('auth.password'))

        # Import local to avoid circular imports at app import time
        from app.auth.token_store import validate_token_attempt

        if request.method == 'POST':
            entered_code = request.form.get('code')
            status = validate_token_attempt(email, entered_code)

            if status == 'VALID':
                # El token ya fue consumido de forma atómica en validate_token_attempt

                BinnacleService.log_security_event(
                    action_type=AuditAction.CODIGO_VERIFICADO_EXITOSO.value,
                    description='Código de recuperación verificado con éxito',
                    user_identifier=email,
                    status=AuditStatus.COMPLETADO.value
                )

                # Prevenir Session Fixation regenerando la sesión antes de elevar privilegios
                old_email = email
                session.clear()

                # Guardar estado en sesión
                session['pw_reset_email']     = old_email
                session['pw_reset_verified']  = True
                from app.models.person_model import Person
                _p = Person.query.filter_by(email=old_email).first()
                if _p and _p.user:
                    session['pw_reset_user_id'] = _p.user.id
                session['_fresh']             = True
                session.modified = True

                flash('Código verificado exitosamente. Ingrese su nueva contraseña.', 'success')
                return redirect(url_for('new_password'))
            elif status == 'BLOCKED':
                BinnacleService.log_security_event(
                    action_type=AuditAction.CODIGO_VERIFICADO_FALLIDO.value,
                    description='Fallo al verificar código de recuperación (bloqueado por demasiados intentos)',
                    user_identifier=email,
                    status=AuditStatus.FALLIDO.value
                )
                flash('Demasiados intentos incorrectos. El código ha sido invalidado. Solicite un reenvío.', 'danger')
            elif status == 'EXPIRED':
                BinnacleService.log_security_event(
                    action_type=AuditAction.CODIGO_VERIFICADO_FALLIDO.value,
                    description='Fallo al verificar código de recuperación (token expirado)',
                    user_identifier=email,
                    status=AuditStatus.FALLIDO.value
                )
                flash('El código ha expirado (validez de 5 min). Solicite un reenvío.', 'warning')
            else:
                BinnacleService.log_security_event(
                    action_type=AuditAction.CODIGO_VERIFICADO_FALLIDO.value,
                    description='Fallo al verificar código de recuperación (código incorrecto)',
                    user_identifier=email,
                    status=AuditStatus.FALLIDO.value
                )
                flash('El código es incorrecto. Verifique e intente nuevamente.', 'danger')

        from app.auth.token_store import get_remaining_seconds
        remaining = get_remaining_seconds(email) if email else 0
        
        if request.method == 'GET' and remaining == 0:
            flash('Tu código ha expirado o no existe. Solicita un reenvío.', 'warning')
        
        # Enmascarar correo para privacidad
        masked_email = ""
        if email and "@" in email:
            parts = email.split("@")
            username = parts[0]
            domain = parts[1]
            if len(username) > 2:
                masked_username = username[0] + "*" * (len(username) - 2) + username[-1]
            else:
                masked_username = "*" * len(username)
            masked_email = f"{masked_username}@{domain}"
            
        from markupsafe import escape
        safe_masked_email = str(escape(masked_email))
            
        return render_template('auth/verify_code.html', email=safe_masked_email, remaining=remaining)

    def _get_new_password_user_id():
        from flask_login import current_user
        if current_user and current_user.is_authenticated:
            return str(current_user.id)
        uid = session.get('pw_reset_user_id')
        if uid:
            return str(uid)
        email = session.get('pw_reset_email') or session.get('pw_reset_pending_email')
        if email:
            from app.models.person_model import Person
            p = Person.query.filter_by(email=email).first()
            if p and p.user:
                session['pw_reset_user_id'] = p.user.id
                return str(p.user.id)
        from flask_limiter.util import get_remote_address
        return get_remote_address()

    @app.route('/new-password', methods=['GET', 'POST'])
    @app.route('/auth/new-password', methods=['GET', 'POST'])
    @limiter.limit("5 per 10 minutes", methods=["POST"], key_func=_get_new_password_user_id)
    def new_password():
        # Verificar estado en sesión
        if not session.get('pw_reset_verified'):
            flash('Debe verificar su código antes de cambiar la contraseña.', 'danger')
            return redirect(url_for('auth.password'))

        email = session.get('pw_reset_email')
        if not email:
            flash('Sesión de recuperación inválida.', 'danger')
            return redirect(url_for('auth.password'))

        from app.models.person_model import Person
        from app.auth.services import is_user_active
        import re

        person = Person.query.filter_by(email=email).first()
        if not person or not is_user_active(person.user):
            session.pop('pw_reset_verified', None)
            session.pop('pw_reset_email', None)
            session.pop('pw_reset_user_id', None)
            flash('La cuenta asociada no se encuentra activa. Comuníquese con la administración.', 'danger')
            return redirect(url_for('auth.login'))

        if request.method == 'POST':
            password = request.form.get('password')
            password2 = request.form.get('password2')
            if not password or password != password2:
                flash('Las contraseñas no coinciden o están vacías.', 'danger')
                return render_template('auth/new_password.html')
                
            if len(password) > 128:
                flash('La contraseña no puede exceder 128 caracteres.', 'danger')
                return render_template('auth/new_password.html')

            pattern = re.compile(r'^(?=.*[A-Z])(?=.*[0-9])(?=.*[$@.!%*?&]).{8,128}$')
            if not pattern.match(password):
                flash('La contraseña no cumple los requisitos de seguridad.', 'danger')
                return render_template('auth/new_password.html')

            user = person.user
            from app.utils.password_utils import change_user_password
            change_user_password(user, password)

            BinnacleService.log_security_event(
                action_type=AuditAction.CAMBIO_CONTRASENA_RECUPERACION.value,
                description='Contraseña cambiada exitosamente vía recuperación OTP',
                user=user,
                status=AuditStatus.COMPLETADO.value
            )

            # Limpiar sesión
            session.pop('pw_reset_verified', None)
            session.pop('pw_reset_email', None)
            session.pop('pw_reset_user_id', None)

            flash('Contraseña actualizada. Inicia sesión con tu nueva contraseña.', 'success')
            return redirect(url_for('auth.login'))

        return render_template('auth/new_password.html')

    def _is_api_request() -> bool:
        return (
            request.is_json
            or request.headers.get('X-Requested-With') == 'XMLHttpRequest'
            or request.path.startswith('/api/')
            or '/api/' in request.path
            or (request.accept_mimetypes.accept_json and not request.accept_mimetypes.accept_html)
        )

    def _delete_auth_cookies(response) -> None:
        cookie_path = app.config.get('REMEMBER_COOKIE_PATH', '/')
        cookie_domain = app.config.get('REMEMBER_COOKIE_DOMAIN')
        response.delete_cookie(
            app.config.get('REMEMBER_COOKIE_NAME', 'remember_token'),
            path=cookie_path,
            domain=cookie_domain
        )
        response.delete_cookie(
            'sages_session_token',
            path=cookie_path,
            domain=cookie_domain
        )

    def _force_logout_response(msg: str, flash_category: str, log_description: str, user_real, extra_json: dict | None = None):
        """
        Ejecuta el cierre forzado de sesión: registra en bitácora, limpia la sesión Flask
        antes de logout_user() (para que Flask-Login marque _remember='clear'),
        elimina cookies persistentes y responde JSON 401 (APIs) o redirección a login (HTML).
        """
        from flask_login import logout_user

        try:
            BinnacleService.log_security_event(
                action_type=AuditAction.LOGOUT.value,
                description=log_description,
                user=user_real,
                status=AuditStatus.COMPLETADO.value
            )
        except Exception:
            pass

        session.clear()
        logout_user()

        # En POST /auth/login, limpiar la sesión obsoleta y permitir que el nuevo intento de login continúe
        if request.endpoint == 'auth.login' and request.method == 'POST':
            g._clear_auth_cookies = True
            return None

        flash(msg, flash_category)

        if _is_api_request():
            payload = {
                "error": msg,
                "session_expired": True
            }
            if extra_json:
                payload.update(extra_json)
            resp = jsonify(payload)
            resp.status_code = 401
            _delete_auth_cookies(resp)
            return resp

        # En GET /auth/login, evitar redirección en bucle; limpiar cookies en after_request y mostrar el mensaje flash
        if request.endpoint == 'auth.login':
            g._clear_auth_cookies = True
            return None

        response = redirect(url_for('auth.login'))
        _delete_auth_cookies(response)
        return response

    @app.before_request
    def validate_single_active_session():
        """
        Garantiza el cierre forzado de cuentas inactivas (US-16) y que solo exista
        1 sesión activa por cuenta (Single Active Session).
        Si la cuenta fue desactivada, no hay token activo en el servidor o se detecta
        un inicio de sesión concurrente, la sesión es invalidada y cerrada de forma segura.
        """
        if request.path.startswith('/static/'):
            return

        if request.endpoint == 'auth.logout':
            return

        from flask_login import current_user
        # Evaluar is_anonymous antes que is_authenticated permite detectar usuarios
        # cargados desde sesión o remember_token cuya propiedad is_active sea False (STAT-002).
        if current_user.is_anonymous or getattr(current_user, 'id', None) is None:
            return

        user_real = None
        try:
            user_real = current_user._get_current_object()
        except Exception:
            pass

        # 1. Si el usuario fue desactivado por un administrador (STAT-002 u otro estado != STAT-001), expulsar inmediatamente
        if not current_user.is_active:
            from app.auth.session_store import clear_active_session
            try:
                clear_active_session(current_user.id)
            except Exception:
                pass

            return _force_logout_response(
                msg='Su cuenta ha sido desactivada por un administrador. Comuníquese con la Gerencia.',
                flash_category='danger',
                log_description='Sesión cerrada automáticamente: cuenta de usuario inactiva o desactivada por un administrador',
                user_real=user_real,
                extra_json={"account_inactive": True}
            )

        from app.auth.session_store import get_active_session
        active_token = get_active_session(current_user.id)
        # Recuperar token desde session de Flask o desde la cookie persistente de Recordarme
        client_token = session.get('session_token') or request.cookies.get('sages_session_token')

        # 2. Si no existe sesión activa registrada en el servidor (ej. revocación o expiración), cerrar sesión (fail-closed)
        if active_token is None:
            return _force_logout_response(
                msg='Tu sesión ha expirado o fue cerrada. Por favor, inicia sesión nuevamente.',
                flash_category='warning',
                log_description='Sesión cerrada automáticamente por ausencia o revocación del token de sesión activa en el servidor',
                user_real=user_real
            )

        # 3. Si el token del cliente no coincide con la sesión activa en el servidor (sesión concurrente):
        if not client_token or client_token != active_token:
            return _force_logout_response(
                msg='Tu sesión ha sido cerrada debido a que se inició sesión en otro dispositivo o navegador.',
                flash_category='warning',
                log_description='Sesión cerrada automáticamente por detección de inicio de sesión concurrente en otro dispositivo',
                user_real=user_real
            )

        # 4. Si se autenticó por 'Recordarme' y la sesión de 30 min expiró, restaurar en session
        now_ts = datetime.now(timezone.utc).timestamp()
        if not session.get('session_token') and client_token:
            session.permanent = True
            session['session_token'] = client_token
            session['last_activity'] = now_ts

        # 5. Control de inactividad (CU-03 Alt 02 — 30 min) para sesiones estándar (sin Recordarme).
        # El polling pasivo de notificaciones no debe reiniciar el reloj de inactividad del usuario.
        is_remembered_session = bool(request.cookies.get('sages_session_token'))
        is_passive_polling = request.endpoint in {'notifications.api_unread_count'}

        if not is_remembered_session:
            last_activity = session.get('last_activity')
            idle_limit = app.permanent_session_lifetime.total_seconds()
            if last_activity is not None and (now_ts - float(last_activity)) > idle_limit:
                from app.auth.session_store import clear_active_session
                try:
                    clear_active_session(current_user.id, client_token)
                except Exception:
                    pass

                return _force_logout_response(
                    msg='Tu sesión ha expirado por inactividad. Por favor, inicia sesión nuevamente.',
                    flash_category='warning',
                    log_description='Sesión cerrada automáticamente por inactividad (30 minutos)',
                    user_real=user_real
                )

        if not is_passive_polling or 'last_activity' not in session:
            session['last_activity'] = now_ts

    @app.after_request
    def add_security_headers(response):
        """
        Añadir cabeceras de seguridad y prevenir almacenamiento en caché de vistas dinámicas y autenticadas.
        """
        if getattr(g, '_clear_auth_cookies', False):
            from flask_login import current_user
            if not current_user.is_authenticated:
                _delete_auth_cookies(response)

        # Recursos estáticos: permitir caché del navegador para optimizar rendimiento
        if request.path.startswith('/static/'):
            response.headers["Cache-Control"] = "public, max-age=3600"
        else:
            # Vistas dinámicas, autenticadas y flujos de seguridad: directivas estrictas de no-store según OWASP
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"

        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline'; "
            "frame-src 'self'; "
            "connect-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: cid:; "
            "font-src 'self'; "
            "frame-ancestors 'self';"
        )
        return response
    return app