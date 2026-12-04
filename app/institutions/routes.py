"""
Rutas del Módulo de Instituciones
Define los endpoints para la gestión de instituciones educativas.
"""
import re

from flask import render_template, flash, redirect, request, jsonify, abort, url_for, current_app
from flask_login import login_required, current_user
from werkzeug.exceptions import HTTPException
from app.institutions import institutions_bp
from app.institutions.services import (
    get_all_institutions, get_institution_by_id, get_filter_options,
    toggle_institution_status, get_institution_users, update_institution_contact_infrastructure,
    get_user_state_info, create_institution_invitation, get_city_by_parish_id,
    has_valid_email_domain, has_pending_registration
)
from app.decorators import role_required, check_permissions, institution_active_required
from app.models.municipality_model import Municipality
from app.models.parish_model import Parish
from app.models.city_model import City
from app.models.state_model import State
from app.models.position_model import Position
from app.models.educational_level_model import EducationalLevel
from app.models.status_model import Status
from app.institutions.forms import (
    InstitutionApplicantEditForm, InstitutionStateAdminEditForm,
    InstitutionSuperAdminEditForm, InstitutionInvitationForm
)
from app.extensions import db, limiter
from app.binnacle.services import BinnacleService
from app.binnacle.types import AuditModule, AuditAction, AuditStatus

EMAIL_REGEX = re.compile(r'^[A-Za-z0-9.!#$%&\'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$')


@institutions_bp.route('/', methods=['GET'])
@login_required
@role_required('super_admin', 'state_admin')
@check_permissions('manage_institution')
@limiter.limit("60 per minute")
def list_institutions():
    """Vista para listar todas las instituciones con filtros y paginación."""
    try:
        filters = {
            'search_name': request.args.get('search_name'),
            'institution_type': request.args.get('institution_type'),
            'institution_scope': request.args.get('institution_scope'),
            'institution_dependency': request.args.get('institution_dependency'),
            'status': request.args.get('status'),
            'state_id': request.args.get('state_id'),
            'parish_id': request.args.get('parish_id')
        }

        def _safe_int(value):
            """Convierte un query param a int; retorna None si no es numérico."""
            if value is None:
                return None
            try:
                return int(value)
            except (ValueError, TypeError):
                return None

        filters = {
            k: (_safe_int(v) if k != 'search_name' else v)
            for k, v in filters.items()
        }

        is_super_admin = False
        if current_user and current_user.roles_assoc:
            for role_assoc in current_user.roles_assoc:
                if role_assoc.role.name == 'super_admin':
                    is_super_admin = True
                    break
        
        default_state_id = None
        if not is_super_admin:
            user_state_info = get_user_state_info(current_user)
            if user_state_info:
                filters['state_id'] = user_state_info['state_id']
        else:
            user_state_info = get_user_state_info(current_user)
            default_state_id = user_state_info['state_id'] if user_state_info else None
            if 'state_id' not in request.args and default_state_id:
                filters['state_id'] = default_state_id

        page = max(1, request.args.get('page', 1, type=int))
        per_page = 10

        pagination_data = get_all_institutions(filters, current_user, page=page, per_page=per_page)
        filter_options = get_filter_options(current_user)

        return render_template('institutions/list.html',
                             institutions=pagination_data['institutions'],
                             pagination=pagination_data,
                             filter_options=filter_options,
                             current_filters=filters,
                             is_super_admin=is_super_admin,
                             default_state_id=default_state_id)
    except Exception as e:
        current_app.logger.error("Error en list_institutions", exc_info=True)
        flash("Error al cargar las instituciones", 'danger')
        return render_template('institutions/list.html',
                             institutions=[],
                             pagination={'total': 0, 'pages': 0, 'current_page': 1, 'has_prev': False, 'has_next': False},
                             filter_options={'institution_types': [], 'institution_scopes': [], 'institution_dependencies': [], 'statuses': [], 'states': [], 'parishes': []},
                             current_filters={})


