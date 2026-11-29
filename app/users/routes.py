import datetime
import os
from flask import Blueprint, render_template, request, abort, redirect, url_for, flash, jsonify, current_app, send_from_directory, session
from flask_login import login_required, current_user
from sqlalchemy import or_, func
from sqlalchemy.exc import IntegrityError
from app.extensions import db, bcrypt, limiter
from app.models.user_model import User
from app.models.person_model import Person
from app.models.company_model import Company
from app.models.institutional_staff_model import InstitutionalStaff
from app.models.company_staff_model import CompanyStaff
from app.models.role_model import Role
from app.models.state_model import State
from app.models.institution_model import Institution
from app.models.place_model import Place
from app.models.parish_model import Parish
from app.models.municipality_model import Municipality
from app.models.staff_evidence_model import StaffEvidence
from app.models.position_model import Position  
from app.models.status_model import Status
import secrets
from app.models.role_user_model import RoleUser
from app.pre_registration.services import _generate_short_code
from app.users.forms import UserUpdateForm, AdminUserRegisterForm
from app.utils.activation_utils import generate_activation_token
from app.utils.email_utils import (
    send_applicant_activation_email,
    send_administrative_activation_email,
    send_applicant_rejection_email,
    send_user_deactivation_email
)
from app.users.services import (
    get_corpoelec_places_by_state,
    get_administrative_positions,
    create_administrative_user,
    get_user_state_id,
    purge_expired_pending_users,
    trigger_purge_async,
    get_status_by_code,
    log_action,
    STATUS_ACTIVE_CODE,
    STATUS_INACTIVE_CODE,
    STATUS_PENDING_CODE,
    STATUS_IN_PROGRESS_CODE,
    STATUS_REJECTED_CODE
)
from app.decorators.auth_decorators import role_required, check_permissions
from app.binnacle.decorators import audit_activity
from app.binnacle.services import BinnacleService
from app.binnacle.types import AuditModule, AuditAction, AuditStatus


users_bp = Blueprint('users', __name__)

def format_identification(id_type, id_number):
    """
    Formatea cédulas venezolanas sin paréntesis: V-12.345.678 o E-1.234.567
    Soporta 7 u 8 dígitos formateando miles con puntos.
    """
    if not id_number:
        return 'N/A'
    
    clean_type = str(id_type).strip().upper() if id_type else 'V'
    if clean_type not in ['V', 'E', 'J', 'G', 'P']:
        clean_type = 'V'

    clean_num = ''.join(filter(str.isdigit, str(id_number)))
    if not clean_num:
        return 'N/A'
        
    try:
        formatted_num = f"{int(clean_num):,}".replace(',', '.')
        return f"{clean_type}-{formatted_num}"
    except ValueError:
        return f"{clean_type}-{clean_num}"


@users_bp.route('/list', methods=['GET'])
@login_required
@role_required('super_admin', 'state_admin')
@check_permissions('manage_users')
def list_users():
    user_role = current_user.roles_assoc[0].role.name if current_user.roles_assoc else 'applicant'
    
    if user_role not in ['super_admin', 'state_admin']:
        abort(403)

    # Purga automática de usuarios pendientes con más de 7 días sin activar (asíncrona para no penalizar GET)
    try:
        trigger_purge_async(current_app._get_current_object())
    except Exception as e:
        current_app.logger.error("[PURGE ERROR]", exc_info=True)

    page = request.args.get('page', 1, type=int)
    search_query = request.args.get('search', '').strip()
    filter_role = request.args.get('role', '')
    filter_status = request.args.get('status', '')
    filter_state = request.args.get('state', '')
    filter_municipality = request.args.get('municipality', '')
    filter_parish = request.args.get('parish', '')

    filters = {
        'search': search_query,
        'role': filter_role,
        'status': filter_status,
        'state': filter_state,
        'municipality': filter_municipality,
        'parish': filter_parish
    }

    try:
        db_roles = Role.query.all()
        db_states = State.query.all()
        db_municipalities = []
        db_parishes = []
        
        for r in db_roles:
            if r.name == 'super_admin':
                r.translated_name = 'Super Admin'
            elif r.name == 'state_admin':
                r.translated_name = 'Admin Estadal'
            elif r.name in ['director', 'directora', 'applicant']:
                r.translated_name = 'Solicitante'
            else:
                r.translated_name = r.name.title()

        query = User.query.outerjoin(Person)
        
        # El Admin Estadal solo debe ver a los roles solicitantes
        if user_role == 'state_admin':
            applicant_roles = [r.id for r in db_roles if r.name in ['applicant', 'director', 'directora']]
            if applicant_roles:
                conditions = [User.roles_assoc.any(role_id=r_id) for r_id in applicant_roles]
                query = query.filter(or_(*conditions))

        target_state_id = None
        
        if user_role == 'state_admin' and current_user.person:
            admin_inst = InstitutionalStaff.query.filter_by(person_id=current_user.person.id).first()
            if admin_inst and admin_inst.institution and admin_inst.institution.parish:
                target_state_id = admin_inst.institution.parish.municipality.state_id
            else:
                admin_comp = CompanyStaff.query.filter_by(person_id=current_user.person.id).first()
                if admin_comp and admin_comp.place and admin_comp.place.parish:
                    target_state_id = admin_comp.place.parish.municipality.state_id
                    
        elif user_role == 'super_admin' and filter_state and filter_state.isdigit():
            target_state_id = int(filter_state)

        if target_state_id:
            db_municipalities = Municipality.query.filter_by(state_id=target_state_id).all()
            
            # FILTRO DINÁMICO DE PARROQUIA: Solo cargar parroquias si hay municipio seleccionado
            if filter_municipality and filter_municipality.isdigit():
                db_parishes = Parish.query.filter_by(municipality_id=int(filter_municipality)).all()
            else:
                db_parishes = []
            
            # Evaluación de filtros seleccionados
            if filter_parish and filter_parish.isdigit():
                parish_ids = [int(filter_parish)]
            elif filter_municipality and filter_municipality.isdigit():
                m_parishes = Parish.query.filter_by(municipality_id=int(filter_municipality)).all()
                parish_ids = [p.id for p in m_parishes]
            else:
                all_m_ids = [m.id for m in db_municipalities]
                parish_ids = [p.id for p in Parish.query.filter(Parish.municipality_id.in_(all_m_ids)).all()] if all_m_ids else []
            
            if parish_ids:
                inst_staffs = InstitutionalStaff.query.join(Institution).filter(Institution.parish_id.in_(parish_ids)).all()
                comp_staffs = CompanyStaff.query.join(Place).filter(Place.parish_id.in_(parish_ids)).all()

                valid_person_ids = [staff.person_id for staff in inst_staffs] + [staff.person_id for staff in comp_staffs]
                query = query.filter(User.person_id.in_(valid_person_ids))
            else:
                query = query.filter(User.id == 0)
        elif user_role == 'state_admin' and not target_state_id:
             query = query.filter(User.id == 0)
            
        if search_query:
            clean_digits = ''.join(filter(str.isdigit, search_query))
            search_pattern = f"%{search_query}%"
            if search_query.isdigit():
                query = query.filter(
                    (Person.identification_number.ilike(search_pattern)) |
                    (User.user_name.ilike(search_pattern))
                )
            else:
                conditions = [
                    User.user_name.ilike(search_pattern),
                    Person.first_name.ilike(search_pattern),
                    Person.last_name.ilike(search_pattern),
                    func.concat(Person.first_name, ' ', Person.last_name).ilike(search_pattern),
                    Person.identification_number.ilike(search_pattern)
                ]
                if clean_digits:
                    digits_pattern = f"%{clean_digits}%"
                    conditions.append(Person.identification_number.ilike(digits_pattern))
                    conditions.append(User.user_name.ilike(digits_pattern))
                query = query.filter(or_(*conditions))

        if user_role == 'super_admin' and filter_role and filter_role.isdigit():
            query = query.filter(User.roles_assoc.any(role_id=int(filter_role)))

        if filter_status:
            target_status = None
            if filter_status.startswith('STAT-'):
                target_status = get_status_by_code(filter_status)
                if target_status:
                    query = query.filter(User.status_id == target_status.id)
                else:
                    query = query.filter(User.id == 0)
            elif filter_status.isdigit():
                legacy_code_map = {
                    1: STATUS_ACTIVE_CODE,
                    2: STATUS_INACTIVE_CODE,
                    4: STATUS_PENDING_CODE,
                    6: STATUS_IN_PROGRESS_CODE
                }
                mapped_code = legacy_code_map.get(int(filter_status))
                if mapped_code:
                    target_status = get_status_by_code(mapped_code)
                    if target_status:
                        query = query.filter(User.status_id == target_status.id)
                    else:
                        query = query.filter(User.status_id == int(filter_status))
                else:
                    query = query.filter(User.status_id == int(filter_status))

        pagination = query.order_by(User.id.desc()).paginate(page=page, per_page=10, error_out=False)
        users_list = pagination.items

        # Rescatamos datos de institución, ubicación y cédula formateada para cada usuario
        for u in users_list:
            u.state_name = "Sin Asignar"
            u.institution_name = "N/A"
            u.municipality_name = "N/A"
            u.parish_name = "N/A"
            u.formatted_id = "N/A"

            if u.person:
                id_type = getattr(u.person, 'identification_type', 'V')
                id_num = getattr(u.person, 'identification_number', getattr(u.person, 'id_card', ''))
                u.formatted_id = format_identification(id_type, id_num)

                inst_staff = InstitutionalStaff.query.filter_by(person_id=u.person.id).first()
                if inst_staff and inst_staff.institution:
                    u.institution_name = inst_staff.institution.institution_name
                    if inst_staff.institution.parish:
                        u.parish_name = inst_staff.institution.parish.name
                        if inst_staff.institution.parish.municipality:
                            u.municipality_name = inst_staff.institution.parish.municipality.name
                            u.state_name = inst_staff.institution.parish.municipality.state.name
                else:
                    comp_staff = CompanyStaff.query.filter_by(person_id=u.person.id).first()
                    if comp_staff and comp_staff.place:
                        if comp_staff.place.company:
                            u.institution_name = comp_staff.place.company.company_name
                        if comp_staff.place.parish:
                            u.parish_name = comp_staff.place.parish.name
                            if comp_staff.place.parish.municipality:
                                u.municipality_name = comp_staff.place.parish.municipality.name
                                u.state_name = comp_staff.place.parish.municipality.state.name
        
    except Exception as e:
        current_app.logger.error("Error en filtros de listado de usuarios", exc_info=True)
        users_list = []
        pagination = None
        db_roles = []
        db_states = []
        db_municipalities = []
        db_parishes = []
    
    return render_template(
        'users/list.html',
        users=users_list,
        pagination=pagination,
        current_role=user_role,
        filters=filters,
        db_roles=db_roles,
        db_states=db_states,
        db_municipalities=db_municipalities,
        db_parishes=db_parishes
    )

