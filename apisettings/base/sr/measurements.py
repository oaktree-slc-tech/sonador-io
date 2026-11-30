'''	Quantitative measurements: `Geometry` (the coordinates of a measurement in the image or the patient
	domain), `Measurement` (a NUM item with its values and geometry) and the typed Length, Angle and Cobb
	angle tools on `GeometricMeasurement`.
'''
import math, numbers, numpy as np
from collections import OrderedDict, namedtuple
from typing import Union

from highdicom.sr.templates import Code

from ..constants import DCMSR_UNITS_ANGLE_DEGREE, DCMSR_UNITS_MM, SONADOR_MEASUREMENT_TYPE_ANGLE, SONADOR_MEASUREMENT_TYPE_COBB_ANGLE, \
	SONADOR_MEASUREMENT_TYPE_LENGTH
from ..diagnostics import SRDiagnostic, SRDiagnosticError, SR_CONDITION_DEGENERATE_GEOMETRY, SR_CONDITION_MEASUREMENT_NOT_COMPUTABLE, \
	SR_CONDITION_MEASUREMENT_UNCALIBRATED, SR_DIAGNOSTIC_ERROR, SR_DIAGNOSTIC_INFO, sr_diagnostic
from ..tracking import measurement_type_for_tracking_id, tracking_id_for_measurement_type, tracking_identifier_parts

from .core import SRDataCollectionMember
from .geometry import ImageCoord, PixelCoord
from .frames import ImageReference
from .findings import _DisplayAttributesMixin, _DocumentTimepointMixin


# Quantitative measurements

DCMSR_GEOMETRY_DOMAIN_IMAGE = 'image'
DCMSR_GEOMETRY_DOMAIN_PATIENT = 'patient'
DCMSR_GRAPHIC_POLYLINE = 'POLYLINE'

# Uncalibrated image measurements are stored in pixels, under the unit code dcmjs writes
DCMSR_UNITS_PIXEL = Code('1', 'UCUM', 'px')

# Concept names written for the quantitative tools: SCT for every quantitative concept (readers also
# accept the SRT equivalents, `sonador.apisettings.sr.measurements.DCMSR_MEASUREMENT_CONCEPTS`)
DCMSR_CONCEPT_LENGTH = Code('410668003', 'SCT', 'Length')
DCMSR_CONCEPT_COBB_ANGLE = Code('285285000', 'SCT', 'Cobb angle')

# A coordinate difference below this is treated as coincident points
DCMSR_GEOMETRY_COINCIDENT_TOLERANCE = 1e-6


def drawing_plane_vectors(plane):
	'''	Normalise a drawing plane to two 3-vectors of floats, width direction then height direction.
		Only the form is checked here; unit length, perpendicularity and the distance of the points
		are checked when the measurement is written
		(`sonador.apisettings.sr.measurements.drawing_plane_failed_check`).

		@input plane (pair of 3-vectors: tuples, lists, numpy arrays or `ImageCoord`; or 6 numbers in Image
			Orientation (Patient) order): the drawing plane

		@returns tuple (ImageCoord, ImageCoord): the unitless width and height directions
		@raises ValueError for another shape or a value that is not finite
	'''
	values = [v for vector in plane for v in (vector if isinstance(vector, (list, tuple, np.ndarray, ImageCoord)) else (vector,))]
	try:
		values = [float(v) for v in values]
	except (TypeError, ValueError):
		raise ValueError('A drawing plane is two 3-vectors (width, height) of numbers: %r' % (plane,))
	if len(values) != 6:
		raise ValueError('A drawing plane is two 3-vectors (width, height); got %d values' % len(values))
	if not all(math.isfinite(v) for v in values):
		raise ValueError('Drawing plane values must be finite: %r' % (values,))
	return ImageCoord(*values[:3]), ImageCoord(*values[3:])


