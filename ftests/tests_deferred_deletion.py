'''	Deferred deletion and storage reconciliation in the client (oak-tree/medical-imaging/sonador-client#53).

	Two kinds of test case:

	*	`DeferredDeletionContractTestCase` and `ReconcileRunContractTestCase` need no server. They read
		the answers of contract S-8 of oak-tree/medical-imaging/imaging-development-env#108 through a
		fake imaging server, for what a live server is hard to make answer on demand: each refusal,
		a run that finishes with a failed key, a stopped run and a list read while the run is listing.
	*	`DeferredDeletionServerTestCase` and `ReconcileServerTestCase` run against the imaging server of
		the environment (`SONADOR_URL`, `SONADOR_APITOKEN`, `SONADOR_IMAGING_SERVER`) and upload their
		own synthetic studies. They find out what the server offers: a server without deferred deletion
		(no `/sonador/storage` route) runs the cases for a server without the capability, and one with
		it runs the others. `SONADOR_TEST_DEFERRED` states what a server with the routes does:
		`enabled` (the default), `disabled` (`Enable` is false, so a deferred request is handled as a
		synchronous one) or `inactive` (enabled, but a condition of activation does not hold). `SONADOR_TEST_MAX_OPEN_JOBS` gives the server's `MaxOpenJobs`, for the
		admission case. The reconciliation case removes every candidate of the store, so it runs only on
		a disposable store named by `SONADOR_TEST_RECONCILE_DISPOSABLE` (the imaging server id) with the
		store's S3 settings, and needs `ReconcileMinimumAgeSeconds` of 0 on that server so that the
		orphans it writes are candidates.
'''
import io, os, json, time, unittest, uuid

import requests

from ..errors import AdmissionLimitError, DeferredDeleteNotActiveError, OpenJobError, ResourcesRefusedError, \
	DeletionJobRefused, StorageInactiveError, StorageMismatchError, RunUnfinishedError, RemovalRequestedError, \
	StorageRefused, CapabilityAbsentError, ReconcileFinishedWithFailures, ReconcileRunStopped
from ..imaging.orthanc.jobs import DeletionJob, DeletionSubmission, DELETION_JOB_PURGED, DELETION_JOB_CANCELLED
from ..imaging.orthanc.storage import ReconcileRun, RESULT_SUCCESS, RESULT_FINISHED_WITH_FAILURES, RESULT_STOPPED
from ..servers import SonadorImagingServer
from ..servers.base import OrthancServerBase
from ..test import SonadorBaseTestCase

from client.errors import ClientOperationError
from client.remote import request_client_error


# A fake imaging server: answers by (method, path)

class FakeResponse(object):
	def __init__(self, status_code, body=None, headers=None, url=''):
		self.status_code = status_code
		self.ok = status_code < 400
		self.headers = requests.structures.CaseInsensitiveDict(headers or {})
		self.content = json.dumps(body).encode() if body is not None else b''
		self.request = type('Request', (), {'url': url})()

	def json(self):
		if not self.content:
			raise ValueError('no body')
		return json.loads(self.content)


class FakePacs(object):
	server_label = 'fake'
	server = None
	tools_endpoint = 'tools'

	def __init__(self, answers):
		self.answers = answers
		self.sent = []

	def orthanc_apiurl(self, endpoint, query_params=''):
		return endpoint

	def orthanc_request_headers(self, headers=None, **kwargs):
		return dict(headers or {})

	def _send(self, method, url, error_msg=None, **kwargs):
		path = url.split('?')[0]
		self.sent.append((method, path, kwargs.get('json'), kwargs.get('params'), kwargs.get('headers')))
		answer = self.answers[(method, path)]
		r = answer.pop(0) if isinstance(answer, list) else answer
		if isinstance(r, Exception):
			raise r
		if not r.ok:
			error_msg(r) if callable(error_msg) else request_client_error(error_msg, r)
		return r

	def _request_get(self, url, error_msg=None, **kwargs):
		return self._send('GET', url, error_msg, **kwargs)

	def _request_post(self, url, error_msg=None, **kwargs):
		return self._send('POST', url, error_msg, **kwargs)

	deletion_answer = OrthancServerBase.deletion_answer
	get_deletion_job = OrthancServerBase.get_deletion_job
	get_deletion_submission = OrthancServerBase.get_deletion_submission
	bulk_delete = SonadorImagingServer.bulk_delete
	storage_status = OrthancServerBase.storage_status
	reconcile_storage = OrthancServerBase.reconcile_storage
	get_reconcile_run = OrthancServerBase.get_reconcile_run
	s3_deferred_delete_status = OrthancServerBase.s3_deferred_delete_status
	s3_deferred_delete_key_status = OrthancServerBase.s3_deferred_delete_key_status