@users_bp.route('/view/<int:user_id>', methods=['GET'])
@login_required
@role_required('super_admin', 'state_admin')
@check_permissions('manage_users')
@audit_activity(module=AuditModule.USERS.value, action_type=AuditAction.CONSULTA_DETALLE.value, description="Consulta del perfil detallado de un usuario")
def view_user(user_id):
    current_user_role = current_user.roles_assoc[0].role.name if current_user.roles_assoc else 'applicant'
    if current_user_role not in ['super_admin', 'state_admin']:
        abort(403)

    user = User.query.get_or_404(user_id)

    # Si es un usuario pendiente (STAT-006) y superó los 7 días, purgar y redirigir
    status_in_progress = get_status_by_code(STATUS_IN_PROGRESS_CODE)
    in_progress_id = status_in_progress.id if status_in_progress else 6
    is_pending_activation = (user.status and user.status.status_code == STATUS_IN_PROGRESS_CODE) or (user.status_id == in_progress_id)
    if is_pending_activation and user.created_at:
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        if (now_utc - user.created_at).total_seconds() > 7 * 86400:
            purge_expired_pending_users()
            flash('El plazo máximo de 7 días para activar este usuario ha expirado y su registro fue cancelado por seguridad.', 'info')
            return redirect(url_for('users.list_users'))

    person = user.person
    
    viewed_role = user.roles_assoc[0].role.name if user.roles_assoc else 'applicant'

    # Validación estricta de jerarquía y jurisdicción territorial para Administrador Estadal
    if current_user_role == 'state_admin':
        if viewed_role not in ['applicant', 'director', 'directora']:
            abort(403)

        admin_state_id = get_user_state_id(current_user)
        target_state_id = get_user_state_id(user)

        if not admin_state_id or admin_state_id != target_state_id:
            abort(403)

    def format_venezuelan_phone(phone_str):
        if not phone_str or phone_str == 'N/A': return 'N/A'
        clean_phone = ''.join(filter(str.isdigit, str(phone_str)))
        if len(clean_phone) >= 10:
            return f"({clean_phone[:4]})-{clean_phone[4:]}"
        return phone_str

    corp_data = None
    
    if person:
        id_type = getattr(person, 'identification_type', 'V')
        person_id_val = getattr(person, 'identification_number', getattr(person, 'id_card', ''))
        user.formatted_id = format_identification(id_type, person_id_val)
        
        user.formatted_phone = format_venezuelan_phone(getattr(person, 'mobile', ''))
        user.formatted_phone_sec = format_venezuelan_phone(getattr(person, 'phone', ''))

        first_n = getattr(person, 'first_name', '') or ''
        second_n = getattr(person, 'second_name', '') or ''
        last_n = getattr(person, 'last_name', '') or ''
        middle_n = getattr(person, 'middle_name', '') or ''
        if second_n.strip().lower() in ('none', 'null', 'n/a', 's/d'): second_n = ''
        if middle_n.strip().lower() in ('none', 'null', 'n/a', 's/d'): middle_n = ''
        
        user.full_first_name = f"{first_n} {second_n}".strip() if first_n else 'N/A'
        user.full_last_name = f"{last_n} {middle_n}".strip() if last_n else 'N/A'

        # 2. Búsqueda de Institución / Empresa
        inst_staff = InstitutionalStaff.query.filter_by(person_id=person.id).first()
        
        if inst_staff:
            inst = inst_staff.institution
            pos = inst_staff.position
            
            city_name = 'N/A'
            if inst and getattr(inst, 'parish_id', None):
                try:
                    from app.models.location_model import Location
                    loc = Location.query.filter_by(parish_id=inst.parish_id).first()
                    if loc and loc.city:
                        city_name = loc.city.name
                except Exception:
                    pass
            
            plantel_code = getattr(inst, 'plantel_code', None)
            
            corp_data = {
                'institution_id': inst.id if inst else None,
                'id_card': plantel_code if plantel_code else 'N/A',
                'name': inst.institution_name if inst else 'N/A',
                'type': inst.institution_type.name if inst and getattr(inst, 'institution_type', None) else 'N/A',
                'sector': inst.institution_scope.name if inst and getattr(inst, 'institution_scope', None) else 'N/A',
                'dependency': inst.institution_dependency.name if inst and getattr(inst, 'institution_dependency', None) else 'N/A',
                'position': pos.name if pos else 'N/A',
                'phone_main': format_venezuelan_phone(getattr(inst, 'phone', 'N/A')),
                'state': inst.parish.municipality.state.name if inst and getattr(inst, 'parish', None) and getattr(inst.parish, 'municipality', None) else 'N/A',
                'municipality': inst.parish.municipality.name if inst and getattr(inst, 'parish', None) else 'N/A',
                'parish': inst.parish.name if inst and getattr(inst, 'parish', None) else 'N/A',
                'city': city_name, 
                'address': inst.address if inst else 'N/A'
            }
        else:
            comp_staff = CompanyStaff.query.filter_by(person_id=person.id).first()
            
            if comp_staff:
                place = comp_staff.place
                comp = place.company if place else None
                pos = comp_staff.position
                
                city_name = 'N/A'
                if place and getattr(place, 'parish_id', None):
                    try:
                        from app.models.location_model import Location
                        loc = Location.query.filter_by(parish_id=place.parish_id).first()
                        if loc and loc.city:
                            city_name = loc.city.name
                    except Exception:
                        pass
                
                if comp:
                    type_rif = getattr(comp, 'identification_type', '') or ''
                    num_rif = getattr(comp, 'rif', '') or ''
                    formatted_rif = f"{type_rif}-{num_rif}".strip('-') if (type_rif or num_rif) else 'N/A'

                    corp_data = {
                        'id_card': formatted_rif,
                        'name': comp.company_name,
                        'type': 'Empresa Pública' if 'corpoelec' in getattr(comp, 'company_name', '').lower() else 'Empresa Privada', 
                        'sector': 'N/A',
                        'dependency': 'N/A',
                        'position': pos.name if pos else 'N/A',
                        'phone_main': format_venezuelan_phone(getattr(place, 'phone', 'N/A')),
                        'state': place.parish.municipality.state.name if place and getattr(place, 'parish', None) and getattr(place.parish, 'municipality', None) else 'N/A',
                        'municipality': place.parish.municipality.name if place and getattr(place, 'parish', None) else 'N/A',
                        'parish': place.parish.name if place and getattr(place, 'parish', None) else 'N/A',
                        'city': city_name,
                        'address': place.address if place else 'N/A',
                        'sede': place.name if place else 'N/A'
                    }

    return render_template('users/view_user.html', user=user, corp_data=corp_data, current_role=current_user_role, viewed_role=viewed_role)

       
