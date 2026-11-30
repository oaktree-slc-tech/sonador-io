'''	Spatial values of the SR data model: length units, rigid transform matrices and the two point classes.
	`PixelCoord` is a (column, row) position on an image grid and `ImageCoord` an (x, y, z) triple; neither
	carries a unit, the API returning a value states its role and unit.
'''
import copy, math, numpy as np
from collections import OrderedDict, namedtuple

from pydicom import Sequence as DcmSequence

from ..diagnostics import SR_CONDITION_FRAME_CONVENTION_AMBIGUOUS

from .core import DCMSR_TRANSFORM_TOLERANCE, SRDataCollectionMember, SRDataObjectCollection


def _point_rows(points):
	'''	Points of a frame conversion as an `(N, 3)` float array.

		@input points (sequence of (x, y, z)): tuples, numpy arrays or `ImageCoord`
		@returns numpy.ndarray of shape (N, 3)
		@raises ValueError for anything that is not a sequence of 3D points
	'''
	rows = np.asarray(points, dtype=float)
	if rows.ndim != 2 or rows.shape[1] != 3:
		raise ValueError('A frame conversion takes a sequence of (x, y, z) points; got an array of shape %s' % (rows.shape,))
	return rows


class Unit(namedtuple('Unit', ('ucum', 'to_mm'))):
	'''	Length unit of the points a caller gives in a reference frame: a UCUM code and its factor to
		millimetres. Stored geometry, matrix translations and conversion results are always millimetres;
		the unit applies once, when caller points are ingested (`ReferenceFrame.to_mm`).

		@property ucum (str): UCUM code (`mm`, `m`, `um`, `cm`, or a code an application registered)
		@property to_mm (float): millimetres per unit
	'''
	__slots__ = ()


# Length units, keyed by UCUM code: the units of caller points, of the source points of a transform and
# of a stored length. `register_frame_unit` adds an entry and keeps the derived tables below in step with it.
DCMSR_FRAME_UNITS = OrderedDict()
DCMSR_TRANSFORM_UNIT_SCALES = OrderedDict()		# UCUM code -> millimetres per unit

# UCUM units a stored value is converted from, to millimetres (a length) or square millimetres (an area:
# the square of each length unit)
DCMSR_UCUM_LENGTH_SCALES = {}
DCMSR_UCUM_AREA_SCALES = {}


def register_frame_unit(ucum, to_mm):
	'''	Add a length unit to the registry (`DCMSR_FRAME_UNITS`) and to the tables derived from it
		(`DCMSR_TRANSFORM_UNIT_SCALES`, `DCMSR_UCUM_LENGTH_SCALES`, `DCMSR_UCUM_AREA_SCALES`). Registering a
		unit again with the same factor returns the entry the registry holds.

		@input ucum (str): UCUM code of the unit
		@input to_mm (float): millimetres per unit; positive and finite

		@returns Unit: the registry entry
		@raises ValueError for an empty code, a factor that is not a positive finite number, or a code
			registered with another factor
	'''
	if not isinstance(ucum, str) or not ucum:
		raise ValueError('A length unit is registered by its UCUM code; got %r' % (ucum,))
	try:
		scale = float(to_mm)
	except (TypeError, ValueError):
		raise ValueError('Invalid factor for unit %s: %r (a positive finite number of millimetres)' % (ucum, to_mm))
	if isinstance(to_mm, bool) or not math.isfinite(scale) or scale <= 0:
		raise ValueError('Invalid factor for unit %s: %r (a positive finite number of millimetres)' % (ucum, to_mm))

	registered = DCMSR_FRAME_UNITS.get(ucum)
	if registered is not None:
		if registered.to_mm != scale:
			raise ValueError('Unit %s is registered with %r millimetres per unit, not %r' % (ucum, registered.to_mm, scale))
		return registered

	unit = Unit(ucum, scale)
	DCMSR_FRAME_UNITS[ucum] = unit
	DCMSR_TRANSFORM_UNIT_SCALES[ucum] = scale
	DCMSR_UCUM_LENGTH_SCALES[ucum] = scale
	DCMSR_UCUM_AREA_SCALES['%s2' % ucum] = scale * scale
	return unit


DCMSR_UNIT_MM = register_frame_unit('mm', 1.0)
DCMSR_UNIT_M = register_frame_unit('m', 1000.0)
DCMSR_UNIT_UM = register_frame_unit('um', 0.001)
DCMSR_UNIT_CM = register_frame_unit('cm', 10.0)


