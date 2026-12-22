''' Model classes associated with Orthanc DICOM resources. Provides tools
	for representing, queryying, modifying, and removing core DICOM resource instances.
'''
import six, requests, json, csv, collections, logging, functools, posixpath, zipfile, pydicom, datetime, traceback
from io import BytesIO

from abc import ABCMeta, abstractmethod

from urllib.parse import urlencode, urljoin, urlsplit

from collections import namedtuple
from collections.abc import Iterable
from collections import OrderedDict

from tabulate import tabulate

from client import apisettings as gcapicodes
from client import auth as guru_auth
from client.errors import ClientOperationError, ConfigurationError

from client.utils.urls import build_url
from client.utils.object import pick
from client.utils.microservices import server_controloperation_json_response, RemotePage
from client.utils.colors import RGB

from ...apisettings import ImageCoord, PixelCoord, ImageSpacing, ImageOrientation, ImageStackShape, \
	MeasurementCollection, RGBColor, LABColor, XYZColor, EUCLID_COORD_ORIGIN, DicomDatetimePairKey, DicomDatetimePair, DicomMetaKey, DicomMeta, \
	IMAGING_SERVER_RESOURCE_PATIENT, IMAGING_SERVER_RESOURCE_STUDY, IMAGING_SERVER_RESOURCE_SERIES, \
	IMAGING_SERVER_RESOURCE_IMAGE, IMAGING_SERVER_LAST_UPDATE, IMAGING_SERVER_RECEPTION_DATE, IMAGING_SERVER_DICOMTAGS_SIGNATURE, \
	IMAGING_SERVER_METADATA, \
	IMAGING_SERVER_SERIES_INDEX, IMAGING_SERVER_FILE_SIZE, IMAGING_SERVER_FILE_UUID, \
	IMAGING_SERVER_PARENT_PATIENT, IMAGING_SERVER_PARENT_STUDY, IMAGING_SERVER_PARENT_SERIES, \
	DCMHEADER_PATIENT_ID, DCMHEADER_PATIENT_NAME, \
	DCMHEADER_PATIENT_SEX, DCMHEADER_PATIENT_BIRTHDATE, \
	DCMHEADER_IMAGE_POSITION_PATIENT, DCMHEADER_IMAGE_ORIENTATION_PATIENT, DCM_DATE_STRFORMAT, DCM_TIME_STRFORMAT, \
	DCMHEADER_MODALITY, DCMHEADER_STUDY_INSTANCE_UID, DCMHEADER_STUDY_ID, \
	DCMHEADER_STUDY_DATE, DCMHEADER_STUDY_TIME, \
	DCMHEADER_SERIES_INSTANCE_UID, DCMHEADER_SERIES_NUMBER, DCMHEADER_OPERATORS_NAME, \
	DCMHEADER_SERIES_DATE, DCMHEADER_SERIES_TIME, DCMHEADER_SERIES_DESCRIPTION, DCMHEADER_PATIENT_POSITION, \
	DCMHEADER_SLICE_THICKNESS, DCMHEADER_SLICE_LOCATION, DCMHEADER_PIXEL_SPACING, \
	DICOMWEB_ENDPOINT_ARCHIVE, DICOMWEB_ENDPOINT_MANAGE, \
	DCMHEADER_BODY_PART_EXAMINED, DCM_VERSION_2021b, \
	DCMHEADER_MODALITIES_IN_STUDY, DCM_MODALITY_SR, DCM_MODALITY_SEG, DCM_MODALITY_DOC, \
	DCMHEADER_REFERENCED_PERFORMED_PROCEDURE_STEP_SEQUENCE, \
	DCMHEADER_SOP_CLASS_UID, DCMHEADER_SOP_INSTANCE_UID, DCMHEADER_CONTENT_DATE, DCMHEADER_CONTENT_TIME, DCMHEADER_CONTENT_DESCRIPTION, DCMHEADER_INSTANCE_NUMBER, \
	DCMTS_STUDY, DCMTS_SERIES, DCMTS_CONTENT
from ...apisettings.media import DCMEDIA_M3D_MODALITY

from ...helpers import request_client_error, fetch_sonador_session_token, response2filearchive
from ...helpers.valuerep import str2name
from ..helpers.imagetype import dcm_series_imagetype_tags, dcm_image_type, dcm_tags_are_derived
from ..helpers.codes import dcm_series_description_codes, dcm_series_tags
from ..helpers.timepoint import dcm_timepoint
from ...serialization import json_datetime_parser, json_str2datetime, dcm_str2date, dcm_str2time
from ...remote import SonadorBaseObject, SonadorObjectCollection, fetch_sonador_data_collection
from ...servers import ImagingServerChildCollection, ImagingServerChildBaseObject, SonadorImagingServer
from ...servers.auth import SonadorUser, SonadorGroup
from ...errors import only_duplicate_resource_error

logger = logging.getLogger(__name__)


def prefer_async(headers, asynchronous):
	'''	The request headers, with `Prefer: respond-async` when a deferred delete is asked for (RFC 7240)
	'''
	headers = dict(headers or {})
	if asynchronous:
		headers['Prefer'] = 'respond-async'
	return headers


FILEARCHIVE_TYPE_ZIPARCHIVE = 'zip'
FILEARCHIVE_TYPE_DICOMDIR = 'dicomdir'
FILEARCHIVE_TYPE_SUPPORTED = (FILEARCHIVE_TYPE_ZIPARCHIVE, FILEARCHIVE_TYPE_DICOMDIR)
FILEARCHIVE_CHUNK_SIZE = 1024 * 1024


class ImagingDownloadCancelled(Exception):
	'''	Raised when the caller of a download asked for it to stop before it finished
	'''


def parse_image_orientation(coords):
	'''	Parse the provided coordinates to a row/column paris of X,Y,Z values

		@input coords (variable): If the input is a string, it will be parsed to a pair
			of image coordinates containing the x,y,z values for row/column image position
			values.

		@returns tuple (row,column) of ImageCoord
	'''
	# Split into a pair of x, y, z coordinates by delimeter. Try '\', ',', before 
	# falling back to ' '
	if isinstance(coords, six.string_types):

		# Split the string into x,y,z,x,y,z tuple
		coords = coords.split('\\' if '\\' in coords
			else ',' if ',' in coords
			else ' ')

		# Ensure that all expected values are present
		if not len(coords) == 6:
			raise ValueError('Invalid patient orientation, expected row/column x,y,z pairs')

		# Unpack components of the tuple into row and column ImageCoord
		row, col = ImageCoord(*tuple(float(v) for v in coords[:3])), ImageCoord(*tuple(float(v) for v in coords[3:]))
		coords = ImageOrientation(row, col)

	return coords


class KafkaMixin:
	''' Mixin class which provides methods for interfacing with Sonador/Orthanc's Kafka endpoints.

		@attr kafka_url (abstract/required): abstract property which specifies the URL to which
			Kafka requests should be sent.
	'''
	@property
	@abstractmethod
	def kafka_url(self):
		'''	URL which should be used to trigger export of resource data to the Orthanc Kafka topic.
		'''

	def fetch_kafka_data(self, *args, **kwargs):
		'''	Retrieve Kafka data payload for the resource. (Used for validating data structure and testing.)

			@returns dict
		'''
		r = self.pacs._request_get(
			self.pacs.orthanc_apiurl(self.kafka_url),
			lambda r: request_client_error(
				'Unable to retrieve Kafka data for %s on server %s. Status code: %s.'
					% (self.kafka_url, self.pacs.server_label, r.status_code),
				r),
			headers=self.pacs.orthanc_request_headers(**kwargs), verify=self.pacs.server.verify_ssl(**kwargs))

		return server_controloperation_json_response(r)

	def kafka_export(self, data=None, **kwargs):
		'''	Trigger export of the resource data to Kafka

			@returns dict
		'''
		r = self.pacs._request_post(
			self.pacs.orthanc_apiurl(self.kafka_url),
			lambda r: request_client_error(
				'Unable to trigger export of Kafka data for %s on server %s. Status code: %s.'
				% (self.kafka_url, self.pacs.server_label, r.status_code),
				r),
			json=data or {}, headers=self.pacs.orthanc_request_headers(**kwargs), verify=self.server.verify_ssl(**kwargs))

		return server_controloperation_json_response(r)


class ImagingResourceCoreMixin(KafkaMixin, metaclass=ABCMeta):
	'''	Mixin class with convenience properties for accessing common Orthanc data fields.
	'''
	main_dcmtags_attr = 'MainDicomTags'

	def fetch_meta(self, *args, headers=None, **kwargs):
		'''	Retrieve Orthanc metadata properties for the resource
		'''
		return server_controloperation_json_response(
			self.pacs._request_get(
				self.pacs.orthanc_apiurl(
					posixpath.join(self.resource_url, 'metadata'),
					query_params=json.dumps({ 'expand': True, })
				),
				lambda r: request_client_error(
					'Unable to retrieve metadata for %s on server %s. Status code: %s.' % (self.pk, self.pacs.server_label, r.status_code),
					r
				),
				headers=self.pacs.orthanc_request_headers(headers=headers)))

	@property
	def meta(self):
		if getattr(self, '_meta', None) is None:
			self._meta = self.fetch_meta()

		return self._meta

	def fetch_attachments(self, *args, **kwargs):
		'''	Retrieve Orthanc attachment metadata for the resource
		'''
		return server_controloperation_json_response(
			self.pacs._request_get(
				self.pacs.orthanc_apiurl(
					posixpath.join(self.resource_url, 'attachments'),
					query_params=json.dumps({ 'expand': True, })),
				lambda r: request_client_error(
					'Unable to retrieve attachments for %s on server %s. Status code: %s.' % (
						self.pk, self.pacs.server_label, r.status_code
					), r),
				headers=self.pacs.orthanc_request_headers(**kwargs)))

	@property
	def attachments(self):
		if getattr(self, '_attachments', None) is None:
			self._attachments = self.fetch_attachments()

		return self._attachments

	def attachment_info(self, attachment_uid, **kwargs):
		'''	Retrieve information about the specified attachment
		'''
		return server_controloperation_json_response(
			self.pacs._request_get(
				self.pacs.orthanc_apiurl(
					posixpath.join(self.resource_url, 'attachments', attachment_uid, 'info'), query_params={ 'expand': 'true' }),
				lambda r: request_client_error(
					'Unable to retrieve attachment %s for %s on server %s. Status code: %s.' % (
						attachment_uid, self.pk, self.pacs.server_label, r.status_code
					), r),
				headers=self.pacs.orthanc_request_headers(**kwargs)))

	def attachment_data(self, attachment_uid, **kwargs):
		'''	Retrieve attachment data (application/octent-stream)
		'''
		return self.pacs._request_get(
			self.pacs.orthanc_apiurl(
				posixpath.join(self.resource_url, 'attachments', attachment_uid, 'data')),
			lambda r: request_client_error(
				'Unable to retrieve attachment %s for %s on server %s. Status code: %s.' % (
					attachment_uid, self.pk, self.pacs.server_label, r.status_code,
				), r),
			headers=self.pacs.orthanc_request_headers(**kwargs))

	def _local_server_timestamp(self, key):
		'''	Server-side timestamp `key` of the resource from the data at hand, without a request: the
			resource JSON (expanded resources carry `LastUpdate`) or its `Metadata` document (bulk-content
			answers carry one).

			@input key (str): Orthanc metadata key (`LastUpdate`, `ReceptionDate`)
			@returns str or None: the value as the server wrote it; None when neither holds it
		'''
		value = self._objectdata.get(key)
		if value is None:
			value = (self._objectdata.get(IMAGING_SERVER_METADATA) or {}).get(key)
		return value

	def _server_timestamp(self, key):
		'''	Server-side timestamp `key` of the resource as a datetime: from the data at hand
			(`_local_server_timestamp`), else from the resource metadata (`meta`: one request that
			fetches every metadata key of the resource, cached).

			@input key (str): Orthanc metadata key (`LastUpdate`, `ReceptionDate`)
			@returns datetime.datetime or None: None when the server has no such value
		'''
		value = self._local_server_timestamp(key)
		if value is None:
			value = self.meta.get(key)
		return json_str2datetime(value) if isinstance(value, six.string_types) and value else value

	@property
	def mtime(self):
		'''	Date/time the resource was last modified on the imaging server (Orthanc `LastUpdate`
			metadata): the arrival of an instance, or a change to the resource or to one of its
			children. Distinct from `ts`, the date/time encoded in the DICOM headers, and from
			`ctime`, the time the resource appeared on the server. Read from the resource JSON or
			bulk-content metadata when present, else with one metadata request; cached.

			@returns datetime.datetime or None
		'''
		if getattr(self, '_mtime', None) is None:
			self._mtime = self._server_timestamp(IMAGING_SERVER_LAST_UPDATE)

		return self._mtime

	@property
	def lastupdate(self):
		'''	(DEPRECATED) Date/time the resource was last modified on the imaging server; alias of `mtime`

			@returns datetime.datetime or None
		'''
		return self.mtime

	@property
	def modified_from(self):
		if getattr(self, '_modified_from', None) is None:
			try:
				r =  self.pacs._request_get(
					self.pacs.orthanc_apiurl(
						posixpath.join(self.resource_url, 'metadata', 'ModifiedFrom'),
						query_params = json.dumps({'expand': True, })
					),
					lambda r: request_client_error(
						'Unable to retrieve metadata for %s on server %s. Status code: %s.' % (self.pk, self.pacs.server_label, r.status_code),
						r
					),
					headers=self.pacs.orthanc_request_headers(headers=None)
				).text
			except Exception as e:
				logger.warning('Imaging resource for %s is not modified from another resource' % self.pk)
				r = None
			setattr(self, '_modified_from', r)
		return getattr(self, '_modified_from', None)

	@property
	def tags_signature(self):
		if getattr(self, '_tags_signature', None) is None:
			r = self.pacs._request_get(
				self.pacs.orthanc_apiurl(
					posixpath.join(self.resource_url, 'metadata', IMAGING_SERVER_DICOMTAGS_SIGNATURE),
					query_params = json.dumps({'expand': True, })
				),
				lambda r: request_client_error(
					'Unable to retrieve metadata for %s on server %s. Status code: %s.' % (self.pk, self.pacs.server_label, r.status_code),
					r
				),
				headers=self.pacs.orthanc_request_headers(headers=None)
			).text
			setattr(self, '_tags_signature', json_str2datetime(r))

		return getattr(self, '_tags_signature', None)

	@property
	def stable(self):
		return self._objectdata.get('IsStable')

	@property
	def dicomdata(self):
		return self._objectdata.get(self.main_dcmtags_attr, {})

	@property
	@abstractmethod
	def resource_url(self):
		'''	URL for the imaging resource
		'''

	@property
	def url(self):
		return self.resource_url

	def modify(self, replace=None, remove=None, keep=None, keep_source=None,
			remove_private_tags=False, force=False, transcode=None, private_creator=None,
			modify=None, headers=None, verify=None, **kwargs):
		'''	Modify tags or metadata associated with a DICOM resource.  The modified DICOM instances will be stored into a brand 
			new resource, whose Orthanc identifiers will be returned by the job. 

			@input replace (dict): Dictionary of DICOM tags to be replaced for the resource
			@input remove (iterable of tags): Iterable of tag names to be removed for the resource
			@input keep (iterable of tags, default=None): Iterable of tag names for which the 
				original values should be kept. If None, new values will be generated
				for StudyInstanceUID, SeriesInstanceUID, and SOPInstanceUID.
			@input keep_source (bool, default=true): if set to False, instructs Orthanc to remove
				the original sources. By default, the original resources are kept.
			@input remove_private_tags (bool, default=False): Flag that, when true, will cause
				private tags (i.e., manufacturer-specific tags) to be removed
			@input force (bool, default=False): Flag that, when true, allows modification of DICOM identifiers
				such as PatientID, StudyInstanceUID, SeriesInstanceuid, and SOPInstanceUID.
			@input transcode (str, default=None): Allows for the definition of the TransferSyntax of the 
				modified resources.

			@returns requests.Response
		'''
		modify = modify or {}
		if replace and not isinstance(replace, dict):
			raise TypeError('Unable to modify DICOM resource, replace terms must be submitted as a dictonary')
		if remove and not isinstance(remove, Iterable):
			raise TypeError('Unable to remove requested DICOM tags, remove terms must be submitted as an interable')

		# Create request structure
		modify.update({ 'RemovePrivateTags': remove_private_tags, 'Force': force })
		if replace:
			modify['Replace'] = replace
		if remove:
			modify['Remove'] = remove
		if remove_private_tags:
			modify['RemovePrivateTags'] = remove_private_tags
		if transcode:
			modify['Transcode'] = transcode
		if private_creator:
			modify['PrivateCreator'] = private_creator
		if keep:
			modify['Keep'] = keep
		if keep_source is not None:
			modify['KeepSource'] = keep_source

		# Execute operation
		logger.debug('Structure of modification request:\n%s' % json.dumps(modify))
		r = self.pacs._request_post(
			self.pacs.orthanc_apiurl(posixpath.join(self.resource_url, 'modify')),
			lambda r: request_client_error(
				'Unable to modify DICOM resource tags/metadata for %s on server %s. Status code: %s.' % (
					self.resource_url, self.pacs.server_label, r.status_code),
				r),
			json=modify, headers=self.pacs.orthanc_request_headers(headers=headers), verify=verify)

		logger.debug('Response from PACS imaging server:\n%s' % r.content)
		return r

	def delete(self, verify=None, headers=None, asynchronous=False, **kwargs):
		'''	Remove the imaging resource from Orthanc

			@input asynchronous (bool, default=False): ask for a deferred delete (`Prefer: respond-async`).
				The answer decides what is returned, not what was asked: 202 returns the deletion job
				the server accepted; 200 returns the response, as without the argument. A server
				without deferred deletion ignores the preference and removes the resource.

			A 200 means the resource was removed from the index. It is not evidence that its stored
			objects are gone. A refusal of a deferred delete raises its own error
			(`AdmissionLimitError` and `DeferredDeleteNotActiveError` with `retry_after`, `OpenJobError`);
			the delete is not sent again synchronously.

			@returns requests.Response, or DeletionJob for a deferred delete
		'''
		from ...errors import refusal_error
		r = self.pacs._request_delete(
			self.pacs.orthanc_apiurl(self.resource_url),
			lambda r: refusal_error(
				'Unable to delete resource %s from imaging server %s, a server error occurred' % (self.url, self.pacs.server_label),
				r),
			headers=self.pacs.orthanc_request_headers(headers=prefer_async(headers, asynchronous)), verify=verify, **kwargs)
		return self.pacs.deletion_answer(r, headers=headers, verify=verify)


