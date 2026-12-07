'''	The storage provider of an imaging server, storage reconciliation and the routes of queued object
	removal (oak-tree/medical-imaging/sonador-client#53; routes and payloads of contract S-8 of
	oak-tree/medical-imaging/imaging-development-env#108).

	Reconciliation is the same for every storage plugin: a run lists the store, sorts each object
	into candidates, protected and foreign, and removes the candidates only when asked, with the
	statement that the bucket serves one Orthanc database. A run is reported by its state and its
	counts of outcomes together:

	*	`finished` with no failed candidate: success.
	*	`finished` with failed candidates: finished with failures, which is not success.
	*	`stopped`: a different result, with the server's error and the state the run left. It is
		never reported as a finished removal.

	Skipped candidates are not failures.
'''
import posixpath, time, logging

logger = logging.getLogger(__name__)


STORAGE_ENDPOINT = '/sonador/storage'
RECONCILE_ENDPOINT = '/sonador/storage/reconcile'
S3_DEFERRED_ENDPOINT = '/s3/deferred-delete'

RUN_RUNNING = 'running'
RUN_COMPLETE = 'complete'
RUN_REMOVING = 'removing'
RUN_FINISHED = 'finished'
RUN_STOPPED = 'stopped'

LIST_CANDIDATES = 'candidates'
LIST_PROTECTED = 'protected'
LIST_FOREIGN = 'foreign'
LISTS = (LIST_CANDIDATES, LIST_PROTECTED, LIST_FOREIGN)

OUTCOME_REMOVED = 'removed'
OUTCOME_ABSENT = 'absent'
OUTCOME_SKIPPED = 'skipped'
OUTCOME_FAILED = 'failed'

RESULT_SUCCESS = 'success'
RESULT_FINISHED_WITH_FAILURES = 'finished-with-failures'
RESULT_STOPPED = 'stopped'

# States of a key in queued object removal; `unknown` is not `absent`
KEY_ABSENT = 'absent'
KEY_RETRYING = 'retrying'
KEY_FAILED = 'failed'
KEY_UNKNOWN = 'unknown'
KEYS_PER_REQUEST = 1000

PAGE_LIMIT = 1000


def storage_request(pacs, method, endpoint, message, rdata=None, headers=None, verify=None, params=None,
		absent_message=None, error_class=None):
	'''	One request to a route of the Sonador plugin or of orthanc-s3. A refusal raises the error class
		of its reason (`error_class` when it has none); a route that does not exist, a 404 with no
		reason, raises `CapabilityAbsentError`.

		@returns requests.Response
	'''
	from client.remote import request_client_error
	from ...errors import refusal_error, StorageRefused, CapabilityAbsentError
	default = error_class or StorageRefused

	def error(r):
		if r.status_code == 404:
			try:
				reason = (r.json() or {}).get('Reason')
			except ValueError:
				reason = None
			if not reason:
				request_client_error(absent_message or ('%s The route does not exist on this imaging server.' % message), r,
					exception_class=CapabilityAbsentError)
		refusal_error('%s Status code: %s.' % (message, r.status_code), r, default=default)

	send = {'GET': pacs._request_get, 'POST': pacs._request_post}[method]
	kwargs = {'json': rdata if rdata is not None else {}} if method == 'POST' else {}
	if params:
		kwargs['params'] = params
	return send(pacs.orthanc_apiurl(endpoint), error, headers=pacs.orthanc_request_headers(headers=headers),
		verify=verify, **kwargs)


class StorageStatus(object):
	'''	`GET /sonador/storage`: the storage provider of the answering instance, and of every instance
		with a current heartbeat
	'''
	def __init__(self, data):
		self._objectdata = dict(data or {})

	identity = property(lambda self: self._objectdata.get('Identity'))
	provider = property(lambda self: self._objectdata.get('Provider'))
	storage_plugin = property(lambda self: self._objectdata.get('StoragePlugin'))
	bucket = property(lambda self: self._objectdata.get('Bucket'))
	root_path = property(lambda self: self._objectdata.get('RootPath'))
	naming = property(lambda self: self._objectdata.get('Naming'))
	active = property(lambda self: bool(self._objectdata.get('Active')))
	reason = property(lambda self: self._objectdata.get('Reason'))
	agreed = property(lambda self: bool(self._objectdata.get('Agreed')))
	instances = property(lambda self: list(self._objectdata.get('Instances') or []))
	retention = property(lambda self: self._objectdata.get('Retention') or {})

	@property
	def json(self):
		return dict(self._objectdata)


class ReconcileList(object):
	'''	The items of one list of a run, read through `Next` to the end. `complete` is False when the
		run was still listing: the list can then still grow at its end.
	'''
	def __init__(self, name, items, complete):
		self.name, self.items, self.complete = name, items, complete

	def __iter__(self):
		return iter(self.items)

	def __len__(self):
		return len(self.items)