class Geometry(namedtuple('Geometry', ('domain', 'graphic_type', 'points', 'reference', 'frame_uid'))):
	'''	Coordinates a measurement was made from. The domain read from a document is the domain written
		back: image coordinates are never promoted to patient coordinates.

		@property domain (str): `DCMSR_GEOMETRY_DOMAIN_IMAGE` (SCOORD) or `DCMSR_GEOMETRY_DOMAIN_PATIENT`
			(SCOORD3D)
		@property graphic_type (str): DICOM graphic type (`POLYLINE`, `CIRCLE`, `ELLIPSE`, ...)
		@property points (tuple of PixelCoord or tuple of ImageCoord): ordered points as drawn: `(column, row)`
			pixel positions (`PixelCoord`) or `(x, y, z)` patient positions in millimetres (`ImageCoord`)
		@property reference (ImageReference or None): referenced SOP instance and frame of the image
			domain; None in the patient domain
		@property frame_uid (str or None): Frame of Reference UID the patient-domain points are stored in (the
			SCOORD3D `ReferencedFrameOfReferenceUID`): an imaging-backed or an application frame; None in the
			image domain. A measurement or arrow stamps its `frame_of_reference_uid` on the geometry it returns.
		@property array (numpy.ndarray): the points as a new float array of shape `(N, 2)` or `(N, 3)`
	'''
	__slots__ = ()

	def __new__(cls, domain, graphic_type, points, reference=None, frame_uid=None):
		'''	Validate and normalise the coordinates.

			@input domain (str): `DCMSR_GEOMETRY_DOMAIN_IMAGE` or `DCMSR_GEOMETRY_DOMAIN_PATIENT`
			@input graphic_type (str): DICOM graphic type
			@input points (iterable of points: tuples, lists, numpy arrays, `PixelCoord` or `ImageCoord`):
				ordered points. They are stored as `PixelCoord` (image domain) or `ImageCoord` (patient domain);
				the SR attributes of an input `ImageCoord` (frame, name, point type) are not kept.
			@input reference (ImageReference, default=None): image the points were drawn on
			@input frame_uid (str, default=None): frame of patient-domain points; ignored in the image domain

			@returns Geometry
			@raises ValueError for an unknown domain, points of the wrong dimension for the domain, or a
				coordinate that is not finite
		'''
		if domain not in (DCMSR_GEOMETRY_DOMAIN_IMAGE, DCMSR_GEOMETRY_DOMAIN_PATIENT):
			raise ValueError('Unknown geometry domain: %s' % domain)
		dimension = 2 if domain == DCMSR_GEOMETRY_DOMAIN_IMAGE else 3
		values = tuple(tuple(float(c) for c in point) for point in points)
		if any(len(point) != dimension for point in values):
			raise ValueError('%s-domain points must have %d coordinates' % (domain, dimension))
		if not all(math.isfinite(c) for point in values for c in point):
			raise ValueError('Measurement coordinates must be finite: %s' % (values,))
		point_class = PixelCoord if dimension == 2 else ImageCoord
		frame_uid = str(frame_uid) if (frame_uid and dimension == 3) else None
		return super().__new__(cls, domain, str(graphic_type), tuple(point_class(*point) for point in values), reference, frame_uid)

	def _replace(self, **kwargs):
		'''	Same geometry with some fields replaced, validated and normalised like a new one.

			@input kwargs: `domain`, `graphic_type`, `points`, `reference` or `frame_uid`
			@returns Geometry
		'''
		fields = self._asdict()
		fields.update(kwargs)
		return type(self)(**fields)

	@property
	def array(self):
		'''	The points as a new float array on every access; writing into it leaves the geometry unchanged.

			@returns numpy.ndarray of shape `(N, 2)` (image domain) or `(N, 3)` (patient domain); `(0, 2)` or
				`(0, 3)` without points
		'''
		return np.array([tuple(point) for point in self.points], dtype=float).reshape(-1, 2 if self.is_image else 3)

	@property
	def is_image(self):
		return self.domain == DCMSR_GEOMETRY_DOMAIN_IMAGE

	@property
	def is_patient(self):
		return self.domain == DCMSR_GEOMETRY_DOMAIN_PATIENT

	def with_points(self, points):
		'''	Same geometry with other points.

			@input points (iterable of sequences of numbers): the new points
			@returns Geometry
		'''
		return type(self)(self.domain, self.graphic_type, points, self.reference, self.frame_uid)


def _stamp_frame(geometry, frame_uid):
	'''	Geometry whose patient-domain points name `frame_uid`.

		@input geometry (Geometry or None)
		@input frame_uid (str or None): the owner's Frame of Reference UID
		@returns Geometry or None: `geometry` itself when it already names that frame
	'''
	if geometry is None or not geometry.is_patient or geometry.frame_uid == (str(frame_uid) if frame_uid else None):
		return geometry
	return geometry._replace(frame_uid=frame_uid)


class ImageFrameGeometry(namedtuple('ImageFrameGeometry', ('position', 'orientation', 'pixel_spacing', 'pixel_aspect'))):
	'''	Spatial calibration of one image frame, used to compute the physical size of image-domain
		measurements. `sonador.apisettings.sr.measurements.image_frame_geometry` reads it from an image
		header.

		@property position (tuple of 3 float or None): Image Position (Patient)
		@property orientation (tuple of 6 float or None): Image Orientation (Patient), row direction then
			column direction
		@property pixel_spacing (tuple of 2 float or None): Pixel Spacing, the spacing between rows then
			the spacing between columns; None for an uncalibrated frame
		@property pixel_aspect (float or None): ratio of row to column spacing of an uncalibrated frame
			when its header declares one; None when unknown
	'''
	__slots__ = ()

	def __new__(cls, position=None, orientation=None, pixel_spacing=None, pixel_aspect=None):
		return super().__new__(cls, position, orientation, pixel_spacing, pixel_aspect)

	@property
	def is_usable(self):
		'''	Whether the frame's values can be calculated with: every value finite, spacing and aspect
			positive, and the orientation two perpendicular unit vectors (to 1 part in 100).

			@returns bool
		'''
		aspect = () if self.pixel_aspect is None else (self.pixel_aspect,)
		values = tuple(self.position or ()) + tuple(self.orientation or ()) + tuple(self.pixel_spacing or ()) + aspect
		if not all(math.isfinite(v) for v in values):
			return False
		if any(v <= 0 for v in tuple(self.pixel_spacing or ()) + aspect):
			return False
		if self.orientation is not None:
			row, column = np.asarray(self.orientation[:3]), np.asarray(self.orientation[3:])
			if abs(np.linalg.norm(row) - 1.0) > 0.01 or abs(np.linalg.norm(column) - 1.0) > 0.01 or abs(row.dot(column)) > 0.01:
				return False
		return True

	@property
	def is_calibrated(self):
		'''	Whether the frame gives physical sizes: usable values with a Pixel Spacing.

			@returns bool
		'''
		return self.pixel_spacing is not None and self.is_usable

	@property
	def is_isotropic(self):
		'''	Whether an uncalibrated frame is known to have square pixels.

			@returns bool: False when the aspect is anisotropic or unknown, or the frame is not usable
		'''
		return self.is_usable and self.pixel_aspect is not None and abs(self.pixel_aspect - 1.0) < 1e-6

	def patient_point(self, column, row):
		'''	Patient coordinates of a pixel position. Row spacing applies along the column direction and
			column spacing along the row direction, so anisotropic spacing is honoured. The SCOORD
			origin is the outer corner of the first pixel, half a pixel from Image Position (Patient).
			A frame without position or orientation uses the patient origin and axes, which leaves
			distances and angles unchanged.

			@input column, row (float): pixel position
			@returns ImageCoord: the position in patient coordinates, in millimetres
			@raises ValueError for a frame without a usable Pixel Spacing
		'''
		if not self.is_calibrated:
			raise ValueError('Image frame without a usable Pixel Spacing has no patient coordinates')
		position = self.position or (0.0, 0.0, 0.0)
		orientation = self.orientation or (1.0, 0.0, 0.0, 0.0, 1.0, 0.0)
		row_spacing, column_spacing = self.pixel_spacing
		return ImageCoord(*(float(position[i] + (column - 0.5) * column_spacing * orientation[i]
			+ (row - 0.5) * row_spacing * orientation[i + 3]) for i in range(3)))


