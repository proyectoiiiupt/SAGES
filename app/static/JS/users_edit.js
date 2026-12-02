/**
 * Lógica de Actualización de Datos de Usuario (users/edit_user.html).
 */
document.addEventListener('DOMContentLoaded', function () {
    const form = document.getElementById('editUserForm');

    // --- 1. FORMATEO DE CÉDULA (Solo números, 7-8 dígitos, puntos automáticos) ---
    const idInput = document.getElementById('identification_number');

    function formatCedula(val) {
        let nums = val.replace(/\D/g, '');
        if (nums.length > 8) nums = nums.slice(0, 8);
        if (nums.length > 0) {
            nums = nums.replace(/\B(?=(\d{3})+(?!\d))/g, ".");
        }
        return nums;
    }

    if (idInput && idInput.value) {
        idInput.value = formatCedula(idInput.value);
    }

    // --- 2. FORMATEO DE NOMBRES Y APELLIDOS ---
    const nameInputs = document.querySelectorAll('.format-name');
    nameInputs.forEach(input => {
        input.addEventListener('input', function () {
            let val = this.value;
            val = val.replace(/[^a-zA-ZáéíóúÁÉÍÓÚñÑ\s]/g, '');
            if (val.length > 0) {
                val = val.toLowerCase().replace(/(^|\s)\S/g, l => l.toUpperCase());
            }
            this.value = val;
        });
    });

    // --- 4. SWEETALERT: CONFIRMAR CANCELACIÓN ---
    const cancelBtns = document.querySelectorAll('.btn-cancel-swal');
    cancelBtns.forEach(btn => {
        btn.addEventListener('click', function (e) {
            e.preventDefault();
            const redirectUrl = this.getAttribute('href');

            Swal.fire({
                title: '¿Seguro que deseas cancelar?',
                text: 'Se perderán todos los cambios que no hayas guardado.',
                icon: 'question',
                showCancelButton: true,
                confirmButtonColor: '#d33',
                cancelButtonColor: '#3085d6',
                confirmButtonText: 'Sí, cancelar',
                cancelButtonText: 'Seguir editando'
            }).then((result) => {
                if (result.isConfirmed) {
                    window.location.href = redirectUrl;
                }
            });
        });
    });

    // --- 5. SWEETALERT: CONFIRMAR GUARDADO ---
    if (form) {
        form.addEventListener('submit', function (e) {
            e.preventDefault();

            Swal.fire({
                title: '¿Confirmar actualización?',
                text: 'Estás a punto de guardar los cambios en la base de datos.',
                icon: 'warning',
                showCancelButton: true,
                confirmButtonColor: '#87d068',
                cancelButtonColor: '#d33',
                confirmButtonText: 'Sí, guardar cambios',
                cancelButtonText: 'Cancelar'
            }).then((result) => {
                if (result.isConfirmed) {
                    HTMLFormElement.prototype.submit.call(form);
                }
            });
        });
    }
});
