"""
Rutas del Módulo de Dashboard (Panel Administrativo)
Controla la visualización de los indicadores y métricas del sistema.
"""
from flask import render_template, flash, current_app, request
from flask_login import login_required, current_user
from flask_limiter.errors import RateLimitExceeded
from app.dashboard import dashboard_bp
from app.dashboard.services import get_dashboard_indicators, get_audit_logs
from app.decorators import role_required, check_permissions
from flask import jsonify
from datetime import datetime, timedelta
from sqlalchemy import func
from app import db
from app.extensions import limiter
from app.models import Request, Training


@dashboard_bp.errorhandler(RateLimitExceeded)
def handle_dashboard_rate_limit(e):
    """
    Retorna JSON HTTP 429 en endpoints API (/dashboard/api/*) o peticiones AJAX/JSON,
    y renderiza la vista HTML con mensaje flash (HTTP 429) en vistas de navegador sin
    bucle de redirección ni consultas adicionales a base de datos.
    """
    msg = 'Demasiadas consultas al panel administrativo. Espere un minuto.'
    wants_json = (
        request.path.startswith('/dashboard/api/')
        or request.is_json
        or request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or (request.accept_mimetypes.accept_json and not request.accept_mimetypes.accept_html)
    )
    if wants_json:
        return jsonify({
            'success': False,
            'error': msg,
            'message': msg
        }), 429

    flash(msg, 'warning')
    return render_template('dashboard/dashboard.html', metrics={
        'total_requests': 0,
        'active_users': 0,
        'resolution_rate': 0,
        'pending_requests': 0,
        'attended_requests': 0,
        'in_process_requests': 0,
        'planned_requests': 0,
        'jurisdiction_label': "Panel Administrativo",
        'is_super_admin': False,
        'user_state': None,
        'jurisdiction_summary': []
    }, logs=[]), 429


@dashboard_bp.route('/', methods=['GET'], strict_slashes=False)
@dashboard_bp.route('', methods=['GET'], strict_slashes=False)
@login_required
@role_required('super_admin')
@check_permissions('view_admin_panel')
@limiter.limit("60 per minute", key_func=lambda: str(current_user.id))
def index():
    """
    Vista principal del Panel Administrativo (Dashboard).
    Muestra los indicadores superiores automatizados y métricas por jurisdicción.
    """
    try:
        metrics = get_dashboard_indicators(current_user)
        recent_logs = get_audit_logs(limit=6)
        
        return render_template('dashboard/dashboard.html', metrics=metrics, logs=recent_logs)
    except Exception as e:
        current_app.logger.error("Error al cargar el dashboard", exc_info=True)
        flash("Ocurrió un error al calcular los indicadores del panel.", "danger")
        return render_template('dashboard/dashboard.html', metrics={
            'total_requests': 0,
            'active_users': 0,
            'resolution_rate': 0,
            'pending_requests': 0,
            'attended_requests': 0,
            'in_process_requests': 0,
            'planned_requests': 0,
            'jurisdiction_label': "Panel Administrativo",
            'is_super_admin': False,
            'user_state': None,
            'jurisdiction_summary': []
        }, logs=[])


@dashboard_bp.route('/registro-auditoria', methods=['GET'])
@login_required
@role_required('super_admin')
@check_permissions('view_admin_panel')
@limiter.limit("60 per minute", key_func=lambda: str(current_user.id))
def audit_view():
    """
    Vista ampliada de la tabla de bitácora/auditoría (US-25-binnacle-table).
    """
    from math import ceil
    from app.binnacle.types import AuditModule, AuditAction, MODULE_ACTIONS_MAP
    from app.models.binnacle_model import Binnacle
    from app.utils.timezone import get_caracas_today
    logs = get_audit_logs(limit=15)
    try:
        total_logs = Binnacle.query.count()
    except Exception:
        current_app.logger.exception("Error al contar registros de bitácora para paginación inicial")
        total_logs = len(logs)
    initial_pagination = {
        'total': total_logs,
        'pages': ceil(total_logs / 15) if total_logs > 0 else 0,
        'current_page': 1,
        'item_count': len(logs),
    }
    audit_modules = [m.value for m in AuditModule if m != AuditModule.SERVICES]
    audit_actions = [a.value for a in AuditAction]
    return render_template(
        'dashboard/audit_log.html',
        logs=logs,
        initial_pagination=initial_pagination,
        audit_modules=audit_modules,
        audit_actions=audit_actions,
        module_actions_map=MODULE_ACTIONS_MAP,
        max_date=get_caracas_today().isoformat(),
    )

# ─────────────────────────────────────────────────────────────
# BLOQUE MAPA GEOGRÁFICO NACIONAL (Exclusivo super_admin)
# ─────────────────────────────────────────────────────────────

from app.dashboard.services import (
    get_map_states_distribution,
    get_state_demand_details
)


@dashboard_bp.route('/api/map/states', methods=['GET'])
@login_required
@role_required('super_admin')
@check_permissions('view_admin_panel')
@limiter.limit("60 per minute", key_func=lambda: str(current_user.id))
def api_map_states():
    """
    Endpoint JSON con la distribución nacional coroplética de los 26 estados.
    """
    try:
        data = get_map_states_distribution()
        return jsonify({
            'success': True,
            'states': data['states'],
            'summary': data['summary']
        })
    except Exception:
        current_app.logger.exception("Error al obtener distribución de estados para el mapa")
        return jsonify({
            'success': False,
            'error': 'Ocurrió un error interno al cargar los datos del mapa.'
        }), 500


@dashboard_bp.route('/api/map/state-details/<int:state_id>', methods=['GET'])
@login_required
@role_required('super_admin')
@check_permissions('view_admin_panel')
@limiter.limit("60 per minute", key_func=lambda: str(current_user.id))
def api_map_state_details(state_id):
    """
    Endpoint JSON con el detalle de demanda, top formaciones y solicitudes
    recientes para el estado seleccionado en el mapa nacional.
    """
    try:
        details = get_state_demand_details(state_id)
        if not details:
            return jsonify({
                'success': False,
                'error': f"Estado con ID {state_id} no encontrado"
            }), 404
            
        return jsonify({
            'success': True,
            'data': details
        })
    except Exception:
        current_app.logger.exception(f"Error al obtener detalle de demanda para state_id={state_id}")
        return jsonify({
            'success': False,
            'error': 'Ocurrió un error interno al cargar el detalle del estado.'
        }), 500


@dashboard_bp.route('/mapa', methods=['GET'])
@login_required
@role_required('super_admin')
@check_permissions('view_admin_panel')
@limiter.limit("60 per minute", key_func=lambda: str(current_user.id))
def map_fullscreen_view():
    """
    Vista ampliada del Mapa Geográfico Nacional (layout 70% mapa / 30% panel).
    """
    return render_template('dashboard/map_view.html')