@users_bp.route('/edit/<int:user_id>', methods=['GET', 'POST'])
@login_required
@role_required('super_admin', 'state_admin')
@check_permissions('manage_users')
def edit_user(user_id):
    """
    Ruta con validaciones JS combinadas con reglas de seguridad base.
    """
    user_role = current_user.roles_assoc[0].role.name if current_user.roles_assoc else 'applicant'
    
    if user_role not in ['super_admin', 'state_admin']:
        abort(403)

    user = User.query.get_or_404(user_id)

    # Bloquear edición entre pares Super Admin
    target_is_super_admin = any(ra.role.name == 'super_admin' for ra in user.roles_assoc if ra.role)
    if target_is_super_admin and user.id != current_user.id:
        flash('No está permitido editar los datos de otro Super Administrador.', 'warning')
        return redirect(url_for('users.view_user', user_id=user.id))

    # Control de jerarquía y jurisdicción territorial para Administrador Estadal
    if user_role == 'state_admin':
        viewed_role = user.roles_assoc[0].role.name if user.roles_assoc else 'applicant'
        if viewed_role not in ['applicant', 'director', 'directora']:
            flash('No tiene permisos para editar usuarios con este rol.', 'warning')
            abort(403)

        admin_state_id = get_user_state_id(current_user)
        target_state_id = get_user_state_id(user)

        if not admin_state_id or admin_state_id != target_state_id:
            flash('No tiene permisos para editar usuarios de otra jurisdicción territorial.', 'warning')
            abort(403)

    # Si es un usuario pendiente (STAT-006) y superó los 7 días, purgar y redirigir
    status_in_progress = get_status_by_code(STATUS_IN_PROGRESS_CODE)
    in_progress_id = status_in_progress.id if status_in_progress else 6
    is_pending_activation = (user.status and user.status.status_code == STATUS_IN_PROGRESS_CODE) or (user.status_id == in_progress_id)
    if is_pending_activation and user.created_at:
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        if (now_utc - user.created_at).total_seconds() > 7 * 86400:
            purge_expired_pending_users()
            flash('El plazo máximo de 7 días para activar este usuario ha expirado y su registro fue cancelado por seguridad.', 'info')
            return redirect(url_for('users.list_users'))

    person = user.person
    
    # Determinar si el usuario pertenece a una institución o empresa para el cargo
    inst_staff = InstitutionalStaff.query.filter_by(person_id=person.id).first()
    comp_staff = CompanyStaff.query.filter_by(person_id=person.id).first()
    staff_record = inst_staff or comp_staff
    
    form = UserUpdateForm() 
    
    # Poblamos las opciones del dropdown filtrando por tipo (escolar vs corporativo)
    if comp_staff:
        # Cargos corporativos de CORPOELEC (POS-006 a POS-010)
        corpoelec_position_codes = ['POS-006', 'POS-007', 'POS-008', 'POS-009', 'POS-010']
        positions = Position.query.filter(Position.position_code.in_(corpoelec_position_codes)).order_by(Position.name).all()
        if not positions:
            positions = Position.query.order_by(Position.name).all()
        form.position.choices = [(p.id, p.name) for p in positions]
    else:
        # Cargos institucionales / escolares (POS-001 a POS-005)
        school_position_codes = ['POS-001', 'POS-002', 'POS-003', 'POS-004', 'POS-005']
        positions = Position.query.filter(Position.position_code.in_(school_position_codes)).order_by(Position.name).all()
        if not positions:
            positions = Position.query.order_by(Position.name).all()
        form.position.choices = [(p.id, p.name) for p in positions]

    if staff_record and staff_record.position and staff_record.position_id not in [c[0] for c in form.position.choices]:
        form.position.choices.insert(0, (staff_record.position_id, staff_record.position.name))

    if comp_staff:
        active_status = get_status_by_code(STATUS_ACTIVE_CODE)
        active_status_id = active_status.id if active_status else 1
        corpoelec_places = Place.query.join(Company).filter(
            Company.company_code == 'COMP-001',
            Place.status_id == active_status_id
        ).order_by(Place.name).all()

        place_choices = []
        for p in corpoelec_places:
            state_name = ''
            if p.parish and p.parish.municipality and p.parish.municipality.state:
                state_name = f" ({p.parish.municipality.state.name})"
            place_choices.append((p.id, f"{p.name}{state_name}"))

        if comp_staff.place and comp_staff.place_id not in [c[0] for c in place_choices]:
            curr_p = comp_staff.place
            state_name = ''
            if curr_p.parish and curr_p.parish.municipality and curr_p.parish.municipality.state:
                state_name = f" ({curr_p.parish.municipality.state.name})"
            place_choices.insert(0, (curr_p.id, f"{curr_p.name}{state_name}"))

        form.place.choices = place_choices
    else:
        form.place.choices = []

    if form.validate_on_submit():
        try:
            changed_fields = {}
            
            # Cédula de identidad es inmutable según norma de seguridad (US-15)
            new_first_name = form.first_name.data.strip().title()
            if person.first_name != new_first_name:
                changed_fields["Primer Nombre"] = new_first_name
            person.first_name = new_first_name
            
            raw_second = (form.second_name.data or '').strip()
            new_second_name = raw_second.title() if raw_second and raw_second.lower() not in ('none', 'null', 'n/a', 's/d') else None
            curr_second = person.second_name.strip() if person.second_name and person.second_name.strip().lower() not in ('none', 'null', 'n/a', 's/d') else None
            if curr_second != new_second_name:
                changed_fields["Segundo Nombre"] = new_second_name if new_second_name else "S/D"
            person.second_name = new_second_name
            
            new_last_name = form.last_name.data.strip().title()
            if person.last_name != new_last_name:
                changed_fields["Primer Apellido"] = new_last_name
            person.last_name = new_last_name
            
            raw_middle = (form.middle_name.data or '').strip()
            new_middle_name = raw_middle.title() if raw_middle and raw_middle.lower() not in ('none', 'null', 'n/a', 's/d') else None
            curr_middle = person.middle_name.strip() if person.middle_name and person.middle_name.strip().lower() not in ('none', 'null', 'n/a', 's/d') else None
            if curr_middle != new_middle_name:
                changed_fields["Segundo Apellido"] = new_middle_name if new_middle_name else "S/D"
            person.middle_name = new_middle_name
            
            # Guardamos el nuevo cargo
            if staff_record and staff_record.position_id != form.position.data:
                pos_name = dict(form.position.choices).get(form.position.data, "Actualizado")
                changed_fields["Cargo"] = pos_name
                staff_record.position_id = form.position.data

            # Guardamos la nueva sede si es personal corporativo
            if comp_staff and form.place.data and comp_staff.place_id != form.place.data:
                new_place = Place.query.get(form.place.data)
                if new_place:
                    changed_fields["Sede"] = new_place.name
                    comp_staff.place_id = new_place.id
                    
            db.session.commit()
            
            try:
                from app.notifications.services import NotificationService
                from app.notifications.enums import NotificationEvent
                
                # Agregar Modificado Por
                if current_user and hasattr(current_user, 'person') and current_user.person:
                    changed_fields["Modificado Por"] = f"{current_user.person.first_name} {current_user.person.last_name}".strip()
                else:
                    changed_fields["Modificado Por"] = "Administración Central"
                    
                # Solo notificar si realmente hubo un cambio
                if len(changed_fields) > 1:
                    NotificationService.notify_user(
                        user_id=user.id,
                        event=NotificationEvent.USER_PROFILE_UPDATED,
                        context={"_display": changed_fields},
                        redirect_url="/users/profile",
                        action_text="Revisar Perfil"
                    )
            except Exception as e:
                current_app.logger.error("Error enviando notificacion de edicion de perfil", exc_info=True)
            
            flash('Datos del usuario actualizados exitosamente.', 'success')
            return redirect(url_for('users.view_user', user_id=user.id))
            
        except IntegrityError as e:
            db.session.rollback()
            current_app.logger.error("[INTEGRITY ERROR EDIT USER]", exc_info=True)
            flash('La cédula de identidad ya se encuentra registrada por otro usuario.', 'danger')
        except Exception as e:
            db.session.rollback()
            current_app.logger.error("[ERROR EDIT USER]", exc_info=True)
            flash('Ocurrió un error al intentar guardar en la base de datos.', 'error')
        
    elif request.method == 'POST':
        for field, errors in form.errors.items():
            for error in errors:
                flash(f"{error}", 'error')
    else:
        # Pre-seleccionar el cargo y la sede actuales al cargar la vista GET
        if staff_record and staff_record.position_id:
            form.position.data = staff_record.position_id
        if comp_staff and comp_staff.place_id:
            form.place.data = comp_staff.place_id

    return render_template('users/edit_user.html', user=user, current_role=user_role, form=form, comp_staff=comp_staff)

