'''	Export of a glTF binary (GLB) scene to Sonador as a new M3D series of a study.

	A GLB is stored as an encapsulated document under a Sonador convention: the SOP class Encapsulated
	OBJ Storage, the MIME type `model/gltf-binary` and the modality M3D (`dcm_encode_glb`).

	GLB objects describe complete scenes. An export writes one GLB as the instance of a new series (a
	viewer loads one GLB of a series, the most recent). The series is derived from one parent series of
	the study. The patient, study and clinical trial attributes of the instance are copied from the
	parent's headers. The series is linked to its
	sources, the parent first: each link is an item of the Source Instance Sequence in the series form
	and an item of the Referenced Series Sequence that carries the Series Instance UID only
	(`sonador.imaging.helpers.dcmref`). The coordinates of a GLB are in metres, which the Measurement
	Units Code Sequence of the instance declares.

	An export is an operation in two parts. `M3DGlbExportContent` is the content of the instance: the
	GLB and the identifiers and timestamps fixed for it. `M3DGlbExportOperation` checks the parent and
	links, encodes the instance and uploads it. Identifiers and timestamps are fixed when the content
	and the operation are created, so every encoding of an operation is the same and an upload can be
	sent again unchanged. `upload` returns the reply of the server or raises the error of the upload,
	as `upload_image` does. Text attributes of the instance are written in UTF-8 (ISO_IR 192).

	The export is a class rather than a task function because its identity must exist before the GLB
	does: the caller records the Series and SOP Instance UIDs inside the GLB, then encodes, saves and
	uploads the same instance, possibly more than once, from one set of checked inputs.

	@class M3DGlbExportContent: the GLB and the identity of the instance that encapsulates it
	@class M3DGlbExportOperation: the series of an export, its encoding and its upload
'''
import copy, datetime, itertools, logging
from collections import namedtuple
from io import BytesIO

from pydicom.uid import generate_uid

from client.utils.object import pick

from ..apisettings import DCMHEADER_SERIES_INSTANCE_UID, DCMHEADER_SERIES_NUMBER, DCMHEADER_SERIES_DESCRIPTION, \
	DCMHEADER_SERIES_DATE, DCMHEADER_SERIES_TIME, DCMHEADER_SR_REF_SERIES_SEQ, DCMHEADER_MODALITY, \
	DCMHEADER_INSTANCE_NUMBER, DCMHEADER_CONTENT_DESCRIPTION, DCMHEADER_SOP_CLASS_UID, DCMHEADER_SOP_INSTANCE_UID, \
	DCMHEADER_SOURCE_INSTANCE_SEQUENCE, DCMHEADER_STUDY_INSTANCE_UID, DCMHEADER_PATIENT_ID, \
	DCMHEADER_FRAME_OF_REFERENCE_UID, DCMHEADER_POSITION_REFERENCE_INDICATOR, DCMHEADER_MEASUREMENT_UNITS_CODE_SEQUENCE, \
	DCMHEADER_MANUFACTURER, DCMHEADER_MANUFACTER_MODEL_NAME, DCMHEADER_SOFTWARE_VERSIONS, \
	DCMHEADER_PERFORMED_PROCEDURE_STEP_DESCRIPTION, DCMHEADER_CLINICAL_TRIAL_SITE_ID, DCMHEADER_CLINICAL_TRIAL_SITE_NAME, \
	DCMHEADER_CLINICAL_TRIAL_PROTOCOL_NAME, DCM_DATE_STRFORMAT, DCM_TIME_STRFORMAT, DCM_SOURCE_FORM_SERIES
from ..apisettings.media import DCMEDIA_ENCAPSULATED_OBJ_SOP_CLASS, DCMEDIA_GLB_MIMETYPE, DCMEDIA_GLB_MODALITY
from ..apisettings.m3d import M3D_DCM_PATIENT_TAGS, M3D_DCM_STUDY_TAGS, M3D_CLINICAL_TRIAL_TAGS, M3D_UNIT_M
from ..imaging.helpers.dcmref import dcm_reference_series_list, dcm_reference_series_uid, dcm_reference_study_uid, \
	dcm_reference_instances, dcm_encode_source_instance_seq, dcm_encode_reference_series_seq
from ..imaging.helpers.m3d import dcm_encode_m3d_units
from .media import dcm_encode_glb

logger = logging.getLogger(__name__)