class ImagingResourceParentMixin(object, metaclass=ABCMeta):
	'''	Mixin class which defines the resource/parent interface for Orthanc imaging resources
	'''
	@property
	@abstractmethod
	def parent(self):
		'''	Retrieve the parent of the current resource
		'''


class SonadorResourceCacheMixin:
	'''	Mixin class which provides methods for working with the Sonador resource including
		the interface for indexing and reconstructing resources.
	'''
	@property
	@abstractmethod
	def cache_indexurl(self):
		'''	Sonador cache URL used to index the resource
		'''

	def index(self, link=True, headers=None, rdata=None, **kwargs):
		''' Add the resouce to the Sonador resource cache.

			@returns requests.Response
		'''
		rdata = rdata or {}

		# Request components
		rdata['link'] = link

		r = self.pacs._request_post(
			self.pacs.orthanc_apiurl(self.cache_indexurl),
			lambda r: request_client_error(
				'Unable to add DICOM resource %s on server %s to the Sonador resource cache. Status code: %s.'
					% (self.cache_indexurl, self.pacs.server_label, r.status_code),
				r),
			json=rdata, headers=self.pacs.orthanc_request_headers(headers=headers), **kwargs)

		logger.debug('Response from PACS imaging server:\n%s' % r.content)
		return r

	def clear_index(self, headers=None, rdata=None, rkwargs=None, **kwargs):
		'''	Remove the entry of the resource from the Sonador resource cache, for a resource that the imaging
			server no longer holds or whose cached entry is stale. Makes one DELETE request.

			@input headers (dict, default=None): headers added to the request
			@input rdata (dict, default=None): JSON body of the request
			@input rkwargs (dict, default=None): keyword arguments of the request

			@returns requests.Response
		'''
		return self._clear_index(headers=headers, rdata=rdata, rkwargs=rkwargs, **kwargs)

	def _clear_index(self, headers=None, rdata=None, rkwargs=None, **kwargs):
		'''	Remove the resource entry from the Sonador resource cache (`clear_index`)

			@returns requests.Response
		'''
		# Request keyword arguments
		rkwargs = rkwargs or {}

		if rdata:
			rkwargs['json'] = rdata or {}

		r = self.pacs._request_delete(
			self.pacs.orthanc_apiurl(self.cache_indexurl),
			lambda r: request_client_error(
				'Unable to remove DICOM resource %s from server %s Sonador resoruce cache. Status code: %s.'
					% (self.cache_indexurl, self.pacs.server_label, r.status_code),
				r),
			headers=self.pacs.orthanc_request_headers(headers=headers), **rkwargs)

		logger.warning('Response from PACS imaging server:\n%s' % r.content)
		return r

	def reconstruct(self, reconstruct_files=False, headers=None, verify=None, rdata=None):
		'''	Launch a job which to re-build the resource in the database. Refer to 
			https://api.orthanc-server.com/ for endpoint details.

			@input reconstruct_files (bool, default=False): When true, the reconstruction will
				also reconstruct the files of resources, which will re-code the instances to use 
				the server's "ingest transcoding" and "storage compression."

			@returns requests.Response
		'''
		rdata = rdata or {}

		# Request components
		if reconstruct_files:
			rdata['ReconstructFiles'] = reconstruct_files

		r = self.pacs._request_post(
			self.pacs.orthanc_apiurl(posixpath.join(self.resource_url, 'reconstruct')),
			lambda r: request_client_error(
				'Unable to reconstruct DICOM resource for %s on server %s. Status code: %s.'
					% (self.resource_url, self.pacs.server_label, r.status_code),
				r),
			json=rdata, headers=self.pacs.orthanc_request_headers(headers=headers), verify=verify)

		logger.debug('Response from PACS imaging server:\n%s' % r.content)
		return r


class ImagingResourceMixin(SonadorResourceCacheMixin, ImagingResourceCoreMixin):
	'''	Mixin class with convenience properties for accessing data fields on higher-order resources 
		such as series, studies, and patients.
	'''
	patient_dcmtags_attr = 'PatientMainDicomTags'

	@property
	def patientdata(self):
		return self._objectdata.get(self.patient_dcmtags_attr, {})

	def _cached_instances(self):
		'''	DICOM instances of the resource that are already at hand, read from the cached child
			collections down to the instances without a request. The patient, study and series models
			override this; the base returns None.

			@returns list of DcmInstance or None: None when a level is not cached
		'''
		return None

	def _fetch_instances(self, **kwargs):
		'''	DICOM instances of the resource with their server metadata, in one bulk-content request

			@returns list of DcmInstance
		'''
		bdata = self.pacs.fetch_bulk_content([self.pk], resource=IMAGING_SERVER_RESOURCE_IMAGE, **kwargs)
		return list(bdata.get(IMAGING_SERVER_RESOURCE_IMAGE) or [])

	@property
	def ctime(self):
		'''	Date/time the resource appeared on the imaging server: the reception of its earliest
			instance (Orthanc `ReceptionDate` metadata). Read from the instances at hand when every one
			carries its reception date (instances from a bulk-content answer do), else with one
			bulk-content request for the instances of the resource; cached. Distinct from `ts`, the
			date/time encoded in the DICOM headers, and from `mtime`, the last modification on the
			server.

			@returns datetime.datetime or None: None for a resource without instances
		'''
		if getattr(self, '_ctime', None) is None:
			instances = self._cached_instances()
			if instances is None or not all(dcm._local_server_timestamp(IMAGING_SERVER_RECEPTION_DATE) for dcm in instances):
				instances = self._fetch_instances()
			times = [dcm.ctime for dcm in instances]
			times = [t for t in times if t is not None]
			self._ctime = min(times) if times else None

		return self._ctime

	@property
	@abstractmethod
	def filearchive_url(self):
		''' File archive URL for the imaging resource
		'''

	@property
	@abstractmethod
	def dicomdir_url(self):
		''' DICOMDIR archive URL for the resource
		'''

	@property
	def user_acl_url(self):
		'''	URL for user authorization policies associated with the resource
		'''
		return posixpath.join(self.resource_url, 'acl/user')

	@property
	def dicomweb_user_acl_url(self):
		'''	DICOMweb URL for user ACL policies
		'''
		return posixpath.join(self.dicomweb_resource_url, 'acl/user')

	@property
	def group_acl_url(self):
		'''	URL for group authorization policies associated with the resource
		'''
		return posixpath.join(self.resource_url, 'acl/group')

	@property
	def dicomweb_group_acl_url(self):
		'''	DICOMweb URL for group ACL policies
		'''
		return posixpath.join(self.dicomweb_resource_url, 'acl/group')

	@property
	def dicomweb_filearchive_url(self):
		'''	DICOMweb URL for the resource file archive, addressed by DICOM UID rather than
			by Orthanc ID. (Compare filearchive_url, which addresses the same archive through
			the resource's Orthanc API URL.)
		'''
		return posixpath.join(self.dicomweb_resource_url, DICOMWEB_ENDPOINT_ARCHIVE)

	@property
	def dicomweb_manage_url(self):
		'''	DICOMweb URL for resource management operations, addressed by DICOM UID.

			DELETE removes the resource: the endpoint resolves the UID, confirms the resource
			exists, and answers 307 with a Location addressing the resource's own Orthanc API
			URL, where the removal is performed. The redirect must be followed with the method
			preserved. Registered for studies and series only, as are the DICOMweb ACL routes
			above.
		'''
		return posixpath.join(self.dicomweb_resource_url, DICOMWEB_ENDPOINT_MANAGE)

	def dicomweb_delete(self, asynchronous=False, verify=None, headers=None):
		'''	Remove the resource through its DICOMweb management route (studies and series). The route
			answers 307 to the resource's Orthanc API URL; the redirect is followed here with the same
			method and headers, `Prefer` included, and only to the origin of the first request.

			@returns as `delete()`
		'''
		from ...errors import refusal_error
		hdrs = self.pacs.orthanc_request_headers(headers=prefer_async(headers, asynchronous))
		url = self.pacs.orthanc_apiurl(self.dicomweb_manage_url)
		error = lambda r: refusal_error('Unable to delete resource %s through %s on imaging server %s.' % (
			self.url, self.dicomweb_manage_url, self.pacs.server_label), r)
		r = self.pacs._request_delete(url, error, headers=hdrs, verify=verify, allow_redirects=False)
		if r.status_code in (307, 308):
			location = urljoin(url, r.headers.get('Location') or '')
			if urlsplit(location)[:2] != urlsplit(url)[:2]:
				raise ClientOperationError('The management route of %s redirected to another origin (%s); the delete was not '
					'sent there.' % (self.url, urlsplit(location).netloc), http_code=r.status_code, response=r)
			r = self.pacs._request_delete(location, error, headers=hdrs, verify=verify, allow_redirects=False)
		return self.pacs.deletion_answer(r, headers=headers, verify=verify)

	@property
	def type(self):
		return self._objectdata.get('Type')

	def filearchive_endpoint(self, filearchive_type=FILEARCHIVE_TYPE_DICOMDIR):
		'''	Endpoint of the resource archive of the requested type: the ZIP archive of the DICOM files
			(`FILEARCHIVE_TYPE_ZIPARCHIVE`) or the DICOMDIR media archive (`FILEARCHIVE_TYPE_DICOMDIR`).

			@input filearchive_type (str, default=FILEARCHIVE_TYPE_DICOMDIR): archive type

			@returns str: endpoint relative to the imaging server
		'''
		if filearchive_type == FILEARCHIVE_TYPE_ZIPARCHIVE:
			return self.filearchive_url
		if filearchive_type == FILEARCHIVE_TYPE_DICOMDIR:
			return self.dicomdir_url

		raise TypeError('Unable to download archive of image data, invalid archive type: %s' % filearchive_type)

	def _filearchive_request(self, filearchive_type, verify=None, **kwargs):
		'''	Request the archive of the resource from the imaging server.

			@input filearchive_type (str): archive type
			@input verify (bool or str, default=None): TLS verification of the request
			@input kwargs: passed to the request (`stream=True` to read the archive as it arrives)

			@returns requests.Response
		'''
		return self.pacs._request_get(
			self.pacs.orthanc_apiurl(self.filearchive_endpoint(filearchive_type)),
			lambda r: request_client_error(
				'Unable to retrieve DICOM resource file data for %s on server % s. Status code: %s.' % (self.filearchive_url, self.pacs.server_label, r.status_code),
				r),
			headers=self.pacs.orthanc_request_headers(), verify=verify, **kwargs)

	def download_filearchive(self, fileobj, filearchive_type=FILEARCHIVE_TYPE_DICOMDIR, verify=None,
			chunk_size=FILEARCHIVE_CHUNK_SIZE, progress=None, cancelled=None):
		'''	Write the ZIP archive of all data associated with the resource to a file as it arrives, so
			that the archive is never held in memory. Makes one request.

			@input fileobj (binary file object): open, writable file the archive is written to
			@input filearchive_type (str, default=FILEARCHIVE_TYPE_DICOMDIR): archive type
			@input verify (bool or str, default=None): TLS verification of the request
			@input chunk_size (int, default=FILEARCHIVE_CHUNK_SIZE): bytes read from the server at a time
			@input progress (callable, default=None): called as `progress(received, expected)` after
				each chunk with the bytes written so far and the size the server announced (None when
				it announced none, as for an archive the server builds while sending it)
			@input cancelled (callable, default=None): called before each chunk is written; a true
				result stops the transfer with `ImagingDownloadCancelled`

			@returns int: bytes written
		'''
		r = self._filearchive_request(filearchive_type, verify=verify, stream=True)
		try:
			expected = int(r.headers.get('Content-Length') or 0) or None
			received = 0
			for chunk in r.iter_content(chunk_size=chunk_size):
				if cancelled is not None and cancelled():
					raise ImagingDownloadCancelled('Download of the archive of %s was cancelled' % self.pk)

				fileobj.write(chunk)
				received += len(chunk)
				if progress is not None:
					progress(received, expected)

			return received
		finally:
			r.close()

	def statistics(self, verify=None):
		'''	Storage statistics of the resource as the imaging server reports them: the number of
			child resources and the stored size (`DiskSize` and `UncompressedSize`, bytes as strings).
			The stored size is an upper estimate of the size of the resource archive. Makes one request.

			@input verify (bool or str, default=None): TLS verification of the request

			@returns dict
		'''
		return self.pacs._request_get(
			self.pacs.orthanc_apiurl(posixpath.join(self.resource_url, 'statistics')),
			lambda r: request_client_error(
				'Unable to retrieve statistics for %s on server %s. Status code: %s.' % (self.resource_url, self.pacs.server_label, r.status_code),
				r),
			headers=self.pacs.orthanc_request_headers(), verify=verify).json()

	def filearchive(self, cache=False, filearchive_type=FILEARCHIVE_TYPE_DICOMDIR, verify=None, **kwargs):
		'''	Retrieve a ZIP archive of all data associated with the resource. The archive is held in
			memory; `download_filearchive` writes it to a file as it arrives instead.

			@input cache (bool, default=False): Cache the data locally to speed up access.

			@returns zipfile.ZipFile
		'''
		# Retrieve cached copy of the file (if available)
		if getattr(self, '_filearchive', None):
			return self._filearchive

		# Retrieve file data from Orthanc
		r = self._filearchive_request(filearchive_type, verify=verify)

		# Initialize file archive from request data, cache (if indicated)
		farchive = response2filearchive(r, **kwargs)
		if cache:
			setattr(self, '_filearchive', farchive)

		return farchive

	def anonymize(self, replace=None, keep=None, remove=None, keep_private_tags=True, 
			dicom_version=DCM_VERSION_2021b, anonymize=None, headers=None, verify=None):
		'''	Anonymize the resource. Anonymization erases all tags specified in Table E.1-1 from PS 3.15
			 of the DICOM standard. (Refer to 
			 http://dicom.nema.org/medical/dicom/current/output/chtml/part15/chapter_E.html#table_E.1-1.)

			 @input replace (dict, default=None): dict of DICOM tags to replace on the resource.
				Example: { 'PatientName': 'Example Patient', '0010-1011': 'Example Tag Value'}.
				Replacements are applied after all the tags to anonymize have been removed. replace
				may be used to add new tags to the resource.
			 @input keep (iterable, default=None): iterable of tags to be preserved from full anonymization.
			 @input keep_private_tags (bool, default=True): preserves private (manufacturer-specific) tag
				values. The default behavior of the server is to remove the tags.
			 @input dicom_version (str, default='2021b'): version of the DICOM standard to be used
				for anonymization.
			 @input remove (iterable, default=None): iterable ot tags to be removed outside of those
				specified in the standard.

			 @returns request.Response
		'''
		anonymize = anonymize or {}
		if replace and not isinstance(replace, dict):
			raise TypeError('Unable to anonymize DICOM resource, replace terms must be submitted as a dictionary.')
		if remove and not isinstance(remove, Iterable):
			raise TypeError('Unable to remove DICOM tags, remove terms must be submitted as an iterable.')

		# Create request structure
		anonymize.update({ 'KeepPrivateTags': keep_private_tags, 'DicomVersion': dicom_version })
		if replace:
			anonymize['Replace'] = replace
		if remove:
			anonymize['Remove'] = remove
		if keep:
			anonymize['Keep'] = keep

		# Execute operation
		logger.debug('Structure of modification request:\n%s' % json.dumps(anonymize))
		r = self.pacs._request_post(
			self.pacs.orthanc_apiurl(posixpath.join(self.resource_url, 'anonymize')),
			lambda r: request_client_error(
				'Unable to anonymize DICOM resource tags for %s on server %s. Status code: %s.' % (
					self.resource_url, self.pacs.server_label, r.status_code),
				r),
			json=anonymize, headers=self.pacs.orthanc_request_headers(headers=headers), verify=verify)

		logger.debug('Response from PACS imaging server:\n%s' % r.content)
		return r

	@property
	def user_acl_modelcollection_class(self):
		'''	Model collection class that should be used to initialize user ACL collections
		'''
		from .auth import OrthancUserResourceAccessControlListCollection
		return OrthancUserResourceAccessControlListCollection

	def fetch_user_acl(self, **kwargs):
		'''	Retrieve user ACL policies associated with the resource

			@returns collection of ACL policies
		'''
		return self.user_acl_modelcollection_class.fetch(parent=self, **kwargs)

	def user_acl_from_json(self, jdata, **kwargs):
		'''	Initialize ACL collection from JSON

			@returns collection of user ACL policies
		'''
		return self.server._init_dataclass_from_json(
			self.user_acl_modelcollection_class, jdata, pacs=self.pacs, **kwargs)

	@property
	def user_acl(self):
		'''	User ACL policies associated with the resource
		'''
		if getattr(self, '_user_acl', None) is None:
			setattr(self, '_user_acl', self.fetch_user_acl())

		return self._user_acl

	@user_acl.setter
	def user_acl(self, acl_collection):
		'''	Set user ACL policy collection for the resource
		'''
		if not isinstance(acl_collection, self.user_acl_modelcollection_class):
			raise ValueError('Input must be an instance of a user ACL collection')

		setattr(self, '_user_acl', acl_collection)

	def create_user_acl(self, user, policy, fetch_existing=True, update_existing=True, **kwargs):
		'''	Create policy for the provided user
		'''
		if not isinstance(user, SonadorUser):
			raise ValueError('Input must be a Sonador user instance')
		if not isinstance(policy, dict):
			raise ValueError('Invalid user ACL policy')

		policy['User'] = user.pk
		try:
			return self.user_acl_modelcollection_class.create(self, policy, **kwargs)
		
		except ClientOperationError as err:
			_details = getattr(err, 'details', {})

			# Attempt to retrieve existing instance of the ACL
			if fetch_existing and only_duplicate_resource_error(err, field_check='User'):

				# Inspect server response for ID of existing policy
				if _details.get(gcapicodes.SERVER_RESPONSE):
					_rdata = json.loads(_details.get(gcapicodes.SERVER_RESPONSE))

					# Retrieve existing model instance
					if _rdata.get(gcapicodes.OBJECT_DATA) \
						and _rdata.get(gcapicodes.OBJECT_DATA, {}).get(self.user_acl_modelcollection_class.model.pk_attr):
						_acl = self.get_user_acl(
							_rdata.get(gcapicodes.OBJECT_DATA, {}).get(self.user_acl_modelcollection_class.model.pk_attr), **kwargs)

						# Update the existing policy to match the requested policy
						if update_existing:
							_acl.update(policy)
							_acl = self.get_user_acl(_acl.pk, **kwargs)

						return _acl

			raise err

	def get_user_acl(self, cid, *args, **kwargs):
		'''	Retrieve the specified user ACL policy

			@input cid (str): Orthanc resource ID (resource.pk) of the ACL to be retrieved.

			@returns user ACL instance
		'''
		return self.user_acl_modelcollection_class.fetch_modelinstance(self, cid, *args, **kwargs)

	@property
	def group_acl_modelcollection_class(self):
		'''	Model collection class that should be used to initialize group ACL collections
		'''
		from .auth import OrthancGroupResourceAccessControlListCollection
		return OrthancGroupResourceAccessControlListCollection

	def fetch_group_acl(self, **kwargs):
		'''	Retrieve group ACL policies associated with the resource

			@returns collection of ACL policies 
		'''
		return self.group_acl_modelcollection_class.fetch(parent=self, **kwargs)

	def group_acl_from_json(self, jdata, **kwargs):
		'''	Initialize ACL collection from JSOn

			@returns collection of group ACL policies
		'''
		return self.server._init_dataclass_from_json(
			self.group_acl_modelcollection_class, jdata, pacs=self.pacs, **kwargs)

	@property
	def group_acl(self):
		'''	Group ACL policies associated with the resource
		'''
		if getattr(self, '_group_acl', None) is None:
			setattr(self, '_group_acl', self.fetch_group_acl())

		return self._group_acl

	@group_acl.setter
	def group_acl(self, acl_collection):
		if not isinstance(acl_collection, self.group_acl_modelcollection_class):
			raise ValueError('Input must be an instance of a group ACL collection')

		setattr(self, '_group_acl', acl_collection)

	def create_group_acl(self, group, policy, fetch_existing=True, update_existing=True, **kwargs):
		'''	Create policy for the provided group
		'''
		if not isinstance(group, SonadorGroup):
			raise ValueError('Input must be a Sonador group instance')
		if not isinstance(policy, dict):
			raise ValueError('Invalid group ACL policy')

		policy['Group'] = group.pk
		try:
			return self.group_acl_modelcollection_class.create(self, policy, **kwargs)

		except ClientOperationError as err:
			_details = getattr(err, 'details', {})

			# Attempt to retrieve existing instance of the ACL
			if fetch_existing and only_duplicate_resource_error(err, field_check='Group'):

				# Inspect server response for ID of existing policy
				if _details.get(gcapicodes.SERVER_RESPONSE):
					_rdata = json.loads(_details.get(gcapicodes.SERVER_RESPONSE))

					# Retrieve existing model instance
					if _rdata.get(gcapicodes.OBJECT_DATA) \
						and _rdata.get(gcapicodes.OBJECT_DATA, {}).get(self.group_acl_modelcollection_class.model.pk_attr):
						_acl = self.get_group_acl(
							_rdata.get(gcapicodes.OBJECT_DATA, {}).get(self.group_acl_modelcollection_class.model.pk_attr), **kwargs)

						# Update the existing policy to match the requested policy
						if update_existing:
							_acl.update(policy)
							_acl = self.get_group_acl(_acl.pk, **kwargs)

						return _acl

			raise err

	def get_group_acl(self, cid, *args, **kwargs):
		'''	Retrieve the specified group ACL policy

			@input cid (str): Orthanc resource ID (resource.pk) of the ACL to be retrieved.

			@returns group ACL instance
		'''
		return self.group_acl_modelcollection_class.fetch_modelinstance(self, cid, *args, **kwargs)


