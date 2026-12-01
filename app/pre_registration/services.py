"""
pre_registration/services.py
-----------------------------
Lógica de negocio para el flujo de pre-registro público.

Maneja la generación de códigos únicos, comprobaciones de duplicados, formateo
defensivo de nombres y la persistencia transaccional en base de datos.
Concentra todas las interacciones con los modelos SQLAlchemy para 
mantener los controladores (rutas) limpios.
"""

import os
import uuid
import secrets
import threading
import logging
from flask import current_app
from sqlalchemy.exc import IntegrityError
from sqlalchemy import select
from app.extensions import db
from app.utils.email_utils import send_preregistration_email
from app.utils.file_handler import save_evidence_file, FileValidationError, MAX_EVIDENCE_SIZE
from app.binnacle.services import BinnacleService
from app.binnacle.types import AuditAction, AuditModule, AuditStatus

logger = logging.getLogger(__name__)


def _get_institution_state_id(institution):
    """Retorna el state_id asociado a la parroquia/municipio de una institución."""
    if institution and institution.parish and institution.parish.municipality:
        return institution.parish.municipality.state_id
    return None

PENDING_STATUS_CODE = 'STAT-004'
ACTIVE_STATUS_CODE  = 'STAT-001'

# Lista blanca estricta de tipos de comprobante admitidos en pre-registro
ALLOWED_DOCUMENT_TYPES = frozenset({'constancia', 'credencial', 'carnet'})

# Cargos institucionales/escolares permitidos en pre-registro público (excluye cargos corporativos CORPOELEC)
ALLOWED_SCHOOL_POSITION_CODES = frozenset({'POS-001', 'POS-002', 'POS-003', 'POS-004', 'POS-005'})

# Matriz de reglas de negocio: niveles educativos permitidos por tipo de institución
ALLOWED_EDUCATIONAL_LEVELS = {
    'INST-001': {'EDUL-005', 'EDUL-006'},
    'INST-002': {'EDUL-005'},
    'INST-003': {'EDUL-003', 'EDUL-004'},
    'INST-004': {'EDUL-001', 'EDUL-002'},
    'INST-006': {'EDUL-001', 'EDUL-002', 'EDUL-003', 'EDUL-004'},
    'INST-005': set()
}


def _generate_short_code(prefix: str, model_class, code_field: str) -> str:
    """
    Genera un código único en formato PREFIJO-XXXXXX utilizando un sufijo hexadecimal aleatorio.

    Intenta generar un código único hasta 10 veces para evitar colisiones. Si falla, 
    utiliza un código de respaldo (fallback) con un token seguro más largo.

    Args:
        prefix (str): Prefijo del código (ej. 'INST' o 'PERS').
        model_class: Modelo de SQLAlchemy donde se buscará el código.
        code_field (str): Nombre de la columna que almacena el código en la tabla.

    Returns:
        str: Código único generado.
    """
    for _ in range(10):
        candidates = [f'{prefix}-{uuid.uuid4().hex[:6].upper()}' for _ in range(5)]
        used = {r[0] for r in db.session.execute(
            select(getattr(model_class, code_field))
            .where(getattr(model_class, code_field).in_(candidates))
        ).all()}
        
        for code in candidates:
            if code not in used:
                return code
    
    fallback_code = f'{prefix}-{secrets.token_hex(4).upper()}'
    logger.warning(
        "Code generator exhausted 10 attempts for prefix '%s'. "
        "Using fallback: %s. Consider reviewing collision rate.",
        prefix, fallback_code
    )
    return fallback_code


def generate_institution_code() -> str:
    """
    Genera un código corto único para una nueva institución.

    Returns:
        str: Código generado con prefijo 'INST'.
    """
    from app.models.institution_model import Institution
    return _generate_short_code('INST', Institution, 'institution_code')


def generate_person_code() -> str:
    """
    Genera un código corto único para una nueva persona/representante.

    Returns:
        str: Código generado con prefijo 'PERS'.
    """
    from app.models.person_model import Person
    return _generate_short_code('PERS', Person, 'person_code')


def is_institution_active(institution) -> bool:
    """
    Verifica si una institución existe y se encuentra en estatus Activo (STAT-001).
    """
    if not institution:
        return False
    return getattr(institution.status, 'status_code', None) == ACTIVE_STATUS_CODE


def validate_educational_levels(inst_type_code: str, raw_levels) -> tuple[bool, list[str], str | None]:
    """
    Valida y normaliza los niveles educativos enviados para un tipo de institución.

    Reglas:
      - Debe ser una lista de códigos string (None se interpreta como lista vacía).
      - Cada código debe pertenecer a ALLOWED_EDUCATIONAL_LEVELS[inst_type_code].
      - Para INST-005 (sin niveles formales), solo se admite lista vacía.
      - Para INST-002 (nivel auto-asignado), si viene vacía se asigna ['EDUL-005'].
      - Para el resto de tipos, debe contener al menos un nivel educativo válido.
    """
    code = (inst_type_code or '').strip().upper()
    if code not in ALLOWED_EDUCATIONAL_LEVELS:
        return False, [], 'El tipo de institución seleccionado no es válido.'

    allowed_codes = ALLOWED_EDUCATIONAL_LEVELS[code]

    if raw_levels is None:
        raw_levels = []

    if not isinstance(raw_levels, list):
        return False, [], 'El formato de los niveles educativos no es válido.'

    normalized: list[str] = []
    seen: set[str] = set()
    for item in raw_levels:
        if not isinstance(item, str) or not item.strip():
            return False, [], 'Uno o más niveles educativos seleccionados no son válidos.'
        clean_level = item.strip().upper()
        if clean_level not in allowed_codes:
            return False, [], 'Uno o más niveles educativos no corresponden al tipo de institución seleccionado.'
        if clean_level not in seen:
            seen.add(clean_level)
            normalized.append(clean_level)

    if code == 'INST-005':
        return True, [], None

    if code == 'INST-002' and not normalized:
        return True, sorted(allowed_codes), None

    if not normalized:
        return False, [], 'Debe seleccionar al menos un nivel educativo válido para el tipo de institución seleccionado.'

    return True, normalized, None


