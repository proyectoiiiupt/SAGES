import threading
from datetime import datetime, timezone, timedelta
from app.utils.timezone import CARACAS_TZ, get_caracas_now, get_caracas_today, to_caracas_time, caracas_date_range_to_utc
from sqlalchemy import func, case, or_, and_, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload
from app.extensions import db
from app.models.request_model import Request
from app.models.institutional_staff_model import InstitutionalStaff
from app.models.institution_model import Institution
from app.models.parish_model import Parish
from app.models.municipality_model import Municipality
from app.models.state_model import State
from app.models.user_model import User
from app.models.status_model import Status
from app.models.training_model import Training
from app.models.request_planning_model import RequestPlanning
from app.models.request_justification_model import RequestJustification
from app.notifications.services import NotificationService
from app.notifications.enums import NotificationEvent

# ---------------------------------------------------------------------------
# Constantes Globales del Ciclo de Vida y SLA (ANS)
# ---------------------------------------------------------------------------
SLA_ATTENTION_HOURS = 72        # 3 días para atender STAT-003
SLA_EXECUTION_DAYS = 10         # 10 días normativos desde accepted_at
MAX_RESCHEDULES = 2             # Máximo 2 reprogramaciones (Workspace + Cierre)
MAX_LIFECYCLE_DAYS = 30         # Techo duro: ninguna fecha puede pasar de created_at + 30d
AUTO_EXPIRE_GRACE_DAYS = 3      # 72h de gracia tras el día 30 antes de caducar


def _validate_lifecycle_date(req, target_date, planning=None, is_reschedule: bool = False) -> tuple[bool, str]:
    """
    Valida que una fecha planificada o reprogramada sea día hábil futuro,
    no supere el techo duro de MAX_LIFECYCLE_DAYS desde created_at, y respete
    el cupo global de MAX_RESCHEDULES.
    """
    from app.utils.holidays import is_venezuela_holiday

    today = get_caracas_today()
    created_ref = to_caracas_time(req.created_at).date() if req.created_at else today
    lifecycle_limit = created_ref + timedelta(days=MAX_LIFECYCLE_DAYS)

    if today > lifecycle_limit:
        return False, f"El expediente superó el plazo máximo de {MAX_LIFECYCLE_DAYS} días. Debe cerrarlo con evidencias o cancelarlo."
    if target_date <= today:
        return False, "La fecha debe ser estrictamente posterior al día de hoy."
    if target_date.weekday() >= 5:
        return False, "La fecha debe ser un día hábil (lunes a viernes)."
    if is_venezuela_holiday(target_date):
        return False, "La fecha seleccionada corresponde a un día feriado nacional."
    if target_date > lifecycle_limit:
        return False, f"La fecha no puede exceder el tope máximo del ciclo ({lifecycle_limit.strftime('%d/%m/%Y')}, {MAX_LIFECYCLE_DAYS} días desde la solicitud)."
    if is_reschedule and planning and (planning.rescheduled_count or 0) >= MAX_RESCHEDULES:
        return False, f"Se alcanzó el límite de {MAX_RESCHEDULES} reprogramaciones. Debe cerrar con evidencias o cancelar."
    return True, ""


def evaluate_request_sla(req, now_local=None) -> dict:
    """
    Evalúa de forma centralizada el estado de mora ANS de una solicitud usando
    anclas temporales inmutables (created_at, execution_deadline, planned_for)
    y separación estricta de justificaciones por fase.
    """
    if now_local is None:
        now_local = get_caracas_now()

    today = now_local.date()
    status_code = req.status.status_code if req.status else ''
    if getattr(req, 'historical', False) or status_code not in ('STAT-003', 'STAT-004', 'STAT-005', 'STAT-006'):
        return {
            'is_delayed': False,
            'has_delay_block': False,
            'has_phase_justification': False,
            'has_pending_demand': False,
            'justification_type': None,
            'lifecycle_exceeded': False,
        }

    created_local = to_caracas_time(req.created_at) if req.created_at else now_local
    lifecycle_limit = created_local.date() + timedelta(days=MAX_LIFECYCLE_DAYS)
    lifecycle_exceeded = today > lifecycle_limit

    active_plan = None
    if getattr(req, 'plannings', None):
        plans_with_date = [p for p in req.plannings if p.planned_for]
        active_plan = max(plans_with_date, key=lambda p: p.planned_for) if plans_with_date else req.plannings[0]

    is_delayed = False
    if status_code == 'STAT-003':
        hours_diff = (now_local - created_local).total_seconds() / 3600.0
        is_delayed = (hours_diff > SLA_ATTENTION_HOURS) or lifecycle_exceeded
        expected_types = ('RETRASO_ATENCION', 'RETRASO')
        just_type = 'RETRASO_ATENCION'
    else:
        deadline_exceeded = False
        planned_exceeded = False
        if active_plan and active_plan.execution_deadline:
            deadline_dt = active_plan.execution_deadline
            deadline_d = to_caracas_time(deadline_dt).date() if getattr(deadline_dt, 'tzinfo', None) else deadline_dt.date() if hasattr(deadline_dt, 'date') else deadline_dt
            deadline_exceeded = today > deadline_d
        if active_plan and active_plan.planned_for:
            pf = active_plan.planned_for
            pf_d = pf.date() if hasattr(pf, 'date') else pf
            planned_exceeded = today > pf_d
        if not active_plan and req.created_at:
            hours_diff = (now_local - created_local).total_seconds() / 3600.0
            deadline_exceeded = hours_diff > (SLA_EXECUTION_DAYS * 24)

        is_delayed = lifecycle_exceeded or deadline_exceeded or planned_exceeded
        expected_types = ('RETRASO_EJECUCION', 'RETRASO')
        just_type = 'RETRASO_EJECUCION'

    latest_just_dt = None
    has_phase_just = False
    for just in (getattr(req, 'justifications', None) or []):
        if just.justification_type in expected_types:
            has_phase_just = True
            j_dt = getattr(just, 'created_at', None)
            if j_dt is not None:
                if j_dt.tzinfo is None:
                    j_dt = j_dt.replace(tzinfo=timezone.utc)
                if latest_just_dt is None or j_dt > latest_just_dt:
                    latest_just_dt = j_dt

    latest_demand_dt = None
    has_any_demand = False
    accepted_dt = None
    if status_code in ['STAT-004', 'STAT-005', 'STAT-006'] and active_plan and getattr(active_plan, 'accepted_at', None):
        accepted_dt = active_plan.accepted_at
        if accepted_dt.tzinfo is None:
            accepted_dt = accepted_dt.replace(tzinfo=timezone.utc)

    steps = getattr(req, 'tracking_steps', None) or getattr(req, 'trackings', None) or []
    for t in steps:
        if 'exigencia formal' in (t.messages or '').lower():
            t_dt = getattr(t, 'created_at', None)
            if t_dt is not None and t_dt.tzinfo is None:
                t_dt = t_dt.replace(tzinfo=timezone.utc)
            if accepted_dt is not None and t_dt is not None and t_dt < accepted_dt:
                continue
            has_any_demand = True
            if t_dt is not None:
                if latest_demand_dt is None or t_dt > latest_demand_dt:
                    latest_demand_dt = t_dt

    has_pending_demand = False
    if has_any_demand:
        if not has_phase_just:
            has_pending_demand = True
        elif latest_demand_dt is not None and latest_just_dt is not None and latest_demand_dt > latest_just_dt:
            has_pending_demand = True

    has_delay_block = (is_delayed and not has_phase_just) or has_pending_demand

    return {
        'is_delayed': is_delayed,
        'has_delay_block': has_delay_block,
        'has_phase_justification': has_phase_just,
        'has_pending_demand': has_pending_demand,
        'justification_type': just_type if has_delay_block else None,
        'lifecycle_exceeded': lifecycle_exceeded,
    }

def _get_request_state_id(req: Request) -> int | None:
    """Obtiene de forma segura el ID del Estado geográfico de la institución solicitante."""
    try:
        if req and req.institutional_staff and req.institutional_staff.institution:
            inst = req.institutional_staff.institution
            if inst.parish and inst.parish.municipality:
                return inst.parish.municipality.state_id
    except Exception:
        pass
    return None

class RequestAlreadyClaimedException(Exception):
    """Excepción lanzada cuando un administrador intenta atender una solicitud que ya fue tomada concurrentemente."""
    pass

# ---------------------------------------------------------------------------
# Bloque Solicitante
# ---------------------------------------------------------------------------

def get_applicant_active_requests(user_id):
    """
    Obtiene las solicitudes activas de la institución a la que pertenece el usuario solicitante.
    Aplica carga ansiosa (joinedload) para evitar consultas N+1 al renderizar.
    """
    user = User.query.get(user_id)
    
    # Validamos que el usuario tenga asociación con el personal institucional
    if not user or not user.person or not user.person.institutional_staff:
        return []
        
    institution_id = user.person.institutional_staff[0].institution_id
    
    # Códigos de estados considerados de cierre
    closed_status = ['STAT-007', 'STAT-008', 'STAT-009']

    # Consulta optimizada con SQLAlchemy
    requests = Request.query.join(InstitutionalStaff).join(
        Status, Request.status_id == Status.id
    ).filter(
        InstitutionalStaff.institution_id == institution_id,
        Request.historical == False,
        Status.status_code.notin_(closed_status)
    ).options(
        joinedload(Request.training).joinedload(Training.training_module),
        joinedload(Request.status),
        joinedload(Request.plannings)
    ).order_by(Request.updated_at.desc()).all()
    
    return requests


def check_request_duplicity(institution_id: int, training_id: int) -> dict:
    """
    Verifica de forma cruzada si una Institución Educativa ya posee una solicitud activa
    sobre un tema formativo específico (Validación Institucional, no personal).
    """
    closed_status = ['STAT-007', 'STAT-008', 'STAT-009']
    
    existing = Request.query.join(InstitutionalStaff).join(
        Status, Request.status_id == Status.id
    ).filter(
        InstitutionalStaff.institution_id == institution_id,
        Request.training_id == training_id,
        Request.historical == False,
        Status.status_code.notin_(closed_status)
    ).first()
    
    if existing:
        return {
            "is_duplicate": True,
            "code": existing.request_code,
            "status": existing.status.status_name
        }
    return {"is_duplicate": False}

def _generate_request_code() -> str:
    """Genera un código correlativo único (REQ-YYYY-XXXXX) para la solicitud."""
    year = datetime.now().year
    prefix = f"REQ-{year}-"
    
    last_req = Request.query.filter(Request.request_code.like(f"{prefix}%")).order_by(Request.id.desc()).first()
    if last_req and last_req.request_code.startswith(prefix):
        # Extraemos el correlativo final
        last_num = int(last_req.request_code.replace(prefix, ""))
        new_num = last_num + 1
    else:
        new_num = 1
        
    return f"{prefix}{new_num:05d}"


def get_active_training_for_request(training_id) -> Training | None:
    """
    Retorna el tema formativo únicamente si existe, no ha sido eliminado lógicamente
    (deleted_at IS NULL), posee estatus Activo (STAT-001) y pertenece a un
    módulo rector activo (is_active = True).
    """
    from app.models.training_module_model import TrainingModule

    if isinstance(training_id, bool) or training_id is None:
        return None
    try:
        parsed_id = int(training_id)
    except (TypeError, ValueError):
        return None
    if parsed_id <= 0:
        return None

    return (
        Training.query
        .join(Status, Training.status_id == Status.id)
        .join(TrainingModule, Training.training_module_id == TrainingModule.id)
        .filter(
            Training.id == parsed_id,
            Training.deleted_at.is_(None),
            Status.status_code == 'STAT-001',
            TrainingModule.is_active.is_(True),
        )
        .first()
    )


def create_training_request(user_id: int, training_id: int, description: str) -> tuple[bool, str, int]:
    """
    Registra una nueva solicitud (Wizard US-34) de forma transaccional.
    Valida la existencia del usuario, asociación institucional, vigencia del tema formativo
    (STAT-001, no eliminado y módulo activo) y duplicidad.
    Tras guardar, compila el Ticket PDF y dispara el correo asíncrono.
    """
    user = User.query.get(user_id)
    
    if not user or not user.person or not user.person.institutional_staff:
        return False, "Usuario no autorizado o sin afiliación institucional.", 0
        
    institutional_staff_id = user.person.institutional_staff[0].id
    institution_id = user.person.institutional_staff[0].institution_id
    
    # 1. Bloqueo pesimista sobre la institución para serializar radicaciones concurrentes
    # (Cierra la brecha entre check_request_duplicity por institution_id y el índice uq_request_anti_duplicidad)
    db.session.query(Institution.id).filter(Institution.id == institution_id).with_for_update().first()

    # 1a. Validación de vigencia del tema formativo (STAT-001, deleted_at IS NULL y módulo activo)
    active_training = get_active_training_for_request(training_id)
    if not active_training:
        db.session.rollback()
        return False, "El tema formativo seleccionado no está disponible o se encuentra inactivo. Por favor, seleccione un tema activo.", 0

    # 1b. Validación anti-duplicidad (Institucional) bajo bloqueo
    duplicity_check = check_request_duplicity(institution_id, active_training.id)
    
    if duplicity_check.get("is_duplicate"):
        db.session.rollback()
        return False, f"Su institución educativa ya posee una solicitud activa para este mismo tema formativo (Trámite: {duplicity_check.get('code')}). Por favor, elija un tema distinto.", 0
        
    # 2. Buscar Estatus inicial 'Nuevo' (STAT-003)
    status_new = Status.query.filter_by(status_code='STAT-003').first()
    if not status_new:
        db.session.rollback()
        return False, "Error interno de sistema: Código de estado inicial no encontrado.", 0
        
    # 3. Transacción atómica
    try:
        from app.utils.qr_generator import generate_verification_token
        new_request = Request(
            request_code=_generate_request_code(),
            institutional_staff_id=institutional_staff_id,
            training_id=training_id,
            description=description.strip(),
            status_id=status_new.id,
            historical=False
        )
        db.session.add(new_request)
        db.session.flush()
        new_request.verification_token = generate_verification_token(new_request.request_code, new_request.id)
        new_request._skip_auto_audit = True
        db.session.commit()

        # Auditoría transversal de radicación
        try:
            from app.binnacle.services import BinnacleService
            from app.binnacle.types import AuditModule, AuditAction, AuditStatus
            BinnacleService.create_log_entry(
                module=AuditModule.REQUESTS.value,
                action_type=AuditAction.RADICAR_SOLICITUD.value,
                description=f"Nueva solicitud de formación radicada: {new_request.request_code}",
                target_table='sages.requests',
                record_id=new_request.id,
                new_values={
                    'request_code': new_request.request_code,
                    'training_id': training_id,
                    'institutional_staff_id': institutional_staff_id,
                    'status_code': 'STAT-003'
                },
                status=AuditStatus.COMPLETADO.value
            )
        except Exception as audit_err:
            import logging
            logging.getLogger(__name__).warning(f"No se pudo registrar bitácora en create_training_request: {audit_err}")
        
        # 4. Compilación de PDF y Despacho Asíncrono de Correo
        try:
            from app.utils.pdf_generator import generate_receipt_ticket_pdf
            from app.utils.email_utils import send_request_receipt_email
            
            pdf_buffer, _ = generate_receipt_ticket_pdf(new_request)
            pdf_bytes = pdf_buffer.read()
            
            full_name = f"{user.person.first_name} {user.person.last_name}"
            institution_name = user.person.institutional_staff[0].institution.institution_name
            
            send_request_receipt_email(
                to_email=user.person.email,
                full_name=full_name,
                institution_name=institution_name,
                request_code=new_request.request_code,
                pdf_bytes=pdf_bytes
            )
        except Exception as e:
            # Tolerancia a fallos: Si el correo falla, la solicitud sigue siendo válida en la base de datos
            import logging
            logging.getLogger(__name__).error(f"Fallo al emitir comprobante para {new_request.request_code}: {e}")

        # 5. Notificación In-App: Nueva solicitud registrada para atención estadal
        try:
            inst_state_id = _get_request_state_id(new_request)
            training_label = (
                getattr(new_request.training, 'name', None) or 
                getattr(new_request.training, 'training_name', 'Formación solicitada')
            )
            NotificationService.notify_role(
                role_name="state_admin",
                event=NotificationEvent.REQUEST_CREATED,
                context={
                    "request_code": new_request.request_code,
                    "institution_name": user.person.institutional_staff[0].institution.institution_name,
                    "training_name": training_label,
                    "_display": [
                        ("Código de Solicitud", new_request.request_code),
                        ("Institución", user.person.institutional_staff[0].institution.institution_name),
                        ("Taller Solicitado", training_label),
                    ],
                },
                state_id=inst_state_id,
                redirect_url=f"/requests/{new_request.id}/detail",
                action_text="Revisar Solicitud"
            )
        except Exception as notif_err:
            import logging
            logging.getLogger(__name__).warning(f"No se pudo emitir notificación REQUEST_CREATED: {notif_err}")

        return True, "Solicitud radicada de forma exitosa.", new_request.id
    except IntegrityError:
        db.session.rollback()
        return False, "Su institución educativa ya posee una solicitud activa para este mismo tema formativo. Por favor, elija un tema distinto.", 0
    except Exception as e:
        db.session.rollback()
        return False, "Ocurrió un error en la base de datos al registrar la solicitud.", 0


def get_applicant_request_detail(request_id: int, user_institution_id: int):
    """
    Obtiene el detalle integral de una solicitud para la vista del directivo/solicitante (US-44).
    Aplica carga ansiosa para optimizar el rendimiento y calcula las banderas de visualización
    (fase del stepper de 5 hitos, fecha pautada, facilitador y posibilidad de desistimiento).
    Garantiza el aislamiento institucional: solo retorna si pertenece al user_institution_id.
    """
    from app.models.reason_model import Reason
    from app.models.request_tracking_model import RequestTracking

    req = Request.query.options(
        joinedload(Request.training).joinedload(Training.training_module),
        joinedload(Request.status),
        joinedload(Request.institutional_staff)
            .joinedload(InstitutionalStaff.institution)
            .joinedload(Institution.parish)
            .joinedload(Parish.municipality)
            .joinedload(Municipality.state),
        joinedload(Request.attended_by).joinedload(User.person),
        joinedload(Request.plannings),
        joinedload(Request.justifications).joinedload(RequestJustification.reason)
    ).filter(
        Request.id == request_id
    ).first()

    if not req:
        return None

    # Verificación estricta de aislamiento multitenant
    if not req.institutional_staff or req.institutional_staff.institution_id != user_institution_id:
        return None

    # Evaluar si cuenta con fecha confirmada
    planned_record = next((p for p in req.plannings if p.planned_for is not None), None)
    req.planned_date = planned_record.planned_for if planned_record else None
    has_scheduled_date = req.planned_date is not None
    req.has_scheduled_date = has_scheduled_date

    # Mapeo del Stepper de Progreso (5 Fases institucionales)
    # Paso 1: Recibida (STAT-003)
    # Paso 2: En Coordinación (STAT-004 sin fecha acordada)
    # Paso 3: Fecha Pautada (STAT-005 o STAT-004 con fecha agendada)
    # Paso 4: En Ejecución (STAT-006)
    # Paso 5: Culminada (STAT-007)
    status_code = req.status.status_code if req.status else ''
    
    if status_code == 'STAT-003':
        req.stepper_step = 1
    elif status_code == 'STAT-004' and not has_scheduled_date:
        req.stepper_step = 2
    elif status_code == 'STAT-005' or (status_code == 'STAT-004' and has_scheduled_date):
        req.stepper_step = 3
    elif status_code == 'STAT-006':
        req.stepper_step = 4
    elif status_code == 'STAT-007':
        req.stepper_step = 5
    elif status_code in ['STAT-008', 'STAT-009', 'STAT-010']:
        # Estados cerrados alternativos
        req.stepper_step = 1
    else:
        req.stepper_step = 1

    # Regla de desistimiento voluntario justificado (solo STAT-003 o STAT-004 sin fecha pautada)
    req.can_cancel = (
        status_code == 'STAT-003' or 
        (status_code == 'STAT-004' and not has_scheduled_date)
    ) and not req.historical

    # Si se encuentra cancelada, extraer la justificación registrada (del solicitante o del admin)
    req.cancellation_justification = None
    if status_code == 'STAT-009' or req.historical:
        for just in req.justifications:
            if just.justification_type in ('CANCELACION_SOLICITANTE', 'CANCELACION_ADMIN'):
                req.cancellation_justification = just
                break

    # Cargar cronología estructurada para la bitácora transversal
    req.timeline_steps = get_request_timeline(request_id)

    return req


def cancel_training_request(request_id: int, user: User, reason_id: int, justification_text: str) -> tuple[bool, str, int]:
    """
    Procesa la cancelación motivada e irreversible de una solicitud (US-44).
    Implementación simétrica: soporta al Solicitante (etapas preliminares, mín. 10 caracteres)
    y al Administrador Estadal / Super Administrador (etapas operativas, mín. 20 caracteres).
    Aplica bloqueo pesimista (with_for_update), inmutabilidad FSM, trazabilidad en tracking y binnacle.
    Retorna (éxito: bool, mensaje: str, código_http: int).
    """
    from app.models.reason_model import Reason
    from app.models.request_tracking_model import RequestTracking
    from app.binnacle.services import BinnacleService
    from app.binnacle.types import AuditAction, AuditStatus, AuditModule
    from app.notifications.services import NotificationService
    from app.notifications.enums import NotificationEvent
    from app.utils.email_utils import send_request_cancelled_email


    if not user:
        return False, "Usuario no autenticado o sesión inválida.", 403

    # Determinar roles del usuario
    user_roles = [assoc.role.name for assoc in user.roles_assoc] if user and user.roles_assoc else []
    is_super_admin = 'super_admin' in user_roles
    is_state_admin = 'state_admin' in user_roles
    is_admin = is_super_admin or is_state_admin
    is_applicant = 'applicant' in user_roles

    if not (is_admin or is_applicant):
        return False, "Usuario no autorizado para gestionar cancelaciones de solicitudes.", 403

    # 1. Bloqueo pesimista de fila en BD (Pessimistic Locking)
    req = db.session.query(Request).filter(Request.id == request_id).with_for_update().first()

    if not req:
        db.session.rollback()
        return False, "Solicitud no encontrada.", 404

    # 2. Protección de Inmutabilidad FSM (Expedientes completados, históricos o ya cancelados)
    current_status = req.status.status_code if req.status else ''
    if current_status == 'STAT-007':
        db.session.rollback()
        return False, "Operación rechazada: No es posible cancelar una solicitud que ya ha sido Completada (STAT-007).", 422

    if req.historical or current_status in ('STAT-008', 'STAT-009'):
        db.session.rollback()
        return False, "Este expediente ya se encuentra cerrado e histórico y no admite modificaciones.", 422

    clean_justification = (justification_text or '').strip()

    # 3. Bifurcación por Actor: Reglas de Fase, Aislamiento y Longitud
    if is_admin:
        # Aislamiento territorial para Administrador Estadal
        if is_state_admin and not is_super_admin:
            admin_state_id = get_admin_state_id(user)
            try:
                req_state_id = req.institutional_staff.institution.parish.municipality.state_id
            except (AttributeError, IndexError):
                req_state_id = None

            if not admin_state_id or req_state_id != admin_state_id:
                db.session.rollback()
                return False, "Acceso denegado: El expediente pertenece a otra jurisdicción territorial.", 403

        # Fases operativas permitidas para Admin (STAT-003, STAT-004, STAT-005, STAT-006)
        if current_status not in ['STAT-003', 'STAT-004', 'STAT-005', 'STAT-006']:
            db.session.rollback()
            return False, f"La solicitud no se encuentra en una fase que admita cancelación administrativa (Estado actual: {req.status.status_name if req.status else current_status}).", 422

        # Longitud mínima de justificación (mín. 20 caracteres)
        if len(clean_justification) < 20:
            db.session.rollback()
            return False, "La justificación administrativa debe contener al menos 20 caracteres.", 400

        justification_type = 'CANCELACION_ADMIN'

    elif is_applicant:
        # Aislamiento institucional para Solicitante
        if not user.person or not user.person.institutional_staff:
            db.session.rollback()
            return False, "Usuario no autorizado o sin vinculación institucional válida.", 403

        user_institution_id = user.person.institutional_staff[0].institution_id
        if not req.institutional_staff or req.institutional_staff.institution_id != user_institution_id:
            db.session.rollback()
            return False, "Acceso denegado: El requerimiento no pertenece a su institución educativa.", 403

        # Fases preliminares permitidas para Solicitante (STAT-003, STAT-004 sin fecha pautada)
        if current_status not in ['STAT-003', 'STAT-004']:
            db.session.rollback()
            return False, "Jornada agendada o en ejecución. Para cancelaciones comuníquese con la Coordinación Estadal de UREE.", 422

        has_scheduled_date = any(p.planned_for is not None for p in req.plannings)
        if has_scheduled_date:
            db.session.rollback()
            return False, "Jornada agendada o en ejecución. Para cancelaciones comuníquese con la Coordinación Estadal de UREE.", 422

        # Longitud mínima de justificación (mín. 10 caracteres)
        if len(clean_justification) < 10:
            db.session.rollback()
            return False, "La justificación explicativa debe contener al menos 10 caracteres.", 400

        justification_type = 'CANCELACION_SOLICITANTE'
    else:
        db.session.rollback()
        return False, "Perfil de usuario no autorizado.", 403

    # 4. Validar existencia del motivo de catálogo
    reason = Reason.query.get(reason_id)
    if not reason:
        db.session.rollback()
        return False, "El motivo de cancelación seleccionado no existe en el catálogo oficial.", 400

    # 5. Obtener estado Cancelado (STAT-009)
    status_cancelled = Status.query.filter_by(status_code='STAT-009').first()
    if not status_cancelled:
        db.session.rollback()
        return False, "Error interno: Estado STAT-009 no encontrado en el sistema.", 500

    try:
        now_utc = datetime.now(timezone.utc)

        # 6. Registrar en sages.request_justifications
        justification = RequestJustification(
            request_id=req.id,
            reason_id=reason.id,
            user_id=user.id if user else None,
            justification_type=justification_type,
            justification=clean_justification
        )
        db.session.add(justification)

        # 7. Actualizar sages.requests
        req.status_id = status_cancelled.id
        req.finished_at = now_utc
        req.updated_at = now_utc
        req.historical = True

        # 8. Asentar traza institucional en sages.request_trackings
        actor_name = f"{user.person.first_name} {user.person.last_name}".strip() if user.person else user.user_name
        if justification_type == 'CANCELACION_ADMIN':
            tracking_message = (
                f"La Coordinación de CORPOELEC ({actor_name}) ha cancelado administrativamente la solicitud. "
                f"Motivo: {reason.name}. Detalle: {clean_justification}"
            )
        else:
            tracking_message = (
                f"El representante del plantel educativo ({actor_name}) ha cancelado la solicitud. "
                f"Motivo: {reason.name}. Detalle: {clean_justification}"
            )

        tracking = RequestTracking(
            request_id=req.id,
            user_id=user.id,
            messages=tracking_message,
            created_at=now_utc
        )
        db.session.add(tracking)

        # 9. Asentar auditoría transversal en sages.binnacle
        BinnacleService.create_log_entry(
            module=AuditModule.REQUESTS.value,
            action_type=AuditAction.CAMBIO_ESTATUS.value,
            description=f"Solicitud {req.request_code} cancelada ({justification_type}). Motivo: {reason.name}",
            target_table='sages.requests',
            record_id=req.id,
            old_values={'status_code': current_status, 'historical': False},
            new_values={'status_code': 'STAT-009', 'historical': True},
            status=AuditStatus.MODIFICADO.value,
            session_instance=db.session
        )

        # 10. Confirmación de transacción
        req._skip_auto_audit = True
        justification._skip_auto_audit = True
        db.session.commit()

        # 11. Notificación y correo asíncrono a la contraparte (Post-commit)
        try:
            inst_name = req.institutional_staff.institution.institution_name if req.institutional_staff and req.institutional_staff.institution else "Plantel Educativo"
            training_name = (
                getattr(req.training, 'name', None) or 
                getattr(req.training, 'training_name', 'Formación Solicitada')
            )

            context = {
                "institution_name": inst_name,
                "training_name": training_name,
                "reason_name": reason.name,
                "justification": clean_justification,
                "_display": [
                    ("Código de Solicitud", req.request_code),
                    ("Institución", inst_name),
                    ("Taller Formativo", training_name),
                    ("Motivo", reason.name),
                    ("Justificación", clean_justification),
                ],
            }

            if justification_type == 'CANCELACION_SOLICITANTE':
                # Notificar a los administradores / operador asignado
                target_user = None
                if req.attended_by_id and req.attended_by:
                    target_user = req.attended_by
                    NotificationService.notify_user(
                        user_id=req.attended_by_id,
                        event=NotificationEvent.REQUEST_CANCELLED_BY_APPLICANT,
                        context=context,
                        redirect_url=f"/requests/{req.id}/detail",
                        action_text="Ver Solicitud Cancelada"
                    )
                else:
                    notifications = NotificationService.notify_role(
                        role_name='state_admin',
                        event=NotificationEvent.REQUEST_CANCELLED_BY_APPLICANT,
                        context=context,
                        state_id=_get_request_state_id(req),
                        redirect_url=f"/requests/{req.id}/detail",
                        action_text="Ver Solicitud Cancelada"
                    )
                    if notifications:
                        target_user = User.query.get(notifications[0].user_id)

                admin_email = target_user.person.email if target_user and target_user.person else None
                if admin_email:
                    admin_name = f"{target_user.person.first_name} {target_user.person.last_name}".strip() if target_user.person else "Administrador"
                    send_request_cancelled_email(
                        to_email=admin_email,
                        recipient_name=admin_name,
                        institution_name=inst_name,
                        request_code=req.request_code,
                        training_name=training_name,
                        reason_name=reason.name,
                        justification=clean_justification,
                        is_admin_cancellation=False
                    )

            else:  # CANCELACION_ADMIN
                # Notificar a los usuarios afiliados al plantel educativo
                if req.institutional_staff and req.institutional_staff.institution_id:
                    NotificationService.notify_institution_affiliates(
                        institution_id=req.institutional_staff.institution_id,
                        event=NotificationEvent.REQUEST_CANCELLED_BY_ADMIN,
                        context=context,
                        redirect_url=f"/requests/my-requests/{req.id}",
                        action_text="Ver Motivo"
                    )

                # Si canceló un Super Admin y había un State Admin asignado distinto, avisarle también
                if req.attended_by_id and req.attended_by_id != user.id:
                    actor_admin_name = (
                        f"{user.person.first_name} {user.person.last_name}".strip()
                        if (user and hasattr(user, 'person') and user.person)
                        else "Administración Central"
                    )
                    NotificationService.notify_user(
                        user_id=req.attended_by_id,
                        event=NotificationEvent.REQUEST_CANCELLED_BY_ADMIN,
                        context={
                            "institution_name": inst_name,
                            "training_name": training_name,
                            "reason_name": reason.name,
                            "justification": f"{clean_justification} (Cancelado por {actor_admin_name})",
                            "_display": [
                                ("Código de Solicitud", req.request_code),
                                ("Institución", inst_name),
                                ("Taller Formativo", training_name),
                                ("Motivo", reason.name),
                                ("Justificación", clean_justification),
                                ("Cancelado por", actor_admin_name),
                            ],
                        },
                        redirect_url=f"/requests/{req.id}/detail",
                        action_text="Ver Detalle"
                    )

                # Correo al representante del requerimiento
                applicant_email = req.institutional_staff.person.email if req.institutional_staff and req.institutional_staff.person else None
                if applicant_email:
                    applicant_name = f"{req.institutional_staff.person.first_name} {req.institutional_staff.person.last_name}".strip() if req.institutional_staff.person else "Representante Institucional"
                    send_request_cancelled_email(
                        to_email=applicant_email,
                        recipient_name=applicant_name,
                        institution_name=inst_name,
                        request_code=req.request_code,
                        training_name=training_name,
                        reason_name=reason.name,
                        justification=clean_justification,
                        is_admin_cancellation=True
                    )

        except Exception as notif_err:
            import logging
            logging.getLogger(__name__).warning(f"No se pudo despachar la notificación de cancelación: {notif_err}")

        success_msg = (
            "La solicitud ha sido cancelada formalmente y sellada como expediente histórico."
            if is_admin else
            "Su solicitud ha sido cancelada exitosamente y trasladada a su historial."
        )
        return True, success_msg, 200

    except Exception as e:
        db.session.rollback()
        import logging
        logging.getLogger(__name__).error(f"Error procesando cancelación de solicitud {req.request_code}: {e}")
        return False, "Ocurrió un error interno en la base de datos al procesar la cancelación.", 500


