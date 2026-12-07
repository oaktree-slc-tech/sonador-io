import logging, posixpath, requests, time
from collections import OrderedDict

from ...helpers import request_client_error, fetch_sonador_session_token
from ...serialization import json_datetime_parser
from ...servers import ImagingServerChildBaseObject, ImagingServerChildCollection

logger = logging.getLogger(__name__)


class OrthancJobBaseObject(ImagingServerChildBaseObject):
	'''	Orthanc processing job base object. Used for reporting jobs and their results.
	'''
	def __init__(self, *args, **kwargs):
		self.dicomweb = kwargs.pop('dicomweb', None)
		self.detail_error = None
		super(OrthancJobBaseObject, self).__init__(*args, **kwargs)


JOBS_OUTPUT_COLUMNS = OrderedDict((
		('pk', 'ID'),
		('type', 'Job Type'),
		('status', 'Job Status'),
		('ctime', 'Created'),
		('ts', 'Retrieved'),
		('runtime', 'Execution Time'),
		('progress', 'Progress'),
		('priority', 'Priority'),
	))


class OrthancJob(OrthancJobBaseObject):
	'''	Orthanc processing job
	'''
	pk_attr = 'ID'
	fetch_endpoint = '/jobs'
	tabulate_output_columns = JOBS_OUTPUT_COLUMNS
	order_by = 'ctime'

	@property
	def resource_url(self):
		return posixpath.join(self.fetch_endpoint, self.pk)

	@property
	def type(self):
		return self._objectdata.get('Type')

	@property
	def content(self):
		return self._objectdata.get('Content', {})

	@property
	def network_usage_mb(self):
		return int(self.content.get('NetworkUsageMB', 0))

	@property
	def count_received_instances(self):
		return int(self.content.get('ReceivedInstancesCount', 0))

	@property
	def ctime(self):
		return self._objectdata.get('CreationTime')

	@property
	def ts(self):
		return self._objectdata.get('Timestamp')

	@property
	def runtime(self):
		return self._objectdata.get('EffectiveRuntime')

	@property
	def error(self):
		return self._objectdata.get('ErrorCode')

	@property
	def error_code(self):
		return self.content.get('FunctionErrorCode')

	@property
	def error_description(self):
		return self._objectdata.get('ErrorDescription')

	@property
	def status(self):
		return self._objectdata.get('State')

	@property
	def priority(self):
		return self._objectdata.get('Priority')

	@property
	def progress(self):
		return self._objectdata.get('Progress')

	def dispatch_operation(self, rstub, rdata=None, headers=None, **kwargs):
		'''	Dispatch an operation for the job: cancel, pause, resume, resubmit

			@input rstub (str): Job resource stub to which the ouperation request should be sent.
			@input rdata (dict, default=new dict): JSON payload to be sent in the body of the request.
				Default is an empty dict.
			@input headers (dict, default=new dict): Headers to be sent with the request.
		'''
		rdata = rdata or {}

		# Dispatch request and parse respone
		r = self.pacs._request_post(
			self.pacs.orthanc_apiurl(posixpath.join(self.resource_url, rstub)),
			lambda r: request_client_error('Unable to dispatch %s update to job %s on server %s. Status code: %s' % (
				rstub, self.pk, self.pacs.server_label, r.status_code),
				r),
			json=rdata, headers=self.pacs.orthanc_request_headers(headers=headers), verify=kwargs.get('verify'))

		return self.server._parse_apiresponse_json(r)

	def retry(self, rdata=None, headers=None, **kwargs):
		'''	Retry/resubmit the failed job
		'''
		return self.dispatch_operation('resubmit', rdata=rdata, headers=headers, **kwargs)

	def pause(self, rdata=None, headers=None, **kwargs):
		'''	Pause execution the job
		'''
		return self.dispatch_operation('pause', rdata=rdata, headers=headers, **kwargs)

	def resume(self, rdata=None, headers=None, **kwargs):
		'''	Resume exection of the job (if paused)
		'''
		return self.dispatch_operation('resume', rdata=rdata, headers=headers, **kwargs)

	def cancel(self, rdata=None, headers=None, **kwargs):
		'''	Cancel the job
		'''
		return self.dispatch_operation('cancel', rdata=rdata, headers=headers, **kwargs)