# Imaging Resource Base Collection
class ImagingResourceBaseCollection(ImagingServerChildCollection):
	'''	Collection of imaging resources stored in a Sonador managed PACS imaging server.
		The base collection defines an interface that can be used to bulk populate
		models related to the instances within the collection.
	'''
	@abstractmethod
	def bulkpopulate_related(self, *args, **kwargs):
		'''	Populate models related to collection instances in the most efficient manner possible
			via the Orthanc /tools/bulk-content endpoint.
		'''


# PACS Imaging


IMAGING_PATIENT_OUTPUT_COLUMNS = OrderedDict((
		('pk', 'Patient ID'),
		('patient_name', 'Patient Name'),
		('patientid', 'MRN'),
		('patient_sex', 'Sex'),
		('birth_date', 'Birth Date'),
	))


class ImagingPatient(ImagingResourceMixin, ImagingServerChildBaseObject):
	'''	Patient 
	'''
	pk_attr = 'ID'
	tabulate_output_columns = IMAGING_PATIENT_OUTPUT_COLUMNS
	fetch_endpoint = 'patients'
	cache_queryurl = '/cache/patients'

	resource_level = IMAGING_SERVER_RESOURCE_PATIENT

	@property
	def resource_url(self):
		return posixpath.join(self.fetch_endpoint, self.pk)

	@property
	def filearchive_url(self):
		return posixpath.join(self.fetch_endpoint, self.pk, 'archive')

	@property
	def dicomdir_url(self):
		return posixpath.join(self.fetch_endpoint, self.pk, 'media')

	@property
	def cache_indexurl(self):
		return posixpath.join(self.cache_queryurl, self.pk, 'index')

	@property
	def kafka_url(self):
		return posixpath.join(self.resource_url, 'kafka')

	@property
	def patient_name_vr(self):
		if self.patient_name:
			return str2name(self.patient_name)

	@property
	def name(self):
		return self.patient_name_vr

	@property
	def patient_name(self):
		return self.dicomdata.get(DCMHEADER_PATIENT_NAME)

	@property
	def patientid(self):
		return self.dicomdata.get(DCMHEADER_PATIENT_ID)

	@property
	def patient_sex(self):
		return self.dicomdata.get(DCMHEADER_PATIENT_SEX)

	@property
	def birth_datestr(self):
		return self.dicomdata.get(DCMHEADER_PATIENT_BIRTHDATE)

	@property
	def birth_date(self):
		'''	Patient birth date

			@returns datetime.date
		'''
		if getattr(self, '_birthdate', None) is None and self.birth_datestr:
			setattr(self, '_birthdate', dcm_str2date(self.birth_datestr))

		return getattr(self, '_birthdate', None)

	@property
	def studies(self):
		return self._objectdata.get('Studies')

	def fetch_studies(self, **kwargs):
		'''	Retrieve details of the studies associated with the patient

			@returns collection of DICOM study instances associated with the current patient
		'''
		verify = kwargs.get('verify', None)

		# Retrieve study details
		r = self.pacs._request_get(
			self.pacs.orthanc_apiurl(posixpath.join(self.resource_url, 'studies')),
			lambda r: request_client_error(
				'Unable to retrieve details for patient %s studies on server %s. Status code: %s.' % (
					self.pk, self.pacs.server_label, r.status_code),
				r),
			headers=self.pacs.orthanc_request_headers(headers=kwargs.get('headers')), verify=verify)

		# Parse response and return collection
		return self.server._init_dataclass(ImagingStudyCollection, r, pacs=self.pacs, patient=self, **kwargs)

	def studies_from_json(self, jdata, **kwargs):
		'''	Initialize studies collection from JSON structure.
		'''
		return self.server._init_dataclass_from_json(
			ImagingStudyCollection, jdata, pacs=self.pacs, patient=self, **kwargs)

	@property
	def studies_collection(self):
		'''	Cached property for retrieving the study instances associated with the patient
		'''
		if getattr(self, '_studies', None) is None:
			setattr(self, '_studies', self.fetch_studies())

		return self._studies

	@studies_collection.setter
	def studies_collection(self, studies_collection):
		''' Study instances associated with the patient
		'''
		if not isinstance(studies_collection, ImagingStudyCollection):
			raise ValueError("Study must be an instance of the Studies Collection")

		setattr(self, '_studies', studies_collection)

	def _cached_instances(self):
		'''	Instances of the cached studies of the patient, without a request

			@returns list of DcmInstance or None: None when the studies or one of their levels is not cached
		'''
		studies = self.__dict__.get('_studies')
		if studies is None:
			return None
		instances = []
		for study in studies:
			cached = study._cached_instances()
			if cached is None:
				return None
			instances.extend(cached)
		return instances

	def fetch_series(self, **kwargs):
		'''	Retrieve details of the series associated with the patient

			@returns collection of DICOM series instances that associated with the current patient
		'''

		verify = kwargs.get('verify', None)

		# Retrieve series details
		r = self.pacs._request_get(
			self.pacs.orthanc_apiurl(posixpath.join(self.resource_url, 'series')),
			lambda r: request_client_error(
				'Unable to retrieve details for patient %s series on server %s. Status code: %s.' % (
					self.pk, self.pacs.server_label, r.status_code),
				r),
			headers=self.pacs.orthanc_request_headers(headers=kwargs.get('headers')), verify=verify)

		# Parse response and return collection
		return self.server._init_dataclass(ImagingSeriesCollection, r, pacs=self.pacs, patient=self, **kwargs)

	def series_from_json(self, jdata, **kwargs):
		'''	Initialize series collection from JSON structure
		'''
		return self.server._init_dataclass_from_json(
			ImagingSeriesCollection, jdata, pacs=self.pacs, patient=self, **kwargs)

	@property
	def series_collection(self):
		'''	Cached property for retrieving the series instances associated with the patient
		'''
		if getattr(self, '_series', None) is None:
			setattr(self, '_series', self.fetch_series())

		return self._series


