/**
 * Lógica de formato tabular y paginación para Afiliados de Institución
 * (institutions/affiliates.html).
 */
(function () {
    function formatIdentificationNumber(number) {
        const cleanNumber = (number || '').toString().replace(/\D/g, '');
        if (cleanNumber.length < 7 || cleanNumber.length > 8) {
            return cleanNumber;
        }
        if (cleanNumber.length === 7) {
            return cleanNumber.replace(/^(\d{1})(\d{3})(\d{3})$/, '$1.$2.$3');
        }
        return cleanNumber.replace(/^(\d{2})(\d{3})(\d{3})$/, '$1.$2.$3');
    }

    function formatPhoneNumber(phone) {
        const cleanPhone = (phone || '').toString().replace(/\D/g, '');
        if (cleanPhone.length !== 11) {
            return phone || '';
        }
        return cleanPhone.replace(/^(\d{4})(\d{7})$/, '($1)-$2');
    }

    function formatCedulas() {
        document.querySelectorAll('.cedula-cell').forEach(cell => {
            const type = cell.getAttribute('data-type') || '';
            const number = cell.getAttribute('data-number') || '';
            const formattedNumber = formatIdentificationNumber(number);
            cell.textContent = `${type}-${formattedNumber}`;
        });
    }

    function formatPhones() {
        document.querySelectorAll('.phone-cell').forEach(cell => {
            const phone = cell.getAttribute('data-phone') || '';
            cell.textContent = formatPhoneNumber(phone);
        });
    }

    document.addEventListener('DOMContentLoaded', function () {
        formatCedulas();
        formatPhones();
    });

    window.goToPage = function (page) {
        const url = new URL(window.location.href);
        url.searchParams.set('page', page);
        window.location.href = url.toString();
    };
})();
