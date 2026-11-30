'''	Bidirectional measurements: held by the long and the short axis as drawn, each with its own length.
'''
import math
from collections import OrderedDict

from highdicom.sr.templates import Code

from ..constants import DCMSR_UNITS_MM, SONADOR_MEASUREMENT_TYPE_BIDIRECTIONAL
from ..diagnostics import SRDiagnostic, SRDiagnosticError, SR_CONDITION_DEGENERATE_GEOMETRY, SR_CONDITION_MEASUREMENT_NOT_COMPUTABLE, \
	SR_CONDITION_MEASUREMENT_UNCALIBRATED, SR_DIAGNOSTIC_ERROR, SR_DIAGNOSTIC_INFO, sr_diagnostic

from .measurements import DCMSR_UNITS_PIXEL, GeometricMeasurement, MeasurementValue, _distance


# Bidirectional

DCMSR_CONCEPT_LONG_AXIS = Code('103339001', 'SCT', 'Long Axis')
DCMSR_CONCEPT_SHORT_AXIS = Code('103340004', 'SCT', 'Short Axis')

# Smallest axis length written (mm, or pixels on an uncalibrated frame); also the tolerance a stored length
# is verified to
DCMSR_BIDIRECTIONAL_LENGTH_TOLERANCE = 0.01

BIDIRECTIONAL_VALUE_LONG_AXIS = 'long_axis'
BIDIRECTIONAL_VALUE_SHORT_AXIS = 'short_axis'
BIDIRECTIONAL_VALUE_ROLES = (BIDIRECTIONAL_VALUE_LONG_AXIS, BIDIRECTIONAL_VALUE_SHORT_AXIS)