class ImagingPatientCollection(ImagingResourceBaseCollection):
	'''	Collection of patients
	'''
	model = ImagingPatient

	def bulkpopulate_related(self, *args, child_studies=True, child_series=True, child_instances=False, parse_sr=False, **kwargs):
		'''	Populate models related to collection instances in the most efficient manner possible.

			@input child_studies (bool, default=True): bulk populate "studies_collection" of collection instances.
			@input child_series (bool, default=True): bulk populate "series_collection" of child studies.
			@input child_instances (bool, default=False): bulk populate the DICOM instances of the series.
			@input parse_sr (bool, default=False): with `child_instances`, parse the current document of each SR series of
				the studies in the same pass (one `file` request per SR series).
		'''
		if child_series and not child_studies:
			raise ValueError('Unable to populate series data, option rquires that study be retrieved.')

		if child_studies:
			studies_uids = []

			# Aggregate patient UIDs
			for p in self:
				studies_uids.extend(p.studies)

			# Retrieve child studies and unpack
			bdata = self.pacs.fetch_bulk_content(studies_uids, *args, **kwargs)
			bdata_study = bdata.get(IMAGING_SERVER_RESOURCE_STUDY)

			# Unpack data
			for p in self:

				# Study
				if bdata_study:
					p.studies_collection = p.studies_from_json(
						[bdata_study.get_modelinstance(sid)._objectdata for sid in p.studies if bdata_study.get_modelinstance(sid)])

		if child_series:
			series_uids = []

			# Aggregate series UIDs
			for p in self:
				for s in p.studies_collection:
					series_uids.extend(s.series)

			# Retrieve child series and unpack
			bdata = self.pacs.fetch_bulk_content(series_uids, *args, include_instances=child_instances, **kwargs)
			bdata_series = bdata.get(IMAGING_SERVER_RESOURCE_SERIES)
			bdata_instances = bdata.get(IMAGING_SERVER_RESOURCE_IMAGE)

			# Unpack data
			for p in self:
				for s in p.studies_collection:

					# Series (grandchildren) of child study
					if bdata_series:

						s.series_collection = s.series_from_json(
							[bdata_series.get_modelinstance(sid)._objectdata for sid in s.series if bdata_series.get_modelinstance(sid)])

						# Instances (great-grandchildren) of grandchild series
						if bdata_instances:
							for sx in s.series_collection:

								sx.instances_collection = sx.dcminstances_from_json(
									[bdata_instances.get_modelinstance(dcm_id)._objectdata for dcm_id in sx.instances if bdata_instances.get_modelinstance(dcm_id)])

						# Populate study subcollections: DICOM-SR, DICOM-SEG
						s._populate_subcollections(populate_dcm_instances=child_instances and bdata_instances,
							parse_sr=parse_sr and child_instances and bool(bdata_instances))


IMAGING_STUDY_OUTPUT_COLUMNS = OrderedDict((
		('patient', 'Parent Patient'),
		('pk', 'Study ID'),
		('patient_name', 'Patient Name'),
		('patientid', 'MRN'),
		('accession_number', 'Accession#'),
		('study_date', 'Study Date'),
		('physician', 'Requesting Physician'),
		('description', 'Description'),
	))