def frame_unit(unit):
	'''	Registry entry of a length unit.

		@input unit (str or Unit): UCUM code, or a registry entry
		@returns Unit
		@raises ValueError for a unit outside the registry
	'''
	code = unit.ucum if isinstance(unit, Unit) else unit
	if code not in DCMSR_FRAME_UNITS:
		raise ValueError('Unsupported unit: %s (supported: %s)' % (code, ', '.join(DCMSR_FRAME_UNITS)))
	return DCMSR_FRAME_UNITS[code]


# Matrix conventions: `column` is the DICOM layout (`p_target = M . [p_source, 1]`), `row` the row-vector
# layout (`[p_target, 1] = [p_source, 1] . M`, translation in the fourth row), transposed on import
DCMSR_MATRIX_CONVENTION_COLUMN = 'column'
DCMSR_MATRIX_CONVENTION_ROW = 'row'
DCMSR_MATRIX_CONVENTIONS = (DCMSR_MATRIX_CONVENTION_COLUMN, DCMSR_MATRIX_CONVENTION_ROW)

# Rigid checks, in the order they are applied
DCMSR_RIGID_CHECK_FINITE = 'finite values'
DCMSR_RIGID_CHECK_HOMOGENEOUS = 'homogeneous row'
DCMSR_RIGID_CHECK_ORTHONORMAL = 'orthonormal rotation'
DCMSR_RIGID_CHECK_DETERMINANT = 'determinant +1'
DCMSR_RIGID_CHECK_MESSAGES = {
	DCMSR_RIGID_CHECK_FINITE: 'it fails the finite values check',
	DCMSR_RIGID_CHECK_HOMOGENEOUS: 'it fails the homogeneous row check (bottom row must be 0 0 0 1)',
	DCMSR_RIGID_CHECK_ORTHONORMAL: 'it fails the orthonormal rotation check (scale or shear is not rigid)',
	DCMSR_RIGID_CHECK_DETERMINANT: 'it fails the determinant +1 check (a reflection is not rigid)',
}


def matrix_4x4(values):
	'''	A transform as a 4x4 float array, from any layout `mtx4x4` accepts.

		@input values (array-like): the matrix values
		@returns numpy.ndarray of shape (4, 4)
		@raises ValueError for a shape `mtx4x4` does not accept
	'''
	from ...sr import mtx4x4
	return mtx4x4(np.asarray(values, dtype=float))


def rigid_failure(matrix):
	'''	First rigid check a 4x4 matrix fails, within `DCMSR_TRANSFORM_TOLERANCE`: finite values, bottom row
		`0 0 0 1`, orthonormal rotation, determinant +1.

		@input matrix (array-like of shape (4, 4))
		@returns str (`DCMSR_RIGID_CHECK_*`), or None for a rigid matrix
	'''
	matrix = np.asarray(matrix, dtype=float)
	if not np.all(np.isfinite(matrix)):
		return DCMSR_RIGID_CHECK_FINITE
	if not np.allclose(matrix[3], (0, 0, 0, 1), atol=DCMSR_TRANSFORM_TOLERANCE):
		return DCMSR_RIGID_CHECK_HOMOGENEOUS
	rotation = matrix[:3, :3]
	if not np.allclose(rotation.dot(rotation.T), np.identity(3), atol=DCMSR_TRANSFORM_TOLERANCE):
		return DCMSR_RIGID_CHECK_ORTHONORMAL
	if abs(np.linalg.det(rotation) - 1.0) > DCMSR_TRANSFORM_TOLERANCE:
		return DCMSR_RIGID_CHECK_DETERMINANT
	return None