class OrthancJobCollection(ImagingServerChildCollection):
	'''	Collection of processing jobs
	'''
	model = OrthancJob


class OrthancJobResult(OrthancJobBaseObject):
	''' Results from an Orthanc processing job
	'''
	


# Deferred deletion (oak-tree/medical-imaging/sonador-client#53; routes and fields of contract S-8 of
# oak-tree/medical-imaging/imaging-development-env#108)

DELETION_JOBS_ENDPOINT = '/sonador/deletions'
DELETION_SUBMISSIONS_ENDPOINT = '/sonador/deletion-submissions'

DELETION_JOB_ACCEPTED = 'accepted'
DELETION_JOB_REMOVING = 'removing'
DELETION_JOB_PAUSED = 'paused'
DELETION_JOB_REMOVED = 'removed'
DELETION_JOB_PURGED = 'purged'
DELETION_JOB_CANCELLED = 'cancelled'
DELETION_JOB_SUPERSEDED = 'superseded'
DELETION_JOB_FAILED_RETRYABLE = 'failed-retryable'
DELETION_JOB_FAILED_PERMANENT = 'failed-permanent'
DELETION_JOB_CONFLICT = 'conflict'
DELETION_JOB_CLOSED_STATES = (DELETION_JOB_PURGED, DELETION_JOB_CANCELLED, DELETION_JOB_SUPERSEDED)

RESOLUTION_INCLUDE = 'include'
RESOLUTION_LEAVE = 'leave'

LATE_STEP_POSSIBLE = 'possible'
LATE_STEP_SENT = 'sent'
LATE_STEP_NOT_SENT = 'not-sent'

SUBMISSION_OPEN = 'open'
SUBMISSION_CLOSED = 'closed'

DELETION_JOBS_OUTPUT_COLUMNS = OrderedDict((
		('pk', 'ID'),
		('level', 'Level'),
		('resource', 'Resource'),
		('status', 'State'),
		('waiting', 'Waiting'),
		('ctime', 'Created'),
		('progress', 'Progress'),
		('priority', 'Priority'),
	))


def _deletion_request(pacs, method, endpoint, message, rdata=None, headers=None, verify=None, error_class=None):
	'''	One request to a deletion route. A refusal raises the error class of its reason, and a route
		that does not exist raises `CapabilityAbsentError`.

		@returns requests.Response
	'''
	from ...errors import DeletionJobRefused
	from .storage import storage_request
	return storage_request(pacs, method, endpoint, message, rdata=rdata, headers=headers, verify=verify,
		error_class=error_class or DeletionJobRefused)


class DeletionHold(object):
	'''	A takeover hold on a deletion job: the step a former worker may still send (`step`, the
		instance identifiers), whether that late step is `possible`, `sent` or `not-sent`, and how the
		hold was released (`owner`, `operator`, `time`, or empty while it holds)
	'''
	def __init__(self, data):
		self._objectdata = dict(data or {})

	epoch = property(lambda self: self._objectdata.get('Epoch'))
	placed_at = property(lambda self: self._objectdata.get('PlacedAt'))
	step = property(lambda self: list(self._objectdata.get('Step') or []))
	late_step = property(lambda self: self._objectdata.get('LateStep'))
	released_by = property(lambda self: self._objectdata.get('ReleasedBy') or '')
	released_at = property(lambda self: self._objectdata.get('ReleasedAt'))

	@property
	def held(self):
		return not self.released_by

	def __repr__(self):
		return 'DeletionHold(epoch=%r, late_step=%r, released_by=%r)' % (self.epoch, self.late_step, self.released_by)