def refusal(status, reason, headers=None, **extra):
	return FakeResponse(status, dict({'Message': 'refused: %s' % reason, 'Reason': reason}, **extra), headers=headers)


RUN = '/sonador/storage/reconcile/r1'


def run_body(state, outcomes=None, removal=True, **extra):
	body = {'ID': 'r1', 'Path': RUN, 'State': state, 'StoppedFrom': None, 'Error': None, 'MinimumAgeSeconds': 86400,
		'Counts': {'Referenced': 5, 'Candidates': 2, 'Protected': 0, 'Foreign': 1},
		'Removal': {'RequestedAt': '2026-12-02T00:00:00+00:00', 'MinimumAgeSeconds': 86400,
			'Outcomes': dict({'Removed': 0, 'Absent': 0, 'Skipped': 0, 'Failed': 0, 'Pending': 0}, **(outcomes or {}))} if removal else None}
	body.update(extra)
	return body


class DeferredDeletionContractTestCase(unittest.TestCase):
	'''	The client's reading of the deletion routes' answers
	'''
	def test_each_refusal_raises_its_own_error_with_the_servers_explanation(self):
		cases = (
			(refusal(503, 'admission-limit', headers={'Retry-After': '30'}), AdmissionLimitError, 30),
			(refusal(503, 'not-active', headers={'Retry-After': '30'}), DeferredDeleteNotActiveError, 30),
			(refusal(409, 'open-job', ID='j1', Path='/sonador/deletions/j1'), OpenJobError, None),
			(refusal(404, 'unknown-resources', Resources=['a', 'b']), ResourcesRefusedError, None),
			(refusal(403, 'forbidden-resources', Resources=['c']), ResourcesRefusedError, None),
		)
		for answer, cls, retry_after in cases:
			pacs = FakePacs({('POST', 'tools/bulk-delete'): answer})
			with self.assertRaises(cls) as ctx:
				pacs.bulk_delete(['a', 'b'], asynchronous=True)
			err = ctx.exception
			self.assertIsInstance(err, ClientOperationError)
			self.assertEqual((err.reason, err.retry_after), (answer.json()['Reason'], retry_after))
			self.assertIn('refused: %s' % err.reason, str(err))
			# A refused deferred request is not sent again as a synchronous one
			self.assertEqual([s[2]['Asynchronous'] for s in pacs.sent], [True])
		self.assertEqual(err.resources, ['c'])

	def test_an_open_job_names_the_job(self):
		pacs = FakePacs({('POST', 'tools/bulk-delete'): refusal(409, 'open-job', ID='j1', Path='/sonador/deletions/j1')})
		with self.assertRaises(OpenJobError) as ctx:
			pacs.bulk_delete(['s'])
		self.assertEqual((ctx.exception.job_id, ctx.exception.job_path), ('j1', '/sonador/deletions/j1'))

	def test_the_answer_decides_what_is_returned(self):
		job = {'ID': 'j1', 'Path': '/sonador/deletions/j1', 'State': 'accepted', 'InstancesRemoved': 1, 'InstancesRemaining': 3}
		pacs = FakePacs({('GET', '/sonador/deletions/j1'): FakeResponse(200, job),
			('GET', '/sonador/deletion-submissions/s1'): FakeResponse(200, {'ID': 's1', 'State': 'open', 'Jobs': []})})
		self.assertIsInstance(pacs.deletion_answer(FakeResponse(202, {'ID': 'j1', 'Path': '/sonador/deletions/j1'})), DeletionJob)
		self.assertIsInstance(pacs.deletion_answer(FakeResponse(202, {'ID': 's1', 'Path': '/sonador/deletion-submissions/s1'})),
			DeletionSubmission)
		r = FakeResponse(200, {})
		self.assertIs(pacs.deletion_answer(r), r)
		self.assertEqual(pacs.get_deletion_job('j1').progress, 25)

	def test_an_accepted_delete_is_kept_when_its_details_cannot_be_read(self):
		for detail in (refusal(403, 'forbidden'), requests.ConnectionError('connection reset')):
			pacs = FakePacs({('GET', '/sonador/deletions/j1'): detail})
			job = pacs.deletion_answer(FakeResponse(202, {'ID': 'j1', 'Path': '/sonador/deletions/j1'}))
			self.assertIsInstance(job, DeletionJob)
			self.assertEqual((job.pk, job.path, job.status), ('j1', '/sonador/deletions/j1', None))
			self.assertIsNotNone(job.detail_error)
			self.assertEqual([(m, p) for m, p, *_ in pacs.sent], [('GET', '/sonador/deletions/j1')])   # nothing resent

	def test_an_accepted_bulk_submission_is_kept_when_its_details_cannot_be_read(self):
		for detail in (refusal(403, 'forbidden'), requests.ConnectionError('connection reset')):
			pacs = FakePacs({('POST', 'tools/bulk-delete'): FakeResponse(202, {'ID': 's1', 'Path': '/sonador/deletion-submissions/s1'},
				headers={'Location': '/sonador/deletion-submissions/s1'}), ('GET', '/sonador/deletion-submissions/s1'): detail})
			sub = pacs.bulk_delete(['a', 'b'], asynchronous=True)
			self.assertIsInstance(sub, DeletionSubmission)
			self.assertEqual((sub.pk, sub.path, sub.closed), ('s1', '/sonador/deletion-submissions/s1', False))
			self.assertIsNotNone(sub.detail_error)
			self.assertEqual([(m, p) for m, p, *_ in pacs.sent], [('POST', 'tools/bulk-delete'), ('GET', '/sonador/deletion-submissions/s1')])

	def test_job_actions_use_the_deletion_routes(self):
		job = {'ID': 'j1', 'Path': '/sonador/deletions/j1', 'State': 'conflict',
			'Conflict': {'Revision': 3, 'Instances': [{'ID': 'i', 'Kind': 'replaced'}]},
			'Holds': [{'Epoch': 'e1', 'Step': ['i1'], 'LateStep': 'possible', 'ReleasedBy': ''}]}
		answers = {('GET', '/sonador/deletions/j1'): FakeResponse(200, job)}
		for action in ('cancel', 'pause', 'resume', 'retry', 'release-hold'):
			answers[('POST', '/sonador/deletions/j1/%s' % action)] = FakeResponse(200, job)
		pacs = FakePacs(answers)
		j = pacs.get_deletion_job('j1')
		self.assertEqual((j.conflict_revision, j.holds[0].epoch, j.holds[0].late_step, j.holds[0].held), (3, 'e1', 'possible', True))
		j.cancel(); j.pause(); j.resume(); j.retry(); j.retry('leave'); j.release_hold('e1')
		posts = [(p, b) for m, p, b, _, _ in pacs.sent if m == 'POST']
		self.assertEqual(posts, [('/sonador/deletions/j1/cancel', {}), ('/sonador/deletions/j1/pause', {}),
			('/sonador/deletions/j1/resume', {}), ('/sonador/deletions/j1/retry', {}),
			('/sonador/deletions/j1/retry', {'Revision': 3, 'Resolution': 'leave'}),
			('/sonador/deletions/j1/release-hold', {'Epoch': 'e1'})])
		self.assertFalse(any(p.startswith('/jobs') for _, p, *_ in pacs.sent))
		with self.assertRaises(ValueError):
			j.retry('discard')

	def test_a_changed_conflict_is_refused_with_the_current_one(self):
		pacs = FakePacs({('GET', '/sonador/deletions/j1'): FakeResponse(200, {'ID': 'j1', 'State': 'conflict', 'Conflict': {'Revision': 1}}),
			('POST', '/sonador/deletions/j1/retry'): refusal(409, 'conflict-changed', Conflict={'Revision': 2})})
		with self.assertRaises(DeletionJobRefused) as ctx:
			pacs.get_deletion_job('j1').retry('include')
		self.assertEqual(ctx.exception.conflict, {'Revision': 2})

	def test_a_submission_closes_when_every_job_is_purged_or_cancelled(self):
		open_ = {'ID': 's1', 'State': 'open', 'Outcome': None, 'Jobs': [{'ID': 'j1', 'State': 'superseded', 'EffectiveJob': 'j2'}]}
		closed = dict(open_, State='closed', Outcome='mixed')
		pacs = FakePacs({('GET', '/sonador/deletion-submissions/s1'): [FakeResponse(200, open_), FakeResponse(200, closed)]})
		sub = pacs.get_deletion_submission('s1').wait(timeout=5, interval=0)
		self.assertEqual((sub.closed, sub.outcome), (True, 'mixed'))

	def test_a_missing_route_is_an_absent_capability(self):
		pacs = FakePacs({('GET', '/sonador/storage'): FakeResponse(404, None), ('GET', '/s3/deferred-delete/status'): FakeResponse(404, None)})
		for call in (pacs.storage_status, pacs.s3_deferred_delete_status):
			with self.assertRaises(CapabilityAbsentError):
				call()


