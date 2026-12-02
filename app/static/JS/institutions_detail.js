/**
 * Lógica de formato telefónico y alerta post-actualización en Detalle de Institución
 * (institutions/detail.html).
 */
document.addEventListener('DOMContentLoaded', function () {
    function formatPhoneNumber(phone) {
        const cleaned = phone.replace(/\D/g, '');
        if (cleaned.length === 11) {
            const code = cleaned.substring(0, 4);
            const number = cleaned.substring(4);
            return `(${code})-${number}`;
        }
        return phone;
    }

    const phoneDisplay = document.getElementById('phone-display');
    if (phoneDisplay) {
        const phoneNumber = phoneDisplay.textContent.trim();
        if (phoneNumber && phoneNumber !== 'No registrado' && /^\d{11}$/.test(phoneNumber)) {
            phoneDisplay.textContent = formatPhoneNumber(phoneNumber);
        }
    }

    const container = document.querySelector('.institutions-container');
    if (container && container.dataset.showSuccess === 'true' && typeof Swal !== 'undefined') {
        Swal.fire({
            title: '¡Actualización Exitosa!',
            text: 'Los datos de la institución han sido actualizados correctamente.',
            icon: 'success',
            confirmButtonColor: '#019577',
            confirmButtonText: 'Aceptar'
        });
    }
});
