from datetime import datetime, timezone
from types import SimpleNamespace
from flask import jsonify, request, render_template, session, current_app
from flask_login import login_required, current_user
from flask_limiter.errors import RateLimitExceeded
from app.extensions import db, limiter
from app.models.notification_model import Notification
from app.notifications import notifications_bp
from app.auth.routes import is_safe_url


@notifications_bp.errorhandler(RateLimitExceeded)
def handle_notifications_rate_limit(e):
    """
    Retorna JSON HTTP 429 en endpoints API (/notifications/api/*) o peticiones AJAX/JSON,
    y renderiza la vista HTML de historial con aviso controlado (HTTP 429) en vistas de
    navegador sin bucle de redirección ni consultas adicionales a base de datos.
    """
    msg = "Demasiadas solicitudes de notificaciones. Espere un minuto."
    wants_json = (
        '/api/' in request.path
        or request.is_json
        or request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or (request.accept_mimetypes.accept_json and not request.accept_mimetypes.accept_html)
    )
    if wants_json:
        return jsonify({
            "success": False,
            "error": msg,
            "message": msg
        }), 429

    back_url = session.get('notif_return_url')
    if back_url and not is_safe_url(back_url):
        session.pop('notif_return_url', None)
        back_url = None

    current_filter = request.args.get('filter', 'all')
    if current_filter not in {'all', 'unread', 'critical'}:
        current_filter = 'all'

    empty_pagination = SimpleNamespace(items=[], pages=0, page=1)
    return render_template(
        'notifications/index.html',
        pagination=empty_pagination,
        current_filter=current_filter,
        back_url=back_url,
        rate_limit_message=msg
    ), 429

@notifications_bp.route('/api/unread-count', methods=['GET'])
@login_required
@limiter.limit("60 per minute", key_func=lambda: str(current_user.id))
def api_unread_count():
    count = Notification.query.filter_by(user_id=current_user.id, is_read=False).count()
    return jsonify({"unread_count": count})

@notifications_bp.route('/api/dropdown', methods=['GET'])
@login_required
@limiter.limit("60 per minute", key_func=lambda: str(current_user.id))
def api_dropdown():
    limit = min(max(1, request.args.get('limit', 3, type=int)), 50)
    notifications = Notification.query.filter_by(
        user_id=current_user.id
    ).order_by(Notification.created_at.desc()).limit(limit).all()
    
    data = []
    for notif in notifications:
        data.append({
            "id": notif.id,
            "title": notif.title,
            "message": notif.message,
            "type": notif.type,
            "is_read": notif.is_read,
            "created_at": notif.created_at.isoformat(),
            "redirect_url": notif.redirect_url,
            "action_text": notif.action_text,
            "extra_data": notif.extra_data
        })
    return jsonify({"notifications": data})

@notifications_bp.route('/api/<int:id>/read', methods=['POST'])
@login_required
@limiter.limit("30 per minute", methods=["POST"], key_func=lambda: str(current_user.id))
def api_mark_read(id):
    # Anti-IDOR: isolation by current_user.id
    notification = Notification.query.filter_by(id=id, user_id=current_user.id).first()
    if not notification:
        return jsonify({"success": False, "message": "Notificación no encontrada."}), 404

    if not notification.is_read:
        try:
            notification.is_read = True
            notification.read_at = datetime.now(timezone.utc)
            db.session.commit()
        except Exception:
            db.session.rollback()
            current_app.logger.error("[ERROR api_mark_read]", exc_info=True)
            return jsonify({"success": False, "message": "Error al marcar la notificación como leída."}), 500

    unread_count = Notification.query.filter_by(user_id=current_user.id, is_read=False).count()
    return jsonify({"success": True, "unread_count": unread_count})

@notifications_bp.route('/api/mark-all-read', methods=['POST'])
@login_required
@limiter.limit("10 per minute", methods=["POST"], key_func=lambda: str(current_user.id))
def api_mark_all_read():
    now = datetime.now(timezone.utc)

    try:
        Notification.query.filter_by(user_id=current_user.id, is_read=False).update(
            {Notification.is_read: True, Notification.read_at: now},
            synchronize_session=False
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.error("[ERROR api_mark_all_read]", exc_info=True)
        return jsonify({"success": False, "message": "Error al marcar las notificaciones como leídas."}), 500

    return jsonify({"success": True, "unread_count": 0})

@notifications_bp.route('/history', methods=['GET'])
@login_required
@limiter.limit("60 per minute", key_func=lambda: str(current_user.id))
def history():
    page = max(1, request.args.get('page', 1, type=int))
    filter_type = request.args.get('filter', 'all')
    if filter_type not in {'all', 'unread', 'critical'}:
        filter_type = 'all'
    
    # Store the actual referrer if it's outside the notifications module and is same-origin
    ref = request.referrer
    if ref and '/notifications/history' not in ref and is_safe_url(ref):
        session['notif_return_url'] = ref

    back_url = session.get('notif_return_url')
    if back_url and not is_safe_url(back_url):
        session.pop('notif_return_url', None)
        back_url = None
    
    query = Notification.query.filter_by(user_id=current_user.id)
    
    if filter_type == 'unread':
        query = query.filter_by(is_read=False)
    elif filter_type == 'critical':
        query = query.filter(Notification.type.in_(['WARNING', 'DANGER']))
        
    pagination = query.order_by(Notification.created_at.desc()).paginate(
        page=page, per_page=10, error_out=False
    )
    
    return render_template('notifications/index.html', pagination=pagination, current_filter=filter_type, back_url=back_url)
