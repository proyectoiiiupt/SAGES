from flask import render_template, request, jsonify, redirect, url_for, send_from_directory, send_file, abort, current_app
from flask_login import login_required, current_user
from app.decorators.auth_decorators import role_required, check_permissions, institution_active_required
from functools import wraps
from app.requests import requests_bp
from app.requests.services import get_applicant_active_requests, get_pending_survey_request
from app.models.user_model import User
from app.extensions import limiter


@requests_bp.before_request
def _auto_sweep_sla_on_view():
    """
    Ejecuta el barrido SLA diario de forma perezosa solo en peticiones GET
    de vistas principales de usuario autenticado (excluye APIs, descargas y estáticos).
    """
    if request.method != 'GET':
        return
    if not current_user or not current_user.is_authenticated:
        return
    path = request.path or ''
    if '/api/' in path or path.startswith('/static/'):
        return
    if request.endpoint in (
        'requests.state_admin_dashboard',
        'requests.national_monitoring',
        'requests.delays_audit',
        'requests.applicant_dashboard',
    ):
        from app.requests.services import ensure_proactive_sla_checked
        ensure_proactive_sla_checked()


def verify_request_access(f):
    """
    Decorador de acceso compartido para consulta/descarga de expedientes.
    Valida que el usuario autenticado tenga permiso sobre el expediente cuyo 'id'
    o 'request_id' viene como parámetro de URL:
      - applicant:   solo su mismo plantel institucional.
      - state_admin: solo su jurisdicción territorial (state_id).
      - super_admin: acceso irrestricto a nivel nacional.
    Responde 401 sin sesión, 404 si el expediente no existe, 403 si no tiene acceso.
    """
    @wraps(f)
    def decorated_function(*args, **kwargs):
        from app.models.request_model import Request as Req
        from app.models.user_model import User
        from flask_login import current_user
        from flask import abort, jsonify, request as flask_request

        if not current_user.is_authenticated:
            return abort(401)

        request_id = kwargs.get('id') or kwargs.get('request_id')
        if not request_id:
            return abort(400)

        req = Req.query.get(request_id)
        if not req:
            return abort(404)

        user_roles = [
            assoc.role.name for assoc in current_user.roles_assoc
        ] if current_user.roles_assoc else []

        is_super_admin = 'super_admin' in user_roles
        is_state_admin = 'state_admin' in user_roles
        is_applicant = 'applicant' in user_roles

        if is_super_admin:
            return f(*args, **kwargs)

        if is_state_admin:
            try:
                req_state_id = req.institutional_staff.institution.parish.municipality.state_id
            except AttributeError:
                req_state_id = None
            user = User.query.get(current_user.id)
            try:
                admin_state_id = user.person.company_staff[0].place.parish.municipality.state_id
            except (AttributeError, IndexError):
                admin_state_id = None
            if not admin_state_id or req_state_id != admin_state_id:
                if flask_request.is_json or (
                    flask_request.accept_mimetypes.accept_json
                    and not flask_request.accept_mimetypes.accept_html
                ):
                    return jsonify({"error": "Violación territorial: No tiene permiso sobre este expediente."}), 403
                abort(403, description="Violación territorial: No tiene permiso sobre este expediente.")
            return f(*args, **kwargs)

        if is_applicant:
            user = User.query.get(current_user.id)
            try:
                user_inst_id = user.person.institutional_staff[0].institution_id
            except (AttributeError, IndexError):
                user_inst_id = None
            req_inst_id = req.institutional_staff.institution_id if req.institutional_staff else None
            if not user_inst_id or user_inst_id != req_inst_id:
                if flask_request.is_json or (
                    flask_request.accept_mimetypes.accept_json
                    and not flask_request.accept_mimetypes.accept_html
                ):
                    return jsonify({"error": "Acceso denegado: No tiene permisos sobre este expediente institucional."}), 403
                abort(403, description="Acceso denegado: No tiene permisos sobre este expediente institucional.")
            return f(*args, **kwargs)

        if flask_request.is_json or (
            flask_request.accept_mimetypes.accept_json
            and not flask_request.accept_mimetypes.accept_html
        ):
            return jsonify({"error": "Acceso denegado: Rol no reconocido."}), 403
        abort(403, description="Acceso denegado: Rol no reconocido.")

    return decorated_function

# ---------------------------------------------------------------------------
# Ruta Solicitante: Mis Solicitudes
# ---------------------------------------------------------------------------

@requests_bp.route('/my-requests', methods=['GET'])
@login_required
@role_required('applicant')
@check_permissions('create_request')
def applicant_dashboard():
    """
    Renderiza el panel de control y bandeja de solicitudes activas
    para el representante de la institución educativa.
    Si existe alguna solicitud completada (STAT-007) pendiente por calificar,
    redirige automáticamente al usuario a responder la encuesta (cierre obligatorio sin prórroga).
    """
    # 1. Comprobación automática de encuesta pendiente
    pending_survey_req = get_pending_survey_request(current_user.id)
    if pending_survey_req:
        return redirect(url_for('requests.satisfaction_survey', request_id=pending_survey_req.id))

    # 2. Obtenemos las solicitudes activas desde el servicio
    active_requests = get_applicant_active_requests(current_user.id)
    
    # Validamos si la institución educativa está activa (diferente a STAT-002)
    # para enviar una bandera a la plantilla y deshabilitar botones si es necesario
    institution_active = True
    user = User.query.get(current_user.id)
    
    if user and user.person and user.person.institutional_staff:
        institution = user.person.institutional_staff[0].institution
        if institution and institution.status:
            institution_active = (institution.status.status_code != 'STAT-002')
    
    return render_template(
        'requests/applicant_dashboard.html',
        requests=active_requests,
        institution_active=institution_active
    )
# ---------------------------------------------------------------------------
# Ruta Solicitante: Registrar Nueva Solicitud
# ---------------------------------------------------------------------------

@requests_bp.route('/new', methods=['GET'])
@login_required
@role_required('applicant')
@check_permissions('create_request')
@institution_active_required
def new_request_wizard():
    """
    Renderiza el wizard de 3 pasos (US-34) para registrar una solicitud.
    Filtra módulos activos e inyecta la data institucional segura.
    """
    from app.models.training_module_model import TrainingModule
    from app.requests.forms import NewRequestWizardForm

    user = User.query.get(current_user.id)
    if not user or not user.person or not user.person.institutional_staff:
        return "Acceso denegado: Institución no vinculada.", 403

    form = NewRequestWizardForm()
    
    # Módulos rectores activos para el Paso 1
    active_modules = TrainingModule.query.filter_by(is_active=True).order_by(TrainingModule.order_index).all()
    
    return render_template(
        'requests/new_request_wizard.html',
        form=form,
        modules=active_modules,
        staff=user.person.institutional_staff[0]
    )

# ---------------------------------------------------------------------------
# Ruta Solicitante: Validación de Duplicidad de Solicitud
# ---------------------------------------------------------------------------

@requests_bp.route('/api/check-duplicity', methods=['POST'])
@login_required
@role_required('applicant')
@check_permissions('create_request')
@institution_active_required
@limiter.limit("20 per minute", methods=["POST"], key_func=lambda: str(current_user.id))
def check_duplicity():
    """
    Endpoint AJAX para validación preventiva de duplicidad.
    Devuelve HTTP 200 con payload {is_duplicate: true/false}.
    """
    from flask import request, jsonify
    from app.requests.services import check_request_duplicity
    
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'error': 'training_id inválido'}), 400

    training_id = data.get('training_id')
    if training_id is None or training_id == '':
        return jsonify({'error': 'training_id requerido'}), 400

    if isinstance(training_id, bool):
        return jsonify({'error': 'training_id inválido'}), 400

    try:
        training_id_int = int(training_id)
    except (ValueError, TypeError):
        return jsonify({'error': 'training_id inválido'}), 400

    if training_id_int <= 0:
        return jsonify({'error': 'training_id inválido'}), 400
        
    user = User.query.get(current_user.id)
    if not user or not user.person or not user.person.institutional_staff:
        return jsonify({'error': 'Usuario no autorizado'}), 403
        
    institution_id = user.person.institutional_staff[0].institution_id
    
    # Invocamos la lógica de servicio arquitectónicamente correcta
    result = check_request_duplicity(institution_id, training_id_int)
    return jsonify(result), 200

# ---------------------------------------------------------------------------
# Ruta Solicitante: Enviar Nueva Solicitud
# ---------------------------------------------------------------------------

@requests_bp.route('/submit-new', methods=['POST'])
@login_required
@role_required('applicant')
@check_permissions('create_request')
@institution_active_required
@limiter.limit("10 per minute", methods=["POST"], key_func=lambda: str(current_user.id))
def submit_new_request():
    """
    Endpoint AJAX para recibir y procesar el payload del asistente en formato JSON.
    Protegido contra Spam mediante Flask-Limiter.
    """
    from flask import request, jsonify
    from app.requests.forms import NewRequestWizardForm
    from app.requests.services import create_training_request, get_active_training_for_request

    data = request.get_json() or {}
    
    # Instanciamos WTForms omitiendo CSRF nativo del formulario (Se asume validación global por CSRFProtect)
    form = NewRequestWizardForm(data=data, meta={'csrf': False})
    
    # Validamos contra la Base de Datos inyectando el choice dinámicamente solo si el tema
    # existe, está activo (STAT-001), no fue eliminado (deleted_at IS NULL) y su módulo está activo.
    submitted_id = data.get('training_id')
    training = get_active_training_for_request(submitted_id) if submitted_id not in (None, '') else None
    if training:
        form.training_id.choices = [(training.id, training.name)]
    else:
        form.training_id.choices = []
        if submitted_id not in (None, ''):
            return jsonify({
                'success': False,
                'message': 'El tema formativo seleccionado no está disponible o se encuentra inactivo. Por favor, seleccione un tema activo.'
            }), 400
    
    if not form.validate():
        # Extraer el primer error de validación
        errors = [msg for field in form.errors.values() for msg in field]
        return jsonify({'success': False, 'message': errors[0] if errors else "Datos inválidos."}), 400
        
    # Invocamos al servicio transaccional
    success, message, req_id = create_training_request(
        user_id=current_user.id,
        training_id=form.training_id.data,
        description=form.description.data
    )
    
    if success:
        return jsonify({'success': True, 'message': message, 'request_id': req_id}), 201
    else:
        return jsonify({'success': False, 'message': message}), 400