class ReconcileRun(object):
	'''	A storage reconciliation run (report and removal)
	'''
	def __init__(self, pacs, data):
		self.pacs = pacs
		self._objectdata = dict(data or {})

	pk = property(lambda self: self._objectdata.get('ID'))
	path = property(lambda self: self._objectdata.get('Path') or posixpath.join(RECONCILE_ENDPOINT, self.pk))
	state = property(lambda self: self._objectdata.get('State'))
	stopped_from = property(lambda self: self._objectdata.get('StoppedFrom'))
	error = property(lambda self: self._objectdata.get('Error'))
	storage = property(lambda self: self._objectdata.get('Storage') or {})
	minimum_age_seconds = property(lambda self: self._objectdata.get('MinimumAgeSeconds'))
	created_at = property(lambda self: self._objectdata.get('CreatedAt'))
	counts = property(lambda self: self._objectdata.get('Counts') or {})
	removal = property(lambda self: self._objectdata.get('Removal'))
	limits = property(lambda self: list(self._objectdata.get('Limits') or []))

	@property
	def outcomes(self):
		return (self.removal or {}).get('Outcomes') or {}

	@property
	def result(self):
		'''	`success`, `finished-with-failures` or `stopped` once the run has ended, otherwise its state
		'''
		if self.state == RUN_STOPPED:
			return RESULT_STOPPED
		if self.state == RUN_FINISHED:
			return RESULT_FINISHED_WITH_FAILURES if self.outcomes.get('Failed', 0) else RESULT_SUCCESS
		return self.state

	@property
	def json(self):
		return dict(self._objectdata)

	def _request(self, method, endpoint, message, **kwargs):
		return storage_request(self.pacs, method, endpoint, message % {'run': self.pk, 'server': self.pacs.server_label}, **kwargs)

	def refresh(self, headers=None, verify=None):
		self._objectdata = self._request('GET', self.path, 'Unable to read reconciliation run %(run)s on imaging server %(server)s.',
			headers=headers, verify=verify).json()
		return self

	def page(self, list_name=LIST_CANDIDATES, since=None, limit=PAGE_LIMIT, headers=None, verify=None):
		'''	One page of a list, in name order after `since`

			@returns dict: `List`, `Items`, `Next` and `End` as the server sent them
		'''
		if list_name not in LISTS:
			raise ValueError('list must be one of %s' % ', '.join(LISTS))
		params = {'list': list_name, 'limit': int(limit)}
		if since:
			params['since'] = since
		return self._request('GET', self.path, 'Unable to read a page of reconciliation run %(run)s on imaging server %(server)s.',
			params=params, headers=headers, verify=verify).json()

	def read_list(self, list_name=LIST_CANDIDATES, limit=PAGE_LIMIT, headers=None, verify=None):
		'''	Read a list to its end through `Next` and `End`

			@returns ReconcileList; `complete` is False when the run was still listing
		'''
		items, since = [], None
		while True:
			page = self.page(list_name, since=since, limit=limit, headers=headers, verify=verify)
			items.extend(page.get('Items') or [])
			if page.get('End'):
				return ReconcileList(list_name, items, True)
			if not page.get('Next') or not page.get('Items'):
				return ReconcileList(list_name, items, False)
			since = page.get('Next')

	def remove(self, single_database=False, minimum_age_seconds=None, headers=None, verify=None):
		'''	Ask for the candidates of this complete run to be removed. The server acts on the stored
			candidates only; no names are sent. The first request decides: the same request again
			changes nothing, and one with another minimum age raises `RemovalRequestedError` with
			the recorded request.

			@input single_database (bool): the statement that the bucket serves one Orthanc database.
				Required: objects written by another database cannot be told apart from orphans.
			@input minimum_age_seconds (int): narrow the removal; not below the run's
		'''
		if single_database is not True:
			raise ValueError('Removal requires the statement that the bucket serves one Orthanc database (single_database=True)')
		rdata = {'SingleDatabase': True}
		if minimum_age_seconds is not None:
			rdata['MinimumAgeSeconds'] = int(minimum_age_seconds)
		self._request('POST', posixpath.join(self.path, 'remove'),
			'Unable to request removal for reconciliation run %(run)s on imaging server %(server)s.',
			rdata=rdata, headers=headers, verify=verify)
		return self.refresh(headers=headers, verify=verify)

	def resume(self, headers=None, verify=None):
		'''	Return a stopped run to the state it left. A run interrupted by a restart continues without
			this; a run that is not stopped is returned unchanged.
		'''
		self._objectdata = self._request('POST', posixpath.join(self.path, 'resume'),
			'Unable to resume reconciliation run %(run)s on imaging server %(server)s.', headers=headers, verify=verify).json()
		return self

	def follow(self, timeout=None, interval=5, headers=None, verify=None):
		'''	Read the run until it has ended: `complete` when no removal was asked for, `finished`, or
			`stopped`.

			@returns the run: a complete report (`state` is `complete`), or a removal that is a success
				(`result` is `success`)
			@raises ReconcileFinishedWithFailures when candidates failed
			@raises ReconcileRunStopped when the run stopped
			@raises TimeoutError
		'''
		from ...errors import ReconcileFinishedWithFailures, ReconcileRunStopped
		deadline = time.monotonic() + timeout if timeout is not None else None
		while True:
			if self.state == RUN_STOPPED:
				raise ReconcileRunStopped('Reconciliation run %s stopped from "%s": %s' % (self.pk, self.stopped_from, self.error), run=self)
			if self.state == RUN_FINISHED:
				failed = self.outcomes.get('Failed', 0)
				if failed:
					raise ReconcileFinishedWithFailures('Reconciliation run %s finished with %d failed candidate(s)' % (self.pk, failed), run=self)
				return self
			if self.state == RUN_COMPLETE and self.removal is None:
				return self
			if deadline is not None and time.monotonic() >= deadline:
				raise TimeoutError('Reconciliation run %s is %s after %s s' % (self.pk, self.state, timeout))
			time.sleep(interval)
			self.refresh(headers=headers, verify=verify)