def validate_delegated_payload_match(token_payload: dict, person_data: dict) -> tuple[bool, str | None]:
    """
    Verifica que correo, cédula y cargo del solicitante coincidan estrictamente
    con los datos firmados en el token de invitación delegada.
    """
    if not isinstance(token_payload, dict):
        return False, 'El token de invitación es inválido o ha expirado.'

    token_email = (token_payload.get('email') or '').strip().lower()
    person_email = (person_data.get('email') or '').strip().lower()
    if not token_email or person_email != token_email:
        return False, 'El correo no coincide con la invitación.'

    token_cedula = str(token_payload.get('identification_number') or '').strip()
    person_cedula = str(person_data.get('identification_number') or '').strip()
    if not token_cedula or person_cedula != token_cedula:
        return False, 'La cédula no coincide con la invitación.'

    raw_token_pos = token_payload.get('position_id')
    raw_person_pos = person_data.get('position_id')
    if isinstance(raw_token_pos, bool) or isinstance(raw_person_pos, bool):
        return False, 'El cargo seleccionado no coincide con la invitación.'

    try:
        token_position_id = int(raw_token_pos)
        person_position_id = int(raw_person_pos)
    except (TypeError, ValueError):
        return False, 'El cargo seleccionado no coincide con la invitación.'

    if person_position_id != token_position_id:
        return False, 'El cargo seleccionado no coincide con la invitación.'

    return True, None


def can_person_reapply(person) -> bool:
    """
    Determina si una persona existente puede volver a postularse por pre-registro.
    Aplica si la persona no tiene usuario activo/pendiente ni vinculación con Corpoelec,
    y todas sus vinculaciones institucionales están en estado Rechazado (STAT-008) o Eliminado (STAT-010).
    """
    if not person:
        return False
    # Si pertenece al personal interno de Corpoelec, no aplica para pre-registro público
    if getattr(person, 'company_staff', None):
        return False
    # Si tiene usuario y no está en Rechazado (STAT-008, id=8)
    user = getattr(person, 'user', None)
    if user:
        status_code = getattr(user.status, 'status_code', None)
        if status_code != 'STAT-008' and getattr(user, 'status_id', None) != 8:
            return False
    # Si tiene solicitudes institucionales previas
    staffs = getattr(person, 'institutional_staff', [])
    if staffs:
        for staff in staffs:
            status_code = getattr(staff.status, 'status_code', None)
            if status_code not in ('STAT-008', 'STAT-010') and getattr(staff, 'status_id', None) not in (8, 10):
                return False
    return True


def is_plantel_code_available(plantel_code: str) -> bool:
    """
    Verifica si el código de plantel está disponible para registro.
    Si la institución existe pero fue rechazada (STAT-008) y no tiene miembros activos,
    se considera disponible para re-postulación.

    Args:
        plantel_code (str): Código de plantel a consultar.

    Returns:
        bool: True si el código NO existe o está rechazado sin miembros activos, False en caso contrario.
    """
    from app.models.institution_model import Institution
    from app.models.institutional_staff_model import InstitutionalStaff
    inst = Institution.query.filter_by(plantel_code=plantel_code).first()
    if not inst:
        return True
    status_code = getattr(inst.status, 'status_code', None)
    if status_code == 'STAT-008' or getattr(inst, 'status_id', None) == 8:
        active_staff = InstitutionalStaff.query.filter(
            InstitutionalStaff.institution_id == inst.id,
            InstitutionalStaff.status_id.in_([1, 4, 6])
        ).first()
        if not active_staff:
            return True
    return False


def is_identification_available(identification_number: str) -> bool:
    """
    Verifica si el número de cédula/identificación está disponible para registro.
    Permite el registro si la cédula no existe o si corresponde a un postulante
    cuyas solicitudes previas fueron rechazadas.

    Args:
        identification_number (str): Número de identificación a consultar.

    Returns:
        bool: True si no existe en BD o si es elegible para re-postulación, False en caso contrario.
    """
    from app.models.person_model import Person
    person = Person.query.filter_by(identification_number=identification_number).first()
    if not person:
        return True
    return can_person_reapply(person)


def is_email_available(email: str, identification_number: str = None) -> bool:
    """
    Verifica si la dirección de correo electrónico está disponible.
    Permite el registro si el correo no existe, o si pertenece al mismo postulante
    cuyas solicitudes previas fueron rechazadas.

    Args:
        email (str): Correo electrónico a consultar.
        identification_number (str, opcional): Cédula del solicitante para validar pertenencia.

    Returns:
        bool: True si no existe en BD o si pertenece al postulante elegible para re-postularse.
    """
    from app.models.person_model import Person
    person = Person.query.filter_by(email=email.lower()).first()
    if not person:
        return True
    if identification_number:
        if person.identification_number == identification_number and can_person_reapply(person):
            return True
        return False
    return can_person_reapply(person)


