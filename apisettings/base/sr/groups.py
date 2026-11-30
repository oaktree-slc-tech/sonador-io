'''	Measurement class registry and report groups: `measurement_class_for_type` selects the class a document
	reads to; `ReportGroup` (TID 1501) and its variants hold the findings and measurements of one group.
'''
from typing import Sequence, Union

from highdicom.sr.templates import Code, CodedConcept, MeasurementsAndQualitativeEvaluations
from highdicom.sr.value_types import CodeContentItem, NumContentItem, TextContentItem

from ..tracking import measurement_type_for_tracking_id, tracking_identifier_parts

from .core import SRDataCollectionMember, SRDataObjectCollection
from .geometry import ImageCoord, ImageCoordCollection
from .findings import FindingCollection
from .measurements import AngleMeasurement, CobbAngleMeasurement, LengthMeasurement, Measurement
from .circle import CircleMeasurement
from .bidirectional import BidirectionalMeasurement


# Measurement class by measurement type: the factory behind `Measurement.from_sr`
MEASUREMENT_CLASSES = {}


def register_measurement_class(cls):
	'''	Make a measurement class the one read for its `default_type`.

		@input cls (subclass of GeometricMeasurement)
		@returns `cls`
	'''
	MEASUREMENT_CLASSES[cls.default_type] = cls
	return cls


def measurement_class_for_type(measurement_type):
	'''	Class of a measurement type.

		@input measurement_type (str or None): one of `SONADOR_MEASUREMENT_TYPE_*`
		@returns type: the registered class, `Measurement` for any other type
	'''
	return MEASUREMENT_CLASSES.get(measurement_type, Measurement)


for _measurement_class in (LengthMeasurement, AngleMeasurement, CobbAngleMeasurement, CircleMeasurement, BidirectionalMeasurement):
	register_measurement_class(_measurement_class)


class MeasurementCollection(SRDataObjectCollection):
	'''	Collection of measurements.
	'''
	model = Measurement
	object_type_attr = 'measurement_type'

	@classmethod
	def from_sr(cls, group, strict=False, diagnostics=None, **kwargs):
		'''	Measurements of a measurement group (TID 1501), parsed with the group reader: one per group
			routed to a quantitative tool or holding NUM items, none otherwise.

			@input group (pydicom.Dataset): Measurement Group content item
			@input strict (bool, default=False): raise SRDiagnosticError on `warning` and `error` diagnostics
			@input diagnostics (list, default=None): list the diagnostics are appended to

			@returns MeasurementCollection (an instance of `cls`): empty for a group without measurements
		'''
		from ...sr.seriestag import srparse_report_group
		parsed = srparse_report_group(group, strict=strict, diagnostics=diagnostics, **kwargs)
		return cls(list(parsed.measurements) if parsed.measurements is not None else [])

	def create_sr(self, **kwargs):
		'''	Return a DICOM-SR encoded iterator for all measurements in the collection
		'''
		return tuple(m.create_sr(**kwargs) for m in self)


class ReportBaseGroup(SRDataCollectionMember):
	'''	Provides a general structure for grouping data together into a DICOM-SR report section.
	'''
	sr_template = None

	def __init__(self, *args, tracking_id=None, tracking_uid=None, extra_items=None, **kwargs):
		''' Initialize report group

			@input tracking_id (str or highdicom.sr.TrackingIdentifier, default=None): user assigned ID
				for tracking the value in reports
			@input tracking_uid (str, default=None): tracking unique identifier paired with a string
				`tracking_id` (generated on write when None)
			@input extra_items (iterable of pydicom.Dataset, default=None): unmodelled content items read
				from the group, re-emitted after the modelled items on write

			@input sr_template (subclass of highdicom.sr.templates._MeasurementsAndQualitativeEvaluations):
				SR template that should be used to encode the report group. By default, TID-1501 which provide
				support for qualitative findings and quantitative measurements is used.
		'''
		self.sr_template = kwargs.pop('sr_template', self.sr_template)
		self._uid = tracking_id
		self._tracking_uid = tracking_uid
		self.extra_items = tuple(extra_items or ())

		super().__init__(*args, **kwargs)

		if not self.sr_template:
			raise ValueError('Unable to initialize %s, invalid SR template class' % type(self))

	@property
	def uid(self):
		return self._uid

	@property
	def tracking_id(self):
		'''	Human readable tracking identifier of the group.

			@returns str, or None
		'''
		return tracking_identifier_parts(self._uid)[0]

	@property
	def tracking_uid(self):
		'''	Tracking unique identifier of the group.

			@returns str, or None until the group is written when none was assigned
		'''
		return tracking_identifier_parts(self._uid)[1] or self._tracking_uid

	def create_sr(self, *args, **kwargs):
		from ...sr import srencode_report_group
		if not self.uid:
			raise ValueError('A user defined tracking ID is required to create a DICOM-SR instance.')

		return srencode_report_group(self.uid, sr_template=self.sr_template, tracking_uid=self._tracking_uid,
			extra_items=self.extra_items, **kwargs)