@institutions_bp.route('/<int:institution_id>', methods=['GET'])
@login_required
@role_required('super_admin', 'state_admin')
@check_permissions('manage_institution')
@limiter.limit("60 per minute")
def view_institution(institution_id):
    """Vista para ver detalles de una institución específica."""
    try:
        institution = get_institution_by_id(institution_id)
        if not institution:
            abort(404)

        # Seguridad IDOR: verificar que la institución pertenezca al estado del state_admin
        is_super_admin = any(
            role_assoc.role.name == 'super_admin'
            for role_assoc in current_user.roles_assoc
        ) if current_user and current_user.roles_assoc else False

        if not is_super_admin:
            user_state_info = get_user_state_info(current_user)
            admin_state_id = user_state_info.get('state_id') if user_state_info else None
            inst_state_id = (
                institution.parish.municipality.state_id
                if (institution.parish and institution.parish.municipality)
                else None
            )
            if not admin_state_id or inst_state_id != admin_state_id:
                abort(403)

        show_success = request.args.get('success', 'false') == 'true'
        return render_template('institutions/detail.html', institution=institution, is_applicant=False, show_success=show_success)
    except HTTPException:
        raise
    except Exception as e:
        current_app.logger.error("Error en view_institution", exc_info=True)
        flash("Error al cargar la institución", 'danger')
        return redirect(url_for('institutions.list_institutions'))


@institutions_bp.route('/<int:institution_id>/toggle-status', methods=['POST'])
@login_required
@role_required('super_admin', 'state_admin')
@check_permissions('manage_institution')
@limiter.limit("10 per minute", methods=["POST"], key_func=lambda: str(current_user.id))
def toggle_institution_status_route(institution_id):
    """Ruta AJAX para alternar el estatus de una institución entre Activo e Inactivo."""
    try:
        institution = get_institution_by_id(institution_id)
        if not institution:
            abort(404)

        is_super_admin = any(
            role_assoc.role.name == 'super_admin'
            for role_assoc in current_user.roles_assoc
        ) if current_user and current_user.roles_assoc else False

        if not is_super_admin:
            user_state_info = get_user_state_info(current_user)
            admin_state_id = user_state_info.get('state_id') if user_state_info else None
            inst_state_id = (
                institution.parish.municipality.state_id
                if (institution.parish and institution.parish.municipality)
                else None
            )
            if not admin_state_id or inst_state_id != admin_state_id:
                abort(403)

        institution, new_status, affected_users = toggle_institution_status(institution_id)
        
        if institution is None:
            is_validation_error = new_status and new_status.startswith('No se puede')
            status_code = 422 if is_validation_error else 404
            return jsonify({'success': False, 'message': new_status, 'affected_users': 0}), status_code
        
        return jsonify({
            'success': True,
            'message': f'Institución cambiada a {new_status} exitosamente',
            'new_status': new_status,
            'status_code': institution.status.status_code,
            'affected_users': affected_users
        })
    except HTTPException:
        raise
    except Exception:
        current_app.logger.error("Error en toggle_institution_status_route", exc_info=True)
        return jsonify({'success': False, 'message': 'Error al cambiar el estatus de la institución', 'affected_users': 0}), 500


@institutions_bp.route('/<int:institution_id>/users', methods=['GET'])
@login_required
@role_required('super_admin', 'state_admin', 'applicant')
@check_permissions('manage_institution', 'view_my_institution')
@limiter.limit("60 per minute")
def view_institution_users(institution_id):
    """Vista para ver los usuarios afiliados a una institución específica."""
    try:
        is_super_admin = any(
            role_assoc.role.name == 'super_admin'
            for role_assoc in current_user.roles_assoc
        ) if current_user and current_user.roles_assoc else False

        is_applicant = any(
            role_assoc.role.name == 'applicant'
            for role_assoc in current_user.roles_assoc
        ) if current_user and current_user.roles_assoc else False

        if is_applicant:
            staff_members = current_user.person.institutional_staff if current_user.person else []
            if not staff_members or staff_members[0].institution_id != institution_id:
                abort(403)

        institution = get_institution_by_id(institution_id)
        if not institution:
            abort(404)

        # Seguridad IDOR: verificar que la institución pertenezca al estado del state_admin
        if not is_super_admin and not is_applicant:
            user_state_info = get_user_state_info(current_user)
            admin_state_id = user_state_info.get('state_id') if user_state_info else None
            inst_state_id = (
                institution.parish.municipality.state_id
                if (institution.parish and institution.parish.municipality)
                else None
            )
            if not admin_state_id or inst_state_id != admin_state_id:
                abort(403)
        
        page = max(1, request.args.get('page', 1, type=int))
        per_page = 10
        
        pagination_data = get_institution_users(institution_id, page=page, per_page=per_page)
        
        return render_template('institutions/affiliates.html',
                             institution=institution,
                             users=pagination_data['users'],
                             pagination=pagination_data)
    except HTTPException:
        raise
    except Exception as e:
        current_app.logger.error("Error en view_institution_users", exc_info=True)
        flash("Error al cargar los usuarios de la institución", 'danger')
        is_applicant_user = bool(
            current_user
            and getattr(current_user, 'roles_assoc', None)
            and any(ra.role and ra.role.name == 'applicant' for ra in current_user.roles_assoc)
        )
        if is_applicant_user:
            return redirect(url_for('institutions.my_institution'))
        return redirect(url_for('institutions.view_institution', institution_id=institution_id))