def get_institution_by_plantel_code(plantel_code: str):
    """
    Obtiene los datos completos de una institución y sus relaciones mediante un JOIN optimizado.

    Args:
        plantel_code (str): Código de plantel a consultar.

    Returns:
        Institution o None: Instancia de la institución con relaciones cargadas si se encuentra.
    """
    from app.models.institution_model import Institution
    from app.models.parish_model import Parish
    from app.models.municipality_model import Municipality
    from sqlalchemy.orm import joinedload
    stmt = (select(Institution)
            .options(
                joinedload(Institution.status),
                joinedload(Institution.institution_type),
                joinedload(Institution.institution_scope),
                joinedload(Institution.institution_dependency),
                joinedload(Institution.parish).joinedload(Parish.municipality)
                                             .joinedload(Municipality.state),
            )
            .filter_by(plantel_code=plantel_code))
    return db.session.execute(stmt).scalar()


def get_institution_types() -> list[dict]:
    """
    Obtiene la lista de tipos de institución ordenados por nombre.

    Returns:
        list[dict]: Lista de diccionarios con 'id' (código de negocio) y 'name'.
    """
    from app.models.institution_type_model import InstitutionType
    rows = InstitutionType.query.order_by(InstitutionType.name).all()
    return [{'id': r.institution_type_code, 'name': r.name} for r in rows]


def get_institution_scopes() -> list[dict]:
    """
    Obtiene la lista de sectores institucionales ordenados por nombre.

    Returns:
        list[dict]: Lista de diccionarios con 'id' y 'name'.
    """
    from app.models.institution_scope_model import InstitutionScope
    rows = InstitutionScope.query.order_by(InstitutionScope.name).all()
    return [{'id': r.id, 'name': r.name} for r in rows]


def get_institution_dependencies() -> list[dict]:
    """
    Obtiene la lista de dependencias institucionales ordenadas por nombre.

    Returns:
        list[dict]: Lista de diccionarios con 'id' y 'name'.
    """
    from app.models.institution_dependency_model import InstitutionDependency
    rows = InstitutionDependency.query.order_by(InstitutionDependency.name).all()
    return [{'id': r.id, 'name': r.name} for r in rows]


def get_states() -> list[dict]:
    """
    Obtiene la lista de estados del país ordenados por nombre.

    Returns:
        list[dict]: Lista de diccionarios con 'id' (código de estado) y 'name'.
    """
    from app.models.state_model import State
    rows = State.query.order_by(State.name).all()
    return [{'id': r.state_code, 'name': r.name} for r in rows]


def get_educational_levels() -> list[dict]:
    """
    Obtiene la lista de niveles educativos ordenados por nombre.

    Returns:
        list[dict]: Lista de diccionarios con 'id' (código de negocio) y 'name'.
    """
    from app.models.educational_level_model import EducationalLevel
    rows = EducationalLevel.query.order_by(EducationalLevel.name).all()
    return [{'id': r.level_code, 'name': r.name} for r in rows]


def get_municipalities_by_state(state_code: str) -> list[dict]:
    """
    Obtiene los municipios de un estado específico.

    Args:
        state_code (str): Código string del estado.

    Returns:
        list[dict]: Lista de diccionarios con 'id' (código municipal) y 'name'.
    """
    from app.models.municipality_model import Municipality
    from app.models.state_model import State
    rows = (Municipality.query
            .join(State, Municipality.state_id == State.id)
            .filter(State.state_code == state_code)
            .order_by(Municipality.name)
            .all())
    return [{'id': r.municipality_code, 'name': r.name} for r in rows]


def get_parishes_by_municipality(municipality_code: str) -> list[dict]:
    """
    Obtiene las parroquias de un municipio específico.

    Args:
        municipality_code (str): Código string del municipio.

    Returns:
        list[dict]: Lista de diccionarios con 'id' (PK numérico) y 'name'.
    """
    from app.models.parish_model import Parish
    from app.models.municipality_model import Municipality
    rows = (Parish.query
            .join(Municipality, Parish.municipality_id == Municipality.id)
            .filter(Municipality.municipality_code == municipality_code)
            .order_by(Parish.name)
            .all())
    return [{'id': r.id, 'name': r.name} for r in rows]


def is_school_position_id(position_id: int) -> bool:
    """
    Verifica si el ID de cargo corresponde a un cargo institucional/escolar permitido (POS-001 a POS-005).
    """
    if not position_id or isinstance(position_id, bool):
        return False
    from app.models.position_model import Position
    pos = db.session.get(Position, position_id)
    return bool(pos and pos.position_code in ALLOWED_SCHOOL_POSITION_CODES)


def get_positions() -> list[dict]:
    """
    Obtiene la lista de cargos institucionales/escolares (POS-001 a POS-005)
    ordenados por nombre, excluyendo cargos corporativos internos de CORPOELEC.

    Returns:
        list[dict]: Lista de diccionarios con 'id' y 'name'.
    """
    from app.models.position_model import Position
    rows = (
        Position.query
        .filter(Position.position_code.in_(ALLOWED_SCHOOL_POSITION_CODES))
        .order_by(Position.name)
        .all()
    )
    return [{'id': r.id, 'name': r.name} for r in rows]


