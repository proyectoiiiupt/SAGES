/**
 * Lógica de detalle de Tema Formativo (trainings/detail.html).
 * Maneja el toggle de estatus vía API y el borrado lógico con confirmación.
 */
(function () {
    function getDetailConfig() {
        const node = document.getElementById('training-detail-config');
        if (!node) return {};
        try {
            return JSON.parse(node.textContent || '{}');
        } catch (err) {
            console.error('Error al analizar training-detail-config:', err);
            return {};
        }
    }

    function getCsrfToken(config) {
        return document.querySelector('meta[name="csrf-token"]')?.getAttribute('content')
            || config.csrfToken
            || '';
    }

    document.addEventListener('DOMContentLoaded', function () {
        const config = getDetailConfig();
        const toggleBtn = document.getElementById('btn-toggle-training-status');
        if (!toggleBtn) return;

        toggleBtn.addEventListener('click', async function () {
            if (toggleBtn.disabled) return;

            const trainingId = toggleBtn.dataset.trainingId;
            const trainingName = toggleBtn.dataset.trainingName || 'este tema formativo';
            const isCurrentlyActive = toggleBtn.dataset.isActive === 'true';
            const actionVerb = isCurrentlyActive ? 'inactivar' : 'activar';
            const actionTitle = isCurrentlyActive ? '¿Inactivar tema formativo?' : '¿Activar tema formativo?';
            const confirmText = isCurrentlyActive
                ? `¿Desea inactivar temporalmente "${trainingName}"? Dejará de estar disponible para nuevas solicitudes.`
                : `¿Desea activar "${trainingName}" para habilitarlo nuevamente en el catálogo?`;

            const confirmResult = await Swal.fire({
                title: actionTitle,
                text: confirmText,
                icon: 'warning',
                showCancelButton: true,
                confirmButtonColor: isCurrentlyActive ? '#f59e0b' : '#0284c7',
                cancelButtonColor: '#64748b',
                confirmButtonText: `Sí, ${actionVerb}`,
                cancelButtonText: 'Cancelar'
            });

            if (!confirmResult.isConfirmed) return;

            const csrfToken = getCsrfToken(config);
            toggleBtn.disabled = true;

            try {
                const response = await fetch(`/training/toggle_status/${trainingId}`, {
                    method: 'POST',
                    headers: {
                        'Accept': 'application/json',
                        'Content-Type': 'application/json',
                        'X-CSRFToken': csrfToken
                    }
                });

                const data = await response.json().catch(() => ({}));

                if (response.ok && data.success === true) {
                    const nextActive = Boolean(data.is_active);
                    const nextCode = data.new_status_code || (nextActive ? 'STAT-001' : 'STAT-002');
                    const nextLabel = data.new_status_name || (nextActive ? 'Activo' : 'Inactivo');

                    const statusBadge = document.getElementById('training-status-badge');
                    if (statusBadge) {
                        statusBadge.textContent = nextLabel;
                        statusBadge.className = `status-badge status-${nextCode}`;
                    }

                    toggleBtn.classList.toggle('is-active', nextActive);
                    toggleBtn.classList.toggle('is-inactive', !nextActive);
                    toggleBtn.dataset.isActive = nextActive ? 'true' : 'false';
                    toggleBtn.setAttribute('aria-pressed', nextActive ? 'true' : 'false');
                    toggleBtn.setAttribute('title', nextActive ? 'Inactivar tema formativo' : 'Activar tema formativo');

                    const labelSpan = toggleBtn.querySelector('.btn-toggle-label');
                    if (labelSpan) {
                        labelSpan.textContent = nextActive ? 'Inactivar' : 'Activar';
                    }

                    await Swal.fire({
                        title: '¡Actualizado!',
                        text: data.message || 'Estatus actualizado exitosamente.',
                        icon: 'success',
                        confirmButtonColor: '#007865',
                        confirmButtonText: 'Aceptar'
                    });
                } else if (response.status === 401) {
                    await Swal.fire(
                        'Sesión expirada',
                        data.error || data.message || 'Tu sesión ha expirado. Inicia sesión nuevamente.',
                        'warning'
                    );
                    window.location.href = '/auth/login';
                } else {
                    const isConflict = response.status === 409;
                    await Swal.fire(
                        isConflict ? 'Operación bloqueada' : 'Error',
                        data.message || data.error || 'No se pudo cambiar el estatus del tema formativo.',
                        isConflict ? 'warning' : 'error'
                    );
                }
            } catch (error) {
                console.error('Error al cambiar estatus del tema:', error);
                await Swal.fire('Error', 'Ocurrió un error de red al intentar cambiar el estatus.', 'error');
            } finally {
                toggleBtn.disabled = false;
            }
        });
    });

    window.confirmarBorradoLogico = function (trainingId) {
        const config = getDetailConfig();
        const csrfToken = getCsrfToken(config);
        const listAllUrl = config.listAllUrl || '/training/all';

        Swal.fire({
            title: '¿Estás seguro?',
            text: "Esta acción deshabilitará el tema formativo.",
            icon: 'warning',
            showCancelButton: true,
            confirmButtonColor: '#ef4444',
            cancelButtonColor: '#64748b',
            confirmButtonText: 'Sí, eliminar',
            cancelButtonText: 'Cancelar'
        }).then((result) => {
            if (result.isConfirmed) {
                fetch(`/training/delete/${trainingId}`, {
                    method: 'POST',
                    headers: {
                        'Accept': 'application/json',
                        'Content-Type': 'application/json',
                        'X-CSRFToken': csrfToken
                    }
                })
                    .then(async response => {
                        const data = await response.json().catch(() => ({}));
                        if (response.ok && data.success === true) {
                            Swal.fire(
                                '¡Eliminado!',
                                data.message || 'El registro ha sido eliminado exitosamente.',
                                'success'
                            ).then(() => {
                                window.location.href = listAllUrl;
                            });
                        } else if (response.status === 401) {
                            Swal.fire(
                                'Sesión expirada',
                                data.error || data.message || 'Tu sesión ha expirado. Inicia sesión nuevamente.',
                                'warning'
                            ).then(() => {
                                window.location.href = '/auth/login';
                            });
                        } else {
                            const isConflict = response.status === 409;
                            Swal.fire(
                                isConflict ? 'Operación bloqueada' : 'Error',
                                data.message || data.error || 'Hubo un problema al intentar eliminar el registro.',
                                isConflict ? 'warning' : 'error'
                            );
                        }
                    })
                    .catch(error => {
                        console.error('Error:', error);
                        Swal.fire('Error', 'Ocurrió un error de red.', 'error');
                    });
            }
        });
    };
})();