# ---------------------------------------------------------------------------
# Ruta Solicitante: Descarga Directa del Comprobante PDF (US-36)
# ---------------------------------------------------------------------------

@requests_bp.route('/download-ticket/<int:request_id>', methods=['GET'])
@login_required
@role_required('applicant', 'state_admin', 'super_admin')
@verify_request_access
def download_receipt_ticket(request_id):
    """
    Genera y descarga el comprobante en PDF al vuelo.
    Accesible para solicitante (su plantel), coordinador estadal (su estado)
    y super administrador (nivel nacional) bajo protección IDOR de verify_request_access.
    """
    from flask import send_file, abort
    from app.models.request_model import Request
    from app.utils.pdf_generator import generate_receipt_ticket_pdf

    # 1. Buscar la solicitud
    req = Request.query.get_or_404(request_id)

    # 2. Compilación del PDF en memoria
    try:
        pdf_buffer, _ = generate_receipt_ticket_pdf(req)
        
        return send_file(
            pdf_buffer,
            mimetype='application/pdf',
            as_attachment=True,
            download_name=f"Comprobante_{req.request_code}.pdf"
        )
    except Exception as e:
        import logging
        logging.getLogger(__name__).error(f"Error sirviendo el PDF de la solicitud {req.request_code}: {e}")
        abort(500, description="Error interno al generar el documento. Intente nuevamente.")


# ---------------------------------------------------------------------------
# Ruta Solicitante: Ficha Técnica de Seguimiento y Cancelación (US-44)
# ---------------------------------------------------------------------------

@requests_bp.route('/my-requests/<int:id>', methods=['GET'])
@requests_bp.route('/view-request/<int:id>', methods=['GET'])
@login_required
@role_required('applicant')
@check_permissions('create_request')
def applicant_request_view(id):
    """
    Renderiza la ficha técnica de seguimiento individual para el directivo escolar (US-44).
    Incluye stepper gráfico de 5 fases, datos del facilitador, fecha pautada
    y modal de desistimiento voluntario justificado.
    Aplica blindaje institucional estricto (Anti-IDOR).
    """
    from flask import abort
    from app.requests.services import get_applicant_request_detail
    from app.requests.forms import ApplicantCancelRequestForm
    from app.models.reason_model import Reason

    user = User.query.get(current_user.id)
    if not user or not user.person or not user.person.institutional_staff:
        abort(403, description="No posee afiliación institucional válida.")

    user_institution_id = user.person.institutional_staff[0].institution_id

    req = get_applicant_request_detail(id, user_institution_id)
    if not req:
        abort(403, description="Acceso denegado: No tiene permisos para consultar este expediente institucional.")

    cancel_form = ApplicantCancelRequestForm()
    reasons = Reason.query.order_by(Reason.id.asc()).all()
    cancel_form.reason_id.choices = [(r.id, r.name) for r in reasons]

    return render_template(
        'requests/applicant_request_view.html',
        req=req,
        cancel_form=cancel_form,
        reasons=reasons
    )


@requests_bp.route('/api/applicant/<int:id>/cancel', methods=['POST'])
@login_required
@role_required('applicant')
@check_permissions('create_request')
def applicant_cancel_request(id):
    """
    Endpoint AJAX para procesar el desistimiento voluntario del solicitante (US-44).
    Aplica validación de motivo, justificación (>= 10 chars) y casilla confirm_check, ejecuta la transacción
    con bloqueo pesimista en base de datos y retorna respuesta JSON estructurada.
    """
    from app.requests.services import cancel_training_request
    from app.requests.forms import CancelRequestForm
    from app.models.reason_model import Reason

    user = User.query.get(current_user.id)
    if not user or not user.person or not user.person.institutional_staff:
        return jsonify({'success': False, 'message': 'No posee afiliación institucional válida.'}), 403

    # Soporte tanto para payload JSON como para FormData
    if request.is_json:
        json_data = request.get_json(silent=True) or {}
        form = CancelRequestForm(min_length=10, data=json_data)
    else:
        form = CancelRequestForm(min_length=10)

    reasons = Reason.query.all()
    form.reason_id.choices = [(r.id, r.name) for r in reasons]

    if not form.validate():
        errors = [msg for field_errs in form.errors.values() for msg in field_errs]
        return jsonify({
            'success': False,
            'message': errors[0] if errors else 'Datos del formulario de desistimiento inválidos.',
            'errors': errors
        }), 400

    success, message, status_code = cancel_training_request(
        request_id=id,
        user=user,
        reason_id=form.reason_id.data,
        justification_text=form.justification.data
    )

    return jsonify({'success': success, 'message': message}), status_code



# ---------------------------------------------------------------------------
# Ruta Administrador Estadal: Bandeja Territorial de Solicitudes (US-39)
# ---------------------------------------------------------------------------

@requests_bp.route('/state-dashboard', methods=['GET'])
@login_required
@role_required('state_admin')
@check_permissions('manage_requests')
def state_admin_dashboard():
    """
    Renderiza el centro de mando regional para el administrador estadal.
    Aplica aislamiento estricto por Estado (Capa de Seguridad) y clasifica 
    los expedientes por semáforo de prioridad lógica (Business Logic Sorting).
    """
    from flask import request, render_template, abort, flash
    from app.requests.services import get_admin_state_id, get_state_dashboard_metrics, get_state_requests_paginated
    
    # 1. Extracción de Jurisdicción Inmutable
    # Evita que el administrador intente inyectar '?state_id=5' en la URL.
    state_id = get_admin_state_id(current_user)
    if not state_id:
        flash("Acceso denegado: Su perfil no posee una asignación territorial válida (Estado).", "danger")
        abort(403)
        
    # 2. Captura de Parámetros GET (Paginación y Filtros Reactivos)
    page = request.args.get('page', 1, type=int)
    search_query = request.args.get('search', '', type=str)
    status_id = request.args.get('status', None, type=int)
    municipality_id = request.args.get('municipality', None, type=int)
    parish_id = request.args.get('parish', None, type=int)
    assignment_filter = request.args.get('assignment', '', type=str)
    
    # 3. Consulta Masiva de KPIs Regionales
    metrics = get_state_dashboard_metrics(state_id)
    
    # 4. Consulta Paginada de Expedientes
    per_page = min(request.args.get('per_page', 10, type=int), 50)
    
    pagination = get_state_requests_paginated(
        state_id=state_id, 
        page=page, 
        per_page=per_page, 
        search_query=search_query,
        status_id=status_id,
        municipality_id=municipality_id,
        parish_id=parish_id,
        assignment_filter=assignment_filter,
        user_id=current_user.id
    )
    
    # 5. Respuesta Dual (Soporte para recarga asíncrona o primera carga completa)
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.args.get('ajax'):
        # Retorna un fragmento (Partial) solo con los <tr> para el Fetch JS
        return render_template('requests/partials/_state_dashboard_table.html', pagination=pagination)
        
    # Consultas auxiliares para llenar los `<select>` de filtros
    from app.models.status_model import Status
    from app.models.municipality_model import Municipality
    from app.models.parish_model import Parish
    
    # Obtener estatus relevantes para solicitudes (STAT-003 al STAT-009)
    available_statuses = Status.query.filter(
        Status.status_code.in_(['STAT-003', 'STAT-004', 'STAT-005', 'STAT-006', 'STAT-007', 'STAT-008', 'STAT-009'])
    ).all()
    
    # Obtener municipios de la jurisdicción actual
    available_municipalities = Municipality.query.filter_by(state_id=state_id).order_by(Municipality.name.asc()).all()
    
    # Obtener parroquias si hay municipio seleccionado
    available_parishes = []
    if municipality_id:
        available_parishes = Parish.query.filter_by(municipality_id=municipality_id).order_by(Parish.name.asc()).all()

    # 6. Intercepción por Alerta de Cumplimiento Post-Fecha Pautada (Spam de Cierre)
    # Si el administrador tiene solicitudes vencidas asignadas a él sin evidencias,
    # se bloquea el acceso al módulo hasta que reporte (cerrar o reprogramar).
    from app.requests.services import get_blocking_closure_request_for_user
    from app.models.reason_model import Reason

    blocking_closure_req = get_blocking_closure_request_for_user(current_user.id)

    reschedule_reasons = []
    if blocking_closure_req:
        reschedule_reasons = Reason.query.order_by(Reason.id.asc()).all()

    # Primera carga de la página
    return render_template(
        'requests/state_dashboard.html',
        metrics=metrics,
        pagination=pagination,
        search_query=search_query,
        current_status=status_id,
        current_municipality=municipality_id,
        current_parish=parish_id,
        current_assignment=assignment_filter,
        statuses=available_statuses,
        municipalities=available_municipalities,
        parishes=available_parishes,
        user_state=current_user.person.company_staff[0].place.parish.municipality.state.name,
        blocking_closure_req=blocking_closure_req,
        reschedule_reasons=reschedule_reasons
    )

# ---------------------------------------------------------------------------
# Ruta Administrador Estadal: Vista Detallada de Solicitud (Ficha Técnica)
# ---------------------------------------------------------------------------

