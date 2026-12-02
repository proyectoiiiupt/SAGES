/**
 * Lógica de edición de Módulo Rector (trainings/edit_module.html).
 * Maneja confirmación de retorno, toggle visual de estatus, validaciones de
 * formulario y visualización secuencial de alertas flash inline.
 */
document.addEventListener('DOMContentLoaded', async function () {
    // 0.5. Confirmación al presionar el botón "Volver al catálogo"
    const backBtn = document.getElementById('btn-back-to-catalog');
    if (backBtn) {
        backBtn.addEventListener('click', function (e) {
            e.preventDefault();
            const url = this.getAttribute('href');
            Swal.fire({
                title: '¿Estás seguro?',
                text: 'Si vuelves, se perderán los cambios no guardados en el formulario.',
                icon: 'warning',
                showCancelButton: true,
                confirmButtonColor: '#dc2626',
                cancelButtonColor: '#64748b',
                confirmButtonText: 'Sí, volver y descartar',
                cancelButtonText: 'Cancelar'
            }).then((result) => {
                if (result.isConfirmed) {
                    window.location.href = url;
                }
            });
        });
    }

    const form = document.getElementById('form-edit-module');
    const nameId = form?.dataset.nameId || 'name';
    const descId = form?.dataset.descId || 'description';
    const nameInput = document.getElementById(nameId);
    const descInput = document.getElementById(descId);
    const isActiveInput = document.getElementById('is_active_input');
    const modToggleBtn = document.getElementById('mod-toggle-btn');
    const toggleSection = document.getElementById('module-toggle-section');
    const toggleLabel = document.getElementById('mod-toggle-label');
    const toggleHint = document.getElementById('mod-toggle-hint');

    // Toggle visual de estatus (sin submit inmediato)
    if (modToggleBtn) {
        modToggleBtn.addEventListener('click', function () {
            const willBeActive = !modToggleBtn.classList.contains('active');

            modToggleBtn.classList.toggle('active', willBeActive);
            modToggleBtn.setAttribute('aria-pressed', String(willBeActive));
            if (toggleSection) toggleSection.classList.toggle('is-active', willBeActive);

            if (isActiveInput) isActiveInput.value = willBeActive ? 'true' : 'false';

            if (toggleLabel) {
                toggleLabel.textContent = willBeActive
                    ? 'Módulo Operativo (Activo)'
                    : 'Módulo Desincorporado (Inactivo)';
            }
            if (toggleHint) {
                toggleHint.textContent = willBeActive
                    ? 'Al reactivarlo, el módulo se posicionará en primer lugar del catálogo.'
                    : 'Al desincorporarlo, el sistema validará que no tenga temas activos asociados.';
            }
        });
    }

    // Scroll automático al alert inline si existe (errores del servidor)
    const inlineAlert = document.getElementById('inline-flash-alert');
    if (inlineAlert) {
        inlineAlert.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }

    // Validación y confirmación al guardar
    if (form) {
        form.addEventListener('submit', function (e) {
            e.preventDefault();

            const nameVal = nameInput ? nameInput.value.trim() : '';
            const descVal = descInput ? descInput.value.trim() : '';

            if (!nameVal) {
                Swal.fire({
                    title: 'Campo obligatorio',
                    text: 'Por favor, ingresa el nombre del Módulo Rector.',
                    icon: 'warning',
                    confirmButtonColor: '#007865',
                    confirmButtonText: 'Entendido'
                }).then(() => { if (nameInput) nameInput.focus(); });
                return;
            }

            if (nameVal.length < 3) {
                Swal.fire({
                    title: 'Nombre muy corto',
                    text: 'El nombre del módulo rector debe tener al menos 3 caracteres.',
                    icon: 'warning',
                    confirmButtonColor: '#007865',
                    confirmButtonText: 'Entendido'
                }).then(() => { if (nameInput) nameInput.focus(); });
                return;
            }

            if (!descVal) {
                Swal.fire({
                    title: 'Campo obligatorio',
                    text: 'Por favor, ingresa una descripción para el Módulo Rector.',
                    icon: 'warning',
                    confirmButtonColor: '#007865',
                    confirmButtonText: 'Entendido'
                }).then(() => { if (descInput) descInput.focus(); });
                return;
            }

            if (descVal.length < 10) {
                Swal.fire({
                    title: 'Descripción muy corta',
                    text: 'La descripción debe tener al menos 10 caracteres para explicar el alcance del módulo.',
                    icon: 'warning',
                    confirmButtonColor: '#007865',
                    confirmButtonText: 'Entendido'
                }).then(() => { if (descInput) descInput.focus(); });
                return;
            }

            if (descVal.length > 2000) {
                Swal.fire({
                    title: 'Descripción demasiado extensa',
                    text: 'La descripción no puede superar los 2000 caracteres.',
                    icon: 'warning',
                    confirmButtonColor: '#007865',
                    confirmButtonText: 'Entendido'
                }).then(() => { if (descInput) descInput.focus(); });
                return;
            }

            Swal.fire({
                title: '¿Actualizar Módulo Rector?',
                text: '¿Deseas guardar los cambios en este Módulo Rector?',
                icon: 'question',
                showCancelButton: true,
                confirmButtonColor: '#007865',
                cancelButtonColor: '#64748b',
                confirmButtonText: 'Sí, guardar',
                cancelButtonText: 'Revisar'
            }).then((result) => {
                if (result.isConfirmed) {
                    Swal.fire({
                        title: 'Actualizando Módulo Rector...',
                        text: 'Guardando los cambios en el catálogo',
                        allowOutsideClick: false,
                        didOpen: () => { Swal.showLoading(); }
                    });
                    HTMLFormElement.prototype.submit.call(form);
                }
            });
        });
    }

    // Mensajes Flash del servidor vía SweetAlert2 (ejecutado tras registrar todos los listeners)
    const serverFlashAlerts = document.querySelectorAll('.inline-alert[data-flash-message]');
    if (typeof Swal !== 'undefined') {
        for (const alertEl of serverFlashAlerts) {
            const rawCategory = alertEl.getAttribute('data-flash-category') || 'info';
            const flashMsg = alertEl.getAttribute('data-flash-message') || '';
            let iconType = rawCategory;
            let titleText = 'Notificación';

            if (rawCategory === 'success') {
                titleText = '¡Éxito!';
            } else if (rawCategory === 'error' || rawCategory === 'danger') {
                iconType = 'error';
                titleText = '¡Atención!';
            } else if (rawCategory === 'warning') {
                iconType = 'warning';
                titleText = 'Advertencia';
            } else {
                iconType = 'info';
            }

            await Swal.fire({
                title: titleText,
                text: flashMsg,
                icon: iconType,
                confirmButtonColor: '#007865',
                confirmButtonText: 'Aceptar'
            });
        }
    }
    if (serverFlashAlerts.length > 0 && nameInput && nameInput.classList.contains('is-invalid')) {
        nameInput.focus();
    }
});
