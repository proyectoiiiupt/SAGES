/**
 * Manejador global unificado para mensajes Flash de Flask con SweetAlert2.
 * Lee bloques JSON <script type="application/json" data-sages-flash> y los
 * renderiza secuencialmente sin código JavaScript incrustado en las plantillas.
 */
(function () {
    if (window.__sagesFlashAlertsInit) return;
    window.__sagesFlashAlertsInit = true;

    async function showFlashPayloads() {
        if (typeof Swal === 'undefined') return;

        const nodes = document.querySelectorAll('script[type="application/json"][data-sages-flash]');
        for (const node of nodes) {
            let payload;
            try {
                payload = JSON.parse(node.textContent || '{}');
            } catch (err) {
                console.error('Error al analizar configuración de alertas flash:', err);
                continue;
            }

            const entries = Array.isArray(payload.messages) ? payload.messages : [];
            const defaultConfirmColor = payload.confirmColor || '#007865';
            const defaultConfirmText = payload.confirmText || 'Aceptar';
            const defaultIcon = payload.defaultIcon || 'info';
            const defaultTitle = payload.defaultTitle || 'Notificación';
            const overrides = (payload.categoryOverrides && typeof payload.categoryOverrides === 'object')
                ? payload.categoryOverrides
                : {};
            const onlyCategories = Array.isArray(payload.onlyCategories) ? payload.onlyCategories : null;

            for (const entry of entries) {
                if (!Array.isArray(entry) || entry.length < 2) continue;
                const rawCategory = String(entry[0] || 'info');
                const messageText = entry[1] != null ? String(entry[1]) : '';

                if (onlyCategories && !onlyCategories.includes(rawCategory)) {
                    continue;
                }

                let iconType = defaultIcon;
                let titleText = defaultTitle;

                if (rawCategory === 'success') {
                    iconType = 'success';
                    titleText = '¡Éxito!';
                } else if (rawCategory === 'error' || rawCategory === 'danger') {
                    iconType = 'error';
                    titleText = '¡Atención!';
                } else if (rawCategory === 'warning') {
                    iconType = 'warning';
                    titleText = 'Advertencia';
                }

                const custom = overrides[rawCategory] || {};
                const finalIcon = custom.icon || iconType;
                const finalTitle = custom.title || titleText;
                const finalText = custom.text !== undefined ? custom.text : messageText;
                const finalConfirmColor = custom.confirmColor || defaultConfirmColor;
                const finalConfirmText = custom.confirmText || defaultConfirmText;

                await Swal.fire({
                    title: finalTitle,
                    text: finalText,
                    icon: finalIcon,
                    confirmButtonColor: finalConfirmColor,
                    confirmButtonText: finalConfirmText
                });
            }
        }
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', showFlashPayloads);
    } else {
        showFlashPayloads();
    }
})();