@requests_bp.route('/<int:id>/detail', methods=['GET'])
@login_required
@role_required('state_admin', 'super_admin')
@check_permissions('manage_requests')
def state_request_detail(id):
    """
    Renderiza la Ficha Técnica Individual / Expediente.
    Accesible para Administrador Estadal (con aislamiento territorial)
    y para Super Administrador (cobertura nacional).
    """
    from flask import render_template, abort, flash, redirect, url_for
    from app.requests.services import get_admin_state_id, get_request_full_detail
    
    user_roles = [assoc.role.name for assoc in current_user.roles_assoc] if current_user and current_user.roles_assoc else []
    is_super_admin = 'super_admin' in user_roles

    # 1. Extraer la jurisdicción inmutable si es Administrador Estadal
    admin_state_id = None
    if not is_super_admin:
        admin_state_id = get_admin_state_id(current_user)
        if not admin_state_id:
            flash("Acceso denegado: Su perfil no posee una asignación territorial válida.", "danger")
            abort(403)
        
    # 2. Cargar la radiografía completa del expediente
    # Lanza 404 de manera nativa si la solicitud no existe.
    req = get_request_full_detail(id)
    
    # 3. Escudo Territorial Transversal para Administrador Estadal
    if not is_super_admin:
        req_state_id = req.institutional_staff.institution.parish.municipality.state_id
        if req_state_id != admin_state_id:
            flash("Violación de Acceso: El expediente solicitado pertenece a otra jurisdicción territorial.", "danger")
            abort(403)
        
    from app.models.reason_model import Reason
    from app.requests.forms import CancelRequestForm
    from app.requests.services import check_closure_spam_alert, get_request_timeline
    reschedule_reasons = Reason.query.order_by(Reason.id.asc()).all()

    cancel_form = CancelRequestForm(min_length=20)
    cancel_form.reason_id.choices = [(r.id, r.name) for r in reschedule_reasons]

    # Solo se activa el spam si el usuario es el administrador asignado a la solicitud
    if not is_super_admin:
        req.closure_alert = check_closure_spam_alert(req, user_id=current_user.id)
    else:
        req.closure_alert = {'should_trigger': False}

    tracking_steps = get_request_timeline(id)

    # Titularidad de gestión operativa:
    # Solo puede gestionar (planificar, ejecutar en espacio de trabajo o cancelar)
    # el Administrador Estadal que tomó posesión de la solicitud (is_owner).
    # Si la solicitud es STAT-003 (nueva / sin asignar), cualquier state_admin puede atenderla.
    is_owner = (req.attended_by_id == current_user.id) if (current_user and current_user.is_authenticated) else False

    return render_template(
        'requests/state_request_detail.html',
        req=req,
        reschedule_reasons=reschedule_reasons,
        reasons=reschedule_reasons,
        cancel_form=cancel_form,
        tracking_steps=tracking_steps,
        is_owner=is_owner,
        is_super_admin=is_super_admin,
        user_role=('super_admin' if is_super_admin else 'state_admin')
    )


@requests_bp.route('/api/requests/<int:id>/cancel', methods=['POST'])
@login_required
@role_required('state_admin', 'super_admin')
@check_permissions('manage_requests')
def admin_cancel_request(id):
    """
    Endpoint AJAX para procesar la cancelación administrativa motivada (US-44).
    Exige motivo oficial, justificación (>= 20 caracteres) y casilla confirm_check.
    """
    from app.requests.services import cancel_training_request
    from app.requests.forms import CancelRequestForm
    from app.models.reason_model import Reason

    user = User.query.get(current_user.id)
    if not user:
        return jsonify({'success': False, 'message': 'Sesión de usuario inválida.'}), 403

    if request.is_json:
        json_data = request.get_json(silent=True) or {}
        form = CancelRequestForm(min_length=20, data=json_data)
    else:
        form = CancelRequestForm(min_length=20)

    reasons = Reason.query.order_by(Reason.id.asc()).all()
    form.reason_id.choices = [(r.id, r.name) for r in reasons]

    if not form.validate():
        errors = [msg for field_errs in form.errors.values() for msg in field_errs]
        return jsonify({
            'success': False,
            'message': errors[0] if errors else 'Datos del formulario de cancelación inválidos.',
            'errors': errors
        }), 400

    success, message, status_code = cancel_training_request(
        request_id=id,
        user=user,
        reason_id=form.reason_id.data,
        justification_text=form.justification.data
    )

    return jsonify({'success': success, 'message': message}), status_code


# ---------------------------------------------------------------------------
# Ruta Administrador Estadal: Espacio de Trabajo Activo en Ejecución
# ---------------------------------------------------------------------------

@requests_bp.route('/<int:id>/active-workspace', methods=['GET'])
@login_required
@role_required('state_admin', 'super_admin')
@check_permissions('manage_requests')
def active_workspace_view(id):
    """
    Renderiza el Espacio de Trabajo Activo en Ejecución (active_workspace.html)
    """
    from flask import render_template, abort, flash, redirect, url_for
    from app.requests.services import get_admin_state_id, get_active_workspace_context
    
    # 1. Determinar rol y permisos del usuario en sesión
    user_roles = [assoc.role.name for assoc in current_user.roles_assoc] if current_user and current_user.roles_assoc else []
    is_super_admin = 'super_admin' in user_roles

    # 2. Obtiene jurisdicción territorial si es state_admin
    admin_state_id = None
    if not is_super_admin:
        admin_state_id = get_admin_state_id(current_user)
        if not admin_state_id:
            flash("Acceso denegado: Su perfil no posee una asignación territorial válida.", "danger")
            abort(403)

    # 3. Invoca al servicio para obtener el contexto y ejecutar transiciones FSM automáticas
    ctx = get_active_workspace_context(id, current_user=current_user)

    status = ctx.get('status')
    if status == 'not_found':
        abort(404)
    elif status == 'error':
        flash(ctx.get('message', 'Error interno al cargar el expediente en el espacio de trabajo.'), 'danger')
        abort(500)
    elif status == 'redirect_history':
        flash(ctx.get('message', 'Este expediente ya se encuentra culminado o archivado.'), 'info')
        if is_super_admin:
            return redirect(url_for('requests.national_monitoring'))
        return redirect(url_for('requests.state_admin_dashboard'))
    elif status == 'redirect_inbox':
        flash(ctx.get('message', 'La solicitud debe ser atendida y planificada antes de ingresar a ejecución.'), 'warning')
        if is_super_admin:
            return redirect(url_for('requests.national_monitoring'))
        return redirect(url_for('requests.state_admin_dashboard'))

    req = ctx['request']

    # 4. Escudo Territorial Transversal para state_admin (Anti-IDOR)
    if not is_super_admin:
        try:
            req_state_id = req.institutional_staff.institution.parish.municipality.state_id
        except (AttributeError, IndexError):
            req_state_id = None

        if req_state_id != admin_state_id:
            flash("Violación de Acceso: El expediente solicitado pertenece a otra jurisdicción territorial.", "danger")
            abort(403)

    # 5. Determinación de titularidad de atención y acceso restringido al Espacio de Trabajo
    # El Espacio de Trabajo activo es exclusivo para el Admin Estadal que tomó posesión de la solicitud (is_owner).
    # Si un Super Admin u otro Admin Estadal intenta ingresar, se le redirige a su vista de supervisión / ficha técnica.
    is_owner = (req.attended_by_id == current_user.id)
    if is_super_admin:
        flash("Modo Supervisión: El Espacio de Trabajo de campo está reservado para el facilitador titular asignado. Como Administrador Nacional, puede supervisar el expediente desde la Ficha de Auditoría.", "info")
        return redirect(url_for('requests.admin_request_detail', request_id=req.id))
    elif not is_owner and req.attended_by_id is not None:
        flash("Acceso Restringido: Esta jornada está siendo gestionada por otro facilitador titular. Su acceso se limita a la Ficha Técnica informativa.", "warning")
        return redirect(url_for('requests.state_request_detail', id=req.id))

    from app.models.reason_model import Reason
    from app.requests.forms import CancelRequestForm
    reschedule_reasons = Reason.query.order_by(Reason.name.asc()).all()

    cancel_form = CancelRequestForm(min_length=20)
    cancel_form.reason_id.choices = [(r.id, r.name) for r in reschedule_reasons]

    return render_template(
        'requests/active_workspace.html',
        ctx=ctx,
        req=req,
        is_owner=is_owner,
        is_super_admin=is_super_admin,
        user_role=('super_admin' if is_super_admin else 'state_admin'),
        cancel_form=cancel_form,
        reschedule_reasons=reschedule_reasons,
        reasons=reschedule_reasons
    )



# ---------------------------------------------------------------------------
# Bloque Administrador Estadal: Tomar Solicitud
# ---------------------------------------------------------------------------

@requests_bp.route('/api/requests/<int:request_id>/claim-and-attend', methods=['POST'])
@login_required
@role_required('state_admin')
@check_permissions('manage_requests')
def api_claim_and_attend(request_id):
    """
    Endpoint para que un administrador estadal asuma una solicitud.
    Verifica jurisdicción, controla concurrencia (409) y responde HTTP codes según estándar.
    """
    from flask import jsonify
    from app.requests.services import claim_and_attend_request, RequestAlreadyClaimedException, get_admin_state_id
    from app.models.request_model import Request

    # 1. Validación de territorio (In-line security)
    req = Request.query.get(request_id)
    if not req:
        return jsonify({'success': False, 'message': 'Solicitud no encontrada.'}), 404
        
    admin_state_id = get_admin_state_id(current_user)
    
    try:
        req_state_id = req.institutional_staff.institution.parish.municipality.state_id
    except AttributeError:
        req_state_id = None

    if not admin_state_id or req_state_id != admin_state_id:
        return jsonify({'success': False, 'message': 'Acceso denegado. Jurisdicción no válida para este operador.'}), 403

    # 2. Delegar a capa de servicios (Transaccional)
    try:
        success, msg, data = claim_and_attend_request(request_id, current_user)
        if success:
            return jsonify({'success': True, 'message': msg, 'data': data}), 200
        else:
            return jsonify({'success': False, 'message': msg}), 400
    except RequestAlreadyClaimedException as e:
        return jsonify({'success': False, 'message': str(e)}), 409
    except Exception as e:
        import logging
        logging.error(f"Error en claim-and-attend (Request ID {request_id}): {e}")
        return jsonify({'success': False, 'message': 'Error interno al procesar la asignación.'}), 500