@institutions_bp.route('/<int:institution_id>/edit', methods=['GET', 'POST'])
@login_required
@role_required('applicant', 'state_admin', 'super_admin')
@check_permissions('manage_institution', 'view_my_institution')
@institution_active_required
@limiter.limit("15 per minute", methods=['POST'], key_func=lambda: str(current_user.id))
def edit_institution(institution_id):
    """Vista para editar los datos de una institución según el rol del usuario."""
    try:
        is_super_admin = any(
            role_assoc.role.name == 'super_admin'
            for role_assoc in current_user.roles_assoc
        ) if current_user and current_user.roles_assoc else False

        is_state_admin = any(
            role_assoc.role.name == 'state_admin'
            for role_assoc in current_user.roles_assoc
        ) if current_user and current_user.roles_assoc else False

        is_applicant = any(
            role_assoc.role.name == 'applicant'
            for role_assoc in current_user.roles_assoc
        ) if current_user and current_user.roles_assoc else False

        if is_super_admin:
            user_role = 'super_admin'
        elif is_state_admin:
            user_role = 'state_admin'
        else:
            user_role = 'applicant'

        institution = get_institution_by_id(institution_id)
        if not institution:
            abort(404)

        # Reglas para applicant: solo si el plantel está activo (STAT-001) y afiliado
        if user_role == 'applicant':
            if not current_user.person or not current_user.person.institutional_staff or len(current_user.person.institutional_staff) == 0:
                flash("No tienes una institución afiliada.", 'warning')
                return redirect(url_for('home_applicant'))

            user_staff = current_user.person.institutional_staff[0]
            if user_staff.institution_id != institution_id:
                flash("No tienes permiso para editar esta institución.", 'danger')
                return redirect(url_for('institutions.my_institution'))

            active_status = Status.query.filter_by(status_code='STAT-001').first()
            if not active_status or institution.status_id != active_status.id:
                flash("Tu institución se encuentra inactiva. No es posible editar sus datos mientras esté en modo solo lectura.", 'warning')
                return redirect(url_for('institutions.my_institution'))

        # Reglas territoriales para state_admin: pertenencia de la institución a su estado asignado
        admin_state_id = None
        user_state_info = None
        if user_role == 'state_admin':
            user_state_info = get_user_state_info(current_user)
            admin_state_id = user_state_info.get('state_id') if user_state_info else None
            inst_state_id = (
                institution.parish.municipality.state_id
                if (institution.parish and institution.parish.municipality)
                else None
            )
            if not admin_state_id or inst_state_id != admin_state_id:
                abort(403)

        from app.models.institution_type_model import InstitutionType
        from app.models.institution_scope_model import InstitutionScope
        from app.models.institution_dependency_model import InstitutionDependency

        institution_types = InstitutionType.query.order_by(InstitutionType.name).all()
        institution_scopes = InstitutionScope.query.order_by(InstitutionScope.name).all()
        institution_dependencies = InstitutionDependency.query.order_by(InstitutionDependency.name).all()
        all_educational_levels = EducationalLevel.query.order_by(EducationalLevel.id).all()

        dependencies_list = [{'id': dep.id, 'name': dep.name} for dep in institution_dependencies]
        institution_types_map = {str(it.id): it.institution_type_code for it in institution_types}
        educational_levels_map = {str(el.id): el.level_code for el in all_educational_levels}

        # Ciudad es un aspecto inmutable derivado automáticamente de parish_id
        city_obj = get_city_by_parish_id(institution.parish_id)
        current_city_name = city_obj.name if city_obj else 'No asignada'

        current_level_ids = [il.educational_level_id for il in institution.institution_levels]
        current_state_id = (
            institution.parish.municipality.state_id
            if (institution.parish and institution.parish.municipality and institution.parish.municipality.state)
            else ''
        )
        current_municipality_id = (
            institution.parish.municipality_id
            if (institution.parish and institution.parish.municipality)
            else ''
        )
        current_parish_id = institution.parish_id if institution.parish else ''

        # Instanciar el formulario específico por rol
        if user_role == 'applicant':
            form = InstitutionApplicantEditForm()
        elif user_role == 'state_admin':
            form = InstitutionStateAdminEditForm(state_id=admin_state_id)
        else:
            form = InstitutionSuperAdminEditForm(institution=institution)

        if request.method == 'GET':
            form.phone.data = institution.phone or ''
            form.address.data = institution.address or ''

            if user_role in ('state_admin', 'super_admin'):
                form.institution_name.data = institution.institution_name
                form.institution_type.data = str(institution.institution_type_id) if institution.institution_type_id else ''
                form.institution_scope.data = str(institution.institution_scope_id) if institution.institution_scope_id else ''
                form.institution_dependency.data = str(institution.institution_dependency_id) if institution.institution_dependency_id else ''
                form.educational_levels.data = [str(lvl_id) for lvl_id in current_level_ids]
                form.municipality_id.data = str(current_municipality_id)
                form.parish_id.data = str(current_parish_id)

            if user_role == 'super_admin':
                form.plantel_code.data = institution.plantel_code
                form.state_id.data = str(current_state_id)

            return render_template(
                'institutions/edit.html',
                institution=institution,
                user_role=user_role,
                is_applicant=is_applicant,
                is_state_admin=is_state_admin,
                is_super_admin=is_super_admin,
                institution_types=institution_types,
                institution_scopes=institution_scopes,
                institution_dependencies=institution_dependencies,
                dependencies_list=dependencies_list,
                all_educational_levels=all_educational_levels,
                current_level_ids=current_level_ids,
                current_city_name=current_city_name,
                current_state_id=current_state_id,
                current_municipality_id=current_municipality_id,
                current_parish_id=current_parish_id,
                institution_types_map=institution_types_map,
                educational_levels_map=educational_levels_map,
                user_state_info=user_state_info,
                form=form
            )

        elif request.method == 'POST':
            if not form.validate():
                return render_template(
                    'institutions/edit.html',
                    institution=institution,
                    user_role=user_role,
                    is_applicant=is_applicant,
                    is_state_admin=is_state_admin,
                    is_super_admin=is_super_admin,
                    institution_types=institution_types,
                    institution_scopes=institution_scopes,
                    institution_dependencies=institution_dependencies,
                    dependencies_list=dependencies_list,
                    all_educational_levels=all_educational_levels,
                    current_level_ids=current_level_ids,
                    current_city_name=current_city_name,
                    current_state_id=current_state_id,
                    current_municipality_id=current_municipality_id,
                    current_parish_id=current_parish_id,
                    institution_types_map=institution_types_map,
                    educational_levels_map=educational_levels_map,
                    user_state_info=user_state_info,
                    form=form
                )

            # Matriz estricta de extracción de datos según rol
            if user_role == 'applicant':
                institution_data = {
                    'phone': form.phone.data,
                    'address': form.address.data
                }
            elif user_role == 'state_admin':
                new_parish_id = int(form.parish_id.data) if form.parish_id.data else None

                # Seguridad IDOR: validar que la nueva parish_id pertenezca al estado del state_admin
                if new_parish_id and admin_state_id:
                    parish_obj = Parish.query.join(Municipality).filter(
                        Parish.id == new_parish_id,
                        Municipality.state_id == admin_state_id
                    ).first()
                    if not parish_obj:
                        abort(403)

                institution_data = {
                    'phone': form.phone.data,
                    'address': form.address.data,
                    'institution_name': form.institution_name.data,
                    'institution_type_id': int(form.institution_type.data) if form.institution_type.data else None,
                    'institution_scope_id': int(form.institution_scope.data) if form.institution_scope.data else None,
                    'institution_dependency_id': int(form.institution_dependency.data) if form.institution_dependency.data else None,
                    'educational_levels': form.educational_levels.data or [],
                    'municipality_id': int(form.municipality_id.data) if form.municipality_id.data else None,
                    'parish_id': new_parish_id
                }
            else:  # super_admin
                institution_data = {
                    'phone': form.phone.data,
                    'address': form.address.data,
                    'plantel_code': form.plantel_code.data,
                    'institution_name': form.institution_name.data,
                    'institution_type_id': int(form.institution_type.data) if form.institution_type.data else None,
                    'institution_scope_id': int(form.institution_scope.data) if form.institution_scope.data else None,
                    'institution_dependency_id': int(form.institution_dependency.data) if form.institution_dependency.data else None,
                    'educational_levels': form.educational_levels.data or [],
                    'municipality_id': int(form.municipality_id.data) if form.municipality_id.data else None,
                    'parish_id': int(form.parish_id.data) if form.parish_id.data else None,
                    'state_id': int(form.state_id.data) if form.state_id.data else None
                }

            updated_institution, success, message = update_institution_contact_infrastructure(
                institution_id,
                institution_data,
                is_admin=(user_role != 'applicant'),
                user_role=user_role,
                user=current_user
            )

            if success:
                if user_role == 'applicant':
                    return redirect(url_for('institutions.my_institution', success='true'))
                else:
                    return redirect(url_for('institutions.view_institution', institution_id=institution_id, success='true'))
            else:
                flash(message, 'danger')
                return render_template(
                    'institutions/edit.html',
                    institution=institution,
                    user_role=user_role,
                    is_applicant=is_applicant,
                    is_state_admin=is_state_admin,
                    is_super_admin=is_super_admin,
                    institution_types=institution_types,
                    institution_scopes=institution_scopes,
                    institution_dependencies=institution_dependencies,
                    dependencies_list=dependencies_list,
                    all_educational_levels=all_educational_levels,
                    current_level_ids=current_level_ids,
                    current_city_name=current_city_name,
                    current_state_id=current_state_id,
                    current_municipality_id=current_municipality_id,
                    current_parish_id=current_parish_id,
                    institution_types_map=institution_types_map,
                    educational_levels_map=educational_levels_map,
                    user_state_info=user_state_info,
                    form=form
                )
    except HTTPException:
        raise
    except Exception as e:
        current_app.logger.error("Error en edit_institution", exc_info=True)
        flash("Error al procesar la solicitud", 'danger')
        is_applicant_user = bool(
            current_user
            and getattr(current_user, 'roles_assoc', None)
            and any(ra.role and ra.role.name == 'applicant' for ra in current_user.roles_assoc)
        )

        if is_applicant_user:
            return redirect(url_for('institutions.my_institution'))
        else:
            return redirect(url_for('institutions.view_institution', institution_id=institution_id))


