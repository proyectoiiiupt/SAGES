from datetime import datetime
from flask import Blueprint, jsonify, render_template, request
from flask_login import login_required, current_user
from sqlalchemy import and_, or_
from sqlalchemy.orm import joinedload
from app.extensions import limiter
from app.decorators import role_required, check_permissions
from app.models.binnacle_model import Binnacle 
from app.models.person_model import Person
from app.models.user_model import User
from app.binnacle.types import AuditModule, AuditAction, MODULE_ACTIONS_MAP
from app.utils.timezone import to_caracas_time, caracas_date_range_to_utc, get_caracas_today

binnacle_bp = Blueprint('binnacle', __name__, url_prefix='/binnacle')

_STATUS_DISPLAY_MAP = {
    'EXITOSO': 'Completado',
    'COMPLETADO': 'Completado',
    'MODIFICADO': 'Modificado',
    'RECIBIDO': 'Recibido',
    'EN_PROCESO': 'En Proceso',
    'EN PROCESO': 'En Proceso',
    'RECHAZADO': 'Rechazado',
    'FALLIDO': 'Fallido',
}


def _format_audit_status(raw_status: str, action_type: str) -> str:
    """Normaliza el estatus almacenado en bitácora a etiqueta legible para los badges."""
    if "FALLIDO" in (action_type or "").upper():
        return "Fallido"
    if not raw_status:
        return "Completado"
    return _STATUS_DISPLAY_MAP.get(raw_status.strip().upper(), raw_status)


def _resolve_log_user(log_entry) -> str:
    """Devuelve el nombre del usuario asociado o user_identifier como respaldo."""
    if log_entry.user:
        full_name = getattr(log_entry.user, 'full_name', None)
        if full_name:
            return full_name
    return log_entry.user_identifier or "No registrado"


def _apply_audit_filters(query, fecha_desde, fecha_hasta, modulo, accion, usuario, estatus):
    """Aplica filtros compartidos para consulta paginada y exportación CSV."""
    start_utc, end_utc = caracas_date_range_to_utc(fecha_desde, fecha_hasta)
    if start_utc:
        query = query.filter(Binnacle.created_at >= start_utc)
    if end_utc:
        query = query.filter(Binnacle.created_at <= end_utc)
    if modulo:
        query = query.filter(Binnacle.module == modulo)
    if accion:
        query = query.filter(Binnacle.action_type == accion)
    if usuario and usuario.strip():
        term = f"%{usuario.strip()}%"
        query = (
            query.outerjoin(Binnacle.user)
            .outerjoin(User.person)
            .filter(
                or_(
                    Person.first_name.ilike(term),
                    Person.last_name.ilike(term),
                    (Person.first_name + ' ' + Person.last_name).ilike(term),
                    Person.identification_number.ilike(term),
                    User.user_name.ilike(term),
                    Binnacle.user_identifier.ilike(term),
                )
            )
        )
    if estatus:
        est_norm = estatus.strip().upper()
        if est_norm == "FALLIDO":
            query = query.filter(
                or_(Binnacle.status.ilike("FALLIDO"), Binnacle.action_type.ilike("%FALLIDO%"))
            )
        elif est_norm == "COMPLETADO":
            query = query.filter(
                and_(
                    ~Binnacle.action_type.ilike("%FALLIDO%"),
                    or_(
                        Binnacle.status.ilike("COMPLETADO"),
                        Binnacle.status.ilike("EXITOSO"),
                        Binnacle.status.is_(None),
                    ),
                )
            )
        elif est_norm in ("EN PROCESO", "EN_PROCESO"):
            query = query.filter(
                or_(Binnacle.status.ilike("EN_PROCESO"), Binnacle.status.ilike("En Proceso"))
            )
        else:
            query = query.filter(Binnacle.status.ilike(estatus.strip()))
    return query

# --- RUTA PARA MOSTRAR LA PANTALLA ---
@binnacle_bp.route('/', methods=['GET'])
@login_required
@role_required('super_admin')
@check_permissions('view_admin_panel')
@limiter.limit("60 per minute", key_func=lambda: str(current_user.id))
def index():
    registros = (
        Binnacle.query
        .options(joinedload(Binnacle.user).joinedload(User.person))
        .order_by(Binnacle.created_at.desc())
        .limit(20)
        .all()
    )
    
    logs_formateados = []
    for r in registros:
        dt_vzla = to_caracas_time(r.created_at)
        logs_formateados.append({
            "id": r.id,
            "date": dt_vzla.strftime("%d/%m/%Y %I:%M %p") if dt_vzla else "",
            "user": _resolve_log_user(r),
            "module": r.module,
            "action": r.action_type,
            "desc": r.description[:45] + "..." if r.description else "",
            "status": "Fallido" if "FALLIDO" in (r.action_type or "").upper() else "Completado"
        })
        
    audit_modules = [m.value for m in AuditModule if m != AuditModule.SERVICES]
    audit_actions = [a.value for a in AuditAction]

    return render_template(
        'dashboard/audit_log.html',
        logs=logs_formateados,
        audit_modules=audit_modules,
        audit_actions=audit_actions,
        module_actions_map=MODULE_ACTIONS_MAP,
        max_date=get_caracas_today().isoformat(),
    )