_NO_PREFIX_TYPES = {'INST-001', 'INST-002', 'INST-005'}
_NO_ACRONYM_TYPES = {'INST-003', 'INST-004', 'INST-005', 'INST-006'}


def format_institution_name(
    inst_type_code: str,
    raw_name: str,
    prefix: str | None = None,
    acronym: str | None = None,
) -> str:
    """
    Formatea y ensambla el nombre oficial de la institución aplicando reglas de negocio estrictas.

    Previene manipulaciones del cliente ignorando prefijos o acrónimos si el tipo 
    de institución no los requiere de acuerdo al diseño establecido.

    Args:
        inst_type_code (str): Código del tipo de institución.
        raw_name (str): Nombre base de la institución ingresado por el usuario.
        prefix (str | None): Prefijo seleccionado (opcional).
        acronym (str | None): Siglas ingresadas por el usuario (opcional).

    Returns:
        str: Nombre completo formateado de la institución.
    """
    base_name = (raw_name or '').strip()
    code = (inst_type_code or '').strip().upper()

    # Procesar prefijos defensivamente
    if code in _NO_PREFIX_TYPES:
        clean_prefix = ''
    else:
        clean_prefix = f"{prefix.strip()} " if prefix and prefix.strip() else ''

    full_name = f"{clean_prefix}{base_name}".strip()

    # Agregar acrónimo si aplica
    if code not in _NO_ACRONYM_TYPES and acronym and acronym.strip():
        full_name = f"{full_name} ({acronym.strip().upper()})"

    return full_name


def _create_person_and_staff(person_data: dict, institution_id: int, pending_status_id: int):
    """
    Genera o actualiza los registros del representante (Person) y su vinculación (InstitutionalStaff).
    Si el postulante fue rechazado previamente, reutiliza y actualiza sus registros para permitir
    la re-postulación sin colisionar con las restricciones UNIQUE.

    Args:
        person_data (dict): Datos personales del representante.
        institution_id (int): ID de la institución a la que se vincula.
        pending_status_id (int): ID del estado "Pendiente".

    Returns:
        InstitutionalStaff: El registro de vinculación (en estado de sesión, sin commit).
    """
    from app.models.person_model import Person
    from app.models.institutional_staff_model import InstitutionalStaff
    from datetime import datetime, timezone

    person = Person.query.filter_by(identification_number=person_data['identification_number']).first()
    if person and can_person_reapply(person):
        person._skip_auto_audit      = True
        person.identification_type   = person_data['identification_type']
        person.first_name            = person_data['first_name']
        person.second_name           = person_data.get('second_name') or None
        person.last_name             = person_data['last_name']
        person.middle_name           = person_data.get('middle_name') or None
        person.email                 = person_data['email']
        person.mobile                = person_data['mobile']
        person.phone                 = person_data.get('phone') or None
    else:
        person = Person(
            person_code           = generate_person_code(),
            identification_type   = person_data['identification_type'],
            identification_number = person_data['identification_number'],
            first_name            = person_data['first_name'],
            second_name           = person_data.get('second_name') or None,
            last_name             = person_data['last_name'],
            middle_name           = person_data.get('middle_name') or None,
            email                 = person_data['email'],
            mobile                = person_data['mobile'],
            phone                 = person_data.get('phone') or None,
        )
        person._skip_auto_audit = True
        db.session.add(person)
    db.session.flush()  # Obtiene el PK person.id generado

    staff = InstitutionalStaff.query.filter_by(person_id=person.id).order_by(InstitutionalStaff.id.desc()).first()
    if staff and (getattr(staff.status, 'status_code', None) in ('STAT-008', 'STAT-010') or getattr(staff, 'status_id', None) in (8, 10)):
        staff._skip_auto_audit = True
        staff.institution_id   = institution_id
        staff.position_id      = person_data['position_id']
        staff.status_id        = pending_status_id
        staff.updated_at       = datetime.now(timezone.utc)
    else:
        staff = InstitutionalStaff(
            person_id      = person.id,
            institution_id = institution_id,
            position_id    = person_data['position_id'],
            status_id      = pending_status_id,
        )
        staff._skip_auto_audit = True
        db.session.add(staff)

    user = getattr(person, 'user', None)
    if user and (getattr(user.status, 'status_code', None) == 'STAT-008' or getattr(user, 'status_id', None) == 8):
        user._skip_auto_audit = True
        user.status_id = pending_status_id

    db.session.flush()  # Obtiene el PK staff.id generado

    return staff


def _send_registration_email_async(app, email: str, full_name: str, inst_name: str) -> None:
    """
    Envía el correo de confirmación de registro de forma asíncrona usando hilos.

    Args:
        app: Objeto de la aplicación Flask actual (necesario para el contexto del hilo).
        email (str): Correo destinatario.
        full_name (str): Nombre completo del usuario.
        inst_name (str): Nombre de la institución registrada.
    """
    def _target():
        with app.app_context():
            try:
                send_preregistration_email(email, full_name, inst_name)
            except Exception as e:
                logger.error("Error enviando correo de pre-registro a %s: %s", email, e, exc_info=True)
    try:
        threading.Thread(target=_target, daemon=True).start()
    except Exception as e:
        logger.error("Error al iniciar hilo para correo: %s", e)