@institutions_bp.route('/my-institution', methods=['GET'])
@login_required
@role_required('applicant')
@check_permissions('view_my_institution')
@limiter.limit("60 per minute")
def my_institution():
    """Vista para que el usuario (applicant) vea directamente su institución afiliada."""
    try:
        if not current_user.person or not current_user.person.institutional_staff or len(current_user.person.institutional_staff) == 0:
            flash("No tienes una institución afiliada. Contacta al administrador.", 'warning')
            return redirect(url_for('home_applicant'))
        
        user_staff = current_user.person.institutional_staff[0]
        institution = get_institution_by_id(user_staff.institution_id)
        
        if not institution:
            flash("Institución no encontrada. Contacta al administrador.", 'danger')
            return redirect(url_for('home_applicant'))
        
        show_success = request.args.get('success', 'false') == 'true'
        return render_template('institutions/detail.html', institution=institution, is_applicant=True, show_success=show_success)
    except Exception as e:
        current_app.logger.error("Error en my_institution", exc_info=True)
        flash("Error al cargar tu institución. Contacta al administrador.", 'danger')
        return redirect(url_for('home_applicant'))


@institutions_bp.route('/api/parishes-by-state/<int:state_id>', methods=['GET'])
@login_required
@limiter.limit("60 per minute")
def get_parishes_by_state(state_id):
    """API endpoint para obtener parroquias filtradas por estado."""
    try:
        parishes = Parish.query.join(Municipality).filter(
            Municipality.state_id == state_id
        ).order_by(Parish.name, Parish.id).all()
        
        parishes_data = [{'id': parish.id, 'name': parish.name} for parish in parishes]
        return jsonify({'parishes': parishes_data})
    except Exception as e:
        current_app.logger.error("Error en get_parishes_by_state", exc_info=True)
        return jsonify({'parishes': []}), 500