class ImageTransformMatrix(SRDataCollectionMember):
	''' Helper class for representing DICOM frame of reference frame transform matrices. The matrix is
		a 4x4 in the DICOM Frame of Reference Transformation Matrix layout (row-major, column-vector
		convention: `p_target = M . [p_source, 1]`), whatever the convention it was given in.

		`convert` and `invert` move points between frames. They accept rigid transforms only and
		refuse any other with an error naming the check that failed. The translation of the matrix
		is in millimetres; `source_unit` declares the unit of the source points.

		@property source_frame (str or None): label or UID of the frame the points are given in
		@property target_frame (str or None): Frame of Reference UID the points are converted to
		@property source_unit (str): unit of the source points, a UCUM code of `DCMSR_FRAME_UNITS`
	'''
	def __init__(self, txmatrix, uid=None, transform_type=None, comment=None,
			fiducials=None, ref_images=None, source_frame=None, target_frame=None, source_unit='mm',
			convention=DCMSR_MATRIX_CONVENTION_COLUMN, **kwargs):
		'''	Initialize transformation matrix

			@input txmatrix (array-like): transform matrix (any layout `mtx4x4` accepts)
			@input source_frame (str, default=None): label or UID of the source frame
			@input target_frame (str, default=None): Frame of Reference UID of the target frame
			@input source_unit (str, default='mm'): unit of the source points, a UCUM code of `DCMSR_FRAME_UNITS`
			@input convention (str, default='column'): `column` for the DICOM layout, `row` for the
				row-vector layout (translation in the fourth row), transposed on import

			@raises ValueError for any other source unit or convention, or for a matrix that passes the rigid
				checks only under the other convention (`frame-convention-ambiguous`; both results named)
		'''
		super().__init__(object_type=transform_type, **kwargs)

		if source_unit not in DCMSR_TRANSFORM_UNIT_SCALES:
			raise ValueError('Unsupported source unit: %s (supported: %s)' % (source_unit, ', '.join(DCMSR_TRANSFORM_UNIT_SCALES)))
		if convention not in DCMSR_MATRIX_CONVENTIONS:
			raise ValueError('Unsupported matrix convention: %s (supported: %s)' % (convention, ', '.join(DCMSR_MATRIX_CONVENTIONS)))

		if convention == DCMSR_MATRIX_CONVENTION_ROW:
			txmatrix = matrix_4x4(txmatrix).T
		self._check_convention(txmatrix, convention)

		self._matrix = txmatrix
		self._uid = uid
		self._comment = comment
		self._fiducials = fiducials
		self._img_refs = ref_images
		self.source_frame = source_frame
		self.target_frame = target_frame
		self.source_unit = source_unit
		self.convention = convention

	@staticmethod
	def _check_convention(txmatrix, convention):
		'''	Refuse a matrix that is rigid only under the other convention: the client never guesses.

			@input txmatrix (array-like): the matrix in the DICOM layout, after import
			@input convention (str): the convention it was given in
			@raises ValueError naming the check each convention gives (`frame-convention-ambiguous`)
		'''
		try:
			stored = matrix_4x4(txmatrix)
		except ValueError:
			return
		given = rigid_failure(stored)
		other = rigid_failure(stored.T)
		if given is not None and other is None:
			alternative = DCMSR_MATRIX_CONVENTION_ROW if convention == DCMSR_MATRIX_CONVENTION_COLUMN else DCMSR_MATRIX_CONVENTION_COLUMN
			raise ValueError('%s: the matrix given in the %s convention fails the %s check; read in the %s convention it '
				'passes every rigid check. Pass convention=%r if that is the layout it is in.'
				% (SR_CONDITION_FRAME_CONVENTION_AMBIGUOUS, convention, given, alternative, alternative))

	@classmethod
	def from_translation_unit(cls, txmatrix, unit, **kwargs):
		'''	Matrix whose translation is given in another unit, converted to millimetres once: the three
			translation components are scaled by the unit's factor and the rotation is left as it is.

			@input txmatrix (array-like): the matrix, in the layout `convention` names (default `column`)
			@input unit (str or Unit): unit of the translation, a UCUM code of `DCMSR_FRAME_UNITS`
			@input kwargs: further `ImageTransformMatrix` arguments

			@returns ImageTransformMatrix with a millimetre translation
			@raises ValueError for a unit outside the registry
		'''
		scale = frame_unit(unit).to_mm
		matrix = matrix_4x4(txmatrix)
		if kwargs.get('convention', DCMSR_MATRIX_CONVENTION_COLUMN) == DCMSR_MATRIX_CONVENTION_ROW:
			matrix[3, :3] = matrix[3, :3] * scale
		else:
			matrix[:3, 3] = matrix[:3, 3] * scale
		return cls(matrix, **kwargs)

	def rigid_matrix(self):
		'''	The matrix as a 4x4 array, after checking that it is rigid: bottom row `0 0 0 1`, an
			orthonormal rotation part, determinant +1.

			@returns numpy.ndarray of shape (4, 4)
			@raises ValueError naming the failed check (`finite values`, `homogeneous row`, `orthonormal
				rotation` for scale or shear, `determinant +1` for a reflection)
		'''
		matrix = matrix_4x4(self._matrix)
		failed = rigid_failure(matrix)
		if failed is not None:
			raise ValueError('Transform refused: %s' % DCMSR_RIGID_CHECK_MESSAGES[failed])
		return matrix

	@property
	def rigid_check(self):
		'''	First rigid check the matrix fails.

			@returns str (`DCMSR_RIGID_CHECK_*`), or None for a rigid matrix
		'''
		try:
			return rigid_failure(matrix_4x4(self._matrix))
		except ValueError:
			return DCMSR_RIGID_CHECK_FINITE

	def convert(self, points):
		'''	Convert points from the source frame to the target frame. Points in metres are scaled to
			millimetres before the matrix is applied.

			@input points (sequence of (x, y, z): tuples, numpy arrays or `ImageCoord`): points in the source
				frame, in `source_unit`
			@returns tuple of ImageCoord: points in the target frame, in millimetres
			@raises ValueError for a transform that is not rigid
		'''
		matrix = self.rigid_matrix()
		scale = DCMSR_TRANSFORM_UNIT_SCALES[self.source_unit]
		source = _point_rows(points) * scale
		homogeneous = np.column_stack((source, np.ones(len(source))))
		return tuple(ImageCoord(*(float(c) for c in p[:3])) for p in matrix.dot(homogeneous.T).T)

	def rotate_directions(self, directions):
		'''	Apply the rotation part of the matrix to direction vectors, such as a plane normal or the
			directions of a drawing plane. The translation and the source-unit scale do not apply to a
			direction.

			@input directions (sequence of (x, y, z): tuples, numpy arrays or `ImageCoord`): unit directions in
				the source frame
			@returns tuple of ImageCoord: the directions in the target frame, unitless
			@raises ValueError for a transform that is not rigid
		'''
		rotation = self.rigid_matrix()[:3, :3]
		return tuple(ImageCoord(*(float(c) for c in rotation.dot(np.asarray(d, dtype=float)))) for d in directions)

	def invert(self, points):
		'''	Convert points from the target frame back to the source frame with the matrix inverse.

			@input points (sequence of (x, y, z): tuples, numpy arrays or `ImageCoord`): points in the target
				frame, in millimetres
			@returns tuple of ImageCoord: points in the source frame, in `source_unit`
			@raises ValueError for a transform that is not rigid
		'''
		inverse = np.linalg.inv(self.rigid_matrix())
		scale = DCMSR_TRANSFORM_UNIT_SCALES[self.source_unit]
		target = _point_rows(points)
		homogeneous = np.column_stack((target, np.ones(len(target))))
		return tuple(ImageCoord(*(float(c) / scale for c in p[:3])) for p in inverse.dot(homogeneous.T).T)

	@property
	def matrix(self):
		return self._matrix

	@property
	def uid(self):
		return self._uid

	@property
	def comment(self):
		return self._comment

	@property
	def fiducials(self):
		return self._fiducials

	@property
	def ref_images(self):
		return self._img_refs

	def create_sr(self, **kwargs):
		from ...sr import dcm_encode_reference_frame_transform_matrix
		return dcm_encode_reference_frame_transform_matrix(self.matrix, 
			reference_uid=self.uid, transform_type=self.type, transform_comment=self.comment,
			fiducials=self.fiducials, ref_images=self.ref_images, codes=self.codes, **kwargs)


