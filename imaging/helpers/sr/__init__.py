'''	Report models that write and read Sonador DICOM-SR documents.

	A DICOM-SR (Structured Report) document is a tree of coded content items rather than pixels. In
	Sonador it carries findings (qualitative annotations such as Series Tags) and measurements
	(quantitative annotations), and it names the DICOM instances they were made on as evidence. One
	document can cover several series and many instances of a study.

	The report models (`SonadorBaseSR`, `SonadorComprehensiveSR3D`, `SonadorImagingMeasurementReport`)
	hold the local data model of a document (`sonador.apisettings.base.sr`: findings, measurements,
	report groups, reference frames) together with the document-level state a round trip needs: the
	parsed document, the root template, the observers, the preserved root items and the diagnostics.
	The frame graph of a report, its conversion, representability and writer policy are in `.frames`.

	Entry points:
	* `SonadorBaseSR.from_sr(document)` builds the model of one document given as a file, bytes, a
		dataset or an imaging server instance.
	* `SonadorBaseSR.parse(documents)` parses one or more documents, or an imaging server series or
		instance, and returns a `DcmSRSeries` whose instances carry the models.
	* `create_sr()` encodes the model as a DICOM-SR document (highdicom) with the equipment profile
		and Device Observer of the class. Every document written is a Comprehensive 3D SR with the
		per-item properties nested under their item; Enhanced SR and Comprehensive SR documents are
		read, and a re-save of one is written as Comprehensive 3D SR (an Enhanced SR parent with the
		`info` diagnostic `document-class-upgraded`). A re-save names the parsed document as its
		predecessor.

	The documents follow the Sonador-SR 0.3 exchange profile shared with the Sonador Viewer, which is
	specified in oak-tree/medical-imaging/sonador-client#36. The coded concepts and the per-finding
	encoder and parser are in `sonador.apisettings.sr.seriestag`; the document reader is in `.parse`.
'''
import os, functools, abc, json, datetime, itertools, copy, logging
from collections import OrderedDict
from typing import Optional, Sequence, Union

from pydicom.sequence import Sequence as DcmSequence
from pydicom.dataset import Dataset as DcmDataset
from pydicom.uid import generate_uid
from pydicom.sr.codedict import codes as dcmcodes

from highdicom.sr import Comprehensive3DSR, EnhancedSR, ComprehensiveSR, MeasurementReport as SRMeasurementReport
from highdicom.sr.templates import TrackingIdentifier
from highdicom.sr.value_types import ContainerContentItem, ContentSequence
from highdicom.sr.enum import RelationshipTypeValues

from client.errors import ConfigurationError
from client.utils.object import pick, omit

from ....apisettings.base import LandmarkSet, LandmarkSetGroup, RawReportGroup
from ....apisettings.base.sr.findings import _DisplayAttributesMixin
from ....apisettings.base import DCM_MULTIFRAME_SOP_CLASSES
from ....apisettings.sr.landmarks import srdoc_legacy_landmark_sets, check_landmark_identities, note_duplicate_identities
from ....apisettings.base import ImageTransformMatrix, ImageTransformMatrixCollection, \
	ImageCoord, ImageCoordCollection, Finding, FindingCollection, Measurement, MeasurementCollection, ArrowAnnotation, \
	ReportGroup, VolumePointCollectionGroup, ReportMetaGroup, ReportGroupCollection, ImageReference, \
	SONADOR_SR, SONADOR_MANUFACTURER, SONADOR_IO, sonador_software_version, DCMTS_SERIES, \
	DCMHEADER_SERIES_DESCRIPTION, DCMHEADER_SERIES_NUMBER, DCMHEADER_REGISTRATION_SEQUENCE, \
	DCMHEADER_MANUFACTER_MODEL_NAME, DCMHEADER_SOFTWARE_VERSIONS, DCMHEADER_SOP_CLASS_UID, DCMHEADER_SOP_INSTANCE_UID, \
	DCMHEADER_SERIES_INSTANCE_UID, DCMHEADER_STUDY_INSTANCE_UID, DCMHEADER_TIMEPOINT_MIRROR, Timepoint
from ....apisettings.sr import srcontent_is_named, DCMSR_PERSON_OBSERVER_NAME
from ....apisettings.sr import dcm_encode_reference_frame_transform_matrix, srencode_observation_context, \
	DCMSR_SONADOR_DATA_REPORT, sr_diagnostic, SRDiagnostic, SRDiagnosticError, srcontent_extra_items, \
	srcontent_is_by_reference, srcontent_holds_by_reference, SR_DIAGNOSTIC_INFO, SR_DIAGNOSTIC_WARNING, SR_DIAGNOSTIC_ERROR, \
	SR_CONDITION_DOCUMENT_CLASS_UPGRADED, SR_CONDITION_BY_REFERENCE_ITEM, SR_CONDITION_EMPTY_REPORT_CONTENT, _placeholder_num_values, \
	_placeholder_code_values
from ....apisettings.sr.seriestag import DCMSR_SUPPORTED_TEMPLATE_IDS, SONADOR_SR_TEMPLATE_ID, DCMR_TEMPLATE_ID, \
	mapping_resource_for_template, DCMSR_LAYOUT_NESTED, DCMSR_SOP_CLASS_ENHANCED, srcontent_strip_unnamed, srencode_image_reference, \
	srencode_display_items
from ....serialization import ISO8601_DATETIME_FORMAT, DATETIME_FORMAT3, sonador_encode2str
from ...orthanc import ImagingSeries
from ...orthanc.base import ImagingResourceBaseCollection
from ...orthanc.sr import DcmSRSeries, DcmSRInstance

from ..headers import dcm_header_value
from ..timepoint import dcm_set_timepoint, dcm_copy_foreign_items
from .encoding import SonadorSRMeasurementReport
from .frames import SRFrameMixin
from .parse import srdoc_parse, srdoc_read, srdoc_document_class, srdoc_sop_class, srdoc_evidence_headers, srdoc_synthetic_evidence, srdoc_set_study, \
	srdoc_predecessor_items, srdoc_predecessors, SRPredecessor, SRParsedDocument, DCMSR_WRITER_CLASSES
from ....dcmcompat import require_oaktree_highdicom

# The SR document templates below pass `record_instances`, which only exists in the Oak-Tree
# highdicom fork. Fail at import, with an actionable message, rather than inside document creation.
require_oaktree_highdicom()

logger = logging.getLogger(__name__)


# Headers the writing program regenerates on every save: not carried through from a parsed document
DCMSR_HEADERS_REGENERATED = frozenset((
	'SOPInstanceUID', 'SOPClassUID', 'InstanceCreationDate', 'InstanceCreationTime', 'InstanceCreatorUID',
	'ContentDate', 'ContentTime', 'SeriesDate', 'SeriesTime', 'Manufacturer', 'ManufacturerModelName',
	'SoftwareVersions', 'DeviceSerialNumber', 'ContentSequence', 'ConceptNameCodeSequence', 'ContentTemplateSequence',
	'ValueType', 'ContinuityOfContent', 'CurrentRequestedProcedureEvidenceSequence', 'PertinentOtherEvidenceSequence',
	'PredecessorDocumentsSequence', 'VerifyingObserverSequence', 'ReferencedRequestSequence',
	'PerformedProcedureCodeSequence', 'ReferencedPerformedProcedureStepSequence', 'Modality', 'InstanceNumber',
	'SpecificCharacterSet', 'PixelData',
))

# Sentinel: `create_sr(previous=...)` links the parsed document by default
_PARSED_PREDECESSOR = object()


def dcm_header_text(ds, name, default=None):
	'''	Header value of a dataset as text.

		@input ds (pydicom.Dataset): dataset read
		@input name (str): header keyword
		@input default (default=None): value returned when the header is absent or empty

		@returns str: the value as a string, or `default`
	'''
	from ..headers import dcm_header_value
	value = dcm_header_value(ds, name)
	return default if value is None else str(value)


# Character set written when a document holds text that is not ASCII (UTF-8), and the value
# representations whose text it governs
DCM_CHARACTER_SET_UTF8 = 'ISO_IR 192'
DCM_CHARACTER_SET_TEXT_VRS = frozenset(('SH', 'LO', 'ST', 'LT', 'UC', 'UT', 'PN'))


def srdoc_has_non_ascii_text(ds):
	'''	Whether any text value of a dataset, at any depth of its sequences, holds a character outside ASCII.
		Only the value representations the Specific Character Set governs are examined.

		@input ds (pydicom.Dataset): the document
		@returns bool
	'''
	for element in ds:
		if element.VR == 'SQ':
			if any(srdoc_has_non_ascii_text(item) for item in (element.value or [])):
				return True
			continue
		if element.VR not in DCM_CHARACTER_SET_TEXT_VRS or element.value is None or isinstance(element.value, bytes):
			continue
		values = [element.value] if isinstance(element.value, str) or element.VM <= 1 else list(element.value)
		if any(not str(value).isascii() for value in values):
			return True
	return False


def srdoc_apply_character_set(ds):
	'''	Set Specific Character Set `ISO_IR 192` (UTF-8) on a document whose text is not all ASCII
		(`srdoc_has_non_ascii_text`); a document whose text is all ASCII is left as it is.

		@input ds (pydicom.Dataset): the document, modified in place
		@returns `ds`
	'''
	if srdoc_has_non_ascii_text(ds):
		ds.SpecificCharacterSet = DCM_CHARACTER_SET_UTF8
	return ds


def _uid_text(value):
	'''	A UID value as a stripped string.

		@input value: UID as read from a property, a tag dictionary or a dataset
		@returns str, or None when the value is absent or empty
	'''
	return (str(value).strip() or None) if value is not None else None


def dcm_instance_sop_uids(instance, fetch_tags=True):
	'''	SOP Class UID and SOP Instance UID of an imaging server instance. Each UID is taken from the
		first source that holds it, and a value already found is kept:

		1. the instance's `sop_class_uid` and `sop_instance_uid` properties (the main record of an
			Orthanc instance);
		2. what is cached on the instance, at no request: its simplified tags, then its file;
		3. its simplified tags, requested once and cached on the instance, when a UID is still
			missing, neither tags nor file are cached, `fetch_tags` is true and the instance has a
			`tags` accessor;
		4. its file (`dcmfile(cache=True)`: one `file` request, cached afterwards) when a UID is
			still missing and no file is cached.

		A tag request that fails is logged and the file is read instead. Tags already cached that
		lack a UID lead to the file without a tag request. A UID that no source holds is an error:
		the reference would otherwise drop the series from the evidence or record an empty value.

		@input instance (DcmInstance, or any object with `sop_class_uid`, `sop_instance_uid` and
			`dcmfile`): the instance
		@input fetch_tags (bool, default=True): request the simplified tags when nothing cached
			holds a UID. False for a caller that downloads the file anyway (full evidence), so the
			file is the only request.

		@returns tuple (str, str): the SOP Class UID and the SOP Instance UID
		@raises ValueError when the SOP Class UID or the SOP Instance UID is still missing after the file
	'''
	sop_class = _uid_text(getattr(instance, 'sop_class_uid', None))
	sop_instance = _uid_text(getattr(instance, 'sop_instance_uid', None))

	def complete(source):
		return (sop_class or _uid_text(dcm_header_value(source, DCMHEADER_SOP_CLASS_UID)),
			sop_instance or _uid_text(dcm_header_value(source, DCMHEADER_SOP_INSTANCE_UID)))

	cached = getattr(instance, '__dict__', {})
	for source in (cached.get('_tags'), cached.get('_dcmfile')):
		if source is not None and not (sop_class and sop_instance):
			sop_class, sop_instance = complete(source)
	if sop_class and sop_instance:
		return sop_class, sop_instance

	if fetch_tags and cached.get('_tags') is None and cached.get('_dcmfile') is None \
			and getattr(type(instance), 'tags', None) is not None:
		try:
			sop_class, sop_instance = complete(instance.tags)
		except Exception as err:
			# The file carries both UIDs, so a failed tag read costs the download and nothing more
			logger.warning('Unable to load the simplified tags of instance %s (%s); reading the instance file',
				getattr(instance, 'pk', None), err)
		if sop_class and sop_instance:
			return sop_class, sop_instance

	sop_class, sop_instance = complete(instance.dcmfile(cache=True))
	missing = [name for name, value in (('SOP Class UID', sop_class), ('SOP Instance UID', sop_instance)) if not value]
	if missing:
		raise ValueError('Instance %s has no %s in its record, its simplified tags or its file; '
			'it cannot be referenced as evidence' % (getattr(instance, 'pk', None), ' or '.join(missing)))
	return sop_class, sop_instance