# Another NUM item of a measurement group, beside the primary value: its concept, value and unit,
# and the content item it was read from (children included), None for one created in Python
MeasurementValue = namedtuple('MeasurementValue', ('name', 'value', 'unit', 'item'))
MeasurementValue.__new__.__defaults__ = (None,)


class Measurement(_DocumentTimepointMixin, _DisplayAttributesMixin, SRDataCollectionMember):
	'''	Numerical measurement associated with a resource: a simplified implementation of DICOM-SR
		TID 300, extended with the identity, property and link attributes a `Finding` carries.

		Only `value` and `unit` are required within Sonador; persisting to DICOM-SR also needs `name`. A
		measurement with a string `tracking_id` is written as its own TID 1501 measurement group; one
		without is written to the report's primary group.

		@property value (number): measured value
		@property unit (highdicom.Code or highdicom.CodedConcept): measurement unit
		@property values (OrderedDict): the other NUM items of the measurement group, as `MeasurementValue`,
			keyed by concept: `(code value, scheme designator)`, or for a NUM with a Derivation
			`(code value, scheme designator, derivation code value, derivation scheme designator)`.
			Re-emitted as read unless replaced.
		@property uid: tracking identifier as given (a string or a highdicom `TrackingIdentifier`)
		@property tracking_id (str or None): human readable tracking identifier
		@property tracking_uid (str or None): tracking unique identifier, stable across revisions
		@property type (str or None): measurement type (`SONADOR_MEASUREMENT_TYPE_*`)
		@property geometry (Geometry or None): coordinates of the measurement
		@property reference (ImageReference or None): image the measurement was made on. Required in
			the image domain, optional in the patient domain, where it is not written to the document.
		@property frame_of_reference_uid (str or None): Frame of Reference of the imaging series
		@property series_uid (str or None): imaging series the measurement belongs to
		@property description, text, location (str or None): extended meta attributes; `description`
			is the label
		@property views (tuple of str): views the measurement was created in
		@property drawing_plane (tuple of two 3-tuples of float, or None): orientation of the view a
			patient-domain measurement was drawn in, width direction then height direction in patient
			coordinates; settable, refused for image-domain geometry. A value read from a document
			keeps its text (`drawing_plane_text`) and is written back verbatim until it is replaced;
			a value read that is malformed reads as None and is written back as read.
		@property display (DisplayAttributes or None): display attributes
		@property extra_items (tuple of pydicom.Dataset): unmodelled children of the NUM item, re-emitted
			under it
		@property finding_sites (tuple or None): finding sites under the NUM item
		@property group_finding_sites (tuple of CodedConcept): coded finding sites read from the group
			level of a document (read only: the items stay in the group's `extra_items`)
		@property series, instance, sr_instance: model objects the measurement was aligned with when
			retrieved from an imaging server (`ImagingSeries`, `DcmInstance`, `DcmSRInstance`)
	'''
	def __init__(self, val:Union[int,float,numbers.Number], unit=DCMSR_UNITS_MM, name=None, measurement_type=None,
			qualifier=None, tracking_id=None, algorithm=None, derivation=None,  method=None,
			finding_sites=None, properties=None, ref_images=None, ref_value=None, tracking_uid=None, reference=None,
			geometry=None, frame_of_reference_uid=None, series_uid=None, description=None, text=None, location=None,
			views=None, display=None, extra_items=None, values=None, group_finding_sites=None, drawing_plane=None, **kwargs):
		'''	Initialize measurement

			@input val (numbers.Number): numeric measurement value
			@input unit (highdicom.Code or highdicom.CodedConcept, default='mm'): Unit of measurement
			@input name (highdicom.Code or highdicom.CodedConcept, default=None): Name of the measurement
			@input measurement_type (str, default=the type `tracking_id` routes to): measurement type
			@input qualifier (highdicom.Code or highdicom.CodedConcept, default=None):
				Qualification of numeric measurement value or qualitative description.
			@input tracking_id (str or highdicom.sr.TrackingIdentifier, default=None): a string is the
				tracking identifier of the measurement's own group; a `TrackingIdentifier` is written
				under the NUM item
			@input tracking_uid (str, default=None): tracking unique identifier paired with a string
				`tracking_id` (generated on write when None)
			@input algorithm (default=None): description of the algoithm used for making the measurement
			@input derivation (dault=None): how the value was computed
			@input method (default=None): measurement method
			@input finding_sites (default=None): coded description of one or more anatomic locations
				associated with the measurement
			@input properties (default=None): meaurement properties, including evaluations of significance,
				relationship to a reference population, and its range.
			@input ref_images (default=None): referenced images which were used as source for the meaurement
			@input ref_value (default=None): reference real world value map
			@input reference (ImageReference or pydicom.Dataset, default=None): referenced image
			@input geometry (Geometry, default=None): coordinates of the measurement
			@input frame_of_reference_uid (str, default=None): Frame of Reference of the imaging series
			@input series_uid (str, default=None): series the measurement belongs to when `reference`
				carries none; for a patient-domain measurement, the imaging series written as its source
				series
			@input description, text, location (str, default=None): extended meta attributes
			@input views (iterable of str, default=None): views the measurement was created in
			@input display (DisplayAttributes or colour-role dict, default=None): display attributes
			@input extra_items (iterable of pydicom.Dataset, default=None): preserved children of the NUM item
			@input values (mapping, default=None): the other NUM items of the group (`MeasurementValue`)
			@input group_finding_sites (iterable of CodedConcept, default=None): group-level finding sites read
			@input drawing_plane (pair of 3-vectors, default=None): orientation of the view a patient-domain
				measurement was drawn in (width, height)

			@raises ValueError for a `drawing_plane` of another shape, or on geometry that is not in the
				patient domain
		'''
		if measurement_type is None and isinstance(tracking_id, str):
			measurement_type = measurement_type_for_tracking_id(tracking_id)

		super().__init__(object_type=measurement_type, **kwargs)
		self._val = val
		self._unit = unit
		self._name = name
		self._qualifier = qualifier
		self._uid = tracking_id
		self._tracking_uid = tracking_uid
		self._algorithm = algorithm
		self._derivation = derivation
		self._method = method
		self._finding_sites = finding_sites
		self._properties = properties
		self._img_refs = ref_images
		self._val_ref = ref_value

		self._geometry = geometry
		self._reference = None
		if reference is not None:
			self.reference = reference
		self.frame_of_reference_uid = frame_of_reference_uid or (geometry.frame_uid if geometry is not None else None)
		self._series_uid = series_uid
		self.description = description
		self.text = text
		self.location = location
		self.views = tuple(views or ())
		self.display = display
		self.extra_items = tuple(extra_items or ())
		self.values = OrderedDict(values or ())
		self.group_finding_sites = tuple(group_finding_sites or ())

		# Parsed state: what the document held, so that an unchanged measurement is written verbatim
		self._parsed_value = None
		self._parsed_points = None
		self._parsed_reference = None
		self._stored_value_item = None
		self._source_coordinates = None
		self._parsed_views = None
		self._parsed_series_uid = None
		self._drawing_plane = None
		self._drawing_plane_text = None
		if drawing_plane is not None:
			self.drawing_plane = drawing_plane

		# Links to the model objects of an imaging server (set by the retrieval layer)
		self.series = None
		self.instance = None
		self.sr_instance = None

	@property
	def value(self):
		return self._val

	@value.setter
	def value(self, val):
		self._val = val

	@property
	def unit(self):
		return self._unit

	@property
	def uid(self):
		return self._uid

	@property
	def tracking_id(self):
		'''	Human readable tracking identifier.

			@returns str, or None
		'''
		return tracking_identifier_parts(self._uid)[0]

	@tracking_id.setter
	def tracking_id(self, val):
		self._uid = val

	@property
	def tracking_uid(self):
		'''	Tracking unique identifier.

			@returns str, or None until written when none was assigned
		'''
		return tracking_identifier_parts(self._uid)[1] or self._tracking_uid

	@tracking_uid.setter
	def tracking_uid(self, val):
		self._tracking_uid = val

	@property
	def has_group_identity(self):
		'''	Whether the measurement is written as its own TID 1501 group.

			@returns bool: True for a string tracking identifier
		'''
		return isinstance(self._uid, str)

	@property
	def qualifier(self):
		return self._qualifier

	@property
	def name(self):
		return self._name

	@property
	def algorithm(self):
		return self._algorithm

	@property
	def derivation(self):
		return self._derivation

	@property
	def method(self):
		return self._method

	@property
	def finding_sites(self):
		return self._finding_sites

	@property
	def properties(self):
		return self._properties

	@property
	def ref_images(self):
		return self._img_refs

	@property
	def ref_value(self):
		return self._val_ref

	@property
	def geometry(self):
		'''	Coordinates of the measurement, with `frame_of_reference_uid` as the frame of patient-domain points.

			@returns Geometry or None
		'''
		self._geometry = _stamp_frame(self._geometry, self.frame_of_reference_uid)
		return self._geometry

	@geometry.setter
	def geometry(self, val):
		self._check_geometry(val)
		if self._drawing_plane is not None and (val is None or not val.is_patient):
			raise ValueError('A measurement with a drawing plane needs patient-domain geometry; clear `drawing_plane` first')
		if val is not None and val.frame_uid:
			self.frame_of_reference_uid = val.frame_uid
		self._geometry = val

	@property
	def drawing_plane(self):
		'''	Orientation of the view the measurement was drawn in.

			@returns
				- tuple (width, height) of two `ImageCoord`: unitless directions
				- None when absent, or when the value read from the document is malformed
		'''
		return self._drawing_plane

	@drawing_plane.setter
	def drawing_plane(self, val):
		'''	Set the drawing plane of a patient-domain measurement. The text read from a document, if
			any, is dropped: the new value is written in the formatted form.

			@raises ValueError for a value of another shape, or for a measurement whose geometry is not
				in the patient domain
		'''
		if val is not None:
			if self._geometry is None or not self._geometry.is_patient:
				raise ValueError('A drawing plane applies to patient-domain geometry only')
			val = drawing_plane_vectors(val)
		self._drawing_plane = val
		self._drawing_plane_text = None

	@property
	def drawing_plane_text(self):
		'''	Drawing-plane text read from the document, while the value has not been replaced.

			@returns str, or None for a measurement created in Python or a replaced value
		'''
		return self._drawing_plane_text

	def _set_parsed_drawing_plane(self, plane, text):
		'''	Record the drawing plane read from a document: the vectors (None when malformed) and the
			text, written back verbatim.

			@input plane (tuple of two ImageCoord, or None): the valid value
			@input text (str): the text as read
		'''
		self._drawing_plane = plane
		self._drawing_plane_text = text

	def _check_geometry(self, geometry):
		'''	Hook for a class that constrains its geometry. The base class accepts any.

			@input geometry (Geometry or None): the geometry being assigned
		'''

	@property
	def reference(self):
		'''	Referenced image: that of the geometry in the image domain, else the one given.

			@returns ImageReference, or None
		'''
		if self._geometry is not None and self._geometry.is_image:
			return self._geometry.reference
		return self._reference

	@reference.setter
	def reference(self, val):
		'''	Set the image reference. A Referenced SOP Sequence item (dataset or dict) is converted to an
			`ImageReference`.
		'''
		if val is not None and not isinstance(val, ImageReference):
			from ...sr.seriestag import image_reference_from_dataset
			val = image_reference_from_dataset(val)
		if self._geometry is not None and self._geometry.is_image:
			self._geometry = self._geometry._replace(reference=val)
		else:
			self._reference = val

	@property
	def series_uid(self):
		'''	Series Instance UID the measurement belongs to: that of the image reference when it carries
			one, else the `series_uid` given.

			@returns str, or None
		'''
		reference = self.reference
		if reference is not None and reference.series_uid:
			return reference.series_uid
		return self._series_uid

	@series_uid.setter
	def series_uid(self, val):
		if self.reference is not None:
			self.reference = self.reference._replace(series_uid=val)
		self._series_uid = val

	def _mark_parsed(self, stored_value_item=None, source_coordinates=None):
		'''	Record the state read from a document, against which later edits are detected.

			@input stored_value_item (pydicom.Dataset, default=None): the Measured Value Sequence item
			@input source_coordinates (pydicom.Dataset, default=None): the SCOORD or SCOORD3D item
		'''
		self._parsed_value = self._val
		self._stored_value_item = stored_value_item
		self._source_coordinates = source_coordinates
		self._parsed_views = tuple(self.views)
		self._parsed_series_uid = self._series_uid
		if self._geometry is not None:
			self._parsed_points = self._geometry.points
			self._parsed_reference = self._reference_key()

	def _reference_key(self):
		reference = self.reference
		return None if reference is None else (reference.sop_instance_uid, reference.frame_number)

	@property
	def is_parsed(self):
		'''	Whether the measurement holds the state of a document it was read from.

			@returns bool
		'''
		return self._stored_value_item is not None or self._parsed_points is not None

	@property
	def keeps_stored_value(self):
		'''	Whether a write re-emits the value read from the document verbatim.

			@returns bool: True for a parsed value that was not replaced
		'''
		return self._stored_value_item is not None and self._val == self._parsed_value

	@property
	def source_coordinates(self):
		'''	Coordinate item the measurement was read from, while it can still hold the geometry (same
			value type and graphic type). A write updates the points, the Frame of Reference and the
			image reference of a copy, so that the rest of the item survives.

			@returns pydicom.Dataset, or None
		'''
		source, geometry = self._source_coordinates, self._geometry
		if source is None or geometry is None:
			return None
		if source.get('ValueType') != ('SCOORD3D' if geometry.is_patient else 'SCOORD') or source.get('GraphicType') != geometry.graphic_type:
			return None
		return source

	@property
	def parsed_views(self):
		'''	View values read from the document.

			@returns tuple of str: empty for a measurement created in Python
		'''
		return self._parsed_views or ()

	@property
	def parsed_series_uid(self):
		'''	Source series read from the document (`Sonador-Measurement.Source-Series`).

			@returns str, or None
		'''
		return self._parsed_series_uid

	@property
	def reference_changed(self):
		'''	Whether the referenced SOP instance or frame differs from the one read from the document.

			@returns bool: False for a measurement created in Python
		'''
		return self._parsed_points is not None and self._reference_key() != self._parsed_reference

	@property
	def stored_value_item(self):
		'''	Measured Value Sequence item read from the document, while the value has not been replaced.

			@returns pydicom.Dataset, or None
		'''
		return self._stored_value_item if self._val == self._parsed_value else None

	def resolve_value(self, diagnostics=None):
		'''	Value and unit written for the measurement.

			@input diagnostics (list, default=None): list the diagnostics are appended to

			@returns tuple (number, unit)
			@raises SRDiagnosticError for a value that is not finite (`measurement-not-computable`)
		'''
		if isinstance(self._val, numbers.Number) and not math.isfinite(self._val):
			raise SRDiagnosticError(SRDiagnostic(SR_DIAGNOSTIC_ERROR, SR_CONDITION_MEASUREMENT_NOT_COMPUTABLE, None, self.tracking_uid,
				'Measurement value %s is not finite and cannot be written' % self._val))
		return self._val, self._unit

	@classmethod
	def from_sr(cls, item, group=None, strict=False, diagnostics=None, calibrations=None, **kwargs):
		'''	Build a measurement from a NUM content item. Called on `Measurement`, the class comes from
			the tracking identifier and a NUM group with an unknown identifier is a generic `Measurement`.
			Called on a subclass, that subclass is requested: the parser still falls back to a generic
			`Measurement` when the concept or the geometry is not one the tool can use. See
			`sonador.apisettings.sr.measurements.srparse_measurement`.

			@input item (pydicom.Dataset): the NUM content item
			@input group (pydicom.Dataset, default=None): the measurement group holding the item; gives
				the tracking identifiers, the other NUM items and the legacy group-level properties
			@input strict (bool, default=False): raise SRDiagnosticError on `warning` and `error` diagnostics
			@input diagnostics (list, default=None): list the diagnostics are appended to
			@input calibrations (mapping, default=None): `ImageFrameGeometry` by SOP Instance UID or
				`(SOP Instance UID, frame number)`, used to verify image-domain stored values

			@returns
				- the class selected, or a generic Measurement after the fallback above
				- None for a typed NUM item with neither a value nor usable coordinates, or a generic NUM
					item without a value: such an item stays preserved in its group
		'''
		from ...sr.measurements import srparse_measurement
		return srparse_measurement(item, group=group, strict=strict, diagnostics=diagnostics, calibrations=calibrations,
			measurement_class=None if cls is Measurement else cls, **kwargs)

	def create_sr(self, **kwargs):
		from ...sr import srencode_measurement
		return srencode_measurement(self, **kwargs)

	def __repr__(self):
		return '%s(%s, tracking_uid=%s)' % (type(self).__name__, self.value, self.tracking_uid)


