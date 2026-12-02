/**
 * Lógica de filtrado y paginación para Lista de Instituciones
 * (institutions/list.html).
 */
(function () {
    let searchTimeout;

    function updateFilters(page = 1) {
        const container = document.querySelector('.institutions-container');
        const userRole = container?.dataset.userRole || '';

        const searchName = document.getElementById('search_name')?.value || '';
        const institutionType = document.getElementById('institution_type')?.value || '';
        const institutionDependency = document.getElementById('institution_dependency')?.value || '';
        const status = document.getElementById('status')?.value || '';

        const url = new URL(window.location.href);
        url.searchParams.set('search_name', searchName);
        url.searchParams.set('institution_type', institutionType);
        url.searchParams.set('institution_dependency', institutionDependency);
        url.searchParams.set('status', status);

        if (userRole === 'super_admin') {
            const stateIdElement = document.getElementById('state_id');
            if (stateIdElement) {
                url.searchParams.set('state_id', stateIdElement.value);
            }
            url.searchParams.delete('parish_id');
        } else {
            const parishIdElement = document.getElementById('parish_id');
            if (parishIdElement) {
                url.searchParams.set('parish_id', parishIdElement.value);
            }
            url.searchParams.delete('state_id');
        }

        url.searchParams.set('page', page);
        window.location.href = url.toString();
    }

    window.debouncedSearch = function () {
        clearTimeout(searchTimeout);
        searchTimeout = setTimeout(() => updateFilters(1), 500);
    };

    window.updateFilters = updateFilters;
    window.goToPage = function (page) {
        updateFilters(page);
    };
})();