def _save_staff_evidence(staff_id: int, evidence_file, document_type: str, identification_number: str):
    """
    Guarda el documento comprobante de vinculación en disco y crea el registro en BD.

    Args:
        staff_id (int): ID de la vinculación del representante a la institución.
        evidence_file: Objeto de archivo binario (FileStorage de Werkzeug).
        document_type (str): Tipo de documento (ej. 'Nombramiento').
        identification_number (str): Cédula del representante (usada en la nomenclatura).

    Returns:
        str: Ruta relativa del archivo guardado en el servidor.
    """
    from app.models.staff_evidence_model import StaffEvidence
    from datetime import datetime, timezone

    clean_doc_type = (document_type or '').strip().lower()
    if clean_doc_type not in ALLOWED_DOCUMENT_TYPES:
        raise FileValidationError('El tipo de documento seleccionado no es válido.')

    clean_id = ''.join(ch for ch in str(identification_number or '') if ch.isalnum()) or '00000000'
    timestamp   = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')
    custom_name = f'{clean_doc_type}_{clean_id}_{timestamp}'

    # Se guarda físicamente en disco usando el helper
    evidence_data = save_evidence_file(
        file_obj    = evidence_file,
        sub_folder  = f'staff_evidences/{staff_id}',
        custom_name = custom_name,
        max_size    = MAX_EVIDENCE_SIZE,
    )

    evidence = StaffEvidence(
        institutional_staff_id = staff_id,
        file_name              = evidence_data['file_name'],
        file_path              = evidence_data['file_path'],
        format                 = evidence_data['format'],
        file_weight            = evidence_data['file_weight'],
    )
    db.session.add(evidence)
    return evidence_data['file_path']


def _remove_evidence_file(evidence_path: str | None) -> None:
    """
    Elimina de forma segura un archivo de evidencia huérfano tras un rollback,
    resolviendo la ruta relativa respecto a UPLOAD_FOLDER (y el fallback local uploads)
    con validación estricta de contención mediante realpath/commonpath.
    """
    if not evidence_path:
        return

    rel_parts = [p for p in str(evidence_path).replace('\\', '/').lstrip('/').split('/') if p]
    if not rel_parts or any(p in ('.', '..') or ':' in p for p in rel_parts):
        return

    candidate_bases: list[str] = []
    configured_base = current_app.config.get('UPLOAD_FOLDER')
    if configured_base:
        candidate_bases.append(configured_base)
    local_base = os.path.abspath(os.path.join(current_app.root_path, '..', 'uploads'))
    if local_base not in candidate_bases:
        candidate_bases.append(local_base)

    for base_dir in candidate_bases:
        real_base = os.path.realpath(base_dir)
        candidate_path = os.path.join(base_dir, *rel_parts)
        real_candidate = os.path.realpath(candidate_path)
        try:
            if os.path.commonpath([real_base, real_candidate]) != real_base or real_candidate == real_base:
                continue
        except ValueError:
            continue
        if os.path.isfile(real_candidate):
            try:
                os.remove(real_candidate)
                return
            except OSError as exc:
                logger.warning("No se pudo eliminar archivo de evidencia huérfano %s: %s", real_candidate, exc)
                return