class ImagingStudy(ImagingResourceMixin, ImagingResourceParentMixin, ImagingServerChildBaseObject):
	'''	Imaging study: set of sequences/series/scans
	'''
	pk_attr = 'ID'
	tabulate_output_columns = IMAGING_STUDY_OUTPUT_COLUMNS
	fetch_endpoint = 'studies'
	cache_queryurl = '/cache/studies'

	parent_class = ImagingPatient
	resource_level = IMAGING_SERVER_RESOURCE_STUDY

	def __init__(self, *args, **kwargs):
		self._parent = kwargs.pop('patient', None)
		super().__init__(*args, **kwargs)

		# Study timestamp (parsed from StudyDate and StudyTime)
		self._sts = DicomDatetimePair(self.study_datestr, self.study_timestr, meta=DCMTS_STUDY)

	@property
	@functools.lru_cache()
	def hmeta_key(self):
		'''	Study metadata key: resource, UID header, and DICOM UID
		'''
		return DicomMetaKey(IMAGING_SERVER_RESOURCE_STUDY, DCMHEADER_STUDY_INSTANCE_UID, self.study_uid)

	@property
	@functools.lru_cache()
	def hmeta(self):
		'''	Study metadata: description
		'''
		return DicomMeta(self.description, None, meta=self.hmeta_key)

	@property
	def resource_url(self):
		return posixpath.join(self.fetch_endpoint, self.pk)

	@property
	def dicomweb_resource_url(self):
		return posixpath.join(self.pacs.dicomweb_root, self.fetch_endpoint, self.study_uid)

	@property
	def filearchive_url(self):
		return posixpath.join(self.resource_url, 'archive')

	@property
	def dicomdir_url(self):
		return posixpath.join(self.resource_url, 'media')

	@property
	def cache_indexurl(self):
		return posixpath.join(self.cache_queryurl, self.pk, 'index')

	@property
	def worklist_reviewer_url(self):
		'''	URL for reviewer worklist items associated with the study
		'''
		return posixpath.join(self.resource_url, 'worklists')

	@property
	def dicomweb_worklist_reviewer_url(self):
		'''	DICOMweb reviewer worklist item URL for the study
		'''
		return posixpath.join(self.dicomweb_resource_url, 'worklists')

	@property
	def kafka_url(self):
		return posixpath.join(self.resource_url, 'kafka')

	@property
	def patient(self):
		'''	Orthanc ID of the study's patient. Studies initialized from DICOMweb data (such as the
			studies of user worklist items) do not include it: it is retrieved from the study's
			Orthanc resource on first use.
		'''
		_patient = self._objectdata.get(IMAGING_SERVER_PARENT_PATIENT)
		if not _patient and self.pk and getattr(self, 'pacs', None) is not None:
			_patient = self.pacs.get_study(self.pk)._objectdata.get(IMAGING_SERVER_PARENT_PATIENT)
			if _patient:
				self._objectdata[IMAGING_SERVER_PARENT_PATIENT] = _patient

		return _patient

	@property
	def parent(self):
		'''	Retrieve the parent patient for the study
		'''
		if getattr(self, '_parent', None) is None:
			self._parent = self.pacs.get_patient(self.patient)

			# Propagate cache lookup settings of current instance
			if getattr(self, 'resource_cache_lookup', None) is not None:
				setattr(self._parent, 'resource_cache_lookup', self.resource_cache_lookup)

		return self._parent
		
	@parent.setter
	def parent(self, patient_model):
		'''	Sets the parent patient for the study
		'''
		if not isinstance(patient_model, ImagingPatient):
			raise ValueError("Input must be a instance of a patient")

		setattr(self, '_parent', patient_model)

	def parent_from_json(self, jdata, **kwargs):
		''' Initialize patient model from the provided JSON data.
		'''
		return self.server._init_dataclass_from_json(ImagingPatient, jdata, pacs=self.pacs, **kwargs)

	@property
	def model_patient(self):
		return self.parent

	@property
	def study_uid(self):
		return self.dicomdata.get(DCMHEADER_STUDY_INSTANCE_UID)

	@property
	def study_id(self):
		return self.dicomdata.get(DCMHEADER_STUDY_ID)

	@property
	def patient_name(self):
		return self.patientdata.get('PatientName')

	@property
	def patientid(self):
		return self.patientdata.get('PatientID')

	@property
	def description(self):
		return self.dicomdata.get('StudyDescription')

	@property
	def accession_number(self):
		return self.dicomdata.get('AccessionNumber')

	@property
	def study_datestr(self):
		return self.dicomdata.get(DCMHEADER_STUDY_DATE)

	@property
	def study_date(self):
		'''	Date that the study was acquired. (Parsed from study_datestr.)
		'''
		return self._sts.date_value

	@property
	def study_timestr(self):
		return self.dicomdata.get(DCMHEADER_STUDY_TIME)

	@property
	def study_time(self):
		return self._sts.time_value

	@property
	def ts(self):
		'''	Date/time that the study was acquired (created from study_date and study_time properties).
			Returns None is there is no study date value. Study time is used if available, with midnight
			being used if it is not.
		'''
		try:
			if getattr(self, '_ts', None) is None and self.study_date:
				self._ts = self._sts.ts
		
		except Exception as err:
			logger.error('Invalid study timestamp. Error: "%s"' % err)
			self._ts = None

		return getattr(self, '_ts', None)

	@property
	def modalities(self):
		'''	List of modalities in the study
		'''
		return self.dicomdata.get(DCMHEADER_MODALITIES_IN_STUDY)

	@property
	def physician(self):
		return self.dicomdata.get('RequestingPhysician')

	@property
	def series(self):
		return self._objectdata.get('Series')

	def fetch_series(self, **kwargs):
		'''	Retrieve details of the series associated with the study

			@returns collection of DICOM series instances that associated with the current study
		'''
		# SSL verification of the Sonador connection unless given (through the imaging server, which also
		# covers studies constructed with the imaging server as `server`)
		verify = self.pacs.verify_ssl(verify=kwargs.get('verify', None))

		# Retrieve series details
		r = self.pacs._request_get(
			self.pacs.orthanc_apiurl(posixpath.join(self.resource_url, 'series')),
			lambda r: request_client_error(
				'Unable to retrieve details for study %s series on server %s. Status code: %s.' % (
					self.pk, self.pacs.server_label, r.status_code),
				r),
			headers=self.pacs.orthanc_request_headers(headers=kwargs.get('headers')), verify=verify)

		# Parse response and return collection
		return self.server._init_dataclass(ImagingSeriesCollection, r, pacs=self.pacs, study=self, **kwargs)

	def series_from_json(self, jdata, **kwargs):
		'''	Initialize series collection from JSON structure
		'''
		return self.server._init_dataclass_from_json(
			ImagingSeriesCollection, jdata, pacs=self.pacs, study=self, **kwargs)

	@property
	def series_collection(self):
		'''	Series instances associated with the study
		'''
		
		if getattr(self, '_series', None) is None:
			setattr(self, '_series', self.fetch_series())

		return self._series
	
	@series_collection.setter
	def series_collection(self, series_collection):
		'''	Series instances associated with the study
		'''
		if not isinstance(series_collection, ImagingSeriesCollection):
			raise ValueError("Series must be a instance of the Series Collection")

		setattr(self, '_series', series_collection)

	def _cached_instances(self):
		'''	Instances of the cached series of the study, without a request

			@returns list of DcmInstance or None: None when the series or their instances are not cached
		'''
		series = self.__dict__.get('_series')
		if series is None:
			return None
		instances = []
		for sx in series:
			cached = sx._cached_instances()
			if cached is None:
				return None
			instances.extend(cached)
		return instances

	def fetch_sr(self, **kwargs):
		'''	Fetch the DICOM-SR instances that are associated with the study
		'''
		return self.pacs.query_sr({ DCMHEADER_STUDY_INSTANCE_UID: self.study_uid, }, 
			rapid_lookup=getattr(self, 'resource_cache_lookup', None), pacs=self.pacs, study=self, **kwargs)

	def sr_from_json(self, jdata, **kwargs):
		''' Initialize segmentation collection from JSON structure
		'''
		from .sr import DcmSRSeriesCollection
		return self.server._init_dataclass_from_json(
			DcmSRSeriesCollection, jdata, pacs=self.pacs, study=self, **kwargs)

	@property
	def sr_collection(self):
		'''	DICOM-SR instances associated with the study
		'''
		if getattr(self, '_sr', None) is None:
			setattr(self, '_sr', self.fetch_sr())

		return self._sr

	@sr_collection.setter
	def sr_collection(self, sr_collection):
		'''	Set SR collection instances which belong to the study
		'''
		from .sr import DcmSRSeriesCollection
		if not isinstance(sr_collection, DcmSRSeriesCollection):
			raise ValueError('Input must be an instance of a DcmSRSeriesCollection')

		setattr(self, '_sr', sr_collection)

	def parse_sr(self, report_class=None, strict=False, all_revisions=False, **kwargs):
		'''	Parse the current document of every SR series of the study, or every document with
			`all_revisions=True` (`DcmSRSeriesCollection.parse`). The current-document parse costs one
			`file` request per SR series unless its file is cached; `all_revisions=True` costs one per
			revision whose file is not cached. Either way the instance collection of each SR series is
			fetched first unless the study was populated with `bulkpopulate_related(child_instances=True)`.
			The reports are cached on the instances.

			@input report_class (subclass of SonadorBaseSR, default=SonadorComprehensiveSR3D)
			@input strict (bool, default=False): raise SRDiagnosticError on a `warning` or `error`
				diagnostic, in the selection of the current document and in the parse
			@input all_revisions (bool, default=False): parse the superseded revisions as well
			@returns DcmSRSeriesCollection: the SR series collection of the study
		'''
		return self.sr_collection.parse(report_class=report_class, strict=strict, all_revisions=all_revisions, **kwargs)

	def invalidate_findings(self):
		'''	Drop the parsed reports of the SR series of the study, so that the next `findings` or
			`measurements` access (or `report` access on an instance) parses the current documents again.
			The cached files are kept.
		'''
		if self.__dict__.get('_sr') is not None:
			self._sr.invalidate()

	def timepoints(self, *, imaging=False, **kwargs):
		'''	Timepoints of the study, each with the SR series that belong to it (`DcmSRSeriesCollection.timepoints`):
			the default timepoint first, then the defined timepoints in their order. After
			`bulkpopulate_related(child_instances=True)` on the study collection, costs at most one `simplified-tags`
			request per SR series, and none for a current document whose report, file or tags are cached.

			With `imaging=True` the other series of the study (`series_collection`, every modality but SR) are grouped
			with the SR series, each under its own timepoint (`ImagingSeries.get_timepoint`) or under the default
			timepoint when it has none. The entries have the same keys, order and values rule: the default timepoint
			holds the SR series and then the other series, in collection order; a defined timepoint holds its
			members ordered by Series Instance UID, its values are those of the member with the lowest Series
			Instance UID, and members that differ in any field record `timepoint-attribute-mismatch`. After the same
			bulk population this adds at most one `simplified-tags` request per series that is not an SR series, for
			its first instance, and none for a series whose series tags carry the timepoint sequence or whose first
			instance has its tags cached.

			@input imaging (bool, default=False): group the series that are not SR series as well
			@input kwargs: `diagnostics` (list, default=the `diagnostics` of the SR series collection), `strict`
			@returns OrderedDict: `{TIMEPOINT_DEFAULT or timepoint UID: TimepointMembers(timepoint, series)}`
		'''
		if not imaging:
			return self.sr_collection.timepoints(**kwargs)

		sr_collection = self.sr_collection
		sr_uids = set(sx.series_uid for sx in sr_collection)
		other_series = [sx for sx in self.series_collection if sx.modality != DCM_MODALITY_SR and sx.series_uid not in sr_uids]
		diagnostics = kwargs.get('diagnostics')
		return sr_collection._timepoint_groups(sr_collection.diagnostics if diagnostics is None else diagnostics,
			kwargs.get('strict', False), other_series=other_series)

	def landmarks(self, series_uid=None, frame_of_reference_uid=None, timepoint_uid=None, **kwargs):
		'''	Landmark sets of the study: the current document of every SR series, with the request budget of `findings`
			(the parsed reports are shared).

			@input series_uid (str, default=None), frame_of_reference_uid (str, default=None): narrowing
			@input timepoint_uid (str, default=None): timepoint to narrow to, as `findings`
			@input kwargs: `all_revisions`, `diagnostics`, `strict`
			@returns dict: `{series_uid: [LandmarkSet, ...]}`
		'''
		return self.sr_collection.landmarks(series_uid=series_uid, frame_of_reference_uid=frame_of_reference_uid,
			timepoint_uid=timepoint_uid, **kwargs)

	def findings(self, series_uid=None, measurement_type=None, timepoint_uid=None, **kwargs):
		'''	Qualitative findings of the study: the current document of every SR series, keyed by
			imaging-series UID and measurement type. After `bulkpopulate_related(child_instances=True)` on the study
			collection, the first access costs one `file` GET per SR series and later accesses none: the
			parsed reports are cached on the SR instances. Without the child instances, the instance
			collection of each SR series is fetched first; `all_revisions=True` also fetches the
			superseded revisions.

			@input series_uid (str, default=None): imaging series to narrow to
			@input measurement_type (str, default=None): measurement type to narrow to (`series-tag`, `arrow`)
			@input timepoint_uid (str, default=None): timepoint to narrow to: the findings of the SR series that
				belong to it (`timepoints`), or with `TIMEPOINT_DEFAULT` of those without a timepoint. The SR series
				outside it are not parsed. None looks no membership up and makes no request for it.
			@input kwargs: passed to `DcmSRInstanceCollection.findings` (`all_revisions`, `diagnostics`,
				`strict`)
			@returns
			  - dict keyed to imaging-series UID: `{series_uid: {measurement_type: FindingCollection}}`
			  - dict keyed to measurement type for a `series_uid`: `{measurement_type: FindingCollection}`
			  - dict keyed to imaging-series UID for a `measurement_type`: `{series_uid: FindingCollection}`
			  - FindingCollection for both
		'''
		return self.sr_collection.findings(series_uid=series_uid, measurement_type=measurement_type,
			timepoint_uid=timepoint_uid, **kwargs)

	def measurements(self, series_uid=None, measurement_type=None, timepoint_uid=None, **kwargs):
		'''	Quantitative measurements of the study: the current document of every SR series, keyed by
			imaging-series UID and measurement type. Arguments as `findings`; a patient-domain measurement
			is keyed by the series of its document. After `bulkpopulate_related(child_instances=True)` on
			the study collection, the first access costs one `file` GET per SR series, shared with
			`findings`, and later accesses none. Cache invalidation is `invalidate_findings`.

			@input timepoint_uid (str, default=None): timepoint to narrow to, as `findings`
			@input kwargs: passed to `DcmSRSeriesCollection.measurements`: `frame_of_reference_uid` keeps only
				the measurements in that Frame of Reference, resolved from what is cached with no request

			@returns
			  - dict keyed to imaging-series UID: `{series_uid: {measurement_type: MeasurementCollection}}`
			  - dict keyed to measurement type for a `series_uid`: `{measurement_type: MeasurementCollection}`
			  - dict keyed to imaging-series UID for a `measurement_type`: `{series_uid: MeasurementCollection}`
			  - MeasurementCollection for both (empty when nothing matches)
		'''
		return self.sr_collection.measurements(series_uid=series_uid, measurement_type=measurement_type,
			timepoint_uid=timepoint_uid, **kwargs)

	@property
	def series_by_uid(self):
		'''	Series of the study keyed by Series Instance UID, from the series collection

			@returns OrderedDict of str to ImagingSeries
		'''
		return OrderedDict((sx.series_uid, sx) for sx in self.series_collection)

	def fetch_seg(self, **kwargs):
		'''	Fetch the DICOM-SEG instances that are associated with the study
		'''
		return self.pacs.query_seg({ DCMHEADER_STUDY_INSTANCE_UID: self.study_uid },
			rapid_lookup=getattr(self, 'resource_cache_lookup', None), pacs=self.pacs, study=self, **kwargs)

	def seg_from_json(self, jdata, **kwargs):
		'''	Initialize segmentation collection from JSON structure
		'''
		from .seg import DcmSegmentationSeriesCollection
		return self.server._init_dataclass_from_json(
			DcmSegmentationSeriesCollection, jdata, pacs=self.pacs, study=self, **kwargs)

	@property
	def seg_collection(self):
		'''	DICOM-SEG instances associated with the study
		'''
		if getattr(self, '_seg', None) is None:
			setattr(self, '_seg', self.fetch_seg())

		return self._seg

	@seg_collection.setter
	def seg_collection(self, seg_collection):
		'''	Set segmentation instances which belong to the study
		'''
		from .seg import DcmSegmentationSeriesCollection
		if not isinstance(seg_collection, DcmSegmentationSeriesCollection):
			raise ValueError('Input must be an instance of a DcmSegmentationSeriesCollection')

		setattr(self, '_seg', seg_collection)

	def fetch_m3d(self, **kwargs):
		'''	Fetch the M3D instances associated with the study	
		'''
		return self.pacs.query_m3d({ DCMHEADER_STUDY_INSTANCE_UID: self.study_uid },
			rapid_lookup=getattr(self, 'resource_cache_lookup', None), pacs=self.pacs, study=self, **kwargs)

	def m3d_from_json(self, jdata, **kwargs):
		'''	Initialize M3D collection from JSON structure
		'''
		from .m3d import DcmM3DSeriesCollection
		return self.server._init_dataclass_from_json(
			DcmM3DSeriesCollection, jdata, pacs=self.pacs, study=self, **kwargs)

	@property
	def m3d_collection(self):
		'''	M3D series associated with the study	
		'''
		if getattr(self, '_m3d', None) is None:
			setattr(self, '_m3d', self.fetch_m3d())

		return self._m3d

	@m3d_collection.setter
	def m3d_collection(self, m3d_collection):
		'''	Set M3D series which belong to the study
		'''
		from .m3d import DcmM3DSeriesCollection
		if not isinstance(m3d_collection, DcmM3DSeriesCollection):
			raise ValueError('Input must be an instance of a DcmM3DSeriesCollection')

		setattr(self, '_m3d', m3d_collection)

	def fetch_doc(self, **kwargs):
		return self.pacs.query_doc({ DCMHEADER_STUDY_INSTANCE_UID: self.study_uid },
			rapid_lookup=getattr(self, 'resource_cache_lookup', None), pacs=self.pacs, study=self, **kwargs)

	def doc_from_json(self, jdata, **kwargs):
		'''	Initialize DOC collection from JSON structure
		'''
		from .media import DcmEncapsulatedDocumentSeriesCollection
		return self.server._init_dataclass_from_json(
			DcmEncapsulatedDocumentSeriesCollection, jdata, pacs=self.pacs, study=self, **kwargs)

	@property
	def doc_collection(self):
		'''	Encapsulated document series associated with the study
		'''
		if getattr(self, '_doc', None) is None:
			setattr(self, '_doc', self.fetch_doc())

		return self._doc

	@doc_collection.setter
	def doc_collection(self, doc_collection):
		'''	Set DOC series which belong to the study
		'''
		from .media import DcmEncapsulatedDocumentSeriesCollection
		if not isinstance(doc_collection, DcmEncapsulatedDocumentSeriesCollection):
			raise ValueError('Input must be an instance of DcmEncapsulatedDocumentSeriesCollection')

		setattr(self, '_doc', doc_collection)

	@property
	def reviewer_worklist_item_class(self):
		'''	Model collection class for worklist items
		'''
		from .worklists import ReviewerStudyWorklistItemCollection
		return ReviewerStudyWorklistItemCollection

	def fetch_reviewer_worklist(self, **kwargs):
		'''	Retrieve worklist items for the study

			@returns collection of worklist items
		'''
		return self.reviewer_worklist_item_class.fetch(parent=self, **kwargs)

	def reviewer_worklist_from_json(self, jdata, **kwargs):
		'''	Initialize reviewer worklist from JSON
		'''
		self.server._init_dataclass_from_json(
			self.reviewer_worklist_item_class, jdata, pacs=self.pacs, parent=self, study=self, **kwargs)

	@property
	def reviewer_worklist_collection(self):
		'''	Reviewer work list items associated with the study
		'''
		if getattr(self, '_reviewer_worklist', None) is None:
			setattr(self, '_reviewer_worklist', self.fetch_reviewer_worklist())

		return self._reviewer_worklist

	@reviewer_worklist_collection.setter
	def reviewer_worklist_collection(self, worklist_items_collection):
		'''	Set reviewer worklist for the study
		'''
		if not isinstance(worklist_items_collection, self.reviewer_worklist_item_class):
			raise ValueError('Input must be an instance of a reviewer worklist collection')

		setattr(self, '_reviewer_worklist', worklist_items_collection)

	def create_reviewer_worklist_item(self, group: SonadorGroup, user: SonadorUser, state, complete=None, meta=None, 
			worklist=None, **kwargs):
		'''	Create a reviewer worklist item for the provided group and user
		'''
		worklist = worklist or {}

		if not isinstance(group, SonadorGroup):
			raise ValueError('Input must be a Sonador group instance')
		if not isinstance(user, SonadorUser):
			raise ValueError('Input must be a Sonador user instance')
		if not isinstance(worklist, dict):
			raise ValueError('Invalid worklist item data')

		# Worklist request structure		
		worklist.update({
			'Group': group.pk, 'User': user.pk, 'State': state,
		})
		if meta:
			worklist['Meta'] =  meta

		if complete:
			worklist['Complete'] = datetime.datetime.now().isoformat()

		return self.reviewer_worklist_item_class.create(self, worklist, **kwargs)

	def get_reviewer_worklist_item(self, cid, *args, **kwargs):
		'''	Retrieve a worklist item by UID

			@input cid (str): Worklist resource ID (worklist.pk) of the worklist item to be retrieved.

			@returns worklist item instance
		'''
		return self.reviewer_worklist_item_class.fetch_modelinstance(self, cid, *args, **kwargs)
	
	@property
	def comments_url(self):
		'''	URL for comments associated with the imaging study
		'''
		return posixpath.join(self.resource_url, 'comments')

	@property
	def dicomweb_comments_url(self):
		'''	DICOMweb comments URL for the study
		'''
		return posixpath.join(self.dicomweb_resource_url, 'comments')
	
	@property
	def comments_modelcollection_class(self):
		'''	Model collection class that should be used to initialize comments
		'''
		from .ext import ResourceCommentCollection
		return ResourceCommentCollection

	def fetch_comments(self, **kwargs):
		'''	Retrieve comments associated with the study

			@returns collection of comments
		'''
		return self.comments_modelcollection_class.fetch(parent=self, **kwargs)

	def comments_from_json(self, jdata, **kwargs):
		'''	Initialize comments from JSON

			@returns collection of comments
		'''
		return self.server._init_dataclass_from_json(
			self.comments_modelcollection_class, jdata, pacs=self.pacs, parent=self, study=self, **kwargs)

	@property
	def comments_collection(self):
		'''	Comments associated with the study
		'''		
		if getattr(self, '_comments', None) is None:
			setattr(self, '_comments', self.fetch_comments())

		return self._comments

	@comments_collection.setter
	def comments_collection(self, comments_collection):
		'''	Set comments collection property for the study
		'''
		if not isinstance(comments_collection, self.comments_modelcollection_class):
			raise ValueError('Input must be an instance of a comments collection')

		setattr(self, '_comments', comments_collection)

	def create_comment(self, text, data=None, **kwargs):
		'''	Create a comment for the study

			@input text (str): Text for the comment
		'''
		data = data or {}
		data.update({ 'Text': text })

		return self.comments_modelcollection_class.create(self, data, **kwargs)

	def get_comment(self, cid, *args, **kwargs):
		'''	Retrieve a comment instance

			@input cid (str): Orthanc resource ID (resource.pk) of the comment to be retrieved.

			@returns comment instance
		'''
		return self.comments_modelcollection_class.fetch_modelinstance(self, cid, *args, **kwargs)

	def _populate_subcollections(self, 
			populate_sr=True, populate_seg=True, populate_m3d=True, populate_doc=True, populate_dcm_instances=False,
			parse_sr=False):
		'''	Populate study SR and SEG collections from the series collection

			@input parse_sr (bool, default=False): parse the current document of each SR series in the same pass (requires
				`populate_dcm_instances`; one `file` request per SR series)
		'''
		def _populate_dcm_instances(sx_):
			'''	Populate the DICOM instance data of the provided specialized model series model from the general
				series model of the study.

				@input sx_ (series subclass): specialized model instance for which the DICOM instances
					should be populated.
			'''
			_sx = self.series_collection.get_modelinstance(sx_.pk)
			if _sx:
				sx_.instances_collection = sx_.dcminstances_from_json(
					[_sx.instances_collection.get_modelinstance(dcm.pk)._objectdata for dcm in _sx.instances_collection])

		if populate_sr:
			self.sr_collection = self.sr_from_json(
				[sx._objectdata for sx in self.series_collection if sx.modality == DCM_MODALITY_SR])

			if populate_dcm_instances:
				for sx_sr in self.sr_collection:
					_populate_dcm_instances(sx_sr)
				if parse_sr:
					self.sr_collection.parse()

		if populate_seg:
			self.seg_collection = self.seg_from_json(
				[sx._objectdata for sx in self.series_collection if sx.modality == DCM_MODALITY_SEG])

			if populate_dcm_instances:
				for sx_seg in self.seg_collection:
					_populate_dcm_instances(sx_seg)

		if populate_m3d:
			self.m3d_collection = self.m3d_from_json(
				[sx._objectdata for sx in self.series_collection if sx.modality == DCMEDIA_M3D_MODALITY])

			if populate_dcm_instances:
				for sx_m3d in self.m3d_collection:
					_populate_dcm_instances(sx_m3d)

		if populate_doc:
			self.doc_collection = self.doc_from_json(
				[sx._objectdata for sx in self.series_collection if sx.modality == DCM_MODALITY_DOC])

			if populate_dcm_instances:
				for sx_doc in self.doc_collection:
					_populate_dcm_instances(sx_doc)
	
	def merge_resources(self, resources: list, asynchronous=False, keep_source=False, permissive=False, 
			priority=0, merge=None, verify=None, headers=None):
		'''	Merge the specified resources into a the current study. This is done by updating 
			the following DICOM tags of the provided resources: StudyInstanceUID (0x0020, 0x000d), 
			SeriesInstanceUID (0x0020, 0x000e), and SOPInstanceUID (0x0008, 0x0018). 
			Additionally, all the DICOM tags that are part of the “Patient Module Attributes” and 
			the “General Study Module Attributes” (as specified by the DICOM 2011 standard in 
			Tables C.7-1 and C.7-3), are modified to match the target study. 
			(Refer to https://book.orthanc-server.com/users/anonymization.html#split-merge-of-dicom-studies)

			 @input resources (list): The UIDS of DICOM resources (studies, series, and/or instances) 
				to be merged into the study of interest.
			 @input asynchronous (boolean, default=False): If true, run the job in asynchronous mode.
				When run asynchronously, the REST API call will immediately return, reporting the identifier 
				of a job. The job instance can be used to retrieve the status of the job.
			 @input keep_source (bool, default=False): If set to true, instructs Orthanc to keep 
				a copy of the original series in the source study. By default, the original 
				resources are deleted from Orthanc.
			 @input permissive (permissive, default=False): If true, ignore errors during the individual 
				steps of the job.
			 @input priority (int, default=0): The priority of the job. The lower the number, 
				the higher the priority.
			 @input merge (iterable, default=None): iterable ot tags to be removed outside of those
				specified in the standard.

			 @returns requests.Response
		'''
		merge = merge or {}

		# Create request structure
		merge.update({ 
			'Asynchronous': asynchronous, 
			'Permissive': permissive,
			'KeepSource': keep_source,
			'Priority': priority,
			'Resources': resources,
			'Synchronous': False
		})

		return self._merge_split_request(merge, 'merge', asynchronous, headers, verify)
	
	def split_study(self, resources: list, asynchronous: bool=False, keep_source: bool=False, permissive: bool=True, priority: int=0, 
			remove: list=None, replace: dict=None, split: dict=None, verify=None, headers=None, **kwargs):
		'''	Remove the DICOM series specified in resources from the current study and placing them in a new study.
			The new study is created by setting the StudyInstanceUID of the specified series to a new value.
			(Refer to https://book.orthanc-server.com/users/anonymization.html#split-merge-of-dicom-studies.)

			 @input resources (list): the list of series UIDs to be split from the current study. (Must
				be part of the current study.)
			 @input asynchronous (boolean, default=False): If true, run the job in asynchronous mode. When asynchronously,
				REST API call will immediately return, reporting the identifier of a job. The job instance can be used
				to retrieve the status of the job.
			 @input keep_source (bool, default=False): If set to true, instructs Orthanc to keep a copy of 
				the original resources in their source study. By default, the original resources are deleted from Orthanc.
			 @input permissive (permissive, default=False): If true, ignore errors during the individual steps of the job.
			 @input priority (iterable, default=None): In asynchronous mode, the priority of the job. 
				The lower the value, the higher the priority.
			 @input remove (list, default=None): List of tags that must be removed in the new study 
				(from the same modules as in the Replace option).
			 @input replace (dict, default=None): Associative array to change the value of some 
				DICOM tags in the new study. The tags must be part of the "Patient Module Attributes" 
				or the "General Study Module Attributes",  as specified by the DICOM 2011 standard in Tables 
				C.7-1 and C.7-3.

			 @returns requests.Response
		'''
		
		# Check resources are available
		for series in resources:
			if series not in self.series:
				raise ValueError('Invalid series UID. %s not in study.' % (series))

		# Request options
		split = split or {}

		# Create request structure adding the series retrieved from the search
		split.update({ 
			'Asynchronous': asynchronous, 
			'Permissive': permissive,
			'KeepSource': keep_source,
			'Priority': priority,
			'Series': resources,
		})

		# DICOM tags to be replaced
		if replace:
			split.update({'Replace': replace})

		# DICOM tags to be removed 
		if remove:
			split.update({'Remove': remove})

		return self._merge_split_request(split, 'split', asynchronous, headers, verify)
		
	def _merge_split_request(self, data_send: dict, endpoint: str, asynchronous=False, headers=None, verify=None, **kwargs):
		'''	Function that is responsible for communication with the server and executing the request
		'''
		# Execute operation
		logger.debug('Structure of merge/split request:\n%s' % json.dumps(data_send))
		r = self.pacs._request_post(
			self.pacs.orthanc_apiurl(posixpath.join(self.resource_url, endpoint)),
			lambda r: request_client_error(
				'Unable to merge DICOM resource tags for %s on server %s. Status code: %s.'
					% (self.resource_url, self.pacs.server_label, r.status_code),
				r),
			json=data_send, headers=self.pacs.orthanc_request_headers(headers=headers), verify=verify)

		logger.debug('Response from PACS imaging server:\n%s' % r.content)

		# Retrieve job instance 
		if asynchronous:
			response_json = server_controloperation_json_response(r)
			from .jobs import OrthancJob
			return self.pacs.get_imaging_resource(response_json['ID'], OrthancJob, headers=headers, **kwargs)
		
		# Retrieve new imaging study
		else:
			response_json = server_controloperation_json_response(r)
			return self.pacs.get_imaging_resource(response_json['TargetStudy'], ImagingStudy, headers=headers, **kwargs)