@users_bp.route('/toggle_status/<int:user_id>', methods=['POST'])
@login_required
@role_required('super_admin', 'state_admin')
@check_permissions('manage_users')
@limiter.limit("20 per minute", methods=["POST"], key_func=lambda: str(current_user.id))
def toggle_status(user_id):
    """
    US-16: Activa o desactiva un usuario.
    """
    user_role = current_user.roles_assoc[0].role.name if current_user.roles_assoc else 'applicant'
    if user_role != 'super_admin':
        abort(403)

    user = User.query.get_or_404(user_id)
    
    status_active = get_status_by_code(STATUS_ACTIVE_CODE)
    status_inactive = get_status_by_code(STATUS_INACTIVE_CODE)
    status_in_progress = get_status_by_code(STATUS_IN_PROGRESS_CODE)

    active_id = status_active.id if status_active else 1
    inactive_id = status_inactive.id if status_inactive else 2
    in_progress_id = status_in_progress.id if status_in_progress else 6

    if (user.status and user.status.status_code == STATUS_IN_PROGRESS_CODE) or (user.status_id == in_progress_id):
        flash('No se puede cambiar el estatus de un usuario pendiente de activación.', 'warning')
        return redirect(url_for('users.view_user', user_id=user.id))
    
    is_currently_active = (user.status and user.status.status_code == STATUS_ACTIVE_CODE) or (user.status_id == active_id)

    if is_currently_active:
        # Regla de negocio: Un super_admin no puede desactivar su propia cuenta
        if user.id == current_user.id:
            flash('No puede desactivar su propia cuenta de usuario.', 'warning')
            return redirect(url_for('users.view_user', user_id=user.id))

        # Regla de negocio: No se puede desactivar a otro Super Administrador
        target_role = user.roles_assoc[0].role.name if user.roles_assoc else None
        if target_role == 'super_admin':
            flash('No está permitido desactivar una cuenta con rol de Super Administrador.', 'warning')
            return redirect(url_for('users.view_user', user_id=user.id))

        if status_inactive:
            user.status = status_inactive
        else:
            user.status_id = inactive_id
        new_is_active = False
    else:
        if status_active:
            user.status = status_active
        else:
            user.status_id = active_id
        new_is_active = True
    
    try:
        user._skip_auto_audit = True
        db.session.commit()
        
        estado_str = "activado" if new_is_active else "desactivado"
        
        BinnacleService.create_log_entry(
            module=AuditModule.USERS.value,
            action_type=AuditAction.CAMBIO_ESTATUS_USUARIO.value,
            description=f'El perfil del usuario ha sido {estado_str} exitosamente.',
            target_table='sages.users',
            record_id=user.id,
            status=AuditStatus.MODIFICADO.value
        )
        
        flash(f'El perfil del usuario ha sido {estado_str} exitosamente.', 'success')
        
        # Expulsión inmediata de sesión y despacho de correo si la cuenta fue desactivada (STAT-002)
        if not new_is_active:
            try:
                from app.auth.session_store import clear_active_session
                clear_active_session(user.id)
            except Exception as e:
                current_app.logger.error("[ERROR CERRANDO SESION ACTIVA]", exc_info=True)

            if user.person and user.person.email:
                try:
                    full_name = f"{user.person.first_name} {user.person.last_name}".strip()
                    send_user_deactivation_email(
                        to_email=user.person.email,
                        full_name=full_name,
                        username=user.user_name
                    )
                except Exception as e:
                    current_app.logger.error("[ERROR ENVIANDO CORREO DESACTIVACION]", exc_info=True)
        
    except Exception as e:
        db.session.rollback()
        current_app.logger.error("[ERROR TOGGLE STATUS]", exc_info=True)
        flash('Ocurrió un error al intentar cambiar el estatus.', 'error')
        
    return redirect(url_for('users.view_user', user_id=user.id))

