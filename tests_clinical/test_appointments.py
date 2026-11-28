import base64
import json
import unittest
from unittest.mock import patch

import requests
from flask import Flask

from clinical.appointments import APPOINTMENTS, DOCUMENTS, AppointmentStore, bp
from tests_clinical.fakes import ADMIN, PATIENT, RECORD, FakeRepository


OTHER = '00000000-0000-0000-0000-000000000004'


class FakePostgrest:
    def __init__(self):
        self.tables = {APPOINTMENTS: {}, DOCUMENTS: {}}
        self.fail_projection = False

    def request(self, method, url, *, headers, params, json=None, **kwargs):
        path = '/rest/v1/' + url.rsplit('/', 1)[-1]
        self.expected_headers(path, headers)
        rows = self.tables[path]
        if method == 'POST':
            if path == APPOINTMENTS and self.fail_projection:
                raise requests.Timeout()
            assert params == {'on_conflict': 'id'}
            assert 'resolution=ignore-duplicates' in headers['Prefer']
            if path == APPOINTMENTS:
                json = dict(json, estatus='pendiente')
            result = [] if json['id'] in rows else [json]
            rows.setdefault(json['id'], json)
        else:
            result = self.filtered(rows.values(), params)
            if method == 'PATCH':
                for row in result:
                    row.update(json)
        if dict(params).get('select') == 'id,values:documento->values':
            result = [dict(id=row['id'], values=row['documento']['values']) for row in result]
        response = requests.Response()
        response.status_code = 200
        response._content = self.encode(result)
        return response

    @staticmethod
    def expected_headers(path, headers):
        assert headers['apikey'] == ('sb_secret_document_fixture' if path == DOCUMENTS else 'sb_secret_dif_fixture')

    @staticmethod
    def encode(result):
        return json.dumps(result).encode('utf-8')

    @staticmethod
    def filtered(rows, filters):
        rows = list(rows)
        for key, value in dict(filters).items():
            if value.startswith('eq.'):
                rows = [row for row in rows if row.get(key) == value[3:]]
            elif value.startswith('in.('):
                rows = [row for row in rows if row.get(key) in value[4:-1].split(',')]
        return rows


class CitizenRepository(FakeRepository):
    def identity(self):
        if self.token in ('citizen', 'other'):
            return {'id': PATIENT if self.token == 'citizen' else OTHER, 'user_metadata': {'role': 'admin'}}
        return super().identity()

    def profile(self, user_id):
        if self.token in ('citizen', 'other'):
            return {'id': user_id, 'rol': None}
        return super().profile(user_id)

    def _call(self, method, path, filters):
        assert path == APPOINTMENTS and method == 'GET'
        return FakePostgrest.filtered(self.store.tables[path].values(), filters)