# Attributes copied from the parent series: patient, study and clinical trial, the trial site included
M3D_GLB_PARENT_TAGS = frozenset(itertools.chain(M3D_DCM_PATIENT_TAGS, M3D_DCM_STUDY_TAGS, M3D_CLINICAL_TRIAL_TAGS,
	(DCMHEADER_CLINICAL_TRIAL_SITE_ID, DCMHEADER_CLINICAL_TRIAL_SITE_NAME, DCMHEADER_CLINICAL_TRIAL_PROTOCOL_NAME)))

# Specific Character Set of an encoded instance: UTF-8, which holds any text of the parent and of the export
M3D_GLB_CHARACTER_SET = 'ISO_IR 192'

# Instance Number of the instance of an exported series, which holds one GLB
M3D_GLB_INSTANCE_NUMBER = 1


class M3DGlbExportContent(namedtuple('M3DGlbExportContent', ('glb', 'content_description', 'sop_instance_uid', 'content_ts'))):
	'''	The content of the instance of an exported series: the GLB, its Content Description, and the SOP
		Instance UID and content date and time fixed for it. Immutable. A content belongs to one exported
		series: an operation may be built from it again to encode that series once more (with the same
		`series_uid`), but two series must not share it, since they would hold instances with the same SOP
		Instance UID.

		@input glb (bytes): the GLB, encapsulated unchanged
		@input content_description (str): Content Description (0070,0081)
		@input sop_instance_uid (str, default=new UID): SOP Instance UID, given when the caller records it in
			the GLB first
		@input content_ts (datetime.datetime, default=now): Content Date and Time
		@raises ValueError for an empty GLB
	'''
	__slots__ = ()

	def __new__(cls, glb, content_description, sop_instance_uid=None, content_ts=None):
		if not isinstance(glb, (bytes, bytearray)) or not glb:
			raise ValueError('The content of a GLB series needs a GLB')
		return super().__new__(cls, bytes(glb), content_description,
			str(sop_instance_uid).strip() if sop_instance_uid and str(sop_instance_uid).strip() else generate_uid(),
			content_ts or datetime.datetime.now())

	def __repr__(self):
		return '<M3DGlbExportContent "%s" %s, %s bytes>' % (self.content_description, self.sop_instance_uid, len(self.glb))