# ---------------------------------------------------------------------------
# Bloque Administrador Estadal
# ---------------------------------------------------------------------------


def get_admin_state_id(user: User) -> int | None:
    """
    Extrae de forma segura el state_id al que pertenece el administrador.
    Retorna None si la cadena de relaciones está incompleta, previniendo Error 500.
    """
    try:
        # Safe traversal a través de relaciones
        return user.person.company_staff[0].place.parish.municipality.state_id
    except (AttributeError, IndexError):
        return None


def get_state_dashboard_metrics(state_id: int) -> dict:
    """
    Calcula los 4 KPIs del Dashboard Estadal en un solo viaje a la Base de Datos
    utilizando agregación condicional (case) para máximo rendimiento.
    """
    from app.extensions import db
    query = db.session.query(
        func.count(Request.id).label('total_activas'),
        func.count(case((Status.status_code == 'STAT-006', 1))).label('en_proceso'),
        func.count(case((Status.status_code == 'STAT-007', 1))).label('completadas'),
        func.count(case((Status.status_code.in_(['STAT-003', 'STAT-004', 'STAT-005']), 1))).label('pendientes')
    ).join(InstitutionalStaff, Request.institutional_staff_id == InstitutionalStaff.id) \
     .join(Institution, InstitutionalStaff.institution_id == Institution.id) \
     .join(Parish, Institution.parish_id == Parish.id) \
     .join(Municipality, Parish.municipality_id == Municipality.id) \
     .join(Status, Request.status_id == Status.id) \
     .filter(
         Municipality.state_id == state_id,
         Request.historical == False
     )
    
    result = query.first()
    return {
        'total_activas': result.total_activas or 0,
        'en_proceso': result.en_proceso or 0,
        'completadas': result.completadas or 0,
        'pendientes': result.pendientes or 0
    }


def _emit_sla_alerts_for_requests(requests_list, db_session=None):
    """
    Verifica de forma idempotente (sin duplicar notificaciones en base de datos)
    si las solicitudes listadas han alcanzado el umbral preventivo (48h-72h) o
    crítico (>72h / >10 días) y emite las alertas correspondientes por única vez.
    Si `db_session` es None, cada alerta nueva hace commit inmediato; si se pasa
    una sesión (ej. desde run_proactive_sla_check), participa en el commit atómico del llamador.
    """
    if not requests_list:
        return
    try:
        now_dt = datetime.now(timezone.utc)
        for req in requests_list:
            if not req.status:
                continue
            s_code = req.status.status_code
            inst_name = (
                req.institutional_staff.institution.institution_name
                if (req.institutional_staff and req.institutional_staff.institution)
                else "Institución"
            )
            status_label = req.status.status_name

            # 1. Fase de Respuesta / Planificación (STAT-003 o STAT-004)
            if s_code in ['STAT-003', 'STAT-004'] and req.created_at:
                created_dt = req.created_at if req.created_at.tzinfo else req.created_at.replace(tzinfo=timezone.utc)
                hours = int((now_dt - created_dt).total_seconds() // 3600)
                if 48 <= hours <= 72:
                    if req.attended_by_id:
                        NotificationService.notify_user_once(
                            user_id=req.attended_by_id,
                            event=NotificationEvent.REQUEST_DELAY_WARNING,
                            unique_redirect_url=f"/requests/{req.id}/detail#warn48h",
                            context={
                                "request_code": req.request_code,
                                "institution_name": inst_name,
                                "hours_elapsed": hours,
                                "status_name": status_label,
                                "_display": [
                                    ("Código de Solicitud", req.request_code),
                                    ("Institución", inst_name),
                                    ("Tiempo Transcurrido", f"{hours} horas"),
                                    ("Estado Actual", status_label),
                                ],
                            },
                            action_text="Planificar Ahora",
                            only_if_unread=True,
                            db_session=db_session
                        )
                elif hours > 72:
                    if req.attended_by_id:
                        NotificationService.notify_user_once(
                            user_id=req.attended_by_id,
                            event=NotificationEvent.REQUEST_DELAY_CRITICAL,
                            unique_redirect_url=f"/requests/{req.id}/detail#crit72h",
                            context={
                                "request_code": req.request_code,
                                "institution_name": inst_name,
                                "delay_detail": f"{hours} horas sin planificación (>72h)",
                                "status_name": status_label,
                                "_display": [
                                    ("Código de Solicitud", req.request_code),
                                    ("Institución", inst_name),
                                    ("Detalle del Retraso", f"{hours} horas sin planificación (>72h)"),
                                    ("Estado Actual", status_label),
                                ],
                            },
                            action_text="Justificar y Planificar",
                            only_if_unread=True,
                            db_session=db_session
                        )

            # 2. Fase de Ejecución / Cierre Post-Jornada (STAT-005 y STAT-006)
            elif s_code in ('STAT-005', 'STAT-006') and req.plannings:
                plans_with_date = [p for p in req.plannings if p.planned_for]
                days_over = 0
                if plans_with_date:
                    latest_plan = max(plans_with_date, key=lambda p: p.planned_for)
                    plan_date = latest_plan.planned_for.date() if hasattr(latest_plan.planned_for, 'date') else latest_plan.planned_for
                    days_over = (now_dt.date() - plan_date).days
                else:
                    active_plan = get_request_active_planning(req)
                    if active_plan and active_plan.execution_deadline:
                        dl_date = active_plan.execution_deadline.date() if hasattr(active_plan.execution_deadline, 'date') else active_plan.execution_deadline
                        days_over = (now_dt.date() - dl_date).days
                if days_over > 10 and req.attended_by_id:
                    NotificationService.notify_user_once(
                        user_id=req.attended_by_id,
                        event=NotificationEvent.REQUEST_DELAY_CRITICAL,
                        unique_redirect_url=f"/requests/{req.id}/detail#crit10d",
                        context={
                            "request_code": req.request_code,
                            "institution_name": inst_name,
                            "delay_detail": f"{days_over} días sin acta de cierre (>10 días)",
                            "status_name": status_label,
                            "_display": [
                                ("Código de Solicitud", req.request_code),
                                ("Institución", inst_name),
                                ("Detalle del Retraso", f"{days_over} días sin acta de cierre (>10 días)"),
                                ("Estado Actual", status_label),
                            ],
                        },
                        action_text="Cerrar y Justificar",
                        only_if_unread=True,
                        db_session=db_session
                    )
    except Exception as notif_err:
        import logging
        logging.getLogger(__name__).warning(f"Error en _emit_sla_alerts_for_requests: {notif_err}")


def _resolve_system_tracking_user_id(req) -> int:
    """Resuelve un user_id válido para trazas automáticas sin depender de columnas inexistentes."""
    if req.attended_by_id:
        return req.attended_by_id
    staff_user = (
        req.institutional_staff.person.user
        if (req.institutional_staff and req.institutional_staff.person)
        else None
    )
    return staff_user.id if staff_user else 1


def run_proactive_sla_check() -> dict:
    """
    Ejecución proactiva (CLI / Cron / Systemd) de transiciones cronológicas
    (STAT-004/STAT-005 -> STAT-006 al llegar planned_for) y emisión idempotente
    de alertas SLA sobre todas las solicitudes operativas activas.
    """
    from app.models.request_tracking_model import RequestTracking

    active_statuses = ('STAT-003', 'STAT-004', 'STAT-005', 'STAT-006')
    active_requests = (
        Request.query.join(Status, Request.status_id == Status.id)
        .options(
            joinedload(Request.status),
            joinedload(Request.plannings),
            joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.institution),
        )
        .filter(
            Request.historical == False,
            Status.status_code.in_(active_statuses),
        )
        .with_for_update(of=Request, skip_locked=True)
        .all()
    )

    today_vzla = get_caracas_today()
    status_in_process = Status.query.filter_by(status_code='STAT-006').first()
    transitioned = 0

    if status_in_process:
        for req in active_requests:
            s_code = req.status.status_code if req.status else ''
            if s_code in ('STAT-004', 'STAT-005') and req.plannings:
                plans_with_date = [p for p in req.plannings if p.planned_for]
                if plans_with_date:
                    active_plan = max(plans_with_date, key=lambda p: p.planned_for)
                    plan_date = active_plan.planned_for.date() if hasattr(active_plan.planned_for, 'date') else active_plan.planned_for
                    if plan_date <= today_vzla and req.status_id != status_in_process.id:
                        req.status_id = status_in_process.id
                        req.status = status_in_process
                        req.updated_at = datetime.now(timezone.utc)
                        req._skip_auto_audit = True
                        tracking_uid = _resolve_system_tracking_user_id(req)
                        tracking = RequestTracking(
                            request_id=req.id,
                            user_id=tracking_uid,
                            messages="Llegada la fecha programada, la solicitud pasa formalmente a estado 'En Proceso' para ejecución presencial y carga de evidencias."
                        )
                        tracking._skip_auto_audit = True
                        db.session.add(tracking)
                        transitioned += 1

    _emit_sla_alerts_for_requests(active_requests, db_session=db.session)

    # Caducidad automática de seguridad (Día MAX_LIFECYCLE_DAYS + AUTO_EXPIRE_GRACE_DAYS)
    expired_count = 0
    now_utc = datetime.now(timezone.utc)
    expire_cutoff = now_utc - timedelta(days=MAX_LIFECYCLE_DAYS + AUTO_EXPIRE_GRACE_DAYS)
    status_cancelled = Status.query.filter_by(status_code='STAT-009').first()

    if status_cancelled:
        from app.models.reason_model import Reason
        fallback_reason = (
            Reason.query.filter(Reason.reason_code.ilike('%RSL%')).first()
            or Reason.query.filter_by(reason_code='REAS-007').first()
            or Reason.query.order_by(Reason.id.asc()).first()
        )
        for req in active_requests:
            req_created = req.created_at
            if req_created and req_created.tzinfo is None:
                req_created = req_created.replace(tzinfo=timezone.utc)
            if req_created and req_created < expire_cutoff:
                old_code = req.status.status_code if req.status else 'N/A'
                req.status_id = status_cancelled.id
                req.status = status_cancelled
                req.historical = True
                req.finished_at = now_utc
                req.updated_at = now_utc
                req._skip_auto_audit = True

                if fallback_reason:
                    auto_just = RequestJustification(
                        request_id=req.id,
                        reason_id=fallback_reason.id,
                        user_id=None,
                        justification_type='CANCELACION_ADMIN',
                        justification=(
                            f"Caducidad automática del sistema tras superar el ciclo máximo de "
                            f"{MAX_LIFECYCLE_DAYS} días y {AUTO_EXPIRE_GRACE_DAYS} días de gracia."
                        ),
                    )
                    auto_just._skip_auto_audit = True
                    db.session.add(auto_just)

                tracking_uid = _resolve_system_tracking_user_id(req)
                auto_track = RequestTracking(
                    request_id=req.id,
                    user_id=tracking_uid,
                    messages=(
                        f"Expediente cerrado automáticamente (STAT-009) por caducidad normativa "
                        f"al superar {MAX_LIFECYCLE_DAYS + AUTO_EXPIRE_GRACE_DAYS} días sin culminación."
                    ),
                )
                auto_track._skip_auto_audit = True
                db.session.add(auto_track)
                expired_count += 1

                try:
                    from app.binnacle.services import BinnacleService
                    from app.binnacle.types import AuditModule, AuditAction, AuditStatus
                    BinnacleService.create_log_entry(
                        module=AuditModule.REQUESTS.value,
                        action_type=AuditAction.CAMBIO_ESTATUS.value,
                        description=f"Caducidad automática de solicitud {req.request_code} ({old_code} -> STAT-009)",
                        target_table='sages.requests',
                        record_id=req.id,
                        old_values={'status_code': old_code, 'historical': False},
                        new_values={'status_code': 'STAT-009', 'historical': True},
                        status=AuditStatus.COMPLETADO.value,
                        user_id=None,
                        user_identifier='SISTEMA',
                        session_instance=db.session
                    )
                except Exception as audit_err:
                    import logging
                    logging.getLogger(__name__).warning(
                        f"No se pudo registrar bitácora de caducidad automática para {req.request_code}: {audit_err}"
                    )

                try:
                    inst_name = (
                        req.institutional_staff.institution.institution_name
                        if req.institutional_staff and req.institutional_staff.institution
                        else "Plantel Educativo"
                    )
                    training_name = (
                        getattr(req.training, 'name', None)
                        or getattr(req.training, 'training_name', 'Formación Solicitada')
                    )
                    reason_label = 'Caducidad automática de ciclo (33+ días)'
                    justification_text = 'Cierre automático por vencimiento máximo de ciclo.'
                    cancel_context = {
                        'request_code': req.request_code,
                        'institution_name': inst_name,
                        'training_name': training_name,
                        'reason_name': reason_label,
                        'justification': justification_text,
                        '_display': [
                            ("Código de Solicitud", req.request_code),
                            ("Institución", inst_name),
                            ("Taller Formativo", training_name),
                            ("Motivo", reason_label),
                            ("Justificación", justification_text),
                        ],
                    }
                    NotificationService.notify_role(
                        role_name='super_admin',
                        event=NotificationEvent.REQUEST_CANCELLED_BY_ADMIN,
                        context=cancel_context,
                        redirect_url=f"/requests/audit-detail/{req.id}",
                        action_text="Ver Expediente",
                        db_session=db.session
                    )
                    if req.attended_by_id:
                        NotificationService.notify_user(
                            user_id=req.attended_by_id,
                            event=NotificationEvent.REQUEST_CANCELLED_BY_ADMIN,
                            context=cancel_context,
                            redirect_url=f"/requests/{req.id}/detail",
                            action_text="Ver Expediente",
                            db_session=db.session
                        )
                    if req.institutional_staff and req.institutional_staff.institution_id:
                        NotificationService.notify_institution_affiliates(
                            institution_id=req.institutional_staff.institution_id,
                            event=NotificationEvent.REQUEST_CANCELLED_BY_ADMIN,
                            context=cancel_context,
                            redirect_url=f"/requests/my-requests/{req.id}",
                            action_text="Ver Motivo",
                            db_session=db.session
                        )
                except Exception as notif_err:
                    import logging
                    logging.getLogger(__name__).warning(
                        f"No se pudo emitir notificación de caducidad automática para {req.request_code}: {notif_err}"
                    )

    db.session.commit()

    return {
        'checked': len(active_requests),
        'transitioned': transitioned,
        'expired': expired_count,
    }


_sla_sweep_lock = threading.Lock()
_last_sla_sweep_date = None


def ensure_proactive_sla_checked(force: bool = False) -> dict | None:
    """
    Disparador perezoso (Lazy Auto-Sweep) diario para entorno MVP/Web sin Cron.
    Ejecuta run_proactive_sla_check() como máximo una vez por día calendario
    (hora Caracas) usando un Lock no bloqueante para evitar doble ejecución
    concurrente y sin afectar la latencia ni estabilidad de las vistas HTTP.
    """
    global _last_sla_sweep_date
    today_vzla = get_caracas_today()

    if not force and _last_sla_sweep_date == today_vzla:
        return None

    acquired = _sla_sweep_lock.acquire(blocking=False)
    if not acquired:
        return None

    try:
        if not force and _last_sla_sweep_date == today_vzla:
            return None

        summary = run_proactive_sla_check()
        _last_sla_sweep_date = today_vzla
        return summary
    except Exception as exc:
        db.session.rollback()
        import logging
        logging.getLogger(__name__).warning(
            f"[SLA Auto-Sweep] Error controlado en barrido diario: {exc}"
        )
        return None
    finally:
        _sla_sweep_lock.release()


def get_state_requests_paginated(
    state_id: int, 
    page: int = 1, 
    per_page: int = 10, 
    search_query: str = None, 
    status_id: int = None, 
    municipality_id: int = None,
    parish_id: int = None,
    assignment_filter: str = None,
    user_id: int = None
):
    """
    Obtiene las solicitudes del estado con carga ansiosa (joinedload) y aplica filtros.
    Calcula dinámicamente el semáforo (Traffic Light) en base al tiempo transcurrido.
    Soporta filtrado por parroquia y titularidad ('new' = sin asignar, 'mine' = asignadas a mí).
    """
    # 1. Join estructural para filtrado (Obligatorio para state_id)
    query = Request.query.join(InstitutionalStaff).join(Institution).join(Parish).join(Municipality).join(
        Status, Request.status_id == Status.id
    ).filter(
        Municipality.state_id == state_id,
        Request.historical == False
    )

    # 2. Eager Loading para evitar queries N+1 durante el renderizado
    query = query.options(
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.institution).joinedload(Institution.parish).joinedload(Parish.municipality),
        joinedload(Request.training).joinedload(Training.training_module),
        joinedload(Request.status),
        joinedload(Request.attended_by)
    )

    # Filtros Dinámicos Expresos
    if status_id:
        query = query.filter(Request.status_id == status_id)
    if municipality_id:
        query = query.filter(Municipality.id == municipality_id)
    if parish_id:
        query = query.filter(Parish.id == parish_id)
    
    # Filtro de Titularidad / Posesión de Solicitud
    if assignment_filter == 'new':
        query = query.filter(Request.attended_by_id == None)
    elif assignment_filter == 'mine' and user_id:
        query = query.filter(Request.attended_by_id == user_id)

    # 3. Filtro reactivo por término de búsqueda (Universal Search)
    if search_query:
        search_term = f"%{search_query.strip()}%"
        query = query.filter(
            or_(
                Institution.institution_name.ilike(search_term),
                Request.request_code.ilike(search_term),
                Request.training.has(Training.name.ilike(search_term)),
                Municipality.name.ilike(search_term),
                Parish.name.ilike(search_term)
            )
        )

    # 4. Ordenamiento por Semáforo de Prioridad Estricto (Business Logic Sorting)
    priority_case = case(
        (Status.status_code == 'STAT-003', 1), # Prioridad 1: Rojo (Nuevo)
        (Status.status_code.in_(['STAT-004', 'STAT-005', 'STAT-006']), 2), # Prioridad 2: Amarillo (Pendiente/Planificada/En Proceso)
        (Status.status_code.in_(['STAT-007', 'STAT-008', 'STAT-009']), 3), # Prioridad 3: Verde (Completado/Rechazado/Cancelado)
        else_=4
    )
    
    # Ordenamos primero por la Prioridad calculada, y luego cronológicamente (las más antiguas primero)
    query = query.order_by(priority_case.asc(), Request.created_at.asc())
    
    # 5. Paginación segura (error_out=False evita Crash por página fuera de rango)
    pagination = query.paginate(page=page, per_page=per_page, error_out=False)

    # 6. Cálculo del Semáforo de Tiempos y Alertas Visuales
    vzla_tz = timezone(timedelta(hours=-4))
    now_local = datetime.now(vzla_tz)

    for req in pagination.items:
        sla_eval = evaluate_request_sla(req, now_local=now_local)
        _apply_detail_traffic_light(req, sla_eval, now_local)

    # 7. Emisión de alertas preventivas y críticas de SLA (Idempotente)
    _emit_sla_alerts_for_requests(pagination.items)

    return pagination

def _apply_detail_traffic_light(req: Request, sla_eval: dict, now_local: datetime) -> None:
    """Asigna color y texto del semáforo de detalle/workspace alineados con evaluate_request_sla()."""
    status_code = req.status.status_code if req.status else ''
    base_text = req.status.status_name if req.status else 'En Proceso'

    if status_code in ['STAT-007', 'STAT-008', 'STAT-009']:
        req.traffic_light_color = 'green'
        req.traffic_light_text = base_text
    elif status_code == 'STAT-003':
        req.traffic_light_color = 'red'
        if req.created_at:
            created_local = to_caracas_time(req.created_at)
            hours_diff = (now_local - created_local).total_seconds() / 3600
            if hours_diff > 72 or sla_eval.get('is_delayed'):
                req.traffic_light_text = f'{base_text} (Límite Excedido)'
            elif hours_diff > 48:
                req.traffic_light_text = f'{base_text} (+2 días sin atender)'
            elif hours_diff > 24:
                req.traffic_light_text = f'{base_text} (+1 día sin atender)'
            else:
                req.traffic_light_text = base_text
        else:
            req.traffic_light_text = base_text
    elif status_code in ['STAT-004', 'STAT-005', 'STAT-006']:
        active_plan = get_request_active_planning(req)
        if sla_eval.get('is_delayed'):
            req.traffic_light_color = 'red'
            req.traffic_light_text = f'{base_text} (Límite Excedido)'
        elif active_plan and getattr(active_plan, 'execution_deadline', None):
            req.traffic_light_color = 'yellow'
            dl_local = to_caracas_time(active_plan.execution_deadline)
            days_remaining = (dl_local.date() - now_local.date()).days
            if days_remaining <= 3:
                req.traffic_light_text = f'{base_text} (Quedan {max(0, days_remaining)} días)'
            else:
                req.traffic_light_text = base_text
        elif req.created_at:
            req.traffic_light_color = 'yellow'
            created_local = to_caracas_time(req.created_at)
            days_remaining = SLA_EXECUTION_DAYS - int((now_local - created_local).total_seconds() / 86400)
            if days_remaining < 0:
                req.traffic_light_text = f'{base_text} (Límite Excedido)'
            elif days_remaining <= 3:
                req.traffic_light_text = f'{base_text} (Quedan {days_remaining} días)'
            else:
                req.traffic_light_text = base_text
        else:
            req.traffic_light_color = 'yellow'
            req.traffic_light_text = base_text
    else:
        req.traffic_light_color = 'yellow'
        req.traffic_light_text = base_text


def get_request_full_detail(request_id: int):
    """
    Obtiene la radiografía completa de una solicitud (Ficha Técnica).
    Calcula dinámicamente si la solicitud está en demora por ANS.
    """
    from app.models.reason_model import Reason
    from app.models.request_tracking_model import RequestTracking

    req = Request.query.options(
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.person),
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.institution).joinedload(Institution.parish).joinedload(Parish.municipality),
        joinedload(Request.training).joinedload(Training.training_module),
        joinedload(Request.status),
        joinedload(Request.attended_by),
        joinedload(Request.plannings),
        joinedload(Request.justifications).joinedload(RequestJustification.reason),
        joinedload(Request.justifications).joinedload(RequestJustification.user).joinedload(User.person),
        joinedload(Request.evidences),
        joinedload(Request.tracking_steps).joinedload(RequestTracking.user).joinedload(User.person)
    ).get_or_404(request_id)

    # Evaluación centralizada de bloqueo ANS (anclas inmutables y por fase)
    vzla_tz = timezone(timedelta(hours=-4))
    now_local = datetime.now(vzla_tz)
    status_code = req.status.status_code
    sla_eval = evaluate_request_sla(req, now_local=now_local)
    req.has_delay_block = sla_eval['has_delay_block']
    _apply_detail_traffic_light(req, sla_eval, now_local)

    req.closure_alert = check_closure_spam_alert(req)

    # Evaluación de permisos y extracción de justificación para cancelación en vista Admin (US-44)
    req.can_admin_cancel = (
        status_code in ['STAT-003', 'STAT-004', 'STAT-005', 'STAT-006']
        and not req.historical
    )
    req.cancellation_justification = None
    if status_code == 'STAT-009' or req.historical:
        for just in req.justifications:
            if just.justification_type in ('CANCELACION_ADMIN', 'CANCELACION_SOLICITANTE'):
                req.cancellation_justification = just
                break

    return req

