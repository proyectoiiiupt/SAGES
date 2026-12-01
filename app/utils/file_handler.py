"""
app/utils/file_handler.py
--------------------------
Utilidad centralizada y segura para gestionar la subida de archivos
(comprobantes de vinculación institucional).

Seguridad implementada:
  1. Lista blanca de MIME types reales (lee bytes de cabecera del archivo).
  2. Re-validación de peso máximo en el backend (máx. 2MB por comprobante).
  3. Renombrado UUID para evitar colisiones y ataques de directory traversal.
  4. secure_filename de werkzeug para limpiar el nombre original.

Retorna un dict con los datos listos para insertar en StaffEvidence.
"""

import os
import uuid
from datetime import datetime, timezone
from flask import current_app
from werkzeug.utils import secure_filename

# Lista blanca: bytes de cabecera -> extensión esperada
ALLOWED_MIME_TYPES: dict = {
    b'%PDF':        'pdf',
    b'\xff\xd8\xff': 'jpg',    # JPEG/JPG
    b'\x89PNG':     'png',
}

MAX_EVIDENCE_SIZE = 2 * 1024 * 1024   # 2 MB


class FileValidationError(ValueError):
    """Error de validación de archivo subido por el usuario."""
    pass


def _ensure_within_directory(base_dir: str, target_path: str) -> str:
    """
    Verifica mediante realpath y commonpath que target_path permanezca
    estrictamente contenido dentro de base_dir.
    """
    real_base = os.path.realpath(base_dir)
    real_target = os.path.realpath(target_path)
    try:
        common = os.path.commonpath([real_base, real_target])
    except ValueError:
        raise FileValidationError('Ruta de almacenamiento no permitida.')
    if common != real_base:
        raise FileValidationError('Ruta de almacenamiento no permitida.')
    return real_target


def _detect_mime(file_obj) -> str:
    """
    Lee los primeros 4 bytes del archivo para determinar su tipo real.
    Retorna la extensión limpia ('pdf', 'jpg', 'png').
    Lanza FileValidationError si el tipo no está en la lista blanca.
    """
    header = file_obj.read(4)
    file_obj.seek(0)  # rebobinar para que el .save() funcione después

    for signature, ext in ALLOWED_MIME_TYPES.items():
        if header.startswith(signature):
            return ext

    raise FileValidationError(
        'Formato de archivo no permitido. Solo se aceptan: PDF, JPG y PNG.'
    )


def save_evidence_file(
    file_obj,
    sub_folder: str = '',
    custom_name: str = None,
    max_size: int | None = None,
) -> dict:
    """
    Valida y guarda de forma segura un archivo.

    Args:
        file_obj: Objeto FileStorage de Flask.
        sub_folder: Subcarpeta opcional dentro de UPLOAD_FOLDER donde se guardará el archivo.
        custom_name: Nombre base opcional (sin extensión) para el archivo. Si no se provee, se genera uno aleatorio.
        max_size: Tamaño máximo opcional en bytes para el archivo.

    Returns:
        dict con claves: file_name, file_path, format, file_weight.

    Raises:
        FileValidationError: si el archivo no cumple los requisitos.
    """
    if not file_obj or not file_obj.filename:
        raise FileValidationError('No se recibió ningún archivo.')

    # 1. Validar peso
    file_obj.seek(0, os.SEEK_END)
    file_size = file_obj.tell()
    file_obj.seek(0)

    config_max = current_app.config.get('MAX_CONTENT_LENGTH')
    if max_size is not None:
        effective_max_size = (
            min(max_size, config_max)
            if isinstance(config_max, int) and not isinstance(config_max, bool) and config_max > 0
            else max_size
        )
    elif isinstance(config_max, int) and not isinstance(config_max, bool) and config_max > 0:
        effective_max_size = config_max
    else:
        effective_max_size = MAX_EVIDENCE_SIZE

    if file_size > effective_max_size:
        raise FileValidationError(
            f'El archivo supera el tamaño máximo permitido de '
            f'{effective_max_size / 1024 / 1024:.1f}MB ({file_size / 1024 / 1024:.1f}MB recibidos).'
        )

    # 2. Detectar MIME type real (basado en bytes, no en extensión)
    extension = _detect_mime(file_obj)

    # 3. Generar nombre único y seguro
    if custom_name is not None:
        raw_custom = str(custom_name).strip()
        if not raw_custom or '/' in raw_custom or '\\' in raw_custom or '..' in raw_custom:
            raise FileValidationError('Nombre de archivo inválido.')
        clean_custom = secure_filename(raw_custom)
        if not clean_custom or clean_custom in ('.', '..'):
            raise FileValidationError('Nombre de archivo inválido.')
        safe_name = f'{clean_custom}.{extension}'
    else:
        unique_id = uuid.uuid4().hex[:12]
        timestamp = datetime.now(timezone.utc).strftime('%Y%m')
        safe_name = f'evidencia_{unique_id}_{timestamp}.{extension}'

    clean_sub_folder = ''
    if sub_folder:
        raw_sub = str(sub_folder).strip()
        if raw_sub.startswith(('/', '\\')) or ':' in raw_sub:
            raise FileValidationError('Ruta de almacenamiento no permitida.')
        parts = [p for p in raw_sub.replace('\\', '/').split('/') if p]
        if not parts or any(p in ('.', '..') for p in parts):
            raise FileValidationError('Ruta de almacenamiento no permitida.')
        clean_parts = [secure_filename(p) for p in parts]
        if any(not p or p in ('.', '..') for p in clean_parts):
            raise FileValidationError('Ruta de almacenamiento no permitida.')
        clean_sub_folder = '/'.join(clean_parts)

    # 4. Guardar en disco
    base_upload_folder = current_app.config.get('UPLOAD_FOLDER')
    local_base = os.path.abspath(os.path.join(current_app.root_path, '..', 'uploads'))

    active_base = None
    upload_folder = None
    if base_upload_folder:
        target = os.path.join(base_upload_folder, *clean_sub_folder.split('/')) if clean_sub_folder else base_upload_folder
        _ensure_within_directory(base_upload_folder, target)
        try:
            os.makedirs(target, exist_ok=True)
            active_base = base_upload_folder
            upload_folder = target
        except (OSError, PermissionError):
            pass

    if not upload_folder:
        target = os.path.join(local_base, *clean_sub_folder.split('/')) if clean_sub_folder else local_base
        _ensure_within_directory(local_base, target)
        os.makedirs(target, exist_ok=True)
        active_base = local_base
        upload_folder = target

    save_path = os.path.join(upload_folder, safe_name)
    real_upload_folder = os.path.realpath(upload_folder)
    real_save_path = _ensure_within_directory(active_base, save_path)
    real_save_in_dir = _ensure_within_directory(real_upload_folder, save_path)
    if real_save_in_dir == real_upload_folder:
        raise FileValidationError('Nombre de archivo inválido.')

    file_obj.save(real_save_path)

    # CREAR LA RUTA RELATIVA PARA LA BASE DE DATOS
    # Usamos posixpath/replace para asegurar barras normales (/) sin importar el SO
    ruta_relativa = f"{clean_sub_folder}/{safe_name}" if clean_sub_folder else safe_name

    return {
        'file_name':   safe_name,
        'file_path':   ruta_relativa,
        'format':      extension.upper(),
        'file_weight': file_size,
    }
