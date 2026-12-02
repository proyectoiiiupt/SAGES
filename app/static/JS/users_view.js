/**
 * Lógica de Consulta de Información de Usuario (users/view_user.html).
 */
function showTab(tabId) {
    document.querySelectorAll('.tab-content').forEach(t => {
        t.style.display = 'none';
        t.classList.remove('active-content');
    });

    const activeTab = document.getElementById(tabId);
    if (activeTab) {
        activeTab.style.display = 'block';
        activeTab.classList.add('active-content');
    }

    const btnPersonal = document.getElementById('tab-btn-personal');
    const btnCorp = document.getElementById('tab-btn-corp');

    if (tabId === 'personal') {
        if (btnPersonal) {
            btnPersonal.classList.add('tab-active');
            btnPersonal.classList.remove('tab-inactive');
        }
        if (btnCorp) {
            btnCorp.classList.add('tab-inactive');
            btnCorp.classList.remove('tab-active');
        }
    } else {
        if (btnCorp) {
            btnCorp.classList.add('tab-active');
            btnCorp.classList.remove('tab-inactive');
        }
        if (btnPersonal) {
            btnPersonal.classList.add('tab-inactive');
            btnPersonal.classList.remove('tab-active');
        }
    }
}
window.showTab = showTab;

function reenviarEnlaceDetalle(btnOrUserId, email, fullName) {
    if (typeof Swal === 'undefined') {
        alert('Cargando componentes, por favor espere un momento...');
        return;
    }

    let targetUserId = btnOrUserId;
    let targetEmail = email || '';
    let targetFullName = fullName || '';

    if (typeof btnOrUserId === 'object' && btnOrUserId !== null) {
        targetUserId = btnOrUserId.dataset.userId || '';
        targetEmail = btnOrUserId.dataset.email || '';
        targetFullName = btnOrUserId.dataset.name || '';
    }

    const escapeHtml = (str) => String(str || '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    const safeEmail = escapeHtml(targetEmail) || 'registrado';
    const safeFullName = escapeHtml(targetFullName.trim());

    Swal.fire({
        title: '¿Reenviar enlace de activación?',
        html: `Se regenerará un nuevo enlace válido por 48 horas y se enviará al correo:<br><strong>${safeEmail}</strong> (${safeFullName})`,
        icon: 'question',
        showCancelButton: true,
        confirmButtonColor: '#007865',
        cancelButtonColor: '#64748b',
        confirmButtonText: 'Sí, reenviar',
        cancelButtonText: 'Cancelar',
        showLoaderOnConfirm: true,
        preConfirm: () => {
            const csrfMeta = document.querySelector('meta[name="csrf-token"]');
            const csrfToken = csrfMeta ? csrfMeta.getAttribute('content') : '';

            return fetch(`/users/${targetUserId}/resend-activation`, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': csrfToken
                }
            })
                .then(response => {
                    if (!response.ok) {
                        return response.json().then(err => {
                            throw new Error(err.message || 'Error en la petición');
                        });
                    }
                    return response.json();
                })
                .catch(error => {
                    Swal.showValidationMessage(`Error: ${error.message}`);
                });
        },
        allowOutsideClick: () => !Swal.isLoading()
    }).then((result) => {
        if (result.isConfirmed && result.value && result.value.status === 'success') {
            Swal.fire({
                icon: 'success',
                title: '¡Enlace enviado!',
                text: result.value.message || 'El nuevo enlace ha sido enviado con éxito.',
                confirmButtonColor: '#007865',
                timer: 3500,
                timerProgressBar: true
            });
        }
    });
}
window.reenviarEnlaceDetalle = reenviarEnlaceDetalle;

document.addEventListener('DOMContentLoaded', function () {
    // 2. Navegación de pestañas accesible y libre de onclick inline
    document.querySelectorAll('.tab-btn').forEach(btn => {
        btn.addEventListener('click', function () {
            const tabId = this.getAttribute('data-tab');
            if (tabId) showTab(tabId);
        });
    });

    // 3. Reenvío de activación accesible sin onclick inline
    const btnResend = document.querySelector('.btn-resend-activation');
    if (btnResend) {
        btnResend.addEventListener('click', function () {
            reenviarEnlaceDetalle(this);
        });
    }

    // 4. Lógica del Switch US-16 (Único control a nivel de tarjeta)
    const statusSwitch = document.getElementById('status-switch');
    if (statusSwitch) {
        statusSwitch.addEventListener('change', function (e) {
            e.preventDefault();

            // Revertimos visualmente el switch hasta que el usuario confirme
            const wasChecked = !this.checked;
            this.checked = wasChecked;

            const currentStatus = this.getAttribute('data-status');
            const isActivating = currentStatus !== 'STAT-001' && currentStatus != 1;
            const isSelf = this.getAttribute('data-is-self') === 'true';
            const isSuperAdmin = this.getAttribute('data-is-super-admin') === 'true';

            if (!isActivating) {
                if (isSelf) {
                    Swal.fire({
                        title: 'Acción No Permitida',
                        text: 'No puedes desactivar tu propia cuenta de usuario.',
                        icon: 'warning',
                        confirmButtonColor: '#007865',
                        confirmButtonText: 'Entendido'
                    });
                    return;
                }

                if (isSuperAdmin) {
                    Swal.fire({
                        title: 'Acción No Permitida',
                        text: 'No está permitido desactivar una cuenta con rol de Super Administrador.',
                        icon: 'warning',
                        confirmButtonColor: '#007865',
                        confirmButtonText: 'Entendido'
                    });
                    return;
                }
            }

            const actionText = isActivating ? 'activar' : 'desactivar';
            const warningText = isActivating
                ? 'El usuario recuperará su acceso al sistema y sus funciones.'
                : 'El usuario perderá el acceso al sistema de forma inmediata.';
            const confirmColor = isActivating ? '#007865' : '#dc2626';

            Swal.fire({
                title: `¿Seguro que deseas ${actionText} este perfil?`,
                text: warningText,
                icon: 'warning',
                showCancelButton: true,
                confirmButtonColor: confirmColor,
                cancelButtonColor: '#64748b',
                confirmButtonText: `Sí, ${actionText}`,
                cancelButtonText: 'Cancelar'
            }).then((result) => {
                if (result.isConfirmed) {
                    this.checked = !wasChecked;
                    document.getElementById('statusForm').submit();
                }
            });
        });
    }
});