# Bloque Administrador Estadal (Atención y Asignación nominal)
def claim_and_attend_request(request_id: int, admin_user) -> tuple[bool, str, dict]:
    """
    Toma propiedad nominal de una solicitud.
    Ejecuta un bloqueo pesimista en base de datos para prevenir colisiones concurrentes.
    Transiciona a STAT-004 (Pendiente), instancia request_plannings y deja traza.
    """
    from app.models.request_tracking_model import RequestTracking
    
    # Iniciar la transacción y bloquear la fila específica (Pessimistic Locking)
    req = db.session.query(Request).filter(Request.id == request_id).with_for_update().first()
    
    if not req:
        return False, "Solicitud no encontrada.", {}
    current_status_code = req.status.status_code if req.status else ''
    # Comprobar si ya fue asignada en un hilo concurrente
    if req.attended_by_id is not None:
        db.session.rollback()
        raise RequestAlreadyClaimedException("Esta solicitud ya ha sido asumida por otro operador de la sede.")
    # Comprobar que sea un estado válido para toma de posesión (STAT-003 o huérfana sin asignar)
    if current_status_code != 'STAT-003' and not (
        current_status_code in ('STAT-004', 'STAT-005', 'STAT-006')
        and not req.historical
    ):
        return False, f"La solicitud no se encuentra en estado Nuevo (Actual: {current_status_code}).", {}
    # Consultar el estado Pendiente solo si transiciona desde STAT-003
    status_pending = None
    if current_status_code == 'STAT-003':
        status_pending = Status.query.filter_by(status_code='STAT-004').first()
        if not status_pending:
            db.session.rollback()
            return False, "Error interno: Estado STAT-004 no encontrado en catálogo.", {}
    try:
        # 1. Asignar operador y actualizar estado (si venía de STAT-003)
        req.attended_by_id = admin_user.id
        if status_pending:
            req.status_id = status_pending.id
        new_status_code = 'STAT-004' if status_pending else current_status_code
        req.updated_at = datetime.now(timezone.utc)
        
        # 2. Instanciación satélite diferida de RequestPlanning (solo si no existe)
        planning = None
        if not req.plannings:
            accepted_at = datetime.now(timezone.utc)
            planning = RequestPlanning(
                requests_id=req.id,
                accepted_at=accepted_at,
                acceptance_deadline=req.created_at + timedelta(hours=72),
                execution_deadline=accepted_at + timedelta(days=10)
            )
            db.session.add(planning)
        
        # 3. Traza automática institucional en Bitácora
        admin_name = f"{admin_user.person.first_name} {admin_user.person.last_name}"
        tracking_msg = (
            f"Solicitud asignada al Administrador {admin_name}. "
            f"El Administrador encargado se pondrá en contacto directo con su institución "
            f"para coordinar requerimientos logísticos, espacio, cantidad estimada de "
            f"participantes y confirmar la fecha definitiva de la jornada."
        )
        tracking = RequestTracking(
            request_id=req.id,
            user_id=admin_user.id,
            messages=tracking_msg
        )
        db.session.add(tracking)
        
        # 4. Commit Atómico Completo
        req._skip_auto_audit = True
        if planning:
            planning._skip_auto_audit = True
        db.session.commit()

        # Auditoría transversal de atención y asignación
        try:
            from app.binnacle.services import BinnacleService
            from app.binnacle.types import AuditModule, AuditAction, AuditStatus
            BinnacleService.create_log_entry(
                module=AuditModule.REQUESTS.value,
                action_type=AuditAction.ATENDER_SOLICITUD.value,
                description=f"Solicitud {req.request_code} asumida y atendida por el facilitador {admin_name} ({new_status_code})",
                target_table='sages.requests',
                record_id=req.id,
                old_values={'status_code': current_status_code, 'attended_by_id': None},
                new_values={'status_code': new_status_code, 'attended_by_id': admin_user.id},
                status=AuditStatus.MODIFICADO.value
            )
        except Exception as audit_err:
            import logging
            logging.getLogger(__name__).warning(f"No se pudo registrar bitácora en claim_and_attend_request: {audit_err}")

        # 5. Notificación In-App: Solicitud en Revisión a los afiliados de la institución
        try:
            training_label = (
                getattr(req.training, 'name', None) or 
                getattr(req.training, 'training_name', 'Formación solicitada')
            )
            if req.institutional_staff and req.institutional_staff.institution_id:
                NotificationService.notify_institution_affiliates(
                    institution_id=req.institutional_staff.institution_id,
                    event=NotificationEvent.REQUEST_CLAIMED,
                    context={
                        "request_code": req.request_code,
                        "training_name": training_label,
                        "admin_name": admin_name,
                        "_display": [
                            ("Código de Solicitud", req.request_code),
                            ("Taller Solicitado", training_label),
                            ("Coordinador Asignado", admin_name),
                        ],
                    },
                    redirect_url=f"/requests/my-requests/{req.id}",
                    action_text="Ver Estado"
                )
        except Exception as notif_err:
            import logging
            logging.getLogger(__name__).warning(f"No se pudo emitir notificación REQUEST_CLAIMED: {notif_err}")

        # 6. Despacho de Correo Asíncrono
        try:
            from app.utils.email_utils import send_request_claimed_email
            
            # Navegar hacia la Persona (Solicitante) a través de InstitutionalStaff
            applicant_person = req.institutional_staff.person
            applicant_email = applicant_person.email
            applicant_name = f"{applicant_person.first_name} {applicant_person.last_name}"
            
            # Extraer institución
            inst_name = req.institutional_staff.institution.institution_name
                
            send_request_claimed_email(
                to_email=applicant_email,
                full_name=applicant_name,
                institution_name=inst_name,
                request_code=req.request_code,
                admin_name=admin_name
            )
        except Exception as email_e:
            import logging
            logging.error(f"No se pudo enviar el correo de asignación: {email_e}")
        
        final_status = status_pending or req.status
        return True, "Solicitud asignada exitosamente.", {
            "status_code": final_status.status_code if final_status else new_status_code,
            "status_name": final_status.status_name if final_status else new_status_code,
            "operator_name": admin_name
        }
        
    except Exception as e:
        import logging
        db.session.rollback()
        logging.getLogger(__name__).error(f"Error transaccional en asignación (req={request_id}): {e}", exc_info=True)
        return False, "Error transaccional al asignar la solicitud.", {}

# ---------------------------------------------------------------------------
# Planificar Formación
# ---------------------------------------------------------------------------

def plan_training_session(request_id: int, planned_date, notes: str, admin_user, delay_reason_id: int = None, delay_justification: str = None) -> tuple[bool, str, dict]:
    """
    Planifica la fecha de una jornada formativa (US-41).
    Valida la titularidad operativa, evalúa los límites de ANS, y transiciona a STAT-005.
    Registra el hito en la bitácora y dispara la notificación asíncrona.
    """
    from app.models.request_tracking_model import RequestTracking
    
    # 1. Recuperar la solicitud con bloqueo pesimista
    req = db.session.query(Request).filter(Request.id == request_id).with_for_update().first()
    
    if not req:
        return False, "Solicitud no encontrada.", {}

    # 2. Validación Defensiva: Titularidad Operativa
    if req.attended_by_id != admin_user.id:
        db.session.rollback()
        return False, "Operación denegada. Usted no es el operador asignado a esta solicitud.", {}

    # 3. Validación de Estado FSM (Máquina de Estados manual)
    if req.status.status_code != 'STAT-004':
        db.session.rollback()
        return False, f"Transición ilegal. La solicitud debe estar en estado 'Pendiente' (Actual: {req.status.status_code}).", {}

    # 4. Recuperar la planificación vinculada
    planning = RequestPlanning.query.filter_by(requests_id=req.id).first()
    if not planning:
        db.session.rollback()
        return False, "Error de integridad: La solicitud no posee un registro de planificación asociado.", {}

    try:
        # 4b. Validar techo del ciclo de vida de 30 días y día hábil futuro
        is_valid_date, date_err = _validate_lifecycle_date(req, planned_date, planning=planning, is_reschedule=False)
        if not is_valid_date:
            db.session.rollback()
            return False, date_err, {}

        # 5. Evaluación Transaccional del ANS (SLA)
        is_exceeded = False
        time_exceeded = 0
        deadline_date = planning.execution_deadline.date() if hasattr(planning.execution_deadline, 'date') else planning.execution_deadline
        if deadline_date and planned_date > deadline_date:
            is_exceeded = True
            time_exceeded = (planned_date - deadline_date).days
            
            # Defensive check en backend (Doble Capa)
            if not delay_reason_id or not delay_justification:
                db.session.rollback()
                return False, "La fecha supera el límite de gestión ANS (10 días). Se requiere seleccionar un motivo y una justificación.", {}
            
            # Registrar Justificación de Retraso
            justification_record = RequestJustification(
                request_id=req.id,
                reason_id=delay_reason_id,
                user_id=admin_user.id if admin_user else None,
                justification_type='RETRASO_EJECUCION',
                justification=delay_justification.strip()
            )
            db.session.add(justification_record)

        # 6. Actualizar modelo de Planificación
        planning.planned_for = planned_date
        planning.original_planned_for = planned_date
        planning.is_exceeded = is_exceeded
        if is_exceeded:
            planning.time_exceeded = time_exceeded

        # 7. Avanzar el Estado de la Solicitud
        status_planned = Status.query.filter_by(status_code='STAT-005').first()
        if not status_planned:
            db.session.rollback()
            return False, "Error interno: Estado STAT-005 no encontrado en catálogo.", {}
            
        req.status_id = status_planned.id
        req.updated_at = datetime.now(timezone.utc)

        # 8. Asiento transversal en Bitácora
        formatted_date = planned_date.strftime("%d/%m/%Y")
        tracking_msg = f"Jornada formativa agendada formalmente para el día {formatted_date}."
        if notes:
            tracking_msg += f" Observaciones: {notes.strip()}"
        if is_exceeded:
            tracking_msg += f" (Notificación de ANS: La fecha supera por {time_exceeded} días el límite establecido)."

        tracking = RequestTracking(
            request_id=req.id,
            user_id=admin_user.id,
            messages=tracking_msg
        )
        db.session.add(tracking)

        # 9. Commit atómico
        req._skip_auto_audit = True
        planning._skip_auto_audit = True
        if is_exceeded and 'justification_record' in locals():
            justification_record._skip_auto_audit = True
        db.session.commit()

        # Auditoría transversal de planificación de jornada
        try:
            from app.binnacle.services import BinnacleService
            from app.binnacle.types import AuditModule, AuditAction, AuditStatus
            BinnacleService.create_log_entry(
                module=AuditModule.REQUESTS.value,
                action_type=AuditAction.PLANIFICAR_JORNADA.value,
                description=f"Jornada formativa de solicitud {req.request_code} planificada para el {formatted_date} (STAT-005)",
                target_table='sages.requests',
                record_id=req.id,
                old_values={'status_code': 'STAT-004', 'planned_for': None},
                new_values={
                    'status_code': 'STAT-005',
                    'planned_for': planned_date.isoformat() if hasattr(planned_date, 'isoformat') else str(planned_date),
                    'is_exceeded': is_exceeded
                },
                status=AuditStatus.MODIFICADO.value
            )
        except Exception as audit_err:
            import logging
            logging.getLogger(__name__).warning(f"No se pudo registrar bitácora en plan_training_session: {audit_err}")

        # 10. Notificaciones In-App Post-Commit (Planificación y Justificación de Retraso)
        try:
            training_label = (
                getattr(req.training, 'name', None) or 
                getattr(req.training, 'training_name', 'Formación solicitada')
            )
            admin_name = f"{admin_user.person.first_name} {admin_user.person.last_name}" if admin_user and hasattr(admin_user, 'person') and admin_user.person else getattr(admin_user, 'user_name', 'Administrador')
            inst_name = req.institutional_staff.institution.institution_name if (req.institutional_staff and req.institutional_staff.institution) else "Institución"

            # Notificar a los afiliados del plantel educativo que la jornada ha sido agendada
            if req.institutional_staff and req.institutional_staff.institution_id:
                NotificationService.notify_institution_affiliates(
                    institution_id=req.institutional_staff.institution_id,
                    event=NotificationEvent.REQUEST_PLANNED,
                    context={
                        "request_code": req.request_code,
                        "training_name": training_label,
                        "planned_date": formatted_date,
                        "admin_name": admin_name,
                        "_display": [
                            ("Código de Solicitud", req.request_code),
                            ("Taller Formativo", training_label),
                            ("Fecha Planificada", formatted_date),
                            ("Planificado por", admin_name),
                        ],
                    },
                    redirect_url=f"/requests/my-requests/{req.id}",
                    action_text="Ver Detalles de Jornada"
                )

            # Si se planificó con retraso respecto al ANS (>10 días) y se consignó justificación, auditar al Super Admin
            if is_exceeded and delay_justification and delay_justification.strip():
                NotificationService.notify_role(
                    role_name="super_admin",
                    event=NotificationEvent.REQUEST_DELAY_JUSTIFIED,
                    context={
                        "request_code": req.request_code,
                        "admin_name": admin_name,
                        "delay_stage": "Fase de Planificación (>10 días ANS)",
                        "institution_name": inst_name,
                        "justification": delay_justification.strip()[:140],
                        "_display": [
                            ("Código de Solicitud", req.request_code),
                            ("Institución", inst_name),
                            ("Etapa", "Fase de Planificación (>10 días ANS)"),
                            ("Registrado por", admin_name),
                            ("Justificación", delay_justification.strip()[:140]),
                        ],
                    },
                    exclude_user_id=admin_user.id,
                    redirect_url=f"/requests/audit-detail/{req.id}",
                    action_text="Auditar Justificación"
                )
        except Exception as notif_err:
            import logging
            logging.getLogger(__name__).warning(f"No se pudo emitir notificación de planificación: {notif_err}")

        # 11. Notificación por Correo Asíncrono
        try:
            from app.utils.email_utils import send_request_planned_email
            applicant_person = req.institutional_staff.person
            applicant_name = f"{applicant_person.first_name} {applicant_person.last_name}"
            inst_name = req.institutional_staff.institution.institution_name
            
            send_request_planned_email(
                to_email=applicant_person.email,
                full_name=applicant_name,
                institution_name=inst_name,
                request_code=req.request_code,
                planned_date=formatted_date,
                notes=notes
            )
        except Exception as email_e:
            import logging
            logging.error(f"Fallo no crítico al despachar correo de planificación: {email_e}")

        return True, "Fecha agendada exitosamente.", {
            "planned_date": formatted_date,
            "status_code": status_planned.status_code,
            "status_name": status_planned.status_name,
            "is_exceeded": is_exceeded
        }

    except Exception as e:
        db.session.rollback()
        import logging
        logging.error(f"Error transaccional en plan_training_session: {str(e)}")
        return False, "Ocurrió un error transaccional al agendar la solicitud.", {}


# ---------------------------------------------------------------------------
# Reprogramar Jornada Formativa (US-42 / SR-F-022)
# ---------------------------------------------------------------------------

def reschedule_training_session(
    request_id: int,
    new_date,
    reason_id: int,
    justification: str,
    admin_user
) -> tuple[bool, str, dict]:
    """
    Modifica la fecha agendada (planned_for) de una solicitud en estado Planificada (STAT-005)
    o En Proceso (STAT-006) por causa mayor debidamente justificada (US-42 / SR-F-022).
    
    Operaciones:
      1. Bloqueo pesimista con verificación de titularidad y estado FSM.
      2. Actualiza sages.request_plannings (planned_for y rescheduled_count += 1, original_planned_for intacto).
      3. Inserta asiento en sages.request_justifications (justification_type='REPROGRAMACION').
      4. Inserta traza indeleble en sages.requests_trackings.
      5. Confirma atómicamente la transacción (commit).
      6. Emite notificación al solicitante y envía correo institucional asíncrono.
    """
    from app.models.request_tracking_model import RequestTracking
    from app.models.request_planning_model import RequestPlanning
    from app.models.request_justification_model import RequestJustification
    from app.models.reason_model import Reason
    from datetime import date as date_cls

    # 1. Recuperar la solicitud con bloqueo pesimista
    req = db.session.query(Request).filter(Request.id == request_id).with_for_update().first()
    if not req:
        return False, "Solicitud no encontrada.", {}

    # 2. Validación de Titularidad Operativa estricta (solo el facilitador titular asignado)
    if req.attended_by_id != admin_user.id:
        db.session.rollback()
        return False, "Operación denegada. Solo el operador responsable puede reprogramar esta solicitud.", {}

    # 3. Validación de Estado FSM (Solo STAT-005 o STAT-006)
    if not req.status or req.status.status_code not in ['STAT-005', 'STAT-006']:
        db.session.rollback()
        current_code = req.status.status_code if req.status else 'Desconocido'
        return False, f"Transición ilegal. Solo se pueden reprogramar solicitudes planificadas o en proceso (Actual: {current_code}).", {}

    # 4. Recuperar la planificación satélite asociada
    planning = RequestPlanning.query.filter_by(requests_id=req.id).first()
    if not planning:
        db.session.rollback()
        return False, "Error de integridad: La solicitud no posee un registro de planificación asociado.", {}

    # 5. Validar fecha estrictamente futura en día hábil, techo de 30 días y tope MAX_RESCHEDULES
    if hasattr(new_date, 'date'):
        parsed_date = new_date.date()
    else:
        parsed_date = new_date

    is_valid_date, date_err = _validate_lifecycle_date(req, parsed_date, planning=planning, is_reschedule=True)
    if not is_valid_date:
        db.session.rollback()
        return False, date_err, {}

    # 6. Validar motivo catalogado en sages.reasons
    reason = Reason.query.get(reason_id)
    if not reason:
        db.session.rollback()
        return False, "El motivo de reprogramación seleccionado no existe en el catálogo oficial.", {}

    # 7. Validar justificación técnica mínima
    clean_justification = (justification or '').strip()
    if len(clean_justification) < 20:
        db.session.rollback()
        return False, "La justificación explicativa debe contener al menos 20 caracteres válidos.", {}

    try:
        # 8. Modificar entidad satélite RequestPlanning
        # Regla de Auditoría: original_planned_for se conserva intacto
        old_planned_str = planning.planned_for.isoformat() if planning.planned_for else None
        old_resched_count = planning.rescheduled_count or 0

        planning.planned_for = parsed_date
        planning.rescheduled_count = old_resched_count + 1

        # 9. Asentar registro en sages.request_justifications (Tipo REPROGRAMACION)
        justification_record = RequestJustification(
            request_id=req.id,
            reason_id=reason.id,
            user_id=admin_user.id if admin_user else None,
            justification_type='REPROGRAMACION',
            justification=clean_justification
        )
        db.session.add(justification_record)

        # 10. Asentar hito transversal en sages.requests_trackings
        formatted_date = parsed_date.strftime("%d/%m/%Y")
        actor_name = f"{admin_user.person.first_name} {admin_user.person.last_name}".strip() if admin_user.person else admin_user.user_name
        tracking_msg = (
            f"Jornada formativa reprogramada para el día {formatted_date} por {actor_name}. "
            f"Motivo: {reason.name}. Explicación técnica: {clean_justification}"
        )
        tracking = RequestTracking(
            request_id=req.id,
            user_id=admin_user.id,
            messages=tracking_msg
        )
        db.session.add(tracking)

        # 11. Actualizar timestamp de modificación en la solicitud
        req.updated_at = datetime.now(timezone.utc)

        # 12. Commit atómico
        planning._skip_auto_audit = True
        justification_record._skip_auto_audit = True
        req._skip_auto_audit = True
        db.session.commit()

        # Auditoría transversal de reprogramación ordinaria
        try:
            from app.binnacle.services import BinnacleService
            from app.binnacle.types import AuditModule, AuditAction, AuditStatus
            BinnacleService.create_log_entry(
                module=AuditModule.REQUESTS.value,
                action_type=AuditAction.REPROGRAMAR_JORNADA.value,
                description=f"Reprogramación ordinaria #{planning.rescheduled_count} para solicitud {req.request_code} agendada para el {formatted_date}. Motivo: {reason.name}",
                target_table='sages.request_plannings',
                record_id=planning.id,
                old_values={'planned_for': old_planned_str, 'rescheduled_count': old_resched_count},
                new_values={
                    'planned_for': parsed_date.isoformat(),
                    'rescheduled_count': planning.rescheduled_count,
                    'reason': reason.name,
                    'justification': clean_justification
                },
                status=AuditStatus.MODIFICADO.value
            )
        except Exception as audit_err:
            import logging
            logging.getLogger(__name__).warning(f"No se pudo registrar bitácora en reschedule_training_session: {audit_err}")

        # 13. Despacho de notificaciones y correo institucional (bloque protegido)
        try:
            from app.notifications.services import NotificationService
            from app.notifications.enums import NotificationEvent
            from app.utils.email_utils import send_request_rescheduled_email

            training_name = req.training.name if req.training else "Tema Formativo"
            inst_name = req.institutional_staff.institution.institution_name if req.institutional_staff and req.institutional_staff.institution else "Plantel Educativo"

            context = {
                "institution_name": inst_name,
                "training_name": training_name,
                "new_date": formatted_date,
                "reason_name": reason.name,
                "justification": clean_justification,
                "_display": [
                    ("Código de Solicitud", req.request_code),
                    ("Institución", inst_name),
                    ("Taller Formativo", training_name),
                    ("Nueva Fecha", formatted_date),
                    ("Motivo", reason.name),
                    ("Justificación", clean_justification),
                ],
            }

            # Notificar en sistema a los afiliados del plantel
            if req.institutional_staff and req.institutional_staff.institution_id:
                NotificationService.notify_institution_affiliates(
                    institution_id=req.institutional_staff.institution_id,
                    event=NotificationEvent.REQUEST_RESCHEDULED,
                    context=context,
                    redirect_url=f"/requests/my-requests/{req.id}",
                    action_text="Ver Nueva Fecha"
                )

            # Notificar por correo asíncrono al solicitante
            if req.institutional_staff and req.institutional_staff.person and req.institutional_staff.person.email:
                applicant_p = req.institutional_staff.person
                applicant_name = f"{applicant_p.first_name} {applicant_p.last_name}".strip()
                send_request_rescheduled_email(
                    to_email=applicant_p.email,
                    full_name=applicant_name,
                    institution_name=inst_name,
                    request_code=req.request_code,
                    new_planned_date=formatted_date,
                    reason_name=reason.name,
                    justification=clean_justification
                )
        except Exception as notify_err:
            import logging
            logging.getLogger(__name__).error(f"Fallo no crítico al despachar comunicaciones de reprogramación (ID {req.id}): {notify_err}")

        return True, "Fecha de jornada formativa reprogramada exitosamente.", {
            "new_planned_for": formatted_date,
            "raw_new_date": parsed_date.isoformat(),
            "rescheduled_count": planning.rescheduled_count,
            "reason_name": reason.name
        }

    except Exception as e:
        db.session.rollback()
        import logging
        logging.getLogger(__name__).error(f"Error transaccional en reschedule_training_session (ID {request_id}): {e}")
        return False, "Ocurrió un error transaccional interno al reprogramar la jornada.", {}


# ---------------------------------------------------------------------------
# US-38: Monitoreo Nacional con Semáforo y Pre-filtrado
# ---------------------------------------------------------------------------