def create_pre_registration(
    inst_data: dict,
    person_data: dict,
    evidence_file,
    document_type: str
) -> tuple[bool, str, int]:
    """
    Registra de forma transaccional una nueva Institución y su Representante inicial.

    Implementa un Rollback completo en caso de colisión (IntegrityError) o falla
    inesperada, asegurando consistencia referencial y borrado físico del 
    comprobante en caso de error.

    Args:
        inst_data (dict): Datos completos de la nueva institución.
        person_data (dict): Datos personales del representante.
        evidence_file: Objeto binario del comprobante adjunto.
        document_type (str): Tipo de comprobante.

    Returns:
        tuple: (éxito: bool, mensaje: str, código_http: int)
    """
    from app.models.institution_model    import Institution
    from app.models.status_model         import Status
    from app.models.institution_type_model import InstitutionType
    from app.models.educational_level_model import EducationalLevel
    from app.models.institution_level_model import InstitutionLevel

    evidence_path = None
    try:
        pending_status = Status.query.filter_by(status_code=PENDING_STATUS_CODE).first()
        if not pending_status:
            return False, 'No fue posible procesar la solicitud en este momento. Por favor, intente más tarde.', 500

        # Verificación doble de seguridad para evitar colisiones
        if not is_plantel_code_available(inst_data['plantel_code']):
            return False, 'El código de plantel ya se encuentra registrado en el sistema.', 409

        if not is_identification_available(person_data['identification_number']):
            return False, 'Este número de identificación no está disponible para registro. Si cree que esto es un error o ya tiene cuenta, contacte a soporte.', 409

        if not is_email_available(person_data['email'], person_data['identification_number']):
            return False, 'Este correo no está disponible para un nuevo registro. Si ya posee una cuenta, por favor inicie sesión o utilice la opción de recuperar contraseña.', 409

        # Inserción o reactivación Institucional
        existing_inst = Institution.query.filter_by(plantel_code=inst_data['plantel_code']).first()
        if existing_inst and (getattr(existing_inst.status, 'status_code', None) == 'STAT-008' or getattr(existing_inst, 'status_id', None) == 8):
            institution = existing_inst
            institution._skip_auto_audit          = True
            institution.institution_type_id       = inst_data['institution_type_id']
            institution.institution_name          = inst_data['institution_name']
            institution.institution_scope_id      = inst_data['institution_scope_id']
            institution.institution_dependency_id = inst_data['institution_dependency_id']
            institution.parish_id                 = inst_data['parish_id']
            institution.address                   = inst_data['address']
            institution.phone                     = inst_data.get('phone') or None
            institution.status_id                 = pending_status.id
            InstitutionLevel.query.filter_by(institution_id=institution.id).delete()
        else:
            institution = Institution(
                institution_code          = generate_institution_code(),
                institution_type_id       = inst_data['institution_type_id'],
                institution_name          = inst_data['institution_name'],
                plantel_code              = inst_data['plantel_code'],
                institution_scope_id      = inst_data['institution_scope_id'],
                institution_dependency_id = inst_data['institution_dependency_id'],
                parish_id                 = inst_data['parish_id'],
                address                   = inst_data['address'],
                phone                     = inst_data.get('phone') or None,
                status_id                 = pending_status.id,
            )
            institution._skip_auto_audit = True
            db.session.add(institution)
        db.session.flush()

        staff = _create_person_and_staff(
            person_data      = person_data,
            institution_id   = institution.id,
            pending_status_id= pending_status.id,
        )

        # Inserción de relación pivote (Niveles Educativos)
        inst_type = db.session.get(InstitutionType, inst_data['institution_type_id'])
        if not inst_type:
            db.session.rollback()
            return False, 'El tipo de institución seleccionado no es válido.', 400

        levels_ok, valid_level_codes, levels_err = validate_educational_levels(
            inst_type.institution_type_code,
            inst_data.get('educational_levels', []),
        )
        if not levels_ok:
            db.session.rollback()
            return False, levels_err, 400

        if valid_level_codes:
            db_levels = EducationalLevel.query.filter(
                EducationalLevel.level_code.in_(valid_level_codes)
            ).all()
            if len(db_levels) != len(valid_level_codes):
                db.session.rollback()
                return False, 'Uno o más niveles educativos seleccionados no se encuentran disponibles en el catálogo.', 400
            for level_obj in db_levels:
                inst_level = InstitutionLevel(
                    institution_id       = institution.id,
                    educational_level_id = level_obj.id
                )
                db.session.add(inst_level)

        # Inserción física y lógica del comprobante
        evidence_path = _save_staff_evidence(
            staff_id              = staff.id,
            evidence_file         = evidence_file,
            document_type         = document_type,
            identification_number = person_data.get('identification_number', '00000000'),
        )

        db.session.commit()
        evidence_path = None  # Transacción confirmada; el archivo ya no es huérfano

        try:
            from app.notifications.services import NotificationService
            from app.notifications.enums import NotificationEvent
            context = {
                "institution_name": institution.institution_name,
                "_display": [
                    ("Código de Plantel", institution.plantel_code),
                    ("Institución", institution.institution_name),
                    ("Parroquia", institution.parish.name if institution.parish else "S/D"),
                    ("Representante", f"{person_data.get('first_name', '')} {person_data.get('last_name', '')}".strip()),
                    ("Cargo", staff.position.name if staff and hasattr(staff, 'position') and staff.position else "Directivo/Encargado")
                ]
            }
            NotificationService.notify_role(
                role_name='state_admin',
                event=NotificationEvent.REGISTRATION_NEW_INSTITUTION,
                context=context,
                state_id=_get_institution_state_id(institution),
                redirect_url="/users/requests",
                action_text="Revisar Solicitud"
            )
        except Exception as e:
            logger.error(f"Error al enviar notificacion de nuevo registro: {e}")

        BinnacleService.create_log_entry(
            module=AuditModule.PRE_REGISTRATION.value,
            action_type=AuditAction.SOLICITUD_NUEVA_INSTITUCION.value,
            description=f'Solicitud pública de registro para institución {institution.institution_name} (Plantel: {institution.plantel_code}) por {person_data.get("first_name", "")} {person_data.get("last_name", "")}',
            target_table='sages.institutions',
            record_id=institution.id,
            user_identifier=person_data.get('identification_number'),
            status=AuditStatus.RECIBIDO.value
        )

        # Desencadenar notificaciones
        try:
            full_name = f"{person_data.get('first_name', '')} {person_data.get('last_name', '')}".strip()
            inst_name = institution.institution_name
            app = current_app._get_current_object()
            
            _send_registration_email_async(app, person_data.get('email'), full_name, inst_name)
        except Exception as e:
            logger.error("Error al iniciar el hilo de correo: %s", e, exc_info=True)

        return True, 'Su solicitud ha sido recibida. Verificaremos los datos de la institución y le notificaremos por correo electrónico. En caso de no ver el correo, por favor revise su carpeta de Spam o correo no deseado.', 201

    except IntegrityError as e:
        db.session.rollback()
        # Borrar rastro físico del archivo en caso de colisión SQL
        _remove_evidence_file(evidence_path)
        err_str = str(e.orig).lower()
        if 'plantel_code' in err_str:
            return False, 'El código de plantel ya se encuentra registrado en el sistema.', 409
        if 'identification_number' in err_str:
            return False, 'Este número de identificación no está disponible para registro. Si cree que esto es un error o ya tiene cuenta, contacte a soporte.', 409
        if 'email' in err_str:
            return False, 'Este correo no está disponible para un nuevo registro. Si ya posee una cuenta, por favor inicie sesión o utilice la opción de recuperar contraseña.', 409
        return False, 'Datos duplicados. Verifique la información e intente nuevamente.', 409
    except FileValidationError as e:
        db.session.rollback()
        _remove_evidence_file(evidence_path)
        return False, str(e), 400
    except Exception:
        db.session.rollback()
        _remove_evidence_file(evidence_path)
        logger.error("Error al crear pre-registro", exc_info=True)
        return False, 'Ocurrió un error interno. Por favor intente nuevamente o contacte al administrador.', 500


