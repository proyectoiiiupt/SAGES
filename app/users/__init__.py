"""
Módulo de Gestión de Usuarios
Gestiona el listado, consulta de detalle, edición, registro administrativo,
aprobación/rechazo de solicitudes y auditoría de perfiles.
"""
from flask import Blueprint

users_bp = Blueprint('users', __name__)

from app.users import routes