def _evaluate_traffic_light(req: Request, now_dt: datetime) -> dict:
    """
    Evalúa dinámicamente el semáforo ANS (SLA) Verde / Amarillo / Rojo:

    🟢 Verde  – Dentro del tiempo ANS:
        * STAT-003 / STAT-004 con < 24 h transcurridas.
        * STAT-005 (Planificada) – considerada en norma.
        * STAT-006 (En Proceso) con ≤ 10 días.
        * STAT-007 (Completado) – cerrada en norma.

    🟡 Amarillo – Zona de advertencia:
        * STAT-003 / STAT-004 con entre 24 h y 72 h.

    🔴 Rojo – Crítico / Vencido:
        * STAT-003 / STAT-004 con > 72 h sin atender.
        * STAT-006 (En Proceso) con > 10 días continuos.
    """
    status_code = req.status.status_code if req.status else ''

    # Asegurar fechas con timezone UTC
    created_at = req.created_at
    if created_at and created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    elif not created_at:
        created_at = now_dt

    # 1. Completado (STAT-007) → Verde
    if status_code == 'STAT-007':
        finished_at = req.finished_at
        if finished_at and finished_at.tzinfo is None:
            finished_at = finished_at.replace(tzinfo=timezone.utc)

        if finished_at:
            days_to_finish = max(0, (finished_at - created_at).days)
        else:
            days_to_finish = max(0, (now_dt - created_at).days)

        if days_to_finish == 0:
            text = "Cerrada el mismo día"
        elif days_to_finish == 1:
            text = "Cerrada en 1 día"
        else:
            text = f"Cerrada en {days_to_finish} días"

        return {
            "color": "green",
            "badge_class": "badge-ans-green",
            "text": text,
            "risk_level": 3
        }

    # 2. Nuevo (STAT-003) y Pendiente de Revisión (STAT-004)
    if status_code in ('STAT-003', 'STAT-004'):
        delta_seconds = (now_dt - created_at).total_seconds()
        delta_hours = max(0.0, delta_seconds / 3600.0)
        days = int(delta_hours // 24)

        if delta_hours > 72.0:
            # 🔴 Rojo – Límite ANS superado
            text = f"+{days} días sin atender" if days >= 3 else "Límite ANS excedido"
            return {
                "color": "red",
                "badge_class": "badge-ans-red",
                "text": text,
                "risk_level": 1
            }
        elif delta_hours >= 24.0:
            # 🟡 Amarillo – Zona de advertencia (24 h – 72 h)
            day_text = "1 día" if days == 1 else f"{days} días"
            return {
                "color": "yellow",
                "badge_class": "badge-ans-yellow",
                "text": f"{day_text} sin atender",
                "risk_level": 2
            }
        else:
            # 🟢 Verde – Dentro del tiempo ANS (< 24 h)
            return {
                "color": "green",
                "badge_class": "badge-ans-green",
                "text": "En tiempo ANS",
                "risk_level": 3
            }

    # 3. Planificada (STAT-005) y En Proceso (STAT-006) — sincronizado con evaluate_request_sla
    if status_code in ('STAT-005', 'STAT-006'):
        sla_eval = evaluate_request_sla(req)
        active_plan = get_request_active_planning(req)
        ref_dt = (
            active_plan.accepted_at
            if (active_plan and getattr(active_plan, 'accepted_at', None))
            else created_at
        )
        if ref_dt.tzinfo is None:
            ref_dt = ref_dt.replace(tzinfo=timezone.utc)
        days_in_process = max(0, (now_dt - ref_dt).days)

        if sla_eval.get('is_delayed'):
            return {
                "color": "red",
                "badge_class": "badge-ans-red",
                "text": "Plazo de ejecución excedido" if status_code == 'STAT-005' else f"+{days_in_process} días en proceso",
                "risk_level": 1
            }
        if status_code == 'STAT-005':
            return {
                "color": "green",
                "badge_class": "badge-ans-green",
                "text": "Planificada",
                "risk_level": 3
            }
        days_str = "1 día" if days_in_process == 1 else f"{days_in_process} días"
        return {
            "color": "green",
            "badge_class": "badge-ans-green",
            "text": f"En atención ({days_str})",
            "risk_level": 3
        }

    # Otros estados archivados (STAT-008, STAT-009, etc.) → Gris
    return {
        "color": "gray",
        "badge_class": "badge-ans-gray",
        "text": req.status.status_name if req.status else "Archivada",
        "risk_level": 4
    }




def get_national_monitoring_data(
    state_id: int | None = None,
    search: str | None = None,
    module_id: int | None = None,
    status_id: int | str | None = None,
    traffic_light: str | None = None,
    page: int = 1,
    per_page: int = 10
) -> dict:
    """
    Obtiene las métricas KPI y el listado paginado de solicitudes para el
    Tablero de Monitoreo Nacional del Super Administrador (US-38).
    Aplica carga ansiosa con joinedload para eliminar el problema N+1.
    """
    now_dt = datetime.now(timezone.utc)

    # ---------------------------------------------------------
    # 1. Agregación de KPIs  (mismos JOINs que la consulta paginada)
    # ---------------------------------------------------------
    kpi_query = db.session.query(
        Status.status_code,
        func.count(Request.id)
    ).select_from(Request).join(
        Status, Request.status_id == Status.id
    ).join(
        InstitutionalStaff, Request.institutional_staff_id == InstitutionalStaff.id
    ).join(
        Institution, InstitutionalStaff.institution_id == Institution.id
    ).join(
        Parish, Institution.parish_id == Parish.id
    ).join(
        Municipality, Parish.municipality_id == Municipality.id
    ).join(
        State, Municipality.state_id == State.id
    ).join(
        Training, Request.training_id == Training.id
    ).filter(
        Request.historical == False
    )

    if state_id:
        kpi_query = kpi_query.filter(Municipality.state_id == state_id)

    if module_id:
        kpi_query = kpi_query.filter(Training.training_module_id == module_id)

    if status_id:
        if isinstance(status_id, int) or (isinstance(status_id, str) and status_id.isdigit()):
            kpi_query = kpi_query.filter(Request.status_id == int(status_id))
        elif isinstance(status_id, str) and status_id.startswith('STAT-'):
            kpi_query = kpi_query.filter(Status.status_code == status_id)

    if search:
        search_clean = search.strip()
        if search_clean:
            search_pattern = f"%{search_clean}%"
            kpi_query = kpi_query.filter(
                or_(
                    Institution.institution_name.ilike(search_pattern),
                    Training.name.ilike(search_pattern)
                )
            )

    status_counts = dict(kpi_query.group_by(Status.status_code).all())

    kpis = {
        "total": sum(status_counts.values()),
        "completed": status_counts.get('STAT-007', 0),
        "in_process": status_counts.get('STAT-006', 0),
        "planned": status_counts.get('STAT-005', 0),
        "pending": (
            status_counts.get('STAT-003', 0) +
            status_counts.get('STAT-004', 0)
        )
    }


    # ---------------------------------------------------------
    # 2. Consulta Paginada de Solicitudes con Carga Ansiosa
    # ---------------------------------------------------------
    query = Request.query.filter(
        Request.historical == False
    ).join(
        Status, Request.status_id == Status.id
    ).join(
        InstitutionalStaff, Request.institutional_staff_id == InstitutionalStaff.id
    ).join(
        Institution, InstitutionalStaff.institution_id == Institution.id
    ).join(
        Parish, Institution.parish_id == Parish.id
    ).join(
        Municipality, Parish.municipality_id == Municipality.id
    ).join(
        State, Municipality.state_id == State.id
    ).join(
        Training, Request.training_id == Training.id
    ).options(
        joinedload(Request.status),
        joinedload(Request.training).joinedload(Training.training_module),
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.institution)
            .joinedload(Institution.parish).joinedload(Parish.municipality).joinedload(Municipality.state),
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.person),
        joinedload(Request.attended_by).joinedload(User.person),
        joinedload(Request.plannings),
        joinedload(Request.justifications)
    )

    # Filtro Territorial
    if state_id:
        query = query.filter(Municipality.state_id == state_id)

    # Filtro de Búsqueda Textual (Plantel o Tema Formativo)
    if search:
        search_clean = search.strip()
        if search_clean:
            search_pattern = f"%{search_clean}%"
            query = query.filter(
                or_(
                    Institution.institution_name.ilike(search_pattern),
                    Training.name.ilike(search_pattern)
                )
            )

    # Filtro por Módulo
    if module_id:
        query = query.filter(Training.training_module_id == module_id)

    # Filtro por Estatus
    if status_id:
        if isinstance(status_id, int) or (isinstance(status_id, str) and status_id.isdigit()):
            query = query.filter(Request.status_id == int(status_id))
        elif isinstance(status_id, str) and status_id.startswith('STAT-'):
            query = query.filter(Status.status_code == status_id)

    # Ordenamiento por Semáforo de Prioridad Estricto (alineado con Gestión Estadal)
    risk_order = case(
        (Status.status_code == 'STAT-003', 1),
        (Status.status_code.in_(['STAT-004', 'STAT-005', 'STAT-006']), 2),
        (Status.status_code.in_(['STAT-007', 'STAT-008', 'STAT-009']), 3),
        else_=4
    )
    query = query.order_by(risk_order.asc(), Request.created_at.asc())

    # Cota de Paginación Defensiva
    safe_page = max(1, page) if isinstance(page, int) else 1
    safe_per_page = min(max(1, per_page), 50) if isinstance(per_page, int) else 10
    now_local = to_caracas_time(now_dt)

    def _decorate_monitoring_request(req_obj: Request) -> None:
        req_obj.traffic_light = _evaluate_traffic_light(req_obj, now_dt)
        sla_eval = evaluate_request_sla(req_obj, now_local=now_local)
        _apply_detail_traffic_light(req_obj, sla_eval, now_local)

    clean_traffic = traffic_light.strip().lower() if isinstance(traffic_light, str) else ''
    if clean_traffic in ('red', 'yellow', 'green'):
        import math
        from types import SimpleNamespace

        all_items = query.all()
        for req in all_items:
            _decorate_monitoring_request(req)

        filtered_items = [r for r in all_items if r.traffic_light_color == clean_traffic]
        total = len(filtered_items)
        pages = math.ceil(total / safe_per_page) if total > 0 else 0
        start_idx = (safe_page - 1) * safe_per_page
        page_items = filtered_items[start_idx:start_idx + safe_per_page]
        pagination = SimpleNamespace(
            items=page_items,
            page=safe_page,
            per_page=safe_per_page,
            total=total,
            pages=pages,
            has_prev=safe_page > 1,
            has_next=safe_page < pages,
            prev_num=safe_page - 1 if safe_page > 1 else None,
            next_num=safe_page + 1 if safe_page < pages else None,
        )
    else:
        pagination = query.paginate(page=safe_page, per_page=safe_per_page, error_out=False)
        for req in pagination.items:
            _decorate_monitoring_request(req)

    return {
        "kpis": kpis,
        "pagination": pagination,
        "requests": pagination.items
    }


# ---------------------------------------------------------------------------
# US-38-actividad2: Auditoría de Retrasos SLA y Exigencia Coercitiva
# ---------------------------------------------------------------------------

def get_delays_audit_data(
    user,
    state_id: int | None = None,
    justification_status: str = 'all',
    search: str | None = None,
    page: int = 1,
    per_page: int = 10
) -> dict:
    """
    Obtiene los expedientes que han vulnerado los tiempos normativos ANS (SLA)
    para el panel de fiscalización del Super Administrador (Vista A.2).
    
    Criterios de Mora Obligatorios:
      1. Atención Inicial (> 72 horas continuas):
         Status in ('STAT-003', 'STAT-004') and (NOW() - created_at > 72 hours)
      2. Ejecución Presencial (> 10 días continuos):
         Status == 'STAT-006' and (NOW() - accepted_at > 10 days o NOW() - created_at > 10 days)
    """
    now_dt = datetime.now(timezone.utc)

    # Subconsulta para planificaciones (máxima fecha de aceptación y última fecha pautada)
    planning_subquery = db.session.query(
        RequestPlanning.requests_id,
        func.max(RequestPlanning.accepted_at).label('max_accepted_at'),
        func.max(RequestPlanning.planned_for).label('max_planned_for')
    ).group_by(RequestPlanning.requests_id).subquery()

    # Subconsulta para justificaciones de mora formal registradas
    just_subquery = db.session.query(
        RequestJustification.request_id,
        func.count(RequestJustification.id).label('just_count')
    ).filter(
        RequestJustification.justification_type.in_(['RETRASO_ATENCION', 'RETRASO_EJECUCION'])
    ).group_by(RequestJustification.request_id).subquery()

    # Criterio SQL de Mora (incluye STAT-005 y STAT-006)
    cond_atencion = and_(
        Status.status_code.in_(['STAT-003', 'STAT-004']),
        func.now() - Request.created_at > text("INTERVAL '72 hours'")
    )
    cond_ejecucion = and_(
        Status.status_code.in_(['STAT-005', 'STAT-006']),
        or_(
            and_(
                planning_subquery.c.max_accepted_at.isnot(None),
                func.now() - planning_subquery.c.max_accepted_at > text("INTERVAL '10 days'")
            ),
            and_(
                planning_subquery.c.max_planned_for.isnot(None),
                planning_subquery.c.max_planned_for < func.current_date()
            ),
            func.now() - Request.created_at > text("INTERVAL '10 days'")
        )
    )

    # 1. Agregación de Contadores Métricos KPI
    kpi_query = db.session.query(
        func.count(Request.id).label('total'),
        func.count(case((just_subquery.c.just_count.is_(None), 1))).label('unjustified'),
        func.count(case((just_subquery.c.just_count > 0, 1))).label('justified')
    ).select_from(Request).join(
        Status, Request.status_id == Status.id
    ).join(
        InstitutionalStaff, Request.institutional_staff_id == InstitutionalStaff.id
    ).join(
        Institution, InstitutionalStaff.institution_id == Institution.id
    ).join(
        Parish, Institution.parish_id == Parish.id
    ).join(
        Municipality, Parish.municipality_id == Municipality.id
    ).outerjoin(
        planning_subquery, planning_subquery.c.requests_id == Request.id
    ).outerjoin(
        just_subquery, just_subquery.c.request_id == Request.id
    ).filter(
        Request.historical == False,
        or_(cond_atencion, cond_ejecucion)
    )

    if state_id:
        kpi_query = kpi_query.filter(Municipality.state_id == state_id)

    kpi_res = kpi_query.first()
    kpis = {
        'total': kpi_res.total if kpi_res and kpi_res.total else 0,
        'unjustified': kpi_res.unjustified if kpi_res and kpi_res.unjustified else 0,
        'justified': kpi_res.justified if kpi_res and kpi_res.justified else 0,
    }

    # 2. Consulta Paginada de Solicitudes en Mora con JoinedLoad
    query = Request.query.join(
        Status, Request.status_id == Status.id
    ).join(
        InstitutionalStaff, Request.institutional_staff_id == InstitutionalStaff.id
    ).join(
        Institution, InstitutionalStaff.institution_id == Institution.id
    ).join(
        Parish, Institution.parish_id == Parish.id
    ).join(
        Municipality, Parish.municipality_id == Municipality.id
    ).join(
        State, Municipality.state_id == State.id
    ).join(
        Training, Request.training_id == Training.id
    ).outerjoin(
        planning_subquery, planning_subquery.c.requests_id == Request.id
    ).outerjoin(
        just_subquery, just_subquery.c.request_id == Request.id
    ).filter(
        Request.historical == False,
        or_(cond_atencion, cond_ejecucion)
    ).options(
        joinedload(Request.status),
        joinedload(Request.training).joinedload(Training.training_module),
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.institution)
            .joinedload(Institution.parish).joinedload(Parish.municipality).joinedload(Municipality.state),
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.person),
        joinedload(Request.attended_by).joinedload(User.person),
        joinedload(Request.plannings),
        joinedload(Request.justifications).joinedload(RequestJustification.reason)
    )

    if state_id:
        query = query.filter(Municipality.state_id == state_id)

    if justification_status == 'unjustified':
        query = query.filter(just_subquery.c.just_count.is_(None))
    elif justification_status == 'justified':
        query = query.filter(just_subquery.c.just_count > 0)

    if search:
        search_clean = search.strip()
        if search_clean:
            search_pattern = f"%{search_clean}%"
            query = query.filter(
                or_(
                    Request.request_code.ilike(search_pattern),
                    Institution.institution_name.ilike(search_pattern),
                    Training.name.ilike(search_pattern)
                )
            )

    # Ordenamiento: Casos sin justificar (más críticos) primero, luego por mayor antigüedad
    query = query.order_by(
        case((just_subquery.c.just_count.is_(None), 1), else_=2).asc(),
        Request.created_at.asc()
    )

    safe_page = max(1, page) if isinstance(page, int) else 1
    safe_per_page = min(max(1, per_page), 50) if isinstance(per_page, int) else 10

    pagination = query.paginate(page=safe_page, per_page=safe_per_page, error_out=False)

    # Clasificación y enriquecimiento dinámico de cada registro
    for req in pagination.items:
        created_at = req.created_at
        if created_at and created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        elif not created_at:
            created_at = now_dt

        # Determinar si existe descargo registrado
        has_just = any(
            j.justification_type in ('RETRASO_ATENCION', 'RETRASO_EJECUCION')
            for j in req.justifications
        )
        req.has_justification = has_just

        # Fase de mora y cómputo de demora
        status_code = req.status.status_code if req.status else ''
        if status_code in ('STAT-003', 'STAT-004'):
            req.mora_phase = "Atención Inicial"
            delta_hours = max(0.0, (now_dt - created_at).total_seconds() / 3600.0)
            days = int(delta_hours // 24)
            req.delay_days = days
            req.delay_text = f"+{days} días sin atender" if days >= 3 else "Límite ANS superado"
        else:
            req.mora_phase = "Ejecución Presencial"
            accepted_at = None
            if req.plannings:
                for p in req.plannings:
                    if p.accepted_at:
                        accepted_at = p.accepted_at
                        if accepted_at.tzinfo is None:
                            accepted_at = accepted_at.replace(tzinfo=timezone.utc)
                        break
            ref_dt = accepted_at if accepted_at else created_at
            days_proc = max(0, (now_dt - ref_dt).days)
            req.delay_days = days_proc
            req.delay_text = f"+{days_proc} días en proceso"

    return {
        "kpis": kpis,
        "pagination": pagination,
        "requests": pagination.items
    }


def get_request_justification_detail(request_id: int) -> dict | None:
    """
    Retorna el detalle serializado del descargo operativo asociado a una solicitud demorada
    (RETRASO_ATENCION o RETRASO_EJECUCION).
    """
    req = Request.query.options(
        joinedload(Request.status),
        joinedload(Request.attended_by).joinedload(User.person),
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.institution)
            .joinedload(Institution.parish).joinedload(Parish.municipality).joinedload(Municipality.state),
        joinedload(Request.justifications).joinedload(RequestJustification.reason),
        joinedload(Request.justifications).joinedload(RequestJustification.user).joinedload(User.person),
        joinedload(Request.tracking_steps)
    ).get(request_id)

    if not req:
        return None

    delay_just = None
    for j in req.justifications:
        if j.justification_type in ('RETRASO_ATENCION', 'RETRASO_EJECUCION'):
            delay_just = j
            break

    if not delay_just:
        return None

    inst_name = "Plantel Educativo"
    state_name = "Nacional"
    try:
        if req.institutional_staff and req.institutional_staff.institution:
            inst_name = req.institutional_staff.institution.institution_name
            state_name = req.institutional_staff.institution.parish.municipality.state.name
    except (AttributeError, IndexError):
        pass

    if delay_just.user and delay_just.user.person:
        jp = delay_just.user.person
        submitted_by = f"{jp.first_name} {jp.last_name} ({state_name})"
    elif req.attended_by and req.attended_by.person:
        p = req.attended_by.person
        submitted_by = f"{p.first_name} {p.last_name} (Admin Estadal {state_name})"
    else:
        submitted_by = f"Administración Estadal ({state_name})"

    # Priorizar created_at propio de RequestJustification; respaldo en tracking o fechas del expediente
    just_dt = getattr(delay_just, 'created_at', None)
    if not just_dt and req.tracking_steps:
        for t in reversed(req.tracking_steps):
            msg = (t.messages or "").lower()
            if "justificaci" in msg or "descargo" in msg:
                just_dt = t.created_at
                break
    if not just_dt:
        just_dt = req.updated_at or req.created_at or datetime.now(timezone.utc)
    if just_dt.tzinfo is not None:
        just_dt = to_caracas_time(just_dt)
    created_at_str = just_dt.strftime("%d/%m/%Y %I:%M %p")

    reason_name = delay_just.reason.name if delay_just.reason else "Causa Operativa Justificada"

    return {
        "request_code": req.request_code,
        "institution_name": inst_name,
        "reason_name": reason_name,
        "submitted_by": submitted_by,
        "created_at": created_at_str,
        "justification_text": delay_just.justification,
        "justification_type": delay_just.justification_type
    }


def _has_formal_justification_demand(req) -> bool:
    """Verifica si el Super Administrador ya emitió una exigencia formal en la fase actual."""
    status_code = req.status.status_code if getattr(req, 'status', None) else ''
    accepted_dt = None
    if status_code in ('STAT-004', 'STAT-005', 'STAT-006'):
        active_plan = get_request_active_planning(req)
        if active_plan and getattr(active_plan, 'accepted_at', None):
            accepted_dt = active_plan.accepted_at
            if accepted_dt.tzinfo is None:
                accepted_dt = accepted_dt.replace(tzinfo=timezone.utc)

    steps = getattr(req, 'tracking_steps', None) or getattr(req, 'trackings', None) or []
    for t in steps:
        if 'exigencia formal' in (t.messages or '').lower():
            t_dt = getattr(t, 'created_at', None)
            if t_dt is not None and t_dt.tzinfo is None:
                t_dt = t_dt.replace(tzinfo=timezone.utc)
            if accepted_dt is not None and t_dt is not None and t_dt < accepted_dt:
                continue
            return True
    return False


def demand_delay_response(request_id: int, super_admin_user) -> tuple[bool, str, int]:
    """
    Registra la exigencia formal al operador responsable por vulneración del ANS.
    Bloqueado estrictamente a una sola exigencia por solicitud para evitar spam.
    Registra trazabilidad en expediente, auditoría en bitácora, notificación in-app y correo de intimación ANS.
    """
    from app.models.request_tracking_model import RequestTracking

    req = Request.query.options(
        joinedload(Request.status),
        joinedload(Request.attended_by).joinedload(User.person),
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.institution)
            .joinedload(Institution.parish).joinedload(Parish.municipality).joinedload(Municipality.state),
        joinedload(Request.plannings),
        joinedload(Request.justifications),
        joinedload(Request.tracking_steps)
    ).get(request_id)

    if not req:
        return False, "La solicitud indicada no existe.", 404

    if req.historical:
        return False, "La solicitud es histórica y no admite acciones disciplinarias.", 422

    now_dt = datetime.now(timezone.utc)
    created_at = req.created_at
    if created_at and created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    elif not created_at:
        created_at = now_dt

    status_code = req.status.status_code if req.status else ''
    if status_code not in ('STAT-003', 'STAT-004', 'STAT-005', 'STAT-006'):
        return False, "El expediente no se encuentra en un estado operativo activo que admita requerimiento.", 422

    sla_eval = evaluate_request_sla(req)
    is_delayed = sla_eval['is_delayed']

    if sla_eval['has_phase_justification']:
        return False, "El expediente ya cuenta con un descargo formal consignado en esta fase.", 422

    # Bloqueo estricto: Una sola exigencia por fase para evitar spam
    if _has_formal_justification_demand(req):
        return False, "Ya se ha emitido una exigencia formal previa para este expediente. Debe esperar la respuesta.", 422

    demand_reason_label = (
        "vencimiento de plazos normativos"
        if is_delayed
        else "requerimiento directo de supervisión nacional"
    )

    # Trazabilidad en sages.request_trackings
    tracking = RequestTracking(
        request_id=req.id,
        user_id=super_admin_user.id,
        messages=f"La Gerencia General (Super Administrador) ha emitido una exigencia formal de justificación operativa por {demand_reason_label}."
    )
    req.tracking_steps.append(tracking)
    tracking._skip_auto_audit = True
    req._skip_auto_audit = True
    db.session.commit()

    # Auditoría transversal de exigencia de respuesta ANS
    try:
        from app.binnacle.services import BinnacleService
        from app.binnacle.types import AuditModule, AuditAction, AuditStatus
        BinnacleService.create_log_entry(
            module=AuditModule.REQUESTS.value,
            action_type=AuditAction.EXIGENCIA_RESPUESTA_ANS.value,
            description=f"Exigencia formal de respuesta ANS emitida por Super Administrador para la solicitud {req.request_code}",
            target_table='sages.requests',
            record_id=req.id,
            new_values={'request_code': req.request_code, 'status_code': status_code},
            status=AuditStatus.COMPLETADO.value
        )
    except Exception as audit_err:
        import logging
        logging.getLogger(__name__).warning(f"No se pudo registrar bitácora en demand_delay_response: {audit_err}")

    inst_name = (
        req.institutional_staff.institution.institution_name
        if (req.institutional_staff and req.institutional_staff.institution)
        else "Institución"
    )

    # Notificación In-App: Reclamo de atención por vencimiento de SLA
    try:
        context_data = {
            "institution_name": inst_name,
            "request_code": req.request_code,
            "delay_stage": "Vencimiento de plazos normativos",
            "demand_message": "La Gerencia General exige consignar justificación operativa inmediata.",
            "_display": [
                ("Código de Solicitud", req.request_code),
                ("Institución", inst_name),
                ("Etapa", "Vencimiento de plazos normativos"),
                ("Observación", "La Gerencia General exige consignar justificación operativa inmediata."),
            ],
        }
        if req.attended_by_id:
            NotificationService.notify_user(
                user_id=req.attended_by_id,
                event=NotificationEvent.REQUEST_SLA_DEMAND,
                context=context_data,
                redirect_url=f"/requests/{req.id}/detail",
                action_text="Atender Reclamo Urgente"
            )
        else:
            NotificationService.notify_role(
                role_name="state_admin",
                event=NotificationEvent.REQUEST_SLA_DEMAND,
                context=context_data,
                state_id=_get_request_state_id(req),
                redirect_url=f"/requests/{req.id}/detail",
                action_text="Atender Reclamo Urgente"
            )
    except Exception as notif_err:
        import logging
        logging.getLogger(__name__).warning(f"No se pudo emitir notificación REQUEST_SLA_DEMAND: {notif_err}")

    # Despacho de correo de intimación ANS (SLA)
    try:
        import logging
        from app.utils.email_utils import send_delay_demand_email

        logger = logging.getLogger(__name__)
        phase_name = (
            req.status.status_name
            if (req.status and req.status.status_name)
            else ("Atención Inicial" if status_code == "STAT-003" else "Ejecución / Planificación")
        )
        if is_delayed:
            elapsed_hours = max(0, int((now_dt - created_at).total_seconds() // 3600))
            if elapsed_hours >= 24:
                delay_info = f"{elapsed_hours // 24} día(s) desde radicación (plazo ANS vencido)"
            else:
                delay_info = f"{elapsed_hours} hora(s) desde radicación (plazo ANS vencido)"
        else:
            delay_info = "Requerimiento directo de supervisión nacional"

        recipients: list[tuple[str, str]] = []
        seen_emails: set[str] = set()

        if req.attended_by_id and req.attended_by:
            email = (
                (req.attended_by.person.email or "").strip()
                if req.attended_by.person
                else ""
            )
            if "@" in email:
                recipient_name = getattr(req.attended_by, "full_name", None) or req.attended_by.user_name
                seen_emails.add(email.lower())
                recipients.append((email, recipient_name))
            else:
                logger.warning(
                    f"Operador asignado (user_id={req.attended_by_id}) sin correo válido para exigencia ANS {req.request_code}"
                )
        elif not req.attended_by_id:
            target_state_id = _get_request_state_id(req)
            if target_state_id is None:
                logger.warning(
                    f"No se pudo determinar state_id para solicitud sin asignar {req.request_code}; se omite despacho de correo a state_admin."
                )
            else:
                active_status = Status.query.filter_by(status_code='STAT-001').first()
                if active_status is not None:
                    from app.models.person_model import Person
                    from app.models.role_model import Role
                    from app.models.role_user_model import RoleUser
                    from app.models.company_staff_model import CompanyStaff
                    from app.models.place_model import Place

                    state_admins = (
                        db.session.query(User)
                        .options(joinedload(User.person))
                        .join(RoleUser, User.id == RoleUser.user_id)
                        .join(Role, Role.id == RoleUser.role_id)
                        .join(Person, User.person_id == Person.id)
                        .join(CompanyStaff, Person.id == CompanyStaff.person_id)
                        .join(Place, CompanyStaff.place_id == Place.id)
                        .join(Parish, Place.parish_id == Parish.id)
                        .join(Municipality, Parish.municipality_id == Municipality.id)
                        .filter(
                            func.lower(Role.name) == 'state_admin',
                            User.status_id == active_status.id,
                            CompanyStaff.status_id == active_status.id,
                            Municipality.state_id == target_state_id,
                        )
                        .distinct()
                        .all()
                    )
                    for admin in state_admins:
                        email = (admin.person.email or "").strip() if admin.person else ""
                        if "@" not in email:
                            continue
                        email_key = email.lower()
                        if email_key in seen_emails:
                            continue
                        seen_emails.add(email_key)
                        recipient_name = getattr(admin, "full_name", None) or admin.user_name
                        recipients.append((email, recipient_name))

        for to_email, recipient_name in recipients:
            try:
                send_delay_demand_email(
                    to_email=to_email,
                    recipient_name=recipient_name,
                    request_code=req.request_code,
                    institution_name=inst_name,
                    delay_info=delay_info,
                    phase_name=phase_name,
                )
            except Exception as send_err:
                logger.warning(
                    f"No se pudo enviar correo send_delay_demand_email a {to_email} ({req.request_code}): {send_err}"
                )
    except Exception as email_err:
        import logging
        logging.getLogger(__name__).warning(f"No se pudo despachar correo send_delay_demand_email: {email_err}")

    return True, "Exigencia formal registrada exitosamente en el expediente.", 200


# ---------------------------------------------------------------------------
# SLA Gate: Justificación Obligatoria de Retraso (Modal Bloqueante)
# ---------------------------------------------------------------------------

def get_delay_reasons() -> list:
    """
    Retorna el catálogo de razones válidas para justificación de mora ANS.
    Filtra prioritariamente las razones con prefijo 'RSL-' (Retraso SLA).
    """
    from app.models.reason_model import Reason
    reasons = Reason.query.filter(
        Reason.reason_code.like('RSL-%')
    ).order_by(Reason.name.asc()).all()

    # Fallback: Si no existen razones específicas RSL-, devolver todas
    if not reasons:
        reasons = Reason.query.order_by(Reason.name.asc()).all()

    return [{'id': r.id, 'code': r.reason_code, 'name': r.name} for r in reasons]


def submit_delay_justification(
    request_id: int,
    admin_user,
    reason_id: int,
    justification_text: str
) -> tuple[bool, str, int]:
    """
    Registra el descargo formal de mora ANS (SLA Gate) para una solicitud bloqueada.

    Reglas de Negocio:
      - Solo aplica a solicitudes con bloqueo activo ANS.
      - El texto del descargo debe tener mínimo 20 caracteres.
      - La razón debe existir en el catálogo sages.reasons.
      - Determina el tipo automáticamente: RETRASO_ATENCION o RETRASO_EJECUCION.
      - Persiste en sages.request_justifications y genera tracking (sin bitácora ni notificaciones).
      - Bloquea spam: solo permite una justificación por expediente.
      - Retorna (success: bool, message: str, http_status: int).
    """
    from app.models.reason_model import Reason
    from app.models.request_tracking_model import RequestTracking

    # ── 1. Validaciones de Entrada ──────────────────────────────────────────
    if not justification_text or len(justification_text.strip()) < 20:
        return False, "El descargo debe contener al menos 20 caracteres.", 400

    justification_text = justification_text.strip()

    # ── 2. Cargar Solicitud con Carga Ansiosa ───────────────────────────────
    req = Request.query.options(
        joinedload(Request.status),
        joinedload(Request.justifications),
        joinedload(Request.plannings),
        joinedload(Request.tracking_steps),
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.institution)
    ).get(request_id)

    if not req:
        return False, "La solicitud indicada no existe.", 404

    if req.historical:
        return False, "La solicitud es histórica y no admite justificaciones operativas.", 422

    # ── 2b. Aislamiento Territorial y de Titularidad ────────────────────────
    if admin_user:
        admin_state_id = get_admin_state_id(admin_user)
        req_state_id = _get_request_state_id(req)
        if not admin_state_id or req_state_id != admin_state_id:
            return False, "Acceso denegado: El expediente pertenece a otra jurisdicción territorial.", 403

    if req.attended_by_id is not None and (not admin_user or req.attended_by_id != admin_user.id):
        return False, "Acceso denegado: Solo el administrador responsable asignado puede justificar este expediente.", 403

    # ── 3. Verificar Estado de Bloqueo ANS (Centralizado) ───────────────────
    now_local = get_caracas_now()
    sla_eval = evaluate_request_sla(req, now_local=now_local)
    has_delay_block = sla_eval['has_delay_block']
    justification_type = sla_eval['justification_type']

    if not has_delay_block:
        if sla_eval['has_phase_justification']:
            return False, "Este expediente ya cuenta con un descargo formal registrado.", 422
        return False, "Este expediente no presenta bloqueo ANS activo que requiera justificación.", 422

    # ── 4. Validar Razón ────────────────────────────────────────────────────
    reason = Reason.query.get(reason_id)
    if not reason:
        return False, "La razón seleccionada no es válida.", 400
      
    # ── 5. Transacción Atómica ──────────────────────────────────────────────
    try:
        # 5a. Persistir Justificación
        new_just = RequestJustification(
            request_id=req.id,
            reason_id=reason.id,
            user_id=admin_user.id if admin_user else None,
            justification_type=justification_type,
            justification=justification_text
        )
        req.justifications.append(new_just)

        # 5b. Tracking de Trazabilidad en el Expediente
        admin_name = "Administrador"
        if admin_user and hasattr(admin_user, 'person') and admin_user.person:
            admin_name = f"{admin_user.person.first_name} {admin_user.person.last_name}"

        tracking = RequestTracking(
            request_id=req.id,
            user_id=admin_user.id,
            messages=(
                f"Descargo formal de justificación registrado por {admin_name}. "
                f"Razón: {reason.name}. Tipo: {justification_type}."
            )
        )
        req.tracking_steps.append(tracking)

        new_just._skip_auto_audit = True
        req._skip_auto_audit = True
        db.session.commit()

        # Auditoría transversal de descargo de retraso ANS
        try:
            from app.binnacle.services import BinnacleService
            from app.binnacle.types import AuditModule, AuditAction, AuditStatus
            BinnacleService.create_log_entry(
                module=AuditModule.REQUESTS.value,
                action_type=AuditAction.DESCARGO_RETRASO_ANS.value,
                description=f"Descargo formal de retraso ANS ({justification_type}) consignado para la solicitud {req.request_code}. Razón: {reason.name}",
                target_table='sages.request_justifications',
                record_id=new_just.id,
                new_values={
                    'request_code': req.request_code,
                    'justification_type': justification_type,
                    'reason': reason.name,
                    'justification': justification_text
                },
                status=AuditStatus.COMPLETADO.value
            )
        except Exception as audit_err:
            import logging
            logging.getLogger(__name__).warning(f"No se pudo registrar bitácora en submit_delay_justification: {audit_err}")

        # Notificación In-App: Justificación de retraso registrada (Al Super Administrador)
        try:
            inst_name = (
                req.institutional_staff.institution.institution_name
                if (req.institutional_staff and req.institutional_staff.institution)
                else "Institución"
            )
            NotificationService.notify_role(
                role_name="super_admin",
                event=NotificationEvent.REQUEST_DELAY_JUSTIFIED,
                context={
                    "request_code": req.request_code,
                    "admin_name": admin_name,
                    "delay_stage": f"Bloqueo ANS ({justification_type})",
                    "institution_name": inst_name,
                    "justification": justification_text[:140],
                    "_display": [
                        ("Código de Solicitud", req.request_code),
                        ("Institución", inst_name),
                        ("Etapa", f"Bloqueo ANS ({justification_type})"),
                        ("Registrado por", admin_name),
                        ("Justificación", justification_text[:140]),
                    ],
                },
                exclude_user_id=admin_user.id if admin_user else None,
                redirect_url=f"/requests/audit-detail/{req.id}",
                action_text="Auditar Caso"
            )
        except Exception as notif_err:
            import logging
            logging.getLogger(__name__).warning(f"No se pudo emitir notificación REQUEST_DELAY_JUSTIFIED: {notif_err}")

        return True, "Descargo registrado correctamente. El bloqueo operativo ha sido levantado.", 200

    except Exception as e:
        db.session.rollback()
        import logging
        logging.getLogger(__name__).error(
            f"Error al registrar justificación SLA para request_id={request_id}: {e}"
        )
        return False, "Error interno al registrar el descargo. Intente nuevamente.", 500

# ---------------------------------------------------------------------------
# Agenda y Calendario Mensual de Formaciones (Sin Auditoría ni Notificaciones)
# ---------------------------------------------------------------------------

def get_monthly_calendar_events(user: User, year: int, month: int, state_id: int | None = None) -> dict:
    """
    Obtiene los eventos de solicitudes de formación agendados para el mes y año especificados.
    Aplica aislamiento territorial según el rol:
      - Admin Estadal: Restringido estrictamente a su estado de asignación.
      - Super Admin: Vista nacional con opción de filtrar por estado específico.
    Optimizado con joinedload para evitar consultas N+1.
    No incluye código de bitácora ni notificaciones.
    """
    import calendar
    from datetime import date
    from app.utils.holidays import get_venezuela_holidays_for_month

    # 1. Determinar roles del usuario
    user_roles = [assoc.role.name for assoc in user.roles_assoc] if user and user.roles_assoc else []
    is_super_admin = 'super_admin' in user_roles

    # 2. Control y aislamiento territorial
    effective_state_id = None
    if not is_super_admin:
        # Admin Estadal: Aislamiento territorial mandatorio
        admin_state_id = get_admin_state_id(user)
        if not admin_state_id:
            return {
                'success': False,
                'error': 'El usuario no posee una asignación territorial válida.',
                'year': year,
                'month': month,
                'user_role': 'state_admin',
                'events': [],
                'total_events': 0
            }
        effective_state_id = admin_state_id
    else:
        # Super Admin: Opcional si se solicita filtrar por un estado específico
        effective_state_id = int(state_id) if (state_id and str(state_id).isdigit()) else None

    # 3. Rango de fechas del mes
    _, num_days = calendar.monthrange(year, month)
    start_date = date(year, month, 1)
    end_date = date(year, month, num_days)

    # 4. Construcción de consulta optimizada
    query = db.session.query(RequestPlanning).join(
        Request, RequestPlanning.requests_id == Request.id
    ).join(
        InstitutionalStaff, Request.institutional_staff_id == InstitutionalStaff.id
    ).join(
        Institution, InstitutionalStaff.institution_id == Institution.id
    ).join(
        Parish, Institution.parish_id == Parish.id
    ).join(
        Municipality, Parish.municipality_id == Municipality.id
    ).join(
        Status, Request.status_id == Status.id
    ).options(
        joinedload(RequestPlanning.request).joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.institution).joinedload(Institution.parish).joinedload(Parish.municipality).joinedload(Municipality.state),
        joinedload(RequestPlanning.request).joinedload(Request.training),
        joinedload(RequestPlanning.request).joinedload(Request.attended_by).joinedload(User.person),
        joinedload(RequestPlanning.request).joinedload(Request.status)
    ).filter(
        RequestPlanning.planned_for.between(start_date, end_date),
        Request.historical == False,
        Status.status_code.notin_(['STAT-009', 'STAT-010'])
    )

    if effective_state_id:
        query = query.filter(Municipality.state_id == effective_state_id)

    # Ordenar cronológicamente
    plannings = query.order_by(RequestPlanning.planned_for.asc(), Request.id.asc()).all()

    # 5. Mapeo estructurado para el consumidor frontend
    events = []
    for plan in plannings:
        req = plan.request
        if not req:
            continue

        inst = req.institutional_staff.institution if (req.institutional_staff and req.institutional_staff.institution) else None
        inst_parish = inst.parish if inst else None
        inst_mun = inst_parish.municipality if inst_parish else None
        inst_state = inst_mun.state if inst_mun else None

        attended_person = req.attended_by.person if (req.attended_by and req.attended_by.person) else None
        operator_name = f"{attended_person.first_name} {attended_person.last_name}" if attended_person else "Sin Asignar"

        events.append({
            'id': plan.id,
            'request_id': req.id,
            'request_code': req.request_code,
            'date': plan.planned_for.strftime('%Y-%m-%d') if plan.planned_for else '',
            'status_code': req.status.status_code if req.status else 'STAT-005',
            'status_name': req.status.status_name if req.status else 'Planificada',
            'institution_name': inst.institution_name if inst else 'N/A',
            'topic_name': req.training.name if req.training else 'Sin Tema Asignado',
            'operator_name': operator_name,
            'operator_id': req.attended_by_id,
            'state_name': inst_state.name if inst_state else '',
            'state_id': inst_state.id if inst_state else None,
            'municipality_name': inst_mun.name if inst_mun else '',
            'detail_url': f"/requests/{req.id}/detail",
            'attended': plan.attended,
            'rescheduled_count': plan.rescheduled_count
        })

    # 6. Feriados oficiales del mes (Calendario Venezolano)
    month_holidays = get_venezuela_holidays_for_month(year, month)

    return {
        'success': True,
        'year': year,
        'month': month,
        'user_role': 'super_admin' if is_super_admin else 'state_admin',
        'effective_state_id': effective_state_id,
        'events': events,
        'total_events': len(events),
        'holidays': month_holidays
    }