class GeometricMeasurement(Measurement):
	'''	Measurement whose value follows from its coordinates. The stored NUM value of a document is
		authoritative; a new measurement computes its value at write; a measurement whose points
		were edited since it was read recomputes at write; degenerate geometry is refused at write.
		Subclasses state the tool (`default_type`), the concept and the number of encoded points.

		Patient-domain points are in millimetres in the frame `frame_of_reference_uid` names: the imaging
		series' Frame of Reference or an application frame of the report (`FrameGraph`). Points supplied in
		another frame can be converted once, at construction, with `transform`; the report then records the
		transform as an edge from its source frame to the target the caller gave.

		@property points (tuple of PixelCoord or tuple of ImageCoord): the ordered encoded points, `(column, row)`
			pixels or `(x, y, z)` millimetres; settable with any sequence of points (tuples, lists, numpy arrays
			or the point classes)
		@property array (numpy.ndarray): the points as a new float array of shape `(N, 2)` or `(N, 3)`
		@property calibration (ImageFrameGeometry or None): spatial calibration of the referenced frame,
			used to compute a new or edited image-domain value. Assigning it enables that computation and
			does not change or check a stored value; `calibrations` passed to `from_sr` verify at parse.
	'''
	default_type = None
	default_name = None
	default_unit = DCMSR_UNITS_MM
	point_count = None
	graphic_type = DCMSR_GRAPHIC_POLYLINE

	def __init__(self, points=None, geometry=None, transform=None, reference=None, frame_of_reference_uid=None, calibration=None,
			name=None, unit=None, tracking_id=None, value=None, **kwargs):
		'''	Initialize the measurement from its encoded points or from a `Geometry`.

			@input points (sequence of points, default=None): `(column, row)` pairs for the image domain,
				`(x, y, z)` triples for the patient domain, as tuples, lists, numpy arrays or the point classes
			@input geometry (Geometry, default=None): used instead of `points`
			@input transform (ImageTransformMatrix, default=None): conversion of patient-domain `points`
				from another frame to the imaging series' frame; it must be rigid and name its source frame.
				A `drawing_plane` given with it is rotated by the same transform (rotation part only).
			@input reference (ImageReference, default=None): image the points were drawn on
			@input frame_of_reference_uid (str, default=the transform's target frame): Frame of Reference
				of the imaging series
			@input calibration (ImageFrameGeometry, default=None): spatial calibration of the frame
			@input name (Code or CodedConcept, default=the tool's concept): concept name of the NUM item
			@input unit (Code or CodedConcept, default=the tool's unit): unit of a stored value
			@input tracking_id (str, default=the identifier written for the tool): tracking identifier
			@input value (number, default=None): stored value; the document reader sets it
			@input kwargs: further `Measurement` arguments

			@raises ValueError for a wrong number of points, a transform applied to image coordinates, an
				unnamed source frame, or a target frame other than `frame_of_reference_uid`
		'''
		if geometry is None:
			if points is None:
				raise ValueError('%s needs points or a geometry' % type(self).__name__)
			points = tuple(tuple(point) for point in points)
			if len(points) != self.point_count:
				raise ValueError('%s holds %d encoded points, got %d' % (type(self).__name__, self.point_count, len(points)))
			if transform is not None:
				if any(len(point) != 3 for point in points):
					raise ValueError('A frame conversion applies to patient-domain points only')
				if not (transform.source_frame or transform.uid):
					raise ValueError('A frame conversion must name its source frame')
				if frame_of_reference_uid and transform.target_frame and frame_of_reference_uid != transform.target_frame:
					raise ValueError('The transform targets frame %s, not the measurement frame %s'
						% (transform.target_frame, frame_of_reference_uid))
				points = transform.convert(points)
				frame_of_reference_uid = frame_of_reference_uid or transform.target_frame
				if kwargs.get('drawing_plane') is not None:
					kwargs['drawing_plane'] = transform.rotate_directions(drawing_plane_vectors(kwargs['drawing_plane']))
			domain = DCMSR_GEOMETRY_DOMAIN_IMAGE if len(points[0]) == 2 else DCMSR_GEOMETRY_DOMAIN_PATIENT
			geometry = Geometry(domain, self.graphic_type, points, reference if domain == DCMSR_GEOMETRY_DOMAIN_IMAGE else None)

		source_transform = kwargs.pop('source_transform', None)
		if tracking_id is None:
			tracking_id = tracking_id_for_measurement_type(self.default_type)
		super().__init__(value, unit=unit or self.default_unit, name=name or self.default_name, measurement_type=self.default_type,
			tracking_id=tracking_id, geometry=geometry, reference=None if geometry.is_image else reference,
			frame_of_reference_uid=frame_of_reference_uid, **kwargs)
		self.calibration = calibration
		self.source_transform = transform if transform is not None else source_transform

	@property
	def points(self):
		return self._geometry.points

	@points.setter
	def points(self, points):
		if len(points) != self.point_count:
			raise ValueError('%s holds %d encoded points, got %d' % (type(self).__name__, self.point_count, len(points)))
		self._geometry = self._geometry.with_points(points)

	@property
	def array(self):
		'''	The encoded points as a new float array (`Geometry.array`).

			@returns numpy.ndarray of shape `(N, 2)` or `(N, 3)`
		'''
		return self._geometry.array

	def _check_geometry(self, geometry):
		'''	Refuse a geometry the tool cannot hold.

			@input geometry (Geometry or None): the geometry being assigned
			@raises ValueError for no geometry, another graphic type or another number of points
		'''
		if geometry is None or geometry.graphic_type != self.graphic_type or len(geometry.points) != self.point_count:
			raise ValueError('%s holds a %s of %d encoded points' % (type(self).__name__, self.graphic_type, self.point_count))

	def _calculation_points(self, points):
		'''	Points in the space the value is calculated in: patient coordinates when the image frame is
			calibrated, the points as they are otherwise.

			@input points (sequence of points): points of the measurement
			@returns sequence of points
		'''
		if self._geometry.is_image and self.calibration is not None and self.calibration.is_calibrated:
			return [self.calibration.patient_point(*p) for p in points]
		return points

	@property
	def _calibration_unusable(self):
		return self._geometry.is_image and self.calibration is not None and not self.calibration.is_usable

	@property
	def points_changed(self):
		'''	Whether the points differ from those read from the document.

			@returns bool: True for a measurement created in Python
		'''
		return self._parsed_points is None or self._geometry.points != self._parsed_points

	@property
	def keeps_stored_value(self):
		'''	Whether a write re-emits the stored value: a parsed value whose points and referenced image
			are unchanged. Supplying a calibration does not change this.

			@returns bool
		'''
		return self._val is not None and not self.points_changed and not self.reference_changed

	@property
	def value(self):
		'''	Measured value: the stored value while the points are unchanged, else the value computed
			from the points.

			@returns float, or None when it cannot be computed
		'''
		if self.keeps_stored_value:
			return self._val
		computed = self.computed_value()
		return computed[0] if computed is not None else None

	@value.setter
	def value(self, val):
		self._val = val

	@property
	def unit(self):
		'''	Unit of `value`: the stored unit while the points are unchanged, else the computed unit.

			@returns Code or CodedConcept
		'''
		if not self.keeps_stored_value:
			computed = self.computed_value()
			if computed is not None:
				return computed[1]
		return self._unit

	def _is_stored_in_pixels(self):
		return getattr(self._unit, 'value', None) == DCMSR_UNITS_PIXEL.value

	def computed_value(self):
		'''	Value computed from the points. Makes no request.

			@returns
				- tuple (float, unit)
				- None when the geometry is degenerate or the calibration needed is unavailable
		'''
		raise NotImplementedError

	@property
	def is_degenerate(self):
		'''	Whether the geometry defines no measurement (coincident points).

			@returns bool
		'''
		raise NotImplementedError

	def resolve_value(self, diagnostics=None):
		'''	Value and unit written: the stored value of an unchanged parsed measurement, else the value
			computed from the points. An uncalibrated image-domain value is recorded as an `info`
			diagnostic (`measurement-uncalibrated`); pixels are never reported as millimetres.

			@input diagnostics (list, default=None): list the diagnostics are appended to

			@returns tuple (number, unit)
			@raises SRDiagnosticError for degenerate geometry (`degenerate-geometry`), or a value that
				cannot be computed from what the measurement holds (`measurement-not-computable`)
		'''
		if self.is_degenerate:
			raise SRDiagnosticError(SRDiagnostic(SR_DIAGNOSTIC_ERROR, SR_CONDITION_DEGENERATE_GEOMETRY, None, self.tracking_uid,
				'%s has degenerate geometry (coincident points) and cannot be written' % type(self).__name__))
		if self.keeps_stored_value:
			return self._val, self._unit
		computed = self.computed_value()
		if computed is None:
			raise SRDiagnosticError(SRDiagnostic(SR_DIAGNOSTIC_ERROR, SR_CONDITION_MEASUREMENT_NOT_COMPUTABLE, None, self.tracking_uid,
				'%s cannot be computed: its image frame has no usable calibration or its result is not finite; '
				'set `calibration` to the ImageFrameGeometry of the referenced frame' % type(self).__name__))
		if getattr(computed[1], 'value', None) == DCMSR_UNITS_PIXEL.value:
			sr_diagnostic(diagnostics, SR_DIAGNOSTIC_INFO, SR_CONDITION_MEASUREMENT_UNCALIBRATED,
				'image frame without Pixel Spacing; value written in pixels', value=self.tracking_uid)
		return computed