class ImagingStudyCollection(ImagingResourceBaseCollection):
	'''	Collection of imaging studies
	'''
	model = ImagingStudy

	def __init__(self, *args, **kwargs):
		self.parent = kwargs.pop('patient', None)
		super().__init__(*args, **kwargs)

	def _init_empty_collection(self, *args, **kwargs):
		'''	Initialize empty collection: propagates patient to new collection instance.
		'''
		if kwargs.get('patient') is None and self.parent:
			kwargs['patient'] = self.parent

		return super()._init_empty_collection(*args, **kwargs)

	def _init_collection_models(self, **kwargs):
		if self.parent:
			kwargs['patient'] = self.parent

		return super()._init_collection_models(**kwargs)

	def bulkpopulate_related(self, *args, parent_patient=True, child_series=True, child_instances=False, parse_sr=False, **kwargs):
		'''	Populate models related to collection instances in the most efficient manner possible.

			@input parent_patient (bool, default=True): bulk populate "parent" attribute of collection instances.
			@input child_series (bool, default=True): bulk populate the "series_collection" attribute
				of model instances.
			@input child_instances (bool, default=False): bulk populate the DICOM instances of the series.
			@input parse_sr (bool, default=False): with `child_instances`, parse the current document of each SR series of
				the studies in the same pass (one `file` request per SR series).
		'''
		# Retrieve patient and sibling series data. Both types of resources can be retrieved in a single request.
		if parent_patient or child_series:

			# Aggregate resouce UIDs
			patient_uids = []
			child_uids = []

			for s in self:
				if parent_patient: patient_uids.append(s.patient)
				if child_series: child_uids.extend(s.series)

			# Retrieve bulk resources and unpack
			bdata = self.pacs.fetch_bulk_content(patient_uids+child_uids, *args, include_instances=child_instances, **kwargs)
			bdata_patient = bdata.get(IMAGING_SERVER_RESOURCE_PATIENT)
			bdata_series = bdata.get(IMAGING_SERVER_RESOURCE_SERIES)
			bdata_instances = bdata.get(IMAGING_SERVER_RESOURCE_IMAGE)

			# Unpack data
			for s in self:

				# Patient
				if bdata_patient and bdata_patient.get_modelinstance(s.patient):
					s.parent = s.parent_from_json(
						bdata_patient.get_modelinstance(s.patient)._objectdata)

				# Sibling series
				if bdata_series:
					s.series_collection = s.series_from_json(
						[bdata_series.get_modelinstance(sid)._objectdata for sid in s.series if bdata_series.get_modelinstance(sid)])

					# Populate DICOM children of siblings
					if bdata_instances:
						for sx in s.series_collection:

							sx.instances_collection = sx.dcminstances_from_json(
								[bdata_instances.get_modelinstance(dcm_id)._objectdata for dcm_id in sx.instances if bdata_instances.get_modelinstance(dcm_id)])

					# Populate study subcollections: DICOM-SR, DICOM-SEG, ...
					s._populate_subcollections(populate_dcm_instances=child_instances and bdata_instances,
						parse_sr=parse_sr and child_instances and bool(bdata_instances))


IMAGING_SERIES_OUTPUT_COLUMNS = OrderedDict((
		('study', 'Parent Study'),
		('pk', 'Series ID'),
		('modality', 'Modality'),
		('sequence_name', 'Name'),
		('series_number', 'Number'),
		('series_datestr', 'Date'),
		('series_timestr', 'Time'),
		('series_uid', 'UID'),
		('body_part', 'Body Part Examined'),
		('description', 'Description'),
	))


FileDataResponse = namedtuple('FileDataRequest', ('buffer', 'response'))


class ImagingSeriesCoreResource(ImagingResourceMixin, ImagingResourceParentMixin, ImagingServerChildBaseObject):
	'''	Imaging series: set of grouped images
	'''
	pk_attr = 'ID'
	tabulate_output_columns = IMAGING_SERIES_OUTPUT_COLUMNS
	fetch_endpoint = 'series'
	cache_queryurl = '/cache/series'

	def __init__(self, *args, **kwargs):
		self._parent = kwargs.pop('study', None) or kwargs.pop('patient', None)
		super().__init__(*args, **kwargs)

		# Series timestamp (parsed from SeriesDate and SeriesTime)
		self._sts = DicomDatetimePair(self.series_datestr, self.series_timestr, meta=DCMTS_SERIES)

	def as_series(self, series_class, **kwargs):
		'''	The series as a model of another series class, built from the record this model holds: the SR
			series model (`DcmSRSeries`) of a series that a query returned as a plain imaging series, for
			example. The new model is on the same imaging server and belongs to the same study; it shares the
			record and none of the collections or tags cached on this model. Makes no request.

			@input series_class (class): series model class, e.g. `sonador.imaging.orthanc.sr.DcmSRSeries`
			@input kwargs: passed to the constructor of the class

			@returns instance of `series_class`, or this model when it already is one
		'''
		if isinstance(self, series_class):
			return self
		return self.server._init_dataclass_from_json(series_class, self._objectdata, pacs=self.pacs, study=self.parent, **kwargs)

	@property
	@functools.lru_cache()
	def hmeta_key(self):
		'''	Series metadata key: resource, UID header, and DICOM UID

			@returns DicomMeta
		'''
		return DicomMetaKey(IMAGING_SERVER_RESOURCE_SERIES, DCMHEADER_SERIES_INSTANCE_UID, self.series_uid)

	@property
	@functools.lru_cache()
	def hmeta(self):
		'''	Series metadata: description, modality
		'''
		return DicomMeta(self.description, self.modality, meta=self.hmeta_key)

	@property
	def resource_url(self):
		return posixpath.join(self.fetch_endpoint, self.pk)

	@property
	def dicomweb_resource_url(self):
		'''	DICOMweb resource URL for the series
		'''
		return posixpath.join(self.pacs.dicomweb_root, self.fetch_endpoint, self.series_uid)

	@property
	def filearchive_url(self):
		return posixpath.join(self.fetch_endpoint, self.pk, 'archive')

	@property
	def dicomdir_url(self):
		return posixpath.join(self.fetch_endpoint, self.pk, 'media')

	@property
	def cache_indexurl(self):
		return posixpath.join(self.cache_queryurl, self.pk, 'index')

	@property
	def comments_url(self):
		'''	URL for comments associated with the imaging series
		'''
		return posixpath.join(self.resource_url, 'comments')

	@property
	def dicomweb_comments_url(self):
		'''	DICOMweb comments URL for the series
		'''
		return posixpath.join(self.dicomweb_resource_url, 'comments')
	
	@property
	def study(self):
		return self._objectdata.get(IMAGING_SERVER_PARENT_STUDY)

	@property
	def parent(self):
		'''	Retrieve parent study for the series
		'''
		if getattr(self, '_parent', None) is None:
			self._parent = self.pacs.get_study(self.study)

			# Propagate cache lookup settings of current instance
			if getattr(self, 'resource_cache_lookup', None) is not None:
				setattr(self._parent, 'resource_cache_lookup', self.resource_cache_lookup)

		return self._parent

	@parent.setter
	def parent(self, study_model):
		'''	Sets the parent study for the series
		'''
		if not isinstance(study_model, ImagingStudy):
			raise ValueError('Input must be an instance of a study')

		setattr(self, '_parent', study_model)

	def parent_from_json(self, jdata, **kwargs):
		'''	Initialize study model from the provided JSON data.
		'''
		return self.server._init_dataclass_from_json(ImagingStudy, jdata, pacs=self.pacs, **kwargs)

	@property
	def model_study(self):
		return self.parent

	@property
	def model_patient(self):
		return self.model_study.parent

	@property
	def sequence_name(self):
		return self.dicomdata.get('SequenceName')

	@property
	def modality(self):
		return self.dicomdata.get(DCMHEADER_MODALITY)

	@property
	def description(self):
		return self.dicomdata.get(DCMHEADER_SERIES_DESCRIPTION)

	@property
	def series_number(self):
		return self.dicomdata.get(DCMHEADER_SERIES_NUMBER)

	@property
	def number(self):
		return int(self.series_number) if self.series_number else None

	@property
	def series_datestr(self):
		'''	DICOM string representation of when the series was acquired. (Created from the SeriesDate header.)
		'''
		return self.dicomdata.get(DCMHEADER_SERIES_DATE)

	@property
	def series_date(self):
		'''	Date that the series was acquired. (Parsed from series_datestr.)
		'''
		return self._sts.date_value

	@property
	def series_timestr(self):
		'''	DICOM string representation of when the series was acquired. (Created from the SeriesTime header.)
		'''
		return self.dicomdata.get(DCMHEADER_SERIES_TIME)

	@property
	def series_time(self):
		'''	Time that the series was acquired. (Parsed from series_timestr.)

			@returns datetime.time
		'''
		return self._sts.time_value

	@property
	def ts(self):
		'''	Date/time that the series was acquired. (Created from series_date and series_time properties.)
			Returns None is there is no series date value. Series time is used if available, with midnight
			being used if it is not.
		'''
		try: 
			if getattr(self, '_ts', None) is None and self.series_date:
				self._ts = self._sts.ts

		except Exception as err:
			logger.error('Invalid series timestamp. Error: "%s"' % err)
			self._ts = None

		return getattr(self, '_ts', None)

	@property
	def series_uid(self):
		return self.dicomdata.get(DCMHEADER_SERIES_INSTANCE_UID)

	@property
	def body_part(self):
		return self.dicomdata.get(DCMHEADER_BODY_PART_EXAMINED)

	@property
	def operator_name(self):
		'''	Name of 
		'''
		return self.dicomdata.get(DCMHEADER_OPERATORS_NAME)

	@property
	def operator_name_vr(self):
		if self.operator_name:
			return str2name(self.operator_name)

	@property
	@abstractmethod
	def dcminstance_modelcollection_class(self):
		'''	Model collection class that should be used to initialize instances associated with the series
		'''

	def fetch_dcminstances(self, **kwargs):
		'''	Retrieve details for slices in the series

			@returns collection of DICOM instances
		'''
		return self.dcminstance_modelcollection_class.fetch(
			self.pacs, data_collection_endpoint=posixpath.join(self.resource_url, 'instances'), 
			series=self, **kwargs)

	def dcminstances_from_json(self, jdata, **kwargs):
		'''	Initialize DCM instances from JSON

			@returns collection of DICOM instances
		'''
		return self.server._init_dataclass_from_json(
			self.dcminstance_modelcollection_class, jdata, pacs=self.pacs, series=self, **kwargs)

	def _cached_instances(self):
		'''	Cached instances of the series (`_slices` of an imaging series, `_instances` of a
			specialized series), without a request

			@returns list of DcmInstance or None: None when the instances have not been fetched
		'''
		cached = self.__dict__.get('_slices')
		if cached is None:
			cached = self.__dict__.get('_instances')
		return list(cached) if cached is not None else None

	@property
	def comments_modelcollection_class(self):
		'''	Model collection class that should be used to initialize comments
		'''
		from .ext import ResourceCommentCollection
		return ResourceCommentCollection

	def fetch_comments(self, **kwargs):
		'''	Retrieve comments associated with the series

			@returns collection of comments
		'''
		return self.comments_modelcollection_class.fetch(parent=self, **kwargs)

	def comments_from_json(self, jdata, **kwargs):
		'''	Initialize comments from JSON

			@returns collection of comments
		'''
		return self.server._init_dataclass_from_json(
			self.comments_modelcollection_class, jdata, pacs=self.pacs, parent=self, series=self, **kwargs)

	@property
	def comments_collection(self):
		'''	Comments associated with the series
		'''		
		if getattr(self, '_comments', None) is None:
			setattr(self, '_comments', self.fetch_comments())

		return self._comments

	@comments_collection.setter
	def comments_collection(self, comments_collection):
		'''	Set comments collection property for the series
		'''
		if not isinstance(comments_collection, self.comments_modelcollection_class):
			raise ValueError('Input must be an instance of a comments collection')

		setattr(self, '_comments', comments_collection)

	def create_comment(self, text, data=None, **kwargs):
		'''	Create a comment for the series

			@input text (str): Text for the comment
		'''
		data = data or {}
		data.update({ 'Text': text })

		return self.comments_modelcollection_class.create(self, data, **kwargs)

	def get_comment(self, cid, *args, **kwargs):
		'''	Retrieve a comment instance

			@input cid (str): Orthanc resource ID (resource.pk) of the comment to be retrieved.

			@returns comment instance
		'''
		return self.comments_modelcollection_class.fetch_modelinstance(self, cid, *args, **kwargs)


class ImagingSeriesDcm0Mixin:
	'''	Mixin which provides methods and helpers for working with imaging series
		data associated with the first instance (DCM0).
	'''
	@property
	def dcm0(self):
		'''	Retrieve the first DCM instance associated with the series
		'''
		if getattr(self, '_dcm0', None) is None:
			self._dcm0 = self.instances_collection[0]

		return self._dcm0
		

def imaging_series_collection(series_list, collection_class, pacs=None, **kwargs):
	'''	A collection of another series class built from the records of series models: the SR series
		collection (`DcmSRSeriesCollection`) of the SR series among the results of a query, for example. The
		models of the collection share the records and none of the collections or tags cached on the series
		given. Makes no request.

		@input series_list (iterable of ImagingSeries): the series
		@input collection_class (class): series collection class, e.g. `sonador.imaging.orthanc.sr.DcmSRSeriesCollection`
		@input pacs (imaging server, default=the imaging server of the first series): server of the collection
		@input kwargs: passed to the constructor of the class (`study`, ...)

		@returns instance of `collection_class`
		@raises ValueError for an empty list when no imaging server is given
	'''
	series_list = list(series_list)
	if pacs is None:
		if not series_list:
			raise ValueError('An imaging server is required to build an empty series collection.')
		pacs = series_list[0].pacs

	return pacs.server._init_dataclass_from_json(collection_class, [sx._objectdata for sx in series_list], pacs=pacs, **kwargs)


