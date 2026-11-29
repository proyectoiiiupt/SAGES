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
            if not (current_user and getattr(current_user, 'is_authenticated', False)):
                return None
            if getattr(current_user, 'roles_assoc', None):
                return current_user.roles_assoc[0].role.name
            return 'applicant'
        return dict(user_role=get_user_role(), current_year=datetime.now().year)

    # Registro del blueprint de Instituciones
    from app.institutions import institutions_bp
    app.register_blueprint(institutions_bp, url_prefix='/institutions')

    # Registro del blueprint del sprint de Usuarios
    from app.users import users_bp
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
        from app.auth.services import build_rate_limit_response
        return build_rate_limit_response()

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

    # Aliases de retrocompatibilidad en raíz para las rutas de recuperación que residen en auth_bp
    from app.auth.routes import verify_code as _auth_verify_code, new_password as _auth_new_password
    app.add_url_rule('/verify-code', endpoint='verify_code', view_func=_auth_verify_code, methods=['GET', 'POST'])
    app.add_url_rule('/new-password', endpoint='new_password', view_func=_auth_new_password, methods=['GET', 'POST'])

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