def _distance(a, b):
	return float(np.linalg.norm(np.subtract(a, b)))


def _as_points(points):
	'''	Points as the point classes: `PixelCoord` for two values, `ImageCoord` for three. A point of any
		other length stays a tuple of floats (the unchecked reader path keeps what it was given).

		@input points (sequence of points: tuples, lists, numpy arrays or the point classes)
		@returns tuple
	'''
	values = (tuple(float(c) for c in point) for point in points)
	return tuple(PixelCoord(*v) if len(v) == 2 else ImageCoord(*v) if len(v) == 3 else v for v in values)


class LengthMeasurement(GeometricMeasurement):
	'''	Length between two ordered points (Cornerstone `Length` tool), written as a NUM item
		`INFERRED FROM` a two-point `POLYLINE`.

		The image-domain value maps both points to patient coordinates with the frame's calibration
		and is in millimetres. On a frame without Pixel Spacing it is the pixel distance, with unit
		`(1, UCUM, "px")`.

		@property p1, p2 (PixelCoord or ImageCoord): the end points as drawn; settable with any point
		@property length (float or None): the measured value
	'''
	default_type = SONADOR_MEASUREMENT_TYPE_LENGTH
	default_name = DCMSR_CONCEPT_LENGTH
	point_count = 2

	@property
	def length(self):
		return self.value

	@property
	def p1(self):
		return self.points[0]

	@p1.setter
	def p1(self, point):
		self.points = (point, self.points[1])

	@property
	def p2(self):
		return self.points[1]

	@p2.setter
	def p2(self, point):
		self.points = (self.points[0], point)

	@property
	def is_degenerate(self):
		return _distance(*self._calculation_points(self.points)) <= DCMSR_GEOMETRY_COINCIDENT_TOLERANCE

	def computed_value(self):
		'''	Length computed from the points.

			@returns
				- tuple (float, unit): millimetres, or pixels on an uncalibrated frame
				- None for an image-domain length in millimetres without a calibration, an unusable
					calibration, or a result that is not finite
		'''
		geometry = self._geometry
		if self._calibration_unusable:
			return None
		if geometry.is_patient or (self.calibration is not None and self.calibration.is_calibrated):
			value, unit = _distance(*self._calculation_points(geometry.points)), DCMSR_UNITS_MM
		elif self.calibration is not None or self._is_stored_in_pixels():
			value, unit = _distance(*geometry.points), DCMSR_UNITS_PIXEL
		else:
			return None
		return (value, unit) if math.isfinite(value) else None


