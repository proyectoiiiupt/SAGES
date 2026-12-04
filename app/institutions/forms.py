"""
Formularios WTForms para el módulo de instituciones
Proporciona formularios separados y validación de seguridad por rol:
- InstitutionApplicantEditForm: teléfono y dirección para applicants (plantel activo).
- InstitutionStateAdminEditForm: datos generales, clasificación MPPE (incluyendo niveles educativos),
  y ubicación (municipio y parroquia) restringida a su estado asignado (state_id y plantel_code bloqueados).
- InstitutionSuperAdminEditForm: edición completa, permitiendo modificar state_id y desbloquear plantel_code.
"""
import re
from flask import request, has_request_context
from flask_wtf import FlaskForm
from wtforms import StringField, SelectField, TextAreaField, SelectMultipleField
from wtforms.validators import DataRequired, Length, Regexp, Optional, ValidationError

_PHONE_RE = re.compile(r'^\d{11}$')


def validate_venezuelan_phone(optional: bool = True):
    """Valida formato de número telefónico institucional (11 dígitos numéricos exactos)."""
    def _validator(form, field):
        value = (field.data or '').strip()
        if not value:
            if optional:
                return
            raise ValidationError(f'"{field.label.text}" es obligatorio.')
        if not _PHONE_RE.match(value):
            raise ValidationError(
                f'"{field.label.text}" debe contener exactamente 11 dígitos numéricos (Ej: 02121234567).'
            )
    return _validator


class InstitutionApplicantEditForm(FlaskForm):
    """
    Formulario WTForm para el rol applicant.
    Permite editar únicamente teléfono institucional y dirección detallada.
    """
    phone = StringField(
        'Teléfono Institucional',
        validators=[
            Optional(),
            Length(max=20, message='El teléfono no puede exceder 20 caracteres'),
            validate_venezuelan_phone(optional=True)
        ]
    )

    address = TextAreaField(
        'Dirección Detallada',
        validators=[
            DataRequired(message='La dirección es requerida'),
            Length(min=10, max=500, message='La dirección debe tener entre 10 y 500 caracteres')
        ]
    )