# ---------------------------------------------------------------------------
# Alerta de Cumplimiento Post-Fecha Pautada (Spam de Cierre)
# ---------------------------------------------------------------------------

def check_closure_spam_alert(req, user_id: int = None) -> dict:
    """
    Determina si el modal bloqueante de cierre debe activarse para una solicitud.

    Reglas de negocio:
    - La solicitud debe tener un administrador estadal asignado (attended_by_id).
    - Si se especifica user_id, debe coincidir con el administrador asignado.
    - La solicitud no debe ser histórica (historical == False).
    - La solicitud no debe estar en estado cerrado (STAT-007 / STAT-008 / STAT-009).
    - La solicitud tiene una fecha pautada (planned_for) en RequestPlanning.
    - La fecha actual ya superó esa fecha pautada (hoy > planned_for, es decir, día siguiente en adelante).
    - No existen evidencias cargadas (RequestEvidence vacío).
    """
    from datetime import date as date_cls

    CLOSED_STATUSES = {'STAT-007', 'STAT-008', 'STAT-009'}

    if getattr(req, 'historical', False):
        return {'should_trigger': False}

    if not req.status or req.status.status_code in CLOSED_STATUSES:
        return {'should_trigger': False}

    # 1. La solicitud debe tener un administrador asignado
    if not req.attended_by_id:
        return {'should_trigger': False}

    # Si se especifica un usuario, debe ser el administrador asignado a esta solicitud
    if user_id is not None and req.attended_by_id != user_id:
        return {'should_trigger': False}

    # 2. Buscar la planificación activa con fecha pautada
    active_planning = None
    if req.plannings:
        plans_with_date = [p for p in req.plannings if p.planned_for]
        if plans_with_date:
            active_planning = max(plans_with_date, key=lambda p: p.planned_for)

    today = get_caracas_today()
    created_ref = to_caracas_time(req.created_at).date() if req.created_at else today
    lifecycle_limit = created_ref + timedelta(days=MAX_LIFECYCLE_DAYS)
    lifecycle_exceeded = today > lifecycle_limit

    if not active_planning and not lifecycle_exceeded:
        return {'should_trigger': False}

    # 3. Sin evidencias de cumplimiento registradas
    if req.evidences:
        return {'should_trigger': False}

    planned_date = active_planning.planned_for if active_planning else None
    planned_overdue = bool(planned_date and today > planned_date)

    if not planned_overdue and not lifecycle_exceeded:
        return {'should_trigger': False}

    days_overdue = (today - planned_date).days if planned_overdue else (today - lifecycle_limit).days
    rescheduled_count = (active_planning.rescheduled_count or 0) if active_planning else 0
    can_reschedule = bool(active_planning) and (rescheduled_count < MAX_RESCHEDULES) and (today < lifecycle_limit)

    return {
        'should_trigger': True,
        'days_overdue': days_overdue,
        'planned_date': planned_date.strftime('%d/%m/%Y') if planned_date else 'Sin planificar',
        'planned_date_iso': planned_date.isoformat() if planned_date else '',
        'rescheduled_count': rescheduled_count,
        'can_reschedule': can_reschedule,
        'planning_id': active_planning.id if active_planning else None,
        'lifecycle_exceeded': lifecycle_exceeded,
    }


def get_blocking_closure_request_for_user(user_id: int):
    """
    Busca si el administrador estadal tiene alguna solicitud asignada que haya
    superado su fecha planificada de formación sin evidencias y sin cierre.
    Retorna la primera solicitud más vencida con toda su data cargada y la bandera closure_alert.
    """
    closed_statuses = ['STAT-007', 'STAT-008', 'STAT-009']

    candidate_requests = Request.query.join(
        Request.status
    ).filter(
        Request.attended_by_id == user_id,
        Request.historical == False,
        Status.status_code.notin_(closed_statuses),
        ~Request.evidences.any()
    ).options(
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.person),
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.institution).joinedload(Institution.parish).joinedload(Parish.municipality),
        joinedload(Request.training).joinedload(Training.training_module),
        joinedload(Request.status),
        joinedload(Request.attended_by).joinedload(User.person),
        joinedload(Request.plannings),
        joinedload(Request.evidences)
    ).all()

    overdue_list = []
    for req in candidate_requests:
        alert = check_closure_spam_alert(req, user_id=user_id)
        if alert.get('should_trigger'):
            req.closure_alert = alert
            overdue_list.append(req)

    if not overdue_list:
        return None

    overdue_list.sort(key=lambda r: r.closure_alert.get('days_overdue', 0), reverse=True)
    blocking_req = overdue_list[0]

    # Emisión idempotente de notificación preventiva de cierre y evidencias pendientes
    try:
        inst_name = (
            blocking_req.institutional_staff.institution.institution_name
            if (blocking_req.institutional_staff and blocking_req.institutional_staff.institution)
            else "Institución"
        )
        planned_dt_str = blocking_req.closure_alert.get('planned_date', 'fecha pautada')

        NotificationService.notify_user_once(
            user_id=user_id,
            event=NotificationEvent.REQUEST_PENDING_CLOSURE,
            unique_redirect_url=f"/requests/{blocking_req.id}/detail#closure",
            context={
                "request_code": blocking_req.request_code,
                "institution_name": inst_name,
                "planned_date": planned_dt_str,
                "_display": [
                    ("Código de Solicitud", blocking_req.request_code),
                    ("Institución", inst_name),
                    ("Fecha Pautada", planned_dt_str),
                ],
            },
            action_text="Cargar Acta y Cierre",
            only_if_unread=True
        )
    except Exception as notif_err:
        import logging
        logging.getLogger(__name__).warning(f"Error en notify_user_once REQUEST_PENDING_CLOSURE: {notif_err}")

    return blocking_req



def submit_closure_evidences(request_id: int, files, user_id: int) -> tuple:
    """
    Opción de cierre por evidencias: valida Magic Bytes y resguarda los archivos
    en UPLOAD_FOLDER mediante file_handler.py (fuera de static/), y marca la
    solicitud como Completada (STAT-007).
    Solo puede ejecutarlo el administrador estadal asignado (attended_by_id).
    """
    import uuid
    from app.models.request_evidence_model import RequestEvidence
    from app.utils.file_handler import save_evidence_file, FileValidationError, _detect_mime

    MAX_FILE_SIZE = 5 * 1024 * 1024
    MAX_FILES = 3

    if not files:
        return False, "Debe adjuntar al menos un archivo de evidencia."

    if len(files) > MAX_FILES:
        return False, f"Solo se permiten hasta {MAX_FILES} archivos por cierre."

    req = Request.query.options(
        joinedload(Request.status),
        joinedload(Request.plannings)
    ).get(request_id)

    if not req:
        return False, "Solicitud no encontrada."

    if req.attended_by_id and req.attended_by_id != user_id:
        return False, "Solo el administrador asignado a esta solicitud puede cerrar este expediente."

    CLOSED_STATUSES = {'STAT-007', 'STAT-008', 'STAT-009'}
    if req.status and req.status.status_code in CLOSED_STATUSES:
        return False, "Esta solicitud ya se encuentra cerrada."

    # Pre-validación de tamaño y Magic Bytes antes de escribir en disco
    for f in files:
        if not f or not f.filename:
            return False, "No se recibió un archivo válido."
        f.seek(0, 2)
        size = f.tell()
        f.seek(0)
        if size > MAX_FILE_SIZE:
            return False, f"El archivo '{f.filename}' supera el limite de 5 MB."
        try:
            _detect_mime(f)
        except FileValidationError as fve:
            return False, str(fve)

    sub_folder = f"requests/{request_id}"
    now_utc = datetime.now(timezone.utc)
    ts_str = now_utc.strftime('%Y%m%d_%H%M%S')

    saved_evidences = []
    try:
        for f in files:
            unique_token = uuid.uuid4().hex[:12]
            custom_name = f"evidencia_{unique_token}_{ts_str}"
            evidence_data = save_evidence_file(
                file_obj=f,
                sub_folder=sub_folder,
                custom_name=custom_name
            )
            saved_evidences.append(evidence_data)

        status_completed = Status.query.filter_by(status_code='STAT-007').first()
        if not status_completed:
            raise ValueError("Codigo de estado STAT-007 no encontrado en la base de datos.")

        for ev_data in saved_evidences:
            evidence = RequestEvidence(
                request_id=request_id,
                file_name=ev_data['file_name'],
                file_path=ev_data['file_path'].replace('\\', '/'),
                format=ev_data['format'].upper(),
                file_weight=ev_data['file_weight']
            )
            db.session.add(evidence)

        old_status_code = req.status.status_code if req.status else 'Desconocido'
        req.status_id = status_completed.id
        req.finished_at = now_utc
        req.historical = True
        req._skip_auto_audit = True

        if req.plannings:
            plans_with_date = [p for p in req.plannings if p.planned_for]
            if plans_with_date:
                latest = max(plans_with_date, key=lambda p: p.planned_for)
                latest.attended = True
                latest.attended_at = now_utc
                latest._skip_auto_audit = True

        db.session.commit()

        # Auditoría transversal de culminación y cierre con evidencias
        try:
            from app.binnacle.services import BinnacleService
            from app.binnacle.types import AuditModule, AuditAction, AuditStatus
            BinnacleService.create_log_entry(
                module=AuditModule.REQUESTS.value,
                action_type=AuditAction.CIERRE_SOLICITUD_EVIDENCIAS.value,
                description=f"Culminación y cierre con {len(saved_evidences)} evidencia(s) de la solicitud {req.request_code} (STAT-007)",
                target_table='sages.requests',
                record_id=req.id,
                old_values={'status_code': old_status_code, 'historical': False},
                new_values={'status_code': 'STAT-007', 'historical': True, 'evidences_count': len(saved_evidences)},
                status=AuditStatus.COMPLETADO.value
            )
        except Exception as audit_err:
            import logging
            logging.getLogger(__name__).warning(f"No se pudo registrar bitácora en submit_closure_evidences: {audit_err}")

        # Notificación In-App: Jornada Culminada Exitosamente (A los afiliados de la institución)
        try:
            admin_user = User.query.get(user_id) if user_id else None
            admin_name = f"{admin_user.person.first_name} {admin_user.person.last_name}" if admin_user and hasattr(admin_user, 'person') and admin_user.person else "Coordinación CORPOELEC"
            training_label = (
                getattr(req.training, 'name', None) or 
                getattr(req.training, 'training_name', 'Formación institucional')
            )
            if req.institutional_staff and req.institutional_staff.institution_id:
                NotificationService.notify_institution_affiliates(
                    institution_id=req.institutional_staff.institution_id,
                    event=NotificationEvent.REQUEST_COMPLETED,
                    context={
                        "request_code": req.request_code,
                        "training_name": training_label,
                        "admin_name": admin_name,
                        "_display": [
                            ("Código de Solicitud", req.request_code),
                            ("Taller Formativo", training_label),
                            ("Cerrada por", admin_name),
                        ],
                    },
                    redirect_url=f"/requests/my-requests/{req.id}",
                    action_text="Ver Cierre de Jornada"
                )
        except Exception as notif_err:
            import logging
            logging.getLogger(__name__).warning(f"No se pudo emitir notificación REQUEST_COMPLETED en submit_closure_evidences: {notif_err}")

        return True, "Solicitud cerrada exitosamente con las evidencias de cumplimiento."

    except Exception as e:
        db.session.rollback()
        import os
        from flask import current_app
        base_upload_folder = current_app.config.get('UPLOAD_FOLDER')
        local_base = os.path.abspath(os.path.join(current_app.root_path, '..', 'uploads'))
        for ev_data in saved_evidences:
            rel_path = ev_data.get('file_path', '')
            if not rel_path:
                continue
            for root_dir in (base_upload_folder, local_base):
                if not root_dir:
                    continue
                disk_path = os.path.join(root_dir, rel_path)
                if os.path.isfile(disk_path):
                    try:
                        os.remove(disk_path)
                    except OSError:
                        pass
        import logging
        logging.getLogger(__name__).error(f"Error al cerrar solicitud {request_id} con evidencias: {e}")
        return False, "Error interno al procesar las evidencias. Intente nuevamente."


def submit_closure_reschedule(
    request_id: int,
    new_date_str: str,
    reason_id: int,
    justification_text: str,
    user_id: int
) -> tuple:
    """
    Opción de reprogramación del modal de cierre: registra una justificacion de tipo
    REPROGRAMACION_CIERRE y actualiza la fecha pautada a una nueva fecha futura.
    Solo se permite UNA reprogramación por solicitud (rescheduled_count < 1).
    No existe limite maximo de fecha, solo se prohiben fechas pasadas o iguales a hoy.
    """
    from datetime import date as date_cls
    from app.models.reason_model import Reason
    from app.models.request_justification_model import RequestJustification

    if not new_date_str:
        return False, "Debe indicar una nueva fecha para la reprogramacion."

    try:
        new_date = date_cls.fromisoformat(new_date_str)
    except ValueError:
        return False, "Formato de fecha invalido."

    if new_date <= get_caracas_today():
        return False, "La nueva fecha debe ser posterior a hoy."

    if not justification_text or len(justification_text.strip()) < 20:
        return False, "La justificacion debe tener al menos 20 caracteres."

    if not reason_id:
        return False, "Debe seleccionar un motivo de reprogramacion."

    req = Request.query.options(
        joinedload(Request.status),
        joinedload(Request.plannings)
    ).get(request_id)

    if not req:
        return False, "Solicitud no encontrada."

    if req.attended_by_id and req.attended_by_id != user_id:
        return False, "Solo el administrador asignado a esta solicitud puede reprogramar este expediente."

    CLOSED_STATUSES = {'STAT-007', 'STAT-008', 'STAT-009'}
    if req.status and req.status.status_code in CLOSED_STATUSES:
        return False, "Esta solicitud ya se encuentra cerrada y no puede reprogramarse."

    reason = Reason.query.get(reason_id)
    if not reason:
        return False, "El motivo de reprogramacion seleccionado no es valido."

    active_planning = None
    if req.plannings:
        plans_with_date = [p for p in req.plannings if p.planned_for]
        if plans_with_date:
            active_planning = max(plans_with_date, key=lambda p: p.planned_for)

    if not active_planning:
        return False, "No se encontro una planificacion activa para esta solicitud."

    is_valid_date, date_err = _validate_lifecycle_date(req, new_date, planning=active_planning, is_reschedule=True)
    if not is_valid_date:
        return False, date_err

    try:
        justification = RequestJustification(
            request_id=request_id,
            reason_id=reason_id,
            user_id=user_id,
            justification_type='REPROGRAMACION_CIERRE',
            justification=justification_text.strip()
        )
        db.session.add(justification)

        old_planned_str = active_planning.planned_for.isoformat() if active_planning.planned_for else None
        old_resched_count = active_planning.rescheduled_count or 0

        active_planning.planned_for = new_date
        active_planning.rescheduled_count = old_resched_count + 1

        active_planning._skip_auto_audit = True
        justification._skip_auto_audit = True
        req._skip_auto_audit = True

        db.session.commit()

        # Auditoría transversal de reprogramación por rezago de cierre
        try:
            from app.binnacle.services import BinnacleService
            from app.binnacle.types import AuditModule, AuditAction, AuditStatus
            BinnacleService.create_log_entry(
                module=AuditModule.REQUESTS.value,
                action_type=AuditAction.REPROGRAMAR_JORNADA_REZAGO.value,
                description=f"Reprogramación por rezago de cierre para solicitud {req.request_code} al {new_date.strftime('%d/%m/%Y')}. Motivo: {reason.name}",
                target_table='sages.request_plannings',
                record_id=active_planning.id,
                old_values={'planned_for': old_planned_str, 'rescheduled_count': old_resched_count},
                new_values={
                    'planned_for': new_date.isoformat(),
                    'rescheduled_count': active_planning.rescheduled_count,
                    'reason': reason.name,
                    'justification': justification_text.strip()
                },
                status=AuditStatus.MODIFICADO.value
            )
        except Exception as audit_err:
            import logging
            logging.getLogger(__name__).warning(f"No se pudo registrar bitácora en submit_closure_reschedule: {audit_err}")

        return True, f"Solicitud reprogramada al {new_date.strftime('%d/%m/%Y')} exitosamente."

    except Exception as e:
        db.session.rollback()
        import logging
        logging.getLogger(__name__).error(f"Error al reprogramar solicitud {request_id}: {e}")
        return False, "Error interno al guardar la reprogramacion. Intente nuevamente."


# ---------------------------------------------------------------------------
# Bloque Encuesta: Evaluación de Calidad Post-Cierre (US-51)
# ---------------------------------------------------------------------------

def submit_satisfaction_survey(request_id: int, form, user) -> tuple:
    """
    Persiste la evaluación de satisfacción post-cierre (US-51 / SR-F-019).

    Aplica bloqueo pesimista sobre la solicitud y re-verifica la unicidad
    para cubrir envíos concurrentes. El promedio se calcula exclusivamente
    en el servidor; el valor enviado por el cliente es ignorado.

    Retorna: (success: bool, message: str, http_status: int)
    """
    import html as html_lib
    import logging
    from app.models.rating_model import Rating

    logger = logging.getLogger(__name__)

    try:
        # 1. Bloqueo pesimista sobre la fila de la solicitud
        req = Request.query.with_for_update().get(request_id)
        if not req:
            return False, "Solicitud no encontrada.", 404

        # 2. Re-verificación de estado en backend (STAT-007 — Completado)
        if req.status.status_code != 'STAT-007':
            return False, "La solicitud no se encuentra en estado Completado.", 422

        # 3. Control de unicidad — anti-doble envío concurrente
        existing = Rating.query.filter_by(request_id=request_id).first()
        if existing:
            return False, "Esta solicitud ya fue evaluada previamente.", 409

        # 4. Sanitizar comentario para prevenir XSS
        raw_comment = (form.comment.data or '').strip()
        clean_comment = html_lib.escape(raw_comment) if raw_comment else None

        # 5. Calcular promedio aritmético redondeado (solo en backend, nunca del cliente)
        a = form.score_activity.data
        b = form.score_instructor.data
        c = form.score_admin_response.data
        score_avg = round((a + b + c) / 3, 2)

        # 6. Crear y persistir la entidad en sages.ratings
        rating = Rating(
            request_id=request_id,
            user_id=user.id,
            score_activity=a,
            score_instructor=b,
            score_admin_response=c,
            score=score_avg,
            comment=clean_comment
        )
        db.session.add(rating)
        rating._skip_auto_audit = True
        req._skip_auto_audit = True
        db.session.commit()

        # Auditoría transversal de registro de encuesta de satisfacción
        try:
            from app.binnacle.services import BinnacleService
            from app.binnacle.types import AuditModule, AuditAction, AuditStatus
            BinnacleService.create_log_entry(
                module=AuditModule.REQUESTS.value,
                action_type=AuditAction.REGISTRO_ENCUESTA_SATISFACCION.value,
                description=f"Encuesta de satisfacción registrada para la solicitud {req.request_code} (Calificación promedio: {score_avg}/5)",
                target_table='sages.ratings',
                record_id=rating.id,
                new_values={
                    'request_code': req.request_code,
                    'score_activity': int(a),
                    'score_instructor': int(b),
                    'score_admin_response': int(c),
                    'score_avg': float(score_avg)
                },
                status=AuditStatus.COMPLETADO.value
            )
        except Exception as audit_err:
            logger.warning(f"No se pudo registrar bitácora en submit_satisfaction_survey: {audit_err}")

        return True, "Evaluación registrada exitosamente.", 200

    except Exception as e:
        db.session.rollback()
        logger.error(
            f"Error al persistir encuesta de satisfacción (request_id={request_id}): {e}"
        )
        return False, "Error interno al procesar la evaluación. Intente nuevamente.", 500


