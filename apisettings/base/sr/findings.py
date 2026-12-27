'''	Qualitative findings: `Finding` carries a coded value with its image reference, tracking identifiers,
	extended meta, display attributes and preserved content items; `FindingCollection` holds the findings
	of a group or document.
'''
from ...display_attrs import DisplayAttributes
from ..constants import SONADOR_MEASUREMENT_TYPE_SERIES_TAG
from ..tracking import measurement_type_for_tracking_id, tracking_id_for_measurement_type

from .core import SRDataCollectionMember, SRDataObjectCollection
from .frames import DCMSR_FINDING, ImageReference


class _DocumentTimepointMixin:
	'''	`timepoint` of an annotation read from a document.
	'''
	@property
	def timepoint(self):
		'''	Timepoint of the document the annotation was read from (`sr_instance.timepoint`), computed on each
			access and never stored. This is the provenance of the annotation: for a superseded revision it can
			differ from the timepoint of the SR series, which is what the findings API selects by.

			@returns Timepoint, or None for an annotation created in Python or read from a document without one
		'''
		sr_instance = getattr(self, 'sr_instance', None)
		return sr_instance.timepoint if sr_instance is not None else None


class _DisplayAttributesMixin:
	'''	`display` attribute shared by findings, measurements, landmark sets, landmarks and reports.
	'''
	@property
	def display(self):
		return self._display

	@display.setter
	def display(self, val):
		'''	Set the display attributes. A dictionary of colours and hints, a colour-role dictionary (hexadecimal or RGB
			values) or a tag `Meta` document is converted (`DisplayAttributes.from_color`).
		'''
		if val is not None and not isinstance(val, DisplayAttributes):
			val = DisplayAttributes.from_color(val)
		self._display = val