class InstitutionStateAdminEditForm(FlaskForm):
    """
    Formulario WTForm para el rol state_admin.
    Permite editar teléfono, dirección, nombre, clasificación MPPE (tipo, alcance, dependencia,
    niveles educativos) y ubicación (municipio y parroquia de su estado asignado).
    state_id y plantel_code permanecen bloqueados. Ciudad es inmutable.
    """
    phone = StringField(
        'Teléfono Institucional',
        validators=[
            Optional(),
            Length(max=20, message='El teléfono no puede exceder 20 caracteres'),
            validate_venezuelan_phone(optional=True)
        ]
    )

    address = TextAreaField(
        'Dirección Detallada',
        validators=[
            DataRequired(message='La dirección es requerida'),
            Length(min=10, max=500, message='La dirección debe tener entre 10 y 500 caracteres')
        ]
    )

    institution_name = StringField(
        'Nombre de la Institución',
        validators=[
            DataRequired(message='El nombre de la institución es requerido'),
            Length(min=3, max=200, message='El nombre debe tener entre 3 y 200 caracteres')
        ]
    )

    institution_type = SelectField(
        'Tipo de Institución',
        choices=[],
        validators=[DataRequired(message='Debe seleccionar un tipo de institución')]
    )

    institution_scope = SelectField(
        'Alcance de la Institución',
        choices=[],
        validators=[DataRequired(message='Debe seleccionar un alcance')]
    )

    institution_dependency = SelectField(
        'Dependencia',
        choices=[],
        validators=[DataRequired(message='Debe seleccionar una dependencia')]
    )

    educational_levels = SelectMultipleField(
        'Niveles Educativos',
        choices=[],
        coerce=str,
        validators=[Optional()]
    )

    municipality_id = SelectField(
        'Municipio',
        choices=[],
        validators=[DataRequired(message='Debe seleccionar un municipio')]
    )

    parish_id = SelectField(
        'Parroquia',
        choices=[],
        validators=[DataRequired(message='Debe seleccionar una parroquia')]
    )

    def __init__(self, *args, state_id=None, **kwargs):
        super(InstitutionStateAdminEditForm, self).__init__(*args, **kwargs)
        self._load_institution_types()
        self._load_institution_scopes()
        self._load_institution_dependencies()
        self._load_educational_levels()
        self._load_municipalities(state_id=state_id)
        self._load_parishes(state_id=state_id)

    def _load_institution_types(self):
        """Cargar tipos de institución desde la base de datos."""
        from app.models.institution_type_model import InstitutionType
        self.institution_type.choices = [(str(t.id), t.name) for t in InstitutionType.query.order_by(InstitutionType.name).all()]

    def _load_institution_scopes(self):
        """Cargar alcances de institución desde la base de datos."""
        from app.models.institution_scope_model import InstitutionScope
        self.institution_scope.choices = [(str(s.id), s.name) for s in InstitutionScope.query.order_by(InstitutionScope.name).all()]

    def _load_institution_dependencies(self):
        """Cargar dependencias de institución desde la base de datos."""
        from app.models.institution_dependency_model import InstitutionDependency
        self.institution_dependency.choices = [(str(d.id), d.name) for d in InstitutionDependency.query.order_by(InstitutionDependency.name).all()]

    def _load_educational_levels(self):
        """Cargar todos los niveles educativos disponibles."""
        from app.models.educational_level_model import EducationalLevel
        self.educational_levels.choices = [(str(lvl.id), lvl.name) for lvl in EducationalLevel.query.order_by(EducationalLevel.id).all()]

    def _load_municipalities(self, state_id=None):
        """Cargar municipios, opcionalmente filtrados por el estado del state_admin."""
        from app.models.municipality_model import Municipality
        if not state_id:
            self.municipality_id.choices = []
            return
        query = Municipality.query.filter_by(state_id=state_id)
        self.municipality_id.choices = [(str(m.id), m.name) for m in query.order_by(Municipality.name).all()]

    def _load_parishes(self, state_id=None):
        """Cargar parroquias, opcionalmente filtradas por el estado del state_admin."""
        from app.models.parish_model import Parish
        from app.models.municipality_model import Municipality
        if not state_id:
            self.parish_id.choices = []
            return
        query = Parish.query.join(Municipality).filter(Municipality.state_id == state_id)
        self.parish_id.choices = [(str(p.id), p.name) for p in query.order_by(Parish.name).all()]