# ---------------------------------------------------------------------------
# Ruta Administrador Estadal: Planificar Jornada
# ---------------------------------------------------------------------------

@requests_bp.route('/api/requests/<int:request_id>/plan-training', methods=['POST'])
@login_required
@role_required('state_admin')
@check_permissions('manage_requests')
def api_plan_training(request_id):
    """
    Endpoint (API) para agendar la fecha de la jornada.
    Valida jurisdicción, valida el formulario (fechas pasadas, fines de semana, ANS)
    y delega en la capa de servicios.
    """
    from flask import jsonify, request
    from app.requests.services import plan_training_session, get_admin_state_id
    from app.models.request_model import Request
    from app.models.request_planning_model import RequestPlanning
    from app.requests.forms import PlanTrainingForm
    from werkzeug.datastructures import MultiDict

    # 1. Validación de jurisdicción (In-line security)
    req = Request.query.get(request_id)
    if not req:
        return jsonify({'success': False, 'message': 'Solicitud no encontrada.'}), 404
        
    admin_state_id = get_admin_state_id(current_user)
    try:
        req_state_id = req.institutional_staff.institution.parish.municipality.state_id
    except AttributeError:
        req_state_id = None

    if not admin_state_id or req_state_id != admin_state_id:
        return jsonify({'success': False, 'message': 'Acceso denegado. Jurisdicción no válida.'}), 403

    # 2. Recuperar el Planning para inyectar el Deadline de ANS
    planning = RequestPlanning.query.filter_by(requests_id=request_id).first()
    execution_deadline = planning.execution_deadline if planning else None

    # 3. Soporte para FormData o JSON puro
    if request.is_json:
        formdata = MultiDict(request.get_json())
        form = PlanTrainingForm(formdata=formdata, execution_deadline=execution_deadline)
    else:
        form = PlanTrainingForm(execution_deadline=execution_deadline)

    # 4. Validación WTForms
    if request.method == 'POST' and form.validate():
        try:
            success, msg, data = plan_training_session(
                request_id=request_id,
                planned_date=form.planned_for.data,
                notes=form.notes.data,
                admin_user=current_user,
                delay_reason_id=form.delay_reason_id.data,
                delay_justification=form.delay_justification.data
            )
            
            if success:
                return jsonify({'success': True, 'message': msg, 'data': data}), 200
            else:
                return jsonify({'success': False, 'message': msg}), 400
                
        except Exception as e:
            import logging
            logging.error(f"Error en api_plan_training (Request ID {request_id}): {e}")
            return jsonify({'success': False, 'message': 'Error interno al procesar el agendamiento.'}), 500
            
    # Si la validación WTForms falla, estructuramos los errores
    return jsonify({
        'success': False, 
        'message': 'Datos inválidos o incompletos. Verifique el formulario.', 
        'errors': form.errors
    }), 400

@requests_bp.route('/api/requests/me/busy-dates', methods=['GET'])
@login_required
@role_required('state_admin')
def api_busy_dates():
    """
    Devuelve las fechas en las que el administrador actual ya tiene solicitudes planificadas.
    Calendario Interactivo.
    """
    from flask import jsonify
    from app.models.request_planning_model import RequestPlanning
    from app.models.request_model import Request
    from app.models.status_model import Status
    
    # Buscar todas las planificaciones vigentes del admin actual
    plannings = RequestPlanning.query.join(Request).join(Status, Request.status_id == Status.id).filter(
        Request.attended_by_id == current_user.id,
        RequestPlanning.planned_for.isnot(None),
        Status.status_code.in_(['STAT-005', 'STAT-006']) 
    ).all()
    
    # Extraemos fechas en formato YYYY-MM-DD
    busy_dates = [p.planned_for.strftime('%Y-%m-%d') for p in plannings if p.planned_for]

    # Feriados del calendario venezolano (año actual y siguiente)
    from app.utils.holidays import get_venezuela_holidays
    from app.utils.timezone import get_caracas_today
    today_vzla = get_caracas_today()
    holidays_map = {}
    for y in (today_vzla.year, today_vzla.year + 1):
        for d, name in get_venezuela_holidays(y).items():
            holidays_map[d.strftime('%Y-%m-%d')] = name
    
    return jsonify({
        'success': True,
        'busy_dates': busy_dates,
        'holidays': holidays_map
    }), 200

# ---------------------------------------------------------------------------  
# Ruta Super Administrador: Tablero de Monitoreo Nacional (US-38)
# ---------------------------------------------------------------------------

@requests_bp.route('/national-monitoring', methods=['GET'])
@login_required
@role_required('super_admin')
@check_permissions('manage_requests')
def national_monitoring():
    """
    Renderiza el Tablero de Monitoreo Nacional con semáforo y pre-filtrado (US-38)
    para el Super Administrador.
    """
    from flask import request
    from app.models.state_model import State
    from app.models.training_module_model import TrainingModule
    from app.models.status_model import Status
    from app.requests.services import get_national_monitoring_data

    # 1. Resolución de Estado (Pre-filtrado inteligente vs Selección explícita)
    # Si 'state_id' no está en request.args (primera carga / acceso inicial),
    # se preselecciona la sede corporativa del Super Administrador.
    user = User.query.get(current_user.id)
    default_state_id = None
    if user and user.person and user.person.company_staff:
        try:
            default_state_id = user.person.company_staff[0].place.parish.municipality.state_id
        except (IndexError, AttributeError):
            default_state_id = None

    if 'state_id' not in request.args:
        # Primera carga: asignar sede corporativa
        selected_state_id = default_state_id
        state_filter_val = str(default_state_id) if default_state_id else 'all'
    else:
        raw_state = request.args.get('state_id', '').strip()
        if raw_state in ('', 'all', '0'):
            selected_state_id = None
            state_filter_val = 'all'
        elif raw_state.isdigit():
            selected_state_id = int(raw_state)
            state_filter_val = str(selected_state_id)
        else:
            selected_state_id = None
            state_filter_val = 'all'

    # 2. Otros filtros y paginación
    search = request.args.get('search', '').strip()
    raw_module = request.args.get('module_id', '').strip()
    module_id = int(raw_module) if raw_module.isdigit() else None
    
    raw_status = request.args.get('status_id', '').strip()
    status_id = int(raw_status) if raw_status.isdigit() else (raw_status if raw_status else None)

    raw_traffic = request.args.get('traffic_light', '').strip().lower()
    traffic_light = raw_traffic if raw_traffic in ('red', 'yellow', 'green') else None
    
    try:
        page = max(1, int(request.args.get('page', 1)))
    except (ValueError, TypeError):
        page = 1
        
    try:
        per_page = min(max(1, int(request.args.get('per_page', 10))), 50)
    except (ValueError, TypeError):
        per_page = 10

    # 3. Invocar servicio de agregación y filtrado
    data = get_national_monitoring_data(
        state_id=selected_state_id,
        search=search,
        module_id=module_id,
        status_id=status_id,
        traffic_light=traffic_light,
        page=page,
        per_page=per_page
    )

    # 4. Catálogos para selectores
    states = State.query.order_by(State.name.asc()).all()
    modules = TrainingModule.query.filter_by(is_active=True).order_by(TrainingModule.order_index).all()
    statuses = Status.query.filter(Status.context.like('%Solicitudes%')).order_by(Status.id.asc()).all()

    # Filtros actuales para la vista
    active_filters = {
        'state_id': state_filter_val,
        'search': search,
        'module_id': raw_module,
        'status_id': raw_status,
        'traffic_light': traffic_light or '',
        'per_page': per_page
    }

    return render_template(
        'requests/national_monitoring.html',
        kpis=data['kpis'],
        pagination=data['pagination'],
        requests=data['requests'],
        states=states,
        modules=modules,
        statuses=statuses,
        filters=active_filters,
        default_state_id=default_state_id
    )


# ---------------------------------------------------------------------------
# Rutas Super Administrador: Auditoría de Retrasos SLA y Exigencia Coercitiva (US-38-act2)
# ---------------------------------------------------------------------------

@requests_bp.route('/delays-audit', methods=['GET'])
@login_required
@role_required('super_admin')
@check_permissions('manage_requests')
def delays_audit():
    """
    Renderiza el Panel de Auditoría de Retrasos SLA (Vista A.2)
    para el Super Administrador. Centraliza los expedientes con infracciones normativas
    (>72h en atención inicial o >10 días en ejecución presencial).
    """
    from app.models.state_model import State
    from app.requests.services import get_delays_audit_data

    # 1. Resolución de Estado (Pre-filtrado inteligente vs Selección explícita)
    user = User.query.get(current_user.id)
    default_state_id = None
    if user and user.person and user.person.company_staff:
        try:
            default_state_id = user.person.company_staff[0].place.parish.municipality.state_id
        except (IndexError, AttributeError):
            default_state_id = None

    if 'state_id' not in request.args:
        selected_state_id = default_state_id
        state_filter_val = str(default_state_id) if default_state_id else 'all'
    else:
        raw_state = request.args.get('state_id', '').strip()
        if raw_state in ('', 'all', '0'):
            selected_state_id = None
            state_filter_val = 'all'
        elif raw_state.isdigit():
            selected_state_id = int(raw_state)
            state_filter_val = str(selected_state_id)
        else:
            selected_state_id = None
            state_filter_val = 'all'

    # 2. Filtro por estatus de descargo (all, unjustified, justified)
    justification_status = request.args.get('justification_status', 'all').strip()
    if justification_status not in ('all', 'unjustified', 'justified'):
        justification_status = 'all'

    # 3. Búsqueda y paginación
    search = request.args.get('search', '').strip()

    try:
        page = max(1, int(request.args.get('page', 1)))
    except (ValueError, TypeError):
        page = 1

    try:
        per_page = min(max(1, int(request.args.get('per_page', 10))), 50)
    except (ValueError, TypeError):
        per_page = 10

    # 4. Invocar servicio
    data = get_delays_audit_data(
        user=user,
        state_id=selected_state_id,
        justification_status=justification_status,
        search=search,
        page=page,
        per_page=per_page
    )

    # 5. Catálogo de Estados para el selector
    states = State.query.order_by(State.name.asc()).all()

    active_filters = {
        'state_id': state_filter_val,
        'justification_status': justification_status,
        'search': search,
        'per_page': per_page
    }

    return render_template(
        'requests/delays_audit.html',
        kpis=data['kpis'],
        pagination=data['pagination'],
        requests=data['requests'],
        states=states,
        filters=active_filters,
        default_state_id=default_state_id
    )


