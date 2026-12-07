'''	Methods and classes to help with error parsing in Sonador
'''
import logging, json

from client.errors import ClientOperationError, clientexception_server_errors
from client import apisettings as gapi

logger = logging.getLogger(__name__)


def soandor_clientexception_server_errors(err):
	'''	Retrieve a server errorlist from the provided client exception instance

		@returns dict or None if no errors are included in the exception details
	'''
	# Attempt to retrieve a standard error JSON from the error instance
	server_errors = clientexception_server_errors(err) if isinstance(err, ClientOperationError) else None
	if not server_errors:		

		# Parse server response to dict
		_details = getattr(err, 'details', None) or {}
		logger.critical(_details)

		_server_response = json.loads(_details.get(gapi.SERVER_RESPONSE)) \
				if (_details.get(gapi.SERVER_RESPONSE) and isinstance(_details.get(gapi.SERVER_RESPONSE), (bytes, str))) \
			else _details.get(gapi.SERVER_RESPONSE) if isinstance(_details.get(gapi.SERVER_RESPONSE), dict) \
			else {}		

		# Retrieve errors from server response
		server_errors = _server_response.get(gapi.ERRORS)

	return server_errors


def duplicate_resource_error(err, field_check=gapi.ERRORS_ALL):
	'''	Check the provided error instance to determine if the provided error instance
		was triggered by a "unique" or duplicate error.

		@returns True if the errors hash associated with the error instance
			includes a unique/duplicate error, False otherwise
	'''
	server_errors = clientexception_server_errors(err)
	if server_errors:
		_field_errors = server_errors.get(field_check, [])

		return any(emsg.get(gapi.CODE) == gapi.VALIDATION_APICODE_UNIQUE for emsg in _field_errors)

	return False


def only_duplicate_resource_error(err, field_check=gapi.ERRORS_ALL):
	'''	Check the provided error instance to determine if the reason for the rejection was ONLY
		due to a unique/duplicate error.

		1. Checks for presence of a duplicate resource error
		2. Ensures that no other fields are present in the error list
		3. Ensures that no other errors are present in __all__ section of the error response.

		@returns True if all checks pass, False otherwise
	'''
	if duplicate_resource_error(err, field_check=field_check):
		server_errors = clientexception_server_errors(err)

		# Ensure that there is only a single field in the errors hash,
		# the field is __all__ and that there is only a single error message
		# in the field list.
		if server_errors and len(server_errors) == 1 and server_errors.get(field_check):
			if len(server_errors.get(field_check, [])) == 1:
				return True

	return False


# Deferred deletion and storage reconciliation (oak-tree/medical-imaging/sonador-client#53). A refusal
# from these routes is a JSON object with `Message` and `Reason` (contract S-8 of
# oak-tree/medical-imaging/imaging-development-env#108). Each known reason maps to an error class;
# several reasons share one, and `reason` on the error names which it was.

class ServerRefusalError(ClientOperationError):
	'''	A refusal with a reason. `server_message` and `reason` are the server's; `body` is the whole
		refusal; `retry_after` is the `Retry-After` header in seconds, when the server sent one.
	'''
	def __init__(self, message, *args, response=None, **kwargs):
		super().__init__(message, *args, response=response, **kwargs)
		self.body = {}
		if response is not None:
			try:
				body = response.json()
				self.body = body if isinstance(body, dict) else {}
			except ValueError:
				self.body = {}
		self.reason = self.body.get('Reason')
		self.server_message = self.body.get('Message')
		self.retry_after = None
		if response is not None and response.headers.get('Retry-After'):
			try:
				self.retry_after = int(response.headers.get('Retry-After'))
			except ValueError:
				self.retry_after = None

	def __str__(self):
		text = super().__str__()
		if self.server_message:
			text = '%s %s' % (text, self.server_message)
		return text


class DeferredDeleteRefused(ServerRefusalError):
	'''	A deferred delete that the server did not accept. The client never falls back to a
		synchronous delete.
	'''


class AdmissionLimitError(DeferredDeleteRefused):
	'''	503 `admission-limit`: the deployment's limits are reached. Ask again after `retry_after`.
	'''


class DeferredDeleteNotActiveError(DeferredDeleteRefused):
	'''	503 `not-active`: deferred deletion is not active on the deployment, for the reason in
		`server_message`
	'''