class InstitutionSuperAdminEditForm(InstitutionStateAdminEditForm):
    """
    Formulario WTForm para el rol super_admin.
    Permite modificar todos los campos, incluyendo state_id y desbloqueo de plantel_code.
    """
    state_id = SelectField(
        'Estado',
        choices=[],
        validators=[DataRequired(message='Debe seleccionar un estado')]
    )

    plantel_code = StringField(
        'Código del Plantel (DEA)',
        filters=[lambda x: x.strip().upper() if isinstance(x, str) else x],
        validators=[
            DataRequired(message='El código del plantel es requerido'),
            Regexp(r'^[A-Z0-9\-]{4,20}$', message='Formato inválido. Debe contener entre 4 y 20 caracteres (mayúsculas, números y guiones)'),
            Length(min=4, max=20, message='El código debe tener entre 4 y 20 caracteres')
        ]
    )

    def __init__(self, *args, institution=None, **kwargs):
        # super_admin no restringe municipios ni parroquias a un estado específico.
        # Se resuelve state_id antes de super().__init__() (desde kwargs, formdata/POST,
        # o desde la institución en GET) para que la precarga de municipios y parroquias
        # consulte únicamente los registros relevantes y evitar la consulta masiva
        # innecesaria de los 335 municipios y 1.138 parroquias del país.
        resolved_state_id = kwargs.pop('state_id', None)
        if resolved_state_id is None:
            formdata = args[0] if args else kwargs.get('formdata')
            if formdata is not None and hasattr(formdata, 'get'):
                resolved_state_id = formdata.get('state_id')
            elif has_request_context() and request and request.form:
                resolved_state_id = request.form.get('state_id')

        if resolved_state_id is not None:
            try:
                resolved_state_id = int(resolved_state_id)
            except (ValueError, TypeError):
                resolved_state_id = None

        if resolved_state_id is None and institution:
            try:
                resolved_state_id = (
                    institution.parish.municipality.state_id
                    if (
                        institution.parish
                        and institution.parish.municipality
                    )
                    else None
                )
            except Exception:
                resolved_state_id = None

        self._institution = institution
        super(InstitutionSuperAdminEditForm, self).__init__(*args, state_id=resolved_state_id, **kwargs)
        self._load_states()

    def _load_states(self):
        """Cargar estados desde la base de datos."""
        from app.models.state_model import State
        self.state_id.choices = [(str(s.id), s.name) for s in State.query.order_by(State.name).all()]

    def _restrict_location_choices(self, state_id=None):
        """
        Método auxiliar para actualizar o restringir los choices de municipios y parroquias
        al state_id seleccionado si fuera necesario.
        """
        if state_id is None:
            raw_state = self.state_id.data
            if raw_state:
                try:
                    state_id = int(raw_state)
                except (ValueError, TypeError):
                    state_id = None

        if state_id is None and self._institution:
            try:
                state_id = (
                    self._institution.parish.municipality.state_id
                    if (
                        self._institution.parish
                        and self._institution.parish.municipality
                    )
                    else None
                )
            except Exception:
                state_id = None

        self._load_municipalities(state_id=state_id)
        self._load_parishes(state_id=state_id)


# Alias para retrocompatibilidad
InstitutionEditApplicantForm = InstitutionApplicantEditForm
InstitutionEditForm = InstitutionSuperAdminEditForm


# ---------------------------------------------------------------------------
# Formulario de invitación de colaborador
# ---------------------------------------------------------------------------
_EMAIL_RE = re.compile(
    r'^[A-Za-z0-9.!#$%&\'*+/=?^_`{|}~-]+'
    r'@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$'
)
_CEDULA_RE = re.compile(r'^\d{7,8}$')


class InstitutionInvitationForm(FlaskForm):
    """
    Formulario WTForm para invitar a un colaborador a la institución.
    Valida formato de correo electrónico y cédula en el backend
    antes de que el servicio procese la invitación.
    """
    email = StringField(
        'Correo Electrónico',
        validators=[
            DataRequired(message='El correo electrónico es obligatorio'),
            Length(max=100, message='El correo no puede exceder 100 caracteres'),
        ]
    )

    identification_number = StringField(
        'Cédula de Identidad',
        validators=[
            DataRequired(message='La cédula de identidad es obligatoria'),
            Length(min=7, max=8, message='La cédula debe tener entre 7 y 8 dígitos'),
        ]
    )

    position_id = SelectField(
        'Cargo',
        choices=[],
        coerce=int,
        validators=[DataRequired(message='Debe seleccionar un cargo')]
    )

    def validate_email(self, field):
        """Valida formato RFC-compatible del correo electrónico."""
        value = (field.data or '').strip().lower()
        if not _EMAIL_RE.match(value):
            raise ValidationError(
                'El formato del correo electrónico no es válido '
                '(Ej: usuario@dominio.com).'
            )

    def validate_identification_number(self, field):
        """Valida que la cédula sea numérica de 7 a 8 dígitos."""
        value = (field.data or '').strip()
        if not _CEDULA_RE.match(value):
            raise ValidationError(
                'Formato de cédula inválido. La cédula debe tener entre 7 y 8 dígitos numéricos.'
            )

    def __init__(self, *args, positions=None, **kwargs):
        super(InstitutionInvitationForm, self).__init__(*args, **kwargs)
        if positions is not None:
            self.position_id.choices = [(p.id, p.name) for p in positions]
        else:
            from app.models.position_model import Position
            self.position_id.choices = [
                (p.id, p.name) for p in Position.query.order_by(Position.name).all()
            ]