@users_bp.route('/profile', methods=['GET', 'POST'])
@login_required
@limiter.limit("15 per minute", methods=["POST"], key_func=lambda: str(current_user.id))
def profile():
    """
    Sección de Perfil de Usuario:
    - Consulta de datos fijos del usuario autenticado (personales, institucionales/corporativos).
    - Edición de datos de contacto (correo electrónico, teléfono principal y secundario).
    - Actualización de contraseña validando la clave actual y políticas de seguridad del sistema.
    """
    from app.users.forms import ChangePasswordForm, ProfileContactForm
    from app.users.services import get_user_profile_data, change_profile_password, update_user_contact

    password_form = ChangePasswordForm()
    contact_form = ProfileContactForm()
    active_tab = request.args.get('tab', 'personal')

    if request.method == 'POST':
        form_type = request.form.get('form_type', '')

        if form_type == 'contact':
            if contact_form.validate_on_submit():
                success, message = update_user_contact(
                    current_user,
                    contact_form.email.data,
                    contact_form.mobile.data,
                    contact_form.phone.data
                )
                if success:
                    flash(message, 'success')
                    return redirect(url_for('users.profile', tab='personal'))
                else:
                    flash(message, 'danger')
                    active_tab = 'personal'
            else:
                active_tab = 'personal'
                for field, errors in contact_form.errors.items():
                    for error in errors:
                        flash(error, 'danger')

        elif form_type == 'password' or not form_type:
            if password_form.validate_on_submit():
                current_pw = password_form.current_password.data
                new_pw = password_form.new_password.data
                confirm_pw = password_form.confirm_password.data

                success, message = change_profile_password(current_user, current_pw, new_pw, confirm_pw)

                if success:
                    flash(message, 'success')
                    response = redirect(url_for('users.profile', tab='security'))
                    if request.cookies.get('sages_session_token') and session.get('session_token'):
                        from datetime import timedelta
                        max_age = int(current_app.config.get('REMEMBER_COOKIE_DURATION', timedelta(hours=1)).total_seconds())
                        response.set_cookie(
                            'sages_session_token',
                            session['session_token'],
                            max_age=max_age,
                            httponly=True,
                            samesite=current_app.config.get('REMEMBER_COOKIE_SAMESITE', 'Lax'),
                            secure=current_app.config.get('REMEMBER_COOKIE_SECURE', False),
                            path=current_app.config.get('REMEMBER_COOKIE_PATH', '/'),
                            domain=current_app.config.get('REMEMBER_COOKIE_DOMAIN')
                        )
                    return response
                else:
                    flash(message, 'danger')
                    active_tab = 'security'
            else:
                active_tab = 'security'
                for field, errors in password_form.errors.items():
                    for error in errors:
                        flash(error, 'danger')

    profile_data = get_user_profile_data(current_user)

    # Pre-llenar formulario de contacto en peticiones GET
    if request.method == 'GET':
        contact_form.email.data = profile_data.get('raw_email', '')
        contact_form.mobile.data = profile_data.get('raw_mobile', '')
        contact_form.phone.data = profile_data.get('raw_phone', '')

    return render_template(
        'users/profile.html',
        profile=profile_data,
        form=password_form,
        contact_form=contact_form,
        active_tab=active_tab
    )


# ==========================================
# BANDEJA DE SOLICITUDES (US-10)
# ==========================================

@users_bp.route('/requests', methods=['GET'])
@login_required
@role_required('super_admin', 'state_admin')
@check_permissions('manage_users')
def list_requests():
    user_role = current_user.roles_assoc[0].role.name if current_user.roles_assoc else 'applicant'
    if user_role not in ['state_admin', 'super_admin']:
        abort(403)

    status_pending = get_status_by_code(STATUS_PENDING_CODE)

    page = request.args.get('page', 1, type=int)
    search_query = request.args.get('search', '').strip()

    if not status_pending:
        pagination = None
        pending_requests = []
    else:
        query = (
            InstitutionalStaff.query
            .join(Person, InstitutionalStaff.person_id == Person.id)
            .outerjoin(Institution, InstitutionalStaff.institution_id == Institution.id)
            .outerjoin(Position, InstitutionalStaff.position_id == Position.id)
            .filter(InstitutionalStaff.status_id == status_pending.id)
        )

        if user_role == 'state_admin':
            # Admin Estadal: solo ve solicitudes del estado que tiene asignado
            admin_state_id = get_user_state_id(current_user)
            if not admin_state_id:
                query = query.filter(InstitutionalStaff.id == 0)
            else:
                query = (
                    query
                    .join(Parish, Institution.parish_id == Parish.id)
                    .join(Municipality, Parish.municipality_id == Municipality.id)
                    .filter(Municipality.state_id == admin_state_id)
                )

        if search_query:
            clean_digits = ''.join(filter(str.isdigit, search_query))
            search_pattern = f"%{search_query}%"
            conditions = [
                Person.first_name.ilike(search_pattern),
                Person.last_name.ilike(search_pattern),
                func.concat(Person.first_name, ' ', Person.last_name).ilike(search_pattern),
                Person.identification_number.ilike(search_pattern),
                Institution.institution_name.ilike(search_pattern),
                Position.name.ilike(search_pattern)
            ]
            if clean_digits:
                conditions.append(Person.identification_number.ilike(f"%{clean_digits}%"))
            query = query.filter(or_(*conditions))

        pagination = query.order_by(InstitutionalStaff.created_at.desc()).paginate(page=page, per_page=15, error_out=False)
        pending_requests = pagination.items

    return render_template(
        'users/requests_list.html', 
        requests=pending_requests,
        pagination=pagination,
        search=search_query,
        current_role=user_role
    )

@users_bp.route('/descargar_evidencia/<path:filename>')
@login_required
def serve_evidence(filename):
    """
    Descarga o visualización protegida de evidencias físicas de personal institucional.
    Requiere autenticación (@login_required) y valida que el usuario sea:
    1. Super Administrador (super_admin),
    2. Administrador Estadal de la misma jurisdicción territorial (state_admin), o
    3. El usuario dueño del documento / solicitante (owner / applicant).
    Cuenta con blindaje estricto anti-Path Traversal.
    """
    directorio_base = current_app.config.get('UPLOAD_FOLDER', 'uploads')

    # 1. Normalización y protección estricta anti-Path Traversal
    clean_filename = filename.replace('\\', '/').lstrip('/')
    if '..' in clean_filename:
        abort(403)

    safe_base = os.path.abspath(directorio_base)
    target_path = os.path.abspath(os.path.join(safe_base, clean_filename))
    if not target_path.startswith(safe_base):
        abort(403)

    if not os.path.exists(target_path):
        abort(404)

    # 2. Control de Acceso y Permisos (RBAC / Propiedad)
    user_role = current_user.roles_assoc[0].role.name if current_user.roles_assoc else 'applicant'
    is_authorized = False

    if user_role == 'super_admin':
        is_authorized = True
    else:
        # Buscar la evidencia exclusivamente en StaffEvidence
        base_name = os.path.basename(clean_filename)
        evidence = StaffEvidence.query.filter(
            or_(
                StaffEvidence.file_path == clean_filename,
                StaffEvidence.file_path.endswith(f"/{base_name}"),
                StaffEvidence.file_path == base_name,
                StaffEvidence.file_name == base_name
            )
        ).first()

        if evidence and evidence.institutional_staff:
            staff = evidence.institutional_staff
            
            # Caso A: El usuario actual es el dueño del documento
            is_owner = False
            if current_user.person_id and staff.person_id == current_user.person_id:
                is_owner = True
            elif staff.person and staff.person.user and staff.person.user.id == current_user.id:
                is_owner = True

            if is_owner:
                is_authorized = True
            elif user_role == 'state_admin':
                # Caso B: Administrador Estadal de la misma jurisdicción territorial
                admin_state_id = get_user_state_id(current_user)
                req_state_id = (
                    staff.institution.parish.municipality.state_id
                    if staff.institution and staff.institution.parish and staff.institution.parish.municipality
                    else None
                )
                if admin_state_id and admin_state_id == req_state_id:
                    is_authorized = True

    if not is_authorized:
        abort(403)

    try:
        response = send_from_directory(directorio_base, clean_filename)
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response
    except FileNotFoundError:
        abort(404)