class DeletionJob(OrthancJobBaseObject):
	'''	A deferred deletion job of the Sonador plugin. It is a Sonador record, not an Orthanc job:
		it is read from `/sonador/deletions` and its actions use the routes there, never Orthanc's
		`/jobs`. Its properties keep the names of `OrthancJob` where they mean the same thing.
	'''
	pk_attr = 'ID'
	fetch_endpoint = DELETION_JOBS_ENDPOINT
	tabulate_output_columns = DELETION_JOBS_OUTPUT_COLUMNS
	order_by = 'ctime'

	@property
	def resource_url(self):
		return posixpath.join(self.fetch_endpoint, self.pk)

	# The names of OrthancJob

	@property
	def type(self):
		return self._objectdata.get('Type')

	@property
	def content(self):
		return {}

	@property
	def ctime(self):
		return self._objectdata.get('CreationTime')

	@property
	def ts(self):
		return None

	@property
	def runtime(self):
		return None

	@property
	def status(self):
		return self._objectdata.get('State')

	@property
	def priority(self):
		return self._objectdata.get('Priority')

	@property
	def error(self):
		return self._objectdata.get('Reason')

	@property
	def error_code(self):
		return None

	@property
	def error_description(self):
		return self._objectdata.get('ErrorDescription')

	@property
	def progress(self):
		'''	Instances removed from the index, as a percentage of those recorded at acceptance and not left
		'''
		removed = self._objectdata.get('InstancesRemoved') or 0
		remaining = self._objectdata.get('InstancesRemaining') or 0
		return int(100 * removed / (removed + remaining)) if (removed + remaining) else None

	# The deletion job

	state = status
	failed_from = property(lambda self: self._objectdata.get('FailedFrom'))
	level = property(lambda self: self._objectdata.get('Level'))
	resource = property(lambda self: self._objectdata.get('Resource'))
	path = property(lambda self: self._objectdata.get('Path') or self.resource_url)
	completion_time = property(lambda self: self._objectdata.get('CompletionTime'))
	instances_removed = property(lambda self: self._objectdata.get('InstancesRemoved'))
	instances_remaining = property(lambda self: self._objectdata.get('InstancesRemaining'))
	instances_left = property(lambda self: self._objectdata.get('InstancesLeft'))
	objects_recorded = property(lambda self: self._objectdata.get('ObjectsRecorded'))
	objects_pending = property(lambda self: self._objectdata.get('ObjectsPending'))
	objects_failed = property(lambda self: self._objectdata.get('ObjectsFailed'))
	requester = property(lambda self: self._objectdata.get('Requester'))
	superseded_by = property(lambda self: self._objectdata.get('SupersededBy'))
	conflict = property(lambda self: self._objectdata.get('Conflict'))
	storage = property(lambda self: self._objectdata.get('Storage') or {})

	@property
	def waiting(self):
		'''	Why an open job is not being worked: `guard`, `no-worker`, `storage-inactive`,
			`storage-identity`, or empty
		'''
		return self._objectdata.get('Waiting') or ''

	@property
	def conflict_revision(self):
		return (self.conflict or {}).get('Revision')

	@property
	def holds(self):
		return [DeletionHold(h) for h in (self._objectdata.get('Holds') or [])]

	@property
	def closed(self):
		return self.status in DELETION_JOB_CLOSED_STATES

	# Actions

	def _update(self, r):
		self._objectdata = r.json()
		self.detail_error = None
		return self

	def _action(self, action, rdata=None, headers=None, verify=None):
		return self._update(_deletion_request(self.pacs, 'POST', posixpath.join(self.resource_url, action),
			'Unable to %s deletion job %s on imaging server %s.' % (action, self.pk, self.pacs.server_label),
			rdata=rdata, headers=headers, verify=verify))

	def refresh(self, headers=None, verify=None):
		return self._update(_deletion_request(self.pacs, 'GET', self.resource_url,
			'Unable to read deletion job %s on imaging server %s.' % (self.pk, self.pacs.server_label), headers=headers, verify=verify))

	def cancel(self, headers=None, verify=None, **kwargs):
		'''	Cancel the job. Possible only before its first step; refused otherwise (`not-cancellable`).
		'''
		return self._action('cancel', headers=headers, verify=verify)

	def pause(self, headers=None, verify=None, **kwargs):
		'''	Stop the job from starting new steps. A step already prepared or sent can still complete.
		'''
		return self._action('pause', headers=headers, verify=verify)

	def resume(self, headers=None, verify=None, **kwargs):
		return self._action('resume', headers=headers, verify=verify)

	def retry(self, resolution=None, revision=None, headers=None, verify=None, **kwargs):
		'''	Retry a failed job, or resolve a conflict. A conflict needs its `revision` (the job's
			`conflict_revision` when not given) and one resolution: `include` deletes the conflicting
			instances as they are stored now, `leave` keeps them. A conflict that changed since it was
			read is refused with the current one (`DeletionJobRefused.conflict`).
		'''
		rdata = {}
		if resolution is not None:
			if resolution not in (RESOLUTION_INCLUDE, RESOLUTION_LEAVE):
				raise ValueError('resolution must be "%s" or "%s"' % (RESOLUTION_INCLUDE, RESOLUTION_LEAVE))
			revision = self.conflict_revision if revision is None else revision
			if revision is None:
				raise ValueError('A conflict resolution needs the revision of the conflict')
			rdata = {'Revision': revision, 'Resolution': resolution}
		return self._action('retry', rdata=rdata, headers=headers, verify=verify)

	def release_hold(self, epoch, headers=None, verify=None, **kwargs):
		'''	Release the takeover hold of the former worker `epoch`. The job may then reach `purged`
			although that worker could still send the step the hold names: confirm first that the
			process is gone.
		'''
		if not epoch:
			raise ValueError('A hold is released by its epoch')
		return self._action('release-hold', rdata={'Epoch': epoch}, headers=headers, verify=verify)

	def wait(self, states=DELETION_JOB_CLOSED_STATES, timeout=3600, interval=5, headers=None, verify=None):
		'''	Read the job until its state is one of `states`

			@raises TimeoutError
		'''
		deadline = time.monotonic() + timeout if timeout is not None else None
		while True:
			if self.status in states:
				return self
			if deadline is not None and time.monotonic() >= deadline:
				raise TimeoutError('Deletion job %s is %s after %s s' % (self.pk, self.status, timeout))
			time.sleep(interval)
			self.refresh(headers=headers, verify=verify)


