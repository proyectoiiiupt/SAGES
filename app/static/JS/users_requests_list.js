/**
 * Lógica interactiva de Bandeja de Solicitudes Pendientes de Usuarios (users/requests_list.html).
 */
document.addEventListener("DOMContentLoaded", function () {
    const botonesAprobar = document.querySelectorAll('.btn-approve-req');
    botonesAprobar.forEach(btn => {
        const requestId = btn.getAttribute('data-request-id');
        if (requestId && localStorage.getItem(`evidencia_vista_${requestId}`) === 'true') {
            desbloquearBotones(requestId, true);
        }
    });
});

// Delegación de eventos para evitar inline onclick (endurecimiento CSP)
document.addEventListener('click', function (e) {
    const viewBtn = e.target.closest('.btn-view-evidence');
    if (viewBtn) {
        const reqId = viewBtn.getAttribute('data-request-id');
        if (reqId) abrirModalEvidencia(reqId);
        return;
    }

    const approveBtn = e.target.closest('.btn-approve-req');
    if (approveBtn && !approveBtn.disabled) {
        const reqId = approveBtn.getAttribute('data-request-id');
        if (reqId) confirmarAprobacion(reqId);
        return;
    }

    const rejectBtn = e.target.closest('.btn-reject-req');
    if (rejectBtn && !rejectBtn.disabled) {
        const reqId = rejectBtn.getAttribute('data-request-id');
        if (reqId) confirmarRechazo(reqId);
        return;
    }

    const pageBtn = e.target.closest('[data-page]');
    if (pageBtn && !pageBtn.disabled) {
        const page = pageBtn.getAttribute('data-page');
        if (page && typeof window.goToPage === 'function') {
            window.goToPage(page);
        }
    }
});

function abrirModalEvidencia(requestId) {
    Swal.fire({
        title: 'Cargando documento...',
        didOpen: () => { Swal.showLoading(); },
        allowOutsideClick: false
    });

    fetch(`/users/requests/${requestId}/evidence`)
        .then(response => response.json())
        .then(data => {
            if (data.status === 'success') {
                const contenidoHtml = data.file_type === 'pdf'
                    ? `<iframe src="${data.file_url}" width="100%" height="400px" style="border: none;"></iframe>`
                    : `<img src="${data.file_url}" style="max-width: 100%; max-height: 400px; border-radius: 5px;" alt="Evidencia">`;

                Swal.fire({
                    title: 'Vista Previa del Documento',
                    html: contenidoHtml,
                    width: '800px',
                    showCloseButton: true,
                    confirmButtonText: 'Cerrar y Habilitar Acciones',
                    confirmButtonColor: '#0f766e'
                }).then(() => desbloquearBotones(requestId, false));
            } else {
                Swal.fire('Error', data.message, 'error');
            }
        })
        .catch(() => Swal.fire('Error', 'No se pudo conectar con el servidor.', 'error'));
}

function desbloquearBotones(requestId, cargaSilenciosa = false) {
    const btnAprobar = document.getElementById(`btn-aprobar-${requestId}`);
    const btnRechazar = document.getElementById(`btn-rechazar-${requestId}`);

    if (btnAprobar && btnRechazar) {
        btnAprobar.disabled = false;
        btnAprobar.classList.add('unlocked');

        btnRechazar.disabled = false;
        btnRechazar.classList.add('unlocked');

        if (!cargaSilenciosa && !localStorage.getItem(`evidencia_vista_${requestId}`)) {
            Swal.fire({
                toast: true, position: 'top-end', icon: 'info',
                title: 'Opciones de aprobación y rechazo habilitadas',
                showConfirmButton: false, timer: 3000
            });
        }

        localStorage.setItem(`evidencia_vista_${requestId}`, 'true');
    }
}