def get_pending_survey_request(user_id: int):
    """
    Verifica si existe alguna solicitud completada (STAT-007) de la institución
    del solicitante que aún no posea registro de evaluación en sages.ratings.
    Retorna la primera solicitud pendiente encontrada, o None si no hay ninguna.
    """
    from app.models.rating_model import Rating

    user = User.query.get(user_id)
    if not user or not user.person or not user.person.institutional_staff:
        return None

    institution_id = user.person.institutional_staff[0].institution_id

    # Busca solicitudes en STAT-007 de esta institución que NO tengan rating
    pending_request = (
        Request.query.join(InstitutionalStaff)
        .join(Status, Request.status_id == Status.id)
        .outerjoin(Rating, Request.id == Rating.request_id)
        .filter(
            InstitutionalStaff.institution_id == institution_id,
            Status.status_code == 'STAT-007',
            Rating.id.is_(None)
        )
        .order_by(Request.id.asc())
        .first()
    )

    return pending_request

# ---------------------------------------------------------------------------
# Bloque Espacio de Trabajo Activo en Ejecución (Vista B.6 / US-46-actividad1)
# ---------------------------------------------------------------------------

def get_request_active_planning(req):
    """
    Retorna la planificación activa o más reciente asociada a la solicitud.
    """
    if not req or not req.plannings:
        return None
    plans_with_date = [p for p in req.plannings if p.planned_for is not None]
    if plans_with_date:
        return max(plans_with_date, key=lambda p: (p.planned_for, p.id))
    return req.plannings[-1] if req.plannings else None


def compute_workspace_evidence_metrics(evidences):
    """
    Calcula el balance y categorización de evidencias probatorias custodiadas
    """
    if not evidences:
        return {
            'total_evidences': 0,
            'pdf_count': 0,
            'photo_count': 0,
            'has_pdf_evidence': False,
            'has_photo_evidence': False,
            'can_complete': False
        }

    pdf_count = 0
    photo_count = 0

    for ev in evidences:
        fmt = (ev.format or '').strip().upper()
        name = (ev.file_name or '').strip().lower()
        if fmt == 'PDF' or name.endswith('.pdf'):
            pdf_count += 1
        elif fmt in ('JPG', 'JPEG', 'PNG') or any(name.endswith(ext) for ext in ('.jpg', '.jpeg', '.png')):
            photo_count += 1

    total = len(evidences)
    has_pdf = (pdf_count > 0)
    has_photo = (photo_count > 0)

    return {
        'total_evidences': total,
        'pdf_count': pdf_count,
        'photo_count': photo_count,
        'has_pdf_evidence': has_pdf,
        'has_photo_evidence': has_photo,
        'can_complete': (has_pdf and has_photo)
    }


def get_active_workspace_context(request_id: int, current_user=None) -> dict:
    """
    Recupera y estructura el contexto integral para el Espacio de Trabajo Activo
    """
    import logging
    from app.models.request_tracking_model import RequestTracking

    logger = logging.getLogger(__name__)

    try:
        # 1. Consulta optimizada con joinedload
        req = Request.query.options(
            joinedload(Request.status),
            joinedload(Request.training).joinedload(Training.training_module),
            joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.institution)
                .joinedload(Institution.parish).joinedload(Parish.municipality).joinedload(Municipality.state),
            joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.person),
            joinedload(Request.attended_by).joinedload(User.person),
            joinedload(Request.plannings),
            joinedload(Request.justifications),
            joinedload(Request.evidences),
            joinedload(Request.tracking_steps)
        ).get(request_id)

        if not req:
            return {
                'status': 'not_found',
                'message': 'Expediente de solicitud no encontrado en el sistema.'
            }

        # 2. Verificar si la solicitud ya está cerrada o archivada (Modo Histórico)
        status_code = req.status.status_code if req.status else ''
        if status_code in ('STAT-007', 'STAT-009') or req.historical:
            return {
                'status': 'redirect_history',
                'request_id': req.id,
                'message': 'Este expediente ya se encuentra culminado o archivado en modo de solo lectura.'
            }

        # 3. Si la solicitud está en STAT-003 (Nuevo sin atender), debe ser atendida en la consola
        if status_code == 'STAT-003':
            return {
                'status': 'redirect_inbox',
                'request_id': req.id,
                'message': 'La solicitud aún no ha sido aprobada ni asignada a un facilitador.'
            }

        active_planning = get_request_active_planning(req)
        today_vzla = get_caracas_today()

        # 4. Transición automática desatendida por llegada de la fecha pautada a STAT-006 (En Proceso)
        # Aplica si está en STAT-005 (Planificada) o STAT-004 con fecha agendada.
        # Se evalúa en la fecha oficial de Venezuela (America/Caracas, UTC-4) para evitar transiciones antes de la medianoche.
        if active_planning and active_planning.planned_for and active_planning.planned_for <= today_vzla:
            if status_code in ('STAT-004', 'STAT-005'):
                status_in_process = Status.query.filter_by(status_code='STAT-006').first()
                if status_in_process and req.status_id != status_in_process.id:
                    req.status_id = status_in_process.id
                    req.updated_at = datetime.now(timezone.utc)

                    actor_id = current_user.id if (current_user and current_user.is_authenticated) else (req.attended_by_id or 1)
                    auto_tracking = RequestTracking(
                        request_id=req.id,
                        user_id=actor_id,
                        messages="Llegada la fecha programada, la solicitud pasa formalmente a estado 'En Proceso' para ejecución presencial y carga de evidencias."
                    )
                    db.session.add(auto_tracking)
                    db.session.commit()

                    # Refrescar en memoria el estatus actual
                    req.status = status_in_process
                    status_code = 'STAT-006'

        # 5. Métricas de recaudos y evidencias digitales
        evidence_metrics = compute_workspace_evidence_metrics(req.evidences)

        # 5.1 Evaluación centralizada de Bloqueo ANS (has_delay_block)
        now_local = get_caracas_now()
        sla_eval = evaluate_request_sla(req, now_local=now_local)
        req.has_delay_block = sla_eval['has_delay_block']
        _apply_detail_traffic_light(req, sla_eval, now_local)

        # 5.2 Cálculo del Progreso Real de la Solicitud (Nuevo -> Pendiente -> Planificada -> En Proceso -> 100% con Evidencias)
        if evidence_metrics['can_complete'] or status_code == 'STAT-007':
            request_progress_pct = 100
        elif status_code == 'STAT-006':
            if evidence_metrics['has_photo_evidence'] or evidence_metrics['has_pdf_evidence']:
                request_progress_pct = 85
            else:
                request_progress_pct = 75
        elif status_code == 'STAT-005':
            request_progress_pct = 60
        elif status_code == 'STAT-004':
            request_progress_pct = 40
        elif status_code == 'STAT-003':
            request_progress_pct = 20
        else:
            request_progress_pct = 0

        evidence_metrics['request_progress_pct'] = request_progress_pct

        # 7. Estructuración de datos institucionales seguros
        inst = req.institutional_staff.institution if req.institutional_staff else None
        parish = inst.parish if inst else None
        municipality = parish.municipality if parish else None
        state = municipality.state if municipality else None
        contact_person = req.institutional_staff.person if req.institutional_staff else None

        contact_full_name = "No especificado"
        contact_phone = "No registrado"
        contact_email = "No registrado"
        if contact_person:
            contact_full_name = f"{contact_person.first_name or ''} {contact_person.last_name or ''}".strip() or "Contacto Institucional"
            contact_phone = contact_person.mobile or contact_person.phone or "No registrado"
            contact_email = contact_person.email or "No registrado"

        institution_data = {
            'name': inst.institution_name if inst else "Institución Educativa",
            'dea_code': (inst.plantel_code or inst.institution_code) if inst else "S/D",
            'state_name': state.name if state else "No asignado",
            'municipality_name': municipality.name if municipality else "No asignado",
            'parish_name': parish.name if parish else "No asignado",
            'address': inst.address if inst else "Dirección no registrada",
            'phone': inst.phone if (inst and inst.phone) else "No registrado",
            'contact_name': contact_full_name,
            'contact_phone': contact_phone,
            'contact_email': contact_email
        }

        # 8. Estructuración de datos pedagógicos UREE
        training = req.training
        module = training.training_module if training else None
        pedagogical_data = {
            'training_id': training.id if training else None,
            'training_name': training.name if training else "Tema Formativo UREE",
            'module_code': module.module_code if module else "MOD-001",
            'module_name': module.name if module else "UREE",
            'description': req.description or "Sin descripción pedagógica adicional."
        }

        # 9. Estructuración de datos del facilitador / titular
        facilitator_name = "Coordinación Regional UREE"
        facilitator_email = "uree@corpoelec.gob.ve"
        if req.attended_by:
            u = req.attended_by
            p = u.person if u else None
            if p:
                full_name = f"{p.first_name or ''} {p.last_name or ''}".strip()
                facilitator_name = full_name or getattr(u, 'user_name', 'Operador UREE')
                facilitator_email = p.email or facilitator_email
            else:
                facilitator_name = getattr(u, 'user_name', 'Administrador UREE')

        planned_date_str = active_planning.planned_for.strftime('%d/%m/%Y') if (active_planning and active_planning.planned_for) else "Por coordinar"

        facilitator_data = {
            'attended_by_id': req.attended_by_id,
            'facilitator_name': facilitator_name,
            'facilitator_email': facilitator_email,
            'planned_for_date': active_planning.planned_for if active_planning else None,
            'planned_for_str': planned_date_str,
            'rescheduled_count': active_planning.rescheduled_count or 0 if active_planning else 0,
            'original_planned_for': active_planning.original_planned_for if active_planning else None
        }

        from flask import url_for
        formatted_evidences = []
        for ev in (req.evidences or []):
            weight = ev.file_weight or 0
            w_str = f"{weight / 1024 / 1024:.2f} MB" if weight >= 1048576 else f"{weight / 1024:.1f} KB"
            created_dt = ev.created_at.astimezone(timezone(timedelta(hours=-4))) if ev.created_at else None
            try:
                v_url = url_for('requests.serve_request_evidence', evidence_id=ev.id)
            except RuntimeError:
                v_url = f"/requests/evidence/{ev.id}/view"
            formatted_evidences.append({
                'id': ev.id,
                'file_name': ev.file_name,
                'file_path': ev.file_path,
                'format': (ev.format or '').upper(),
                'file_weight': weight,
                'file_weight_str': w_str,
                'created_at': ev.created_at,
                'created_at_str': created_dt.strftime('%d/%m/%Y %I:%M %p') if created_dt else '',
                'view_url': v_url,
                'download_url': f"{v_url}?download=1"
            })

        return {
            'status': 'success',
            'request': req,
            'active_planning': active_planning,
            'institution_data': institution_data,
            'pedagogical_data': pedagogical_data,
            'facilitator_data': facilitator_data,
            'evidence_metrics': evidence_metrics,
            'evidences': formatted_evidences,
            'tracking_steps': get_request_timeline(request_id)
        }

    except Exception as e:
        db.session.rollback()
        logger.error(f"Error al generar contexto del espacio de trabajo activo (request_id={request_id}): {e}", exc_info=True)
        return {
            'status': 'error',
            'message': 'Error interno al procesar el expediente en el espacio de trabajo.'
        }


# ---------------------------------------------------------------------------
# Bloque Auditoría Forense y Trazabilidad Nacional (US-45-actividad2 / Vista A.3)
# ---------------------------------------------------------------------------