class _AngleBase(GeometricMeasurement):
	'''	Angle between two lines, encoded as a four-point `POLYLINE` in UCUM `deg`. With the points
		`p1, p2, p3, p4`, `v1 = p2 - p1`, `v2 = p3 - p4` and the value is
		`acos(v1 . v2 / (|v1| |v2|))` in degrees, 0 to 180. The result depends on endpoint order:
		reversing one line gives the supplement, and no normalisation to the acute angle is applied.
	'''
	default_name = DCMSR_CONCEPT_COBB_ANGLE
	default_unit = DCMSR_UNITS_ANGLE_DEGREE
	point_count = 4

	@property
	def angle(self):
		return self.value

	def _formula_points(self):
		return self.points

	@property
	def is_degenerate(self):
		p1, p2, p3, p4 = self._calculation_points(self._formula_points())
		return _distance(p1, p2) <= DCMSR_GEOMETRY_COINCIDENT_TOLERANCE or _distance(p3, p4) <= DCMSR_GEOMETRY_COINCIDENT_TOLERANCE

	def computed_value(self):
		'''	Angle computed from the points. Image-domain points are mapped to patient coordinates first,
			so that anisotropic spacing does not distort the angle; a frame without Pixel Spacing is
			computed in pixels only when its pixels are known to be square.

			@returns
				- tuple (float, unit): degrees
				- None for degenerate lines, an image frame without a usable calibration, or an intermediate
					result that is not finite
		'''
		if self.is_degenerate:
			return None
		if self._geometry.is_image and (self.calibration is None or not (self.calibration.is_calibrated or self.calibration.is_isotropic)):
			return None
		p1, p2, p3, p4 = (np.asarray(p, dtype=float) for p in self._calculation_points(self._formula_points()))
		v1, v2 = p2 - p1, p3 - p4
		cosine = float(np.dot(v1, v2) / (np.linalg.norm(v1) * np.linalg.norm(v2)))
		if not math.isfinite(cosine):
			return None
		return math.degrees(math.acos(min(1.0, max(-1.0, cosine)))), DCMSR_UNITS_ANGLE_DEGREE