@users_bp.route('/requests/<int:staff_id>/evidence', methods=['GET'])
@login_required
@role_required('super_admin', 'state_admin')
@check_permissions('manage_users')
def get_evidence(staff_id):
    user_role = current_user.roles_assoc[0].role.name if current_user.roles_assoc else 'applicant'
    if user_role not in ['state_admin', 'super_admin']:
        return jsonify({"status": "error", "message": "No tiene permisos para consultar evidencia."}), 403

    staff = InstitutionalStaff.query.get_or_404(staff_id)
    if user_role == 'state_admin':
        admin_state_id = get_user_state_id(current_user)
        req_state_id = (
            staff.institution.parish.municipality.state_id
            if staff.institution and staff.institution.parish and staff.institution.parish.municipality
            else None
        )
        if not admin_state_id or admin_state_id != req_state_id:
            return jsonify({'status': 'error', 'message': 'No tiene permisos para consultar evidencias de otra jurisdicción territorial.'}), 403

    # Buscamos la evidencia del usuario usando el modelo correcto
    evidence = StaffEvidence.query.filter_by(institutional_staff_id=staff_id).first()

    if not evidence or not evidence.file_path:
        return jsonify({"status": "error", "message": "No se encontró un archivo adjunto."}), 404

    # Normalizamos separadores de carpetas Windows / Linux
    raw_path = evidence.file_path.replace('\\', '/')

    # Conservamos la subcarpeta dentro de uploads/ para que send_from_directory no se pierda
    if 'uploads/' in raw_path:
        clean_path = raw_path.split('uploads/')[-1]
    elif 'staff_evidences/' in raw_path:
        clean_path = 'staff_evidences/' + raw_path.split('staff_evidences/')[-1]
    else:
        clean_path = os.path.basename(raw_path)

    file_url = url_for('users.serve_evidence', filename=clean_path)

    BinnacleService.create_log_entry(
        module=AuditModule.USERS.value,
        action_type=AuditAction.CONSULTA_EVIDENCIA.value,
        description=f'Consulta de evidencia para solicitante staff_id: {staff_id}',
        target_table='sages.staff_evidences',
        record_id=evidence.id,
        status=AuditStatus.COMPLETADO.value
    )

    return jsonify({
        "status": "success", 
        "file_url": file_url,
        "file_type": clean_path.split('.')[-1].lower() 
    })

@users_bp.route('/requests/<int:staff_id>/approve', methods=['POST'])
@users_bp.route('/requests/approve', methods=['POST'])
@login_required
@role_required('super_admin', 'state_admin')
@check_permissions('manage_users')
@limiter.limit("20 per minute", methods=["POST"], key_func=lambda: str(current_user.id))
def approve_request(staff_id=None):
    if staff_id is None:
        data = request.get_json(silent=True) or {}
        staff_id = data.get('staff_id') or request.form.get('staff_id')
        if not staff_id:
            return jsonify({'status': 'error', 'message': 'Identificador de solicitud requerido.'}), 400
        try:
            staff_id = int(staff_id)
        except (ValueError, TypeError):
            return jsonify({'status': 'error', 'message': 'Identificador de solicitud inválido.'}), 400

    user_role = current_user.roles_assoc[0].role.name if current_user.roles_assoc else 'applicant'
    if user_role not in ['state_admin', 'super_admin']:
        return jsonify({'status': 'error', 'message': 'No tiene permisos para realizar esta acción.'}), 403

    staff = InstitutionalStaff.query.get_or_404(staff_id)

    if user_role == 'state_admin':
        admin_state_id = get_user_state_id(current_user)
        req_state_id = (
            staff.institution.parish.municipality.state_id
            if staff.institution and staff.institution.parish and staff.institution.parish.municipality
            else None
        )
        if not admin_state_id or admin_state_id != req_state_id:
            return jsonify({'status': 'error', 'message': 'No tiene permisos para gestionar solicitudes de otra jurisdicción territorial.'}), 403

    person = staff.person

    if not person:
        return jsonify({'status': 'error', 'message': 'El registro no posee información de persona asociada.'}), 400

    # Comprobar que no posea ya una cuenta de usuario activa
    status_active = get_status_by_code(STATUS_ACTIVE_CODE)
    active_status_id = status_active.id if status_active else 1
    user_is_active = (person.user.status and person.user.status.status_code == STATUS_ACTIVE_CODE) or (person.user.status_id == active_status_id) if person.user else False
    if user_is_active:
        return jsonify({'status': 'error', 'message': 'Esta persona ya posee un usuario activo registrado en el sistema.'}), 400

    try:
        # 1. Actualizar el estatus del InstitutionalStaff a STAT-006 (En Proceso)
        status_in_progress = get_status_by_code(STATUS_IN_PROGRESS_CODE)
        status_in_progress_id = status_in_progress.id if status_in_progress else 6
        staff.status_id = status_in_progress_id

        # 2. Pre-crear o actualizar User con status_id (STAT-006) y clave temporal aleatoria (igual que create_administrative_user)
        user = person.user
        if not user:
            temp_password = secrets.token_urlsafe(10)
            user = User(
                user_code=_generate_short_code('USR', User, 'user_code'),
                person_id=person.id,
                user_name=person.identification_number,
                password=bcrypt.generate_password_hash(temp_password).decode('utf-8'),
                status_id=status_in_progress_id
            )
            db.session.add(user)
            db.session.flush()

            # 3. Asignar rol applicant en RoleUser
            applicant_role = Role.query.filter_by(name='applicant').first()
            if applicant_role:
                role_user = RoleUser(user_id=user.id, role_id=applicant_role.id)
                db.session.add(role_user)
        else:
            user.status_id = status_in_progress_id
            user.created_at = datetime.datetime.now(datetime.timezone.utc)

        # Generación del token seguro con vigencia de 48h
        payload = {
            'person_id': person.id,
            'user_id': user.id,
            'staff_id': staff.id,
            'flow': 'applicant',
            'email': person.email
        }
        token = generate_activation_token(payload)

        # Evitar doble auditoría automática ya que se registra manualmente abajo
        staff._skip_auto_audit = True
        user._skip_auto_audit = True
        if staff.institution:
            staff.institution._skip_auto_audit = True

        # Commit atómico
        db.session.commit()

        full_name = f"{person.first_name} {person.last_name}".strip()
        inst_name = staff.institution.institution_name if hasattr(staff, 'institution') and staff.institution else "Plantel Asignado"

        try:
            from app.notifications.services import NotificationService
            from app.notifications.enums import NotificationEvent
            user_name = full_name
            state_name = "su jurisdicción"
            if hasattr(staff, 'institution') and staff.institution and staff.institution.parish and hasattr(staff.institution.parish, 'municipality') and staff.institution.parish.municipality and hasattr(staff.institution.parish.municipality, 'state'):
                state_name = staff.institution.parish.municipality.state.name
            
            admin_name = f"{current_user.person.first_name} {current_user.person.last_name}".strip() if current_user and hasattr(current_user, 'person') and current_user.person else "Administrador"
            
            context = {
                "user_name": user_name,
                "institution_name": inst_name,
                "state_name": state_name,
                "admin_name": admin_name,
                "_display": [
                    ("Estado", state_name),
                    ("Código de Plantel", staff.institution.plantel_code if hasattr(staff, 'institution') and staff.institution else "S/D"),
                    ("Institución", inst_name),
                    ("Representante", user_name),
                    ("Cargo", staff.position.name if hasattr(staff, 'position') and staff.position else "Directivo/Encargado")
                ]
            }
            NotificationService.notify_role(
                role_name='super_admin',
                event=NotificationEvent.REGISTRATION_APPROVED,
                context=context
            )
        except Exception as e:
            current_app.logger.error("Error enviando notificacion de aprobacion", exc_info=True)

        BinnacleService.create_log_entry(
            module=AuditModule.USERS.value,
            action_type=AuditAction.APROBACION_SOLICITUD_REGISTRO.value,
            description=f'Solicitud aprobada exitosamente para {full_name}',
            target_table='sages.institutional_staff',
            record_id=staff.id,
            status=AuditStatus.COMPLETADO.value
        )

        # Envío del correo con credenciales/enlace
        send_applicant_activation_email(
            to_email=person.email,
            token=token,
            full_name=full_name,
            institution_name=inst_name
        )

        return jsonify({
            'status': 'success',
            'message': f'Solicitud aprobada exitosamente. Se ha generado y enviado el enlace de activación para {full_name}. En caso de no ver el correo, por favor revise la carpeta de Spam o correo no deseado.'
        })

    except Exception as e:
        db.session.rollback()
        current_app.logger.error("[ERROR APPROVE REQUEST]", exc_info=True)
        return jsonify({'status': 'error', 'message': 'Ocurrió un error interno al procesar la aprobación.'}), 500