class ImageTransformMatrixCollection(SRDataObjectCollection):
	''' Collection of reference frame transform matrices: the matrices of a report's declared edges
		(`SonadorComprehensiveSR3D.reference_frames`).
	'''
	model = ImageTransformMatrix
	object_type_attr = 'transform_type'

	def create_sr(self):
		''' Create a DICOM representation of the collection

			@returns pydicom.Sequence
		'''
		return DcmSequence(m.sr for m in self)


def _point_arithmetic(self, other):
	'''	Arithmetic operator of the point classes. A numpy operand (`numpy.ndarray` or a numpy scalar)
		gets `NotImplemented`, so that numpy computes the element-wise result in either operand order;
		any other operand is refused, so that a point is never concatenated or repeated like a tuple.

		@input other: the other operand
		@returns NotImplemented for a numpy operand
		@raises TypeError for any other operand
	'''
	if isinstance(other, (np.ndarray, np.generic)):
		return NotImplemented
	raise TypeError('%s values have no arithmetic of their own; convert them with numpy.asarray' % type(self).__name__)


class PixelCoord(namedtuple('PixelCoord', ('column', 'row'))):
	'''	Two-dimensional position on an image grid: a `(column, row)` pair, the order of DICOM SCOORD
		GraphicData. The class carries no unit; the API that returns a value states its role and unit (an
		image-domain measurement point is in pixels, with the SCOORD origin at the outer corner of the
		first pixel, so pixel centres are at `.5`).

		A `PixelCoord` is a tuple: it iterates, indexes, slices, unpacks, compares and hashes as the tuple
		of its values, and converts to a numpy array of shape `(2,)`. It has no arithmetic: an operation
		with a numpy operand gives the numpy result, and any other operand (a point, a tuple, a Python
		number) raises `TypeError`, so a point is never concatenated or repeated.

		@property column (float): position across the columns (left to right)
		@property row (float): position down the rows (top to bottom)
	'''
	__slots__ = ()

	def __new__(cls, column, row):
		'''	@input column, row (number): the position
			@returns PixelCoord
			@raises TypeError or ValueError for a value that is not a number
		'''
		return super().__new__(cls, float(column), float(row))

	__add__ = __radd__ = __sub__ = __rsub__ = __mul__ = __rmul__ = _point_arithmetic

	def array_index(self, shape=None):
		'''	Index of the pixel holding the position, in numpy `[row, column]` order: the floor of each
			value, since the SCOORD origin is the outer corner of the first pixel.

			@input shape (sequence of int, default=None): `(rows, columns)` of the array the index is for
			@returns tuple (int, int): `(row, column)`
			@raises IndexError for a negative index, which names no pixel (numpy would count it from the
				opposite edge), or for an index outside `shape` when given
		'''
		row, column = int(math.floor(self.row)), int(math.floor(self.column))
		if row < 0 or column < 0:
			raise IndexError('Pixel position %r lies before the first row or column' % (self,))
		if shape is not None and (row >= shape[0] or column >= shape[1]):
			raise IndexError('Pixel position %r lies outside an array of shape %r' % (self, tuple(shape)))
		return row, column