def join_existing_institution(
    plantel_code: str,
    person_data: dict,
    evidence_file,
    document_type: str,
) -> tuple[bool, str, int]:
    """
    Registra un nuevo representante vinculado a una institución que ya existe en el sistema.

    No altera la tabla de instituciones. Solo inserta al usuario (Person),
    establece su vinculación (InstitutionalStaff) e inserta el comprobante físico.

    Args:
        plantel_code (str): Código de plantel de la institución existente.
        person_data (dict): Datos personales del nuevo solicitante.
        evidence_file: Objeto binario del comprobante adjunto.
        document_type (str): Tipo de comprobante.

    Returns:
        tuple: (éxito: bool, mensaje: str, código_http: int)
    """
    from app.models.institution_model import Institution
    from app.models.status_model      import Status

    evidence_path = None
    try:
        clean_plantel_code = (plantel_code or '').strip().upper()
        institution = Institution.query.filter_by(plantel_code=clean_plantel_code).first()
        if not institution:
            return False, 'La institución indicada no se encuentra registrada en el sistema.', 404

        if not is_institution_active(institution):
            return False, 'La institución seleccionada no se encuentra activa para vincular nuevos representantes.', 400

        pending_status = Status.query.filter_by(status_code=PENDING_STATUS_CODE).first()
        if not pending_status:
            return False, 'No fue posible procesar la solicitud en este momento. Por favor, intente más tarde.', 500

        if not is_identification_available(person_data['identification_number']):
            return False, 'Este número de identificación no está disponible para registro. Si cree que esto es un error o ya tiene cuenta, contacte a soporte.', 409

        if not is_email_available(person_data['email'], person_data['identification_number']):
            return False, 'Este correo no está disponible para un nuevo registro. Si ya posee una cuenta, por favor inicie sesión o utilice la opción de recuperar contraseña.', 409

        staff = _create_person_and_staff(
            person_data       = person_data,
            institution_id    = institution.id,
            pending_status_id = pending_status.id,
        )

        evidence_path = _save_staff_evidence(
            staff_id              = staff.id,
            evidence_file         = evidence_file,
            document_type         = document_type,
            identification_number = person_data.get('identification_number', '00000000'),
        )

        db.session.commit()
        evidence_path = None  # Transacción confirmada; el archivo ya no es huérfano

        try:
            from app.notifications.services import NotificationService
            from app.notifications.enums import NotificationEvent
            context = {
                "user_name": f"{person_data.get('first_name', '')} {person_data.get('last_name', '')}".strip(),
                "institution_name": institution.institution_name,
                "_display": [
                    ("Código de Plantel", institution.plantel_code),
                    ("Institución", institution.institution_name),
                    ("Parroquia", institution.parish.name if institution.parish else "S/D"),
                    ("Representante", f"{person_data.get('first_name', '')} {person_data.get('last_name', '')}".strip()),
                    ("Cargo", staff.position.name if staff and hasattr(staff, 'position') and staff.position else "Directivo/Encargado")
                ]
            }
            NotificationService.notify_role(
                role_name='state_admin',
                event=NotificationEvent.REGISTRATION_JOIN_INSTITUTION,
                context=context,
                state_id=_get_institution_state_id(institution),
                redirect_url="/users/requests",
                action_text="Ver Solicitud"
            )
        except Exception as e:
            logger.error(f"Error al enviar notificacion de afiliacion: {e}")

        BinnacleService.create_log_entry(
            module=AuditModule.PRE_REGISTRATION.value,
            action_type=AuditAction.SOLICITUD_VINCULACION_EXISTENTE.value,
            description=f'Solicitud de vinculación a la institución {institution.institution_name} (Plantel: {institution.plantel_code}) por {person_data.get("first_name", "")} {person_data.get("last_name", "")}',
            target_table='sages.institutional_staff',
            record_id=staff.id,
            user_identifier=person_data.get('identification_number'),
            status=AuditStatus.RECIBIDO.value
        )

        try:
            full_name = f"{person_data.get('first_name', '')} {person_data.get('last_name', '')}".strip()
            inst_name = institution.institution_name
            app = current_app._get_current_object()
            
            _send_registration_email_async(app, person_data.get('email'), full_name, inst_name)
        except Exception as e:
            logger.error(f"Error al iniciar el hilo de correo: {e}", exc_info=True)

        return True, 'Su solicitud ha sido recibida. Verificaremos los datos de la institución y le notificaremos por correo electrónico. En caso de no ver el correo, por favor revise su carpeta de Spam o correo no deseado.', 201

    except IntegrityError as e:
        db.session.rollback()
        _remove_evidence_file(evidence_path)
        err_str = str(e.orig).lower()
        if 'identification_number' in err_str:
            return False, 'Este número de identificación no está disponible para registro. Si cree que esto es un error o ya tiene cuenta, contacte a soporte.', 409
        if 'email' in err_str:
            return False, 'Este correo no está disponible para un nuevo registro. Si ya posee una cuenta, por favor inicie sesión o utilice la opción de recuperar contraseña.', 409
        return False, 'Datos duplicados. Verifique la información e intente nuevamente.', 409
    except FileValidationError as e:
        db.session.rollback()
        _remove_evidence_file(evidence_path)
        return False, str(e), 400
    except Exception:
        db.session.rollback()
        _remove_evidence_file(evidence_path)
        logger.error("Error en join_existing_institution", exc_info=True)
        return False, 'Ocurrió un error interno. Por favor intente nuevamente o contacte al administrador.', 500