class ReportMetaGroup(ReportBaseGroup):
	'''	Provides a general structure for metadata, coded concepts, and other information
		to be added to a report template.
	'''
	def __init__(self, meta:Sequence[Union[TextContentItem,NumContentItem,CodeContentItem]], *args, **kwargs):
		'''	Initialize report group

			@input meta (iterable of highdicom.ContentItem instances): content items to be added to
				the report group.
		'''
		self._meta = meta
		super().__init__(*args, **kwargs)

	@property
	def meta(self):
		return self._meta

	@property
	def sr_template(self):
		'''	Dynamic property for retrieving the SR template. Required by Sonaor in order
			to prevent circular imports. Uses sonador.imaging.sr.helpers.encoding.ReportMetaGroup
			as the default SR template.
		'''
		if getattr(self, '_sr_template', None):
			return self._sr_template

		from ....imaging.helpers.sr.encoding import ReportMetaGroup as DcmReportMetaGroup
		return DcmReportMetaGroup

	@sr_template.setter
	def sr_template(self, val):
		self._sr_template = val

	def create_sr(self, **kwargs):
		return super().create_sr(meta=self.meta, **kwargs)


class ReportGroup(ReportBaseGroup):
	'''	Groups quantitative measurements and qualitative findings together into a report section.
		(Provides a simplified implementation of DICOM-SR TID:1501.)
	'''
	sr_template = MeasurementsAndQualitativeEvaluations

	def __init__(self, *args, findings:FindingCollection=None, measurements:MeasurementCollection=None,
			finding_type=None, finding_sites=None, finding_category=None, algorithm=None, method=None, ref_value=None, **kwargs):
		'''	Initialize report group	
	
			@input tracking_id (default=None): user assigned ID for tracking the value in reports
			@input finding_type (highdicom.Code or highdicom.CodedConcept, default=None): type of observed
				finding associated with the group
			@input finding_category (highdicom.Code or highdicom.CodedConcept, default=None): category
				of the observed findings (eg, anatomic structure or morphologically abnormal structure)
			@input measurements (MeasurementCollection, default=None): measurements to be added to the group
			@input findings (FindingCollection, default=None): findings to be added to the group
			@input algorithm (default=None): description of the algorithm used for making the measurement or findings.
				(Findings and measurement may futher have their own algorithm descriptions embedded.)
			@input finding_sites (default=None): coded description of one or more anatomic locations 
				associated with the measurement and findings
			@input ref_value (default=None): reference real world value map
		'''
		# Data properties
		self._finding_category = finding_category
		self._measurements = measurements
		self._findings = findings
		self._algorithm = algorithm
		self._method = method
		self._finding_sites = finding_sites
		self._val_ref = ref_value

		super().__init__(*args, object_type=finding_type, **kwargs)

	@property
	def finding_category(self):
		return self._finding_category

	@property
	def measurements(self):
		return self._measurements

	@property
	def findings(self):
		return self._findings

	@property
	def algorithm(self):
		return self._algorithm

	@property
	def method(self):
		return self._method

	@property
	def finding_sites(self):
		return self._finding_sites

	@property
	def ref_value(self):
		return self._val_ref

	@property
	def measurement_type(self):
		'''	Measurement type the group routes to by its tracking identifier.

			@returns str (`SONADOR_MEASUREMENT_TYPE_*`), or None for a generic group
		'''
		return measurement_type_for_tracking_id(self.tracking_id)

	@classmethod
	def from_sr(cls, group, strict=False, diagnostics=None, **kwargs):
		'''	Build a report group from a Measurement Group content item (TID 1501): the tracking identifier
			and UID, the findings (`Finding.from_sr`), the measurement (`Measurement.from_sr`), and every
			other child preserved as `extra_items`.

			@input group (pydicom.Dataset): Measurement Group content item
			@input strict (bool, default=False): raise SRDiagnosticError on `warning` and `error`
				diagnostics
			@input diagnostics (list, default=None): list the diagnostics are appended to

			@returns ReportGroup (an instance of `cls`)
		'''
		from ...sr.seriestag import srparse_report_group
		return srparse_report_group(group, strict=strict, diagnostics=diagnostics, group_class=cls, **kwargs)

	def create_sr(self, **kwargs):
		# A parsed group carries its finding type on the Finding items themselves; a group created in
		# Python with `finding_type` keeps the TID 1501 "Finding" item highdicom writes for it.
		finding_type = self.type if isinstance(self.type, (Code, CodedConcept)) else None
		return super().create_sr(
			measurements=self.measurements, findings=self.findings, referenced_real_world_value_map=self.ref_value,
			method=self.method, algorithm_id=self.algorithm, finding_type=finding_type, finding_category=self.finding_category,
			finding_sites=self.finding_sites, **kwargs)