class M3DGlbExportOperation:
	'''	Export of a GLB scene as a new M3D series that holds one instance, derived from a parent series of a
		study.

		The Series Instance UID and the series date and time are fixed when the operation is created, and
		those of the instance by its content. Every call to `encode` therefore gives the same instance, and
		a second call to `upload` after a failure sends it again unchanged.

		@input parent: the parent series, a series resource with its instances. Its patient, study and
			clinical trial attributes are written to the instance, and it is the first link.
		@input content (M3DGlbExportContent): the GLB and the identity of the instance
		@input series_description (str): Series Description (0008,103E); required
		@input series_number (int): Series Number (0020,0011); required
		@input notes (str, default=None): Performed Procedure Step Description (0040,0254)
		@input links (iterable, default=None): further series the GLBs were derived from, as series
			resources, series DicomMetaKeys or Series Instance UIDs. The parent is always the first link
			and each series is linked once. A resource that supplies its study must be of the parent's study.
		@input frame_of_reference_uid (str, default=None): Frame of Reference UID of the coordinates of
			the GLBs. None writes no frame.
		@input manufacturer, model_name, software_versions (default=None): equipment attributes that
			name the software that produced the GLBs. `software_versions` may be a list.
		@input parent_headers (dict or pydicom.dataset.Dataset, default=the tags of the parent's first
			instance): headers the parent attributes are read from
		@input series_uid (str, default=new UID): Series Instance UID of the new series
		@input parent_tags (iterable, default=M3D_GLB_PARENT_TAGS): attributes copied from the parent

		@raises ValueError for a missing description, number, parent or content; a parent without the headers
			of its study; parent headers of another series, study or patient than the parent resource; a link
			of another study; or a new Series Instance UID equal to that of the parent or a link
	'''
	def __init__(self, parent, content, series_description, series_number, notes=None, links=None,
			frame_of_reference_uid=None, manufacturer=None, model_name=None, software_versions=None,
			parent_headers=None, series_uid=None, parent_tags=M3D_GLB_PARENT_TAGS):

		if parent is None:
			raise ValueError('A GLB series needs a parent series')
		if not str(series_description or '').strip():
			raise ValueError('A GLB series needs a Series Description')
		if series_number is None or str(series_number).strip() == '':
			raise ValueError('A GLB series needs a Series Number')
		if not isinstance(content, M3DGlbExportContent):
			raise ValueError('A GLB series needs the content of its instance (M3DGlbExportContent)')
		self.content = content

		self.parent = parent
		self.series_description = str(series_description).strip()
		self.series_number = int(series_number)
		self.notes = str(notes).strip() if notes is not None and str(notes).strip() else None
		self.frame_of_reference_uid = str(frame_of_reference_uid).strip() if frame_of_reference_uid else None

		# Attributes of the parent: patient, study, clinical trial
		if parent_headers is None:
			_instances = dcm_reference_instances(parent)
			if not _instances:
				raise ValueError('Parent series %s has no instances to read its headers from'
					% dcm_reference_series_uid(parent))
			parent_headers = getattr(_instances[0], 'tags', _instances[0])
		self.parent_attrs = self._pick(parent_headers, parent_tags)
		self._check_parent_headers(parent, parent_headers, self.parent_attrs)
		self.study_uid = self.parent_attrs.get(DCMHEADER_STUDY_INSTANCE_UID) or dcm_reference_study_uid(parent)
		if not self.study_uid:
			raise ValueError('The headers of parent series %s give no Study Instance UID' % dcm_reference_series_uid(parent))
		self.parent_attrs[DCMHEADER_STUDY_INSTANCE_UID] = self.study_uid

		# Links: all of the parent's study, checked before duplicates are dropped; then the parent first and each
		# series once
		# The links are read once, so that an iterator is validated and written alike
		given = [parent] + [ref for ref in (links or ()) if ref is not None]
		foreign = [dcm_reference_series_uid(ref) for ref in given
			if dcm_reference_study_uid(ref) not in (None, self.study_uid)]
		if foreign:
			raise ValueError('Linked series of another study than the parent: %s' % ', '.join(foreign))
		# The validated links are kept as their Series Instance UIDs, so that a resource the caller changes
		# later cannot change an encoding or a retry
		self.links = tuple(dcm_reference_series_uid(ref) for ref in dcm_reference_series_list(parent, given[1:]))

		self.equipment = dict((k, v) for k, v in (
			(DCMHEADER_MANUFACTURER, manufacturer), (DCMHEADER_MANUFACTER_MODEL_NAME, model_name),
			(DCMHEADER_SOFTWARE_VERSIONS, list(software_versions) if isinstance(software_versions, (list, tuple)) else software_versions))
			if v)

		self.series_uid = str(series_uid).strip() if series_uid and str(series_uid).strip() else generate_uid()
		if self.series_uid in self.link_uids:
			raise ValueError('The new series would reuse the Series Instance UID %s of a source series' % self.series_uid)
		self.series_ts = datetime.datetime.now()

	@staticmethod
	def _header(headers, tag):
		'''	Value of one attribute of the parent headers (dictionary or pydicom dataset), else None
		'''
		value = headers.get(tag) if isinstance(headers, dict) else getattr(headers, tag, None)
		return str(value).strip() if value is not None and str(value).strip() else None

	@classmethod
	def _check_parent_headers(cls, parent, headers, attrs):
		'''	The headers the parent attributes are copied from describe the parent: the same series, study and
			patient as the parent resource, for each identifier that both state
		'''
		series_uid = dcm_reference_series_uid(parent)
		stated = cls._header(headers, DCMHEADER_SERIES_INSTANCE_UID)
		if stated and stated != series_uid:
			raise ValueError('The parent headers are those of series %s, not of the parent series %s' % (stated, series_uid))
		study_uid, resource_study = attrs.get(DCMHEADER_STUDY_INSTANCE_UID), dcm_reference_study_uid(parent)
		if study_uid and resource_study and str(study_uid).strip() != resource_study:
			raise ValueError('The parent headers name study %s, and the parent series %s belongs to study %s'
				% (study_uid, series_uid, resource_study))
		patient_id = attrs.get(DCMHEADER_PATIENT_ID)
		study = getattr(parent, 'parent', None)
		resource_patient = getattr(study, 'patientid', None) if study is not None else None
		if patient_id is not None and isinstance(resource_patient, str) and resource_patient.strip() \
				and str(patient_id).strip() != resource_patient.strip():
			raise ValueError('The Patient ID of the parent headers differs from that of the study of parent series %s'
				% series_uid)

	@staticmethod
	def _pick(headers, tags):
		'''	Values of the given attributes, from a dictionary of simplified tags or a pydicom dataset
		'''
		if isinstance(headers, dict):
			return pick(headers, tags)
		return dict((tag, getattr(headers, tag)) for tag in tags if tag in headers)

	@property
	def patient_id(self):
		return self.parent_attrs.get(DCMHEADER_PATIENT_ID)

	@property
	def link_uids(self):
		'''	Series Instance UIDs of the links, the parent first
		'''
		return list(self.links)

	def series_attrs(self):
		'''	Attributes of the series
		'''
		attrs = copy.deepcopy(self.parent_attrs)
		attrs.update(self.equipment)
		attrs.update({
			DCMHEADER_SERIES_INSTANCE_UID: self.series_uid,
			DCMHEADER_SERIES_NUMBER: self.series_number,
			DCMHEADER_SERIES_DESCRIPTION: self.series_description,
			DCMHEADER_SERIES_DATE: self.series_ts.strftime(DCM_DATE_STRFORMAT),
			DCMHEADER_SERIES_TIME: self.series_ts.strftime(DCM_TIME_STRFORMAT),
			DCMHEADER_SOP_CLASS_UID: DCMEDIA_ENCAPSULATED_OBJ_SOP_CLASS,
			DCMHEADER_MODALITY: DCMEDIA_GLB_MODALITY,
			DCMHEADER_MEASUREMENT_UNITS_CODE_SEQUENCE: dcm_encode_m3d_units(M3D_UNIT_M),
			DCMHEADER_SOURCE_INSTANCE_SEQUENCE: dcm_encode_source_instance_seq(self.links, form=DCM_SOURCE_FORM_SERIES),
			DCMHEADER_SR_REF_SERIES_SEQ: dcm_encode_reference_series_seq(self.links, reference_instances=False),
		})
		if self.notes:
			attrs[DCMHEADER_PERFORMED_PROCEDURE_STEP_DESCRIPTION] = self.notes
		if self.frame_of_reference_uid:
			attrs[DCMHEADER_FRAME_OF_REFERENCE_UID] = self.frame_of_reference_uid
			attrs[DCMHEADER_POSITION_REFERENCE_INDICATOR] = ''

		return attrs

	def encode(self):
		'''	DICOM instance that encapsulates the GLB of the series.

			@returns pydicom.dataset.FileDataset
		'''
		content = self.content
		attrs = self.series_attrs()
		attrs.update({
			DCMHEADER_SOP_INSTANCE_UID: content.sop_instance_uid,
			DCMHEADER_INSTANCE_NUMBER: M3D_GLB_INSTANCE_NUMBER,
			DCMHEADER_CONTENT_DESCRIPTION: content.content_description,
		})
		ds = dcm_encode_glb(attrs, BytesIO(content.glb), dcm_ts=content.content_ts)

		# Text is decoded from the parent's character set and may hold any character: it is written in UTF-8
		ds.SpecificCharacterSet = M3D_GLB_CHARACTER_SET

		# The modality is the export's: dcm_encode_glb fills a missing modality and keeps another one
		ds.Modality = DCMEDIA_GLB_MODALITY
		ds.EncapsulatedDocumentLength = len(content.glb)
		return ds

	def serialize(self):
		'''	The encoded instance as a part-10 file
		'''
		stream = BytesIO()
		self.encode().save_as(stream, enforce_file_format=True)
		stream.seek(0)
		return stream

	def upload(self, pacs=None, **kwargs):
		'''	Send the instance to the server. Each call sends the same instance, so a call after a failure is a
			retry.

			@input pacs (default=the server of the parent): server with `upload_image`
			@input kwargs: passed to `upload_image`
			@returns requests.Response: the reply of the server
			@raises ClientOperationError (from `upload_image`) when the server refuses the instance after its
				retries; the error of `requests` (e.g. ConnectionError, ReadTimeout) when no reply arrives;
				ValueError without a server
		'''
		pacs = pacs or getattr(self.parent, 'pacs', None)
		if pacs is None:
			raise ValueError('No server to upload the GLB series to')

		response = pacs.upload_image(self.serialize(), **kwargs)
		logger.info('GLB series %s ("%s"): stored' % (self.series_uid, self.content.content_description))
		return response