def join_delegated_institution(
    token_payload: dict,
    person_data: dict,
    evidence_file,
    document_type: str,
) -> tuple[bool, str, int]:
    """
    Registra un nuevo representante delegado a través de una invitación.

    Establece su vinculación (InstitutionalStaff) e inserta el comprobante físico,
    dejándolo en estado PENDIENTE para su verificación.

    Args:
        token_payload (dict): Datos extraídos del token de invitación.
        person_data (dict): Datos personales del nuevo solicitante.
        evidence_file: Objeto binario del comprobante adjunto.
        document_type (str): Tipo de comprobante.

    Returns:
        tuple: (éxito: bool, mensaje: str, código_http: int)
    """
    from app.models.institution_model import Institution
    from app.models.status_model      import Status

    evidence_path = None
    try:
        match_ok, match_err = validate_delegated_payload_match(token_payload, person_data)
        if not match_ok:
            return False, match_err, 400

        institution_id = token_payload.get('institution_id')
        institution = db.session.get(Institution, institution_id) if institution_id else None
        if not institution:
            return False, 'La institución vinculada a la invitación no existe o fue eliminada.', 404

        if not is_institution_active(institution):
            return False, 'La institución vinculada a la invitación no se encuentra activa para nuevos registros.', 400

        pending_status = Status.query.filter_by(status_code=PENDING_STATUS_CODE).first()
        if not pending_status:
            return False, 'No fue posible procesar la solicitud en este momento. Por favor, intente más tarde.', 500

        if not is_identification_available(person_data['identification_number']):
            return False, 'Este número de identificación ya está registrado.', 409

        if not is_email_available(person_data['email'], person_data['identification_number']):
            return False, 'Este correo ya está registrado.', 409

        staff = _create_person_and_staff(
            person_data       = person_data,
            institution_id    = institution.id,
            pending_status_id = pending_status.id,
        )

        evidence_path = _save_staff_evidence(
            staff_id              = staff.id,
            evidence_file         = evidence_file,
            document_type         = document_type,
            identification_number = person_data.get('identification_number', '00000000'),
        )

        db.session.commit()
        evidence_path = None  # Transacción confirmada; el archivo ya no es huérfano

        try:
            from app.notifications.services import NotificationService
            from app.notifications.enums import NotificationEvent
            context = {
                "staff_name": f"{person_data.get('first_name', '')} {person_data.get('last_name', '')}".strip(),
                "institution_name": institution.institution_name,
                "_display": [
                    ("Código de Plantel", institution.plantel_code),
                    ("Institución", institution.institution_name),
                    ("Parroquia", institution.parish.name if institution.parish else "S/D"),
                    ("Representante", f"{person_data.get('first_name', '')} {person_data.get('last_name', '')}".strip()),
                    ("Cargo", staff.position.name if staff and hasattr(staff, 'position') and staff.position else "Directivo/Encargado")
                ]
            }
            NotificationService.notify_role(
                role_name='state_admin',
                event=NotificationEvent.REGISTRATION_INVITED_STAFF,
                context=context,
                state_id=_get_institution_state_id(institution),
                redirect_url="/users/requests",
                action_text="Revisar Solicitud"
            )
        except Exception as e:
            logger.error(f"Error al enviar notificacion de personal invitado: {e}")

        BinnacleService.create_log_entry(
            module=AuditModule.PRE_REGISTRATION.value,
            action_type=AuditAction.SOLICITUD_DELEGADA_INVITACION.value,
            description=f'Registro de colaborador delegado completado para {institution.institution_name} vía token de invitación por {person_data.get("first_name", "")} {person_data.get("last_name", "")}',
            target_table='sages.institutional_staff',
            record_id=staff.id,
            user_identifier=person_data.get('identification_number'),
            status=AuditStatus.RECIBIDO.value
        )

        try:
            full_name = f"{person_data.get('first_name', '')} {person_data.get('last_name', '')}".strip()
            inst_name = institution.institution_name
            app = current_app._get_current_object()
            
            _send_registration_email_async(app, person_data.get('email'), full_name, inst_name)
        except Exception as e:
            logger.error(f"Error al iniciar el hilo de correo: {e}", exc_info=True)

        return True, 'Su solicitud ha sido recibida. Verificaremos los datos de la institución y le notificaremos por correo electrónico. En caso de no ver el correo, por favor revise su carpeta de Spam o correo no deseado.', 201

    except IntegrityError as e:
        db.session.rollback()
        _remove_evidence_file(evidence_path)
        err_str = str(e.orig).lower()
        if 'identification_number' in err_str:
            return False, 'Este número de identificación ya está registrado.', 409
        if 'email' in err_str:
            return False, 'Este correo ya está registrado.', 409
        return False, 'Datos duplicados. Verifique la información e intente nuevamente.', 409
    except FileValidationError as e:
        db.session.rollback()
        _remove_evidence_file(evidence_path)
        return False, str(e), 400
    except Exception:
        db.session.rollback()
        _remove_evidence_file(evidence_path)
        logger.error("Error en join_delegated_institution", exc_info=True)
        return False, 'Ocurrió un error interno. Por favor intente nuevamente o contacte al administrador.', 500