@institutions_bp.route('/api/states', methods=['GET'])
@login_required
@limiter.limit("60 per minute")
def get_states_api():
    try:
        states = State.query.order_by(State.name).all()
        return jsonify([{'id': s.id, 'name': s.name} for s in states])
    except Exception as e:
        current_app.logger.error("Error en get_states_api", exc_info=True)
        return jsonify({'error': 'Error al obtener los estados'}), 500


@institutions_bp.route('/api/cities', methods=['GET'])
@login_required
@limiter.limit("60 per minute")
def get_cities_api():
    try:
        parish_id = request.args.get('parish_id', type=int)
        if parish_id:
            from app.models.location_model import Location
            locations = Location.query.filter_by(parish_id=parish_id).all()
            city_ids = [loc.city_id for loc in locations]
            cities = City.query.filter(City.id.in_(city_ids)).order_by(City.name).all()
            return jsonify([{'id': c.id, 'name': c.name} for c in cities])
        else:
            return jsonify([])
    except Exception as e:
        current_app.logger.error("Error en get_cities_api", exc_info=True)
        return jsonify({'error': 'Error al obtener las ciudades'}), 500


@institutions_bp.route('/api/municipalities/<int:state_id>', methods=['GET'])
@login_required
@limiter.limit("60 per minute")
def get_municipalities_api(state_id):
    try:
        municipalities = Municipality.query.filter_by(state_id=state_id).order_by(Municipality.name).all()
        return jsonify([{'id': m.id, 'name': m.name} for m in municipalities])
    except Exception as e:
        current_app.logger.error("Error en get_municipalities_api", exc_info=True)
        return jsonify({'error': 'Error al obtener los municipios'}), 500