@requests_bp.route('/api/delays/<int:request_id>/justification', methods=['GET'])
@login_required
@role_required('super_admin')
@check_permissions('manage_requests')
def get_delay_justification(request_id):
    """
    Endpoint AJAX para obtener los detalles de la justificación técnica de mora.
    Retorna JSON { request_code, institution_name, reason_name, submitted_by, created_at, justification_text, justification_type }.
    """
    from app.requests.services import get_request_justification_detail

    detail = get_request_justification_detail(request_id)
    if not detail:
        return jsonify({'error': 'No se encontró un descargo formal registrado para este expediente.'}), 404

    return jsonify(detail), 200


@requests_bp.route('/api/delays/<int:request_id>/demand-response', methods=['POST'])
@login_required
@role_required('super_admin')
@check_permissions('manage_requests')
@limiter.limit("1 per hour", methods=["POST"], key_func=lambda: f"demand_delay_{current_user.id}_{request.view_args.get('request_id')}")
def demand_delay_response_endpoint(request_id):
    """
    Endpoint AJAX con rate limiting estricto (máx. 1 por hora por solicitud/usuario)
    para registrar la exigencia formal en el tracking de la solicitud.
    """
    from app.requests.services import demand_delay_response

    success, message, status_code = demand_delay_response(request_id, current_user)
    return jsonify({'success': success, 'message': message}), status_code


# ---------------------------------------------------------------------------
# Rutas Super Administrador: Ficha Detallada de Auditoría Forense y Visor de Evidencias (US-45-actividad2 / Vista A.3)
# ---------------------------------------------------------------------------

@requests_bp.route('/audit-detail/<int:request_id>', methods=['GET'])
@login_required
@role_required('super_admin')
@check_permissions('manage_requests')
def admin_request_detail(request_id):
    """
    Renderiza la Ficha Forense de Auditoría y Trazabilidad Nacional (Vista A.3)
    para el Super Administrador. Radiografía técnica inalterable con bitácora,
    tiempos normativos, metadatos y visor modal de evidencias probatorias.
    """
    from app.requests.services import get_forensic_audit_detail

    audit_data = get_forensic_audit_detail(request_id)
    source = (request.args.get('source') or '').strip().lower()
    if source == 'delays_audit' or (not source and '/requests/delays-audit' in (request.referrer or '')):
        back_url = url_for('requests.delays_audit')
        back_label = 'Volver a Auditoría de Retrasos SLA'
    else:
        back_url = url_for('requests.national_monitoring')
        back_label = 'Volver al Tablero Nacional'

    return render_template(
        'requests/audit_detail.html',
        audit=audit_data,
        req=audit_data['request'],
        back_url=back_url,
        back_label=back_label
    )


@requests_bp.route('/evidence/<int:evidence_id>/view', methods=['GET'])
@login_required
def serve_request_evidence(evidence_id):
    """
    Controlador seguro de entrega documental para evidencias de cierre y fiscalización.
    Aplica controles RBAC, sandbox y blindaje estricto anti-Path Traversal con send_from_directory.
    Soporta visualización inline o descarga forzada (?download=1).
    """
    from app.requests.services import get_safe_evidence_path

    res, error_msg, status_code = get_safe_evidence_path(evidence_id, current_user)
    if error_msg:
        abort(status_code, description=error_msg)

    import os
    import re as _re
    import unicodedata

    safe_dir, safe_file, mimetype, original_name = res
    download_requested = request.args.get('download', '0') in ('1', 'true', 'yes')

    def _sanitize_download_name(raw_val: str) -> tuple[str, str]:
        cleaned_raw = str(raw_val or '').replace('\r', '').replace('\n', '').replace('\x00', '').strip()
        base_part, ext_part = os.path.splitext(cleaned_raw)
        norm_base = unicodedata.normalize('NFKD', base_part).encode('ASCII', 'ignore').decode('ASCII')
        clean_base = _re.sub(r'[^a-zA-Z0-9._-]+', '_', norm_base).strip('._-')[:100]
        norm_ext = unicodedata.normalize('NFKD', ext_part).encode('ASCII', 'ignore').decode('ASCII')
        clean_ext = _re.sub(r'[^a-zA-Z0-9.]', '', norm_ext)[:12]
        if clean_ext and not clean_ext.startswith('.'):
            clean_ext = f'.{clean_ext}'
        if clean_ext == '.':
            clean_ext = ''
        return clean_base, clean_ext

    clean_base, clean_ext = _sanitize_download_name(original_name)
    if clean_base:
        safe_download_name = f"{clean_base}{clean_ext}"
    elif clean_ext:
        safe_download_name = f"evidencia{clean_ext}"
    else:
        fb_base, fb_ext = _sanitize_download_name(safe_file)
        if fb_base:
            safe_download_name = f"{fb_base}{fb_ext}"
        elif fb_ext:
            safe_download_name = f"evidencia{fb_ext}"
        else:
            safe_download_name = "evidencia"

    response = send_from_directory(
        safe_dir,
        safe_file,
        mimetype=mimetype,
        as_attachment=download_requested,
        download_name=safe_download_name
    )

    # Encabezados de seguridad adicionales (Werkzeug genera Content-Disposition inline/attachment seguro)
    response.headers['X-Content-Type-Options'] = 'nosniff'

    return response


# ---------------------------------------------------------------------------
# Ruta Compartida: Endpoint API de Agenda Mensual (/requests/api/calendar-events)
# ---------------------------------------------------------------------------

@requests_bp.route('/api/calendar-events', methods=['GET'])
@login_required
@role_required('super_admin', 'state_admin')
@check_permissions('manage_requests')
def calendar_events_endpoint():
    """
    Endpoint JSON que retorna las formaciones agendadas para el mes y año solicitados.
    Parámetros GET:
      - year: int (ej. 2026, por defecto año actual)
      - month: int (1-12, por defecto mes actual)
      - state_id: int opcional (interpretado únicamente si el usuario es super_admin)
    Diferencia rol y aplica aislamiento territorial estricto sin registrar auditorías ni notificaciones.
    """
    from datetime import datetime, timezone
    from flask import request, jsonify
    from app.requests.services import get_monthly_calendar_events

    now = datetime.now(timezone.utc)
    
    # Parsear y validar 'year'
    try:
        year = int(request.args.get('year', now.year))
        if year < 2000 or year > 2100:
            year = now.year
    except (ValueError, TypeError):
        year = now.year

    # Parsear y validar 'month'
    try:
        month = int(request.args.get('month', now.month))
        if month < 1 or month > 12:
            month = now.month
    except (ValueError, TypeError):
        month = now.month

    # Filtro opcional de state_id
    raw_state_id = request.args.get('state_id', '').strip()
    state_id = int(raw_state_id) if raw_state_id.isdigit() else None

    # Invocar servicio desacoplado
    data = get_monthly_calendar_events(
        user=current_user,
        year=year,
        month=month,
        state_id=state_id
    )

    return jsonify(data), 200

# ---------------------------------------------------------------------------
# SLA Gate: Catálogo de Razones para el Modal Bloqueante
# ---------------------------------------------------------------------------

@requests_bp.route('/api/requests/<int:request_id>/delay-reasons', methods=['GET'])
@login_required
@role_required('state_admin')
@check_permissions('manage_requests')
def get_delay_reasons_for_request(request_id):
    """
    Endpoint AJAX que devuelve el catálogo de razones disponibles
    para justificar una mora ANS en la Ficha Técnica (SLA Gate Modal).
    """
    from app.requests.services import get_delay_reasons
    reasons = get_delay_reasons()
    return jsonify({'reasons': reasons}), 200


# ---------------------------------------------------------------------------
# SLA Gate: Registrar Descargo Obligatorio de Retraso
# ---------------------------------------------------------------------------

@requests_bp.route('/api/requests/<int:request_id>/justify-delay', methods=['POST'])
@login_required
@role_required('state_admin')
@check_permissions('manage_requests')
@limiter.limit("2 per hour", methods=["POST"], key_func=lambda: f"justify_delay_{current_user.id}_{request.view_args.get('request_id')}")
@limiter.limit("1 per minute", methods=["POST"], key_func=lambda: f"justify_delay_{current_user.id}_{request.view_args.get('request_id')}")
@limiter.limit("5 per hour", methods=["POST"], key_func=lambda: f"justify_delay_user_{current_user.id}")
def justify_delay(request_id):
    """
    Endpoint AJAX (SLA Gate) para registrar el descargo formal de mora ANS.
    Cuenta con rate limit estricto por usuario y solicitud para mitigar spam.
    Requiere reason_id (int) y justification (str, mínimo 20 caracteres).
    Al completarse exitosamente, el bloqueo operativo de la solicitud se levanta.
    """
    from app.requests.services import submit_delay_justification

    data = request.get_json() or {}
    reason_id = data.get('reason_id')
    justification_text = data.get('justification', '')

    try:
        reason_id = int(reason_id)
    except (ValueError, TypeError):
        return jsonify({'success': False, 'message': 'reason_id inválido.'}), 400

    success, message, status_code = submit_delay_justification(
        request_id=request_id,
        admin_user=current_user,
        reason_id=reason_id,
        justification_text=justification_text
    )

    return jsonify({'success': success, 'message': message}), status_code


