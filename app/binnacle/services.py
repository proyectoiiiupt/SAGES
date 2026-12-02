import logging
from typing import Optional
from sqlalchemy.orm import Session
from app.extensions import db
from app.models.binnacle_model import Binnacle
from app.binnacle.types import AuditStatus, AuditModule, AuditAction
from app.binnacle.context import get_audit_context
from app.binnacle.sanitizers import sanitize_payload

logger = logging.getLogger(__name__)

class BinnacleService:
    """
    Servicio centralizado para la creación de registros de bitácora.
    Maneja tanto la inserción síncrona dentro de la transacción actual, 
    como la inserción en transacciones aisladas para fallos de seguridad.
    """

    @classmethod
    def log_security_event(
        cls, 
        action_type: str, 
        description: str, 
        module: str = AuditModule.AUTH.value,
        status: str = AuditStatus.COMPLETADO.value,
        user=None,
        user_identifier: Optional[str] = None
    ) -> None:
        """
        Registra un evento de seguridad de forma aislada.
        Crea su propia conexión a base de datos y ejecuta un commit independiente,
        para evitar que si el Request principal falla y hace rollback, se pierda el log.
        """
        context = get_audit_context()

        # Si pasan el objeto de usuario, usamos su id de forma segura sin fallar en proxies
        user_id = getattr(user, 'id', None) if user else context.get('user_id')

        # En caso de no haber ID, intentamos extraer user_identifier explícito

        try:
            # Crear una nueva sesión temporal específicamente para este log
            # Así nos independizamos de la sesión principal (db.session)
            engine = db.engine
            with Session(engine) as session:
                log = Binnacle(
                    module=module,
                    action_type=action_type,
                    description=description,
                    status=status,
                    user_id=user_id,
                    user_identifier=user_identifier,
                    ip_address=context['ip_address'],
                    user_agent=context['user_agent'],
                    session_id=context['session_id']
                )
                session.add(log)
                session.commit()
        except Exception as e:
            logger.error(f"Fallo crítico al escribir en la bitácora de seguridad: {str(e)}")

    @classmethod
    def create_log_entry(
        cls,
        module: str,
        action_type: str,
        description: str,
        status: str = AuditStatus.COMPLETADO.value,
        target_table: Optional[str] = None,
        record_id: Optional[int] = None,
        old_values: Optional[dict] = None,
        new_values: Optional[dict] = None,
        user_identifier: Optional[str] = None,
        session_instance: Optional[Session] = None,
        user_id: Optional[int] = -1,
        commit: bool = True
    ) -> Optional[Binnacle]:
        """
        Crea un registro de auditoría en sages.binnacle.

        Contrato transaccional:
        - Si se pasa ``session_instance`` (recomendado dentro de servicios de negocio y
          obligatorio en ``before_flush_listener``): solo agrega el registro con
          ``session_instance.add(log)`` sin ejecutar ``commit()`` ni ``rollback()``,
          preservando la atomicidad de la transacción del llamador.
        - Si ``session_instance`` es ``None`` y ``commit=False``: agrega el registro a
          ``db.session`` sin confirmar, delegando el ``commit()`` al llamador.
        - Si ``session_instance`` es ``None`` y ``commit=True`` (comportamiento por defecto
          para retrocompatibilidad con endpoints de lectura/exportación y llamadas post-commit):
          ejecuta ``db.session.add(log)`` y ``db.session.commit()`` (con ``rollback()`` si
          falla). Evite usar este modo cuando existan cambios de negocio pendientes sin
          confirmar en ``db.session``; en ese caso pase ``session_instance=db.session`` o
          ``commit=False``.
        """
        context = get_audit_context()

        safe_old = sanitize_payload(old_values) if old_values else None
        safe_new = sanitize_payload(new_values) if new_values else None

        if user_id != -1:
            actual_user_id = user_id
        elif user_identifier == 'SISTEMA':
            actual_user_id = None
        else:
            actual_user_id = context['user_id']

        log = Binnacle(
            module=module,
            action_type=action_type,
            description=description,
            status=status,
            target_table=target_table,
            record_id=record_id,
            old_values=safe_old,
            new_values=safe_new,
            user_id=actual_user_id,
            user_identifier=user_identifier,
            ip_address=context['ip_address'],
            user_agent=context['user_agent'],
            session_id=context['session_id']
        )

        # Si nos proveen una sesión explícita (ej. desde el before_flush listener o servicio atómico)
        if session_instance is not None:
            session_instance.add(log)
        elif not commit:
            db.session.add(log)
        else:
            try:
                db.session.add(log)
                db.session.commit()
            except Exception as e:
                db.session.rollback()
                logger.error(f"Error registrando entrada en bitácora: {str(e)}")

        return log