@institutions_bp.route('/api/parishes/<int:municipality_id>', methods=['GET'])
@login_required
@limiter.limit("60 per minute")
def get_parishes_api(municipality_id):
    try:
        parishes = Parish.query.filter_by(municipality_id=municipality_id).order_by(Parish.name).all()
        return jsonify([{'id': p.id, 'name': p.name} for p in parishes])
    except Exception as e:
        current_app.logger.error("Error en get_parishes_api", exc_info=True)
        return jsonify({'error': 'Error al obtener las parroquias'}), 500


@institutions_bp.route('/<int:institution_id>/users/invite', methods=['GET', 'POST'])
@login_required
@role_required('applicant')
@check_permissions('view_my_institution')
@institution_active_required
@limiter.limit("10 per minute", methods=["POST"], key_func=lambda: str(current_user.id))
@limiter.limit("30 per hour", methods=["POST"], key_func=lambda: str(current_user.id))
def invite_institution_collaborator(institution_id):
    institution = get_institution_by_id(institution_id)
    if not institution:
        abort(404)

    staff_members = current_user.person.institutional_staff if current_user.person else []
    if not any(staff.institution_id == institution_id for staff in staff_members):
        abort(403)

    # Cargos institucionales / escolares (POS-001 a POS-005)
    school_position_codes = ['POS-001', 'POS-002', 'POS-003', 'POS-004', 'POS-005']
    positions = Position.query.filter(
        Position.position_code.in_(school_position_codes)
    ).order_by(Position.name).all()
    form = InstitutionInvitationForm(positions=positions)

    if request.method == 'POST':
        is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.is_json

        # Validación de formulario (CSRF + formato email + formato cédula)
        if not form.validate_on_submit():
            errors = {field: errs for field, errs in form.errors.items()}
            first_error = next(
                (errs[0] for errs in errors.values() if errs), 'Datos de invitación inválidos.'
            )
            if is_ajax:
                return jsonify({'success': False, 'message': first_error, 'errors': errors}), 400
            for field_errors in errors.values():
                for err in field_errors:
                    flash(err, 'danger')
            return render_template('institutions/invite.html',
                                   institution=institution,
                                   positions=positions,
                                   form=form)

        try:
            create_institution_invitation(
                institution_id=institution_id,
                invited_by_user=current_user,
                email=form.email.data,
                identification_number=form.identification_number.data,
                position_id=form.position_id.data
            )

            BinnacleService.create_log_entry(
                module=AuditModule.INSTITUTIONS.value,
                action_type=AuditAction.INVITACION_COLABORADOR.value,
                description=f"Invitación de colaborador emitida para el correo {form.email.data} con cargo ID {form.position_id.data} en plantel ID {institution_id}",
                status=AuditStatus.COMPLETADO.value
            )

            msg = 'La invitación fue enviada correctamente. En caso de no ver el correo, por favor revise su carpeta de Spam o correo no deseado.'
            if is_ajax:
                return jsonify({'success': True, 'message': msg}), 200
            flash(msg, 'success')
            return redirect(url_for('institutions.view_institution_users', institution_id=institution_id))
        except (PermissionError, ValueError, RuntimeError) as error:
            db.session.rollback()
            msg = str(error)
            if is_ajax:
                return jsonify({'success': False, 'message': msg}), 400
            flash(msg, 'danger')
        except Exception:
            db.session.rollback()
            current_app.logger.error("Error en invite_institution_collaborator", exc_info=True)
            msg = 'Error al enviar la invitación. Por favor, intenta nuevamente.'
            if is_ajax:
                return jsonify({'success': False, 'message': msg}), 500
            flash(msg, 'danger')

    return render_template('institutions/invite.html', institution=institution, positions=positions, form=form)


