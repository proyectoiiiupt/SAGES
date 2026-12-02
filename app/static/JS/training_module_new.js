/**
 * Lógica de registro de Nuevo Módulo Rector (trainings/module_new.html).
 * Lee el puente JSON #module-new-config para IDs de formulario y mensajes Flash.
 */
document.addEventListener('DOMContentLoaded', async function () {
    let config = {};
    const cfgNode = document.getElementById('module-new-config');
    if (cfgNode) {
        try {
            config = JSON.parse(cfgNode.textContent || '{}');
        } catch (err) {
            console.error('Error al analizar module-new-config:', err);
        }
    }

    // 0.5. Confirmación al presionar el botón "Volver al catálogo"
    const backBtn = document.getElementById('btn-back-to-catalog');
    if (backBtn) {
        backBtn.addEventListener('click', function (e) {
            e.preventDefault();
            const url = this.getAttribute('href');
            Swal.fire({
                title: '¿Estás seguro?',
                text: 'Si vuelves, se perderán todos los datos ingresados en el formulario.',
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

    // 2. Validación y confirmación interactiva al hacer clic en Guardar
    const form = document.getElementById('form-new-module');
    const nameInput = document.getElementById(config.nameId || 'name');
    const descInput = document.getElementById(config.descId || 'description');

    if (form) {
        form.addEventListener('submit', function (e) {
            e.preventDefault();

            const nameVal = nameInput ? nameInput.value.trim() : '';
            const descVal = descInput ? descInput.value.trim() : '';

            // Validación interactiva: Nombre
            if (!nameVal) {
                Swal.fire({
                    title: 'Campo obligatorio',
                    text: 'Por favor, ingresa el nombre del Módulo Rector.',
                    icon: 'warning',
                    confirmButtonColor: '#007865',
                    confirmButtonText: 'Entendido'
                }).then(() => {
                    if (nameInput) nameInput.focus();
                });
                return;
            }

            if (nameVal.length < 3) {
                Swal.fire({
                    title: 'Nombre muy corto',
                    text: 'El nombre del módulo rector debe tener al menos 3 caracteres.',
                    icon: 'warning',
                    confirmButtonColor: '#007865',
                    confirmButtonText: 'Entendido'
                }).then(() => {
                    if (nameInput) nameInput.focus();
                });
                return;
            }

            // Validación interactiva: Descripción
            if (!descVal) {
                Swal.fire({
                    title: 'Campo obligatorio',
                    text: 'Por favor, ingresa una descripción para el Módulo Rector.',
                    icon: 'warning',
                    confirmButtonColor: '#007865',
                    confirmButtonText: 'Entendido'
                }).then(() => {
                    if (descInput) descInput.focus();
                });
                return;
            }

            if (descVal.length < 10) {
                Swal.fire({
                    title: 'Descripción muy corta',
                    text: 'La descripción debe tener al menos 10 caracteres para explicar el alcance del módulo.',
                    icon: 'warning',
                    confirmButtonColor: '#007865',
                    confirmButtonText: 'Entendido'
                }).then(() => {
                    if (descInput) descInput.focus();
                });
                return;
            }

            if (descVal.length > 2000) {
                Swal.fire({
                    title: 'Descripción demasiado extensa',
                    text: 'La descripción no puede superar los 2000 caracteres.',
                    icon: 'warning',
                    confirmButtonColor: '#007865',
                    confirmButtonText: 'Entendido'
                }).then(() => {
                    if (descInput) descInput.focus();
                });
                return;
            }

            // Confirmación antes de guardar
            Swal.fire({
                title: '¿Registrar Módulo Rector?',
                text: '¿Deseas guardar este nuevo Módulo Rector en el sistema?',
                icon: 'question',
                showCancelButton: true,
                confirmButtonColor: '#007865',
                cancelButtonColor: '#64748b',
                confirmButtonText: 'Sí, guardar',
                cancelButtonText: 'Revisar'
            }).then((result) => {
                if (result.isConfirmed) {
                    Swal.fire({
                        title: 'Guardando Módulo Rector...',
                        text: 'Procesando el registro en el catálogo',
                        allowOutsideClick: false,
                        didOpen: () => {
                            Swal.showLoading();
                        }
                    });
                    HTMLFormElement.prototype.submit.call(form);
                }
            });
        });
    }

    // 3. Mensajes Flash de Flask con SweetAlert2 (ejecutado tras registrar todos los listeners)
    const flashMessages = Array.isArray(config.flashMessages) ? config.flashMessages : [];
    if (flashMessages.length > 0 && typeof Swal !== 'undefined') {
        for (const [category, message] of flashMessages) {
            let iconType = category;
            let titleText = 'Notificación';

            if (iconType === 'success') {
                titleText = '¡Éxito!';
            } else if (iconType === 'error' || iconType === 'danger') {
                iconType = 'error';
                titleText = '¡Atención!';
            } else if (iconType === 'warning') {
                titleText = 'Advertencia';
            } else {
                iconType = 'info';
            }

            await Swal.fire({
                title: titleText,
                text: message,
                icon: iconType,
                confirmButtonColor: '#007865',
                confirmButtonText: 'Aceptar'
            });
        }
        if (nameInput && nameInput.classList.contains('is-invalid')) {
            nameInput.focus();
        }
    }
});