# ---------------------------------------------------------------------------
# Endpoints Alerta de Cumplimiento Post-Fecha Pautada (Spam de Cierre)
# ---------------------------------------------------------------------------

@requests_bp.route('/api/<int:request_id>/close-with-evidences', methods=['POST'])
@login_required
@role_required('state_admin')
@check_permissions('manage_requests')
@limiter.limit("10/hour")
def close_request_with_evidences_api(request_id):
    """
    Endpoint de cierre por evidencias: sube archivos (PDF/PNG/JPG) y cierra
    la solicitud con estatus Completada.
    Protegido contra IDOR territorial. Sin auditoría ni notificaciones.
    """
    from app.requests.services import get_admin_state_id, submit_closure_evidences
    from app.models.request_model import Request

    admin_state_id = get_admin_state_id(current_user)
    if not admin_state_id:
        return jsonify({'success': False, 'message': 'No posee asignación territorial válida.'}), 403

    # Verificar existencia y territorio
    req = Request.query.get(request_id)
    if not req:
        return jsonify({'success': False, 'message': 'Solicitud no encontrada.'}), 404

    try:
        req_state_id = req.institutional_staff.institution.parish.municipality.state_id
    except AttributeError:
        req_state_id = None

    if req_state_id != admin_state_id:
        return jsonify({'success': False, 'message': 'Violación territorial: No tiene permiso sobre este expediente.'}), 403

    if req.attended_by_id and req.attended_by_id != current_user.id:
        return jsonify({'success': False, 'message': 'Solo el administrador asignado a esta solicitud puede gestionar esta acción.'}), 403

    files = request.files.getlist('evidences') or request.files.getlist('evidences[]')
    if not files or not any(f.filename for f in files):
        if 'evidence' in request.files and request.files['evidence'].filename:
            files = [request.files['evidence']]
        else:
            return jsonify({'success': False, 'message': 'Debe adjuntar al menos un archivo de evidencia.'}), 400

    success, msg = submit_closure_evidences(request_id, files, current_user.id)
    status_code = 200 if success else 400
    return jsonify({'success': success, 'message': msg}), status_code


@requests_bp.route('/api/<int:request_id>/reschedule-closure', methods=['POST'])
@login_required
@role_required('state_admin')
@check_permissions('manage_requests')
@limiter.limit("10/hour")
def reschedule_closure_api(request_id):
    """
    Endpoint de reprogramación: registra justificación oficial y actualiza
    la fecha pautada a una fecha futura. Solo permite 1 reprogramación por solicitud.
    Protegido contra IDOR territorial. Sin auditoría ni notificaciones.
    """
    from app.requests.services import get_admin_state_id, submit_closure_reschedule
    from app.models.request_model import Request

    admin_state_id = get_admin_state_id(current_user)
    if not admin_state_id:
        return jsonify({'success': False, 'message': 'No posee asignación territorial válida.'}), 403

    req = Request.query.get(request_id)
    if not req:
        return jsonify({'success': False, 'message': 'Solicitud no encontrada.'}), 404

    try:
        req_state_id = req.institutional_staff.institution.parish.municipality.state_id
    except AttributeError:
        req_state_id = None

    if req_state_id != admin_state_id:
        return jsonify({'success': False, 'message': 'Violación territorial: No tiene permiso sobre este expediente.'}), 403

    if req.attended_by_id and req.attended_by_id != current_user.id:
        return jsonify({'success': False, 'message': 'Solo el administrador asignado a esta solicitud puede gestionar esta acción.'}), 403

    data = request.get_json(silent=True) or {}
    new_date = data.get('new_date')
    reason_id = data.get('reason_id')
    justification = data.get('justification')

    if not new_date or not reason_id or not justification:
        return jsonify({'success': False, 'message': 'Todos los campos son obligatorios.'}), 400

    try:
        reason_id = int(reason_id)
    except (ValueError, TypeError):
        return jsonify({'success': False, 'message': 'Motivo inválido.'}), 400

    success, msg = submit_closure_reschedule(
        request_id=request_id,
        new_date_str=new_date,
        reason_id=reason_id,
        justification_text=justification,
        user_id=current_user.id
    )
    status_code = 200 if success else 400
    return jsonify({'success': success, 'message': msg}), status_code


# ---------------------------------------------------------------------------
# Ruta Administrador Estadal: Reprogramar Jornada Formativa (US-42 / SR-F-022)
# ---------------------------------------------------------------------------

@requests_bp.route('/api/<int:id>/reschedule', methods=['POST'])
@requests_bp.route('/api/requests/<int:id>/reschedule', methods=['POST'])
@login_required
@role_required('state_admin', 'super_admin')
@check_permissions('manage_requests')
def api_reschedule_training(id):
    """
    Endpoint AJAX para la reprogramación técnica de una solicitud planificada (US-42 / SR-F-022).
    Aplica escudo IDOR territorial, valida formulario WTForms con regla de días hábiles futuros,
    catálogo de motivos y justificación mínima de 20 caracteres.
    """
    from flask import jsonify, request
    from werkzeug.datastructures import MultiDict
    from app.models.request_model import Request
    from app.models.reason_model import Reason
    from app.requests.forms import RescheduleRequestForm
    from app.requests.services import get_admin_state_id, reschedule_training_session

    # 1. Recuperar la solicitud y verificar existencia
    req = Request.query.get(id)
    if not req:
        return jsonify({'success': False, 'message': 'Solicitud no encontrada.'}), 404

    # 2. Escudo territorial contra IDOR
    user_roles = [assoc.role.name for assoc in current_user.roles_assoc] if current_user and current_user.roles_assoc else []
    is_super_admin = 'super_admin' in user_roles

    if not is_super_admin:
        admin_state_id = get_admin_state_id(current_user)
        try:
            req_state_id = req.institutional_staff.institution.parish.municipality.state_id
        except (AttributeError, IndexError):
            req_state_id = None

        if not admin_state_id or req_state_id != admin_state_id:
            return jsonify({'success': False, 'message': 'Acceso denegado: Violación de jurisdicción territorial.'}), 403

    # 3. Procesamiento y carga de formulario (JSON o FormData)
    if request.is_json:
        # CSRFProtect ya valida el encabezado X-CSRFToken en peticiones JSON
        formdata = MultiDict(request.get_json(silent=True) or {})
        form = RescheduleRequestForm(formdata=formdata, meta={'csrf': False})
    else:
        form = RescheduleRequestForm()

    # Poblar opciones del SelectField con el catálogo oficial
    form.reason_id.choices = [(r.id, r.name) for r in Reason.query.order_by(Reason.name.asc()).all()]

    # 4. Validación WTForms
    if form.validate():
        try:
            success, msg, data = reschedule_training_session(
                request_id=id,
                new_date=form.new_planned_for.data,
                reason_id=form.reason_id.data,
                justification=form.justification.data,
                admin_user=current_user
            )
            status_code = 200 if success else 400
            return jsonify({'success': success, 'message': msg, 'data': data}), status_code
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f"Error en api_reschedule_training (ID {id}): {e}")
            return jsonify({'success': False, 'message': 'Error interno al procesar la reprogramación.'}), 500

    # Si la validación falla, estructurar errores para el cliente
    return jsonify({
        'success': False,
        'message': 'Datos de reprogramación inválidos o incompletos. Verifique los campos requeridos.',
        'errors': form.errors
    }), 400


# ---------------------------------------------------------------------------
# Ruta Solicitante: Encuesta de Satisfacción Post-Cierre (US-51 / SR-F-019)
# ---------------------------------------------------------------------------


@requests_bp.route('/satisfaction-survey/<int:request_id>', methods=['GET', 'POST'])
def satisfaction_survey(request_id):
    """
    GET:  Valida precondiciones (STAT-007, sin evaluación previa, titularidad
          institucional) y renderiza satisfaction_survey.html.
          Aplica Opción 2: Autenticación estricta con redirección inteligente vía 'next'.
          NUNCA autologuea al usuario, garantizando máxima seguridad de la cuenta.
    POST: Recibe el formulario con token CSRF y persiste la evaluación llamando
          a submit_satisfaction_survey(). Retorna JSON para el fetch de JS.
    """
    from flask import flash, redirect, url_for, request, jsonify, render_template
    from flask_login import current_user
    from app.models.request_model import Request
    from app.models.rating_model import Rating
    from app.models.user_model import User
    from app.requests.forms import SatisfactionSurveyForm
    from app.requests.services import submit_satisfaction_survey

    # --- 1. Verificación de Autenticación y Rol (Opción 2: Login Seguro con Next) ---
    target_next = url_for('requests.satisfaction_survey', request_id=request_id)

    if not current_user.is_authenticated:
        flash("Para evaluar esta jornada formativa, por favor inicia sesión con las credenciales de tu institución educativa.", "info")
        return redirect(url_for('auth.login', next=target_next))

    has_applicant_role = any(
        (assoc.role.name == 'applicant') for assoc in (current_user.roles_assoc or [])
    )
    if not has_applicant_role:
        role_name = current_user.roles_assoc[0].role.name if (current_user.roles_assoc and len(current_user.roles_assoc) > 0) else 'state_admin'
        flash("Has iniciado sesión como funcionario de CORPOELEC. Esta encuesta de satisfacción corresponde exclusivamente a la institución educativa solicitante.", "info")
        return redirect(url_for(f'home_{role_name}'))

    user = User.query.get(current_user.id)
    if not user or not user.person or not user.person.institutional_staff:
        flash("Su usuario no posee afiliación institucional activa para evaluar solicitudes.", "warning")
        return redirect(url_for('home_applicant'))

    # --- 2. Verificación de titularidad institucional (Anti-IDOR) ---
    user_institution_id = user.person.institutional_staff[0].institution_id
    req = Request.query.get_or_404(request_id)

    if req.institutional_staff.institution_id != user_institution_id:
        flash("Acceso restringido: Esta jornada de formación pertenece a otra institución educativa.", "warning")
        return redirect(url_for('requests.applicant_dashboard'))

    # --- 3. Validación de estado operativo (solo STAT-007) ---
    if req.status.status_code != 'STAT-007':
        flash("Esta solicitud no se encuentra en estado Completado.", "warning")
        return redirect(url_for('requests.applicant_dashboard'))

    # --- 4. Control de evaluación previa ---
    already_rated = Rating.query.filter_by(request_id=request_id).first()
    if already_rated:
        flash("survey_already_done", "survey_done")
        return redirect(url_for('requests.applicant_dashboard'))

    form = SatisfactionSurveyForm()

    # --- 5. Procesamiento POST ---
    if request.method == 'POST':
        if not form.validate_on_submit():
            errors = [msg for field in form.errors.values() for msg in field]
            return jsonify({
                'success': False,
                'message': errors[0] if errors else "Datos del formulario inválidos."
            }), 400

        success, message, status_code = submit_satisfaction_survey(
            request_id=request_id,
            form=form,
            user=user
        )
        return jsonify({'success': success, 'message': message}), status_code

    # --- 6. Renderizado GET ---
    return render_template(
        'requests/satisfaction_survey.html',
        form=form,
        req=req
    )