class ImagingSeries(ImagingSeriesDcm0Mixin, ImagingSeriesCoreResource):
	'''	Imaging series: set of grouped images
	'''
	parent_class = ImagingStudy
	resource_level = IMAGING_SERVER_RESOURCE_SERIES

	@property
	def dcminstance_modelcollection_class(self): return DcmInstanceCollection

	@property
	def kafka_url(self):
		return posixpath.join(self.resource_url, 'kafka')

	@property
	def image_type(self):
		'''	Values of the Image Type (0008,0008) of the series, upper case and in position: from the series
			tags when the server indexes the attribute at the series level, else from the tags of the first
			instance (a cold series fetches its instance collection and then the instance tags from the
			server; both are cached on the resource). An empty list when the attribute is absent. Errors
			reading the instance tags propagate; `imaging.helpers.imagetype.dcm_series_is_derived` offers a
			three-valued form with retries.

			@returns list of str
		'''
		return dcm_image_type(dcm_series_imagetype_tags(self))

	@property
	def derived(self):
		'''	Whether the series is derived from other images rather than acquired: Image Type value 1 DERIVED
			or MIXED, or value 2 SECONDARY (a resampled or reformatted copy, a secondary capture, a computed
			image); without an Image Type, a Derivation Description or Source Image Sequence
			(`dcm_tags_are_derived`). The tags are read as for `image_type`; errors propagate.
			`imaging.helpers.imagetype.dcm_series_is_derived` classifies a series by another rule.

			@returns bool
		'''
		return dcm_tags_are_derived(dcm_series_imagetype_tags(self))

	def get_timepoint(self, diagnostics=None, strict=False):
		'''	Timepoint the series belongs to, read from its timepoint item on each call and never cached: from the
			series tags when the server indexes Referenced Performed Procedure Step Sequence at the series level,
			else from the tags of the first instance (`dcm_series_tags`). Costs no request when the series tags
			carry the sequence or the tags of the first instance are cached; else a cold series fetches its
			instance collection, and the first instance costs one `simplified-tags` request. Both are cached on
			the resource. Errors reading the instance tags propagate.

			The conditions are those of `dcm_timepoint`, each a `warning`: several timepoint items
			(`timepoint-multiple-items`), a first item without a UID (`timepoint-missing-uid`), a date or time
			that is not valid (`timepoint-invalid-date`). The other instances of the series are not read.

			@input diagnostics (list, default=None): list the conditions are appended to; a condition already in
				it with the same path and value is not recorded again
			@input strict (bool, default=False): raise SRDiagnosticError on a `warning`

			@returns Timepoint, or None for a series without a timepoint (the default timepoint of its study)
		'''
		return dcm_timepoint(dcm_series_tags(self, DCMHEADER_REFERENCED_PERFORMED_PROCEDURE_STEP_SEQUENCE),
			diagnostics=diagnostics, strict=strict)

	@property
	def timepoint(self):
		'''	Timepoint the series belongs to (`get_timepoint`, lenient and without a diagnostics list)

			@returns Timepoint or None
		'''
		return self.get_timepoint()

	@property
	def description_codes(self):
		'''	Coded concepts of the Series Description Code Sequence (0008,103F) of the series, in the order
			of the items: from the series tags when the server indexes the attribute at the series level,
			else from the tags of the first instance (a cold series fetches its instance collection and
			then the instance tags from the server; both are cached on the resource). An empty list when
			the attribute is absent. The sequence may hold several items, see `imaging.helpers.codes`.
			Errors reading the instance tags propagate.

			@returns list of highdicom.sr.CodedConcept
		'''
		return dcm_series_description_codes(self)

	@property
	@functools.lru_cache()
	def image_orientation_patient(self):
		'''	Retrieve the image orientation, which specifies the direction cosines of the first row
			and the first column with respect to the patient. Corresponds to the ImageOrientationPatient
			DCM header. If the header is not present, the returned value will be None.

			@returns  pair of tuples: row value for the x, y, z axis followed by column value for the x, y, z
				or None if the ImageOrientationPatient header is not present.
		'''
		return parse_image_orientation(self.dicomdata.get(DCMHEADER_IMAGE_ORIENTATION_PATIENT))

	@property
	def slices(self):
		'''	Retrieve instance UIDs for the series
		'''
		return self._objectdata.get('Instances')

	@property
	def instances(self):
		'''	Retrieve instance UIDs for the series. Added to provide API compatibility
			with SR and M3D series classes. Defers to ImagingSeries.slices
		'''
		return self.slices

	@property
	def instances_collection(self):
		return self.slices_collection

	@instances_collection.setter
	def instances_collection(self, val):
		self.slices_collection = val

	@property
	def slices_collection(self):
		'''	Cached property for retrieving the slice/image instances which belong to the series
		'''
		if getattr(self, '_slices', None) is None:
			setattr(self, '_slices', self.fetch_dcminstances())

		return self._slices

	@slices_collection.setter
	def slices_collection(self, instances_collection):
		'''	Set slice/image instances which belong to the series
		'''
		if not isinstance(instances_collection, self.dcminstance_modelcollection_class):
			raise ValueError("Input must be a instance of a DICOM instances collection")

		setattr(self, '_slices', instances_collection)

	@property
	@functools.lru_cache()
	def shape(self):
		'''	Cached property that retrieves the dimensions of the image volume
		'''
		dcm0 = self.slices_collection[0]
		return ImageStackShape(
			len(self.slices), dcm0.dcmfile(cache=True).Rows, dcm0.dcmfile(cache=True).Columns)

	@property
	@functools.lru_cache()
	def segmentations(self):
		'''	DICOM-SEG segmentations associated with the imaging series. Sorted with the most recent segmentations first.
		'''
		return sorted(
			[dcmseg for dcmseg in self.parent.seg_collection if self.series_uid in dcmseg.series_reference_uids],
			key=lambda dcmseg: dcmseg.ts if dcmseg.ts else datetime.datetime(year=1900, month=1, day=1),
			reverse=True)

	@property
	def annotations(self):
		'''	DICOM-SR series of the parent study whose documents refer to this series, most recent (by
			`ts`) first. Not cached: a repopulated study or a parsed document is seen on the next access.
			The evidence is read from the cached files or parsed reports when present, else from the
			instance tags.

			@returns list of DcmSRSeries
		'''
		return sorted(
			[dcmsr for dcmsr in self.parent.sr_collection if self.series_uid in dcmsr.series_reference_uids],
			key=lambda dcm: dcm.ts if dcm.ts else datetime.datetime(year=1900, month=1, day=1),
			reverse=True)

	def landmarks(self, frame_of_reference_uid=None, timepoint_uid=None, **kwargs):
		'''	Landmark sets listed under this series, from the current document of every SR series of the parent study
			(`ImagingStudy.landmarks` narrowed to this series).

			@input timepoint_uid (str, default=None): timepoint to narrow to, as `ImagingStudy.findings`
			@returns dict: `{series_uid: [LandmarkSet, ...]}`
		'''
		return self.parent.landmarks(series_uid=self.series_uid, frame_of_reference_uid=frame_of_reference_uid,
			timepoint_uid=timepoint_uid, **kwargs)

	def findings(self, measurement_type=None, timepoint_uid=None, **kwargs):
		'''	Qualitative findings that apply to this series, from the current document of every SR series
			of the parent study (`ImagingStudy.findings` narrowed to this series). After
			`bulkpopulate_related(child_instances=True)` on the study collection, the first access costs
			one `file` GET per SR series of the study and later accesses none; without the child
			instances, the instance collection of each SR series is fetched first.

			@input measurement_type (str, default=None): measurement type to narrow to (`series-tag`, `arrow`)
			@input timepoint_uid (str, default=None): timepoint to narrow to, as `ImagingStudy.findings`
			@input kwargs: passed to `DcmSRInstanceCollection.findings` (`all_revisions`, `diagnostics`,
				`strict`)
			@returns
			  - dict keyed to measurement type: `{measurement_type: FindingCollection}`
			  - FindingCollection for a measurement type
		'''
		return self.parent.findings(series_uid=self.series_uid, measurement_type=measurement_type,
			timepoint_uid=timepoint_uid, **kwargs)

	@property
	def frame_of_reference_uid(self):
		'''	Frame of Reference UID of the series, from what is cached: its main tags, its cached instances
			and their cached files. Makes no request.

			@returns str, or None when nothing cached carries it
		'''
		from .sr import dcmsr_series_frame_uid
		return dcmsr_series_frame_uid(self)

	def measurements(self, measurement_type=None, frame_of_reference_uid=None, timepoint_uid=None, **kwargs):
		'''	Quantitative measurements that apply to this series, from the current document of every SR
			series of the parent study (`ImagingStudy.measurements` narrowed to this series). With
			`frame_of_reference_uid`, the measurements of the study in that Frame of Reference instead,
			merged whichever series they are keyed by: this reaches the patient-domain measurements,
			which are keyed by the series of their document. Resolved from what is cached, with no
			request beyond the shared parse (one `file` GET per SR series on first access).

			@input measurement_type (str, default=None): measurement type to narrow to
			@input frame_of_reference_uid (str, default=None): Frame of Reference to select by
			@input timepoint_uid (str, default=None): timepoint to narrow to, as `ImagingStudy.findings`; applied
				with either selection
			@input kwargs: passed to `DcmSRInstanceCollection.measurements` (`all_revisions`, `diagnostics`,
				`strict`)

			@returns
			  - dict keyed to measurement type: `{measurement_type: MeasurementCollection}`
			  - MeasurementCollection for a `measurement_type` (empty when nothing matches)
		'''
		if frame_of_reference_uid is None:
			return self.parent.measurements(series_uid=self.series_uid, measurement_type=measurement_type,
				timepoint_uid=timepoint_uid, **kwargs)
		merged = OrderedDict()
		for by_type in self.parent.measurements(frame_of_reference_uid=frame_of_reference_uid, timepoint_uid=timepoint_uid, **kwargs).values():
			for mtype, collection in by_type.items():
				merged.setdefault(mtype, []).extend(collection)
		merged = OrderedDict((mtype, MeasurementCollection(items)) for mtype, items in merged.items())
		if measurement_type is not None:
			return merged.get(measurement_type) or MeasurementCollection([])
		return merged

	@property
	def m3d_models(self):
		'''	M3D models associated with the series. Sorted with the most recent models first.	
		'''
		return sorted(
			[dcm3d for dcm3d in self.parent.m3d_collection if self.series_uid in dcm3d.series_reference_uids],
			key=lambda dcm: dcm.ts if dcm.ts else datetime.datetime(year=1900, month=1, day=1),
			reverse=True)

	@property
	def patient_position(self):
		return self.dicomdata.get(DCMHEADER_PATIENT_POSITION)


class ImagingSeriesBulkPopulateMixin:
	'''	Mixin class which adds methods to enable efficient population of related models 
		(parent study and patient) on instances within series collections.
	'''
	def bulkpopulate_related(self, *args, parent_study=True, parent_patient=True, sibling_series=True, child_instances=False,
			parse_sr=False, **kwargs):
		'''	Populate models related to collection instances in the most efficient manner possible. The method
			makes two requests.
			1. Populate parent study and child instances
			2. Populate study patient and sibling studies (on the parent references)

			@input parent_study (bool, default=True): bulk populate the "parent" attribute of 
				collection instances.
			@input parent_patient (bool, default=True): bulk populate the "model_patient" attribue
				of collection instances. Requires that parent_study option be True.
			@input sibling_series (bool, default=True): bulk populate the "series_collection" attribute
				of the parent study. Requires that parent_study option be True.
			@input child_instances (bool, default=False): bulk populate the DICOM instances of the series.
			@input parse_sr (bool, default=False): with `child_instances` and `sibling_series`, parse the
				current document of each SR series of the parent studies in the same pass (one `file`
				request per SR series). Requires that parent_study option be True.
		'''
		# For populating patient or sibling data, ensure that the parent study will be available.
		if (parent_patient or sibling_series) and not parent_study:
			raise ValueError('Unable to populate patient or sibling data, options requires parent study.')

		# Retrieve paarent study data. Study instances are required to populate the patient and 
		# sibling series properties, and must be retreived first.
		if parent_study:

			# Retrieve self-references if also need child instances
			if child_instances: series_uids = [sx.pk for sx in self]
			else: series_uids = []

			bdata = self.pacs.fetch_bulk_content([sx.study for sx in self]+series_uids, *args, include_instances=child_instances, **kwargs)
			bdata_study = bdata.get(IMAGING_SERVER_RESOURCE_STUDY)
			bdata_instances = bdata.get(IMAGING_SERVER_RESOURCE_IMAGE)
			
			# Unpack study data and add to series
			if bdata_study:
				for sx in self:

					s = bdata_study.get_modelinstance(sx.study)
					if s: sx.parent = sx.parent_from_json(s._objectdata)

					# Add DCM instance data to series references
					if bdata_instances:
						sx.instances_collection = sx.dcminstances_from_json(
								[bdata_instances.get_modelinstance(dcm_id)._objectdata for dcm_id in sx.instances if bdata_instances.get_modelinstance(dcm_id)])

		# Retrieve patient and sibling series data. Both types of resources can be retrieved
		# in a single request.
		if parent_patient or sibling_series:

			# Aggregate resource UIDs
			patient_uids = []
			sibling_uids = []

			for sx in self:
				if parent_patient: patient_uids.append(sx.parent.patient)
				if sibling_series: sibling_uids.extend(sx.parent.series)

			# Retrieve bulk resources and unpack
			bdata = self.pacs.fetch_bulk_content(patient_uids+sibling_uids, *args, include_instances=child_instances, **kwargs)
			bdata_patient = bdata.get(IMAGING_SERVER_RESOURCE_PATIENT)
			bdata_series = bdata.get(IMAGING_SERVER_RESOURCE_SERIES)
			bdata_instances = bdata.get(IMAGING_SERVER_RESOURCE_IMAGE)

			# Unpack data
			for sx in self:

				# Patient
				if bdata_patient and bdata_patient.get_modelinstance(sx.parent.patient):
					sx.parent.parent = sx.parent.parent_from_json(
						bdata_patient.get_modelinstance(sx.parent.patient)._objectdata)

				# Sibling series and their child DICOM instances
				if bdata_series:
					sx.parent.series_collection = sx.parent.series_from_json(
						[bdata_series.get_modelinstance(sid)._objectdata for sid in sx.parent.series if bdata_series.get_modelinstance(sid)])

					# Instances
					if bdata_instances:
						for _sx in sx.parent.series_collection:

							_sx.instances_collection = _sx.dcminstances_from_json(
								[bdata_instances.get_modelinstance(dcm_id)._objectdata for dcm_id in _sx.instances if bdata_instances.get_modelinstance(dcm_id)])
					
					# Populate specialized subcollections: DICOM-SR, DICOM-SEG, ...
					sx.parent._populate_subcollections(populate_dcm_instances=child_instances and bdata_instances,
						parse_sr=parse_sr and child_instances and bool(bdata_instances))