class SonadorBaseSR(_DisplayAttributesMixin, metaclass=abc.ABCMeta):
	'''	Base class of the report models: the local data model of a DICOM-SR document together with
		the document-level state needed to read it and write it again.

		@attr supported_templates (tuple of str): root template identifiers the class parses
		@attr dcmsr_template_id (str): root template identifier written for new documents
		@attr diagnostics (list of SRDiagnostic): conditions met while parsing or writing
		@attr parsed (SRParsedDocument or None): result of the document reader when the model was built
			from a document (`from_sr`); None for a model built in Python
		@attr template_id, mapping_resource (str): root template of the document the model writes:
			the parsed document's on a re-save, the class default otherwise
		@attr dcmsr_document_template (highdicom SR class): document class written: Comprehensive 3D SR,
			on a re-save of any parent class as well (`DCMSR_WRITER_CLASSES`)
		@attr person_observer (str or None): Person Observer Name written at the root: the parsed
			document's name on a re-save, the caller's otherwise
		@attr extra_items (tuple of pydicom.Dataset): root-level content items preserved from the parsed
			document and re-emitted after the TID 1500 items
		@attr timepoint (Timepoint or None): timepoint the document is written with: the parsed document's
			on a re-save, the caller's otherwise; None writes no timepoint. It can be assigned before `create_sr`.
		@attr display (DisplayAttributes or None): display attributes of the document as a whole: the parsed document's
			on a re-save, the caller's otherwise. Its display hint `hidden` recommends that everything in the document
			is left out when it is first opened; it is not copied to the content, and no accessor leaves content out
			for it. Assigned as an instance or in a form `DisplayAttributes.from_color` accepts.
	'''
	dcmsr_report_template = None
	dcmsr_document_template = None
	dcmsr_document_manufacturer = SONADOR_SR
	dcmsr_document_model_name = None
	dcmsr_document_software_version = None
	dcmsr_template_id = SONADOR_SR_TEMPLATE_ID
	supported_templates = DCMSR_SUPPORTED_TEMPLATE_IDS
	report_procedure = None

	def __init__(self, sonador_ref_series=None, sonador_series=None, dcm_evidence=None,
			observation_uid=None, report_procedure=None, parsed=None, **kwargs):
		'''	Initialize the SR model

			@input sonador_ref_series (sonador.imaging.orthanc.ImagingSeries, or a list, tuple or
				imaging server collection of ImagingSeriesCoreResource objects; any other container is
				rejected with TypeError): imaging series associated with the DICOM-SR
				report. IMPORTANT: for existing DICOM-SR resources (where sonador_series is provided)
				the reference series will be populated dynamically. For new series instances,
				the reference series (or multiple reference series) will be used in the creation
				of the DICOM-SR report.
			@input sonador_series (sonador.imaging.orthanc.DcmSRSeries, default=None):
				DcmSRSeries associated with the report content. When provided in the
				constructor, the SR model class can be used to retrieve and parse SR data
				stored in Sonador/Orthanc to local SR data object.
			@input parsed (SRParsedDocument, default=None): result of the document reader when the
				model is built from a document (see `from_sr`). It carries the root template, the
				observers, the preserved items, the evidence and the diagnostics of that document.

			@input dcmsr_report_template (highdicom.sr.Template): template instance to be used
				for rendering the report section of the document.
			@input dcmsr_document_template (highdicom.sr._SR subclass): template
				to be used for rending the DICOM-SR document container.
			@input template_id (str, default=the parsed document's, else the class default): root template
				identifier written
			@input person_observer (str, default=the parsed document's name): Person Observer Name written
				at the root
			@input timepoint (Timepoint, default=the parsed document's): timepoint the document is written with
			@input display (DisplayAttributes or dict, default=the parsed document's): display attributes of the document.
				To save a parsed document without its own, assign `display = None`

			@input observation_context_uid (str, default=new UID per document): Device Observer UID
			@input observation_context_device_name (str, default=class profile): Device Observer Name
			@input observation_context_manufacturer (str, default=class profile): Device Observer Manufacturer
			@input observation_context_model (str, default=class profile): Device Observer Model Name
			@input observation_context_serial_number (str, default=None): device serial number
			@input observation_context_device_role (highdicom.CodedConcept, default=None): device role
			@input observation_context_device_location (highdicom.CodedConcept, default=None): device location
		'''
		self.parsed = parsed
		self.diagnostics = list(parsed.diagnostics) if parsed is not None else list(kwargs.pop('diagnostics', None) or [])

		self.series = sonador_series
		self.ref_series = sonador_ref_series
		self._evidence = dcm_evidence
		self.record_instances = kwargs.get('record_instances', True)

		# DICOM-SR templates (report and document)
		self.dcmsr_report_template = kwargs.get('dcmsr_report_template', self.dcmsr_report_template)
		self.dcmsr_document_manufacturer = kwargs.get('dcmsr_document_manufacturer', self.dcmsr_document_manufacturer)
		self.dcmsr_document_template = kwargs.get('dcmsr_document_template') \
			or (srdoc_document_class(parsed.dataset) if parsed is not None else None) or self.dcmsr_document_template
		self.template_id = kwargs.get('template_id') or (parsed.template_id if parsed is not None else None) or self.dcmsr_template_id
		self.mapping_resource = kwargs.get('mapping_resource') \
			or (parsed.mapping_resource if (parsed is not None and parsed.template_id == self.template_id) else None) \
			or mapping_resource_for_template(self.template_id)
		self.person_observer = kwargs.get('person_observer', parsed.person_observer if parsed is not None else None)
		self.extra_items = tuple(kwargs.get('extra_items', parsed.extra_items if parsed is not None else ()) or ())
		self.timepoint = kwargs.get('timepoint', parsed.timepoint if parsed is not None else None)
		self._timepoint_mirror = None
		self.display = kwargs.get('display', parsed.display if parsed is not None else None)

		procedures = report_procedure or (parsed.procedures if parsed is not None else None) or self.report_procedure
		if isinstance(procedures, (list, tuple)) and len(procedures) == 1:
			procedures = procedures[0]
		self.report_procedure = procedures or None

		# Observation context UID
		self._observation_context = kwargs.get('observeration_context')
		self.observation_context_uid = observation_uid
		self.observation_context_device_name = kwargs.get('observation_context_device_name') \
			or getattr(self, 'observation_context_device_name', None)
		self.observation_context_manufacturer = kwargs.get('observation_context_manufacturer') \
			or getattr(self, 'observation_context_manufacturer', None)
		self.observation_context_model = kwargs.get('observation_context_model') \
			or getattr(self, 'observation_context_model', None)
		self.observation_context_serial_number = kwargs.get('observation_context_serial_number') \
			or getattr(self, 'observation_context_serial_number', None)
		self.observation_context_device_role = kwargs.get('observation_context_device_role') \
			or getattr(self, 'observation_context_device_role', None)
		self.observation_context_device_location = kwargs.get('observation_context_device_location') \
			or getattr(self, 'observation_context_device_location', None)

		self._sr = None

		if not self.dcmsr_report_template:
			raise ConfigurationError(
				'Unable to initialize Sonador DICOM-SR model %s. No report template specified.' % type(self))
		if not self.dcmsr_document_template:
			raise ConfigurationError(
				'Unable to initialize Sonador DICOM-SR model %s. No document template specified.' % type(self))
		if not self.report_procedure and parsed is None:
			raise ConfigurationError(
				'Unable to initialize Sonador DICOM-SR model %s. No "report_procedure" code or sequence provided.' % type(self))

	# ---- read ----

	@classmethod
	def from_sr(cls, dcmsr, strict=False, diagnostics=None, **kwargs):
		'''	Build the report model of one DICOM-SR document. The reader accepts the nested, flat and
			legacy layouts and records every repair as a diagnostic; see `sonador.imaging.helpers.sr.parse`.

			@input dcmsr (pydicom.Dataset, highdicom SR object, bytes, file-like object, path or
				DcmSRInstance): the document. An imaging server instance is read through its cached
				file (one `file` request when the file is not cached yet).
			@input strict (bool, default=False): raise SRDiagnosticError on the first `warning` or `error`
				diagnostic
			@input diagnostics (list, default=new list): list the diagnostics are appended to
			@input kwargs: constructor arguments of `cls`, and `calibrations` (mapping of
				`ImageFrameGeometry`, see `sonador.imaging.helpers.sr.parse.srdoc_parse`)

			@returns `cls` instance: the model, with `parsed`, `diagnostics`, `groups`, `report_title`,
				`report_procedure`, `person_observer`, `template_id`, `display` and `extra_items` populated
		'''
		return srdoc_parse(dcmsr, cls, strict=strict, diagnostics=diagnostics, **kwargs)

	@classmethod
	def _from_parsed(cls, parsed, **kwargs):
		'''	Model instance for the result of the document reader. Subclasses add their own data.

			@input parsed (SRParsedDocument): result of the document reader
			@returns `cls` instance
		'''
		return cls(parsed=parsed, **kwargs)

	@classmethod
	def parse(cls, dcmsr, server=None, strict=False, **kwargs):
		'''	Parse one or more DICOM-SR documents into a `DcmSRSeries`. Each `DcmSRInstance` of its
			`instances_collection` carries `report` (the parsed model, an instance of `cls`), `highdicom`
			(the highdicom object the model was parsed from) and `diagnostics`.

			@input dcmsr: one document (pydicom.Dataset, highdicom SR object, bytes, file-like object or
				path), a list or tuple of documents of one series (any other container is treated as one
				document and rejected by the reader), or an imaging server `DcmSRSeries` or
				`DcmSRInstance`, whose instances are parsed in place from their cached files
			@input server (SonadorServer, default=None): connection the series built for local documents
				is bound to; None for files
			@input strict (bool, default=False): raise SRDiagnosticError on the first `warning` or `error`
				diagnostic
			@input kwargs: constructor arguments of `cls`

			@returns sonador.imaging.orthanc.sr.DcmSRSeries: the series the documents belong to, with every
				instance parsed
		'''
		from ...orthanc.sr import dcmsr_local_series
		if isinstance(dcmsr, DcmSRSeries):
			series = dcmsr
		elif isinstance(dcmsr, DcmSRInstance):
			series = dcmsr.parent
		else:
			documents = list(dcmsr) if isinstance(dcmsr, (list, tuple)) else [dcmsr]
			series = dcmsr_local_series([srdoc_read(d) for d in documents], server=server)

		for instance in series.instances_collection:
			instance.parse(report_class=cls, strict=strict, **kwargs)
		return series

	# ---- write ----

	@abc.abstractmethod
	def create_sr(self):
		'''	Create an SR document from the data associated with the model using the document template

			@returns highdicom SR document (the class of the report model; Comprehensive3DSR for the
				Sonador report models)
		'''

	@abc.abstractmethod
	def create_report_sr(self):
		'''	Create the SR report from the data associated with the model using the report template

			@returns highdicom.sr.templates.Template: the report content, a sequence holding the root
				CONTAINER item
		'''

	def dcmsr_series_headers(self, srdoc, ts:datetime.datetime, description=None, **kwargs):
		'''	Add identifying headers to the SR document: series date and time, Series Description, the
			equipment profile of the class (Manufacturer Model Name and Software Versions) and, on a
			re-save, the headers carried through from the parsed document (`_carry_headers`) and the items of
			its Referenced Performed Procedure Step Sequence that are not timepoint items. The model's timepoint
			is written last (`sonador.imaging.helpers.timepoint`).

			@input srdoc (highdicom SR document): document the headers are set on
			@input ts (datetime.datetime): series date and time
			@input description (str, default=the parsed document's Series Description): Series Description

			@returns highdicom SR document: `srdoc`
		'''
		setattr(srdoc, DCMTS_SERIES.date_tag, ts.date())
		setattr(srdoc, DCMTS_SERIES.time_tag, ts.time())

		if description is None and self.parsed is not None:
			description = dcm_header_text(self.parsed.dataset, DCMHEADER_SERIES_DESCRIPTION)
		if description:
			setattr(srdoc, DCMHEADER_SERIES_DESCRIPTION, description)

		# Equipment profile: class attributes, overridden per call through the constructor
		if self.dcmsr_document_model_name:
			setattr(srdoc, DCMHEADER_MANUFACTER_MODEL_NAME, self.dcmsr_document_model_name)
			setattr(srdoc, DCMHEADER_SOFTWARE_VERSIONS, self.dcmsr_document_software_version or sonador_software_version())

		if self.parsed is not None:
			self._carry_headers(srdoc, self.parsed.dataset)
			dcm_copy_foreign_items(self.parsed.dataset, srdoc)

		# Timepoint: a value read from the parsed document is written back as read, with the series-level
		# attributes the document held; any other value is checked, and its copy is written when the document
		# holds none of the four attributes, or always when the caller owns them (`timepoint_mirror`)
		if self.timepoint is not None:
			unchanged = self._timepoint_unchanged()
			if self._timepoint_mirror is True:
				mirror = True
			else:
				mirror = False if unchanged else None
			dcm_set_timepoint(srdoc, self.timepoint, mirror=mirror, validate=not unchanged)

		return srdoc

	def _timepoint_unchanged(self):
		'''	Whether the model's timepoint is the one read from the parsed document, equal in every field.

			@returns bool: False for a model that was not built from a document, or whose document had none
		'''
		return self.parsed is not None and self.parsed.timepoint is not None and self.timepoint == self.parsed.timepoint

	def _check_timepoint(self, dcmsr_series_uid=None):
		'''	Check the model's timepoint before a document is built. A value that is not the parsed document's is
			checked (`Timepoint.validate`). In the destination series an established timepoint is neither changed
			nor cleared; assigning one where the series has none is allowed, and so is any timepoint, or none, in
			a series the model neither was read from nor is bound to.

			The destination is `dcmsr_series_uid`, else the parsed document's series, else the bound series. Its
			established timepoint is the series' own when the model is bound to it: the timepoint of its current
			document, which a newer revision than the parsed one may have set. A model built from a document reads
			it from what is cached, with no request, and falls back to the parsed document's timepoint when the
			series cannot be read that way; a model that was not built from a document asks the series
			(`DcmSRSeries.get_timepoint`).

			@input dcmsr_series_uid (str, default=None): Series Instance UID given to `create_sr`

			@raises ValueError for a value that is not a Timepoint, a value `validate` refuses, or a change or
				removal of the timepoint of the destination series
		'''
		timepoint = self.timepoint
		if timepoint is not None:
			if not isinstance(timepoint, Timepoint):
				raise ValueError('`timepoint` must be a Timepoint, not %s' % type(timepoint).__name__)
			if not self._timepoint_unchanged():
				timepoint.validate()

		destination = dcmsr_series_uid or self.series_instance_uid
		if not destination:
			return
		destination = str(destination)

		# The series' current membership, when the model is bound to the destination
		known, established = False, None
		if self.series is not None and str(getattr(self.series, 'series_uid', None)) == destination:
			if self.parsed is None:
				if hasattr(self.series, 'get_timepoint'):
					known, established = True, self.series.get_timepoint()
			elif hasattr(self.series, '_cached_timepoint'):
				known, established = self.series._cached_timepoint()
		# Else the document the model was read from, when the destination is its series
		if not known and self.parsed is not None \
				and destination == dcm_header_text(self.parsed.dataset, DCMHEADER_SERIES_INSTANCE_UID):
			established = self.parsed.timepoint

		if established is None:
			return
		if timepoint is None:
			raise ValueError('SR series %s belongs to timepoint %s; a timepoint is not cleared in its series. '
				'Write to another series (`dcmsr_series_uid`) instead.' % (destination, established.uid))
		if timepoint.uid != established.uid:
			raise ValueError('SR series %s belongs to timepoint %s; it cannot be written with timepoint %s. '
				'Another timepoint means another series (`dcmsr_series_uid`).' % (destination, established.uid, timepoint.uid))

	def _carry_headers(self, srdoc, parsed):
		'''	Copy to the new document the top-level headers of the parsed document that the new document
			does not set and the writing program does not regenerate (`DCMSR_HEADERS_REGENERATED`):
			unknown public tags, private tags and flags such as Content Qualification, verbatim.

			@input srdoc (highdicom SR document): document written
			@input parsed (pydicom.Dataset): document the model was built from

			@returns highdicom SR document: `srdoc`
		'''
		for elem in parsed:
			# Command set and file meta groups, and group length elements, never belong in the data set
			# (dcmjs-written documents may carry file meta values in group 0000)
			if elem.tag.group < 0x0008 or elem.tag.element == 0x0000 or elem.tag in srdoc:
				continue
			if elem.keyword in DCMSR_HEADERS_REGENERATED:
				continue
			# The series-level copy of a timepoint the caller owns is written from the model's timepoint
			if self._timepoint_mirror is True and elem.keyword in DCMHEADER_TIMEPOINT_MIRROR:
				continue
			srdoc[elem.tag] = copy.deepcopy(elem)
		return srdoc

	@property
	@abc.abstractmethod
	def evidence(self):
		'''	DICOM dataset to be evidenced in the intance.
		'''
	@property
	@abc.abstractmethod
	def sr(self):
		'''	SR report instance. For existing Sonador series, pulls the DICOM-SR instance from Sonador/Orthanc.
			For new reports, creates a cached copy of the report by calling create_sr method for the class.
		'''

	def observation_context(self, person_observer=None, device_observer_uid=None, **kwargs):
		'''	Create the DICOM-SR observation context: the Person Observer (the caller's, or the parsed
			document's on a re-save) followed by the Device Observer of the class profile.

			@input person_observer (str, default=self.person_observer): Person Observer Name; an empty
				string omits the item
			@input device_observer_uid (str, default=new UID): Device Observer UID
			@input kwargs: Device Observer attributes (`observation_context_*`), overriding the class profile

			@returns highdicom.sr.templates.ObservationContext
		'''
		_kwargs = {
			'device_name': kwargs.get('observation_context_device_name') or self.observation_context_device_name,
			'manufacturer_name': kwargs.get('observation_context_manufacturer') or self.observation_context_manufacturer,
			'model_name': kwargs.get('observation_context_model') or self.observation_context_model,
			'serial_number': kwargs.get('observation_context_serial_number') or self.observation_context_serial_number,
			'role_in_procedure': kwargs.get('observation_context_device_role') or self.observation_context_device_role,
		}
		_kwargs.update(omit(kwargs, [k for k in kwargs.keys() if 'observation_context' in k]))

		if person_observer is None:
			person_observer = self.person_observer

		context = srencode_observation_context(
			context_uuid=device_observer_uid or self.observation_context_uid, person_name=person_observer or None, **_kwargs)

		# Items a subclass adds to the person observer, right after the Person Observer Name
		index = next((i + 1 for i, item in enumerate(context)
			if srcontent_is_named(item, DCMSR_PERSON_OBSERVER_NAME) and str(getattr(item, 'ValueType', '')) == 'PNAME'), None)
		if index is not None:
			for offset, item in enumerate(self.person_observer_items(str(context[index - 1].PersonName)) or ()):
				context.insert(index + offset, item)

		return context

	def person_observer_items(self, person_observer):
		'''	Content items that describe the person observer beyond the name, written right after the Person
			Observer Name of the observation context: a login name or an organization, for example (PS3.16
			TID 1003). The base report writes none; a subclass returns the items of its application. Not called
			when no Person Observer Name is written.

			@input person_observer (str): the Person Observer Name written

			@returns list of highdicom content items
		'''
		return []

	@property
	def series(self):
		return self._series

	@series.setter
	def series(self, val):
		if val is not None and not isinstance(val, DcmSRSeries):
			raise TypeError('Sonador series reference must be a DcmSRSeries instance or None')

		self._series = val

	@property
	def ref_series(self):
		'''	Reference series of the report: the imaging series the findings and measurements apply to.
			For a model bound to an imaging server series, the series its documents reference, resolved
			from the parent study's cached series collection on first access.

			@returns
				- None when the report has no reference series
				- ImagingSeries for one reference series
				- list of ImagingSeries for several
		'''
		# Dynamically populate reference series
		if self._ref_series is None and self.series is not None and getattr(self.series, 'pacs', None) is not None:
			self.ref_series = list(self.series.reference_series_collection)

		return self._ref_series

	@ref_series.setter
	def ref_series(self, val):
		if val and not isinstance(val, (tuple, list, ImagingSeries, ImagingResourceBaseCollection)):
			raise TypeError('Invalid DICOM-SR reference series. Must be None, tuple, list, or ImagingSeries instance.')

		# Unpack reference series tuple/list
		if isinstance(val, (tuple, list, ImagingResourceBaseCollection)):
			val = list(val)

			# Set reference series according to what is linked against it.
			# * None for no links.
			# * ImagingSeries intance for one link.
			# * Iterable of ImagingSeries for more than one link.
			if len(val) == 0: self._ref_series = None
			elif len(val) == 1: self._ref_series = val[0]
			elif len(val) > 1: self._ref_series = val

		# Single value (ImagingSeries or None)
		elif val is None or isinstance(val, ImagingSeries):
			self._ref_series = val

		# Unsupported value
		else:
			raise TypeError('Unsupported DICOM-SR reference series. Type: "%s"' % type(val))

	@property
	def ref_series_list(self):
		'''	Reference series of the report as a list.

			@returns list of ImagingSeries: empty when the report has none
		'''
		ref = self.ref_series
		if ref is None:
			return []
		return list(ref) if isinstance(ref, (list, tuple)) else [ref]

	# ---- parsed document headers ----

	@property
	def parsed_dataset(self):
		'''	Document the model was built from.

			@returns pydicom.Dataset, or None for a model built in Python
		'''
		return self.parsed.dataset if self.parsed is not None else None

	@property
	def series_instance_uid(self):
		'''	Series Instance UID of the SR series the model writes to: the parsed document's (a re-save
			adds an instance to the same series), else that of the series the model is bound to.

			@returns str, or None for a model with neither
		'''
		if self.parsed is not None:
			return dcm_header_text(self.parsed.dataset, DCMHEADER_SERIES_INSTANCE_UID)
		if self.series is not None:
			return self.series.series_uid
		return None

	@property
	def sop_instance_uid(self):
		'''	SOP Instance UID of the parsed document.

			@returns str, or None for a model built in Python
		'''
		return dcm_header_text(self.parsed.dataset, DCMHEADER_SOP_INSTANCE_UID) if self.parsed is not None else None

	@property
	def predecessors(self):
		'''	Instances the next document written from the model names in its Predecessor Documents
			Sequence: the parsed document's own predecessors followed by the parsed document itself.

			@returns list of SRPredecessor: empty for a model built in Python
		'''
		if self.parsed is None:
			return []
		ds = self.parsed.dataset
		own = SRPredecessor(dcm_header_text(ds, DCMHEADER_STUDY_INSTANCE_UID), dcm_header_text(ds, DCMHEADER_SERIES_INSTANCE_UID),
			dcm_header_text(ds, DCMHEADER_SOP_CLASS_UID), dcm_header_text(ds, DCMHEADER_SOP_INSTANCE_UID))
		return list(self.parsed.predecessors) + [own]

	def has_by_reference_items(self):
		'''	Whether the model holds a preserved by-reference content item (Referenced Content Item
			Identifier) anywhere: at the root, in a group, under a finding or in its display attributes,
			at any depth of a preserved subtree. Such a model is never rewritten (`create_sr` raises).

			@returns bool
		'''
		return any(srcontent_holds_by_reference(item) for item in self._all_extra_items())

	def _all_extra_items(self):
		'''	Every preserved content item the model holds: the root items, then those of each group, of
			each finding and measurement, of the display containers of those and of the document, and the
			other NUM items of each measurement.

			@returns iterator of pydicom.Dataset
		'''
		yield from self.extra_items
		if self.display is not None:
			yield from self.display.preserved_items
		for lset in getattr(self, '_landmark_sets', None) or []:
			parsed = lset._parsed or {}
			if parsed.get('raw') is not None:
				yield parsed['raw']
			for owner in itertools.chain((lset,), lset.landmarks):
				yield from owner.extra_items
				if owner.display is not None:
					yield from owner.display.preserved_items
		for group in getattr(self, 'groups', None) or []:
			yield from getattr(group, 'extra_items', ())
			for item in itertools.chain(getattr(group, 'findings', None) or [], getattr(group, 'measurements', None) or []):
				yield from getattr(item, 'extra_items', ())
				for entry in getattr(item, 'values', {}).values():
					if entry.item is not None:
						yield entry.item
				display = getattr(item, 'display', None)
				if display is not None:
					yield from display.preserved_items