class ReconcileRunContractTestCase(unittest.TestCase):
	'''	What the client reports for a run (FR-9): success, finished with failures and stopped
	'''
	def pacs(self, *bodies, page=None):
		answers = {('GET', RUN): [FakeResponse(200, b) for b in bodies]}
		if page is not None:
			answers[('GET', RUN)] = [FakeResponse(200, b) for b in page]
		return FakePacs(answers)

	def test_finished_with_no_failure_is_success(self):
		pacs = self.pacs(run_body('removing'), run_body('finished', {'Removed': 1, 'Skipped': 1}))
		run = pacs.get_reconcile_run('r1').follow(interval=0)
		self.assertEqual(run.result, RESULT_SUCCESS)

	def test_finished_with_a_failed_key_is_not_success(self):
		pacs = self.pacs(run_body('finished', {'Removed': 1, 'Failed': 1}))
		run = pacs.get_reconcile_run('r1')
		self.assertEqual(run.result, RESULT_FINISHED_WITH_FAILURES)
		with self.assertRaises(ReconcileFinishedWithFailures) as ctx:
			run.follow(interval=0)
		self.assertEqual(ctx.exception.failed, 1)

	def test_a_stopped_run_is_stopped_and_never_a_finished_removal(self):
		pacs = self.pacs(run_body('stopped', StoppedFrom='removing', Error='storage-identity: no live worker'))
		run = pacs.get_reconcile_run('r1')
		self.assertEqual(run.result, RESULT_STOPPED)
		with self.assertRaises(ReconcileRunStopped) as ctx:
			run.follow(interval=0)
		self.assertEqual((ctx.exception.stopped_from, ctx.exception.error), ('removing', 'storage-identity: no live worker'))
		self.assertNotIsInstance(ctx.exception, ReconcileFinishedWithFailures)

	def test_a_report_with_no_removal_ends_when_complete(self):
		pacs = self.pacs(run_body('running', removal=False), run_body('complete', removal=False))
		self.assertEqual(pacs.get_reconcile_run('r1').follow(interval=0).state, 'complete')

	def test_lists_are_read_to_their_end_through_next_and_end(self):
		pages = [run_body('complete', removal=False),
			{'List': 'candidates', 'Items': [{'Name': 'a'}], 'Next': 'a', 'End': False},
			{'List': 'candidates', 'Items': [{'Name': 'b'}], 'Next': None, 'End': True}]
		pacs = self.pacs(page=pages)
		listed = pacs.get_reconcile_run('r1').read_list('candidates', limit=1)
		self.assertEqual(([i['Name'] for i in listed], listed.complete), (['a', 'b'], True))
		self.assertEqual([s[3] for s in pacs.sent[1:]], [{'list': 'candidates', 'limit': 1},
			{'list': 'candidates', 'limit': 1, 'since': 'a'}])

	def test_a_list_read_while_the_run_is_listing_is_not_complete(self):
		pages = [run_body('running', removal=False),
			{'List': 'candidates', 'Items': [{'Name': 'a'}], 'Next': 'a', 'End': False},
			{'List': 'candidates', 'Items': [], 'Next': 'a', 'End': False}]
		listed = self.pacs(page=pages).get_reconcile_run('r1').read_list('candidates')
		self.assertEqual(([i['Name'] for i in listed], listed.complete), (['a'], False))

	def test_removal_needs_the_statement_and_sends_no_names(self):
		pacs = FakePacs({('GET', RUN): [FakeResponse(200, run_body('complete', removal=False)), FakeResponse(200, run_body('removing'))],
			('POST', RUN + '/remove'): FakeResponse(202, {'ID': 'r1', 'Path': RUN})})
		run = pacs.get_reconcile_run('r1')
		with self.assertRaises(ValueError):
			run.remove()
		self.assertFalse(any(m == 'POST' for m, *_ in pacs.sent))
		run.remove(single_database=True, minimum_age_seconds=172800)
		self.assertEqual([b for m, p, b, _, _ in pacs.sent if m == 'POST'], [{'SingleDatabase': True, 'MinimumAgeSeconds': 172800}])

	def test_reconciliation_refusals(self):
		cases = (
			(('POST', RUN + '/remove'), refusal(409, 'removal-requested', Removal={'MinimumAgeSeconds': 7200}), RemovalRequestedError),
			(('POST', RUN + '/remove'), refusal(409, 'storage-mismatch'), StorageMismatchError),
			(('POST', RUN + '/remove'), refusal(400, 'statement-required'), StorageRefused),
			(('POST', RUN + '/remove'), refusal(503, 'storage-inactive'), StorageInactiveError),
			(('POST', RUN + '/resume'), refusal(409, 'run-unfinished', ID='r0', Path='/sonador/storage/reconcile/r0'), RunUnfinishedError),
		)
		for key, answer, cls in cases:
			pacs = FakePacs({('GET', RUN): FakeResponse(200, run_body('complete', removal=False)), key: answer})
			run = pacs.get_reconcile_run('r1')
			with self.assertRaises(cls) as ctx:
				run.remove(single_database=True) if key[1].endswith('remove') else run.resume()
			self.assertEqual(ctx.exception.reason, answer.json()['Reason'])
		self.assertEqual(ctx.exception.run_id, 'r0')

	def test_key_states_keep_unknown_apart_from_absent(self):
		keys = [{'Key': 'a', 'State': 'absent'}, {'Key': 'b', 'State': 'unknown', 'Reason': 'bucket-unreachable'}]
		pacs = FakePacs({('POST', '/s3/deferred-delete/keys/status'): FakeResponse(200, {'Keys': keys})})
		self.assertEqual([k['State'] for k in pacs.s3_deferred_delete_key_status(['a', 'b'])], ['absent', 'unknown'])
		with self.assertRaises(ValueError):
			pacs.s3_deferred_delete_key_status(['k'] * 1001)