class OpenJobError(DeferredDeleteRefused):
	'''	409 `open-job`: the resource has an open deletion job (`job_id`, `job_path`)
	'''
	@property
	def job_id(self):
		return self.body.get('ID')

	@property
	def job_path(self):
		return self.body.get('Path')


class ResourcesRefusedError(DeferredDeleteRefused):
	'''	A bulk request refused as a whole: 404 `unknown-resources` or 403 `forbidden-resources`.
		`resources` names the identifiers.
	'''
	@property
	def resources(self):
		return self.body.get('Resources') or []


class DeletionJobRefused(ServerRefusalError):
	'''	An action on a deletion job that the server refused: `not-cancellable`, `conflict-changed`
		(with the current `Conflict`), `invalid-state`, `unknown-hold` and others
	'''
	@property
	def conflict(self):
		return self.body.get('Conflict')


class StorageRefused(ServerRefusalError):
	'''	A refusal of a storage or reconciliation route
	'''


class StorageInactiveError(StorageRefused):
	'''	503 `storage-inactive`: the storage provider of the answering instance is not active
	'''


class StorageMismatchError(StorageRefused):
	'''	409 `storage-mismatch`: the instances do not agree on the store the run is bound to
	'''


class RunUnfinishedError(StorageRefused):
	'''	409 `run-unfinished`: another reconciliation run is `running` or `removing` (`run_id`, `run_path`)
	'''
	@property
	def run_id(self):
		return self.body.get('ID')

	@property
	def run_path(self):
		return self.body.get('Path')


class RemovalRequestedError(StorageRefused):
	'''	409 `removal-requested`: removal was already requested with another minimum age. `removal`
		is the recorded request.
	'''
	@property
	def removal(self):
		return self.body.get('Removal')


class CapabilityAbsentError(ClientOperationError):
	'''	The route does not exist on this imaging server: the capability is absent (the routes of
		queued object removal exist only where the storage plugin is orthanc-s3)
	'''


class ReconcileRunError(ClientOperationError):
	'''	A reconciliation run that ended without success. `run` is the run as the server reported it.
	'''
	def __init__(self, message, run=None, **kwargs):
		super().__init__(message, **kwargs)
		self.run = run


class ReconcileFinishedWithFailures(ReconcileRunError):
	'''	The run is `finished` and `failed` candidates could not be removed. Not success.
	'''
	@property
	def failed(self):
		return self.run.outcomes.get('Failed', 0) if self.run is not None else None


class ReconcileRunStopped(ReconcileRunError):
	'''	The run is `stopped`, with its `error` and the state it left (`stopped_from`). Never a
		finished removal.
	'''
	@property
	def error(self):
		return self.run.error if self.run is not None else None

	@property
	def stopped_from(self):
		return self.run.stopped_from if self.run is not None else None


REFUSALS = {
	'admission-limit': AdmissionLimitError,
	'not-active': DeferredDeleteNotActiveError,
	'open-job': OpenJobError,
	'unknown-resources': ResourcesRefusedError,
	'forbidden-resources': ResourcesRefusedError,
	'not-cancellable': DeletionJobRefused,
	'conflict-changed': DeletionJobRefused,
	'invalid-state': DeletionJobRefused,
	'unknown-hold': DeletionJobRefused,
	'unknown-job': DeletionJobRefused,
	'guard-in-use': DeletionJobRefused,
	'storage-inactive': StorageInactiveError,
	'storage-mismatch': StorageMismatchError,
	'run-unfinished': RunUnfinishedError,
	'removal-requested': RemovalRequestedError,
	'statement-required': StorageRefused,
	'age-too-low': StorageRefused,
	'not-complete': StorageRefused,
	'invalid-list': StorageRefused,
	'unknown-run': StorageRefused,
	'already-bootstrapped': StorageRefused,
}


def refusal_error(message, r, default=ClientOperationError):
	'''	Raise the error class that a known refusal reason maps to, or `default` when the answer carries
		no known reason. The server's message, reason and retry information are kept on the error.

		@raises ClientOperationError (a subclass)
	'''
	from client.remote import request_client_error
	reason = None
	try:
		body = r.json()
		reason = body.get('Reason') if isinstance(body, dict) else None
	except ValueError:
		pass
	cls = REFUSALS.get(reason)
	if cls is None and default is not ClientOperationError and issubclass(default, ServerRefusalError):
		cls = default
	request_client_error(message, r, exception_class=cls or default)