@institutions_bp.route('/api/validate-identification', methods=['GET'])
@login_required
@role_required('applicant', 'state_admin', 'super_admin')
@limiter.limit("20 per minute", key_func=lambda: str(current_user.id))
def validate_identification():
    """API endpoint para validar si una cédula ya está registrada con un usuario activo."""
    try:
        identification_number = request.args.get('identification_number', '').strip()

        if not identification_number:
            return jsonify({'exists': False, 'message': 'Cédula no proporcionada'}), 400

        from app.models.person_model import Person
        existing_person = Person.query.filter_by(identification_number=identification_number).first()

        # Marcamos como existente si ya tiene cuenta de usuario o registro pendiente (STAT-004)
        if existing_person and existing_person.user:
            return jsonify({
                'exists': True,
                'message': 'Esta cédula ya está registrada con un usuario en el sistema'
            })
        if existing_person and has_pending_registration(existing_person):
            return jsonify({
                'exists': True,
                'message': 'Esta cédula ya tiene un registro pendiente de aprobación en el sistema'
            })
        return jsonify({'exists': False, 'message': 'Cédula disponible'})

    except Exception as e:
        current_app.logger.error("Error en validate_identification", exc_info=True)
        return jsonify({'exists': False, 'message': 'Error al validar cédula'}), 500


@institutions_bp.route('/api/validate-email', methods=['GET'])
@login_required
@role_required('applicant', 'state_admin', 'super_admin')
@limiter.limit("20 per minute", key_func=lambda: str(current_user.id))
def validate_email():
    """API endpoint para validar si un correo electrónico es válido y está disponible."""
    try:
        email = request.args.get('email', '').strip().lower()

        if not email:
            return jsonify({'exists': False, 'valid': False, 'message': 'Correo no proporcionado'}), 400

        if not EMAIL_REGEX.match(email):
            return jsonify({
                'exists': False,
                'valid': False,
                'message': 'El formato del correo electrónico no es válido'
            })

        from sqlalchemy import func
        from app.models.person_model import Person

        existing_person = Person.query.filter(func.lower(Person.email) == email).first()
        if existing_person and existing_person.user:
            return jsonify({
                'exists': True,
                'valid': False,
                'message': 'Este correo ya tiene un usuario registrado en el sistema'
            })
        if existing_person and has_pending_registration(existing_person):
            return jsonify({
                'exists': True,
                'valid': False,
                'message': 'Este correo ya tiene un registro pendiente de aprobación en el sistema'
            })

        domain_exists = has_valid_email_domain(email)
        if domain_exists is False:
            return jsonify({
                'exists': False,
                'valid': False,
                'message': 'El dominio del correo no existe o no tiene un registro MX válido'
            })

        return jsonify({
            'exists': False,
            'valid': True,
            'message': 'Correo disponible y con dominio válido'
        })

    except Exception as e:
        current_app.logger.error("Error en validate_email", exc_info=True)
        return jsonify({'exists': False, 'valid': False, 'message': 'Error al validar correo'}), 500