# Against a server

def synthetic_study(patient_id, series=1, per_series=2):
	'''	DICOM instances of one new study, as bytes
	'''
	from pydicom.dataset import Dataset, FileMetaDataset
	from pydicom.uid import generate_uid, ExplicitVRLittleEndian
	study, files = generate_uid(), []
	for s in range(series):
		series_uid = generate_uid()
		for i in range(per_series):
			meta = FileMetaDataset()
			meta.MediaStorageSOPClassUID = '1.2.840.10008.5.1.4.1.1.7'
			meta.MediaStorageSOPInstanceUID = generate_uid()
			meta.TransferSyntaxUID = ExplicitVRLittleEndian
			ds = Dataset()
			ds.file_meta = meta
			ds.SOPClassUID, ds.SOPInstanceUID = meta.MediaStorageSOPClassUID, meta.MediaStorageSOPInstanceUID
			ds.PatientID, ds.PatientName = patient_id, 'CLIENT53^' + patient_id
			ds.StudyInstanceUID, ds.SeriesInstanceUID, ds.Modality, ds.InstanceNumber = study, series_uid, 'OT', i + 1
			buf = io.BytesIO()
			try:
				ds.save_as(buf, enforce_file_format=True)
			except TypeError:
				ds.is_little_endian, ds.is_implicit_VR = True, False
				ds.save_as(buf, write_like_original=False)
			files.append(buf.getvalue())
	return files