class BidirectionalMeasurement(GeometricMeasurement):
	'''	Bidirectional measurement (Cornerstone `Bidirectional` tool): a long axis and a short axis, two
		independent line segments of two points each, written as a Long Axis NUM then a Short Axis NUM, each
		`INFERRED FROM` its own two-point `POLYLINE`. The per-measurement properties are children of the Long
		Axis NUM; the Short Axis NUM carries only its own unmodelled children.

		The axes are held as drawn. The long axis is the pair under the Long Axis NUM, whatever its length:
		this client never swaps the axes, and places no perpendicularity or intersection constraint on them.
		Each length follows the rules of `LengthMeasurement`: millimetres in the patient domain and on a
		calibrated image frame, pixels on a frame without Pixel Spacing. A stored length is authoritative
		while its axis and the referenced image are unchanged; editing one axis recomputes that axis's
		length only.

		The model holds the four points as one geometry, long axis then short axis, so that the image
		reference, the Frame of Reference, the drawing plane (valid only when all four points lie within
		1 mm of it) and a frame conversion apply to both axes at once.

		@property long_axis, short_axis (tuple of 2 PixelCoord or ImageCoord): the axes as drawn; settable
			with any pair of points
		@property length (float or None): long axis length, in `unit`; also `value`, which is settable: on a
			parsed measurement whose long axis is unchanged the assigned number replaces the stored one
			(written in the stored unit, without the old numeric value qualifier); an edited axis is
			recomputed instead
		@property width (float or None): short axis length, in `width_unit`; also in `values` under its concept
		@property width_unit (Code or CodedConcept): unit of `width`
		@property value_names (dict): concept read for each of `long_axis` and `short_axis`, written back
		@property short_axis_extra_items (tuple of pydicom.Dataset): unmodelled children of the Short Axis
			NUM item, re-emitted under it
	'''
	default_type = SONADOR_MEASUREMENT_TYPE_BIDIRECTIONAL
	default_name = DCMSR_CONCEPT_LONG_AXIS
	default_unit = DCMSR_UNITS_MM
	point_count = 4

	def __init__(self, width=None, width_unit=None, value_names=None, short_axis_extra_items=None, **kwargs):
		'''	Initialize the measurement from its four points (long axis then short axis) or a `Geometry` of
			them. Callers building a new measurement use `from_axes`.

			@input width (number, default=None): stored short axis length; the document reader sets it
			@input width_unit (Code or CodedConcept, default=mm): unit of the stored short axis length
			@input value_names (dict, default=None): concept read for each of `long_axis`, `short_axis`
			@input short_axis_extra_items (iterable of pydicom.Dataset, default=None): unmodelled children
				of the Short Axis NUM item
			@input kwargs: `GeometricMeasurement` arguments (the stored long axis length is `value`)
		'''
		self._stored_width = width
		self._stored_width_unit = width_unit or DCMSR_UNITS_MM
		self._stored_items = {}
		self._stored_qualifiers = {}
		self._num_coordinates = {}
		self.value_names = dict(value_names or {})
		super().__init__(**kwargs)
		self.short_axis_extra_items = tuple(short_axis_extra_items or ())

	@classmethod
	def from_axes(cls, long_axis, short_axis, reference=None, frame_of_reference_uid=None, calibration=None, series_uid=None,
			drawing_plane=None, transform=None, **kwargs):
		'''	Bidirectional measurement from its two axes, as drawn: `(column, row)` pixel pairs on `reference`
			(image domain) or `(x, y, z)` millimetre triples (patient domain). The axes are not reordered,
			and need not cross or be perpendicular.

			@input long_axis, short_axis (pair of points): the axes
			@input reference (ImageReference, default=None): image the axes were drawn on
			@input frame_of_reference_uid (str, default=the transform's target frame): Frame of Reference
			@input calibration (ImageFrameGeometry, default=None): spatial calibration of the image frame
			@input series_uid (str, default=None): imaging series, written as the Source-Series of a
				patient-domain measurement
			@input drawing_plane (pair of 3-vectors, default=None): orientation of the view the axes were
				drawn in; all four points must lie within 1 mm of it
			@input transform (ImageTransformMatrix, default=None): rigid conversion of patient-domain axes
				from another frame, applied to both axes and to the drawing plane (rotation only)
			@input kwargs: further measurement arguments

			@returns BidirectionalMeasurement
			@raises ValueError for an axis that is not two points, axes of different dimensions, or a
				transform that is not rigid, unnamed, or aimed at another frame
		'''
		long_axis, short_axis = tuple(tuple(p) for p in long_axis), tuple(tuple(p) for p in short_axis)
		if len(long_axis) != 2 or len(short_axis) != 2:
			raise ValueError('A bidirectional measurement holds two axes of two points each')
		if len({len(p) for p in long_axis + short_axis}) != 1:
			raise ValueError('The two axes must both be 2D (image) or both be 3D (patient)')
		return cls(points=long_axis + short_axis, reference=reference, frame_of_reference_uid=frame_of_reference_uid,
			calibration=calibration, series_uid=series_uid, drawing_plane=drawing_plane, transform=transform, **kwargs)

	# ---- axes ----

	@property
	def long_axis(self):
		return self._axis_points(BIDIRECTIONAL_VALUE_LONG_AXIS)

	@long_axis.setter
	def long_axis(self, axis):
		'''	Replace the long axis; its length is recomputed, the stored short axis length is kept.
		'''
		axis = tuple(tuple(float(c) for c in p) for p in axis)
		if len(axis) != 2:
			raise ValueError('An axis is two points')
		self.points = axis + self.short_axis

	@property
	def short_axis(self):
		return self._axis_points(BIDIRECTIONAL_VALUE_SHORT_AXIS)

	@short_axis.setter
	def short_axis(self, axis):
		'''	Replace the short axis; its length is recomputed, the stored long axis length is kept.
		'''
		axis = tuple(tuple(float(c) for c in p) for p in axis)
		if len(axis) != 2:
			raise ValueError('An axis is two points')
		self.points = self.long_axis + axis

	def _axis_points(self, role, points=None):
		'''	Points of an axis, of the current geometry or of `points` (the points read from the document).

			@returns tuple of 2 PixelCoord or ImageCoord
		'''
		points = self._geometry.points if points is None else points
		return tuple(points[:2] if role == BIDIRECTIONAL_VALUE_LONG_AXIS else points[2:])

	def axis_changed(self, role):
		'''	Whether an axis differs from the one read from the document.

			@input role (str): `long_axis` or `short_axis`
			@returns bool: True for a measurement created in Python
		'''
		return self._parsed_points is None or self._axis_points(role) != self._axis_points(role, self._parsed_points)

	def _stored(self, role):
		return (self._val, self._unit) if role == BIDIRECTIONAL_VALUE_LONG_AXIS else (self._stored_width, self._stored_width_unit)

	def _value_replaced(self, role):
		'''	Whether the long axis length was assigned (`value`) since the document was read, so that its
			stored Measured Value Sequence item and numeric value qualifier no longer apply.

			@input role (str): `long_axis` or `short_axis`
			@returns bool: False for the short axis, whose length is not assignable
		'''
		return role == BIDIRECTIONAL_VALUE_LONG_AXIS and self.is_parsed and self._val != self._parsed_value

	def keeps_axis_value(self, role):
		'''	Whether the stored length of an axis is the one exposed and written: read from the document,
			and the axis and the referenced image unchanged since.

			@input role (str): `long_axis` or `short_axis`
			@returns bool
		'''
		return self._stored(role)[0] is not None and not self.axis_changed(role) and not self.reference_changed

	@property
	def keeps_stored_value(self):
		'''	Whether the stored long axis length is re-emitted (`keeps_axis_value`).

			@returns bool
		'''
		return self.keeps_axis_value(BIDIRECTIONAL_VALUE_LONG_AXIS)

	# ---- lengths ----

	def _axis_stored_in_pixels(self, role):
		'''	Whether the stored length of an axis is in the pixel unit.

			@input role (str): `long_axis` or `short_axis`
			@returns bool
		'''
		value, unit = self._stored(role)
		return value is not None and getattr(unit, 'value', None) == DCMSR_UNITS_PIXEL.value

	def computed_axis_value(self, role):
		'''	Length of an axis computed from its points, as `LengthMeasurement` computes it: millimetres in
			the patient domain or with a calibrated frame; pixels with a frame known to be uncalibrated, or
			without a calibration when this axis's own stored length is in pixels. The other axis's unit
			plays no part. Makes no request.

			@input role (str): `long_axis` or `short_axis`
			@returns
				- tuple (float, unit): millimetres, or pixels on an uncalibrated frame
				- None for an image-domain axis without a calibration whose stored length is not in pixels,
					an unusable calibration, or a result that is not finite
		'''
		geometry, points = self._geometry, self._axis_points(role)
		if self._calibration_unusable:
			return None
		if geometry.is_patient or (self.calibration is not None and self.calibration.is_calibrated):
			value, unit = _distance(*self._calculation_points(points)), DCMSR_UNITS_MM
		elif self.calibration is not None or self._axis_stored_in_pixels(role):
			value, unit = _distance(*points), DCMSR_UNITS_PIXEL
		else:
			return None
		return (value, unit) if math.isfinite(value) else None

	def computed_value(self):
		'''	Long axis length computed from its points (`computed_axis_value`).

			@returns tuple (float, unit), or None
		'''
		return self.computed_axis_value(BIDIRECTIONAL_VALUE_LONG_AXIS)

	def axis_value(self, role):
		'''	Length of an axis and its unit: the stored pair while the axis is unchanged, else computed.

			@input role (str): `long_axis` or `short_axis`
			@returns tuple (float or None, unit)
		'''
		value, unit = self._stored(role)
		if self.keeps_axis_value(role):
			return value, unit
		computed = self.computed_axis_value(role)
		return computed if computed is not None else (None, unit)

	@property
	def length(self):
		return self.axis_value(BIDIRECTIONAL_VALUE_LONG_AXIS)[0]

	@property
	def width(self):
		return self.axis_value(BIDIRECTIONAL_VALUE_SHORT_AXIS)[0]

	@property
	def width_unit(self):
		return self.axis_value(BIDIRECTIONAL_VALUE_SHORT_AXIS)[1]

	@property
	def is_degenerate(self):
		'''	Whether either axis is shorter than 0.01 mm (pixels on an uncalibrated frame).

			@returns bool
		'''
		return any(_distance(*self._calculation_points(self._axis_points(role))) < DCMSR_BIDIRECTIONAL_LENGTH_TOLERANCE
			for role in BIDIRECTIONAL_VALUE_ROLES)

	@property
	def axes_ordered(self):
		'''	Whether the long axis is at least as long as the short axis. Lengths in different units, or a
			length that cannot be computed, count as ordered: they are not compared.

			@returns bool
		'''
		length, unit = self.axis_value(BIDIRECTIONAL_VALUE_LONG_AXIS)
		width, width_unit = self.axis_value(BIDIRECTIONAL_VALUE_SHORT_AXIS)
		if length is None or width is None or getattr(unit, 'value', None) != getattr(width_unit, 'value', None):
			return True
		return width <= length

	@property
	def values(self):
		'''	The short axis length with its unit, keyed by its concept `(code value, scheme designator)`.

			@returns OrderedDict of MeasurementValue (without source item)
		'''
		name = self.value_names.get(BIDIRECTIONAL_VALUE_SHORT_AXIS) or DCMSR_CONCEPT_SHORT_AXIS
		return OrderedDict((((name.value, name.scheme_designator), MeasurementValue(name, self.width, self.width_unit)),))

	@values.setter
	def values(self, val):
		'''	Accept only an empty mapping (the measurement constructor's default).

			@raises ValueError for values given explicitly
		'''
		if val:
			raise ValueError('The short axis length of a bidirectional measurement follows from its points; it cannot be set')

	def resolve_axis_values(self, diagnostics=None):
		'''	Values written for the two NUM items. A stored length whose axis is unchanged is re-emitted
			verbatim, with its unit, its Measured Value Sequence item and its numeric value qualifier; a long
			axis length assigned through `value` is written as assigned, in the stored unit, without the old
			item and qualifier; any other length is computed from its axis.

			@input diagnostics (list, default=None): list the diagnostics are appended to

			@returns OrderedDict: role (`long_axis`, `short_axis`) -> tuple (value, unit, stored item or None,
				stored qualifier sequence or None)
			@raises SRDiagnosticError for degenerate geometry (`degenerate-geometry`), or a length that
				cannot be computed (`measurement-not-computable`)
		'''
		if self.is_degenerate:
			raise SRDiagnosticError(SRDiagnostic(SR_DIAGNOSTIC_ERROR, SR_CONDITION_DEGENERATE_GEOMETRY, None, self.tracking_uid,
				'BidirectionalMeasurement has an axis shorter than %s and cannot be written' % DCMSR_BIDIRECTIONAL_LENGTH_TOLERANCE))
		resolved, uncalibrated = OrderedDict(), False
		for role in BIDIRECTIONAL_VALUE_ROLES:
			value, unit = self._stored(role)
			if self.keeps_axis_value(role):
				if self._value_replaced(role):
					resolved[role] = (value, unit, None, None)
				else:
					resolved[role] = (value, unit, self._stored_items.get(role), self._stored_qualifiers.get(role))
				continue
			computed = self.computed_axis_value(role)
			if computed is None:
				raise SRDiagnosticError(SRDiagnostic(SR_DIAGNOSTIC_ERROR, SR_CONDITION_MEASUREMENT_NOT_COMPUTABLE, None, self.tracking_uid,
					'BidirectionalMeasurement %s cannot be computed: its image frame has no usable calibration; '
					'set `calibration` to the ImageFrameGeometry of the referenced frame' % role.replace('_', ' ')))
			uncalibrated = uncalibrated or getattr(computed[1], 'value', None) == DCMSR_UNITS_PIXEL.value
			resolved[role] = computed + (None, None)
		if uncalibrated:
			sr_diagnostic(diagnostics, SR_DIAGNOSTIC_INFO, SR_CONDITION_MEASUREMENT_UNCALIBRATED,
				'image frame without Pixel Spacing; axis lengths written in pixels', value=self.tracking_uid)
		return resolved

	def resolve_value(self, diagnostics=None):
		'''	Long axis length and unit written (`resolve_axis_values`).

			@returns tuple (number, unit)
			@raises SRDiagnosticError as `resolve_axis_values`
		'''
		value, unit, _, _ = self.resolve_axis_values(diagnostics=diagnostics)[BIDIRECTIONAL_VALUE_LONG_AXIS]
		return value, unit

	@classmethod
	def from_sr(cls, item, group=None, strict=False, diagnostics=None, calibrations=None, **kwargs):
		'''	Build a bidirectional measurement from its measurement group. Pass the group itself as `item`, or
			either NUM item together with the enclosing `group`: a NUM item alone carries neither the tracking
			identifier nor the other axis, and reads as None. See
			`sonador.apisettings.sr.measurements.srparse_bidirectional`.

			@input item (pydicom.Dataset): the measurement group, or one of its NUM items with `group`
			@input group (pydicom.Dataset, default=None): the enclosing measurement group of a NUM `item`

			@returns BidirectionalMeasurement, a generic Measurement for a group the model cannot hold, or None
		'''
		from ...sr.measurements import srparse_bidirectional, _group_tracking
		if group is None and item.get('ValueType') == 'NUM':
			return None
		group = group if group is not None else item
		tracking_id, tracking_uid = _group_tracking(group)
		return srparse_bidirectional(group, tracking_id, tracking_uid, set(), strict=strict, diagnostics=diagnostics, calibrations=calibrations)