class DeletionJobCollection(ImagingServerChildCollection):
	'''	Deletion jobs of an imaging server
	'''
	model = DeletionJob
	fetch_endpoint = DELETION_JOBS_ENDPOINT


class DeletionSubmission(OrthancJobBaseObject):
	'''	A deferred bulk delete: one deletion job per resource. It is closed when each job, followed
		through any successor, is purged or cancelled, and reports an outcome of `purged`, `cancelled`
		or `mixed`.
	'''
	pk_attr = 'ID'
	fetch_endpoint = DELETION_SUBMISSIONS_ENDPOINT

	@property
	def resource_url(self):
		return posixpath.join(self.fetch_endpoint, self.pk)

	state = property(lambda self: self._objectdata.get('State'))
	status = state
	outcome = property(lambda self: self._objectdata.get('Outcome'))
	counts = property(lambda self: self._objectdata.get('Counts') or {})
	needs_attention = property(lambda self: bool(self._objectdata.get('NeedsAttention')))
	path = property(lambda self: self._objectdata.get('Path') or self.resource_url)

	@property
	def jobs(self):
		'''	One entry per resource: `ID`, `Path`, `State` and `EffectiveJob` (the job that carries
			the work now, after any successor)
		'''
		return list(self._objectdata.get('Jobs') or [])

	@property
	def closed(self):
		return self.state == SUBMISSION_CLOSED

	def refresh(self, headers=None, verify=None):
		self._objectdata = _deletion_request(self.pacs, 'GET', self.resource_url,
			'Unable to read deletion submission %s on imaging server %s.' % (self.pk, self.pacs.server_label),
			headers=headers, verify=verify).json()
		self.detail_error = None
		return self

	def deletion_jobs(self, headers=None, verify=None):
		'''	The deletion job of each resource, read from the server
		'''
		return [self.pacs.get_deletion_job(j['ID'], headers=headers, verify=verify) for j in self.jobs]

	def wait(self, timeout=3600, interval=5, headers=None, verify=None):
		'''	Read the submission until it is closed. A cancelled or superseded job does not keep it
			open: the server follows each job through its successor.

			@raises TimeoutError
		'''
		deadline = time.monotonic() + timeout if timeout is not None else None
		while not self.closed:
			if deadline is not None and time.monotonic() >= deadline:
				raise TimeoutError('Deletion submission %s is still open after %s s' % (self.pk, timeout))
			time.sleep(interval)
			self.refresh(headers=headers, verify=verify)
		return self
