"""Solicitudes de cita de ciudadanos y su proyección para el personal del DIF."""
import base64
import binascii
from datetime import date, datetime, timezone
import os
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from flask import Response, Blueprint, current_app, g, jsonify, request
import requests
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge, UnsupportedMediaType

from .security import request_subject, trusted_role, WEB_ROLES
from .repository import public_key
from .validation import ClinicalError, uuid_value


MODULE_ROLES = {'psicologia': 'psicologo', 'dentista': 'dentista'}
PREFIX = {'psicologia': 'PS', 'dentista': 'DE'}
PROJECTION = 'id,usuario_id,modulo,nombre,telefono,fecha_preferida,estatus,creado_en'
DOCUMENTS = '/rest/v1/tramites_movil'
APPOINTMENTS = '/rest/v1/solicitudes_citas_movil'
bp = Blueprint('mobile_appointments', __name__, url_prefix='/api/citas-movil')


def folio(module, appointment_id):
    return f'{PREFIX[module]}-{appointment_id[:8].upper()}'


def invalid_payload():
    return ClinicalError('INVALID_APPOINTMENT', 'Revisa los datos de la solicitud de cita.', 422)


def appointment_values(body):
    if (not isinstance(body, dict) or set(body) != {'id', 'service', 'values', 'documents'}
            or not isinstance(body['service'], str)
            or body['service'] not in MODULE_ROLES):
        raise invalid_payload()
    appointment_id = uuid_value(body['id'], 'id')
    values = body['values']
    if (not isinstance(values, dict) or set(values) != {'nombre', 'telefono', 'fecha_preferida', 'motivo'}
            or not all(isinstance(value, str) and '\x00' not in value for value in values.values())):
        raise invalid_payload()
    values = {key: value.strip() for key, value in values.items()}
    if (not 2 <= len(values['nombre']) <= 120 or not re.fullmatch(r'[0-9]{10}', values['telefono'])
            or not 1 <= len(values['motivo']) <= 500
            or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', values['fecha_preferida'])):
        raise invalid_payload()
    try:
        date.fromisoformat(values['fecha_preferida'])
    except ValueError:
        raise invalid_payload() from None
    return appointment_id, body['service'], values


def validated_pdf(documents):
    if documents == []:
        return None
    error = ClinicalError('INVALID_PDF', 'Adjunta un PDF válido de hasta 3 MB.', 422)
    if not isinstance(documents, list) or len(documents) != 1:
        raise error
    item = documents[0]
    if not isinstance(item, dict) or set(item) != {'name', 'mimeType', 'base64'}:
        raise error
    name, encoded = item['name'], item['base64']
    if (item['mimeType'] != 'application/pdf' or not isinstance(name, str)
            or not 5 <= len(name) <= 120 or not name.lower().endswith('.pdf')
            or '/' in name or chr(92) in name or any(ord(char) < 32 for char in name)
            or not isinstance(encoded, str) or len(encoded) > 4 * 1024 * 1024):
        raise error
    try:
        content = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise error from None
    if not content.startswith(b'%PDF-') or not content.rstrip().endswith(b'%%EOF'):
        raise error
    return item


def service_key_headers(key):
    if key.startswith('sb_secret_'):
        return {'apikey': key}
    if not public_key(key) and re.fullmatch(r'[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+', key):
        return {'apikey': key, 'Authorization': f'Bearer {key}'}
    raise ClinicalError('SYNC_UNAVAILABLE', 'El envío de citas todavía no está disponible.', 503)


class AppointmentStore:
    def __init__(self, transport=None):
        self.transport = transport or requests

    def call(self, config_prefix, path, params, row=None, method=None):
        url = os.getenv(config_prefix + '_URL', '').rstrip('/')
        key = os.getenv(config_prefix + '_SERVICE_ROLE_KEY', '')
        parsed = urlsplit(url)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
                or parsed.path or parsed.query or parsed.fragment):
            raise ClinicalError('SYNC_UNAVAILABLE', 'El envío de citas todavía no está disponible.', 503)
        headers = service_key_headers(key)
        if row is not None:
            headers['Prefer'] = ('return=representation' if method == 'PATCH'
                                 else 'resolution=ignore-duplicates,return=representation')
        try:
            result = self.transport.request(method or ('GET' if row is None else 'POST'), url + path, headers=headers,
                                            params=params, json=row, timeout=(3, 8), allow_redirects=False)
            result.raise_for_status()
            if not 200 <= result.status_code < 300:
                raise ValueError('Unexpected status')
            rows = result.json()
            if not isinstance(rows, list) or not all(isinstance(item, dict) for item in rows):
                raise ValueError('Unexpected response')
            return rows
        except (requests.RequestException, ValueError):
            raise ClinicalError('SYNC_UNAVAILABLE', 'No se pudo sincronizar la cita. Intenta de nuevo.', 503) from None

    def get_document(self, user_id, module, appointment_id):
        rows = self.call('MOBILE_DOCUMENTS_SUPABASE', DOCUMENTS, {
            'id': f'eq.{appointment_id}', 'usuario_id': f'eq.{user_id}', 'tipo_tramite': f'eq.{module}',
            'select': 'documento', 'limit': '1',
        })
        return rows[0]['documento'] if rows else None

    def get_documents(self, user_id, module, appointment_ids):
        if not appointment_ids:
            return {}
        rows = self.call('MOBILE_DOCUMENTS_SUPABASE', DOCUMENTS, {
            'id': 'in.(' + ','.join(appointment_ids) + ')',
            'usuario_id': f'eq.{user_id}', 'tipo_tramite': f'eq.{module}',
            'select': 'id,values:documento->values', 'limit': str(len(appointment_ids)),
        })
        return {row['id']: {'values': row['values']} for row in rows}

    def add_document(self, user_id, module, appointment_id, document):
        self.call('MOBILE_DOCUMENTS_SUPABASE', DOCUMENTS, {'on_conflict': 'id'}, {
            'id': appointment_id, 'usuario_id': user_id, 'tipo_tramite': module,
            'estatus': 'Pendiente', 'documento': document,
        })
        return self.get_document(user_id, module, appointment_id)

    def add_projection(self, user_id, module, appointment_id, document):
        values = document['values']
        self.call('SUPABASE', APPOINTMENTS, {'on_conflict': 'id'}, {
            'id': appointment_id, 'usuario_id': user_id, 'modulo': module,
            'nombre': values['nombre'], 'telefono': values['telefono'],
            'fecha_preferida': values['fecha_preferida'], 'creado_en': document['createdAt'],
        })