class ServerTestMixin(object):

	@classmethod
	def setUpClass(cls):
		if not os.environ.get('SONADOR_IMAGING_SERVER'):
			raise unittest.SkipTest('SONADOR_IMAGING_SERVER is not set')

	def setUp(self):
		self.iserver = self.getImageServer()
		try:
			self.iserver.storage_status()
			self.capability = os.environ.get('SONADOR_TEST_DEFERRED', 'enabled')
		except CapabilityAbsentError:
			self.capability = 'absent'

	def needs(self, capability):
		if self.capability != capability:
			self.skipTest('needs a server where deferred deletion is %s (this one: %s)' % (capability, self.capability))

	def upload_study(self, series=1, per_series=2):
		parents = None
		for data in synthetic_study('C53-' + uuid.uuid4().hex[:8], series=series, per_series=per_series):
			parents = self.iserver._request_post(self.iserver.orthanc_apiurl('instances'), data=data,
				headers=self.iserver.orthanc_request_headers(headers={'Content-Type': 'application/dicom'})).json()
		return self.iserver.get_study(parents['ParentStudy'])

	def assertGone(self, study, timeout=60):
		deadline = time.monotonic() + timeout
		while time.monotonic() < deadline:
			r = requests.get(self.iserver.orthanc_apiurl(study.resource_url), headers=self.iserver.orthanc_request_headers(),
				verify=self.iserver.verify_ssl())
			if r.status_code == 404:
				return
			time.sleep(1)
		self.fail('%s is still present' % study.resource_url)


