/* ==========================================================================
   LÓGICA DE LA CONSOLA DE AUDITORÍA Y MODAL FORENSE
   Extraído de app/templates/dashboard/audit_log.html
   ========================================================================== */

(function () {
    const PER_PAGE = 15;

    // Leer configuración inyectada de forma segura por el servidor (JSON no ejecutable)
    let auditConfig = {};
    const configEl = document.getElementById('audit-log-config');
    if (configEl && configEl.textContent) {
        try {
            auditConfig = JSON.parse(configEl.textContent) || {};
        } catch (err) {
            console.error('Error parseando configuración de auditoría:', err);
        }
    }

    const MODULE_ACTIONS_MAP = auditConfig.module_actions_map || {};
    const ALL_ACTIONS = Array.isArray(auditConfig.audit_actions) ? auditConfig.audit_actions : [];
    const MAX_DATE = auditConfig.max_date || '';
    const INITIAL_PAGINATION = auditConfig.initial_pagination || null;
    const ALL_STATUSES = ['Completado', 'Modificado', 'Recibido', 'En Proceso', 'Rechazado', 'Fallido'];

    function escapeHtml(value) {
        if (value === null || value === undefined) return '';
        return String(value)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    // ─── 1. LÓGICA DEL MODAL FORENSE CON FETCH API ───
    const modal = document.getElementById('forensicModal');
    const diffContent = document.getElementById('diff-content');
    const auditTableBody = document.querySelector('#audit-logs-table tbody');

    // Delegación de eventos para los botones "Ver" (funciona tras cada recarga AJAX)
    if (auditTableBody) {
        auditTableBody.addEventListener('click', function (e) {
            const btn = e.target.closest('.btn-ver-detalles, .btn-inspect');
            if (btn) {
                const logId = btn.getAttribute('data-log-id');
                if (logId) cargarDatosForense(logId);
            }
        });
    }

    function cerrarModal() {
        if (modal) modal.style.display = 'none';
    }
    window.cerrarModal = cerrarModal;

    if (modal) {
        modal.addEventListener('click', function (e) {
            if (e.target === modal) cerrarModal();
        });
    }
    document.addEventListener('keydown', function (e) {
        if (e.key === 'Escape' && modal && modal.style.display === 'flex') {
            cerrarModal();
        }
    });

    function cargarDatosForense(logId) {
        diffContent.innerHTML = '<div style="text-align: center; padding: 2rem; color: #64748b;">Consultando expediente de auditoría...</div>';
        modal.style.display = 'flex';

        fetch(`/binnacle/api/logs/${encodeURIComponent(logId)}`)
            .then(response => {
                if (!response.ok) {
                    throw new Error('No se pudo establecer conexión con el servidor.');
                }
                return response.json();
            })
            .then(json => {
                if (json.success && json.data) {
                    renderizarModal(json.data);
                } else {
                    cerrarModal();
                    Swal.fire({
                        icon: 'error',
                        title: 'Datos no encontrados',
                        text: 'No se pudieron recuperar los detalles de este registro.',
                        confirmButtonColor: '#0f3669'
                    });
                    console.error('Error del servidor:', json.message);
                }
            })
            .catch(error => {
                cerrarModal();
                console.error("Error al obtener los datos:", error);
                Swal.fire({
                    icon: 'error',
                    title: 'Error de Conexión',
                    text: 'Ocurrió un problema de red al intentar consultar el servidor.',
                    confirmButtonColor: '#0f3669'
                });
            });
    }
    window.cargarDatosForense = cargarDatosForense;

    function formatDiffValue(val) {
        if (val === '[PROTEGIDO]') {
            return '<span style="display:inline-flex;align-items:center;gap:4px;"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="11" rx="2" ry="2"></rect><path d="M7 11V7a5 5 0 0 1 10 0v4"></path></svg> Protegido</span>';
        }
        if (val === null || val === undefined || val === '') {
            return '<span style="color:#6c757d;">(Vacío)</span>';
        }
        if (typeof val === 'object') {
            try {
                return escapeHtml(JSON.stringify(val));
            } catch (_) {
                return escapeHtml(String(val));
            }
        }
        return escapeHtml(val);
    }

    function renderizarModal(data) {
        document.getElementById('m-id').textContent = String(data.id).padStart(5, '0');
        document.getElementById('m-date').textContent = data.created_at_formatted;
        document.getElementById('m-module').textContent = data.operation.module;
        document.getElementById('m-action').textContent = data.operation.action_type;

        const statusBadge = document.getElementById('m-status');
        statusBadge.textContent = data.operation.status;
        statusBadge.className = '';
        if (data.operation.status === 'Completado') statusBadge.classList.add('badge-completed');
        else if (data.operation.status === 'Fallido' || data.operation.status === 'Rechazado') statusBadge.classList.add('badge-failed');
        else statusBadge.classList.add('badge-modified');

        document.getElementById('m-user').textContent = `${data.user.full_name} (${data.user.role}) - ${data.user.identifier}`;
        document.getElementById('m-ip').textContent = data.network.ip_address;
        document.getElementById('m-client').textContent = data.network.user_agent;
        document.getElementById('m-table').textContent = `${data.operation.target_table} (ID: #${data.operation.record_id || 'N/A'})`;
        document.getElementById('m-desc').textContent = data.operation.description || '';

        diffContent.innerHTML = '';

        const actionType = (data.operation.action_type || '').toUpperCase();
        const hasDiff = Array.isArray(data.diff) && data.diff.length > 0;
        const isCreationAction = (
            actionType === 'CREAR' ||
            actionType.startsWith('REGISTRO_') ||
            ['SOLICITUD_NUEVA_INSTITUCION', 'RADICAR_SOLICITUD'].includes(actionType)
        );
        const isPureInsertion = isCreationAction && hasDiff && data.diff.every(
            item => item.old_value === null || item.old_value === undefined
        );

        if (isPureInsertion) {
            let html = `<p style="font-size: 0.85rem; color: #475569; margin-bottom: 10px;">Nuevo registro insertado con los siguientes parámetros:</p>`;
            html += `<table class="diff-table"><thead><tr><th>Campo</th><th>Valor Asignado</th></tr></thead><tbody>`;
            data.diff.forEach(item => {
                html += `<tr><td>${escapeHtml(item.field_label)}</td><td class="diff-new">${formatDiffValue(item.new_value)}</td></tr>`;
            });
            html += `</tbody></table>`;
            diffContent.innerHTML = html;

        } else if (hasDiff) {
            let html = `<table class="diff-table"><thead><tr><th>Campo Modificado</th><th>Valor Anterior</th><th>Valor Nuevo</th></tr></thead><tbody>`;
            data.diff.forEach(item => {
                html += `<tr><td>${escapeHtml(item.field_label)}</td><td class="diff-old">${formatDiffValue(item.old_value)}</td><td class="diff-new">${formatDiffValue(item.new_value)}</td></tr>`;
            });
            html += `</tbody></table>`;
            diffContent.innerHTML = html;

        } else {
            diffContent.innerHTML = `
                <div style="background: #f8fafc; padding: 1rem; border-radius: 8px; border: 1px dashed #cbd5e1; text-align: center;">
                    <p style="margin: 0; font-size: 0.9rem; color: #64748b;">Esta acción no produjo modificaciones estructurales en la base de datos (Operación de Consulta/Seguridad).</p>
                </div>`;
        }
    }

    // ─── 2. PAGINACIÓN CON VENTANA DESLIZANTE (ESTÁNDAR MONITOREO NACIONAL) ───
    let paginaActual = 1;
    let totalPaginas = 1;
    let requestSeq = 0;

    function renderizarPaginacion(currentPage, totalPages, totalItems, itemCount) {
        const pageStartEl = document.getElementById('page-start');
        const pageEndEl = document.getElementById('page-end');
        const pageTotalEl = document.getElementById('page-total');
        const numbersContainer = document.getElementById('pagination-numbers');
        const btnPrev = document.getElementById('btn-prev');
        const btnNext = document.getElementById('btn-next');

        const safeTotal = Number(totalItems) || 0;
        const safePages = Number(totalPages) || (safeTotal > 0 ? Math.ceil(safeTotal / PER_PAGE) : 0);
        const safeCurrent = safePages > 0 ? Math.min(Math.max(Number(currentPage) || 1, 1), safePages) : 1;

        totalPaginas = safePages;
        paginaActual = safeCurrent;

        if (pageTotalEl) pageTotalEl.textContent = safeTotal;
        if (safeTotal === 0 || !itemCount) {
            if (pageStartEl) pageStartEl.textContent = '0';
            if (pageEndEl) pageEndEl.textContent = '0';
        } else {
            if (pageStartEl) pageStartEl.textContent = (safeCurrent - 1) * PER_PAGE + 1;
            if (pageEndEl) pageEndEl.textContent = (safeCurrent - 1) * PER_PAGE + itemCount;
        }

        if (btnPrev) btnPrev.disabled = (safeCurrent <= 1 || safePages <= 0);
        if (btnNext) btnNext.disabled = (safeCurrent >= safePages || safePages <= 0);

        if (!numbersContainer) return;
        numbersContainer.innerHTML = '';
        if (safePages <= 0) return;

        for (let p = 1; p <= safePages; p++) {
            if (p === 1 || p === safePages || (p >= safeCurrent - 1 && p <= safeCurrent + 1)) {
                const btn = document.createElement('button');
                btn.type = 'button';
                btn.className = 'mon-page-number' + (p === safeCurrent ? ' active' : '');
                btn.dataset.page = String(p);
                btn.textContent = String(p);
                if (p === safeCurrent) btn.setAttribute('aria-current', 'page');
                numbersContainer.appendChild(btn);
            } else if (p === safeCurrent - 2 || p === safeCurrent + 2) {
                const ell = document.createElement('span');
                ell.className = 'mon-page-ellipsis';
                ell.textContent = '...';
                numbersContainer.appendChild(ell);
            }
        }
    }

    const paginationNumbersEl = document.getElementById('pagination-numbers');
    if (paginationNumbersEl) {
        paginationNumbersEl.addEventListener('click', (e) => {
            const btn = e.target.closest('.mon-page-number');
            if (!btn) return;
            const targetPage = Number(btn.dataset.page);
            if (targetPage >= 1 && targetPage <= totalPaginas && targetPage !== paginaActual) {
                recargarTablaMaestra(targetPage);
            }
        });
    }

    // ─── 3. RECARGA DINÁMICA DE TABLA CON FILTROS ───
    function recargarTablaMaestra(pagina = 1) {
        const currentSeq = ++requestSeq;
        paginaActual = pagina;

        const params = new URLSearchParams();
        params.append('page', pagina);

        const filtros = {
            fecha_desde: document.getElementById('fecha-desde').value,
            fecha_hasta: document.getElementById('fecha-hasta').value,
            modulo: document.getElementById('filtro-modulo').value,
            accion: document.getElementById('filtro-accion').value,
            usuario: document.getElementById('filtro-usuario').value,
            estatus: document.getElementById('filtro-estatus').value
        };

        Object.keys(filtros).forEach(key => {
            if (filtros[key] && filtros[key].trim() !== '') {
                params.append(key, filtros[key].trim());
            }
        });

        const tbody = auditTableBody;
        tbody.innerHTML = '<tr><td colspan="8" style="text-align: center; padding: 2.5rem; color: #64748b;">Consultando registros...</td></tr>';

        fetch(`/binnacle/api/logs?${params.toString()}`)
            .then(async response => {
                const json = await response.json();
                if (!response.ok) {
                    const err = new Error(json.message || 'Ocurrió un error al cargar los datos.');
                    err.isServerMessage = Boolean(json && json.message);
                    throw err;
                }
                return json;
            })
            .then(json => {
                if (currentSeq !== requestSeq) return;
                if (!json.success) return;

                tbody.innerHTML = '';

                if (!json.data || json.data.length === 0) {
                    tbody.innerHTML = `<tr>
                        <td colspan="8" class="empty-state">
                            <div class="empty-state-content">
                                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" class="empty-icon" aria-hidden="true">
                                    <circle cx="11" cy="11" r="8"></circle>
                                    <line x1="21" y1="21" x2="16.65" y2="16.65"></line>
                                    <line x1="8" y1="11" x2="14" y2="11"></line>
                                </svg>
                                <p class="empty-title">No se encontraron registros</p>
                                <p class="empty-subtitle">No se encontraron registros de auditoría disponibles bajo estos criterios.</p>
                            </div>
                        </td>
                    </tr>`;
                    renderizarPaginacion(1, 0, 0, 0);
                    return;
                }

                const curPage = Number(json.pagination.current_page) || 1;
                const totalItems = Number(json.pagination.total) || 0;
                const totalPgs = Number(json.pagination.pages) || Math.ceil(totalItems / PER_PAGE);

                json.data.forEach((log, index) => {
                    const tr = document.createElement('tr');

                    let statusBadgeClass = 'badge-process';
                    if (log.status === 'Completado') statusBadgeClass = 'badge-completed';
                    else if (log.status === 'Modificado') statusBadgeClass = 'badge-modified';
                    else if (log.status === 'Fallido' || log.status === 'Rechazado') statusBadgeClass = 'badge-failed';

                    const safeUser = escapeHtml(log.user || '');
                    const safeDate = escapeHtml(log.date || '');
                    const safeModule = escapeHtml(log.module || '');
                    const safeAction = escapeHtml(log.action || '');
                    const safeDesc = escapeHtml(log.desc || '');
                    const safeStatus = escapeHtml(log.status || '');
                    const safeId = escapeHtml(log.id);

                    const unregisteredBadge = (log.user && log.user.includes('No registrado'))
                        ? '<span class="audit-user-unregistered">(No registrado)</span>'
                        : '';

                    tr.innerHTML = `
                        <td class="col-num code-cell">${(curPage - 1) * PER_PAGE + index + 1}</td>
                        <td class="col-date">${safeDate}</td>
                        <td class="col-user">
                            <span class="audit-truncate audit-truncate-user" title="${safeUser}">${safeUser}</span>
                            ${unregisteredBadge}
                        </td>
                        <td class="col-module">
                            <span class="audit-truncate audit-truncate-module" title="${safeModule}">${safeModule}</span>
                        </td>
                        <td class="col-action">
                            <span class="badge-action audit-badge-truncate" title="${safeAction}">${safeAction}</span>
                        </td>
                        <td class="col-desc">
                            <span class="audit-truncate audit-truncate-desc" title="${safeDesc}">${safeDesc}</span>
                        </td>
                        <td class="col-status"><span class="${statusBadgeClass}">${safeStatus}</span></td>
                        <td class="col-action-btn text-center">
                            <button type="button" class="mon-action-btn mon-view-btn btn-ver-detalles" data-log-id="${safeId}" title="Ver detalles" aria-label="Ver detalles">
                                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"></path><circle cx="12" cy="12" r="3"></circle></svg>
                            </button>
                        </td>
                    `;
                    tbody.appendChild(tr);
                });

                renderizarPaginacion(curPage, totalPgs, totalItems, json.data.length);
            })
            .catch(error => {
                if (currentSeq !== requestSeq) return;
                console.error("Error al filtrar la tabla:", error);
                const msg = escapeHtml(
                    (error && error.isServerMessage && error.message)
                        ? error.message
                        : 'Ocurrió un error al cargar los datos.'
                );
                tbody.innerHTML = `<tr><td colspan="8" style="text-align: center; color: #991b1b; padding: 2.5rem;">${msg}</td></tr>`;
                renderizarPaginacion(1, 0, 0, 0);
            });
    }

    // ─── 4. CONTROLES DE NAVEGACIÓN DE PÁGINAS ───
    const btnNext = document.getElementById('btn-next');
    if (btnNext) {
        btnNext.addEventListener('click', () => {
            if (paginaActual < totalPaginas) {
                recargarTablaMaestra(paginaActual + 1);
            }
        });
    }

    const btnPrev = document.getElementById('btn-prev');
    if (btnPrev) {
        btnPrev.addEventListener('click', () => {
            if (paginaActual > 1) {
                recargarTablaMaestra(paginaActual - 1);
            }
        });
    }

    // ─── 5. FILTROS DEPENDIENTES (MÓDULO -> ACCIÓN -> ESTATUS) ───
    function actualizarAccionesPorModulo() {
        const selectModulo = document.getElementById('filtro-modulo');
        const selectAccion = document.getElementById('filtro-accion');
        if (!selectModulo || !selectAccion) return;

        const modVal = selectModulo.value;
        const prevAccion = selectAccion.value;
        const acciones = (modVal && MODULE_ACTIONS_MAP[modVal]) ? MODULE_ACTIONS_MAP[modVal] : ALL_ACTIONS;

        selectAccion.innerHTML = '<option value="">Todas las Acciones</option>';
        acciones.forEach(act => {
            const opt = document.createElement('option');
            opt.value = act;
            opt.textContent = act;
            selectAccion.appendChild(opt);
        });
        selectAccion.value = acciones.includes(prevAccion) ? prevAccion : '';
    }

    function actualizarEstatusPorAccion() {
        const selectAccion = document.getElementById('filtro-accion');
        const selectEstatus = document.getElementById('filtro-estatus');
        if (!selectAccion || !selectEstatus) return;

        const actVal = (selectAccion.value || '').toUpperCase();
        const prevEst = selectEstatus.value;
        let estatusPermitidos = ALL_STATUSES;

        if (actVal.includes('FALLIDO') || actVal === 'ACTIVACION_TOKEN_INVALIDO') {
            estatusPermitidos = ['Fallido'];
        } else if (actVal === 'LOGIN_EXITOSO' || actVal === 'LOGOUT') {
            estatusPermitidos = ['Completado'];
        }

        selectEstatus.innerHTML = '<option value="">Todos los Estatus</option>';
        estatusPermitidos.forEach(est => {
            const opt = document.createElement('option');
            opt.value = est;
            opt.textContent = est;
            selectEstatus.appendChild(opt);
        });
        selectEstatus.value = estatusPermitidos.includes(prevEst) ? prevEst : '';
    }

    const filtroModulo = document.getElementById('filtro-modulo');
    if (filtroModulo) {
        filtroModulo.addEventListener('change', () => {
            actualizarAccionesPorModulo();
            actualizarEstatusPorAccion();
            recargarTablaMaestra(1);
        });
    }

    const filtroAccion = document.getElementById('filtro-accion');
    if (filtroAccion) {
        filtroAccion.addEventListener('change', () => {
            actualizarEstatusPorAccion();
            recargarTablaMaestra(1);
        });
    }

    const filtroEstatus = document.getElementById('filtro-estatus');
    if (filtroEstatus) {
        filtroEstatus.addEventListener('change', () => {
            recargarTablaMaestra(1);
        });
    }

    // ─── 6. VALIDACIÓN DE RANGO DE FECHAS (BLOQUEO DE FECHAS FUTURAS) ───
    const inputDesde = document.getElementById('fecha-desde');
    const inputHasta = document.getElementById('fecha-hasta');

    function sincronizarLimitesFecha(origen) {
        if (!inputDesde || !inputHasta) return;
        if (MAX_DATE) {
            if (inputDesde.value && inputDesde.value > MAX_DATE) inputDesde.value = MAX_DATE;
            if (inputHasta.value && inputHasta.value > MAX_DATE) inputHasta.value = MAX_DATE;
        }
        if (inputDesde.value && inputHasta.value && inputDesde.value > inputHasta.value) {
            if (origen === 'desde') inputHasta.value = inputDesde.value;
            else inputDesde.value = inputHasta.value;
        }
        inputHasta.min = inputDesde.value || '';
        inputDesde.max = (inputHasta.value && inputHasta.value < MAX_DATE) ? inputHasta.value : MAX_DATE;
    }

    if (inputDesde) {
        inputDesde.addEventListener('change', () => {
            sincronizarLimitesFecha('desde');
            recargarTablaMaestra(1);
        });
    }
    if (inputHasta) {
        inputHasta.addEventListener('change', () => {
            sincronizarLimitesFecha('hasta');
            recargarTablaMaestra(1);
        });
    }

    // ─── 7. BÚSQUEDA POR USUARIO CON DEBOUNCE (400ms) + ENTER ───
    const inputUsuario = document.getElementById('filtro-usuario');
    let userDebounceTimer = null;
    let lastUserQuery = '';

    if (inputUsuario) {
        inputUsuario.addEventListener('input', (e) => {
            clearTimeout(userDebounceTimer);
            userDebounceTimer = setTimeout(() => {
                const q = e.target.value.trim();
                if (q !== lastUserQuery) {
                    lastUserQuery = q;
                    recargarTablaMaestra(1);
                }
            }, 400);
        });

        inputUsuario.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') {
                e.preventDefault();
                clearTimeout(userDebounceTimer);
                const q = inputUsuario.value.trim();
                if (q !== lastUserQuery) {
                    lastUserQuery = q;
                    recargarTablaMaestra(1);
                }
            }
        });
    }

    // Botón "Limpiar"
    const btnClearFilters = document.getElementById('btn-clear-filters');
    if (btnClearFilters) {
        btnClearFilters.addEventListener('click', () => {
            clearTimeout(userDebounceTimer);
            document.querySelectorAll('.audit-filter-control').forEach(input => input.value = '');
            lastUserQuery = '';
            if (inputDesde) inputDesde.max = MAX_DATE;
            if (inputHasta) { inputHasta.min = ''; inputHasta.max = MAX_DATE; }
            actualizarAccionesPorModulo();
            actualizarEstatusPorAccion();
            recargarTablaMaestra(1);
        });
    }

    document.addEventListener('DOMContentLoaded', () => {
        if (INITIAL_PAGINATION) {
            renderizarPaginacion(
                INITIAL_PAGINATION.current_page,
                INITIAL_PAGINATION.pages,
                INITIAL_PAGINATION.total,
                INITIAL_PAGINATION.item_count
            );
        } else {
            recargarTablaMaestra(1);
        }
    });
})();