def read_projections(repository, module, user_id=None, appointment_id=None, offset=0):
    filters = [('select', PROJECTION), ('modulo', 'eq.' + module),
               ('order', 'creado_en.desc,id.desc'), ('limit', '51'), ('offset', str(offset))]
    if user_id is not None:
        filters.append(('usuario_id', 'eq.' + user_id))
    if appointment_id is not None:
        filters.append(('id', 'eq.' + appointment_id))
    return repository._call('GET', APPOINTMENTS, filters)


def mobile_result(row, document):
    return {
        'id': row['id'], 'service': row['modulo'], 'userId': row['usuario_id'],
        'folio': folio(row['modulo'], row['id']), 'status': row['estatus'],
        'createdAt': row['creado_en'], 'sync': 'synced', 'documents': [],
        'values': dict(document['values'], nombre=row['nombre'], telefono=row['telefono'],
                       fecha_preferida=row['fecha_preferida']),
    }


@bp.before_request
def authenticate():
    if request.method == 'OPTIONS':
        return '', 204
    if not current_app.config.get('MOBILE_APPOINTMENTS_ENABLED'):
        raise ClinicalError('SYNC_UNAVAILABLE', 'La integración de citas todavía no está disponible.', 503)
    _, g.appointment_identity, g.appointment_repo = request_subject()


@bp.after_request
def private_response(response):
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


@bp.errorhandler(ClinicalError)
def controlled(error):
    return jsonify(error=error.message, code=error.code), error.status


@bp.errorhandler(BadRequest)
@bp.errorhandler(UnsupportedMediaType)
@bp.errorhandler(RequestEntityTooLarge)
def bad_input(error):
    return jsonify(error='Envía una solicitud JSON válida de hasta 8 KB.'), error.code


@bp.errorhandler(Exception)
def unexpected(error):
    current_app.logger.error('Mobile appointments failed (%s)', type(error).__name__)
    return jsonify(error='No se pudo completar la operación.'), 500


def subject_for_mobile():
    identity = g.appointment_identity
    profile = g.appointment_repo.profile(identity['id'])
    metadata = identity.get('app_metadata') or {}
    staff = metadata.get('role') if isinstance(metadata, dict) else None
    if (not profile or profile.get('id') != identity['id']
            or (isinstance(staff, str) and staff in WEB_ROLES) or profile.get('rol') in WEB_ROLES):
        raise ClinicalError('FORBIDDEN', 'Se requiere una cuenta móvil del DIF.', 403)
    return identity['id']


def store():
    return current_app.config.get('MOBILE_APPOINTMENT_STORE_FACTORY', AppointmentStore)()