# --- RUTA DEL MODAL FORENSE ---
@binnacle_bp.route('/api/logs/<int:log_id>', methods=['GET'])
@login_required
@role_required('super_admin')
@check_permissions('view_admin_panel')
@limiter.limit("60 per minute", key_func=lambda: str(current_user.id))
def get_log_details(log_id):
    log = Binnacle.query.get(log_id)
    
    if not log:
        return jsonify({"success": False, "message": "Registro no encontrado."}), 404

    dt_vzla = to_caracas_time(log.created_at)
    fecha_form = dt_vzla.strftime("%d/%m/%Y, %I:%M:%S %p") if dt_vzla else "Desconocida"

    if log.user:
        user_data = {
            "full_name": getattr(log.user, 'full_name', 'Nombre no disponible'),
            "role": getattr(log.user, 'role', 'Rol no disponible'),
            "identifier": getattr(log.user, 'identifier', 'ID no disponible')
        }
    else:
        user_data = {
            "full_name": log.user_identifier or "Usuario No Registrado",
            "role": "Sistema" if log.user_identifier == "SISTEMA" else "N/A",
            "identifier": log.user_identifier or "N/A"
        }

    diff_list = []
    old_data = log.old_values or {}
    new_data = log.new_values or {}
    
    for key in set(old_data.keys()).union(set(new_data.keys())):
        old_val = old_data.get(key)
        new_val = new_data.get(key)
        if old_val != new_val:
            diff_list.append({
                "field_label": key.replace('_', ' ').capitalize(), 
                "old_value": old_val, 
                "new_value": new_val
            })

    status_asignado = "Fallido" if "FALLIDO" in log.action_type.upper() else "Modificado" if diff_list else "Completado"

    response_data = {
        "id": log.id,
        "created_at_formatted": fecha_form,
        "user": user_data,
        "network": {"ip_address": log.ip_address or "N/A", "user_agent": log.user_agent or "N/A"},
        "operation": {
            "module": log.module, 
            "action_type": log.action_type, 
            "status": status_asignado,  
            "description": log.description, 
            "target_table": log.target_table or "N/A", 
            "record_id": log.record_id or "N/A"
        },
        "diff": diff_list
    }
    return jsonify({"success": True, "data": response_data}), 200

# --- RUTA PARA FILTROS Y PAGINACIÓN ---
@binnacle_bp.route('/api/logs', methods=['GET'])
@login_required
@role_required('super_admin')
@check_permissions('view_admin_panel')
@limiter.limit("60 per minute", key_func=lambda: str(current_user.id))
def get_logs_filtered():
    page = request.args.get('page', 1, type=int)
    fecha_desde = request.args.get('fecha_desde')
    fecha_hasta = request.args.get('fecha_hasta')
    modulo = request.args.get('modulo')
    accion = request.args.get('accion')
    usuario = request.args.get('usuario')  
    estatus = request.args.get('estatus')  

    today_ve = get_caracas_today()
    parsed_desde = None
    parsed_hasta = None
    try:
        if fecha_desde and fecha_desde.strip():
            parsed_desde = datetime.strptime(fecha_desde.strip(), "%Y-%m-%d").date()
            if parsed_desde > today_ve:
                return jsonify({"success": False, "message": "La fecha 'Desde' no puede ser futura."}), 400
        if fecha_hasta and fecha_hasta.strip():
            parsed_hasta = datetime.strptime(fecha_hasta.strip(), "%Y-%m-%d").date()
            if parsed_hasta > today_ve:
                return jsonify({"success": False, "message": "La fecha 'Hasta' no puede ser futura."}), 400
        if parsed_desde and parsed_hasta and parsed_desde > parsed_hasta:
            return jsonify({"success": False, "message": "La fecha 'Desde' no puede ser mayor que la fecha 'Hasta'."}), 400
    except ValueError:
        return jsonify({"success": False, "message": "Formato de fecha inválido. Use YYYY-MM-DD."}), 400

    query = _apply_audit_filters(
        Binnacle.query.options(joinedload(Binnacle.user).joinedload(User.person)),
        fecha_desde, fecha_hasta, modulo, accion, usuario, estatus
    )
    query = query.order_by(Binnacle.created_at.desc())
    pagination = query.paginate(page=page, per_page=15, error_out=False)
    
    logs_formateados = []
    for r in pagination.items:
        dt_vzla = to_caracas_time(r.created_at)
        logs_formateados.append({
            "id": r.id,
            "date": dt_vzla.strftime("%d/%m/%Y %I:%M %p") if dt_vzla else "",
            "user": _resolve_log_user(r),
            "module": r.module,
            "action": r.action_type,
            "desc": r.description or "",
            "status": _format_audit_status(r.status, r.action_type),
        })
        
    return jsonify({
        "success": True,
        "data": logs_formateados,
        "pagination": {
            "total": pagination.total,
            "pages": pagination.pages,
            "current_page": pagination.page
        }
    }), 200