class DeferredDeletionServerTestCase(ServerTestMixin, SonadorBaseTestCase):

	def test_delete_without_the_argument_is_unchanged(self):
		study = self.upload_study()
		r = study.delete()
		self.assertIsInstance(r, requests.Response)
		self.assertEqual(r.status_code, 200)
		self.assertGone(study, timeout=5)

	def test_without_the_capability_an_asynchronous_delete_removes_the_resource(self):
		self.needs('absent')
		study = self.upload_study()
		r = study.delete(asynchronous=True)
		self.assertIsInstance(r, requests.Response)
		self.assertEqual(r.status_code, 200)
		self.assertGone(study, timeout=5)
		with self.assertRaises(CapabilityAbsentError):
			self.iserver.fetch_deletion_jobs()

	def test_an_asynchronous_delete_returns_its_deletion_job(self):
		self.needs('enabled')
		study = self.upload_study(series=2)
		job = study.delete(asynchronous=True)
		self.assertIsInstance(job, DeletionJob)
		self.assertEqual((job.level, job.resource), ('Study', study.pk))
		self.assertEqual(study.delete(asynchronous=True).pk, job.pk)            # a repeated request: the same job
		with self.assertRaises(OpenJobError) as ctx:
			study.delete()                                                       # a synchronous delete while it is open
		self.assertEqual(ctx.exception.job_id, job.pk)
		self.assertIn(job.pk, [j.pk for j in self.iserver.fetch_deletion_jobs()])
		self.assertEqual(job.wait(timeout=300, interval=1).status, DELETION_JOB_PURGED)
		self.assertTrue(job.storage.get('Identity'))
		self.assertGone(study)

	def test_a_delete_through_the_management_route_is_deferred(self):
		self.needs('enabled')
		study = self.upload_study()
		job = study.dicomweb_delete(asynchronous=True)
		self.assertIsInstance(job, DeletionJob)
		self.assertEqual(job.resource, study.pk)
		job.wait(timeout=300, interval=1)
		self.assertGone(study)

	def test_job_actions(self):
		self.needs('enabled')
		busy, waiting = self.upload_study(series=3, per_series=10), self.upload_study()
		first = busy.delete(asynchronous=True)
		second = waiting.delete(asynchronous=True)
		# The worker runs one job at a time: the second waits, and can be cancelled before its first step
		self.assertEqual(second.refresh().status, 'accepted')
		self.assertEqual(second.cancel().status, DELETION_JOB_CANCELLED)
		# Paused once its worker holds it; refused until then
		deadline = time.monotonic() + 60
		while True:
			try:
				first.pause()
				break
			except DeletionJobRefused:
				if time.monotonic() > deadline:
					raise
				time.sleep(0.2)
		self.assertEqual(first.refresh().status, 'paused')
		with self.assertRaises(DeletionJobRefused) as ctx:
			first.release_hold('no-such-epoch')
		self.assertEqual(ctx.exception.http_code, 404)
		with self.assertRaises(DeletionJobRefused):
			first.retry()                                                         # nothing to retry
		first.resume()
		self.assertEqual(first.wait(timeout=300, interval=1).status, DELETION_JOB_PURGED)
		self.assertEqual(self.iserver.get_study(waiting.pk).pk, waiting.pk)      # cancelled: still there
		waiting.delete()

	def test_a_bulk_delete_returns_a_submission_that_closes(self):
		self.needs('enabled')
		studies = [self.upload_study() for _ in range(2)]
		sub = self.iserver.bulk_delete([s.pk for s in studies], asynchronous=True, priority=1)
		self.assertIsInstance(sub, DeletionSubmission)
		self.assertEqual(len(sub.jobs), 2)
		self.assertEqual(sub.wait(timeout=300, interval=1).outcome, DELETION_JOB_PURGED)
		for s in studies:
			self.assertGone(s)

	def test_a_bulk_delete_naming_an_unknown_resource_is_refused_as_a_whole(self):
		self.needs('enabled')
		study = self.upload_study()
		unknown = '00000000-00000000-00000000-00000000-00000000'
		with self.assertRaises(ResourcesRefusedError) as ctx:
			self.iserver.bulk_delete([study.pk, unknown], asynchronous=True)
		self.assertIn(unknown, ctx.exception.resources)
		self.assertEqual(self.iserver.get_study(study.pk).pk, study.pk)
		study.delete()

	def test_the_admission_limit_raises_its_error(self):
		self.needs('enabled')
		limit = os.environ.get('SONADOR_TEST_MAX_OPEN_JOBS')
		if not limit:
			self.skipTest('SONADOR_TEST_MAX_OPEN_JOBS is not set')
		studies = [self.upload_study(per_series=1) for _ in range(int(limit) + 1)]
		with self.assertRaises(AdmissionLimitError) as ctx:
			self.iserver.bulk_delete([s.pk for s in studies], asynchronous=True)
		self.assertTrue(ctx.exception.retry_after)
		for s in studies:
			self.assertEqual(self.iserver.get_study(s.pk).pk, s.pk)              # nothing removed, no fallback
			s.delete()

	def test_with_deferred_deletion_disabled_an_asynchronous_delete_removes_the_resource(self):
		self.needs('disabled')
		study = self.upload_study()
		r = study.delete(asynchronous=True)
		self.assertIsInstance(r, requests.Response)
		self.assertEqual(r.status_code, 200)
		self.assertGone(study, timeout=5)

	def test_not_active_raises_its_error(self):
		self.needs('inactive')
		study = self.upload_study()
		with self.assertRaises(DeferredDeleteNotActiveError) as ctx:
			study.delete(asynchronous=True)
		self.assertTrue(ctx.exception.server_message)
		self.assertTrue(ctx.exception.retry_after)
		self.assertEqual(self.iserver.get_study(study.pk).pk, study.pk)          # no synchronous fallback
		study.delete()

	def test_the_guard(self):
		self.needs('enabled')
		status = self.iserver.deletion_guard_status()
		self.assertTrue(status['Installed'] and status['Enabled'])
		with self.assertRaises(DeletionJobRefused) as ctx:
			self.iserver.disable_deletion_guard()
		self.assertEqual(ctx.exception.reason, 'guard-in-use')