def get_forensic_audit_detail(request_id: int) -> dict:
    """
    Obtiene la radiografía técnica y forense inalterable de una solicitud (US-45).
    Aplica carga ansiosa profunda (joinedload) sobre todas las entidades satélites
    para garantizar máxima eficiencia y cero N+1 queries.
    
    Regla de Presentación Institucional:
    - Cero exposición de códigos internos de base de datos (STAT-xxx, IDs primarios o foráneos).
    - Despliega denominaciones institucionales legibles y amigables.
    """
    from flask import current_app, url_for
    from app.models.training_module_model import TrainingModule
    from app.models.person_model import Person
    from app.models.request_evidence_model import RequestEvidence
    from app.models.request_tracking_model import RequestTracking
    from app.utils.qr_generator import generate_verification_token
    import os

    req = db.session.query(Request).options(
        joinedload(Request.status),
        joinedload(Request.training).joinedload(Training.training_module),
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.person),
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.institution).joinedload(Institution.parish).joinedload(Parish.municipality).joinedload(Municipality.state),
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.institution).joinedload(Institution.institution_type),
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.institution).joinedload(Institution.institution_scope),
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.institution).joinedload(Institution.institution_dependency),
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.position),
        joinedload(Request.attended_by).joinedload(User.person),
        joinedload(Request.plannings),
        joinedload(Request.justifications).joinedload(RequestJustification.reason),
        joinedload(Request.justifications).joinedload(RequestJustification.user).joinedload(User.person),
        joinedload(Request.evidences),
        joinedload(Request.tracking_steps).joinedload(RequestTracking.user).joinedload(User.person),
        joinedload(Request.tracking_steps).joinedload(RequestTracking.user).joinedload(User.roles_assoc)
    ).filter(Request.id == request_id).first_or_404()

    vzla_tz = timezone(timedelta(hours=-4))
    now_vzla = datetime.now(vzla_tz)
    created_vzla = req.created_at.astimezone(vzla_tz) if req.created_at else now_vzla
    updated_vzla = req.updated_at.astimezone(vzla_tz) if req.updated_at else now_vzla

    # 1. Tiempos y Métricas de ANS
    status_code = req.status.status_code if req.status else ''
    status_name = req.status.status_name if req.status else 'En Proceso'

    hours_diff = (now_vzla - created_vzla).total_seconds() / 3600
    days_elapsed = int(hours_diff // 24)
    hours_remainder = int(hours_diff % 24)

    is_exceeded = False
    sla_badge_class = 'badge-sla-normal'
    sla_text = 'Dentro de Parámetros Normativos'
    sla_level = 'NORMAL'

    # Verificación de justificaciones previas (aislada por fase vía evaluate_request_sla)
    sla_eval = evaluate_request_sla(req, now_local=now_vzla)
    has_justification = sla_eval['has_phase_justification']
    latest_justification = None
    expected_just_type = 'RETRASO_ATENCION' if status_code == 'STAT-003' else 'RETRASO_EJECUCION'
    if req.justifications:
        for just in req.justifications:
            if just.justification_type == expected_just_type or just.justification_type in ('RETRASO', 'RETRASO_ATENCION', 'RETRASO_EJECUCION'):
                latest_justification = just
                if just.justification_type == expected_just_type:
                    break

    if status_code == 'STAT-003':
        # Atención inicial: Máximo 72h (3 días)
        if hours_diff > 72 or sla_eval['is_delayed']:
            is_exceeded = True
            sla_level = 'CRITICO'
            sla_badge_class = 'badge-sla-critical'
            sla_text = f'Mora de Atención ({days_elapsed}d {hours_remainder}h sin asignar)'
        elif hours_diff > 48:
            sla_level = 'ALERTA'
            sla_badge_class = 'badge-sla-warning'
            sla_text = 'Atención Próxima a Vencer (>48h)'
    elif status_code in ['STAT-004', 'STAT-005', 'STAT-006']:
        # Ejecución presencial: anclada en accepted_at / execution_deadline / evaluate_request_sla
        active_plan = get_request_active_planning(req)
        ref_vzla = to_caracas_time(active_plan.accepted_at) if (active_plan and getattr(active_plan, 'accepted_at', None)) else created_vzla
        execution_hours = (now_vzla - ref_vzla).total_seconds() / 3600
        if sla_eval['is_delayed'] or execution_hours > 240:
            is_exceeded = True
            sla_level = 'CRITICO'
            sla_badge_class = 'badge-sla-critical'
            exec_days = int(max(0, execution_hours) // 24)
            sla_text = f'Mora de Ejecución ({exec_days} días en proceso)'
        elif execution_hours > 168:
            sla_level = 'ALERTA'
            sla_badge_class = 'badge-sla-warning'
            sla_text = 'Alerta de Tiempo de Ejecución (>7 días)'
    elif status_code == 'STAT-007':
        sla_level = 'COMPLETADO'
        sla_badge_class = 'badge-sla-success'
        sla_text = 'Expediente Concluido Satisfactoriamente'
    elif status_code in ['STAT-008', 'STAT-009']:
        sla_level = 'ARCHIVADO'
        sla_badge_class = 'badge-sla-archived'
        sla_text = status_name

    has_pending_demand = _has_formal_justification_demand(req)
    can_demand_justification = (
        not req.historical
        and not has_justification
        and not has_pending_demand
        and status_code in ('STAT-003', 'STAT-004', 'STAT-005', 'STAT-006')
    )

    # 2. Sello Criptográfico SHA-256
    token = generate_verification_token(req.request_code, req.id)
    token_display = token[:8].upper()
    verification_url = f"/requests/verify/{token}"

    # 3. Línea de Tiempo Forense (Cronología Inalterable)
    sorted_steps = sorted(req.tracking_steps, key=lambda t: t.created_at or datetime.min)
    timeline_entries = []

    ROLE_LABELS = {
        'super_admin': 'Super Administrador Nacional',
        'state_admin': 'Coordinación Estadal UREE',
        'applicant': 'Representante del Plantel'
    }

    for step in sorted_steps:
        step_vzla = step.created_at.astimezone(vzla_tz) if step.created_at else now_vzla
        step_utc = step.created_at.astimezone(timezone.utc) if step.created_at else now_vzla

        # Detección de autor
        author_name = "Sistema Automatizado SAGES"
        author_role = "Plataforma Institucional"
        author_initials = "SG"
        is_system = True

        if step.user:
            u = step.user
            p = u.person if u else None
            if p:
                first = (p.first_name or '').strip()
                last = (p.last_name or '').strip()
                author_name = f"{first} {last}".strip() or u.user_name
                author_initials = f"{first[:1]}{last[:1]}".upper() if (first and last) else u.user_name[:2].upper()
            else:
                author_name = u.user_name
                author_initials = u.user_name[:2].upper()

            role_code = u.roles_assoc[0].role.name if (u.roles_assoc and u.roles_assoc[0].role) else 'system'
            author_role = ROLE_LABELS.get(role_code, 'Funcionario Corporativo')
            is_system = (role_code not in ROLE_LABELS)

        # Categorización semántica del hito para iconografía y estilo
        msg_upper = (step.messages or '').upper()
        if any(w in msg_upper for w in ['RADICADA', 'CREADA', 'REGISTRADA', 'SOLICITUD REGISTRADA']):
            node_type = 'creation'
            node_label = 'Radicación Inicial'
            node_color = 'cyan'
        elif any(w in msg_upper for w in ['ASIGNADA', 'ATENDER', 'ASIGNACIÓN']):
            node_type = 'assignment'
            node_label = 'Asignación Técnica'
            node_color = 'blue'
        elif any(w in msg_upper for w in ['PLANIFICADA', 'FECHA AGENDADA', 'CRONOGRAMA']):
            node_type = 'planning'
            node_label = 'Planificación Acordada'
            node_color = 'teal'
        elif any(w in msg_upper for w in ['REPROGRAMACIÓN', 'REPROGRAMADA', 'PRÓRROGA']):
            node_type = 'reschedule'
            node_label = 'Reprogramación'
            node_color = 'amber'
        elif any(w in msg_upper for w in ['JUSTIFICACIÓN', 'DESCARGO', 'MORA']):
            node_type = 'justification'
            node_label = 'Descargo Técnico'
            node_color = 'purple'
        elif any(w in msg_upper for w in ['EXIGENCIA', 'INTIMACIÓN', 'COERCITIVO', 'REQUERIMIENTO']):
            node_type = 'demand'
            node_label = 'Fiscalización Superior'
            node_color = 'red'
        elif any(w in msg_upper for w in ['COMPLETADA', 'CIERRE', 'EJECUTADA', 'CONCLUIDA']):
            node_type = 'completion'
            node_label = 'Cierre Operativo'
            node_color = 'green'
        elif any(w in msg_upper for w in ['CANCELADA', 'DESISTIMIENTO', 'RECHAZADA']):
            node_type = 'cancellation'
            node_label = 'Cancelación'
            node_color = 'gray'
        else:
            node_type = 'general'
            node_label = 'Nota de Bitácora'
            node_color = 'slate'

        timeline_entries.append({
            'id': step.id,
            'message': step.messages,
            'created_at_vzla': step_vzla.strftime('%d/%m/%Y %I:%M:%S %p'),
            'created_at_utc': step_utc.strftime('%Y-%m-%d %H:%M:%S UTC'),
            'author_name': author_name,
            'author_role': author_role,
            'author_initials': author_initials,
            'is_system': is_system,
            'node_type': node_type,
            'node_label': node_label,
            'node_color': node_color
        })

    # 4. Galería de Evidencias Custodiadas
    formatted_evidences = []
    for ev_idx, ev in enumerate(req.evidences or [], 1):
        ev_vzla = ev.created_at.astimezone(vzla_tz) if ev.created_at else now_vzla
        fmt = (ev.format or 'PDF').upper()
        if fmt == 'JPEG':
            fmt = 'JPG'

        weight = ev.file_weight or 0
        if weight >= 1024 * 1024:
            weight_str = f"{weight / (1024 * 1024):.2f} MB"
        else:
            weight_str = f"{max(1, round(weight / 1024))} KB"

        # Limpieza de nombre de archivo institucional (cero códigos técnicos o hashes de BD)
        import re as _re, os as _os
        raw_name = (ev.file_name or '').strip()
        base, ext_part = _os.path.splitext(raw_name)
        if not ext_part and fmt:
            ext_part = '.' + fmt.lower()

        # Caso 1: Si viene con prefijo hash o UUID seguido de guion bajo
        parts = base.split('_', 1)
        if len(parts) == 2 and _re.match(r'^[0-9a-fA-F\-]{8,}$', parts[0]):
            clean_name = parts[1] + ext_part
        else:
            clean_name = raw_name

        # Caso 2: Si el nombre base es un hash, código puramente numérico o término genérico
        clean_base, clean_ext = _os.path.splitext(clean_name)
        if (
            not clean_name
            or clean_base.isdigit()
            or _re.match(r'^[0-9a-fA-F\-]{8,}$', clean_base)
            or clean_base.lower() in ('file', 'evidence', 'soporte', 'upload', 'blob', 'image', 'imagen', 'documento', 'archivo')
        ):
            ext_label = clean_ext if clean_ext else ext_part
            clean_name = f"Soporte Documental N°{ev_idx}{ext_label}"

        display_filename = clean_name

        formatted_evidences.append({
            'id': ev.id,
            'file_name': display_filename,
            'format': fmt,
            'is_pdf': fmt == 'PDF',
            'is_image': fmt in ['JPG', 'JPEG', 'PNG'],
            'file_weight_str': weight_str,
            'created_at_str': ev_vzla.strftime('%d/%m/%Y %I:%M %p'),
            'view_url': url_for('requests.serve_request_evidence', evidence_id=ev.id),
            'download_url': url_for('requests.serve_request_evidence', evidence_id=ev.id) + '?download=1'
        })

    # 5. Compromiso Operativo y Planificación
    active_plan = None
    if req.plannings:
        plans_with_date = [p for p in req.plannings if p.planned_for]
        active_plan = max(plans_with_date, key=lambda p: p.planned_for) if plans_with_date else req.plannings[-1]

    # Facilitador asignado
    facilitator_name = "Sin Asignar (Bandeja Abierta)"
    facilitator_email = "No asignado"
    facilitator_phone = "No disponible"
    if req.attended_by:
        u = req.attended_by
        p = u.person if u else None
        if p:
            facilitator_name = f"{p.first_name or ''} {p.last_name or ''}".strip()
            facilitator_email = p.email or "Sin correo registrado"
            facilitator_phone = p.mobile or p.phone or "Sin teléfono registrado"
        else:
            facilitator_name = u.user_name

    # 6. Datos Institucionales y de Jurisdicción (Sin códigos técnicos de BD)
    inst = req.institutional_staff.institution if (req.institutional_staff and req.institutional_staff.institution) else None
    staff_person = req.institutional_staff.person if (req.institutional_staff and req.institutional_staff.person) else None
    position_obj = req.institutional_staff.position if req.institutional_staff else None

    parish_name = inst.parish.name if (inst and inst.parish) else "No especificada"
    muni_name = inst.parish.municipality.name if (inst and inst.parish and inst.parish.municipality) else "No especificado"
    state_name = inst.parish.municipality.state.name if (inst and inst.parish and inst.parish.municipality and inst.parish.municipality.state) else "Nacional"

    inst_data = {
        'name': inst.institution_name if inst else "Institución no disponible",
        'plantel_code': inst.plantel_code if inst else "N/A",  # Código DEA oficial
        'institution_code': inst.institution_code if inst else "N/A",
        'type': inst.institution_type.name if (inst and inst.institution_type) else "Plantel Educativo",
        'scope': inst.institution_scope.name if (inst and inst.institution_scope) else "Urbano / Regional",
        'dependency': inst.institution_dependency.name if (inst and inst.institution_dependency) else "Pública Oficial",
        'address': inst.address if inst else "Dirección no consignada",
        'phone': inst.phone if inst else "No consignado",
        'state': state_name,
        'municipality': muni_name,
        'parish': parish_name
    }

    applicant_data = {
        'full_name': f"{staff_person.first_name} {staff_person.last_name}".strip() if staff_person else "Solicitante Institucional",
        'id_card': f"{staff_person.identification_type}-{staff_person.identification_number}" if staff_person else "N/A",
        'email': staff_person.email if staff_person else "No consignado",
        'mobile': staff_person.mobile or staff_person.phone or "No consignado",
        'position': position_obj.name if position_obj else "Representante Institucional"
    }

    return {
        'request': req,
        'request_code': req.request_code,
        'status_name': status_name,  # Denominación institucional amigable
        'description': req.description,
        'created_at_vzla': created_vzla.strftime('%d/%m/%Y %I:%M:%S %p'),
        'created_at_utc': req.created_at.strftime('%Y-%m-%d %H:%M:%S UTC') if req.created_at else '',
        'updated_at_vzla': updated_vzla.strftime('%d/%m/%Y %I:%M:%S %p'),
        'finished_at_vzla': req.finished_at.astimezone(vzla_tz).strftime('%d/%m/%Y %I:%M:%S %p') if req.finished_at else None,
        'days_elapsed': days_elapsed,
        'hours_remainder': hours_remainder,
        'token_display': token_display,
        'verification_url': verification_url,
        'sla': {
            'level': sla_level,
            'badge_class': sla_badge_class,
            'text': sla_text,
            'is_exceeded': is_exceeded,
            'has_justification': has_justification,
            'has_pending_demand': has_pending_demand,
            'can_demand_justification': can_demand_justification,
            'latest_justification': latest_justification
        },
        'timeline': timeline_entries,
        'evidences': formatted_evidences,
        'institution': inst_data,
        'applicant': applicant_data,
        'operational': {
            'facilitator_name': facilitator_name,
            'facilitator_email': facilitator_email,
            'facilitator_phone': facilitator_phone,
            'is_assigned': req.attended_by_id is not None,
            'planned_for': active_plan.planned_for.strftime('%d/%m/%Y') if (active_plan and active_plan.planned_for) else "Por coordinar",
            'original_planned_for': active_plan.original_planned_for.strftime('%d/%m/%Y') if (active_plan and active_plan.original_planned_for) else None,
            'rescheduled_count': active_plan.rescheduled_count if active_plan else 0,
            'execution_deadline': active_plan.execution_deadline.astimezone(vzla_tz).strftime('%d/%m/%Y') if (active_plan and active_plan.execution_deadline) else None
        },
        'training': {
            'topic_name': req.training.name if req.training else "Módulo General",
            'module_name': req.training.training_module.name if (req.training and req.training.training_module) else "Programa Formativo UREE",
            'module_code': req.training.training_module.module_code if (req.training and req.training.training_module) else ""
        }
    }


def get_safe_evidence_path(evidence_id: int, user) -> tuple:
    """
    Resuelve y valida de manera segura la ruta física en disco de una evidencia resguardada.
    Aplica controles RBAC, multi-tenant estadal y blindaje estricto contra Path Traversal.
    
    Retorna: ((safe_dir, safe_file, mimetype, original_name), error_msg, status_code)
    """
    import os
    from flask import current_app
    from app.models.request_evidence_model import RequestEvidence

    evidence = db.session.query(RequestEvidence).options(
        joinedload(RequestEvidence.request).joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.institution).joinedload(Institution.parish).joinedload(Parish.municipality)
    ).filter(RequestEvidence.id == evidence_id).first()

    if not evidence:
        return None, "El registro de evidencia no fue encontrado.", 404

    # 1. Control de Acceso RBAC
    user_roles = [assoc.role.name for assoc in user.roles_assoc] if (user and user.roles_assoc) else []
    is_super = 'super_admin' in user_roles
    is_state = 'state_admin' in user_roles
    is_applicant = 'applicant' in user_roles

    if is_applicant:
        try:
            user_inst_id = user.person.institutional_staff[0].institution_id
            req_inst_id = evidence.request.institutional_staff.institution_id
            if user_inst_id != req_inst_id:
                return None, "Violación de custodia institucional: La evidencia pertenece a otro plantel.", 403
        except (AttributeError, IndexError):
            return None, "No posee afiliación institucional válida para consultar este expediente.", 403
    elif not (is_super or is_state):
        current_app.logger.warning(f"[SECURITY] Usuario {getattr(user, 'id', None)} sin rol auditor intentó acceder a evidencia {evidence_id}")
        return None, "No posee privilegios de fiscalización documental.", 403

    if is_state and not is_super:
        user_state_id = None
        if user and user.person and user.person.company_staff:
            try:
                user_state_id = user.person.company_staff[0].place.parish.municipality.state_id
            except (IndexError, AttributeError):
                user_state_id = None

        req_state_id = None
        try:
            req_state_id = evidence.request.institutional_staff.institution.parish.municipality.state_id
        except (AttributeError, IndexError):
            req_state_id = None

        if user_state_id is None or req_state_id != user_state_id:
            current_app.logger.warning(f"[SECURITY] state_admin {user.id} intentó acceder a evidencia ajena a su estado.")
            return None, "No tiene autorización para expedientes fuera de su jurisdicción estadal.", 403

    # 2. Blindaje Anti-Path Traversal
    raw_path = (evidence.file_path or '').strip().lstrip('/\\')
    file_name = evidence.file_name or os.path.basename(raw_path)

    # Detección temprana de secuencias maliciosas
    if any(seq in raw_path for seq in ['..', '%2e%2e', '\0', '\\..', '/..']):
        current_app.logger.error(f"[SECURITY] Detección de Path Traversal en evidencia {evidence_id}: {raw_path}")
        return None, "Secuencia de ruta inválida detectada.", 403

    # Directorios base autorizados (exclusivamente fuera de app/static/)
    base_upload_folder = current_app.config.get('UPLOAD_FOLDER')
    local_upload_folder = os.path.abspath(os.path.join(current_app.root_path, '..', 'uploads'))

    allowed_roots = []
    try:
        if os.path.exists(local_upload_folder):
            allowed_roots.append(os.path.realpath(os.path.abspath(local_upload_folder)))
    except (OSError, PermissionError):
        pass

    # Incluir base_upload_folder solo si es accesible y no arroja error de SO/red
    if base_upload_folder:
        try:
            if os.path.exists(base_upload_folder):
                allowed_roots.append(os.path.realpath(os.path.abspath(base_upload_folder)))
        except (OSError, PermissionError):
            current_app.logger.warning(f"Ruta remota de almacenamiento no disponible: {base_upload_folder}")

    # Resolver candidatos en disco (priorizando UPLOAD_FOLDER)
    candidate_paths = []
    search_bases = []
    if base_upload_folder:
        search_bases.append(base_upload_folder)
    search_bases.append(local_upload_folder)

    sub_raw = raw_path[len('uploads/'):] if raw_path.startswith('uploads/') else None

    for base_dir in search_bases:
        try:
            candidate_paths.append(os.path.join(base_dir, raw_path))
            if sub_raw:
                candidate_paths.append(os.path.join(base_dir, sub_raw))
            candidate_paths.append(os.path.join(base_dir, 'requests', str(evidence.request_id), file_name))
            candidate_paths.append(os.path.join(base_dir, 'evidences', str(evidence.request_id), file_name))
            candidate_paths.append(os.path.join(base_dir, file_name))
        except Exception:
            pass

    resolved_path = None
    for cand in candidate_paths:
        try:
            if not os.path.isfile(cand):
                continue
            real_cand = os.path.realpath(cand)
            is_safe = False
            for root in allowed_roots:
                try:
                    if os.path.commonpath([root, real_cand]) == root and real_cand != root:
                        is_safe = True
                        break
                except ValueError:
                    continue

            if is_safe and os.path.isfile(real_cand):
                resolved_path = real_cand
                break
        except (OSError, PermissionError):
            continue

    if not resolved_path:
        current_app.logger.warning(f"Evidencia {evidence_id} física no encontrada en rutas candidatas para: {raw_path}")
        return None, "El archivo probatorio no se encuentra disponible físicamente en el servidor.", 404

    # Determinar MIME Type seguro
    fmt = (evidence.format or os.path.splitext(resolved_path)[1].replace('.', '')).lower()
    MIME_TYPES = {
        'pdf': 'application/pdf',
        'jpg': 'image/jpeg',
        'jpeg': 'image/jpeg',
        'png': 'image/png',
        'webp': 'image/webp'
    }
    mimetype = MIME_TYPES.get(fmt, 'application/octet-stream')

    safe_dir = os.path.dirname(resolved_path)
    safe_file = os.path.basename(resolved_path)

    return (safe_dir, safe_file, mimetype, file_name), None, 200
 
 # ---------------------------------------------------------------------------
# Bloque Bitácora de Seguimiento Transversal y Trazabilidad (US-45)
# ---------------------------------------------------------------------------

def get_request_timeline(request_id: int) -> list:
    """
    Recupera y formatea la cronología completa de la solicitud (sages.request_trackings),
    ordenada de forma ascendente (created_at ASC).
    Diferencia hitos automáticos del sistema de notas humanas con su autor y cargo institucional.
    """
    from app.models.request_tracking_model import RequestTracking
    from app.models.role_user_model import RoleUser
    from app.models.role_model import Role

    trackings = RequestTracking.query.options(
        joinedload(RequestTracking.user).joinedload(User.person),
        joinedload(RequestTracking.user).joinedload(User.roles_assoc).joinedload(RoleUser.role)
    ).filter(
        RequestTracking.request_id == request_id
    ).order_by(
        RequestTracking.created_at.asc(),
        RequestTracking.id.asc()
    ).all()

    vzla_tz = timezone(timedelta(hours=-4))
    formatted_steps = []

    for step in trackings:
        clean_msg = (step.messages or '').strip()
        is_system = False
        if clean_msg.startswith("Sistema:") or clean_msg.startswith("Llegada la fecha programada"):
            is_system = True

        author_name = "Sistema SAGES"
        author_role = "Automático"

        if not is_system and step.user:
            u = step.user
            p = u.person if u else None
            if p:
                full_name = f"{p.first_name or ''} {p.last_name or ''}".strip()
                author_name = full_name or getattr(u, 'user_name', 'Usuario SAGES')
            else:
                author_name = getattr(u, 'user_name', 'Usuario SAGES')

            # Determinar cargo o rol
            user_roles = [ra.role.name for ra in u.roles_assoc if ra.role] if u.roles_assoc else []
            if 'super_admin' in user_roles:
                author_role = "Gerencia UREE (Super Admin)"
            elif 'state_admin' in user_roles:
                author_role = "Facilitador / Administrador UREE"
            elif 'applicant' in user_roles:
                author_role = "Directivo / Solicitante del Plantel"
            else:
                author_role = "Operador SAGES"

        if step.created_at:
            dt_local = step.created_at.astimezone(vzla_tz) if step.created_at.tzinfo else step.created_at
            created_str = dt_local.strftime('%d/%m/%Y %I:%M %p')
        else:
            created_str = "Fecha no registrada"

        formatted_steps.append({
            'id': step.id,
            'user_id': step.user_id,
            'author': author_name,
            'author_role': author_role,
            'message': clean_msg,
            'created_at': step.created_at.isoformat() if step.created_at else None,
            'created_at_str': created_str,
            'is_system': is_system
        })

    return formatted_steps


def add_tracking_note(request_id: int, note_text: str, user: User) -> tuple:
    """
    Sanitiza, valida y persiste una observación o nota humana en sages.request_trackings.
    Retorna (success: bool, message: str, note_data: dict).
    """
    import logging
    from markupsafe import escape
    from app.models.request_tracking_model import RequestTracking

    logger = logging.getLogger(__name__)

    try:
        text_clean = (note_text or '').strip()
        if not text_clean:
            return False, "El contenido de la observación no puede estar vacío.", {}

        if len(text_clean) > 1000:
            return False, "La observación no debe exceder los 1000 caracteres.", {}

        req = Request.query.get(request_id)
        if not req:
            return False, "Expediente de solicitud no encontrado.", {}

        if req.historical or (req.status and req.status.status_code == 'STAT-009'):
            return False, "No se pueden asentar notas en un expediente archivado o cancelado.", {}

        # Sanitización estricta contra inyecciones XSS
        sanitized_message = str(escape(text_clean))

        now_utc = datetime.now(timezone.utc)
        new_step = RequestTracking(
            request_id=request_id,
            user_id=user.id,
            messages=sanitized_message,
            created_at=now_utc
        )
        db.session.add(new_step)
        db.session.commit()

        # Notificación In-App: Nueva nota de seguimiento en bitácora (Bidireccional)
        try:
            preview = text_clean[:110] + ("..." if len(text_clean) > 110 else "")
            user_roles = [ra.role.name for ra in user.roles_assoc if ra.role] if (user and user.roles_assoc) else []
            is_applicant = 'applicant' in user_roles
            
            p = user.person if user else None
            author_name = f"{p.first_name or ''} {p.last_name or ''}".strip() if p else getattr(user, 'user_name', 'Usuario SAGES')

            if is_applicant:
                inst_name = (
                    req.institutional_staff.institution.institution_name
                    if (req.institutional_staff and req.institutional_staff.institution)
                    else "Institución Solicitante"
                )
                context_data = {
                    "author_name": author_name,
                    "author_role": inst_name,
                    "request_code": req.request_code,
                    "note_preview": preview,
                    "_display": [
                        ("Código de Solicitud", req.request_code),
                        ("Autor", author_name),
                        ("Origen / Rol", inst_name),
                        ("Extracto de Nota", preview),
                    ],
                }
                if req.attended_by_id:
                    NotificationService.notify_user(
                        user_id=req.attended_by_id,
                        event=NotificationEvent.REQUEST_TRACKING_NOTE_ADDED,
                        context=context_data,
                        redirect_url=f"/requests/{req.id}/detail",
                        action_text="Responder en Bitácora"
                    )
                else:
                    NotificationService.notify_role(
                        role_name="state_admin",
                        event=NotificationEvent.REQUEST_TRACKING_NOTE_ADDED,
                        context=context_data,
                        state_id=_get_request_state_id(req),
                        redirect_url=f"/requests/{req.id}/detail",
                        action_text="Ver Bitácora"
                    )
            else:
                # Nota agregada por facilitador o gerencia central
                if req.institutional_staff and req.institutional_staff.institution_id:
                    NotificationService.notify_institution_affiliates(
                        institution_id=req.institutional_staff.institution_id,
                        event=NotificationEvent.REQUEST_TRACKING_NOTE_ADDED,
                        context={
                            "author_name": author_name,
                            "author_role": "Coordinación CORPOELEC",
                            "request_code": req.request_code,
                            "note_preview": preview,
                            "_display": [
                                ("Código de Solicitud", req.request_code),
                                ("Autor", author_name),
                                ("Origen", "Coordinación CORPOELEC"),
                                ("Extracto de Nota", preview),
                            ],
                        },
                        redirect_url=f"/requests/my-requests/{req.id}",
                        action_text="Ver Observación"
                    )
        except Exception as notif_err:
            logger.warning(f"No se pudo emitir notificación REQUEST_TRACKING_NOTE_ADDED: {notif_err}")

        # Determinar rol y nombre
        vzla_tz = timezone(timedelta(hours=-4))
        dt_local = now_utc.astimezone(vzla_tz)
        created_str = dt_local.strftime('%d/%m/%Y %I:%M %p')

        p = user.person if user else None
        author_name = f"{p.first_name or ''} {p.last_name or ''}".strip() if p else getattr(user, 'user_name', 'Usuario SAGES')

        user_roles = [ra.role.name for ra in user.roles_assoc if ra.role] if (user and user.roles_assoc) else []
        if 'super_admin' in user_roles:
            author_role = "Gerencia UREE (Super Admin)"
        elif 'state_admin' in user_roles:
            author_role = "Facilitador / Administrador UREE"
        elif 'applicant' in user_roles:
            author_role = "Directivo / Solicitante del Plantel"
        else:
            author_role = "Operador SAGES"

        note_data = {
            'id': new_step.id,
            'user_id': user.id,
            'author': author_name,
            'author_role': author_role,
            'message': sanitized_message,
            'created_at': now_utc.isoformat(),
            'created_at_str': created_str,
            'is_system': False
        }

        return True, "Nota asentada exitosamente en la bitácora.", note_data

    except Exception as e:
        db.session.rollback()
        logger.error(f"Error al registrar nota en tracking (request_id={request_id}): {e}", exc_info=True)
        return False, "Error interno al asentar la observación.", {}


def log_system_milestone(request_id: int, message_text: str, user_id: int = None) -> bool:
    """
    Estampa un hito formal del sistema en sages.request_trackings.
    Garantiza que user_id no sea nulo respetando la integridad referencial.
    """
    import logging
    from flask_login import current_user
    from app.models.request_tracking_model import RequestTracking

    logger = logging.getLogger(__name__)

    try:
        clean_msg = (message_text or '').strip()
        if not clean_msg:
            return False

        if not clean_msg.startswith("Sistema:"):
            clean_msg = f"Sistema: {clean_msg}"

        resolved_user_id = user_id
        if not resolved_user_id:
            if current_user and getattr(current_user, 'is_authenticated', False) and getattr(current_user, 'id', None):
                resolved_user_id = current_user.id
            else:
                req = Request.query.get(request_id)
                resolved_user_id = (req.attended_by_id if (req and req.attended_by_id) else 1)

        milestone = RequestTracking(
            request_id=request_id,
            user_id=resolved_user_id,
            messages=clean_msg,
            created_at=datetime.now(timezone.utc)
        )
        db.session.add(milestone)
        db.session.commit()
        return True

    except Exception as e:
        db.session.rollback()
        logger.error(f"Error al registrar hito del sistema (request_id={request_id}): {e}", exc_info=True)
        return False


def complete_training_request(request_id: int, admin_user) -> tuple:
    """
    Formaliza el cierre y archivado definitivo de una solicitud de formación.
    """
    import logging
    from flask import url_for
    from app.models.request_tracking_model import RequestTracking
    from app.binnacle.services import BinnacleService
    from app.binnacle.types import AuditModule, AuditAction, AuditStatus

    logger = logging.getLogger(__name__)

    try:
        # 1. Recuperación con bloqueo pesimista de fila (Pessimistic Locking puro en PostgreSQL)
        req = db.session.query(Request).filter(Request.id == request_id).with_for_update().first()

        if not req:
            return False, "Expediente de solicitud no encontrado.", {}, 404

        # 2. Control de Estado FSM e Inmutabilidad (Flujo Unidireccional e Irreversible)
        CLOSED_STATUSES = {'STAT-007', 'STAT-008', 'STAT-009'}
        status_code = req.status.status_code if req.status else ''

        if req.historical or status_code in CLOSED_STATUSES:
            db.session.rollback()
            return False, "La solicitud ya se encuentra culminada o archivada de forma definitiva.", {}, 422

        if status_code != 'STAT-006':
            status_label = req.status.status_name if req.status else 'No especificado'
            db.session.rollback()
            return False, f"Solo se pueden formalizar solicitudes en estado 'En Proceso' (estado actual: {status_label}).", {}, 422

        # 3. Control de Acceso y Titularidad (RBAC + Anti-IDOR + Territorialidad)
        user_roles = [assoc.role.name for assoc in admin_user.roles_assoc] if (admin_user and admin_user.roles_assoc) else []
        is_super = 'super_admin' in user_roles
        is_state = 'state_admin' in user_roles

        if not (is_super or is_state):
            db.session.rollback()
            return False, "No posee privilegios autorizados para culminar expedientes de formación.", {}, 403

        if is_state and not is_super:
            admin_state_id = get_admin_state_id(admin_user)
            req_state_id = None
            try:
                req_state_id = req.institutional_staff.institution.parish.municipality.state_id
            except (AttributeError, IndexError):
                req_state_id = None

            if not admin_state_id or req_state_id != admin_state_id:
                db.session.rollback()
                return False, "Violación territorial: La solicitud pertenece a otra jurisdicción estadal.", {}, 403

            if req.attended_by_id and req.attended_by_id != admin_user.id:
                db.session.rollback()
                return False, "Acceso restringido: Solo el facilitador titular asignado puede formalizar la culminación de este expediente.", {}, 403

        # 4. Verificación de Recaudos Probatorios en Base de Datos (SR-F-018)
        evidence_metrics = compute_workspace_evidence_metrics(req.evidences)
        if not evidence_metrics['can_complete']:
            db.session.rollback()
            missing_items = []
            if not evidence_metrics['has_photo_evidence']:
                missing_items.append("al menos una fotografía (.jpg, .png)")
            if not evidence_metrics['has_pdf_evidence']:
                missing_items.append("el acta de asistencia firmada (.pdf)")
            missing_msg = " y ".join(missing_items)
            return False, f"Recaudos incompletos: Para culminar la solicitud debe adjuntar {missing_msg} en base de datos.", {}, 422

        # 5. Obtención del Estatus Destino STAT-007 (Completado)
        status_completed = Status.query.filter_by(status_code='STAT-007').first()
        if not status_completed:
            db.session.rollback()
            logger.error("Error crítico de configuración: Código de estado STAT-007 no existe en la tabla sages.status.")
            return False, "Error interno del sistema: Estado STAT-007 no configurado en la base de datos.", {}, 500

        now_utc = datetime.now(timezone.utc)

        # 6. Mutación Atómica de la Solicitud Principal (sages.requests)
        req.status_id = status_completed.id
        req.finished_at = now_utc
        req.historical = True
        req.updated_at = now_utc

        # 7. Actualización de la Planificación Satélite (sages.request_plannings)
        if req.plannings:
            plans_with_date = [p for p in req.plannings if p.planned_for]
            target_plan = max(plans_with_date, key=lambda p: p.planned_for) if plans_with_date else req.plannings[-1]
            target_plan.attended = True
            target_plan.attended_at = now_utc

        # 8. Asentamiento del Hito de Culminación en la Bitácora Transversal (sages.requests_trackings)
        admin_person = getattr(admin_user, 'person', None)
        admin_name = f"{admin_person.first_name} {admin_person.last_name}".strip() if (admin_person and admin_person.first_name) else getattr(admin_user, 'user_name', 'Administrador UREE')
        
        tracking_msg = (
            f"Capacitación ejecutada y validada exitosamente por el Administrador {admin_name}. "
            f"Expediente archivado de forma definitiva en el historial de la UREE."
        )
        tracking_entry = RequestTracking(
            request_id=req.id,
            user_id=admin_user.id,
            messages=tracking_msg,
            created_at=now_utc
        )
        db.session.add(tracking_entry)

        # 9. Asentamiento en la Bitácora de Auditoría y Seguridad (BinnacleService)
        BinnacleService.create_log_entry(
            module=AuditModule.REQUESTS.value,
            action_type=AuditAction.ACTUALIZAR.value,
            description=f"Culminación formal y archivado histórico de la solicitud {req.request_code} (STAT-007)",
            target_table='sages.requests',
            record_id=req.id,
            status=AuditStatus.COMPLETADO.value,
            session_instance=db.session
        )

        # 10. Resolución de datos para correo ANTES del commit
        applicant_person = req.institutional_staff.person if req.institutional_staff else None
        applicant_email = applicant_person.email if applicant_person else None
        applicant_name = f"{applicant_person.first_name} {applicant_person.last_name}".strip() if (applicant_person and applicant_person.first_name) else "Representante Institucional"
        inst_name = req.institutional_staff.institution.institution_name if (req.institutional_staff and req.institutional_staff.institution) else "Plantel Educativo"
        training_name = req.training.name if req.training else "Formación Comunitaria UREE"
        req_code = req.request_code
        req_id = req.id

        try:
            survey_url = url_for('requests.satisfaction_survey', request_id=req_id, _external=True)
        except Exception:
            survey_url = f"/requests/satisfaction-survey/{req_id}"

        # 11. Confirmación de la Transacción en Base de Datos (Atomic Commit)
        req._skip_auto_audit = True
        if req.plannings and 'target_plan' in locals() and target_plan:
            target_plan._skip_auto_audit = True
        db.session.commit()

        # Notificación In-App: Jornada Culminada Exitosamente (A los afiliados de la institución)
        try:
            if req.institutional_staff and req.institutional_staff.institution_id:
                NotificationService.notify_institution_affiliates(
                    institution_id=req.institutional_staff.institution_id,
                    event=NotificationEvent.REQUEST_COMPLETED,
                    context={
                        "request_code": req_code,
                        "training_name": training_name,
                        "admin_name": admin_name,
                        "_display": [
                            ("Código de Solicitud", req_code),
                            ("Taller Formativo", training_name),
                            ("Cerrada por", admin_name),
                        ],
                    },
                    redirect_url=f"/requests/my-requests/{req_id}",
                    action_text="Ver Cierre de Jornada"
                )
        except Exception as notif_err:
            logger.warning(f"No se pudo emitir notificación REQUEST_COMPLETED en complete_workspace_request: {notif_err}")

        # 12. Despacho Asíncrono de Correo con Enlace a la Encuesta (Posterior al commit exitoso)
        if applicant_email:
            try:
                from app.utils.email_utils import send_training_completed_survey_email
                send_training_completed_survey_email(
                    to_email=applicant_email,
                    full_name=applicant_name,
                    institution_name=inst_name,
                    request_code=req_code,
                    survey_url=survey_url,
                    training_name=training_name
                )
            except Exception as email_err:
                logger.warning(f"No se pudo despachar el correo de encuesta para la solicitud {req_code}: {email_err}")

        # 13. Payload de Éxito
        payload = {
            'request_id': req_id,
            'request_code': req_code,
            'status_code': 'STAT-007',
            'status_name': status_completed.status_name,
            'historical': True,
            'finished_at': now_utc.isoformat(),
            'redirect_url': '/requests/state-dashboard'
        }

        return True, "Felicidades la Solicitud ha sido Finalizada con Éxito.", payload, 200

    except Exception as e:
        db.session.rollback()
        logger.error(f"Fallo no controlado en complete_training_request (request_id={request_id}): {e}", exc_info=True)
        return False, "Ocurrió un error inesperado al procesar la culminación del expediente.", {}, 500

# ---------------------------------------------------------------------------
# Portal Público de Validación de Autenticidad QR (US-52)
# ---------------------------------------------------------------------------

def validate_document_qr_token(token: str) -> dict | None:
    """
    US-52: Portal Público de Verificación de Autenticidad mediante Código QR.
    Consulta relacional ultrarrápida filtrando por verification_token indexado (uq_requests_verification_token).
    Aplica carga ansiosa profunda (joinedload) en un solo viaje a la base de datos (< 20 ms).
    Retorna un diccionario estructurado y sanitizado con datos públicos institucionales,
    garantizando ofuscación estricta de datos sensibles (cero cédulas, teléfonos o correos privados).
    Si el token no existe o no coincide, retorna None.
    """
    if not token or len(token) != 64:
        return None

    from app.models.training_module_model import TrainingModule
    from app.models.person_model import Person

    req = db.session.query(Request).options(
        joinedload(Request.status),
        joinedload(Request.training).joinedload(Training.training_module),
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.institution).joinedload(Institution.parish).joinedload(Parish.municipality).joinedload(Municipality.state),
        joinedload(Request.attended_by).joinedload(User.person),
        joinedload(Request.plannings),
        joinedload(Request.justifications)
    ).filter(Request.verification_token == token).first()

    if not req:
        return None

    # Zona horaria de Venezuela (UTC-4)
    vzla_tz = timezone(timedelta(hours=-4))

    # 1. Datos de la Institución Educativa
    institution = None
    if req.institutional_staff and req.institutional_staff.institution:
        institution = req.institutional_staff.institution

    inst_name = institution.institution_name if institution else "Institución Educativa No Especificada"
    plantel_code = getattr(institution, 'plantel_code', None) or "No asignado"

    parish_name = "No especificada"
    muni_name = "No especificado"
    state_name = "Nacional"
    if institution and institution.parish:
        parish_name = institution.parish.name or "No especificada"
        if institution.parish.municipality:
            muni_name = institution.parish.municipality.name or "No especificado"
            if institution.parish.municipality.state:
                state_name = institution.parish.municipality.state.name or "Nacional"

    # 2. Datos Formativos
    training_name = req.training.name if req.training else "Formación en Uso Eficiente de la Energía"
    module_name = req.training.training_module.name if (req.training and req.training.training_module) else "Programa Rector UREE"

    # 3. Estatus Operativo Institucional
    status_code = req.status.status_code if req.status else "STAT-003"
    status_name = req.status.status_name if req.status else "Nuevo"

    status_badges = {
        'STAT-003': ('badge-nuevo', 'Nuevo'),
        'STAT-004': ('badge-pendiente', 'Pendiente'),
        'STAT-005': ('badge-planificada', 'Planificada'),
        'STAT-006': ('badge-proceso', 'En Proceso'),
        'STAT-007': ('badge-completado', 'Completado'),
        'STAT-008': ('badge-rechazado', 'Rechazado'),
        'STAT-009': ('badge-cancelado', 'Cancelado')
    }
    badge_class, _ = status_badges.get(status_code, ('badge-info', status_name))

    # 4. Fechas Oficiales Formateadas
    MONTHS_ES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", 
                 "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre"]

    def _fmt_date(dt):
        if not dt:
            return None
        dt_local = dt.astimezone(vzla_tz) if dt.tzinfo else dt
        return f"{dt_local.day} de {MONTHS_ES[dt_local.month - 1]} del {dt_local.year}"

    official_date_label = "Fecha Oficial de Radicación"
    if req.finished_at and status_code == 'STAT-007':
        official_date_str = _fmt_date(req.finished_at)
        official_date_label = "Fecha Oficial de Culminación"
    elif req.created_at:
        official_date_str = _fmt_date(req.created_at)
        official_date_label = "Fecha Oficial de Radicación"
    else:
        official_date_str = "Fecha no registrada"

    # 5. Facilitador o Coordinación Responsable UREE
    facilitator_name = None
    if req.attended_by and req.attended_by.person:
        p = req.attended_by.person
        facilitator_name = f"{p.first_name or ''} {p.last_name or ''}".strip()
    elif req.attended_by:
        facilitator_name = req.attended_by.user_name

    # Formateo estético del token para la credencial (bloques de 4 caracteres)
    token_upper = token[:16].upper()
    formatted_token = f"{token_upper[:4]}-{token_upper[4:8]}-{token_upper[8:12]}-{token_upper[12:16]}"

    return {
        'request_code': req.request_code,
        'institution_name': inst_name,
        'plantel_code': plantel_code,
        'location': f"{state_name} / {muni_name} / {parish_name}",
        'state_name': state_name,
        'municipality_name': muni_name,
        'parish_name': parish_name,
        'training_name': training_name,
        'module_name': module_name,
        'status_code': status_code,
        'status_name': status_name,
        'status_badge_class': badge_class,
        'official_date': official_date_str,
        'official_date_label': official_date_label,
        'facilitator_name': facilitator_name or "Coordinación Estadal UREE",
        'responsible_office': f"Gerencia General de UREE — Coordinación {state_name}",
        'token_display': formatted_token,
        'is_completed': (status_code == 'STAT-007')
    }
    
# ---------------------------------------------------------------------------
# Bloque Evidencias Digitales de Ejecución
# ---------------------------------------------------------------------------