class SonadorComprehensiveSR3D(SRFrameMixin, SonadorBaseSR):
	'''	Report model for writing and reading measurements, findings and other structured data to and
		from DICOM-SR documents.

		A new document is a Comprehensive 3D SR with the Sonador root template (`Sonador-SR.1500`,
		mapping resource `Sonador-SR`). A model built from a document (`from_sr`) re-saves with the
		parsed document's template as Comprehensive 3D SR with the nested per-item layout, whatever
		the parent's class: an Enhanced SR parent is upgraded with the `info` diagnostic
		`document-class-upgraded`, a Comprehensive SR parent without one. Enhanced SR is not written.

		A patient-domain measurement with a `series_uid` is written with
		`Sonador-Measurement.Source-Series`, and the first instance of that series is recorded in the
		evidence (`source_series_references`).

		Equipment profile and Device Observer: Manufacturer `Sonador`, model name `Sonador-IO`,
		software version the installed client version (`dev` from a source checkout), mirrored by a
		Device Observer context item. A Person Observer comes from the caller or, on a re-save, from
		the parsed document. The profile is held in class attributes, inherited by subclasses and
		overridden per call through the constructor arguments.

		@property frames (FrameGraph): the report's reference frames and their rigid edges: imaging-backed frames from
			the references (cached, no request), the frames, edges and declarations of the parsed document, the
			caller's application frames and edges (`frames.add_frame`, `frames.add_edge`). See
			`sonador.imaging.helpers.sr.frames` and `sonador.apisettings.sr.frames`.
		@property reference_frames (ImageTransformMatrixCollection): transform matrices the caller declares as
			application frames: each becomes a frame named by its comment (or `source_frame`) with an edge to its
			`target_frame`, else to the primary.
		@property measurements (MeasurementCollection): measurements for the report. One with a group
			identity (a typed measurement) is written as its own TID 1501 measurement group; the others
			go to the primary group.
		@property findings (FindingCollection): primary findings collection for the report. A Series
			Tag finding is written as its own TID 1501 measurement group; the other findings go to the
			primary group.
		@property groups (ReportGroupCollection): secondary report groups that contain their own set
			of measurements and qualitative findings. For a model built from a document, the parsed
			groups, re-emitted as they were read.
	'''
	report_title = DCMSR_SONADOR_DATA_REPORT
	dcmsr_report_template = SonadorSRMeasurementReport
	dcmsr_document_template = Comprehensive3DSR

	# Equipment profile and Device Observer
	dcmsr_document_manufacturer = SONADOR_MANUFACTURER
	dcmsr_document_model_name = SONADOR_IO
	dcmsr_document_software_version = None			# `sonador_software_version()` at write time
	observation_context_device_name = SONADOR_IO
	observation_context_manufacturer = SONADOR_MANUFACTURER
	observation_context_model = SONADOR_IO

	primary_group_identifier = DCMSR_SONADOR_DATA_REPORT.value

	def __init__(self, reference_frames:Union[Sequence[ImageTransformMatrix],ImageTransformMatrixCollection]=None,
			points:Union[Sequence[ImageCoord],ImageCoordCollection]=None,
			measurements:Union[Sequence[Measurement],MeasurementCollection]=None,
			findings:Union[Sequence[Finding],FindingCollection]=None,
			groups:Union[Sequence[ReportGroup],ReportGroupCollection]=None,
			**kwargs):
		'''	Initialize comprehensive SR instance

			@input reference_frames (iterable of ImageTransformMatrix): transform matrices (representing DICOM
				reference frames) associated with the report. Added to the `RegistrationSequence` DICOM header
				of the encoded SR document. Refer to:
				https://dicom.nema.org/medical/Dicom/2016c/output/chtml/part03/sect_C.20.2.html
			@input measurements (iterable of Measurement): measurements of the report; a typed measurement
				is written as its own measurement group, the others to the primary group
			@input findings (iterable of Finding): findings of the report; a Series Tag finding
				(`Finding.series_tag`) is written as its own measurement group
			@input groups (iterable of ReportGroup, default=the parsed document's groups): report groups,
				written as given
			@input primary_frame_uid (str, default=the persisted primary, else the single imaging frame): primary
				imaging frame for this session; must be a referenced imaging frame
			@input imaging_frames (mapping `{series_uid: frame_uid}` or iterable of frame UIDs, default=None): Frame of
				Reference UIDs of the referenced imaging series, for references whose cached records do not carry them
		'''
		# Report components
		parsed = kwargs.get('parsed')
		self.report_title = kwargs.get('report_title') or (parsed.title if parsed is not None else None) or self.report_title

		# Report data
		self.reference_frames = reference_frames
		self.measurements = measurements
		self.findings = findings
		self.groups = groups if groups is not None else (parsed.groups if parsed is not None else None)

		# Primary measurement group attributes
		self.primary_group_identifier = kwargs.get('primary_group_identifier') or self.primary_group_identifier
		self.primary_group_uid = kwargs.get('primary_group_uid') \
			or getattr(self, 'primary_group_uid', None)
		self.primary_group_method = kwargs.get('primary_group_method') \
			or getattr(self, 'primary_group_method', None)
		self.primary_group_finding_sites = kwargs.get('primary_group_finding_site') \
			or getattr(self, 'primary_group_finding_site', None)
		self.primary_group_algorithm = kwargs.get('primary_group_algorithm') \
			or getattr(self, 'primary_group_algorithm', None)
		self.primary_group_finding_category = kwargs.get('primary_group_finding_category') \
			or getattr(self, 'primary_group_finding_category', None)

		# Initialize base class
		super().__init__(**omit(kwargs, ('report_title',)))

		# Landmark sets: those of the parsed groups, the document's legacy point groups, then the caller's
		self._images = kwargs.get('images')
		self._landmark_sets = []
		# Sets read from this report's document carry its token: only they (or copies of them) own its groups and its
		# historical duplicates; a set read by another report never does, whatever its content
		self._landmark_token = generate_uid()
		if parsed is not None:
			self._landmark_sets.extend(g.landmark_set for g in (self.groups or []) if isinstance(g, LandmarkSetGroup))
			self._landmark_sets.extend(srdoc_legacy_landmark_sets(self.extra_items, diagnostics=self.diagnostics,
				strict=kwargs.get('frames_strict', False)))
			for lset in self._landmark_sets:
				if lset._parsed is not None:
					lset._parsed['report_token'] = self._landmark_token
			note_duplicate_identities(self._landmark_sets, diagnostics=self.diagnostics, strict=kwargs.get('frames_strict', False))
		self._landmark_sets.extend(kwargs.get('landmarks') or [])

		# Reference frames: resolved on first use; a parsed document's at once, so that its diagnostics are recorded
		self._init_frames(**pick(kwargs, ('primary_frame_uid', 'imaging_frames', 'study_frames', 'frames_strict')))
		if parsed is not None:
			self.frames
			self._note_landmark_series(kwargs.get('frames_strict', False))

	@property
	def landmarks(self):
		'''	Landmark sets of the report: those read from the document (legacy sets included), then those the caller adds.
			Assigning a list replaces them. A landmark-set group read from the document and left out of the list is not
			written. A legacy point group is part of its Volume Measurements container: left out of the list, it stays in
			that container as read, and only an edited legacy set in the list replaces it.

			@returns list of LandmarkSet
		'''
		return list(self._landmark_sets)

	@landmarks.setter
	def landmarks(self, val):
		val = list(val or [])
		for item in val:
			if not isinstance(item, LandmarkSet):
				raise TypeError('report.landmarks holds LandmarkSet instances; got %r' % type(item))
		self._landmark_sets = val

	def _note_landmark_series(self, strict=False):
		'''	`landmark-source-series-unknown` for a parsed patient-domain set whose Source-Series is not a series the document
			references.
		'''
		from ....apisettings.sr import SR_CONDITION_LANDMARK_SOURCE_SERIES_UNKNOWN
		referenced = set(r.series_uid for r in (self.parsed.evidence or {}).values() if r.series_uid)
		for lset in self._landmark_sets:
			if lset._parsed is not None and lset.is_patient and lset.series_uid and lset.series_uid not in referenced:
				sr_diagnostic(self.diagnostics, SR_DIAGNOSTIC_WARNING, SR_CONDITION_LANDMARK_SOURCE_SERIES_UNKNOWN, 'Source-Series of the '
					'landmark set is not a series the document references; listed under the document series',
					path='group %s' % lset.tracking_uid, value=lset.series_uid, strict=strict)

	def _image_metadata(self):
		'''	What is known of the images the report's annotations reference: the cached instances of the series the report
			can resolve (`dcmsr_image_metadata`), with the caller's `images` taking precedence. Makes no request.

			@returns dict: SOP Instance UID -> ImageMetadata or (columns, rows)
		'''
		from ...orthanc.sr import dcmsr_image_metadata
		found = dcmsr_image_metadata(self._known_series().values())
		found.update(self._images or {})
		return found

	def _landmark_groups_written(self):
		'''	Groups of the sets the report writes that no parsed group stands for: new sets, and legacy sets being migrated.

			@returns list of LandmarkSetGroup
		'''
		backed = set(id(g.landmark_set) for g in (self.groups or []) if isinstance(g, LandmarkSetGroup))
		migrated = set(id(s) for s in self._landmark_groups_migrated())
		return [LandmarkSetGroup(s) for s in self._landmark_sets if id(s) not in backed and (not s.legacy or id(s) in migrated)]

	def _extra_items_for_write(self):
		'''	Preserved root items as written: a legacy point group being migrated is left out of its container, and a
			container left empty is left out. The parsed items are not modified: a changed container is written from a
			copy. Only a child that holds exactly the content its legacy set was read from is left out (see
			`_legacy_groups_replaced`), so a legacy set copied from another report leaves every group of this one intact.

			@returns list of pydicom.Dataset
		'''
		removed = {}
		for _, container_index, position in self._legacy_groups_replaced():
			removed.setdefault(container_index, set()).add(position)
		if not removed:
			return list(self.extra_items)
		found = []
		for index, item in enumerate(self.extra_items):
			drop = removed.get(index)
			if not drop:
				found.append(item)
				continue
			kept = [child for position, child in enumerate(item.get('ContentSequence') or []) if position not in drop]
			if kept:
				copied = DcmDataset()
				for element in item:
					if element.keyword != 'ContentSequence':
						copied.add(copy.deepcopy(element))
				copied.ContentSequence = DcmSequence([copy.deepcopy(child) for child in kept])
				found.append(copied)
		return found

	def _landmark_groups_migrated(self):
		'''	Legacy sets of the report being written in the landmark-set form (edited), whether read by this report or
			by another.

			@returns list of LandmarkSet
		'''
		return [lset for lset in self._landmark_sets if lset.legacy and lset.edited and (lset._parsed or {}).get('legacy_content')]

	def _legacy_groups_replaced(self, strict=True):
		'''	The legacy groups of this report's document that migrated sets replace. Only a set this report read (or a copy
			of one, which carries the same report token) owns a group: it replaces the child it was read from, wherever the
			root items or siblings stand when the report is written, while that child still holds the content it was read
			from. The item read has priority: present and unchanged it is replaced, present and changed the write is refused.
			Once that item is gone, a child holding its content or its tracking UID stands for it: one unchanged child is
			replaced, one changed child is refused, several are refused as ambiguous. A group no longer in the report is not
			replaced. Undoing either edit (the set's or the group's) makes the report writable again. A set read by another report replaces
			nothing, even when one of this report's groups holds the same bytes; it is written as a new group.

			@returns list of (LandmarkSet, container index, child index)
			@input strict (bool, default=True): raise when two sets of the report would replace the same legacy group;
				otherwise the first of them replaces it
			@raises SRDiagnosticError (strict): `landmark-legacy-not-migratable` when the group read has changed in the report
				since it was read (a conflict), `shared-tracking-uid` when several children could be it or two sets would
				replace one group (ambiguous); nothing is written and undoing one of the edits permits a re-save
		'''
		from ....apisettings.base.sr import _items_state
		from ....apisettings.sr import SR_CONDITION_SHARED_TRACKING_UID, DCMSR_REPORT_VOLUME_MEAUREMENTS, srcontent_is_named
		migrated = self._landmark_groups_migrated()
		if not migrated:
			return []
		from ....apisettings.sr import SR_CONDITION_LANDMARK_LEGACY_NOT_MIGRATABLE

		def tracking_uid(child):
			for item in child.get('ContentSequence') or []:
				if srcontent_is_named(item, dcmcodes.DCM.TrackingUniqueIdentifier) and item.get('ValueType') == 'UIDREF':
					return str(item.get('UID') or '') or None
			return None

		children = OrderedDict()
		for index, item in enumerate(self.extra_items):
			if not srcontent_is_named(item, DCMSR_REPORT_VOLUME_MEAUREMENTS):
				continue
			for position, child in enumerate(item.get('ContentSequence') or []):
				children[(index, position)] = (child, _items_state([child])[0], tracking_uid(child))
		found, taken = [], {}
		for lset in migrated:
			if lset._parsed.get('report_token') != self._landmark_token:
				continue
			content = lset._parsed['legacy_content']
			# The child read, wherever the root items or siblings now stand: the same object holding the same content; for a
			# copy of the set (another object), the one child holding that content. More than one is ambiguous.
			# The item read has priority: present and unchanged, it is replaced; present and changed, the write is refused,
			# whatever its siblings hold. Once it is no longer there (a copy of the set, or items replaced by copies), every
			# child with its content or its tracking UID is a candidate: one unchanged candidate is replaced, one changed
			# candidate is a conflict, and several are ambiguous
			original = [key for key, (item, _, _) in children.items() if item is lset._parsed.get('legacy_item')]
			if original:
				candidates = original
			else:
				candidates = [key for key, (_, value, uid) in children.items() if value == content
					or (uid and uid == lset._parsed.get('legacy_tracking_uid'))]
			if not candidates:
				continue
			if len(candidates) > 1:
				if not strict:
					continue
				raise SRDiagnosticError(SRDiagnostic(SR_DIAGNOSTIC_ERROR, SR_CONDITION_SHARED_TRACKING_UID, 'group %s' % lset.tracking_uid,
					lset.tracking_uid, 'the legacy point group this set was read from cannot be told apart from %d candidates of the '
					'report (by content or tracking UID); it is not migrated' % len(candidates)))
			key = candidates[0]
			if children[key][1] != content:
				if not strict:
					continue
				raise SRDiagnosticError(SRDiagnostic(SR_DIAGNOSTIC_ERROR, SR_CONDITION_LANDMARK_LEGACY_NOT_MIGRATABLE,
					'group %s' % lset.tracking_uid, lset.tracking_uid, 'the legacy point group this set was read from has changed in the '
					'report since it was read; migrating the set would lose that change. Edit one of them, not both'))
			if key in taken:
				if not strict:
					continue
				raise SRDiagnosticError(SRDiagnostic(SR_DIAGNOSTIC_ERROR, SR_CONDITION_SHARED_TRACKING_UID, 'group %s' % lset.tracking_uid,
					lset.tracking_uid, 'two landmark sets of the report replace the same legacy point group; keep one of them'))
			taken[key] = lset
			found.append((lset, key[0], key[1]))
		return found

	@property
	def reference_frames(self):
		return self._reference_frames

	@reference_frames.setter
	def reference_frames(self, val):
		''' Add reference frame (transform matrix instnces) to report model
		'''
		# Convert to collection
		if val and not isinstance(val, ImageTransformMatrixCollection):
			val = ImageTransformMatrixCollection([tx for tx in val])

		self._reference_frames = val

	@property
	def measurements(self):
		'''	Add measurements to report model
		'''
		return self._measurements

	@measurements.setter
	def measurements(self, val):
		'''	Add measurements to report model
		'''
		# Convert to collection
		if val and not isinstance(val, MeasurementCollection):
			val = MeasurementCollection([m for m in val])

		self._measurements = val

	@property
	def findings(self):
		return self._findings

	@findings.setter
	def findings(self, val):
		'''	Add findings to report model
		'''
		# Convert to collection
		if val and not isinstance(val, FindingCollection):
			val = FindingCollection([m for m in val])

		self._findings = val

	@property
	def groups(self):
		return self._groups

	@groups.setter
	def groups(self, val):
		'''	Add groups to report model
		'''
		# Convert to collection
		if val and not isinstance(val, ReportGroupCollection):
			val = ReportGroupCollection([g for g in val])

		self._groups = val

	@property
	def series_tag_findings(self):
		'''	Series Tag findings of the model: those of `findings` first, then those of every group, in
			order.

			@returns list of Finding
		'''
		found = [f for f in (self.findings or []) if f.is_series_tag]
		for group in (self.groups or []):
			found.extend(f for f in (getattr(group, 'findings', None) or []) if f.is_series_tag)
		return found

	@property
	def arrow_findings(self):
		'''	Arrows of the model (`ArrowAnnotation`): those of `findings` first, then those of every group, in order.

			@returns list of ArrowAnnotation
		'''
		found = [f for f in (self.findings or []) if isinstance(f, ArrowAnnotation)]
		for group in (self.groups or []):
			found.extend(f for f in (getattr(group, 'findings', None) or []) if isinstance(f, ArrowAnnotation))
		return found

	@property
	def typed_measurements(self):
		'''	Measurements of the model with a group identity (`Measurement.has_group_identity`): those of
			`measurements` first, then those of every group, in order.

			@returns list of Measurement
		'''
		found = [m for m in (self.measurements or []) if m.has_group_identity]
		for group in (self.groups or []):
			found.extend(m for m in (getattr(group, 'measurements', None) or []) if m.has_group_identity)
		return found

	@property
	def _image_referencing_items(self):
		'''	Series Tag findings, image-domain measurements and image-domain arrows: the items whose image
			references are recorded in the Image Library and the evidence.

			@returns list of Finding and Measurement
		'''
		measurements = [m for m in self.typed_measurements if m.geometry is not None and m.geometry.is_image]
		arrows = [a for a in self.arrow_findings if a.geometry.is_image]
		landmarks = [s for s in self.landmarks if s.reference is not None]
		return list(self.series_tag_findings) + measurements + arrows + landmarks

	@property
	def _source_series_measurements(self):
		'''	Patient-domain measurements and arrows that name their imaging series, among every item the
			report writes: the measurements of `measurements` (typed, or generic ones written to the primary
			group) and of every report group, and the arrows (`arrow_findings`). These are the items written
			with `Sonador-Measurement.Source-Series`.

			@returns list of Measurement and ArrowAnnotation
		'''
		found = list(self.measurements or [])
		for group in (self.groups or []):
			found.extend(getattr(group, 'measurements', None) or [])
		found.extend(self.arrow_findings)
		found.extend(s for s in self.landmarks if not s.legacy or s.edited)
		return [m for m in found if m.geometry is not None and m.geometry.is_patient and m.series_uid]

	def _known_series(self):
		'''	Imaging series the report can resolve a source series against, without a request: the
			reference series, then the cached series collection of their study.

			@returns OrderedDict: Series Instance UID -> ImagingSeries
		'''
		known = OrderedDict()
		for sx in self.ref_series_list:
			known.setdefault(sx.series_uid, sx)
		for sx in self.ref_series_list:
			study = sx.__dict__.get('_parent')
			for other in ((study.__dict__.get('_series') if study is not None else None) or []):
				if other.series_uid:
					known.setdefault(other.series_uid, other)
		return known

	def _recorded_references(self):
		'''	Instances the report's own evidence records, by series: the first SOP instance of each series
			in the supplied evidence (`dcm_evidence`), in the evidence built from the reference series, or
			in the parsed document's evidence on a re-save. A series recorded without an instance does not
			count. Makes the requests of `_base_evidence` when it has not been built yet.

			@returns OrderedDict: Series Instance UID -> ImageReference
		'''
		recorded = OrderedDict()
		for ds in (self._base_evidence() or []):
			series_uid, sop_uid = dcm_header_text(ds, DCMHEADER_SERIES_INSTANCE_UID), dcm_header_text(ds, DCMHEADER_SOP_INSTANCE_UID)
			if series_uid and sop_uid and series_uid not in recorded:
				recorded[series_uid] = ImageReference(dcm_header_text(ds, DCMHEADER_SOP_CLASS_UID), sop_uid, None, series_uid,
					dcm_header_text(ds, DCMHEADER_STUDY_INSTANCE_UID))
		return recorded

	def _source_series_resolution(self):
		'''	Resolve the source series of the patient-domain measurements (`_source_series_measurements`):
			against the reference series and the cached series collection of their study first, whose
			first instance (`dcm0`) is the evidence entry by the Series Tag convention, then against the
			instances the report's own evidence records (`_recorded_references`). No request is made
			after `bulkpopulate_related(child_instances=True)`; `series_reference` otherwise reads the
			instance collection of a series once.

			@returns tuple (OrderedDict, list)
				- Series Instance UID -> (ImageReference, ImagingSeries or None): one evidence entry per
					resolved series; the series is None for an entry the evidence already records
				- (Measurement, Series Instance UID) for each source series that could not be resolved
		'''
		known, recorded = self._known_series(), None
		entries, unresolved = OrderedDict(), []
		for measurement in self._source_series_measurements:
			uid = measurement.series_uid
			if uid in entries:
				continue
			if uid in known:
				entries[uid] = (self.series_reference(known[uid]), known[uid])
				continue
			if recorded is None:
				recorded = self._recorded_references()
			if uid in recorded:
				entries[uid] = (recorded[uid], None)
			else:
				unresolved.append((measurement, uid))
		return entries, unresolved

	def source_series_references(self):
		'''	Evidence entries of the source series of the patient-domain measurements: one SOP instance
			per series, recorded at instance level in every document that holds one, whatever
			`record_instances` is (see `_source_series_resolution`). Computed from the current
			measurements on every call, so an edited `series_uid` is reflected in the next write.

			A source series read from the document and unchanged is written back even when it cannot
			be resolved; a new or changed one that cannot be resolved is refused.

			@returns list of ImageReference: one per resolved source series, in order of first use
			@raises ValueError for a new or changed `series_uid` the report cannot resolve
		'''
		entries, unresolved = self._source_series_resolution()
		for measurement, uid in unresolved:
			if uid != measurement.parsed_series_uid:
				raise ValueError('Measurement %s names source series %s, which the report cannot resolve: it is neither a reference '
					'series, nor a cached series of their study, nor recorded in the evidence' % (measurement.tracking_uid, uid))
		return [reference for reference, _ in entries.values()]

	def _imaging_measurement_groups(self, **kwargs):
		'''	Measurement groups of the report, in writing order. The measurements without a group identity
			and the findings of `findings` without a group identity form the "primary" group, placed
			first. Each Series Tag finding and arrow of `findings` and each measurement with a group
			identity becomes one TID 1501 group with its tracking identifier and tracking UID (generated
			when absent). The report groups of `groups` follow as they are; the meta groups and the volume
			point groups among them are written separately (`_meta_groups`,
			`_volume_measurement_groups`). A report subclass contributes its own measurement groups by
			extending this hook.

			@input kwargs: options of the primary group, prefixed `primary_group_*`

			@returns list of ReportGroup
		'''
		groups = kwargs.get('groups', [])
		findings = list(self.findings or [])
		primary_findings = [f for f in findings if not f.has_group_identity]
		tag_findings = [f for f in findings if f.has_group_identity]
		scalar_measurements = [m for m in (self.measurements or []) if not m.has_group_identity]
		group_measurements = [m for m in (self.measurements or []) if m.has_group_identity]

		if primary_findings or scalar_measurements:
			_pgroup_kwargs = {
				'tracking_id': kwargs.get('primary_group_tacking_id') or TrackingIdentifier(
					uid=kwargs.get('primary_group_uid') or self.primary_group_uid,
					identifier=kwargs.get('primary_group_identifier') or self.primary_group_identifier),
				'findings': FindingCollection(primary_findings) if primary_findings else None,
				'measurements': MeasurementCollection(scalar_measurements) if scalar_measurements else None,
				'finding_sites': kwargs.get('primary_site_finding_sites') or self.primary_group_finding_sites,
				'method': kwargs.get('primary_group_method') or self.primary_group_method,
				'algorithm': kwargs.get('primary_group_algorithm') or self.primary_group_algorithm,
				'finding_category': kwargs.get('primary_group_finding_category') or self.primary_group_finding_category,
				'finding_type': kwargs.get('primary_group_finding_category') or self.primary_group_finding_category,
			}
			_pgroup_kwargs.update(omit(kwargs, [k for k in kwargs.keys() if 'primary_group' in k]))

			# Filter out null or empty arguments
			groups.append(ReportGroup(**pick(_pgroup_kwargs, _pgroup_kwargs.keys())))

		for finding in tag_findings:
			if not finding.tracking_uid:
				finding.tracking_uid = generate_uid()
			groups.append(ReportGroup(findings=FindingCollection([finding]),
				tracking_id=finding.tracking_id, tracking_uid=finding.tracking_uid))

		for measurement in group_measurements:
			if not measurement.tracking_uid:
				measurement.tracking_uid = generate_uid()
			groups.append(ReportGroup(measurements=MeasurementCollection([measurement]),
				tracking_id=measurement.tracking_id, tracking_uid=measurement.tracking_uid))

		sets = set(id(s) for s in self._landmark_sets)
		groups.extend(g for g in (self.groups or []) if (isinstance(g, ReportGroup) and not isinstance(g, VolumePointCollectionGroup))
			and not (isinstance(g, LandmarkSetGroup) and id(g.landmark_set) not in sets))
		groups.extend(self._landmark_groups_written())
		return groups

	def _meta_groups(self, **kwargs):
		'''	Iterable of all meta groups associated with the report
		'''
		return [g for g in (self.groups or []) if isinstance(g, ReportMetaGroup)]

	def _volume_measurement_groups(self, **kwargs):
		'''	Iterable of all volume groups associated with the report
		'''
		return [g for g in (self.groups or []) if isinstance(g, VolumePointCollectionGroup)]

	def _image_references(self):
		'''	Distinct image references of the Series Tag findings and image-domain measurements, in order,
			for the Image Library.

			@returns list of ImageReference: one per referenced SOP instance
		'''
		references = OrderedDict()
		for item in self._image_referencing_items:
			ref = item.reference
			if ref is not None and ref.sop_instance_uid and ref.sop_instance_uid not in references:
				references[ref.sop_instance_uid] = ref
		return list(references.values())

	def _image_library(self, references):
		'''	TID 1600 Image Library container holding one IMAGE item per referenced instance, without
			entry descriptors, in the form the Sonador Viewer writes.

			@input references (iterable of ImageReference): the referenced instances

			@returns
				- highdicom.sr.value_types.ContainerContentItem: the Image Library
				- None when there are no references
		'''
		if not references:
			return None
		group = ContainerContentItem(name=dcmcodes.DCM.ImageLibraryGroup, relationship_type=RelationshipTypeValues.CONTAINS)
		group.ContentSequence = ContentSequence([
			srencode_image_reference(ref._replace(frame_number=None), relationship_type=RelationshipTypeValues.CONTAINS)
			for ref in references])
		library = ContainerContentItem(name=dcmcodes.DCM.ImageLibrary, relationship_type=RelationshipTypeValues.CONTAINS)
		library.ContentSequence = ContentSequence([group])
		return library

	def create_report_sr(self, layout=None, person_observer=None, device_observer_uid=None, strict=False, **kwargs):
		'''	Create the DICOM-SR report content (TID 1500) from the model data: the observation context,
			the Image Library of the image references, the measurement groups, the document's display
			attributes (`display`), then the preserved root items of the parsed document.

			A model with no measurement group, meta group, point collection or preserved root item (display
			attributes are not counted) still
			yields a report: its root holds the observation context and the procedure reported, and the
			document built from it carries its evidence, series headers and any encapsulated payload. The
			`warning` `empty-report-content` is recorded on `diagnostics`, so that a caller for whom an
			empty content tree is a mistake can refuse it with `strict=True`.

			@input layout (str, default=`DCMSR_LAYOUT_NESTED`): per-item property layout, the only one written
			@input person_observer (str, default=self.person_observer): Person Observer Name
			@input device_observer_uid (str, default=new UID): Device Observer UID
			@input strict (bool, default=False): raise SRDiagnosticError on the `empty-report-content`
				warning, on a measurement View value outside the registry, and on a new or changed display
				hint value outside the registry, instead of writing the report. The unchanged hint value read
				from the document is written back
			@input kwargs: report template arguments (a `report_` prefix is stripped), observation context
				arguments (`observation_context_*`) and primary group options (`primary_group_*`)

			@returns highdicom.sr.templates.Template: the report content, a sequence holding the root
				CONTAINER item
			@raises SRDiagnosticError under `strict` for a report without content, an unregistered View value, or
				a new or changed display hint value outside the registry; in either mode for a cleared display
				hint or colour ahead of a preserved item of its name (`display-hint-repeated`,
				`display-color-repeated`) or with preserved children (`content-item-dropped`)
			@raises ValueError for a drawing plane that fails validation
		'''
		layout = layout or DCMSR_LAYOUT_NESTED

		# Replace report_ in report key names.
		for kw in list(kwargs.keys()):
			if 'report_' in kw:
				kwargs[kw.replace('report_', '')] = kwargs.pop(kw)

		observation_context = self._observation_context or self.observation_context(
			person_observer=person_observer, device_observer_uid=device_observer_uid,
			**pick(kwargs, tuple(k for k in kwargs.keys() if 'observation_context' in k)))
		imaging_groups = self._imaging_measurement_groups(**pick(kwargs, tuple(k for k in kwargs.keys() if 'primary_group' in k)))
		meta_groups = self._meta_groups()
		volume_groups = self._volume_measurement_groups()
		if not (imaging_groups or meta_groups or volume_groups or self.extra_items):
			sr_diagnostic(self.diagnostics, SR_DIAGNOSTIC_WARNING, SR_CONDITION_EMPTY_REPORT_CONTENT,
				'the report has no measurement group, meta group, point collection or preserved root item; '
				+ 'the document carries its header items, evidence and series headers only', strict=strict)

		report = self.dcmsr_report_template(
			title=self.report_title, procedure_reported=self.report_procedure,
			observation_context=observation_context,
			imaging_measurements=[g.create_sr(layout=layout, diagnostics=self.diagnostics, strict=strict) for g in imaging_groups],
			meta_groups=[g.sr for g in meta_groups],
			volume_measurements=[g.create_sr(frame_uid=self._unframed_target()) for g in volume_groups],
			**omit(kwargs, tuple(k for k in kwargs.keys() if 'observation_context' in k or 'primary_group' in k)))

		# Image Library before the Imaging Measurements container; the document's display attributes after the
		# measurements; the frame records and the preserved root items last
		root = report[0]
		library = self._image_library(self._image_references())
		if library is not None:
			position = next((i for i, item in enumerate(root.ContentSequence)
				if item.name == dcmcodes.DCM.ImagingMeasurements), len(root.ContentSequence))
			root.ContentSequence.insert(position, library)
		for item in srencode_display_items(self.display, layout=layout, relationship_type=RelationshipTypeValues.CONTAINS,
				siblings=self.extra_items, diagnostics=self.diagnostics, strict=strict, path='root'):
			root.ContentSequence.append(item)
		plan = self._pending_plan if self._pending_plan is not None else self.frame_write_plan()
		for item in self._root_tail(plan):
			root.ContentSequence.append(item)

		return report

	# ---- evidence ----

	@staticmethod
	def _instance_reference(series, instance, fetch_tags=True):
		'''	Image reference to an imaging server instance. The SOP Class and SOP Instance UIDs come
			from the instance's properties (its main record), then what is cached on it (simplified
			tags, file), then a `simplified-tags` request when `fetch_tags` is true and nothing is
			cached, then a `file` request for a UID still missing when no file is cached
			(`dcm_instance_sop_uids`). The reference carries frame number 1 for a multiframe SOP
			class (`DCM_MULTIFRAME_SOP_CLASSES`), else none.

			@input series (ImagingSeries): series the instance belongs to
			@input instance (DcmInstance): the instance
			@input fetch_tags (bool, default=True): allow the `simplified-tags` request

			@returns ImageReference
			@raises ValueError when no source holds one of the two UIDs
		'''
		sop_class, sop_instance = dcm_instance_sop_uids(instance, fetch_tags=fetch_tags)
		frame = 1 if sop_class in DCM_MULTIFRAME_SOP_CLASSES else None
		return ImageReference(sop_class, sop_instance, frame, series.series_uid)

	def series_reference(self, series):
		'''	Image reference a Series Tag on `series` carries: the first instance of the series (`dcm0`).
			A model with `record_instances=True` downloads the files of its reference series for the
			evidence, so a UID missing from what is cached is read from the file without a
			`simplified-tags` request; with `record_instances=False` the tags are tried first.

			@input series (ImagingSeries): the tagged series
			@returns ImageReference
		'''
		return self._instance_reference(series, series.dcm0, fetch_tags=not self.record_instances)

	def _series_for_finding(self, finding):
		'''	Reference series a finding applies to: the one matching the finding's `series_uid`, else the
			only reference series of the report.

			@input finding (Finding)
			@returns ImagingSeries
			@raises ValueError when the finding names a series that is not a reference series, or when
				it names none and the report has several
		'''
		candidates = self.ref_series_list
		if finding.series_uid:
			for sx in candidates:
				if sx.series_uid == finding.series_uid:
					return sx
			raise ValueError('Finding %r references series %s, which is not a reference series of the report'
				% (finding, finding.series_uid))
		if len(candidates) == 1:
			return candidates[0]
		raise ValueError('Finding %r carries no image reference and the report has %d reference series; '
			'set `reference` or `series_uid` on the finding' % (finding, len(candidates)))

	def _assign_references(self):
		'''	Set the image reference of every Series Tag finding that has none to the reference of its
			series (`series_reference`), and the series of every image-domain measurement and arrow
			reference that names none. Modifies the findings and measurements in place.
		'''
		for finding in self.series_tag_findings:
			if finding.reference is None or not finding.reference.sop_instance_uid:
				finding.reference = self.series_reference(self._series_for_finding(finding))
		for measurement in self.typed_measurements + self.arrow_findings:
			reference = measurement.reference
			if measurement.geometry is not None and measurement.geometry.is_image and reference is not None and not reference.series_uid:
				measurement.reference = reference._replace(series_uid=self._series_for_finding(measurement).series_uid)

	def _evidence_headers_from_series(self, series):
		'''	Patient and study attributes for synthesised evidence, read from the cached JSON of the
			series' parent study: the attributes highdicom requires (empty when the server has no value)
			plus every other patient and study tag the JSON carries, which highdicom copies into the
			document. No request is made.

			@input series (ImagingSeries): a reference series

			@returns tuple (OrderedDict, str): the headers by keyword and the Study Instance UID
		'''
		study = series.parent
		headers = OrderedDict()
		headers.update(srdoc_evidence_headers(study.patientdata))
		for name, value in srdoc_evidence_headers(study.dicomdata).items():
			if value is not None:
				headers[name] = value
		for source in (study.patientdata, study.dicomdata):
			for name, value in (source or {}).items():
				if name not in headers and value is not None and name != DCMHEADER_STUDY_INSTANCE_UID:
					headers[name] = value
		return headers, study.study_uid

	def _base_evidence(self):
		'''	Evidence datasets of the report before the source-series entries, built on first access and
			cached (`_evidence`; evidence supplied with `dcm_evidence` is used as given).

			For reference series of an imaging server with `record_instances=True`: the instance files
			of every reference series, downloaded (one `file` request per instance). With
			`record_instances=False`, the exchange profile: datasets synthesised from the cached patient,
			study, series and instance JSON for the first instance of each reference series and the
			instances the Series Tags and image-domain measurements reference. The mode is the model's
			(`record_instances` of the constructor); the argument of `create_sr` does not change it.

			Requests per first instance of a reference series in the exchange profile: none when its
			main record, its cached simplified tags and its cached file together hold the SOP Class and
			SOP Instance UIDs. Otherwise one `simplified-tags` request when neither tags nor file are
			cached, then one `file` request only for a UID still missing (tags that failed to load or
			lack it) and only when no file is cached (`_instance_reference`). Bulk population with
			`child_instances=True` fills the main record, which holds both UIDs on the development
			Orthanc build but is not guaranteed to.

			For a model built from a document and bound to no reference series: datasets synthesised
			from the parsed document's own evidence and from the Series Tag and image-domain measurement
			references, each under the study it was recorded in.

			@returns list of pydicom.Dataset, or None for a model with neither reference series nor a
				parsed document
		'''
		if getattr(self, '_evidence', None) is None and self.ref_series:
			series_list = self.ref_series_list

			if self.record_instances:
				self._evidence = list(itertools.chain(*tuple(tuple(dcm for dcm in sx.instances_collection.dcmfiles) for sx in series_list)))
			else:
				evidence = []
				for sx in series_list:
					headers, study_uid = self._evidence_headers_from_series(sx)
					references = [self.series_reference(sx)]
					known = set(ref.sop_instance_uid for ref in references)
					for item in self._image_referencing_items:
						ref = item.reference
						if ref is not None and ref.series_uid == sx.series_uid and ref.sop_instance_uid not in known:
							known.add(ref.sop_instance_uid)
							references.append(ref)
					evidence.extend(srdoc_synthetic_evidence(headers, study_uid, references))
				self._evidence = evidence

		elif getattr(self, '_evidence', None) is None and self.parsed is not None:
			ds = self.parsed.dataset
			headers = srdoc_evidence_headers(ds)
			study_uid = dcm_header_text(ds, DCMHEADER_STUDY_INSTANCE_UID)
			references = [ref for ref in self.parsed.evidence.values() if ref.sop_instance_uid]
			known = set(ref.sop_instance_uid for ref in references)
			for item in self._image_referencing_items:
				ref = item.reference
				if ref is not None and ref.sop_instance_uid and ref.sop_instance_uid not in known:
					references.append(ref)
					known.add(ref.sop_instance_uid)
			self._evidence = srdoc_synthetic_evidence(headers, study_uid, references)

		return getattr(self, '_evidence', None)

	@property
	def evidence(self):
		'''	Evidence datasets highdicom records in the document (Current Requested Procedure Evidence
			Sequence for the document's study, Pertinent Other Evidence Sequence for other studies): the
			cached evidence of `_base_evidence`, plus one dataset per source series of the current
			patient-domain measurements that it does not already record (`_source_series_resolution`),
			synthesised from the cached JSON of that series' study. The source-series part is computed on
			every access, so a measurement added or a `series_uid` changed after an earlier access or
			write is reflected; the cached part is not rebuilt.

			With `record_instances=False` on the model, the first access makes, per first instance of a
			reference series: no request when its main record, cached tags and cached file together
			hold the SOP Class and SOP Instance UIDs; one `simplified-tags` request when a UID is
			missing and neither tags nor file are cached; one `file` request only for a UID still
			missing when no file is cached (see `_base_evidence`).

			@returns list of pydicom.Dataset, or None for a model with neither reference series, supplied
				evidence nor a parsed document
		'''
		base = self._base_evidence()
		if base is None:
			return None
		recorded = set(dcm_header_text(ds, DCMHEADER_SOP_INSTANCE_UID) for ds in base)
		extra = []
		entries, _ = self._source_series_resolution()
		for reference, series in entries.values():
			if series is None or reference.sop_instance_uid in recorded:
				continue
			headers, study_uid = self._evidence_headers_from_series(series)
			extra.extend(srdoc_synthetic_evidence(headers, study_uid, [reference]))
			recorded.add(reference.sop_instance_uid)
		return list(base) + extra

	# ---- document ----

	def create_sr(self, dcmsr_series_uid=None, dcmsr_instance_uid=None,
			dcmsr_series_number=None, dcmsr_instance_number=1, ts=None, is_complete=None,
			is_final=None, is_verified=None, series_headers_kwargs=None, record_instances=None,
			person_observer=None, device_observer_uid=None, template_id=None, previous=_PARSED_PREDECESSOR,
			document_template=None, strict=False, require=None, target=None, timepoint_mirror=None, **kwargs):
		'''	Create the DICOM-SR document from the model data: the report content (`create_report_sr`),
			the evidence, the document flags, the predecessor links, the root template and the series
			headers. Specific Character Set `ISO_IR 192` is set whenever a text value of the document is
			not ASCII (`srdoc_apply_character_set`); an all-ASCII document keeps the one highdicom gives it.
			A re-save (a model built from a document) keeps the parsed document's study,
			series, flags, template and headers, and names the parsed document as a predecessor.

			@input dcmsr_series_uid (str, default=the parsed document's series, else a new UID): Series
				Instance UID
			@input dcmsr_instance_uid (str, default=new UID): SOP Instance UID; new for every save
			@input dcmsr_series_number (int, default=the parsed document's, else 1): Series Number
			@input dcmsr_instance_number (int, default=1): Instance Number
			@input ts (datetime.datetime, default=now, UTC): series date and time
			@input is_complete, is_final, is_verified (bool, default=the parsed document's flags, else
				True, False, False): Completion, Preliminary and Verification flags; a verified parsed
				document carries its first verifying observer through
			@input series_headers_kwargs (dict, default=None): arguments of `dcmsr_series_headers`
			@input record_instances (bool, default=self.record_instances): record the evidence at
				instance level. Instance-level evidence is always recorded when the document holds Series
				Tags, image-domain measurements or a Source-Series, because readers resolve those series
				from the recorded instances. What the evidence holds is set by the model's own
				`record_instances` (see `evidence`): every instance of the reference series, downloaded
				(one `file` request per instance), or, when False, datasets synthesised from the cached
				JSON (the first instance of each reference series, the instances the Series Tags and
				image-domain measurements reference, and the first instance of each source series), which
				costs no request when the cached instance JSON carries the SOP identifiers.
			@input person_observer (str, default=self.person_observer): Person Observer Name
			@input device_observer_uid (str, default=new UID): Device Observer UID
			@input template_id (str, default=self.template_id): root template identifier; `1500` pairs
				with mapping resource `DCMR`, `Sonador-SR.1500` with `Sonador-SR`
			@input previous (default=the parsed document): instance(s) the document supersedes, as a
				dataset, a `DcmSRInstance` or a list of those; their own predecessors are carried through.
				None writes no predecessor link.
			@input document_template (highdicom SR class, default=self.dcmsr_document_template): document
				class; Comprehensive 3D SR (`Comprehensive3DSR` or a subclass) is the only class written, the
				same rule applying to a class set on the model. A re-save of an Enhanced SR parent is
				written as Comprehensive 3D SR with the `info` diagnostic `document-class-upgraded`.
			@input strict (bool, default=False): refuse a report without content, a measurement View value outside
				the registry, or a new or changed display hint value outside the registry (`create_report_sr`), instead
				of writing it with a `warning`. The unchanged hint value read from the document is written back
			@input require (str, default=None): writer policy for patient-domain geometry against `target`: None
				writes every frame as given, `'registered'` refuses geometry with no trusted path, `'native'` refuses
				anything not stored in the target frame (see `sonador.imaging.helpers.sr.frames`)
			@input target (str, default=the primary): target frame of the policy; required without a primary
			@input timepoint_mirror (bool, default=None): True states that the caller owns the series-level
				Performed Procedure Step ID, Start Date, Start Time and Description of the document: those of the
				parsed document are not carried and the four are written from the model's timepoint, when it has
				one. By default a re-save carries them as they were and the copy of a new timepoint is written only
				when the document holds none of them.
			@input kwargs: further document class, report template, observation context and primary
				group arguments (see `create_report_sr`)

			Frames: the frame graph (`frames`) is written as frame containers, root declarations and Registration
			Sequence items; records read from the parsed document are written back verbatim in their slots, the
			declarations regenerated from the read's classification (`.Primary` for a selected primary, `.Legacy` for
			an accepted legacy item, `.Unverified` for every retained record the read did not trust).

			@returns highdicom.sr.Comprehensive3DSR, also kept as the model's last document (`sr`)

			@raises SRDiagnosticError when the model holds a by-reference content item (such a document is
				never rewritten), under `strict` for a report without content, for a write the policy refuses or that
				carries new geometry in an unknown frame (`frame-policy-refused`), a frame or edge the graph refuses
				(`frame-edge-invalid`), or a primary change that would rebind a saved legacy edge (`legacy-target-change`)
			@raises FrameConversionError for a policy without a target on a report with no primary
			@raises ConfigurationError when no procedure reported is set
			@raises ValueError for a timepoint that fails its check, or one that would change or clear the timepoint
				of the series written to (`_check_timepoint`); when a Series Tag finding has no image reference and no reference series
				to take one from, when the model has no evidence source at all, when a document class
				other than Comprehensive 3D SR is requested, when a patient-domain measurement names a source series the report cannot
				resolve (`source_series_references`), or for a drawing plane that fails validation
		'''
		if self.has_by_reference_items():
			raise SRDiagnosticError(SRDiagnostic(SR_DIAGNOSTIC_ERROR, SR_CONDITION_BY_REFERENCE_ITEM, None, None,
				'The document holds a by-reference content item (Referenced Content Item Identifier); rewriting '
				+ 'the content tree would invalidate its target, so the document is not rewritten.'))
		if not self.report_procedure:
			raise ConfigurationError('Unable to create DICOM-SR instance. No "report_procedure" code provided.')
		self._check_timepoint(dcmsr_series_uid)

		if record_instances is None:
			record_instances = self.record_instances
		if self.ref_series:
			self._assign_references()
		for finding in self.series_tag_findings:
			if finding.reference is None or not finding.reference.sop_instance_uid:
				raise ValueError('Series Tag finding %r carries no image reference and the report has no reference '
					'series to take one from; set `reference` on the finding or bind reference series' % (finding,))
		if not getattr(self, '_evidence', None) and not self.ref_series and self.parsed is None:
			raise ValueError('Unable to create DICOM-SR instance. No `evidence` avaialble, '
				+ 'and no reference series for the model has been defined.')

		ts = ts or datetime.datetime.utcnow()
		parsed = self.parsed.dataset if self.parsed is not None else None

		# Document class: Comprehensive 3D SR only, with the nested layout; an Enhanced SR parent is upgraded
		document_class = document_template or self.dcmsr_document_template or Comprehensive3DSR
		if not (isinstance(document_class, type) and issubclass(document_class, Comprehensive3DSR)):
			raise ValueError('Documents are written as Comprehensive 3D SR only; %s is read and not written'
				% getattr(document_class, '__name__', document_class))
		if parsed is not None and srdoc_sop_class(parsed) == DCMSR_SOP_CLASS_ENHANCED:
			sr_diagnostic(self.diagnostics, SR_DIAGNOSTIC_INFO, SR_CONDITION_DOCUMENT_CLASS_UPGRADED,
				'Enhanced SR parent written as Comprehensive 3D SR', value=EnhancedSR.__name__)

		# Frames: the policy and the frame records are settled before anything is built
		self._apply_write_policy(require=require, target=target)
		check_landmark_identities(self._landmark_sets, report_token=self._landmark_token)
		images = self._image_metadata()
		for lset in self._landmark_sets:
			lset._write_images = images
		self._pending_plan = self.frame_write_plan()

		# Source series resolved before the content is built, so that an unresolvable one writes nothing
		source_references = self.source_series_references()
		report_kwargs = pick(kwargs, tuple(k for k in kwargs.keys() if 'report' in k or 'observation_context' in k or 'primary_group' in k))
		content = self.create_report_sr(layout=DCMSR_LAYOUT_NESTED, person_observer=person_observer,
			device_observer_uid=device_observer_uid, strict=strict, **report_kwargs)

		# Flags: the parsed document's, unless given
		if is_complete is None:
			is_complete = (dcm_header_text(parsed, 'CompletionFlag') == 'COMPLETE') if parsed is not None else True
		if is_final is None:
			is_final = (dcm_header_text(parsed, 'PreliminaryFlag') == 'FINAL') if parsed is not None else False
		verifying = {}
		if is_verified is None:
			is_verified = False
			if parsed is not None and dcm_header_text(parsed, 'VerificationFlag') == 'VERIFIED':
				observers = parsed.get('VerifyingObserverSequence') or []
				if observers:
					is_verified = True
					verifying = {
						'verifying_observer_name': observers[0].get('VerifyingObserverName'),
						'verifying_organization': observers[0].get('VerifyingOrganization'),
					}

		# Predecessors: the parsed document (and its own predecessors) by default
		predecessors = []
		if previous is _PARSED_PREDECESSOR:
			predecessors = self.predecessors
		elif previous:
			for item in (previous if isinstance(previous, (list, tuple)) else [previous]):
				ds = srdoc_read(item)
				predecessors.extend(srdoc_predecessors(ds))
				predecessors.append(SRPredecessor(dcm_header_text(ds, DCMHEADER_STUDY_INSTANCE_UID),
					dcm_header_text(ds, DCMHEADER_SERIES_INSTANCE_UID), dcm_header_text(ds, DCMHEADER_SOP_CLASS_UID),
					dcm_header_text(ds, DCMHEADER_SOP_INSTANCE_UID)))

		series_uid = dcmsr_series_uid or self.series_instance_uid or generate_uid()
		if dcmsr_series_number is None:
			dcmsr_series_number = int(dcm_header_text(parsed, DCMHEADER_SERIES_NUMBER, 1) or 1) if parsed is not None else 1

		# A preserved NUM item without a value (an empty Measured Value Sequence, legal in DICOM), or a preserved CODE
		# item without one, cannot be read back by highdicom while it builds the document; it carries a placeholder
		# value meanwhile and is written as it was, the document sharing the content items
		without_value, without_code = [], []
		for root in content:
			_placeholder_num_values(root, without_value)
			_placeholder_code_values(root, without_code)

		# Initialize SR document instance
		_srdoc = document_class(
			evidence=self.evidence, content=content,
			series_instance_uid=series_uid, sop_instance_uid=dcmsr_instance_uid or generate_uid(),
			series_number=dcmsr_series_number, instance_number=dcmsr_instance_number,
			manufacturer=self.dcmsr_document_manufacturer, is_complete=is_complete, is_final=is_final, is_verified=is_verified,
			record_instances=record_instances or bool(self._image_referencing_items) or bool(source_references), **verifying,
			**omit(kwargs, tuple(k for k in kwargs.keys() if 'report' in k or 'observation_context' in k or 'primary_group' in k)))

		for num in without_value:
			num.MeasuredValueSequence = DcmSequence()
		for code in without_code:
			del code.ConceptCodeSequence

		# The image references are written without a concept name, as the Viewer does (the placeholder
		# name is needed while highdicom collects the evidence; the document shares the item objects)
		srcontent_strip_unnamed(_srdoc)

		# A re-save stays in the parsed document's study: highdicom took the study from the first
		# evidence dataset, which belongs to another study when the parent recorded no evidence of
		# its own; the evidence is filed again against the document's study
		if parsed is not None:
			srdoc_set_study(_srdoc, dcm_header_text(parsed, DCMHEADER_STUDY_INSTANCE_UID))

		# Root template and mapping resource (highdicom hard-codes `1500` / `DCMR`)
		template_id = template_id or self.template_id
		_srdoc.ContentTemplateSequence[0].TemplateIdentifier = template_id
		_srdoc.ContentTemplateSequence[0].MappingResource = self.mapping_resource if template_id == self.template_id \
			else mapping_resource_for_template(template_id)

		if predecessors:
			_srdoc.PredecessorDocumentsSequence = DcmSequence(srdoc_predecessor_items(predecessors))

		# Apply series headers to report instance
		self._timepoint_mirror = timepoint_mirror
		try:
			self.dcmsr_series_headers(_srdoc, ts, **(series_headers_kwargs or {}))
		finally:
			self._timepoint_mirror = None

		# UTF-8 for a document with text that is not ASCII; an all-ASCII document keeps the character set
		# highdicom gives it
		srdoc_apply_character_set(_srdoc)
		self._pending_plan = None
		self._sr = _srdoc
		return _srdoc

	def dcmsr_series_headers(self, srdoc, *args, **kwargs):
		'''	Add the series headers of the base class and the Registration Sequence of the frame graph: the
			retained items of the parsed document in their slots, then the items of the edges generated here.

			@returns highdicom SR document: `srdoc`
		'''
		# Add headers from parent instance
		srdoc = super().dcmsr_series_headers(srdoc, *args, **kwargs)

		plan = self._pending_plan if self._pending_plan is not None else self.frame_write_plan()
		if plan['items']:
			setattr(srdoc, DCMHEADER_REGISTRATION_SEQUENCE, DcmSequence([copy.deepcopy(i) for i in plan['items']]))
		elif DCMHEADER_REGISTRATION_SEQUENCE in srdoc:
			delattr(srdoc, DCMHEADER_REGISTRATION_SEQUENCE)

		return srdoc

	@property
	def sr(self):
		'''	SR representation of the model.

			@returns
				- DcmSRSeries: the imaging server series the model is bound to
				- highdicom SR document: otherwise, the document the model last created (`create_sr` is
					called on first access)
		'''
		if self.series is not None:
			return self.series
		if self._sr is None:
			self._sr = self.create_sr()
		return self._sr

	@classmethod
	def _from_parsed(cls, parsed, **kwargs):
		'''	Model instance for the result of the document reader: the parsed groups become `groups`;
			the title, procedures, observers, template and preserved items are taken from `parsed`.

			@input parsed (SRParsedDocument): result of the document reader
			@returns `cls` instance
		'''
		return cls(parsed=parsed, groups=parsed.groups, **kwargs)


class SonadorImagingMeasurementReport(SonadorComprehensiveSR3D):
	'''	Report model of the TID 1500 "Imaging Measurement Report" documents the Sonador Viewer
		exchanges: the report title is `(126000, DCM, "Imaging Measurement Report")`, which the
		Viewer's report detection matches. Series Tag findings are written one measurement group
		each; the procedure reported is supplied by the caller.
	'''
	report_title = dcmcodes.DCM.ImagingMeasurementReport
