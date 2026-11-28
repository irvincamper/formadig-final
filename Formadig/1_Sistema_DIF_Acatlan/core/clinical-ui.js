/* Contrato clínico compartido. Presentación: data-field/data-column y CSS externos. */
(function (root) {
    'use strict';
    const schemas = {
        psicologia: {date: 'fecha_sesion', text: ['tipo_atencion', 'motivo_consulta', 'diagnostico_inicial', 'estatus_caso']},
        dentista: {date: 'fecha_atencion', text: ['motivo_consulta', 'diagnostico', 'tratamiento_realizado']}
    };
    function serialize(kind, values) {
        const s = schemas[kind];
        const payload = {paciente_id: String(values.paciente_id || '').trim()};
        s.text.forEach(key => {
            if (values[key] !== undefined) payload[key] = String(values[key]).trim() || null;
        });
        if (values[s.date]) {
            const date = new Date(values[s.date]);
            if (Number.isNaN(date.getTime())) throw new Error('Fecha inválida.');
            payload[s.date] = date.toISOString();
        }
        if (kind === 'psicologia') payload.numero_sesion = Number(values.numero_sesion);
        else payload.costo_recuperacion = String(values.costo_recuperacion || '0.00');
        return payload;
    }
    function localDate(iso) {
        if (!iso) return '';
        const d = new Date(iso);
        if (Number.isNaN(d.getTime())) return '';
        return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
    }
    function serializeUpdate(kind, values, originalRow) {
        const payload = serialize(kind, values);
        delete payload.paciente_id;
        const dateField = schemas[kind].date;
        if (values[dateField] === localDate(originalRow[dateField])) delete payload[dateField];
        for (const key of Object.keys(payload)) {
            if (key !== dateField && String(payload[key] ?? '') === String(originalRow[key] ?? '')) delete payload[key];
        }
        return payload;
    }
    function mount(kind) {
        const document = root.document;
        const status = document.querySelector('#status');
        const token = root.localStorage.getItem('supabase_token');
        const api = '/api/' + kind;
        function message(text, error = false) {
            status.textContent = text;
            status.dataset.error = String(error);
        }
        async function request(path, options = {}) {
            const headers = {'Authorization': 'Bearer ' + token, ...options.headers};
            if (options.body) headers['Content-Type'] = 'application/json';
            const response = await root.fetch(api + path, {...options, headers, cache: 'no-store'});
            let value;
            try { value = await response.json(); }
            catch (_) { throw new Error('El servidor devolvió una respuesta inválida.'); }
            if (!response.ok) {
                const fields = Object.entries(value.fields || {}).map(([k, v]) => k + ': ' + v).join(' ');
                throw new Error((value.error || 'Error de servidor.') + (fields ? ' ' + fields : ''));
            }
            return value;
        }
        function mountMobileAppointments() {
            const panel = document.createElement('div');
            panel.id = 'mobile-appointments';
            panel.className = 'clinical-grid mobile-appointments';
            panel.innerHTML = `
                <section class="clinical-list" aria-labelledby="mobile-appointments-title">
                    <div class="section-head"><h2 id="mobile-appointments-title">Solicitudes de la app</h2></div>
                    <p class="appointment-message" data-list-message role="status"></p>
                    <div class="table-scroll">
                        <table aria-labelledby="mobile-appointments-title">
                            <thead><tr><th scope="col">Folio</th><th scope="col">Solicitante</th><th scope="col">Teléfono</th><th scope="col">Fecha preferida</th><th scope="col">Estatus</th></tr></thead>
                            <tbody></tbody>
                        </table>
                    </div>
                    <div class="pagination-controls">
                        <button type="button" class="button button--secondary" data-page-previous>Anterior</button>
                        <button type="button" class="button button--secondary" data-page-next>Siguiente</button>
                        <button type="button" class="button button--secondary" data-page-refresh>Actualizar citas</button>
                    </div>
                </section>
                <section class="clinical-detail" aria-labelledby="mobile-appointment-detail-title">
                    <div class="section-head"><h2 id="mobile-appointment-detail-title" tabindex="-1">Procesar expediente</h2></div>
                    <p class="appointment-message" data-detail-message role="status">Selecciona un folio de Solicitudes de la app. Si está pendiente, aquí puedes aceptarlo o rechazarlo.</p>
                    <div data-appointment-detail></div>
                    <div class="appointment-actions" data-appointment-actions hidden>
                        <button type="button" class="button button--primary" data-appointment-accept>Aceptar solicitud</button>
                        <button type="button" class="button button--danger" data-appointment-reject>Rechazar solicitud</button>
                    </div>
                </section>`;
            status.replaceWith(panel);
            const listMessage = panel.querySelector('[data-list-message]');
            const detailMessage = panel.querySelector('[data-detail-message]');
            const detailTitle = panel.querySelector('#mobile-appointment-detail-title');
            const fields = panel.querySelector('[data-appointment-detail]');
            const actions = panel.querySelector('[data-appointment-actions]');
            const body = panel.querySelector('tbody');
            const previous = panel.querySelector('[data-page-previous]');
            const next = panel.querySelector('[data-page-next]');
            const refresh = panel.querySelector('[data-page-refresh]');
            const accept = panel.querySelector('[data-appointment-accept]');
            const reject = panel.querySelector('[data-appointment-reject]');
            const mailbox = `/api/citas-movil/bandeja/${kind}`;
            const statuses = {pendiente: 'Pendiente', aceptada: 'Aceptada', rechazada: 'Rechazada'};
            const detailsPath = id => `${mailbox}/${encodeURIComponent(id)}`;
            let offset = 0, more = false, currentList = [], selection = null;
            let detailRequest = 0, listBusy = false, decisionBusy = false;

            function report(element, text, error = false) {
                element.textContent = text;
                element.dataset.error = String(error);
            }
            function syncButtons() {
                const lock = listBusy || decisionBusy;
                previous.disabled = lock || offset === 0;
                next.disabled = lock || !more;
                refresh.disabled = lock;
                accept.disabled = reject.disabled = lock;
                for (const btn of body.querySelectorAll('[data-appointment-id]')) {
                    btn.disabled = lock;
                    if (btn.dataset.appointmentId === selection?.id) btn.setAttribute('aria-current', 'true');
                    else btn.removeAttribute('aria-current');
                }
            }
            async function appointmentRequest(url, options = {}) {
                const response = await root.fetch(url, {
                    ...options,
                    headers: {'Authorization': 'Bearer ' + token, ...options.headers},
                    cache: 'no-store',
                });
                if (!response.ok) {
                    const error = await response.json().catch(() => ({}));
                    throw new Error(error.error || 'No se pudo completar la solicitud.');
                }
                return response;
            }
            function renderList() {
                body.replaceChildren();
                for (const row of currentList) {
                    const tr = body.insertRow();
                    const folio = tr.insertCell();
                    if (row.id) {
                        const button = document.createElement('button');
                        button.type = 'button';
                        button.textContent = row.folio;
                        button.dataset.appointmentId = row.id;
                        button.addEventListener('click', () => {
                            detailTitle.focus({preventScroll: true});
                            if (root.matchMedia('(max-width: 1100px)').matches) detailTitle.scrollIntoView({block: 'start'});
                            void loadDetail(row);
                        });
                        folio.append(button);
                    } else folio.textContent = row.folio;
                    for (const item of [row.nombre, row.telefono, row.fecha_preferida, statuses[row.estatus]]) {
                        tr.insertCell().textContent = item || 'Sin dato';
                    }
                }
                syncButtons();
            }
            async function openDocument(id) {
                const viewer = root.open('about:blank', '_blank');
                if (!viewer) {
                    report(detailMessage, 'Permite las ventanas emergentes para ver el PDF.', true);
                    return;
                }
                viewer.opener = null;
                try {
                    const response = await appointmentRequest(detailsPath(id) + '/documento');
                    if (!/^application\/pdf(?:;|$)/i.test(response.headers.get('Content-Type') || '')) {
                        throw new Error('El documento recibido no es un PDF.');
                    }
                    const blob = await response.blob();
                    if (viewer.closed) return;
                    const url = root.URL.createObjectURL(blob);
                    viewer.location.replace(url);
                    root.setTimeout(() => root.URL.revokeObjectURL(url), 60_000);
                } catch (error) {
                    viewer.close();
                    if (selection?.id === id) report(detailMessage, error.message, true);
                }
            }
            function renderDetail(row) {
                fields.replaceChildren();
                const details = document.createElement('dl');
                details.className = 'appointment-fields';
                const created = row.creado_en && new Date(row.creado_en);
                const createdLabel = created && !Number.isNaN(created.getTime())
                    ? created.toLocaleString('es-MX', {dateStyle: 'short', timeStyle: 'short', timeZone: 'America/Mexico_City'})
                    : '';
                for (const [label, value] of [
                    ['Folio', row.folio],
                    ['Estatus', statuses[row.estatus]],
                    ['Solicitante', row.nombre],
                    ['Teléfono', row.telefono],
                    ['Fecha preferida', row.fecha_preferida],
                    ['Recibida el', createdLabel],
                    ['Motivo de la solicitud', row.motivo],
                ]) {
                    const title = document.createElement('dt');
                    const valueNode = document.createElement('dd');
                    title.textContent = label;
                    valueNode.textContent = value || 'Sin dato';
                    details.append(title, valueNode);
                }
                const heading = document.createElement('h3');
                heading.textContent = 'Documentación';
                fields.append(details, heading);
                const pdf = row.documents?.find(file => file.mimeType === 'application/pdf');
                if (pdf) {
                    const button = document.createElement('button');
                    button.type = 'button';
                    button.className = 'button button--secondary';
                    button.textContent = `Ver PDF · ${pdf.name}`;
                    button.addEventListener('click', () => void openDocument(row.id));
                    fields.append(button);
                } else {
                    const empty = document.createElement('p');
                    empty.textContent = 'La solicitud no tiene documentos adjuntos.';
                    fields.append(empty);
                }
                actions.hidden = row.estatus !== 'pendiente';
                syncButtons();
            }
            async function loadDetail(row) {
                const sequence = ++detailRequest;
                selection = {id: row.id, row: null};
                fields.replaceChildren();
                actions.hidden = true;
                syncButtons();
                report(detailMessage, 'Cargando expediente…');
                try {
                    const response = await appointmentRequest(detailsPath(row.id));
                    const record = await response.json();
                    if (sequence !== detailRequest) return;
                    if (record.id !== row.id) throw new Error('El servidor devolvió un expediente distinto.');
                    selection.row = record;
                    renderDetail(record);
                    report(detailMessage, '');
                } catch (error) {
                    if (sequence === detailRequest) report(detailMessage, error.message, true);
                }
            }
            async function load(page) {
                if (listBusy || decisionBusy) return;
                listBusy = true;
                syncButtons();
                report(listMessage, 'Cargando solicitudes…');
                try {
                    const response = await appointmentRequest(`${mailbox}?offset=${page}`);
                    const {data, hasMore} = await response.json();
                    if (!Array.isArray(data)) throw new Error('La bandeja devolvió una respuesta inválida.');
                    offset = page;
                    currentList = data;
                    more = hasMore;
                    const selected = selection && data.find(row => row.id === selection.id);
                    if (selected) void loadDetail(selected);
                    else {
                        ++detailRequest;
                        selection = null;
                        fields.replaceChildren();
                        actions.hidden = true;
                        report(detailMessage, 'Selecciona un folio de Solicitudes de la app. Si está pendiente, aquí puedes aceptarlo o rechazarlo.');
                    }
                    renderList();
                    report(listMessage, data.length ? '' : 'No hay solicitudes en esta página.');
                } catch (error) {
                    report(listMessage, error.message, true);
                } finally {
                    listBusy = false;
                    syncButtons();
                }
            }
            async function decide(estatus) {
                const row = selection?.row;
                if (decisionBusy || listBusy || row?.estatus !== 'pendiente') return;
                const action = estatus === 'aceptada' ? 'aceptar' : 'rechazar';
                if (!root.confirm(`¿Confirmas que deseas ${action} la solicitud ${row.folio}?`)) return;
                decisionBusy = true;
                syncButtons();
                report(detailMessage, 'Guardando decisión…');
                try {
                    await appointmentRequest(detailsPath(row.id), {
                        method: 'PATCH',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({estatus}),
                    });
                    selection.row = {...row, estatus};
                    currentList = currentList.map(item => item.id === row.id ? {...item, estatus} : item);
                    renderDetail(selection.row);
                    renderList();
                    detailTitle.focus({preventScroll: true});
                    report(detailMessage, `Solicitud ${estatus}.`);
                } catch (error) {
                    report(detailMessage, error.message, true);
                } finally {
                    decisionBusy = false;
                    syncButtons();
                }
            }
            accept.addEventListener('click', () => void decide('aceptada'));
            reject.addEventListener('click', () => void decide('rechazada'));
            previous.addEventListener('click', () => void load(Math.max(0, offset - 50)));
            next.addEventListener('click', () => void load(offset + 50));
            refresh.addEventListener('click', () => void load(offset));
            void load(0);
        }
        async function start() {
            if (!token) { message('Inicia sesión en FORMADIG para acceder.', true); return; }
            try {
                const {data} = await request('/capacidades');
                if (data.mobileAppointments === true) mountMobileAppointments();
                else message('La bandeja de solicitudes no está habilitada en este servidor.', true);
            } catch (error) { message(error.message, true); }
        }
        if (root.UI) root.UI.setupHeader(kind === 'psicologia' ? 'Psicología' : 'Dentista');
        start();
    }
    const exported = {serialize, serializeUpdate, localDate, mount};
    if (typeof module !== 'undefined' && module.exports) module.exports = exported;
    else root.ClinicalUI = exported;
})(typeof window === 'undefined' ? globalThis : window);