class StorageServerTestCase(ServerTestMixin, SonadorBaseTestCase):
	'''	Read-only: the storage status and the queued-removal status
	'''
	def setUp(self):
		super().setUp()
		if self.capability == 'absent':
			self.skipTest('the server has no storage provider routes')

	def test_storage_status(self):
		status = self.iserver.storage_status()
		self.assertTrue(status.active and status.agreed and status.identity, status.json)

	def test_queued_removal_routes_exist_only_on_orthanc_s3(self):
		try:
			status = self.iserver.s3_deferred_delete_status()
		except CapabilityAbsentError:
			return
		self.assertIn('QueueLength', status)


DISPOSABLE = 'SONADOR_TEST_RECONCILE_DISPOSABLE'
DISPOSABLE_S3 = ('SONADOR_TEST_RECONCILE_S3_ENDPOINT', 'SONADOR_TEST_RECONCILE_S3_ACCESS_KEY',
	'SONADOR_TEST_RECONCILE_S3_SECRET_KEY', 'SONADOR_TEST_RECONCILE_S3_BUCKET')


def disposable_store_configured():
	'''	Reconciliation removes every candidate of the store it runs on, not only what a test wrote. It
		runs only when `SONADOR_TEST_RECONCILE_DISPOSABLE` names the imaging server under test, which
		states that its store is disposable, and the S3 settings of that store are given, so that the
		test can write its own orphans there.
	'''
	target = os.environ.get(DISPOSABLE)
	return bool(target) and target == os.environ.get('SONADOR_IMAGING_SERVER') and all(os.environ.get(k) for k in DISPOSABLE_S3)