function confirmarAprobacion(requestId) {
    const csrfToken = document.querySelector('meta[name="csrf-token"]')?.getAttribute('content');

    Swal.fire({
        title: '¿Aprobar solicitud?',
        text: 'Se generará el token y enlace de activación para el usuario.',
        icon: 'question',
        showCancelButton: true,
        confirmButtonColor: '#10b981',
        cancelButtonColor: '#64748b',
        confirmButtonText: 'Sí, aprobar',
        cancelButtonText: 'Cancelar',
        showLoaderOnConfirm: true,
        preConfirm: () => {
            return fetch(`/users/requests/${requestId}/approve`, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': csrfToken
                }
            })
                .then(res => {
                    if (!res.ok) {
                        return res.json().then(err => {
                            throw new Error(err.message || err.error || 'Demasiadas solicitudes o error en el servidor.');
                        });
                    }
                    return res.json();
                })
                .catch(error => {
                    Swal.showValidationMessage(`Error: ${error.message}`);
                });
        },
        allowOutsideClick: () => !Swal.isLoading()
    }).then((result) => {
        if (result.isConfirmed && result.value && result.value.status === 'success') {
            localStorage.removeItem(`evidencia_vista_${requestId}`);
            Swal.fire({
                title: '¡Aprobado!',
                text: result.value.message,
                icon: 'success',
                confirmButtonColor: '#10b981',
                timer: 3500,
                timerProgressBar: true
            }).then(() => {
                location.reload();
            });
        }
    });
}

function confirmarRechazo(requestId) {
    const csrfToken = document.querySelector('meta[name="csrf-token"]')?.getAttribute('content');

    Swal.fire({
        title: 'Rechazar Solicitud de Registro',
        text: 'Indique detalladamente el motivo del rechazo. Esta explicación será enviada por correo electrónico al solicitante para que pueda subsanarla.',
        input: 'textarea',
        inputLabel: 'Motivo del Rechazo (Mínimo 20 caracteres)',
        inputPlaceholder: 'Ej: La constancia de designación está ilegible / El código de plantel no coincide con el registro...',
        inputAttributes: {
            'aria-label': 'Motivo del rechazo',
            'maxlength': '500',
            'rows': '4'
        },
        icon: 'warning',
        showCancelButton: true,
        confirmButtonColor: '#ef4444',
        cancelButtonColor: '#64748b',
        confirmButtonText: 'Confirmar Rechazo',
        cancelButtonText: 'Cancelar',
        showLoaderOnConfirm: true,
        didOpen: () => {
            const textarea = Swal.getInput();
            if (textarea) {
                const counter = document.createElement('div');
                counter.id = 'swal-char-counter';
                counter.style.cssText = 'text-align: right; font-size: 12px; color: #64748b; margin-top: 6px; width: 100%;';
                counter.innerHTML = '<span id="char-current" style="color: #ef4444; font-weight: 600;">0</span> / 500 <span style="font-size: 11px; color: #94a3b8;">(mínimo 20 caracteres)</span>';
                textarea.parentNode.insertBefore(counter, textarea.nextSibling);

                textarea.addEventListener('input', function () {
                    const len = this.value.trim().length;
                    const charSpan = document.getElementById('char-current');
                    if (charSpan) {
                        charSpan.textContent = len;
                        charSpan.style.color = len >= 20 ? '#10b981' : '#ef4444';
                    }
                });
            }
        },
        inputValidator: (value) => {
            const trimmed = (value || '').trim();
            if (!trimmed) {
                return 'Debe ingresar el motivo del rechazo.';
            }
            if (trimmed.length < 20) {
                return `El motivo debe contener al menos 20 caracteres explicativos (actualmente tiene ${trimmed.length}).`;
            }
            if (trimmed.length > 500) {
                return 'El motivo no puede exceder los 500 caracteres.';
            }
        },
        preConfirm: (reason) => {
            return fetch(`/users/requests/${requestId}/reject`, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': csrfToken
                },
                body: JSON.stringify({ reason: reason.trim() })
            })
                .then(res => {
                    if (!res.ok) {
                        return res.json().then(data => {
                            throw new Error(data.message || 'Error al procesar el rechazo.');
                        });
                    }
                    return res.json();
                })
                .catch(error => {
                    Swal.showValidationMessage(error.message || 'No se pudo conectar con el servidor.');
                });
        },
        allowOutsideClick: () => !Swal.isLoading()
    }).then((result) => {
        if (result.isConfirmed && result.value && result.value.status === 'success') {
            localStorage.removeItem(`evidencia_vista_${requestId}`);
            Swal.fire({
                title: '¡Solicitud Rechazada!',
                text: result.value.message || 'La solicitud ha sido rechazada y se notificó al postulante.',
                icon: 'success',
                confirmButtonColor: '#0ea5e9'
            }).then(() => {
                location.reload();
            });
        }
    });
}
