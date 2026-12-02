"""
Fuente única de verdad para el mapeo de nombres legibles de roles en SAGES.
"""

from typing import Dict, Optional

ROLE_DISPLAY_MAP: Dict[str, str] = {
    'super_admin': 'Super Administrador',
    'state_admin': 'Administrador Estadal',
    'applicant': 'Solicitante',
}

ROLE_PROFILE_DISPLAY_MAP: Dict[str, str] = {
    **ROLE_DISPLAY_MAP,
    'director': 'Director / Solicitante',
    'directora': 'Directora / Solicitante',
}


def get_role_display_name(
    role_name: Optional[str],
    fallback: Optional[str] = None,
    *,
    empty_label: str = 'Usuario',
    include_legacy_titles: bool = False,
    extra_labels: Optional[Dict[str, str]] = None,
) -> str:
    """
    Traduce una clave interna de rol a su etiqueta institucional legible.
    """
    if not role_name:
        return empty_label
    key = str(role_name).strip().lower()
    if extra_labels and key in extra_labels:
        return extra_labels[key]
    mapping = ROLE_PROFILE_DISPLAY_MAP if include_legacy_titles else ROLE_DISPLAY_MAP
    if key in mapping:
        return mapping[key]
    if fallback is not None:
        return fallback
    return str(role_name)
