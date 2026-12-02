"""
Validadores y coerciones compartidas para formularios WTForms de SAGES.
"""

import importlib
from wtforms.validators import ValidationError


def safe_int_coerce(value):
    """Convierte de forma segura un valor a entero, retornando None si no es válido."""
    try:
        return int(value)
    except (ValueError, TypeError):
        return None


def validate_fk_exists(model_name: str, field_name: str = 'id'):
    """
    Comprueba si el valor ingresado existe como llave foránea (Foreign Key) en la BD.

    Args:
        model_name (str): Nombre del modelo SQLAlchemy a consultar.
        field_name (str): Nombre de la columna en el modelo (por defecto 'id').

    Returns:
        Callable: Función de validación para WTForms.

    Raises:
        ValidationError: Si el valor no existe en la tabla o el modelo no es válido.
    """
    def _validator(form, field):
        value = field.data
        if not value:
            return

        from flask import g
        from app.extensions import db
        from sqlalchemy import select

        cache_key = f'fk_{model_name}_{field_name}_{value}'
        if hasattr(g, cache_key):
            if not getattr(g, cache_key):
                raise ValidationError(
                    f'El valor seleccionado para "{field.label.text}" no es válido o no existe en el sistema.'
                )
            return

        try:
            models = importlib.import_module('app.models')
            model_class = getattr(models, model_name)
        except (ImportError, AttributeError):
            raise ValidationError('Error de validación: La opción seleccionada no es válida.')

        exists = db.session.execute(
            select(model_class).filter(getattr(model_class, field_name) == value)
        ).scalar() is not None

        setattr(g, cache_key, exists)
        if not exists:
            raise ValidationError(
                f'El valor seleccionado para "{field.label.text}" no es válido o no existe en el sistema.'
            )

    return _validator