# ---------------------------------------------------------------------------
# Endpoints API: Bitácora de Seguimiento Transversal (US-45)
# ---------------------------------------------------------------------------

@requests_bp.route('/api/requests/<int:id>/tracking-note', methods=['POST'])
@login_required
def api_add_tracking_note(id):
    """
    Endpoint AJAX para registrar una observación o nota humana en la bitácora transversal (US-45).
    Aplica verificación estricta Anti-IDOR (solicitante del plantel, facilitador regional o super_admin)
    y sanitización contra inyecciones XSS.
    """
    from app.models.request_model import Request
    from app.requests.services import get_admin_state_id, add_tracking_note

    req = Request.query.get(id)
    if not req:
        return jsonify({'success': False, 'message': 'Expediente no encontrado.'}), 404

    # Verificación de roles y jurisdicción (Anti-IDOR)
    user_roles = [assoc.role.name for assoc in current_user.roles_assoc] if current_user.roles_assoc else []
    is_super_admin = 'super_admin' in user_roles
    is_state_admin = 'state_admin' in user_roles
    is_applicant = 'applicant' in user_roles

    if is_super_admin:
        return jsonify({
            'success': False,
            'message': 'Modo supervisión: El Super Administrador solo puede consultar la bitácora en modo lectura.'
        }), 403

    if is_state_admin:
        admin_state_id = get_admin_state_id(current_user)
        try:
            req_state_id = req.institutional_staff.institution.parish.municipality.state_id
        except AttributeError:
            req_state_id = None
        if not admin_state_id or req_state_id != admin_state_id:
            return jsonify({'success': False, 'message': 'Violación territorial: No tiene permiso sobre este expediente.'}), 403
        if not req.attended_by_id or req.attended_by_id != current_user.id:
            return jsonify({
                'success': False,
                'message': 'Solo el facilitador titular asignado puede registrar notas en este expediente.'
            }), 403
    elif is_applicant:
        user = User.query.get(current_user.id)
        if not user or not user.person or not user.person.institutional_staff:
            return jsonify({'success': False, 'message': 'No posee afiliación institucional válida.'}), 403
        user_inst_id = user.person.institutional_staff[0].institution_id
        if not req.institutional_staff or req.institutional_staff.institution_id != user_inst_id:
            return jsonify({'success': False, 'message': 'Acceso denegado: El expediente no pertenece a su institución.'}), 403
    else:
        return jsonify({'success': False, 'message': 'Rol no autorizado para interactuar en la bitácora.'}), 403

    data = request.get_json(silent=True) or {}
    message_text = data.get('message', '')

    success, message, note_data = add_tracking_note(
        request_id=id,
        note_text=message_text,
        user=current_user
    )

    status_code = 201 if success else 400
    return jsonify({
        'success': success,
        'message': message,
        'note': note_data
    }), status_code


@requests_bp.route('/api/requests/<int:id>/trackings', methods=['GET'])
@login_required
def api_get_request_trackings(id):
    """
    Endpoint AJAX para recuperar la cronología completa de la bitácora en JSON (US-45).
    Aplica verificación estricta Anti-IDOR.
    """
    from app.models.request_model import Request
    from app.requests.services import get_admin_state_id, get_request_timeline

    req = Request.query.get(id)
    if not req:
        return jsonify({'success': False, 'message': 'Expediente no encontrado.'}), 404

    # Verificación de roles y jurisdicción (Anti-IDOR)
    user_roles = [assoc.role.name for assoc in current_user.roles_assoc] if current_user.roles_assoc else []
    is_super_admin = 'super_admin' in user_roles
    is_state_admin = 'state_admin' in user_roles
    is_applicant = 'applicant' in user_roles

    if not is_super_admin:
        if is_state_admin:
            admin_state_id = get_admin_state_id(current_user)
            try:
                req_state_id = req.institutional_staff.institution.parish.municipality.state_id
            except AttributeError:
                req_state_id = None
            if not admin_state_id or req_state_id != admin_state_id:
                return jsonify({'success': False, 'message': 'Violación territorial: No tiene permiso sobre este expediente.'}), 403
        elif is_applicant:
            user = User.query.get(current_user.id)
            if not user or not user.person or not user.person.institutional_staff:
                return jsonify({'success': False, 'message': 'No posee afiliación institucional válida.'}), 403
            user_inst_id = user.person.institutional_staff[0].institution_id
            if not req.institutional_staff or req.institutional_staff.institution_id != user_inst_id:
                return jsonify({'success': False, 'message': 'Acceso denegado: El expediente no pertenece a su institución.'}), 403
        else:
            return jsonify({'success': False, 'message': 'Rol no autorizado para consultar la bitácora.'}), 403

    timeline = get_request_timeline(id)
    return jsonify({
        'success': True,
        'trackings': timeline,
        'count': len(timeline)
    }), 200

# ---------------------------------------------------------------------------
# Endpoint API: Finalización Formal y Archivado Histórico (US-48 / SR-F-019)
# ---------------------------------------------------------------------------

@requests_bp.route('/api/<int:id>/complete', methods=['POST'])
@requests_bp.route('/api/requests/<int:id>/complete', methods=['POST'])
@login_required
@role_required('state_admin', 'super_admin')
@check_permissions('manage_requests')
def api_complete_training_request(id):
    """
    Endpoint AJAX para la culminación formal y pase a archivo histórico de una solicitud.
    """
    from flask import jsonify
    from app.requests.services import complete_training_request

    success, message, payload, status_code = complete_training_request(
        request_id=id,
        admin_user=current_user
    )

    return jsonify({
        'success': success,
        'message': message,
        'data': payload
    }), status_code

# ---------------------------------------------------------------------------
# Portal Público de Validación de Autenticidad QR (US-52)
# ---------------------------------------------------------------------------

@requests_bp.route('/verify/<string:token>', methods=['GET'])
@limiter.limit("30 per minute")
def verify_document_token(token: str):
    """
    US-52: Portal público y ligero de certificación de autenticidad documental mediante Código QR.
    - Acceso abierto sin sesión (@login_required OMITIDO).
    - Rate limiting estricto por IP (máximo 30 peticiones/minuto) para mitigar fuerza bruta / scraping.
    - Validación rápida de formato hexadecimal de 64 caracteres (fast-fail).
    - Renderiza credencial institucional verde si el documento es genuino (HTTP 200).
    - Renderiza alerta roja institucional si el token es inexistente o fue alterado (HTTP 404).
    """
    import re
    from datetime import datetime, timezone, timedelta
    from app.requests.services import validate_document_qr_token

    # Marca de tiempo de la consulta en tiempo real (Hora legal de Venezuela America/Caracas)
    from app.utils.timezone import get_caracas_now
    now_vzla = get_caracas_now()
    query_timestamp = now_vzla.strftime("%d/%m/%Y a las %I:%M:%S %p")

    # 1. Fast-Fail: Validación sintáctica de 64 caracteres alfanuméricos hexadecimales
    clean_token = (token or '').strip()
    if not re.fullmatch(r'^[a-fA-F0-9]{64}$', clean_token):
        return render_template(
            'public/verify_document.html',
            is_valid=False,
            token=clean_token,
            query_timestamp=query_timestamp,
            error_message="El formato del código escaneado no cumple con el estándar criptográfico institucional."
        ), 404

    # 2. Búsqueda indexada en base de datos
    document_data = validate_document_qr_token(clean_token)

    # 3. Respuesta según legitimidad
    if not document_data:
        return render_template(
            'public/verify_document.html',
            is_valid=False,
            token=clean_token,
            query_timestamp=query_timestamp,
            error_message="El código de verificación escaneado no corresponde a ningún registro auténtico emitido por la Corporación Eléctrica Nacional (CORPOELEC). Si sospecha de una falsificación, comuníquese con la Gerencia General de UREE."
        ), 404

    return render_template(
        'public/verify_document.html',
        is_valid=True,
        doc=document_data,
        query_timestamp=query_timestamp
    ), 200

# ---------------------------------------------------------------------------
# Endpoints API: Custodia y Gestión de Evidencias Digitales 
# ---------------------------------------------------------------------------