class Finding(_DocumentTimepointMixin, _DisplayAttributesMixin, SRDataCollectionMember):
	'''	Qualitative finding associated with a resource: a simplified implementation of the DICOM-SR
		TID 1501 "Finding" item, extended with the Sonador-SR 0.3 per-finding properties of a Series
		Tag (a coded concept applied to a whole imaging series, with optional description, text,
		location and display colours).

		@property name (Code or CodedConcept): concept name of the finding item (`DCMSR_FINDING` for
			Series Tags)
		@property finding (Code or CodedConcept): coded value, carried verbatim (any designator, version,
			value length or meaning length)
		@property type (str): measurement type the finding routes to (the `finding_type` argument;
			`SONADOR_MEASUREMENT_TYPE_SERIES_TAG` for Series Tags)
		@property tracking_id (str): human readable tracking identifier of the measurement group the
			finding is written to (the Cornerstone tool string for Series Tags)
		@property tracking_uid (str): tracking unique identifier, stable across revisions of the finding
		@property reference (ImageReference): image the finding was made on; a Series Tag applies to the
			whole series of that image
		@property description, text, location (str): Sonador-SR 0.3 extended meta attributes
		@property display (sonador.apisettings.display_attrs.DisplayAttributes): display attributes
		@property extra_items (tuple of pydicom.Dataset): unmodelled content items read from under the
			finding, re-emitted after the modelled children on write
		@property is_group_placeholder (bool): True only for the value-less finding the arrow reader lists for a
			group read without a Finding; it is not written (the group's preserved items carry its content).
			Any other finding needs a value to be written.
		@property series, instance, sr_instance: model objects the finding was aligned with when it was
			retrieved from an imaging server (`ImagingSeries`, `DcmInstance`, `DcmSRInstance`); None for
			findings created locally. Not part of the JSON form or of equality.
	'''
	def __init__(self, name, finding, finding_type=None, tracking_id=None, tracking_uid=None, reference=None,
			description=None, text=None, location=None, display=None, extra_items=None, series_uid=None, **kwargs):
		'''	Initialize finding

			@input name (highdicom.Code or highdicom.CodedConcept): name of the finding
			@input finding (highdicom.Code or highdicom.CodedConept): finding value
			@input finding_type (str, default=None): measurement type; derived from `tracking_id` when the
				identifier is a known Cornerstone tool string
			@input tracking_id (str, default=None): tracking identifier; the Series Tag tool string when the
				finding type is `series-tag` and none is given
			@input tracking_uid (str, default=None): tracking unique identifier (generated on write when None)
			@input reference (ImageReference or pydicom.Dataset, default=None): referenced image (a
				Referenced SOP Sequence item is accepted)
			@input series_uid (str, default=None): series the finding applies to when `reference` carries none
		'''
		if finding_type is None and tracking_id:
			finding_type = measurement_type_for_tracking_id(tracking_id)
		if tracking_id is None and finding_type:
			tracking_id = tracking_id_for_measurement_type(finding_type)

		super().__init__(object_type=finding_type, **kwargs)
		self._name = name
		self._finding = finding
		self.tracking_id = tracking_id
		self.tracking_uid = tracking_uid
		self.reference = reference
		self.description = description
		self.text = text
		self.location = location
		self.display = display
		self.extra_items = tuple(extra_items or ())

		if series_uid and self.reference is not None and not self.reference.series_uid:
			self.reference = self.reference._replace(series_uid=series_uid)
		self._series_uid = series_uid

		# Links to the model objects of an imaging server (set by the retrieval layer)
		self.series = None
		self.instance = None
		self.sr_instance = None

		# Set by the arrow reader on the value-less finding that stands for a group read without a Finding
		self.is_group_placeholder = False

	@property
	def name(self):
		return self._name

	@property
	def finding(self):
		return self._finding

	@property
	def value(self):
		'''	Code value of the finding.

			@returns str, or None for a value without one
		'''
		return getattr(self.finding, 'value', None)

	@property
	def meaning(self):
		'''	Code meaning of the finding, verbatim.

			@returns str, or None for a value without one
		'''
		return getattr(self.finding, 'meaning', None)

	@property
	def reference(self):
		return self._reference

	@reference.setter
	def reference(self, val):
		'''	Set the image reference. A Referenced SOP Sequence item (dataset or dict) is converted to an
			`ImageReference`.
		'''
		if val is not None and not isinstance(val, ImageReference):
			from ...sr.seriestag import image_reference_from_dataset
			val = image_reference_from_dataset(val)
		self._reference = val

	@property
	def series_uid(self):
		'''	Series Instance UID the finding applies to: that of the image reference when it carries one,
			else the `series_uid` given.

			@returns str, or None
		'''
		if self.reference is not None and self.reference.series_uid:
			return self.reference.series_uid
		return self._series_uid

	@series_uid.setter
	def series_uid(self, val):
		if self.reference is not None:
			self.reference = self.reference._replace(series_uid=val)
		self._series_uid = val

	@property
	def is_series_tag(self):
		'''	Whether the finding is a Series Tag.

			@returns bool
		'''
		return self.type == SONADOR_MEASUREMENT_TYPE_SERIES_TAG

	@property
	def has_group_identity(self):
		'''	Whether the finding is written as its own TID 1501 group: a Series Tag or an arrow.

			@returns bool
		'''
		return self.is_series_tag

	@classmethod
	def series_tag(cls, tag, reference=None, **kwargs):
		'''	Series Tag finding for a tag (a `sonador.imaging.orthanc.tags.Tag`, a Code or a CodedConcept).

			@input tag: tag whose concept is the finding value. A `Tag` model also provides the default
				display colours of the finding from its `Meta` document.
			@input reference (ImageReference, default=None): image the tag was applied on; when None the
				writer references the first instance (`dcm0`) of the reference series.
			@input kwargs: further constructor arguments (`description`, `text`, `location`, `display`,
				`series_uid`, `tracking_uid`)

			@returns Finding (an instance of `cls`)
		'''
		concept = getattr(tag, 'concept', tag)
		if kwargs.get('display') is None and getattr(tag, 'display_color', None):
			kwargs['display'] = tag.display_color
		return cls(DCMSR_FINDING, concept, finding_type=SONADOR_MEASUREMENT_TYPE_SERIES_TAG,
			reference=reference, **kwargs)

	@classmethod
	def from_sr(cls, item, group=None, strict=False, diagnostics=None, **kwargs):
		'''	Build a finding from a Finding content item (CODE) of a measurement group. The nested, flat
			and legacy layouts of the per-finding properties are accepted; repairs are recorded as
			diagnostics (see `sonador.apisettings.sr.seriestag.srparse_finding`).

			@input item (pydicom.Dataset): the Finding content item
			@input group (pydicom.Dataset, default=None): the measurement group holding the item; needed
				to read the legacy layout, where the per-finding properties are group-level siblings
			@input strict (bool, default=False): raise SRDiagnosticError on `warning` and `error`
				diagnostics
			@input diagnostics (list, default=None): list the diagnostics are appended to

			@returns Finding (an instance of `cls`)
		'''
		from ...sr.seriestag import srparse_finding
		return srparse_finding(item, group=group, strict=strict, diagnostics=diagnostics, finding_class=cls, **kwargs)

	def create_sr(self, **kwargs):
		from ...sr import srencode_finding
		return srencode_finding(self, **kwargs)

	def __repr__(self):
		return '%s(%s, tracking_uid=%s)' % (type(self).__name__, self.finding, self.tracking_uid)


class FindingCollection(SRDataObjectCollection):
	'''	Collection of qualitative findings
	'''
	model = Finding
	object_type_attr = 'finding_type'

	@classmethod
	def from_sr(cls, group, strict=False, diagnostics=None, **kwargs):
		'''	Findings of a measurement group (TID 1501): one per Finding content item, with the per-finding
			properties read from the nested, flat or legacy layout.

			@input group (pydicom.Dataset): Measurement Group content item
			@input strict (bool, default=False): raise SRDiagnosticError on `warning` and `error`
				diagnostics
			@input diagnostics (list, default=None): list the diagnostics are appended to

			@returns FindingCollection (an instance of `cls`): empty for a group without findings
		'''
		from ...sr.seriestag import srparse_findings
		return srparse_findings(group, strict=strict, diagnostics=diagnostics, collection_class=cls, **kwargs)

	def create_sr(self, **kwargs):
		'''	Return a DICOM-SR encoded iterator for all findings in the collection
		'''
		return tuple(f.create_sr(**kwargs) for f in self)