@bp.post('/solicitudes')
def create_appointment():
    user_id = subject_for_mobile()
    request.max_content_length = 4 * 1024 * 1024 + 8192
    body = request.get_json()
    appointment_id, module, values = appointment_values(body)
    attachment = validated_pdf(body['documents'])
    if request.headers.get('Idempotency-Key') != appointment_id:
        raise invalid_payload()
    storage = store()
    document = storage.get_document(user_id, module, appointment_id)
    if document is None:
        today = datetime.now(ZoneInfo('America/Mexico_City')).date()
        if date.fromisoformat(values['fecha_preferida']) < today:
            raise invalid_payload()
        document = storage.add_document(user_id, module, appointment_id, {
            'values': values, 'createdAt': datetime.now(timezone.utc).isoformat(),
            'attachment': attachment,
        })
    if document is None or document.get('values') != values or document.get('attachment') != attachment:
        raise ClinicalError('CONFLICT', 'La solicitud no coincide con el folio original.', 409)
    storage.add_projection(user_id, module, appointment_id, document)
    rows = read_projections(g.appointment_repo, module, user_id, appointment_id)
    if not rows:
        raise ClinicalError('SYNC_UNAVAILABLE', 'La cita sigue pendiente de sincronizar.', 503)
    return jsonify(mobile_result(rows[0], document)), 201


def page_offset():
    value = request.args.get('offset', '0')
    if not re.fullmatch(r'[0-9]{1,7}', value):
        raise invalid_payload()
    return int(value)


@bp.get('/solicitudes/<module>')
def own_appointments(module):
    user_id = subject_for_mobile()
    if module not in MODULE_ROLES:
        raise invalid_payload()
    rows = read_projections(g.appointment_repo, module, user_id, offset=page_offset())
    documents = store().get_documents(user_id, module, [row['id'] for row in rows[:50]])
    result = []
    for row in rows[:50]:
        document = documents.get(row['id'])
        if document is None:
            raise ClinicalError('SYNC_UNAVAILABLE', 'No se pudieron recuperar los documentos de las citas.', 503)
        result.append(mobile_result(row, document))
    return jsonify(data=result, hasMore=len(rows) > 50)


def authorize_staff(module):
    identity = g.appointment_identity
    role = trusted_role(identity, g.appointment_repo.profile(identity['id']))
    if module not in MODULE_ROLES or role not in ('admin', MODULE_ROLES[module]):
        raise ClinicalError('FORBIDDEN', 'No tienes autorización para esta bandeja.', 403)


def staff_row(row):
    return {key: row[key] for key in ('id', 'nombre', 'telefono', 'fecha_preferida', 'estatus', 'creado_en')} | {
        'folio': folio(row['modulo'], row['id']),
    }


@bp.get('/bandeja/<module>')
def staff_appointments(module):
    authorize_staff(module)
    rows = read_projections(g.appointment_repo, module, offset=page_offset())
    return jsonify(data=[staff_row(row) for row in rows[:50]], hasMore=len(rows) > 50)


def staff_record(module, appointment_id):
    authorize_staff(module)
    appointment_id = uuid_value(appointment_id, 'id')
    rows = read_projections(g.appointment_repo, module, appointment_id=appointment_id)
    if not rows:
        raise ClinicalError('NOT_FOUND', 'No se encontró la solicitud.', 404)
    row = rows[0]
    document = store().get_document(row['usuario_id'], module, appointment_id)
    if document is None:
        raise ClinicalError('SYNC_UNAVAILABLE', 'El expediente no está disponible temporalmente.', 503)
    return row, document


@bp.route('/bandeja/<module>/<appointment_id>', methods=['GET', 'PATCH'])
def staff_detail(module, appointment_id):
    row, document = staff_record(module, appointment_id)
    if request.method == 'PATCH':
        request.max_content_length = 1024
        body = request.get_json()
        if not isinstance(body, dict) or set(body) != {'estatus'} or body['estatus'] not in ('aceptada', 'rechazada'):
            raise invalid_payload()
        status = body['estatus']
        if row['estatus'] != status:
            updated = store().call('SUPABASE', APPOINTMENTS, {
                'id': 'eq.' + row['id'], 'modulo': 'eq.' + module, 'estatus': 'eq.pendiente',
            }, {'estatus': status}, method='PATCH')
            if not updated:
                raise ClinicalError('CONFLICT', 'La solicitud ya fue resuelta. Actualiza la bandeja.', 409)
            row = updated[0]
    attachment = document.get('attachment')
    return jsonify(staff_row(row) | {
        'motivo': document['values']['motivo'],
        'documents': [{key: attachment[key] for key in ('name', 'mimeType')}] if attachment else [],
    })


@bp.get('/bandeja/<module>/<appointment_id>/documento')
def staff_pdf(module, appointment_id):
    _, document = staff_record(module, appointment_id)
    attachment = document.get('attachment')
    if not attachment:
        raise ClinicalError('NOT_FOUND', 'La solicitud no tiene un PDF.', 404)
    attachment = validated_pdf([attachment])
    return Response(base64.b64decode(attachment['base64']), mimetype='application/pdf', headers={
        'Content-Disposition': 'inline; filename="solicitud.pdf"',
        'X-Content-Type-Options': 'nosniff',
    })