class ImageCoord(SRDataCollectionMember):
	'''	Three-dimensional value `(x, y, z)`. The class carries no unit; the API that returns a value
		states its role and unit: a patient-domain measurement point is in millimetres, a plane normal
		or drawing-plane direction is unitless, and the source points of a frame conversion are in the
		transform's `source_unit`.

		The coordinates are read-only. An `ImageCoord` iterates, indexes, slices and unpacks as
		`(x, y, z)`; it compares equal to, and hashes as, the tuple of its coordinates (an `ImageCoord`,
		tuple or list of equal values); `==` is exact, so compare within a tolerance with `numpy.allclose`.
		It converts to a float64 numpy array of shape `(3,)` (another `dtype` when numpy asks for one). It
		has no arithmetic: an operation with a numpy
		operand gives the numpy result, and any other operand raises `TypeError`.

		A point of a point collection (`ImageCoordCollection`, `VolumePointCollectionGroup`) may also carry
		a `reference_frame`, `name` and `point_type`, written by `create_sr`; they take no part in equality.
		`reference_frame` names the frame the point is stored in: a `ReferenceFrame`, an `ImageTransformMatrix`
		(its `uid`) or a Frame of Reference UID (`frame_uid`).
	'''
	def __init__(self, x, y, z, reference_frame=None, name=None, point_type=None, **kwargs):
		'''	Initialize the coordinate.

			@input x, y, z (number): the coordinates
			@input reference_frame (ReferenceFrame, ImageTransformMatrix or str, default=None): frame of a
				collection point
			@input name (Code, default=None): concept name of a collection point
			@input point_type (str, default=None): graphic type of a collection point
		'''
		super().__init__(object_type=point_type, **kwargs)
		self._name = name

		# Coordinate values
		self._x = x
		self._y = y
		self._z = z

		# Coordinate reference frame
		self._ref_frame = reference_frame

	@property
	def x(self):
		return self._x

	@property
	def y(self):
		return self._y

	@property
	def z(self):
		return self._z

	@property
	def _pts(self):
		return (self._x, self._y, self._z)

	@property
	def name(self):
		return self._name

	@property
	def reference_frame(self):
		return self._ref_frame

	@property
	def frame_uid(self):
		'''	Frame of Reference UID of a collection point (`frame_reference_uid`).

			@returns str or None
		'''
		return frame_reference_uid(self._ref_frame)

	def __iter__(self):
		yield from self._pts

	def __len__(self):
		return 3

	def __getitem__(self, index):
		return self._pts[index]

	def __eq__(self, other):
		'''	Coordinate equality with an `ImageCoord`, tuple or list; numpy arrays compare element-wise.
		'''
		if isinstance(other, ImageCoord):
			return self._pts == other._pts
		if isinstance(other, (tuple, list)):
			return self._pts == tuple(other)
		return NotImplemented

	def __hash__(self):
		return hash(self._pts)

	def __array__(self, dtype=None, copy=None):
		'''	numpy array of the coordinates, always a new array: float64 unless numpy asks for another
			`dtype`, whatever the types the coordinates were given in.

			@raises ValueError when numpy asks for no copy (`copy=False`)
		'''
		if copy is False:
			raise ValueError('An ImageCoord converts to a new array; it cannot be viewed without a copy')
		return np.array(self._pts, dtype=np.float64 if dtype is None else dtype)

	__add__ = __radd__ = __sub__ = __rsub__ = __mul__ = __rmul__ = _point_arithmetic

	def __repr__(self):
		return 'ImageCoord(x=%r, y=%r, z=%r)' % self._pts

	def __str__(self):
		return '(x=%s,y=%s,z=%s)' % self._pts

	def create_sr(self, frame_uid=None, **kwargs):
		'''	SCOORD3D item of the point, in its own frame or, without one, in `frame_uid`.

			@input frame_uid (str, default=None): frame of a point that names none (a report passes its primary)
			@returns highdicom.sr.Scoord3DContentItem
			@raises ValueError for a point with no frame and no `frame_uid`
		'''
		from ...sr import srencode_coord3d
		return srencode_coord3d(_point_frame(self, frame_uid), self, name=self.name, point_type=self.type, **kwargs)


