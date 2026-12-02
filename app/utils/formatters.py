"""
Formateadores compartidos de presentación (cédulas/RIF y teléfonos venezolanos).
"""

from typing import Optional


def format_identification(id_type: Optional[str], id_number: Optional[str]) -> str:
    """
    Formatea cédulas y documentos venezolanos: V-12.345.678 o E-1.234.567.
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


def format_venezuelan_phone(phone_str: Optional[str]) -> str:
    """
    Formatea teléfonos venezolanos en formato (0414)-1234567.
    """
    if not phone_str or str(phone_str).strip() in ('', 'N/A', 'None'):
        return 'N/A'
    clean_phone = ''.join(filter(str.isdigit, str(phone_str)))
    if len(clean_phone) >= 10:
        return f"({clean_phone[:4]})-{clean_phone[4:]}"
    return str(phone_str)