@requests_bp.route('/api/<int:id>/evidences/upload', methods=['POST'])
@requests_bp.route('/api/requests/<int:id>/evidences/upload', methods=['POST'])
@login_required
@role_required('state_admin', 'super_admin')
def api_upload_request_evidence(id):
    """
    Endpoint AJAX para la subida y custodia segura de evidencias probatorias.
    """
    from app.requests.services import attach_request_evidence

    if 'file' not in request.files and 'evidence' not in request.files and not request.files:
        return jsonify({
            'success': False,
            'message': 'No se ha proporcionado ningún archivo para adjuntar.'
        }), 400

    file_obj = request.files.get('file') or request.files.get('evidence')
    if not file_obj and request.files:
        file_obj = next(iter(request.files.values()), None)

    if not file_obj or not file_obj.filename or file_obj.filename.strip() == '':
        return jsonify({
            'success': False,
            'message': 'Debe seleccionar un archivo válido para adjuntar como evidencia.'
        }), 400

    success, message, payload, status_code = attach_request_evidence(
        request_id=id,
        file_obj=file_obj,
        user=current_user
    )

    return jsonify({
        'success': success,
        'message': message,
        'evidence': payload
    }), status_code


@requests_bp.route('/api/evidences/<int:evidence_id>', methods=['DELETE'])
@requests_bp.route('/api/requests/evidences/<int:evidence_id>', methods=['DELETE'])
@requests_bp.route('/api/evidences/<int:evidence_id>/delete', methods=['POST'])
@login_required
@role_required('state_admin', 'super_admin')
def api_delete_request_evidence(evidence_id):
    """
    Endpoint AJAX para la supresión controlada de una evidencia probatoria.
    """
    from app.requests.services import delete_request_evidence

    success, message, payload, status_code = delete_request_evidence(
        evidence_id=evidence_id,
        user=current_user
    )

    return jsonify({
        'success': success,
        'message': message,
        'data': payload
    }), status_code


# ---------------------------------------------------------------------------
# Rutas Historial de Solicitudes y Descarga de Informe Técnico con QR (US-50)
# ---------------------------------------------------------------------------


@requests_bp.route('/history', methods=['GET'])
@login_required
@role_required('applicant')
@check_permissions('create_request')
def applicant_history():
    """
    Renderiza la vista de expedientes archivados para el directivo escolar (US-50).
    Aplica aislamiento institucional estricto. Modo solo lectura.
    """
    from app.requests.services import get_historical_requests
    from app.models.status_model import Status

    page = request.args.get('page', 1, type=int)
    filters = {
        'search': request.args.get('search', ''),
        'status': request.args.get('status', ''),
        'date_from': request.args.get('date_from', ''),
        'date_to': request.args.get('date_to', '')
    }

    pagination = get_historical_requests(current_user, filters=filters, page=page, per_page=10)
    statuses = Status.query.filter(Status.status_code.in_(['STAT-007', 'STAT-009'])).all()

    return render_template(
        'requests/applicant_history.html',
        pagination=pagination,
        requests=pagination.items,
        filters=filters,
        statuses=statuses
    )


@requests_bp.route('/state-history', methods=['GET'])
@login_required
@role_required('state_admin', 'super_admin')
@check_permissions('manage_requests')
def state_admin_history():
    """
    Renderiza la vista de expedientes archivados para la administración estadal y nacional (US-50).
    Aplica aislamiento territorial para state_admin y filtro nacional para super_admin.
    """
    from app.requests.services import get_historical_requests, get_admin_state_id
    from app.models.status_model import Status
    from app.models.municipality_model import Municipality
    from app.models.state_model import State

    user_roles = [assoc.role.name for assoc in current_user.roles_assoc] if current_user.roles_assoc else []
    is_super_admin = 'super_admin' in user_roles

    default_state_id = get_admin_state_id(current_user) if is_super_admin else None
    if is_super_admin:
        if 'state_id' not in request.args:
            state_filter_val = str(default_state_id) if default_state_id else 'all'
        else:
            raw_state = request.args.get('state_id', '').strip()
            state_filter_val = raw_state if raw_state.isdigit() else 'all'
    else:
        state_filter_val = request.args.get('state_id', '')

    selected_state = None
    if is_super_admin:
        selected_state = int(state_filter_val) if (state_filter_val and str(state_filter_val).isdigit()) else None

    page = request.args.get('page', 1, type=int)
    filters = {
        'search': request.args.get('search', ''),
        'status': request.args.get('status', ''),
        'municipality_id': request.args.get('municipality_id', '') if (not is_super_admin or selected_state) else '',
        'state_id': state_filter_val,
        'date_from': request.args.get('date_from', ''),
        'date_to': request.args.get('date_to', '')
    }

    pagination = get_historical_requests(current_user, filters=filters, page=page, per_page=10)
    statuses = Status.query.filter(Status.status_code.in_(['STAT-007', 'STAT-009'])).all()

    states = []
    if is_super_admin:
        states = State.query.order_by(State.name.asc()).all()
        if selected_state:
            municipalities = Municipality.query.filter_by(state_id=selected_state).order_by(Municipality.name.asc()).all()
        else:
            municipalities = []
    else:
        admin_state_id = get_admin_state_id(current_user)
        municipalities = Municipality.query.filter_by(state_id=admin_state_id).order_by(Municipality.name.asc()).all() if admin_state_id else []

    return render_template(
        'requests/state_history.html',
        pagination=pagination,
        requests=pagination.items,
        filters=filters,
        statuses=statuses,
        municipalities=municipalities,
        states=states,
        is_super_admin=is_super_admin,
        default_state_id=default_state_id
    )


@requests_bp.route('/history/<int:id>', methods=['GET'])
@requests_bp.route('/state-history/<int:id>', methods=['GET'])
@login_required
@verify_request_access
def historical_request_detail(id):
    """
    Renderiza la ficha técnica histórica de solo lectura (US-50).
    Presenta resumen de la labor formativa, galería de evidencias custodiadas
    y botón de descarga del informe técnico con validación criptográfica QR.
    Totalmente libre de formularios o botones de mutación de datos.
    """
    from app.requests.services import get_historical_request_detail

    detail = get_historical_request_detail(id, current_user)
    user_roles = [assoc.role.name for assoc in current_user.roles_assoc] if current_user.roles_assoc else []
    is_applicant = 'applicant' in user_roles and 'super_admin' not in user_roles and 'state_admin' not in user_roles

    back_url = url_for('requests.applicant_history') if is_applicant else url_for('requests.state_admin_history')

    return render_template(
        'requests/state_history_detail.html',
        detail=detail,
        req=detail['request'],
        is_applicant=is_applicant,
        back_url=back_url
    )


@requests_bp.route('/download-report/<int:id>', methods=['GET'])
@login_required
@verify_request_access
def download_request_report(id):
    """
    Compila y descarga el Informe Técnico Final Oficial en formato PDF (US-50 / SR-F-026).
    Valida estrictamente estado STAT-007 (Completado).
    Estampa Código QR de validación y asienta evento en la bitácora forense.
    """
    from app.models.request_model import Request
    from app.utils.pdf_generator import generate_completion_report_pdf
    from app.binnacle.services import BinnacleService
    from app.binnacle.types import AuditModule, AuditAction, AuditStatus

    req = Request.query.get_or_404(id)

    # Restricción de Negocio: Solo solicitudes completadas
    if req.status.status_code != 'STAT-007':
        abort(422, description="El Informe Técnico Oficial solo está disponible para solicitudes completadas (STAT-007).")

    try:
        pdf_buffer = generate_completion_report_pdf(req)

        # Registro de Auditoría Forense
        try:
            BinnacleService.create_log_entry(
                module=AuditModule.REQUESTS.value,
                action_type=AuditAction.DESCARGA_REGISTRO.value,
                description=f"Descarga de Informe Técnico Oficial para la solicitud {req.request_code}",
                target_table="sages.requests",
                record_id=req.id,
                status=AuditStatus.COMPLETADO.value
            )
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(f"No se pudo registrar la descarga en binnacle para solicitud {req.id}: {e}")

        import re as _re
        import unicodedata
        inst_name = req.institutional_staff.institution.institution_name if (req.institutional_staff and req.institutional_staff.institution) else "Institucional"
        normalized = unicodedata.normalize('NFKD', inst_name).encode('ASCII', 'ignore').decode('ASCII')
        clean_name = _re.sub(r'[^a-zA-Z0-9]+', '_', normalized).strip('_')[:35]
        req_code = req.request_code or f"SOL-{req.id}"
        doc_filename = f"Informe_Tecnico_{req_code}_{clean_name}.pdf" if clean_name else f"Informe_Tecnico_{req_code}.pdf"

        response = send_file(
            pdf_buffer,
            mimetype='application/pdf',
            as_attachment=True,
            download_name=doc_filename
        )
        response.headers['Content-Disposition'] = f'attachment; filename="{doc_filename}"'
        return response

    except Exception as e:
        import logging
        logging.getLogger(__name__).error(f"Error generando informe PDF para solicitud {req.id}: {e}", exc_info=True)
        abort(500, description="Error interno al compilar el informe técnico oficial. Intente nuevamente.")


# ---------------------------------------------------------------------------
# Comando CLI para Cron / Systemd Timer: Evaluación Proactiva de SLA
# ---------------------------------------------------------------------------

@requests_bp.cli.command('check-sla')
def check_sla_cli():
    """
    Evalúa proactivamente transiciones cronológicas y alertas SLA sobre
    solicitudes activas sin requerir peticiones HTTP.
    Uso: flask requests check-sla
    """
    import click
    from app.requests.services import run_proactive_sla_check

    summary = run_proactive_sla_check()
    click.echo(
        f"[SAGES SLA] Revisadas: {summary['checked']} | "
        f"Transicionadas a En Proceso (STAT-006): {summary['transitioned']} | "
        f"Caducadas (STAT-009): {summary.get('expired', 0)}"
    )