class AngleMeasurement(_AngleBase):
	'''	Three-point angle with the vertex in the middle (Cornerstone `Angle` tool). The three handles
		and the four encoded points are distinct: the encoding is `p1, vertex, vertex, p3`, and a
		document is read from points 0, 1 and 3. The value is the interior angle at the vertex.

		@property p1, vertex, p3 (PixelCoord or ImageCoord): the handles; settable with any point
		@property angle (float or None): the measured value
	'''
	default_type = SONADOR_MEASUREMENT_TYPE_ANGLE

	def __init__(self, p1=None, vertex=None, p3=None, **kwargs):
		'''	Initialize the angle from its handles, or from a `geometry` of four encoded points.

			@input p1, vertex, p3 (sequence of numbers, default=None): the handles
			@input kwargs: `GeometricMeasurement` arguments
		'''
		if kwargs.get('geometry') is None:
			kwargs['points'] = (p1, vertex, vertex, p3)
		super().__init__(**kwargs)

	def _formula_points(self):
		return (self.p1, self.vertex, self.vertex, self.p3)

	def _set_handles(self, p1, vertex, p3):
		self.points = (p1, vertex, vertex, p3)

	@property
	def p1(self):
		return self.points[0]

	@p1.setter
	def p1(self, point):
		self._set_handles(point, self.vertex, self.p3)

	@property
	def vertex(self):
		return self.points[1]

	@vertex.setter
	def vertex(self, point):
		self._set_handles(self.p1, point, self.p3)

	@property
	def p3(self):
		return self.points[3]

	@p3.setter
	def p3(self, point):
		self._set_handles(self.p1, self.vertex, point)


class CobbAngleMeasurement(_AngleBase):
	'''	Angle between two independent lines (Cornerstone `CobbAngle` tool). Coincident middle points
		do not change the type: the tracking identifier decides it.

		@property line1, line2 (tuple of 2 PixelCoord or ImageCoord): the lines as drawn; settable with any
			pair of points
		@property angle (float or None): the measured value
	'''
	default_type = SONADOR_MEASUREMENT_TYPE_COBB_ANGLE

	def __init__(self, line1=None, line2=None, **kwargs):
		'''	Initialize the angle from its lines, or from a `geometry` of four encoded points.

			@input line1, line2 (pair of points, default=None): the lines, in drawing order
			@input kwargs: `GeometricMeasurement` arguments
		'''
		if kwargs.get('geometry') is None:
			kwargs['points'] = tuple(line1) + tuple(line2)
		super().__init__(**kwargs)

	@property
	def line1(self):
		return self.points[:2]

	@line1.setter
	def line1(self, line):
		self.points = tuple(line) + self.points[2:]

	@property
	def line2(self):
		return self.points[2:]

	@line2.setter
	def line2(self, line):
		self.points = self.points[:2] + tuple(line)