@users_bp.route('/requests/<int:staff_id>/reject', methods=['POST'])
@login_required
@role_required('super_admin', 'state_admin')
@check_permissions('manage_users')
@limiter.limit("20 per minute", methods=["POST"], key_func=lambda: str(current_user.id))
def reject_request(staff_id):
    """
    Rechaza una solicitud de registro pendiente (STAT-004), cambiando el estatus a STAT-008 (Rechazado).
    Aplica control de jerarquía y escudo territorial para Administrador Estadal.
    Exige la consignación obligatoria del motivo de rechazo (US-10).
    """
    user_role = current_user.roles_assoc[0].role.name if current_user.roles_assoc else 'applicant'
    if user_role not in ['state_admin', 'super_admin']:
        return jsonify({'status': 'error', 'message': 'No tiene permisos para realizar esta acción.'}), 403

    payload = request.get_json(silent=True) or {}
    reason = (payload.get('reason') or payload.get('motivo') or '').strip()

    if not reason:
        return jsonify({'status': 'error', 'message': 'Debe ingresar el motivo del rechazo de la solicitud.'}), 400

    if len(reason) < 20:
        return jsonify({'status': 'error', 'message': 'El motivo del rechazo debe contener al menos 20 caracteres explicativos.'}), 400

    if len(reason) > 500:
        return jsonify({'status': 'error', 'message': 'El motivo del rechazo no puede exceder los 500 caracteres.'}), 400

    staff = InstitutionalStaff.query.get_or_404(staff_id)

    # Validación de jurisdicción territorial para Administrador Estadal
    if user_role == 'state_admin':
        admin_state_id = get_user_state_id(current_user)
        req_state_id = (
            staff.institution.parish.municipality.state_id
            if staff.institution and staff.institution.parish and staff.institution.parish.municipality
            else None
        )
        if not admin_state_id or admin_state_id != req_state_id:
            return jsonify({'status': 'error', 'message': 'No tiene permisos para gestionar solicitudes de otra jurisdicción territorial.'}), 403

    person = staff.person
    if not person:
        return jsonify({'status': 'error', 'message': 'El registro no posee información de persona asociada.'}), 400

    try:
        status_rejected = get_status_by_code(STATUS_REJECTED_CODE)
        status_rejected_id = status_rejected.id if status_rejected else 8

        status_pending = get_status_by_code(STATUS_PENDING_CODE)
        status_pending_id = status_pending.id if status_pending else 4

        status_active = get_status_by_code(STATUS_ACTIVE_CODE)
        status_active_id = status_active.id if status_active else 1

        status_in_progress = get_status_by_code(STATUS_IN_PROGRESS_CODE)
        status_in_progress_id = status_in_progress.id if status_in_progress else 6

        # 1. Cambiar estatus de InstitutionalStaff a STAT-008
        staff.status_id = status_rejected_id
        staff._skip_auto_audit = True

        # 2. Si la institución asociada está pendiente y no tiene otros miembros activos/aprobados, rechazarla también
        institution_is_pending = (staff.institution.status and staff.institution.status.status_code == STATUS_PENDING_CODE) or (staff.institution.status_id == status_pending_id) if staff.institution else False
        if staff.institution and institution_is_pending:
            other_active = InstitutionalStaff.query.filter(
                InstitutionalStaff.institution_id == staff.institution_id,
                InstitutionalStaff.id != staff.id,
                InstitutionalStaff.status_id.in_([status_active_id, status_in_progress_id])
            ).first()
            if not other_active:
                staff.institution.status_id = status_rejected_id
                staff.institution._skip_auto_audit = True

        # 3. Si existía un usuario asociado pendiente, marcarlo como rechazado
        user_is_pending = (person.user.status and person.user.status.status_code in [STATUS_PENDING_CODE, STATUS_IN_PROGRESS_CODE]) or (person.user.status_id in [status_pending_id, status_in_progress_id]) if person.user else False
        if person.user and user_is_pending:
            person.user.status_id = status_rejected_id
            person.user._skip_auto_audit = True

        db.session.commit()

        full_name = f"{person.first_name} {person.last_name}".strip()
        inst_name = staff.institution.institution_name if hasattr(staff, 'institution') and staff.institution else "Plantel Asignado"

        BinnacleService.create_log_entry(
            module=AuditModule.USERS.value,
            action_type=AuditAction.RECHAZO_SOLICITUD_REGISTRO.value,
            description=f'Solicitud rechazada para {full_name}. Motivo: {reason}',
            target_table='sages.institutional_staff',
            record_id=staff.id,
            status=AuditStatus.RECHAZADO.value,
            new_values={'rejection_reason': reason, 'status_id': status_rejected_id}
        )

        # Despacho asíncrono de correo al postulante notificando el rechazo con su motivo
        try:
            if person.email:
                send_applicant_rejection_email(
                    to_email=person.email,
                    full_name=full_name,
                    institution_name=inst_name,
                    reason=reason
                )
        except Exception as e:
            current_app.logger.error("[ERROR ENVIANDO CORREO RECHAZO]", exc_info=True)

        return jsonify({
            'status': 'success',
            'message': f'La solicitud de {full_name} ha sido rechazada exitosamente.'
        })

    except Exception as e:
        db.session.rollback()
        current_app.logger.error("[ERROR REJECT REQUEST]", exc_info=True)
        return jsonify({'status': 'error', 'message': 'Ocurrió un error interno al procesar el rechazo de la solicitud.'}), 500