class AppointmentsTest(unittest.TestCase):
    def setUp(self):
        self.db = FakePostgrest()
        app = Flask(__name__)
        app.config.update(
            TESTING=True, MOBILE_APPOINTMENTS_ENABLED=True,
            CLINICAL_REPOSITORY_FACTORY=lambda token: CitizenRepository(token, self.db),
            MOBILE_APPOINTMENT_STORE_FACTORY=lambda: AppointmentStore(self.db),
        )
        app.register_blueprint(bp)
        self.client = app.test_client()
        env = patch.dict('os.environ', {
            'SUPABASE_URL': 'https://dif.example.test',
            'SUPABASE_SERVICE_ROLE_KEY': 'sb_secret_dif_fixture',
            'MOBILE_DOCUMENTS_SUPABASE_URL': 'https://documentos.example.test',
            'MOBILE_DOCUMENTS_SUPABASE_SERVICE_ROLE_KEY': 'sb_secret_document_fixture',
        })
        env.start()
        self.addCleanup(env.stop)

    def post(self, module, id=RECORD, token='citizen', documents=None, **changes):
        values = dict(nombre='Nombre ficticio', telefono='5555555555',
                      fecha_preferida='2099-01-10', motivo='Motivo ficticio y privado')
        values.update(changes)
        return self.client.post('/api/citas-movil/solicitudes',
                                headers={'Authorization': f'Bearer {token}', 'Idempotency-Key': id},
                                json=dict(id=id, service=module, values=values, documents=documents or []))

    def get(self, path, token):
        return self.client.get('/api/citas-movil/' + path, headers={'Authorization': f'Bearer {token}'})

    def test_pdf_requires_valid_signature_and_staff_access(self):
        pdf = b'%PDF-1.4\n%%EOF\n'
        attachment = dict(name='respaldo.pdf', mimeType='application/pdf',
                          base64=base64.b64encode(pdf).decode())
        self.assertEqual(self.post('dentista', documents=[dict(attachment, base64='aGVsbG8=')]).status_code, 422)
        self.assertEqual(self.post('dentista', documents=[attachment]).status_code, 201)
        path = 'bandeja/dentista/' + RECORD
        self.assertEqual(self.get(path, 'dentista').json['documents'],
                         [dict(name='respaldo.pdf', mimeType='application/pdf')])
        response = self.get(path + '/documento', 'dentista')
        self.assertEqual(response.mimetype, 'application/pdf')
        self.assertEqual(response.data, pdf)
        self.assertEqual(self.get(path + '/documento', 'psicologo').status_code, 403)
        self.assertEqual(self.get(path + '/documento', 'citizen').status_code, 403)

    def test_both_modules_are_visible_in_the_correct_inbox(self):
        for service, record, staff, prefix in [('psicologia', RECORD, 'psicologo', 'PS'),
                                               ('dentista', ADMIN, 'dentista', 'DE')]:
            saved = self.post(service, record)
            self.assertEqual(saved.status_code, 201, saved.json)
            self.assertEqual(saved.json['userId'], PATIENT)
            self.assertTrue(saved.json['folio'].startswith(prefix + '-'))
            self.assertEqual(self.get('solicitudes/' + service, 'citizen').json['data'], [saved.json])
            self.assertEqual(self.get('solicitudes/' + service, 'other').json['data'], [])
            inbox = self.get('bandeja/' + service, staff)
            self.assertEqual(inbox.status_code, 200)
            self.assertEqual(inbox.json['data'][0], dict(
                id=record, creado_en=saved.json['createdAt'], folio=saved.json['folio'], nombre='Nombre ficticio', telefono='5555555555',
                fecha_preferida='2099-01-10', estatus='pendiente',
            ))
            wrong_area = 'dentista' if staff == 'psicologo' else 'psicologo'
            self.assertEqual(self.get('bandeja/' + service, wrong_area).status_code, 403)
            self.assertEqual(self.get('bandeja/' + service, 'citizen').status_code, 403)
            self.assertNotIn('motivo', self.db.tables[APPOINTMENTS][record])
            detail_path = 'bandeja/' + service + '/' + record
            self.assertEqual(self.get(detail_path, staff).json['motivo'], 'Motivo ficticio y privado')
            self.assertEqual(self.get(detail_path, wrong_area).status_code, 403)
            endpoint = '/api/citas-movil/' + detail_path
            headers = {'Authorization': 'Bearer ' + staff}
            resolved = self.client.patch(endpoint, headers=headers, json={'estatus': 'aceptada'})
            self.assertEqual(resolved.status_code, 200)
            self.assertEqual(self.get('solicitudes/' + service, 'citizen').json['data'][0]['status'], 'aceptada')
            self.assertEqual(self.client.patch(endpoint, headers=headers, json={'estatus': 'rechazada'}).status_code, 409)
            self.assertEqual(self.db.tables[DOCUMENTS][record]['documento']['values']['motivo'],
                             'Motivo ficticio y privado')

    def test_projection_failure_can_be_retried_without_duplicates(self):
        self.db.fail_projection = True
        self.assertEqual(self.post('dentista').status_code, 503)
        self.assertEqual(len(self.db.tables[DOCUMENTS]), 1)
        self.assertEqual(self.get('solicitudes/dentista', 'citizen').json['data'], [])
        self.db.fail_projection = False
        self.assertEqual(self.post('dentista').status_code, 201)
        self.assertEqual(self.post('dentista').status_code, 201)
        self.assertEqual(self.post('dentista', motivo='Otro motivo').status_code, 409)
        self.assertEqual(self.post('dentista', token='other').status_code, 409)
        self.assertEqual(len(self.db.tables[DOCUMENTS]), 1)
        self.assertEqual(len(self.db.tables[APPOINTMENTS]), 1)

    def test_invalid_input_is_never_written(self):
        self.assertEqual(self.post('dentista', token='anonymous').status_code, 401)
        self.assertEqual(self.post('dentista', token='dentista').status_code, 403)
        self.assertEqual(self.post('desayunos').status_code, 422)
        self.assertEqual(self.post('dentista', fecha_preferida='2099-02-30').status_code, 422)
        self.assertEqual(self.post('dentista', fecha_preferida='2000-01-01').status_code, 422)
        self.assertEqual(self.post('dentista', telefono='123').status_code, 422)
        self.assertFalse(self.db.tables[DOCUMENTS])