class ReconcileDisposableServerTestCase(ServerTestMixin, SonadorBaseTestCase):
	'''	Reconciliation and removal, on a disposable store only. Without that configuration the case
		is skipped before any request is sent. Writes synthetic orphans and a foreign object with the
		bare-UUID names of orthanc-s3.
	'''
	def setUp(self):
		if not disposable_store_configured():
			self.skipTest('needs a disposable store: set %s to the imaging server id, and %s' % (DISPOSABLE, ', '.join(DISPOSABLE_S3)))
		super().setUp()
		if self.capability == 'absent':
			self.skipTest('the server has no storage provider routes')
		boto3 = __import__('boto3')
		self.bucket = os.environ['SONADOR_TEST_RECONCILE_S3_BUCKET']
		self.s3 = boto3.client('s3', endpoint_url=os.environ['SONADOR_TEST_RECONCILE_S3_ENDPOINT'], region_name='us-east-1',
			aws_access_key_id=os.environ['SONADOR_TEST_RECONCILE_S3_ACCESS_KEY'],
			aws_secret_access_key=os.environ['SONADOR_TEST_RECONCILE_S3_SECRET_KEY'])

	def exists(self, key):
		try:
			self.s3.head_object(Bucket=self.bucket, Key=key)
			return True
		except Exception:
			return False

	def test_a_report_is_read_and_its_candidates_removed(self):
		orphans = sorted(str(uuid.uuid4()) for _ in range(3))
		foreign = 'c53-foreign-%s.txt' % uuid.uuid4().hex[:8]
		for key in orphans + [foreign]:
			self.s3.put_object(Bucket=self.bucket, Key=key, Body=b'synthetic')
		run = self.iserver.reconcile_storage()
		with self.assertRaises(RunUnfinishedError) as ctx:
			self.iserver.reconcile_storage()
		self.assertEqual(ctx.exception.run_id, run.pk)
		run.follow(timeout=300, interval=1)
		self.assertEqual(run.state, 'complete')
		candidates = run.read_list('candidates', limit=1)
		self.assertTrue(candidates.complete)
		self.assertEqual(len(candidates), run.counts['Candidates'])
		self.assertTrue(set(orphans) <= {i['Name'] for i in candidates})
		self.assertIn(foreign, {i['Name'] for i in run.read_list('foreign')})
		with self.assertRaises(ValueError):
			run.remove()
		try:
			run.remove(single_database=True).follow(timeout=600, interval=1)
			self.assertEqual(run.result, RESULT_SUCCESS)
		except ReconcileFinishedWithFailures as err:
			self.assertEqual(err.run.result, RESULT_FINISHED_WITH_FAILURES)
		self.assertEqual([self.exists(k) for k in orphans], [False] * 3)
		self.assertTrue(self.exists(foreign))
		self.assertEqual(run.remove(single_database=True).state, run.state)      # the same request again
		with self.assertRaises(RemovalRequestedError) as ctx:
			run.remove(single_database=True, minimum_age_seconds=(run.minimum_age_seconds or 0) + 3600)
		self.assertEqual(ctx.exception.removal['MinimumAgeSeconds'], run.removal['MinimumAgeSeconds'])
		self.assertEqual(run.resume().state, run.state)                          # not stopped: unchanged
		self.s3.delete_object(Bucket=self.bucket, Key=foreign)


class DisposableGateTestCase(unittest.TestCase):
	'''	Without the disposable-store configuration, the reconciliation case sends no request at all
	'''
	def test_the_reconciliation_case_sends_nothing_without_a_disposable_store(self):
		pacs = FakePacs({})
		saved = {k: os.environ.pop(k, None) for k in (DISPOSABLE,) + DISPOSABLE_S3}
		saved_server, os.environ['SONADOR_IMAGING_SERVER'] = os.environ.get('SONADOR_IMAGING_SERVER'), 'server-under-test'
		try:
			for env in ({}, {DISPOSABLE: 'another-server'}):
				os.environ.update(env)
				case = ReconcileDisposableServerTestCase('test_a_report_is_read_and_its_candidates_removed')
				case.getImageServer = lambda *a, **k: pacs
				result = unittest.TestResult()
				case.run(result)
				self.assertEqual((len(result.skipped), result.errors, result.failures), (1, [], []))
				os.environ.pop(DISPOSABLE, None)
			self.assertEqual(pacs.sent, [])
		finally:
			for k, v in saved.items():
				if v is not None:
					os.environ[k] = v
			if saved_server is None:
				os.environ.pop('SONADOR_IMAGING_SERVER', None)
			else:
				os.environ['SONADOR_IMAGING_SERVER'] = saved_server