class VolumePointCollectionGroup(ReportGroup):
	'''	Specialized report group (container) which is able to encode spatial points and associated measurements/findings.
		Extension of DICOM-SR TID:1501. (Uses TID:Sonador-1001 DICOM-SR template by default.)

		Superseded by `LandmarkSet` for named points: new documents should hold landmark sets. Groups of this kind
		that a document already holds are read as legacy landmark sets and migrated when edited.
	'''
	def __init__(self, *args, points:Sequence[Union[ImageCoord,ImageCoordCollection]]=None, **kwargs):
		'''	Initialize report group.
			(Refer to sonador.apisettings.ReportGroup for full list of init arguments.)

			@input points (iterable of ImageCoordCollection or ImageCoord instances)
		'''
		super().__init__(*args, **kwargs)
		self._points = points

	@property
	def points(self):
		return self._points

	@property
	def sr_template(self):
		'''	Dynamic property for retrieving the SR template. Required by Sonaor in order
			to prevent circular imports. Uses sonador.imaging.sr.helpers.encoding.VolumetricPointCollection
			as the default SR template.
		'''
		if getattr(self, '_sr_template', None):
			return self._sr_template

		from ....imaging.helpers.sr.encoding import VolumetricPointCollection
		return VolumetricPointCollection

	@sr_template.setter
	def sr_template(self, val):
		self._sr_template = val		

	@property
	def frame_uids(self):
		'''	Frames named by the group's points, in order, without repetition; None for points that name none.

			@returns list of str or None
		'''
		found = []
		for p in (self.points or []):
			if p.frame_uid not in found:
				found.append(p.frame_uid)
		return found

	def create_sr(self, frame_uid=None, **kwargs):
		'''	Point collection group, each point or collection in its own frame or, without one, in `frame_uid`.

			@input frame_uid (str, default=None): frame of points that name none (a report passes its primary)
			@raises ValueError for points with no frame and no `frame_uid`
		'''
		return super().create_sr(points=[p.create_sr(frame_uid=frame_uid) for p in self.points], **kwargs)


class ReportGroupCollection(SRDataObjectCollection):
	'''	Collection of report groups
	'''
	basemodel = ReportBaseGroup
	model = ReportGroup
	object_type_attr = 'finding_type'

	def create_sr(self, **kwargs):
		'''	Create a DICOM-SR content iterable of all groups in the collection
		'''
		return tuple(g.create_sr(**kwargs) for g in self)

	def _init_collection_modelinstance(self, *args, **kwargs):
		'''	Initialize collection model instance. If `points` is in the list of
			arguments, return a VolumePointCollectionGroup instance rather than the
			default model type associated with the collection.
		'''
		if 'points' in kwargs:
			return VolumePointCollectionGroup(*args, **kwargs)
		elif 'meta' in kwargs:
			return ReportMetaGroup(*args, **kwargs)

		return super()._init_collection_modelinstance(*args, **kwargs)


EUCLID_COORD_ORIGIN = ImageCoord(0, 0, 0)