def frame_reference_uid(reference_frame):
	'''	Frame of Reference UID named by a point's `reference_frame`.

		@input reference_frame (ReferenceFrame, ImageTransformMatrix, str or None)
		@returns str or None
	'''
	if reference_frame is None:
		return None
	if isinstance(reference_frame, str):
		return reference_frame or None
	return getattr(reference_frame, 'uid', None) or None


def _point_frame(points, frame_uid=None):
	'''	Frame a point or point collection is written in: its own, else `frame_uid`.

		@raises ValueError when neither exists: a point is never written in a frame minted for it alone
	'''
	uid = points.frame_uid or frame_uid
	if not uid:
		raise ValueError('Points without a frame: set `reference_frame` to a frame of the report, or write them through a '
			'report whose primary imaging frame resolves (they are then placed in the primary)')
	return uid


class ImageCoordCollection(SRDataObjectCollection):
	'''	Collection of coordinates
	'''
	model = ImageCoord
	object_type_attr = 'point_type'

	def __init__(self, *args, reference_frame=None, name=None, point_type=None, **kwargs):
		self._ref_frame = reference_frame
		self._name = name
		super().__init__(*args, object_type=point_type, **kwargs)

	def _init_collection_models(self, *args, **kwargs):
		if not kwargs.get('reference_frame') and self.reference_frame:
			kwargs['reference_frame'] = self.reference_frame

		return super()._init_collection_models(*args, **kwargs)

	def create_sr(self, frame_uid=None, **kwargs):
		'''	SCOORD3D item of the collection, in its own frame or, without one, in `frame_uid`. Superseded by
			`LandmarkSet` for named points, which writes one item per landmark with its own identity.

			@input frame_uid (str, default=None): frame of a collection that names none (a report passes its primary)
			@returns highdicom.sr.Scoord3DContentItem
			@raises ValueError for a collection with no frame and no `frame_uid`
		'''
		from ...sr import srencode_coord3d
		return srencode_coord3d(_point_frame(self, frame_uid), self, name=self.name, point_type=self.type, **kwargs)

	@property
	def array(self):
		'''	The collection's coordinates as a new numpy array on every access, so it follows changes of
			membership and writing into it leaves the collection unchanged.

			@returns numpy.ndarray of shape (N, 3); (0, 3) for an empty collection
		'''
		from ...sr import points2array
		return points2array(self) if len(self) else np.zeros((0, 3))

	@property
	def reference_frame(self):
		return self._ref_frame

	@property
	def frame_uid(self):
		'''	Frame of Reference UID the collection's points are stored in (`frame_reference_uid`).

			@returns str or None
		'''
		return frame_reference_uid(self._ref_frame)

	@property
	def name(self):
		return self._name