def attach_request_evidence(request_id: int, file_obj, user) -> tuple:
    """
    Adjunta y custodia de manera segura un archivo de soporte (fotografía o acta PDF)
    para una solicitud que se encuentra en ejecución presencial (STAT-006).

    Aplica:
      - Validación de existencia y estado FSM (estrictamente STAT-006).
      - Control de titularidad y territorialidad (facilitador asignado o super_admin).
      - Validación de Magic Bytes y límite de 5 MB mediante file_handler.py.
      - Almacenamiento seguro en UPLOAD_FOLDER/requests/<request_id>/.
      - Persistencia en sages.request_evidences (ruta relativa normalizada con '/').
      - Asentamiento automático de hito en la bitácora transversal (requests_trackings).
      - Registro de auditoría en BinnacleService (CARGAR_EVIDENCIA).
      - Recálculo dinámico de métricas (progreso probatorio y can_complete).

    Retorna: (success: bool, message: str, payload: dict, status_code: int)
    """
    import os
    import uuid
    import logging
    from flask import current_app, url_for
    from app.models.request_evidence_model import RequestEvidence
    from app.models.request_tracking_model import RequestTracking
    from app.utils.file_handler import save_evidence_file, FileValidationError
    from app.binnacle.services import BinnacleService
    from app.binnacle.types import AuditModule, AuditAction, AuditStatus

    logger = logging.getLogger(__name__)

    try:
        # 1. Recuperar la solicitud con sus relaciones requeridas
        req = Request.query.options(
            joinedload(Request.status),
            joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.institution).joinedload(Institution.parish).joinedload(Parish.municipality)
        ).get(request_id)

        if not req:
            return False, "Expediente de solicitud no encontrado.", {}, 404

        # 2. Validación de Estado FSM (Solo STAT-006 activo)
        CLOSED_STATUSES = {'STAT-007', 'STAT-008', 'STAT-009'}
        status_code = req.status.status_code if req.status else ''
        if req.historical or status_code in CLOSED_STATUSES:
            return False, "El expediente se encuentra concluido o archivado. No se admiten nuevas evidencias probatorias.", {}, 422

        if status_code != 'STAT-006':
            status_label = req.status.status_name if req.status else status_code
            return False, f"Solo se pueden adjuntar evidencias en estado 'En Proceso' (estado actual: {status_label}).", {}, 422

        # 3. Control de Acceso y Titularidad (RBAC + Anti-IDOR)
        user_roles = [assoc.role.name for assoc in user.roles_assoc] if (user and user.roles_assoc) else []
        is_super = 'super_admin' in user_roles
        is_state = 'state_admin' in user_roles

        if not (is_super or is_state):
            return False, "No posee privilegios autorizados para adjuntar soportes probatorios.", {}, 403

        if is_state and not is_super:
            admin_state_id = get_admin_state_id(user)
            req_state_id = None
            try:
                req_state_id = req.institutional_staff.institution.parish.municipality.state_id
            except AttributeError:
                req_state_id = None

            if not admin_state_id or req_state_id != admin_state_id:
                return False, "Violación territorial: La solicitud pertenece a otra jurisdicción estadal.", {}, 403

            if req.attended_by_id and req.attended_by_id != user.id:
                return False, "Modo supervisión: Solo el facilitador titular asignado puede adjuntar evidencias a este expediente.", {}, 403

        # 4. Procesamiento seguro de archivo con file_handler
        sub_folder = f"requests/{request_id}"
        unique_token = uuid.uuid4().hex[:12]
        now_utc = datetime.now(timezone.utc)
        ts_str = now_utc.strftime('%Y%m%d_%H%M%S')
        custom_name = f"evidencia_{unique_token}_{ts_str}"

        try:
            evidence_data = save_evidence_file(
                file_obj=file_obj,
                sub_folder=sub_folder,
                custom_name=custom_name,
                max_size=5 * 1024 * 1024
            )
        except FileValidationError as fve:
            return False, str(fve), {}, 400
        except Exception as e:
            logger.error(f"Error físico al resguardar evidencia en disco (req={request_id}): {e}", exc_info=True)
            return False, "Error al escribir el archivo probatorio en el almacenamiento seguro.", {}, 500

        # 5. Persistencia en base de datos
        new_evidence = RequestEvidence(
            request_id=request_id,
            file_name=evidence_data['file_name'],
            file_path=evidence_data['file_path'].replace('\\', '/'),
            format=evidence_data['format'].upper(),
            file_weight=evidence_data['file_weight']
        )
        db.session.add(new_evidence)
        db.session.flush()

        # 6. Formateo de peso y estampa en bitácora transversal
        weight_bytes = evidence_data['file_weight']
        weight_str = f"{weight_bytes / 1024 / 1024:.2f} MB" if weight_bytes >= 1048576 else f"{weight_bytes / 1024:.1f} KB"

        user_person = user.person if user else None
        author_name = f"{user_person.first_name} {user_person.last_name}".strip() if (user_person and user_person.first_name) else (getattr(user, 'user_name', 'Facilitador UREE'))

        tracking_msg = f"Evidencia digital adjuntada por {author_name}. Archivo: {new_evidence.file_name} ({new_evidence.format}, {weight_str})."
        tracking_entry = RequestTracking(
            request_id=request_id,
            user_id=user.id,
            messages=tracking_msg,
            created_at=now_utc
        )
        db.session.add(tracking_entry)

        # 7. Auditoría en BinnacleService
        BinnacleService.create_log_entry(
            module=AuditModule.REQUESTS.value,
            action_type=AuditAction.CARGAR_EVIDENCIA.value,
            description=f"Carga de evidencia en solicitud {req.request_code}: {new_evidence.file_name} ({new_evidence.format})",
            target_table='sages.request_evidences',
            record_id=new_evidence.id,
            status=AuditStatus.COMPLETADO.value,
            session_instance=db.session
        )

        req._skip_auto_audit = True
        db.session.commit()

        # 8. Recalcular métricas probatorias reactivas
        all_evidences = RequestEvidence.query.filter_by(request_id=request_id).all()
        metrics = compute_workspace_evidence_metrics(all_evidences)
        if metrics['can_complete']:
            progress_pct = 100
        else:
            progress_pct = 85 if (metrics['has_photo_evidence'] or metrics['has_pdf_evidence']) else 75
        metrics['request_progress_pct'] = progress_pct

        try:
            view_url = url_for('requests.serve_request_evidence', evidence_id=new_evidence.id)
        except RuntimeError:
            view_url = f"/requests/evidence/{new_evidence.id}/view"
        download_url = f"{view_url}?download=1"

        created_vzla = new_evidence.created_at.astimezone(timezone(timedelta(hours=-4))) if new_evidence.created_at else now_utc.astimezone(timezone(timedelta(hours=-4)))
        created_str = created_vzla.strftime('%d/%m/%Y %I:%M %p')

        payload = {
            'id': new_evidence.id,
            'request_id': request_id,
            'file_name': new_evidence.file_name,
            'file_path': new_evidence.file_path,
            'format': new_evidence.format,
            'file_weight': new_evidence.file_weight,
            'file_weight_str': weight_str,
            'created_at_str': created_str,
            'view_url': view_url,
            'download_url': download_url,
            'metrics': metrics
        }

        return True, "Evidencia digital adjuntada y custodiada exitosamente.", payload, 201

    except Exception as e:
        db.session.rollback()
        logger.error(f"Fallo no controlado en attach_request_evidence (request_id={request_id}): {e}", exc_info=True)
        return False, "Ocurrió un error inesperado al procesar la evidencia probatoria.", {}, 500


def delete_request_evidence(evidence_id: int, user) -> tuple:
    """
    Elimina de forma controlada una evidencia probatoria previamente adjuntada,
    realizando el borrado físico del archivo y asentando la traza en bitácora.
    """
    import os
    import logging
    from flask import current_app
    from app.models.request_evidence_model import RequestEvidence
    from app.models.request_tracking_model import RequestTracking
    from app.binnacle.services import BinnacleService
    from app.binnacle.types import AuditModule, AuditAction, AuditStatus

    logger = logging.getLogger(__name__)

    try:
        # 1. Recuperar evidencia y solicitud asociada
        evidence = RequestEvidence.query.options(
            joinedload(RequestEvidence.request).joinedload(Request.status),
            joinedload(RequestEvidence.request).joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.institution).joinedload(Institution.parish).joinedload(Parish.municipality)
        ).filter_by(id=evidence_id).first()

        if not evidence:
            return False, "El registro de evidencia no fue encontrado.", {}, 404

        req = evidence.request
        if not req:
            return False, "Expediente asociado no encontrado.", {}, 404

        # 2. Control de inmutabilidad
        CLOSED_STATUSES = {'STAT-007', 'STAT-008', 'STAT-009'}
        status_code = req.status.status_code if req.status else ''
        if req.historical or status_code in CLOSED_STATUSES:
            return False, "No se pueden retirar evidencias de un expediente que ya se encuentra concluido o archivado.", {}, 422

        if status_code != 'STAT-006':
            return False, "Solo se pueden retirar evidencias en solicitudes que permanecen 'En Proceso'.", {}, 422

        # 3. Control de Acceso y Titularidad
        user_roles = [assoc.role.name for assoc in user.roles_assoc] if (user and user.roles_assoc) else []
        is_super = 'super_admin' in user_roles
        is_state = 'state_admin' in user_roles

        if not (is_super or is_state):
            return False, "No posee privilegios para retirar soportes probatorios.", {}, 403

        if is_state and not is_super:
            admin_state_id = get_admin_state_id(user)
            req_state_id = None
            try:
                req_state_id = req.institutional_staff.institution.parish.municipality.state_id
            except AttributeError:
                req_state_id = None

            if not admin_state_id or req_state_id != admin_state_id:
                return False, "Violación territorial: La solicitud pertenece a otra jurisdicción estadal.", {}, 403

            if req.attended_by_id and req.attended_by_id != user.id:
                return False, "Modo supervisión: Solo el facilitador titular asignado puede retirar evidencias de este expediente.", {}, 403

        # 4. Eliminación física en el sistema de almacenamiento
        base_upload = current_app.config.get('UPLOAD_FOLDER', 'uploads')
        raw_path = (evidence.file_path or '').replace('\\', '/').lstrip('/')
        file_name = evidence.file_name or os.path.basename(raw_path)
        request_id = req.id
        evidence_file_name = evidence.file_name

        candidate_paths = [
            os.path.join(base_upload, raw_path),
            os.path.join(base_upload, 'requests', str(request_id), file_name)
        ]

        for cand_path in candidate_paths:
            if os.path.isfile(cand_path):
                try:
                    os.remove(cand_path)
                except OSError as oe:
                    logger.warning(f"No se pudo eliminar el archivo físico {cand_path}: {oe}")
                break

        # 5. Eliminación en base de datos
        db.session.delete(evidence)

        # 6. Asentamiento en bitácora transversal
        now_utc = datetime.now(timezone.utc)
        user_person = user.person if user else None
        author_name = f"{user_person.first_name} {user_person.last_name}".strip() if (user_person and user_person.first_name) else (getattr(user, 'user_name', 'Facilitador UREE'))

        tracking_msg = f"Evidencia digital retirada por {author_name}. Archivo: {evidence_file_name}."
        tracking_entry = RequestTracking(
            request_id=request_id,
            user_id=user.id,
            messages=tracking_msg,
            created_at=now_utc
        )
        db.session.add(tracking_entry)

        # 7. Auditoría en BinnacleService
        BinnacleService.create_log_entry(
            module=AuditModule.REQUESTS.value,
            action_type=AuditAction.ACTUALIZAR.value,
            description=f"Eliminación de evidencia en solicitud {req.request_code}: {evidence_file_name}",
            target_table='sages.request_evidences',
            record_id=evidence_id,
            status=AuditStatus.COMPLETADO.value,
            session_instance=db.session
        )

        req._skip_auto_audit = True
        db.session.commit()

        # 8. Recalcular métricas probatorias actualizadas
        remaining_evidences = RequestEvidence.query.filter_by(request_id=request_id).all()
        metrics = compute_workspace_evidence_metrics(remaining_evidences)
        if metrics['can_complete']:
            progress_pct = 100
        else:
            progress_pct = 85 if (metrics['has_photo_evidence'] or metrics['has_pdf_evidence']) else 75
        metrics['request_progress_pct'] = progress_pct

        payload = {
            'deleted_evidence_id': evidence_id,
            'request_id': request_id,
            'metrics': metrics
        }

        return True, "Evidencia probatoria eliminada correctamente.", payload, 200

    except Exception as e:
        db.session.rollback()
        logger.error(f"Fallo no controlado en delete_request_evidence (evidence_id={evidence_id}): {e}", exc_info=True)
        return False, "Ocurrió un error inesperado al retirar la evidencia.", {}, 500


# ---------------------------------------------------------------------------
# Bloque Repositorio Histórico y Consulta de Expedientes Archivados (US-50)
# ---------------------------------------------------------------------------

def get_historical_requests(user: User, filters: dict = None, page: int = 1, per_page: int = 10):
    """
    Consulta paginada del repositorio centralizado de expedientes archivados (US-50).
    Aplica filtro estructural forzoso: WHERE requests.historical == TRUE y estatus de cierre
    (STAT-007: Completado, STAT-009: Cancelado).
    Aplica aislamiento multitenant según el rol del usuario (Anti-IDOR):
    - applicant: solo planteles vinculados a su usuario.
    - state_admin: solo instituciones de su estado territorial asignado (state_id).
    - super_admin: selector nacional irrestricto con pre-filtrado por sede/estado.
    Carga ansiosa profunda (joinedload) para eliminar el problema N+1.
    Retorna objeto de paginación SQLAlchemy ordenado por finished_at DESC.
    """
    from sqlalchemy import or_, and_, func
    from datetime import datetime, timedelta, timezone, date
    from app.models.request_model import Request
    from app.models.status_model import Status
    from app.models.institutional_staff_model import InstitutionalStaff
    from app.models.institution_model import Institution
    from app.models.parish_model import Parish
    from app.models.municipality_model import Municipality
    from app.models.state_model import State
    from app.models.training_model import Training
    from app.models.training_module_model import TrainingModule
    from app.models.user_model import User
    from app.models.person_model import Person

    filters = filters or {}
    user_roles = [assoc.role.name for assoc in user.roles_assoc] if (user and user.roles_assoc) else []

    # 1. Base query con JOINs requeridos
    query = Request.query.join(
        Status, Request.status_id == Status.id
    ).join(
        InstitutionalStaff, Request.institutional_staff_id == InstitutionalStaff.id
    ).join(
        Institution, InstitutionalStaff.institution_id == Institution.id
    ).join(
        Parish, Institution.parish_id == Parish.id
    ).join(
        Municipality, Parish.municipality_id == Municipality.id
    ).join(
        State, Municipality.state_id == State.id
    ).join(
        Training, Request.training_id == Training.id
    )

    # 2. Filtro estructural obligatorio: Expedientes archivados (STAT-007 y STAT-009)
    query = query.filter(
        or_(
            Request.historical.is_(True),
            Status.status_code.in_(['STAT-007', 'STAT-009'])
        ),
        Status.status_code.in_(['STAT-007', 'STAT-009'])
    )

    # 3. Aislamiento por Tenancy / Rol
    if 'applicant' in user_roles and 'super_admin' not in user_roles and 'state_admin' not in user_roles:
        if not user.person or not user.person.institutional_staff:
            return Request.query.filter(Request.id == -1).paginate(page=1, per_page=per_page, error_out=False)
        user_inst_id = user.person.institutional_staff[0].institution_id
        query = query.filter(InstitutionalStaff.institution_id == user_inst_id)

    elif 'state_admin' in user_roles and 'super_admin' not in user_roles:
        admin_state_id = get_admin_state_id(user)
        if not admin_state_id:
            return Request.query.filter(Request.id == -1).paginate(page=1, per_page=per_page, error_out=False)
        query = query.filter(Municipality.state_id == admin_state_id)

    elif 'super_admin' in user_roles:
        # Super admin puede filtrar opcionalmente por estado
        state_filter = filters.get('state_id')
        if state_filter and str(state_filter).isdigit() and int(state_filter) > 0:
            query = query.filter(Municipality.state_id == int(state_filter))

    # 4. Filtros opcionales de interfaz
    # Filtro por Estatus (si el usuario elige específicamente Completado o Cancelado)
    status_filter = filters.get('status') or filters.get('status_code')
    if status_filter:
        if str(status_filter).isdigit():
            query = query.filter(Request.status_id == int(status_filter))
        elif status_filter in ('STAT-007', 'STAT-009'):
            query = query.filter(Status.status_code == status_filter)

    # Filtro por Municipio
    mun_filter = filters.get('municipality_id')
    if mun_filter and str(mun_filter).isdigit():
        query = query.filter(Municipality.id == int(mun_filter))

    # Filtro por Módulo / Tema Formativo
    module_filter = filters.get('module_id')
    if module_filter and str(module_filter).isdigit():
        query = query.filter(Training.training_module_id == int(module_filter))

    training_filter = filters.get('training_id')
    if training_filter and str(training_filter).isdigit():
        query = query.filter(Training.id == int(training_filter))

    # Filtro de Búsqueda de Texto
    search_query = (filters.get('search') or '').strip()
    if search_query:
        pattern = f"%{search_query}%"
        query = query.filter(
            or_(
                Institution.institution_name.ilike(pattern),
                Institution.plantel_code.ilike(pattern),
                Request.request_code.ilike(pattern),
                Training.name.ilike(pattern),
                Municipality.name.ilike(pattern)
            )
        )

    # Filtros de Rango de Fecha (finished_at) ajustados a la zona horaria de Venezuela
    date_from = filters.get('date_from')
    date_to = filters.get('date_to')
    start_utc, end_utc = caracas_date_range_to_utc(date_from, date_to)
    if start_utc:
        query = query.filter(Request.finished_at >= start_utc)
    if end_utc:
        query = query.filter(Request.finished_at <= end_utc)

    # 5. Carga ansiosa profunda (joinedload) para evitar N+1
    query = query.options(
        joinedload(Request.status),
        joinedload(Request.training).joinedload(Training.training_module),
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.person),
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.institution).joinedload(Institution.parish).joinedload(Parish.municipality).joinedload(Municipality.state),
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.institution).joinedload(Institution.institution_type),
        joinedload(Request.attended_by).joinedload(User.person)
    )

    # 6. Ordenamiento y Paginación
    return query.order_by(
        Request.finished_at.desc().nullslast(),
        Request.id.desc()
    ).paginate(page=page, per_page=per_page, error_out=False)


def get_historical_request_detail(request_id: int, user: User) -> dict:
    """
    Obtiene la ficha técnica histórica integral de solo lectura de una solicitud archivada (US-50).
    Aplica carga ansiosa profunda (joinedload) sobre todas las relaciones satélites.
    Verifica los permisos territoriales e institucionales del usuario solicitante.
    """
    from flask import abort, url_for
    from app.models.request_model import Request
    from app.models.training_module_model import TrainingModule
    from app.models.person_model import Person
    from app.models.request_evidence_model import RequestEvidence
    from app.models.request_tracking_model import RequestTracking
    from app.models.request_justification_model import RequestJustification
    from app.models.rating_model import Rating
    from app.utils.qr_generator import generate_verification_token
    from datetime import datetime, timezone, timedelta

    req = db.session.query(Request).options(
        joinedload(Request.status),
        joinedload(Request.training).joinedload(Training.training_module),
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.person),
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.institution).joinedload(Institution.parish).joinedload(Parish.municipality).joinedload(Municipality.state),
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.institution).joinedload(Institution.institution_type),
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.institution).joinedload(Institution.institution_scope),
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.institution).joinedload(Institution.institution_dependency),
        joinedload(Request.institutional_staff).joinedload(InstitutionalStaff.position),
        joinedload(Request.attended_by).joinedload(User.person),
        joinedload(Request.plannings),
        joinedload(Request.justifications).joinedload(RequestJustification.reason),
        joinedload(Request.justifications).joinedload(RequestJustification.user).joinedload(User.person),
        joinedload(Request.evidences),
        joinedload(Request.tracking_steps).joinedload(RequestTracking.user).joinedload(User.person),
        joinedload(Request.ratings)
    ).filter(Request.id == request_id).first_or_404()

    # Validar que sea un expediente archivado
    status_code = req.status.status_code if req.status else ''
    if status_code not in ('STAT-007', 'STAT-009') and not req.historical:
        abort(400, description="El expediente seleccionado aún no se encuentra archivado en el histórico.")

    # Validar Aislamiento Territorial / Tenancy
    user_roles = [assoc.role.name for assoc in user.roles_assoc] if (user and user.roles_assoc) else []
    if 'applicant' in user_roles and 'super_admin' not in user_roles and 'state_admin' not in user_roles:
        user_inst_id = user.person.institutional_staff[0].institution_id if (user.person and user.person.institutional_staff) else None
        req_inst_id = req.institutional_staff.institution_id if req.institutional_staff else None
        if user_inst_id != req_inst_id:
            abort(403, description="Acceso denegado: No tiene permisos sobre este expediente institucional.")
    elif 'state_admin' in user_roles and 'super_admin' not in user_roles:
        admin_state_id = get_admin_state_id(user)
        try:
            req_state_id = req.institutional_staff.institution.parish.municipality.state_id
        except AttributeError:
            req_state_id = None
        if admin_state_id != req_state_id:
            abort(403, description="Violación de Acceso: El expediente pertenece a otra jurisdicción territorial.")

    vzla_tz = timezone(timedelta(hours=-4))
    finished_vzla = req.finished_at.astimezone(vzla_tz) if req.finished_at else (req.updated_at.astimezone(vzla_tz) if req.updated_at else None)

    # Identificación institucional
    staff = req.institutional_staff
    inst = staff.institution if staff else None
    institution_data = {
        'name': inst.institution_name if inst else 'N/A',
        'code_dea': inst.plantel_code if (inst and hasattr(inst, 'plantel_code')) else 'N/A',
        'state': inst.parish.municipality.state.name if (inst and inst.parish and inst.parish.municipality and inst.parish.municipality.state) else 'N/A',
        'municipality': inst.parish.municipality.name if (inst and inst.parish and inst.parish.municipality) else 'N/A',
        'parish': inst.parish.name if (inst and inst.parish) else 'N/A',
        'address': inst.address if inst else 'N/A',
        'type': inst.institution_type.name if (inst and inst.institution_type) else 'Educativo',
        'contact_person': f"{staff.person.first_name} {staff.person.last_name}" if (staff and staff.person) else 'N/A',
        'position': staff.position.name if (staff and staff.position) else 'Directivo'
    }

    # Datos pedagógicos
    training = req.training
    pedagogical_data = {
        'module_name': training.training_module.name if (training and training.training_module) else 'N/A',
        'training_name': training.name if training else 'N/A',
        'description': req.description or 'Sin justificación registrada.'
    }

    # Facilitador responsable
    attended_user = req.attended_by
    if attended_user and attended_user.person:
        p = attended_user.person
        facilitator_data = {
            'name': f"{p.first_name} {p.last_name}".strip(),
            'phone': p.mobile or p.phone or 'No registrado',
            'email': p.email or 'No registrado',
            'role': 'Coordinador / Facilitador UREE'
        }
    else:
        facilitator_data = {
            'name': 'Personal Técnico CORPOELEC',
            'phone': 'N/A',
            'email': 'N/A',
            'role': 'Coordinación UREE'
        }

    # Datos de Cancelación (STAT-009)
    cancellation_data = None
    if status_code == 'STAT-009' or req.historical:
        for just in req.justifications:
            if just.justification_type in ('CANCELACION_ADMIN', 'CANCELACION_SOLICITANTE'):
                cancellation_data = {
                    'type': just.justification_type,
                    'type_label': 'Cancelación Administrativa por Coordinación' if just.justification_type == 'CANCELACION_ADMIN' else 'Desistimiento Voluntario del Plantel',
                    'reason': just.reason.name if just.reason else 'Causa de fuerza mayor',
                    'justification': just.justification,
                    'created_at': finished_vzla
                }
                break

    # Evidencias custodiadas con URLs seguras
    evidences_list = []
    for ev_idx, ev in enumerate(req.evidences or [], 1):
        fmt = (ev.format or '').upper()
        if fmt == 'JPEG':
            fmt = 'JPG'
        is_img = fmt in ('JPG', 'JPEG', 'PNG', 'WEBP')
        is_pdf = fmt == 'PDF'

        weight = ev.file_weight or 0
        if weight >= 1024 * 1024:
            weight_str = f"{weight / (1024 * 1024):.2f} MB"
        else:
            weight_str = f"{max(1, round(weight / 1024))} KB"

        # Limpieza de nombre de archivo institucional (cero códigos técnicos o hashes de BD)
        import re as _re, os as _os
        raw_name = (ev.file_name or '').strip()
        base, ext_part = _os.path.splitext(raw_name)
        if not ext_part and fmt:
            ext_part = '.' + fmt.lower()

        # Caso 1: Si viene con prefijo hash o UUID seguido de guion bajo
        parts = base.split('_', 1)
        if len(parts) == 2 and _re.match(r'^[0-9a-fA-F\-]{8,}$', parts[0]):
            clean_name = parts[1] + ext_part
        else:
            clean_name = raw_name

        # Caso 2: Si el nombre base es un hash, código puramente numérico o término genérico
        clean_base, clean_ext = _os.path.splitext(clean_name)
        if (
            not clean_name
            or clean_base.isdigit()
            or _re.match(r'^[0-9a-fA-F\-]{8,}$', clean_base)
            or clean_base.lower() in ('file', 'evidence', 'soporte', 'upload', 'blob', 'image', 'imagen', 'documento', 'archivo')
        ):
            ext_label = clean_ext if clean_ext else ext_part
            clean_name = f"Soporte Documental N°{ev_idx}{ext_label}"

        display_filename = clean_name

        evidences_list.append({
            'id': ev.id,
            'file_name': display_filename,
            'format': fmt,
            'file_weight': weight,
            'file_weight_str': weight_str,
            'is_image': is_img,
            'is_pdf': is_pdf,
            'created_at': ev.created_at.astimezone(vzla_tz) if ev.created_at else None,
            'view_url': url_for('requests.serve_request_evidence', evidence_id=ev.id),
            'download_url': url_for('requests.serve_request_evidence', evidence_id=ev.id) + '?download=1'
        })

    # Datos de Cierre y Planificación
    active_plan = None
    if req.plannings:
        plans = [p for p in req.plannings if p.planned_for]
        if plans:
            active_plan = max(plans, key=lambda p: p.planned_for)

    # Evaluación y Encuesta (Rating)
    rating_data = None
    if req.ratings:
        r = req.ratings[0]
        rating_data = {
            'score': r.score,
            'score_activity': r.score_activity,
            'score_instructor': r.score_instructor,
            'score_admin_response': r.score_admin_response,
            'comment': r.comment
        }

    token = generate_verification_token(req.request_code, req.id)
    token_display = f"{token[:4].upper()}-{token[4:8].upper()}-{token[8:12].upper()}-{token[12:16].upper()}"

    # Resumen consolidado según estado final del expediente
    if status_code == 'STAT-009':
        summary_text = (
            f"Solicitud de formación en {pedagogical_data['training_name']} correspondiente a "
            f"{institution_data['name']}, cerrada formalmente por cancelación y archivada en la cadena "
            f"de custodia digital de la División UREE de CORPOELEC."
        )
    else:
        summary_text = (
            f"Jornada de formación comunitaria en {pedagogical_data['training_name']} impartida a la comunidad "
            f"educativa de {institution_data['name']}. Actividad coordinada y certificada por la División de Uso "
            f"Racional y Eficiente de la Energía (UREE) de CORPOELEC."
        )

    return {
        'request': req,
        'institution_data': institution_data,
        'pedagogical_data': pedagogical_data,
        'facilitator_data': facilitator_data,
        'cancellation_data': cancellation_data,
        'evidences': evidences_list,
        'active_plan': active_plan,
        'rating_data': rating_data,
        'finished_at_vzla': finished_vzla,
        'summary_text': summary_text,
        'token': token,
        'token_display': token_display,
        'can_download_report': (status_code == 'STAT-007'),
        'timeline_steps': get_request_timeline(request_id)
    }