class ImagingSeriesCollection(ImagingSeriesBulkPopulateMixin, ImagingResourceBaseCollection):
	''' Collection of imaging series
	'''
	model = ImagingSeries

	def __init__(self, *args, **kwargs):

		# Retrieve parent of the collection, ensure that it is an imaging patient or study
		self.parent = kwargs.pop('study', None) or kwargs.pop('patient', None)
		if self.parent and not isinstance(self.parent, (ImagingPatient, ImagingStudy)):
			raise ValueError('Unable to initialize imaging series, invalid parent type: %s' % type(self.parent))
		
		super().__init__(*args, **kwargs)

	def __init_empty_collection(self, *args, **kwargs):
		'''	Initialize empty collection: propagates parent (either study or patient) to the
			new collection instance.
		'''
		if kwargs.get('patient') is None and isinstance(self.parent, ImagingPatient):
			kwargs['patient'] = self.parent
		elif kwargs.get('study') is None and isinstance(self.parent, ImagingStudy):
			kwargs['study'] = self.parent

		return super()._init_empty_collection(*args, **kwargs)

	def _init_collection_models(self, **kwargs):
		if self.parent:

			# Determine which keyword should be used for the parent. ImagingSeriesCollections
			# can be initialized either from a study or patient.
			if isinstance(self.parent, ImagingPatient):
				kwargs['patient'] = self.parent
			elif isinstance(self.parent, ImagingStudy):
				kwargs['study'] = self.parent

		return super()._init_collection_models(**kwargs)




IMAGING_INSTANCE_OUTPUT_COLUMNS = OrderedDict((
		('series', 'Series'),
		('pk', 'Instance UID'),
		('sop_instance_uid', 'SOP Instance UID'),
	))


class DcmInstanceCoreResource(ImagingResourceCoreMixin, ImagingResourceParentMixin, ImagingServerChildBaseObject):
	'''	Model used for DCM instance data
	'''
	pk_attr = 'ID'
	fetch_endpoint = 'instances'
	tabulate_output_columns = IMAGING_INSTANCE_OUTPUT_COLUMNS

	def __init__(self, *args, **kwargs):
		self._parent = kwargs.pop('series', None)
		super().__init__(*args, **kwargs)

		# Content timestamp (parsed from ContentDate and ContentTime)
		self._sts = DicomDatetimePair(self.content_datestr, self.content_timestr, meta=DCMTS_CONTENT)

	@property
	def series(self):
		return self._objectdata.get(IMAGING_SERVER_PARENT_SERIES)

	@property
	def series_index(self):
		return self._objectdata.get(IMAGING_SERVER_SERIES_INDEX)

	@property
	def sop_class_uid(self):
		return self.dicomdata.get(DCMHEADER_SOP_CLASS_UID)

	@property
	def sop_instance_uid(self):
		return self.dicomdata.get(DCMHEADER_SOP_INSTANCE_UID)

	@property
	def instance_number(self):
		return self.dicomdata.get(DCMHEADER_INSTANCE_NUMBER)

	@property
	def number(self):
		return int(self.instance_number) if self.instance_number is not None else None

	@property
	def description(self):
		return self.dicomdata.get(DCMHEADER_CONTENT_DESCRIPTION)

	@property
	def content_datestr(self):
		return self.dicomdata.get(DCMHEADER_CONTENT_DATE)

	@property
	def content_date(self):
		return self._sts.date_value

	@property
	def content_timestr(self):
		return self.dicomdata.get(DCMHEADER_CONTENT_TIME)

	@property
	def content_time(self):
		return self._sts.time_value

	@property
	def ts(self):
		'''	Date/time that the instance was created. (Created from the content_date and content_time properties.)
			Returns None is there is no study date value. Study time is used if available, with midnight being used
			if it is not.
		'''
		try:
			if getattr(self, '_ts', None) is None and self.content_date:
				self._ts = self._sts.ts

		except Exception as err:
			logger.error('Invalid content timestamp. Error: "%s"' % err)
			self._ts = None

		return getattr(self, '_ts', None)

	@property
	def ctime(self):
		'''	Date/time the instance was received by the imaging server (Orthanc `ReceptionDate`
			metadata). Distinct from `ts`, the content date/time encoded in the DICOM headers. Read
			from the instance JSON or bulk-content metadata when present, else with one metadata
			request; cached.

			@returns datetime.datetime or None
		'''
		if getattr(self, '_ctime', None) is None:
			self._ctime = self._server_timestamp(IMAGING_SERVER_RECEPTION_DATE)

		return self._ctime

	@property
	def mtime(self):
		'''	Date/time the instance was last modified on the imaging server. Instances are immutable
			on Orthanc (a modified instance is a new instance), so this is the reception date, `ctime`.

			@returns datetime.datetime or None
		'''
		return self.ctime

	@property
	def parent(self):
		'''	Retrieve the parent series for the instance
		'''
		if self._parent is None:
			self._parent = self.pacs.get_series(self.series)

			# Propagate cache lookup settings of current instance
			if getattr(self, 'resource_cache_lookup', None) is not None:
				setattr(self._parent, 'resource_cache_lookup', self.resource_cache_lookup)

		return self._parent

	@property
	def model_series(self):
		return self.parent

	@property
	def model_study(self):
		return self.model_series.parent

	@property
	def model_patient(self):
		return self.model_study.parent

	@property
	def resource_url(self):
		return posixpath.join(self.fetch_endpoint, self.pk)

	@property
	def kafka_url(self):
		return posixpath.join(self.resource_url, 'kafka')

	def fetch_tags(self, *args, **kwargs):
		'''	Retrieve tags for the DICOM instance
		'''
		r = self.pacs._request_get(
			self.pacs.orthanc_apiurl(posixpath.join(self.resource_url, 'simplified-tags'), query_params={ 'expand': 'true', }),
			lambda r: request_client_error(
				'Unable to retrieve tags for DCM instance %s on server %s. Status code: %s.' % (
					self.pk, self.pacs.server_label, r.status_code), 
				r),
			headers=self.pacs.orthanc_request_headers(), verify=kwargs.get('verify'))

		return server_controloperation_json_response(r)

	@property
	def tags(self):
		'''	Dictionary/JSON of all tags associated with the image
		'''
		if getattr(self, '_tags', None) is None:
			self._tags = self.fetch_tags()
			
		return self._tags

	def fetch_dcmtags(self, *args, **kwargs):
		'''	Retrieve DICOM tags representation for the instance
		'''
		r = self.pacs._request_get(
			self.pacs.orthanc_apiurl(posixpath.join(self.resource_url, 'tags'), query_params={ 'expand': 'true', }),
			lambda r: request_client_error(
				'Unable to retrieve full DCM tags for DCM instance %s on server %s. Status code: %s.' % (
					self.pk, self.pacs.server_label, r.status_code
				), r),
			headers=self.pacs.orthanc_request_headers(), verify=kwargs.get('verify'))

		return server_controloperation_json_response(r)

	@property
	def dcmtags(self):
		'''	Dictionary/JSON of all DICOM tags including hexadecimal indexes and value type
		'''
		if getattr(self, '_dcmtags', None) is None:
			self._dcmtags = self.fetch_dcmtags()

		return self._dcmtags

	def _get_filedata(self, dcmresource_url, verify=None, headers=None):
		'''	Retrieve DICOM resource data

			@returns io.BytesIO stream
		'''
		# Retrieve file data from Orthanc
		r = self.pacs._request_get(
			self.pacs.orthanc_apiurl(dcmresource_url), 
			lambda r: request_client_error(
				'Unable to retrieve DICOM resource file data for %s (instance %s) on server %s. Status code: %s.'
					% (dcmresource_url, self.pk, self.pacs.server_label, r.status_code),
				r),
			headers=self.pacs.orthanc_request_headers(headers=headers), verify=verify)
			
		# Initialize DICOM instance from request data, attach the raw content of the request
		return FileDataResponse(BytesIO(r.content), r)

	def filedata(self, verify=None, headers=None):
		'''	The DICOM file of the instance as the imaging server stores it, unparsed: for a reader other than
			pydicom, or to save or forward the file. Makes one `file` request; nothing is cached.

			@input verify (bool or str, default=None): TLS verification of the request
			@input headers (dict, default=None): headers added to the request

			@returns io.BytesIO: the bytes of the file, positioned at the start
		'''
		fbuffer, _ = self._get_filedata(posixpath.join(self.resource_url, 'file'), verify=verify, headers=headers)
		return fbuffer

	def dcmfile(self, cache=False, **kwargs):
		'''	Retrieve the raw DICOM data for the instance.

			@input cache (bool, default=False): Cache the data locally to speed up access.

			@returns pydicom.dataset.FileDataset
		'''
		# Retrieve cached copy of the file (if available)
		if getattr(self, '_dcmfile', None):
			return self._dcmfile
		
		fbuffer, _ = self._get_filedata(posixpath.join(self.resource_url, 'file'), **kwargs)
		dfile = pydicom.dcmread(fbuffer)
		setattr(dfile, 'raw', fbuffer)

		# Cache (if indicated)
		if cache:
			setattr(self, '_dcmfile', dfile)

		return dfile


class DcmInstance(SonadorResourceCacheMixin, DcmInstanceCoreResource):
	'''	DCM instance model used for imaging data
	'''
	resource_level = IMAGING_SERVER_RESOURCE_IMAGE
	cache_baseurl = '/cache/instances/'

	@property
	def cache_indexurl(self):
		return posixpath.join(self.cache_baseurl, self.pk, 'index')

	def imgfile(self, stretch_dynamicrange=True, bitdepth=8, **kwargs):
		'''	Retrieve image file data from Orthanc

			@input stretch_dynamicrange (bool, default=True): When True, signed intger
				data stretched to the full dynamic range of the encoding type will be retrieved.
			@input bitdepth (iint, default=8): Bitdepth of the image

			@returns io.BytesIO
		'''
		# 8 bit stretched image where pixel data is set to [0..255]
		if stretch_dynamicrange and bitdepth == 8:
			dcmresource_url = posixpath.join(self.resource_url, 'preview')

		# 8 bit unsigned image where pixel data is left unmodified.
		# Pixel intensities are cropped to the maximal value encoded by the target image format.
		elif not stretch_dynamicrange and bitdepth == 8:
			dcmresource_url = posixpath.join(self.resource_url, 'image-uint8')

		# 16 bit unsigned image: pixel intensities are coppred to the maximal value encoded by the target image format.
		elif not stretch_dynamicrange and bitdepth == 16:
			dcmresource_url = posixpath.join(self.resource_url, 'image-uint16')

		# 16 bit signed image
		elif stretch_dynamicrange and bitdepth == 16:
			dcmresource_url = posixpath.join(self.resource_url, 'image-int16')

		fbuffer, _ = self._get_filedata(dcmresource_url, **kwargs)

		return fbuffer

	def pngfile(self, cache=False, **kwargs):
		'''	Retrieve a full-resolution PNG grayscale preview of the DCM file. Wraps imgfile

			@returns io.BytesIO
		'''
		if getattr(self, '_pngfile', None):
			return self._pngfile

		pbuffer = self.imgfile(**kwargs)

		# Cache (if indicated)
		if cache:
			setattr(self, '_pngfile', pbuffer)

		return pbuffer

	def jpegfile(self, cache=False, **kwargs):
		'''	Retrieve a full-resolution JPEG grayscale preview of the DCM file. Wraps imgfile.

			@returns io.BytesIO
		'''
		if getattr(self, '_jpegfile', None):
			return self._jpegfile

		headers = kwargs.get('headers') or {}
		headers['Accept'] = 'image/jpeg'

		jbuffer = self.imgfile(headers=headers, **kwargs)

		# Cache (if indicated)
		if cache:
			setattr(self, '_jpegfile', jbuffer)

		return jbuffer

	@property
	@functools.lru_cache()
	def image_position_patient(self):
		'''	Retrieve the image position in the MRI/patient coordinate system.
			Corresponds to the ImagePositionPatient header. The provided
			coordinate is for the upper left hand corner of the image, the center of the first
			voxel transmitted.

			@returns tuple (x, y, z) with image coordinates or None if the 
				header is not present
		'''
		# Retrieve patient position from the DICOM tags
		coord = self.tags.get(DCMHEADER_IMAGE_POSITION_PATIENT)

		# Split into x, y, z coordinates by delimiter. Try '\', ',', before
		# falling back to ' '
		if isinstance(coord, six.string_types):
			coord = coord.split('\\' if '\\' in coord 
				else ',' if ',' in coord
				else ' ')

		# Return values as coordinate or None
		return ImageCoord(*tuple(float(v) for v in coord)) if (coord and len(coord) == 3) \
			else coord

	@property
	@functools.lru_cache()
	def image_orientation_patient(self):
		'''	Retrieve the image orientation, which specifies the direction cosines of the first row
			and the first column with respect to the patient. Corresponds to the ImageOrientationPatient
			DCM header.

			@returns  pair of tuples: row value for the x, y, z axis followed by column value for the x, y, z
		'''
		return parse_image_orientation(
			self.tags.get(DCMHEADER_IMAGE_ORIENTATION_PATIENT))

	@property
	@functools.lru_cache()
	def slice_location(self):
		'''	Retrieve the slice location within the image volume. The location is taken from the SliceLocation header
			and will return None if the header is not present.
		@returns float or None
		'''
		zval = self.tags.get(DCMHEADER_SLICE_LOCATION)		
		return float(zval) if isinstance(zval, six.string_types) else zval

	@property
	@functools.lru_cache()
	def slice_thickness(self):
		'''	Retrieve the slice thinkess. The thickness is taken from the SliceThickness header and will return
			None if the header is not present.

			@returns float or None
		'''
		thickness = self.tags.get(DCMHEADER_SLICE_THICKNESS)
		return float(thickness) if isinstance(thickness, six.string_types) else thickness

	@property
	@functools.lru_cache()
	def pixel_spacing(self):
		'''	Retrieve the pixel spacing for the slice. The spacing components are retrieved from the PixelSpacing
			header and will return None if the header is not present.

			@returns tuple or None
		'''
		spacing = self.tags.get(DCMHEADER_PIXEL_SPACING)

		# Split the spacing into x and y components
		if isinstance(spacing, six.string_types):
			spacing = spacing.split('\\' if '\\' in spacing \
				else ',' if ',' in spacing 
				else '')

			# Ensure that all expected values are present
			if not len(spacing) == 2:
				raise ValueError('Invalid pixel spacing, unable to find x/y spacing components')

			# Unpack components of the tuple in x, y, and thickness
			spacing = ImageSpacing(float(spacing[0]), float(spacing[1]), self.slice_thickness)

		return spacing

	@property
	@functools.lru_cache()
	def plane_type(self):
		return int(self.tags.get('PlaneType')) if self.tags.get('PlaneType') \
			else self.tags.get('PlaneType')

	@property
	def file_uid(self):
		'''	File UID for the instance
		'''
		return self._objectdata.get(IMAGING_SERVER_FILE_UUID)

	@property
	def file_size(self):
		'''	File size of the instance
		'''
		return int(self._objectdata.get(IMAGING_SERVER_FILE_SIZE)) if self._objectdata.get(IMAGING_SERVER_FILE_SIZE) \
			else None


class DcmInstanceCoreCollection(ImagingServerChildCollection):
	'''	Mixin object that provides convenience methods for working with collections of
		DICOM instances (imaging and DICOM-SR objects)
	'''
	def __init__(self, *args, **kwargs):
		self.parent = kwargs.pop('series', None)
		super().__init__(*args, **kwargs)

	def _init_empty_collection(self, *args, **kwargs):
		'''	Initialize empty collection: propagates series to the new collection instance.
		'''
		if kwargs.get('series') is None and self.parent:
			kwargs['series'] = self.parent

		return super()._init_empty_collection(*args, **kwargs)

	def _init_collection_models(self, **kwargs):
		if self.parent:
			kwargs['series'] = self.parent

		# Return a sorted copy of the collection so that the instances are ordered
		# by their index
		return sorted(
			super()._init_collection_models(**kwargs),
			key=lambda i: i.series_index or 0)

	@property
	def dcmfiles(self):
		''' Iterable of all DICOM files instances in the collection. Implemented as 
			a generator which retrieves the DICOM file from the instances. A reference 
			to the DICOM file is stored on the individual slice.
		'''
		for dcm in self:
			yield dcm.dcmfile(cache=True)


class DcmInstanceCollection(DcmInstanceCoreCollection):
	'''	Collection of image instances
	'''
	model = DcmInstance