@users_bp.route('/<int:user_id>/resend-activation', methods=['POST'])
@login_required
@role_required('super_admin', 'state_admin')
@check_permissions('manage_users')
@limiter.limit("10 per minute", methods=["POST"], key_func=lambda: str(current_user.id))
def resend_activation_admin(user_id):
    """
    Permite a Super Admin o Admin Estadal reenviar el enlace de activación (48h)
    a cualquier usuario pendiente (STAT-006) visible en su lista de usuarios.
    """
    user_role = current_user.roles_assoc[0].role.name if current_user.roles_assoc else 'applicant'
    if user_role not in ['super_admin', 'state_admin']:
        return jsonify({'status': 'error', 'message': 'No tiene permisos para realizar esta acción.'}), 403

    target_user = User.query.get_or_404(user_id)
    status_in_progress = get_status_by_code(STATUS_IN_PROGRESS_CODE)
    in_progress_id = status_in_progress.id if status_in_progress else 6
    is_target_pending = (target_user.status and target_user.status.status_code == STATUS_IN_PROGRESS_CODE) or (target_user.status_id == in_progress_id)
    if not is_target_pending:
        return jsonify({'status': 'error', 'message': 'Solo se puede reenviar el enlace a usuarios en estado Pendiente.'}), 400

    if target_user.created_at:
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        if (now_utc - target_user.created_at).total_seconds() > 7 * 86400:
            purge_expired_pending_users()
            return jsonify({'status': 'error', 'message': 'El plazo máximo de 7 días para activar esta cuenta ha expirado y el registro ha sido cancelado.'}), 400

    target_person = target_user.person
    if not target_person:
        return jsonify({'status': 'error', 'message': 'El usuario no tiene datos personales asociados.'}), 400

    target_role_name = target_user.roles_assoc[0].role.name if target_user.roles_assoc and target_user.roles_assoc[0].role else 'applicant'

    # Admin Estadal solo puede gestionar solicitantes de su estado
    if user_role == 'state_admin':
        if target_role_name not in ['applicant', 'director', 'directora']:
            return jsonify({'status': 'error', 'message': 'No tiene permisos para gestionar este usuario.'}), 403

        admin_state_id = get_user_state_id(current_user)
        target_state_id = get_user_state_id(target_user)

        if not admin_state_id or admin_state_id != target_state_id:
            return jsonify({'status': 'error', 'message': 'El usuario no pertenece a su jurisdicción territorial.'}), 403

    # Determinar si es flujo applicant o administrative
    if target_role_name in ['super_admin', 'state_admin']:
        flow = 'administrative'
        comp_staff = CompanyStaff.query.filter_by(person_id=target_person.id).first()
        staff_id = comp_staff.id if comp_staff else None
    else:
        flow = 'applicant'
        inst_staff = InstitutionalStaff.query.filter_by(person_id=target_person.id).first()
        staff_id = inst_staff.id if inst_staff else None

    payload = {
        'person_id': target_person.id,
        'user_id': target_user.id,
        'staff_id': staff_id,
        'flow': flow,
        'email': target_person.email
    }
    new_token = generate_activation_token(payload)
    full_name = f"{target_person.first_name} {target_person.last_name}".strip()

    if flow == 'applicant':
        inst_name = inst_staff.institution.institution_name if inst_staff and inst_staff.institution else "su institución educativa"
        send_applicant_activation_email(
            to_email=target_person.email,
            token=new_token,
            full_name=full_name,
            institution_name=inst_name
        )
    else:
        role_display = "Super Administrador" if target_role_name == 'super_admin' else "Administrador Estadal"
        place_name = comp_staff.place.name if comp_staff and comp_staff.place else "CORPOELEC"
        send_administrative_activation_email(
            to_email=target_person.email,
            token=new_token,
            role_display=role_display,
            place_name=place_name,
            full_name=full_name
        )

    BinnacleService.create_log_entry(
        module=AuditModule.USERS.value,
        action_type=AuditAction.ACTIVACION_CUENTA.value,
        description=f'Reenvío de enlace de activación por {current_user.user_name} para {full_name} ({target_person.email})',
        target_table='sages.users',
        record_id=target_user.id,
        status=AuditStatus.COMPLETADO.value
    )

    return jsonify({
        'status': 'success',
        'message': f'Se ha reenviado el enlace de activación exitosamente a {target_person.email}. En caso de no ver el correo, por favor revise su carpeta de Spam o correo no deseado.'
    })


# ==========================================
# REGISTRO ADMINISTRATIVO INTERNO (US-13)
# ==========================================

@users_bp.route('/api/validate-identification', methods=['GET'])
@login_required
@role_required('super_admin')
@limiter.limit("30 per minute", key_func=lambda: str(current_user.id))
def validate_identification():
    id_number = request.args.get('id', '').strip()
    if not id_number:
        return jsonify({'valid': False, 'message': 'Cédula requerida'})
    
    person = Person.query.filter_by(identification_number=id_number).first()
    if person:
        return jsonify({'valid': False, 'message': 'Esta cédula ya está registrada'})
    
    return jsonify({'valid': True})

@users_bp.route('/api/validate-email', methods=['GET'])
@login_required
@role_required('super_admin')
@limiter.limit("30 per minute", key_func=lambda: str(current_user.id))
def validate_email():
    email = request.args.get('email', '').strip().lower()
    if not email:
        return jsonify({'valid': False, 'message': 'Correo requerido'})
        
    person = Person.query.filter(db.func.lower(Person.email) == email).first()
    if person:
        return jsonify({'valid': False, 'message': 'Este correo ya está registrado'})
        
    return jsonify({'valid': True})

@users_bp.route('/api/places-by-state/<int:state_id>', methods=['GET'])
@login_required
def api_places_by_state(state_id):
    places = get_corpoelec_places_by_state(state_id)
    return jsonify(places)

@users_bp.route('/register', methods=['GET', 'POST'])
@login_required
@role_required('super_admin')
@check_permissions('register_users')
@limiter.limit("20 per minute", methods=["POST"], key_func=lambda: str(current_user.id))
def register_admin():
    user_role = current_user.roles_assoc[0].role.name if current_user.roles_assoc else 'applicant'
    if user_role not in ['super_admin']:
        abort(403)
        
    form = AdminUserRegisterForm()
    
    # Cargar roles permitidos
    _role_names = {'super_admin': 'Super Administrador', 'state_admin': 'Administrador Estadal'}
    form.role_id.choices = [('', 'Seleccione un rol...')] + [
        (str(r.id), _role_names.get(r.name, r.name.title())) 
        for r in Role.query.filter(Role.role_code.in_(['ROL-001', 'ROL-002'])).all()
    ]
    
    # Cargar estados
    form.state_id.choices = [('', 'Seleccione un estado...')] + [(str(s.id), s.name) for s in State.query.order_by(State.name).all()]
    
    # Cargar cargos administrativos
    form.position_id.choices = [('', 'Seleccione un cargo...')] + [(str(p['id']), p['name']) for p in get_administrative_positions()]
    
    # Las sedes se cargan dinámicamente, pero para POST validación agregamos la seleccionada
    if request.method == 'POST' and form.state_id.data:
        try:
            state_id = int(form.state_id.data)
            places = get_corpoelec_places_by_state(state_id)
            form.place_id.choices = [('', 'Seleccione una sede...')] + [(str(p['id']), p['name']) for p in places]
        except ValueError:
            form.place_id.choices = [('', 'Seleccione una sede...')]
    else:
        form.place_id.choices = [('', 'Seleccione una sede...')]

    if form.validate_on_submit():
        data = {
            'identification_type': form.identification_type.data,
            'identification_number': form.identification_number.data,
            'first_name': form.first_name.data.title(),
            'second_name': form.second_name.data.title() if form.second_name.data else None,
            'last_name': form.last_name.data.title(),
            'middle_name': form.middle_name.data.title() if form.middle_name.data else None,
            'email': form.email.data.lower(),
            'mobile': form.mobile.data,
            'phone': form.phone.data if form.phone.data else None,
            'role_id': int(form.role_id.data),
            'state_id': int(form.state_id.data),
            'place_id': int(form.place_id.data),
            'position_id': int(form.position_id.data),
            'is_active': False
        }
        
        try:
            success, message, result_data = create_administrative_user(data, current_user)
        except IntegrityError as e:
            db.session.rollback()
            err_str = str(e).lower()
            if 'email' in err_str:
                flash("El correo electrónico ya se encuentra registrado por otro usuario.", "danger")
            elif 'identification_number' in err_str or 'user_name' in err_str:
                flash("La cédula de identidad ya se encuentra registrada por otro usuario.", "danger")
            else:
                flash("Ya existe un usuario con estos datos en el sistema.", "danger")
            return render_template('users/register_admin.html', form=form, current_role=user_role)
        except Exception as e:
            db.session.rollback()
            flash("Ocurrió un error inesperado al procesar el registro.", "danger")
            return render_template('users/register_admin.html', form=form, current_role=user_role)
        
        if success:
            # Generar token y enviar correo
            payload = {
                'person_id': result_data['person_id'],
                'staff_id': result_data['staff_id'],
                'flow': 'administrative',
                'role_id': result_data['role_id'],
                'email': result_data['email']
            }
            token = generate_activation_token(payload)
            send_administrative_activation_email(
                to_email=result_data['email'],
                token=token,
                role_display=result_data['role_display'],
                place_name=result_data['place_name'],
                full_name=result_data['full_name']
            )
            
            flash(f"Usuario registrado exitosamente. Se ha enviado un enlace de activación a {result_data['email']}. En caso de no ver el correo, por favor revise su carpeta de Spam o correo no deseado.", 'success')
            return redirect(url_for('users.list_users'))
        else:
            flash(message, 'danger')
    elif request.method == 'POST':
        for field, errors in form.errors.items():
            for error in errors:
                flash(error, 'danger')
            


    return render_template('users/register_admin.html', form=form, current_role=user_role)
