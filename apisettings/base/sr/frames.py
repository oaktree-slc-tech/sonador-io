'''	Reference frames of a report: `ReferenceFrame` (an imaging-backed frame or an application frame with a
	name and the unit of its points), `FrameEdge` (a rigid matrix from a frame to its single parent) and
	`FrameGraph`, the forest of frames a report holds, which converts points between frames.
'''
import numpy as np
from collections import OrderedDict, namedtuple

from pydicom.sr.codedict import codes as dcmcodes
from pydicom.uid import generate_uid

from ..diagnostics import SRDiagnostic, SRDiagnosticError, SR_CONDITION_FRAME_EDGE_INVALID, SR_CONDITION_FRAME_UID_COLLISION, SR_DIAGNOSTIC_ERROR

from .core import SRDataCollectionMember
from .geometry import DCMSR_MATRIX_CONVENTION_COLUMN, DCMSR_RIGID_CHECK_MESSAGES, DCMSR_UNIT_MM, ImageCoord, ImageTransformMatrix, _point_rows, \
	frame_unit, matrix_4x4, rigid_failure


# Reference frames and the frame graph

# Edge states: a trusted edge and an accepted legacy edge carry paths; an unverified one carries none
DCMSR_FRAME_EDGE_TRUSTED = 'trusted'
DCMSR_FRAME_EDGE_UNVERIFIED = 'unverified'
DCMSR_FRAME_EDGE_LEGACY = 'legacy'
DCMSR_FRAME_EDGE_USABLE = frozenset((DCMSR_FRAME_EDGE_TRUSTED, DCMSR_FRAME_EDGE_LEGACY))

# Representability of geometry against a target frame
DCMSR_FRAME_NATIVE = 'native'
DCMSR_FRAME_REGISTERED = 'registered'
DCMSR_FRAME_UNREGISTERED = 'unregistered'
DCMSR_FRAME_NOT_APPLICABLE = 'not-applicable'

# Evidence a document holds for a frame UID
DCMSR_FRAME_EVIDENCE_REFERENCE = 'reference'
DCMSR_FRAME_EVIDENCE_CONTAINER = 'container'
DCMSR_FRAME_EVIDENCE_ITEM = 'item'
DCMSR_FRAME_EVIDENCE_DECLARATION = 'declaration'
DCMSR_FRAME_EVIDENCE_MENTION = 'mention'

# Where a frame's name comes from: its own valid container, or the Transformation Comment of its item
# (kept internally, never displayed)
DCMSR_FRAME_NAME_CONTAINER = 'container'
DCMSR_FRAME_NAME_COMMENT = 'comment'


class FrameConversionError(ValueError):
	'''	A conversion, a representability query or a write policy refused for want of a trusted path.

		@property reason (str): why there is no path: `no trusted path`, `quarantined`, `no target`, `unknown-frame`, or the
			reason of the source's unverified edge
		@property source_uid, target_uid (str or None): the frames involved
	'''
	def __init__(self, message, reason=None, source_uid=None, target_uid=None):
		super().__init__(message)
		self.reason = reason
		self.source_uid = source_uid
		self.target_uid = target_uid


class ReferenceFrame(SRDataCollectionMember):
	'''	Coordinate frame of patient-domain geometry: a node of the frame graph.

		An **imaging-backed** frame is the Frame of Reference of an imaging series the report references; its
		UID is that series' Frame of Reference UID and its unit is millimetres. An **application** frame has a
		UID minted once (or supplied by the caller), a name, an optional coded identity and description, and the
		unit the caller's points are given in. Stored geometry is always in millimetres; `to_mm` ingests caller
		points once.

		@property uid (str): Frame of Reference UID
		@property name (str or None): display name, required for an application frame
		@property name_source (str or None): `container` or `comment` (an item's Transformation Comment, internal only)
		@property code (Code or None): coded identity
		@property unit (Unit): unit of the caller's points
		@property description (str or None)
		@property imaging_backed (bool): the Frame of Reference of a referenced imaging series
		@property is_primary (bool): the primary imaging frame of the graph
		@property parent_uid (str or None): declared parent; None for a root
		@property evidence (set of str): `reference`, `container`, `item`, `declaration`, `mention`
		@property established (bool): has a record of its own (a referenced series, or its own valid container);
			only an established frame can be the target of an edge
		@property quarantined (bool): an input `.Unverified` declaration or quarantine determined by this read;
			excluded from every cross-frame path in either direction, sticky until the caller re-declares the frame
		@property reason (str or None): reason of the frame's classification when it is not trusted
		@property imported (bool): read from a document (its records are retained and written back as read)
	'''
	def __init__(self, uid=None, name=None, unit=DCMSR_UNIT_MM, code=None, description=None, imaging_backed=False,
			parent_uid=None, **kwargs):
		'''	@input uid (str, default=new UID for an application frame): Frame of Reference UID; required for an
				imaging-backed frame
			@input name (str, default=None): display name
			@input unit (str or Unit, default='mm'): unit of the caller's points; imaging-backed frames are `mm`
			@input code (Code, default=None): coded identity
			@input description (str, default=None)
			@input imaging_backed (bool, default=False)
			@input parent_uid (str, default=None): declared parent (set by `FrameGraph.add_edge`)

			@raises ValueError for an imaging-backed frame without a UID or with a unit other than `mm`, or a
				unit outside the registry
		'''
		super().__init__(**kwargs)
		unit = frame_unit(unit)
		if imaging_backed:
			if not uid:
				raise ValueError('An imaging-backed frame takes the Frame of Reference UID of its series; none given')
			if unit != DCMSR_UNIT_MM:
				raise ValueError('An imaging-backed frame is in millimetres; got %s' % unit.ucum)
		self.uid = str(uid) if uid else generate_uid()
		self.name = name
		self.name_source = DCMSR_FRAME_NAME_CONTAINER if name else None
		self.code = code
		self.unit = unit
		self.description = description
		self.imaging_backed = bool(imaging_backed)
		self.parent_uid = parent_uid
		self.evidence = set((DCMSR_FRAME_EVIDENCE_REFERENCE,)) if imaging_backed else set()
		self.established = True
		self.quarantined = False
		self.reason = None
		self.imported = False
		self.graph = None

	@property
	def is_primary(self):
		return self.graph is not None and self.graph.primary_uid == self.uid

	def to_mm(self, points):
		'''	Ingest caller points given in the frame's unit: millimetre points for geometry in this frame.

			@input points (sequence of (x, y, z))
			@returns tuple of ImageCoord, in millimetres
		'''
		return tuple(ImageCoord(*(float(c) * self.unit.to_mm for c in p)) for p in _point_rows(points))

	def from_mm(self, points):
		'''	Millimetre points of this frame expressed in the frame's unit.

			@input points (sequence of (x, y, z)): millimetres
			@returns tuple of ImageCoord, in `unit`
		'''
		return tuple(ImageCoord(*(float(c) / self.unit.to_mm for c in p)) for p in _point_rows(points))

	def __repr__(self):
		return 'ReferenceFrame(uid=%r, name=%r, imaging_backed=%r, parent_uid=%r)' % (self.uid, self.name, self.imaging_backed, self.parent_uid)

	def create_sr(self, **kwargs):
		from ...sr.frames import srencode_frame_container
		return srencode_frame_container(self, **kwargs)


class FrameEdge:
	'''	Declared edge of the frame graph: a rigid matrix mapping a frame to its single parent.

		@property source_uid, target_uid (str): the frame and its parent
		@property matrix (ImageTransformMatrix): millimetres, DICOM layout, source -> target
		@property state (str): `trusted`, `unverified` or `legacy`
		@property reason (str or None): reason of an unverified edge (`DCMSR_FRAME_REASON_*` of `sonador.apisettings.sr.frames`)
		@property fiducials (pydicom.Sequence or None): Used Fiducials of an edge derived from landmark points
		@property imported (bool): read from a document; its Registration item is written back as read
		@property usable (bool): the edge may carry a path (trusted or accepted legacy)
	'''
	def __init__(self, source_uid, target_uid, matrix, state=DCMSR_FRAME_EDGE_TRUSTED, reason=None, fiducials=None, imported=False):
		self.source_uid = source_uid
		self.target_uid = target_uid
		self.matrix = matrix
		self.state = state
		self.reason = reason
		self.fiducials = fiducials
		self.imported = imported

	@property
	def usable(self):
		return self.state in DCMSR_FRAME_EDGE_USABLE and self.target_uid is not None

	def __repr__(self):
		return 'FrameEdge(%r -> %r, state=%r, reason=%r)' % (self.source_uid, self.target_uid, self.state, self.reason)


class FrameGraph:
	'''	Forest of reference frames connected by rigid edges. Answers, for any two frames, whether a path of
		trusted (and accepted legacy) edges exists and what the composed transform is, traversing edges
		backwards through their inverses. **A path never passes through a quarantined frame**, in any
		position: source, target or an intermediate node. An exact frame match needs no path.

		Built by the report from its references (imaging-backed frames) and, for a document, from its
		Registration items, frame containers and declarations (`sonador.apisettings.sr.frames`); the caller
		adds application frames and edges.

		@property primary_uid (str or None): the primary imaging frame for this session
		@property persisted_primary_uid (str or None): the valid `.Primary` read from the document
		@property edges (OrderedDict): `source_uid -> FrameEdge`
	'''
	def __init__(self):
		self._frames = OrderedDict()
		self.edges = OrderedDict()
		self.primary_uid = None
		self.persisted_primary_uid = None
		self.imaging_series = OrderedDict()		# Frame of Reference UID -> [Series Instance UID]
		self.document = None					# imported records (`SRFrameRecords`) of a parsed document

	# ---- frames ----

	def __iter__(self):
		return iter(self._frames.values())

	def __len__(self):
		return len(self._frames)

	def __contains__(self, uid):
		return getattr(uid, 'uid', uid) in self._frames

	def frame(self, uid):
		'''	@input uid (str or ReferenceFrame)
			@returns ReferenceFrame, or None when the graph does not know the UID
		'''
		return self._frames.get(getattr(uid, 'uid', uid))

	@property
	def primary(self):
		return self.frame(self.primary_uid) if self.primary_uid else None

	@property
	def imaging_frames(self):
		return [f for f in self._frames.values() if f.imaging_backed]

	def _put(self, frame):
		frame.graph = self
		self._frames[frame.uid] = frame
		return frame

	def add_imaging_frame(self, uid, series_uid=None):
		'''	Record the Frame of Reference of a referenced imaging series. Several series sharing one UID are one
			frame.

			@input uid (str): Frame of Reference UID
			@input series_uid (str, default=None): Series Instance UID of the series
			@returns ReferenceFrame
		'''
		frame = self._frames.get(uid)
		if frame is None:
			frame = self._put(ReferenceFrame(uid, imaging_backed=True))
		else:
			frame.imaging_backed = True
			frame.established = True
			frame.evidence.add(DCMSR_FRAME_EVIDENCE_REFERENCE)
		series = self.imaging_series.setdefault(uid, [])
		if series_uid and series_uid not in series:
			series.append(series_uid)
		return frame

	def add_frame(self, frame=None, **kwargs):
		'''	Declare an application frame (a root until an edge is added). Re-declaring a frame read from a
			document (after `remove_frame`) is how a caller lifts its quarantine: the writer then generates its
			records afresh, with no status declaration.

			@input frame (ReferenceFrame, default=a new frame from `kwargs`)
			@input kwargs: `ReferenceFrame` arguments (`uid`, `name`, `unit`, `code`, `description`)

			@returns ReferenceFrame
			@raises SRDiagnosticError `frame-uid-collision` for a UID equal to an imaging-backed frame's, and
				`frame-edge-invalid` for a UID the graph already holds, or an application frame without a name
		'''
		frame = frame if frame is not None else ReferenceFrame(**kwargs)
		existing = self._frames.get(frame.uid)
		if existing is not None and existing.imaging_backed:
			raise SRDiagnosticError(SRDiagnostic(SR_DIAGNOSTIC_ERROR, SR_CONDITION_FRAME_UID_COLLISION, None, frame.uid,
				'Application frame %s has the UID of an imaging-backed frame; an application UID must be its own' % frame.uid))
		if existing is not None and (existing.imported or existing.established):
			raise SRDiagnosticError(SRDiagnostic(SR_DIAGNOSTIC_ERROR, SR_CONDITION_FRAME_EDGE_INVALID, None, frame.uid,
				'Frame %s is already declared; remove it with `remove_frame` before declaring it again' % frame.uid))
		if not frame.imaging_backed and not frame.name:
			raise SRDiagnosticError(SRDiagnostic(SR_DIAGNOSTIC_ERROR, SR_CONDITION_FRAME_EDGE_INVALID, None, frame.uid,
				'Application frame %s needs a name' % frame.uid))
		frame.evidence = set((DCMSR_FRAME_EVIDENCE_CONTAINER,)) | ((existing.evidence & set((DCMSR_FRAME_EVIDENCE_MENTION,))) if existing else set())
		frame.established = True
		frame.quarantined = False
		frame.reason = None
		frame.imported = False
		return self._put(frame)

	def remove_frame(self, uid):
		'''	Remove a frame and its outgoing edge from the graph, with the records read for it: its container, its
			Registration item and its status declarations. Geometry and other frames that name it keep their
			reference; declare the frame again (`add_frame`, `add_edge`) to replace it. An imaging-backed frame
			keeps its node and loses its outgoing edge only.

			@input uid (str or ReferenceFrame)
			@returns ReferenceFrame or None: the frame removed
		'''
		uid = getattr(uid, 'uid', uid)
		frame = self._frames.get(uid)
		self.edges.pop(uid, None)
		if self.document is not None:
			self.document.drop(uid)
		if frame is None:
			return None
		if frame.imaging_backed:
			frame.parent_uid = None
			frame.quarantined = False
			frame.reason = None
			frame.imported = False
			frame.evidence = set((DCMSR_FRAME_EVIDENCE_REFERENCE,))
			return frame
		del self._frames[uid]
		return frame

	# ---- edges ----

	def add_edge(self, matrix, source, target, convention=DCMSR_MATRIX_CONVENTION_COLUMN, fiducials=None):
		'''	Declare the edge of a frame to its parent: a rigid matrix mapping the source frame to the target.

			@input matrix (ImageTransformMatrix or array-like): millimetres, source -> target
			@input source, target (str or ReferenceFrame): the frame and its parent, both in the graph
			@input convention (str, default='column'): convention of an array-like `matrix` (see `ImageTransformMatrix`)
			@input fiducials (pydicom.Sequence, default=the matrix's): Used Fiducials, for an edge derived from landmarks.
				The matrix's image references and method codes are written with the edge as well.

			@returns FrameEdge
			An imported frame that is clean (a parentless root) is written afresh once it has an edge: its retained
			container is replaced by the generated one. A quarantined frame must be re-declared first.

			@raises SRDiagnosticError `frame-edge-invalid` before anything is encoded or the graph changes, for a source
				or parent the graph does not hold (or a parent that is not established), a quarantined source, a second
				parent, a cycle or a non-rigid matrix
		'''
		source_uid, target_uid = getattr(source, 'uid', source), getattr(target, 'uid', target)

		def refuse(reason, message):
			raise SRDiagnosticError(SRDiagnostic(SR_DIAGNOSTIC_ERROR, SR_CONDITION_FRAME_EDGE_INVALID, None, source_uid,
				'Edge %s -> %s refused (%s): %s' % (source_uid, target_uid, reason, message)))

		if not isinstance(matrix, ImageTransformMatrix):
			matrix = ImageTransformMatrix(matrix, uid=source_uid, convention=convention)
		source_frame, target_frame = self._frames.get(source_uid), self._frames.get(target_uid)
		if source_frame is None:
			refuse('no-parent', 'the source frame is not in the graph; add it first')
		if source_frame.quarantined:
			refuse('quarantined', 'the frame is quarantined; re-declare it first (`remove_frame`, then `add_frame`), which drops '
				'its retained records and its quarantine')
		if target_frame is None or not target_frame.established:
			refuse('no-parent', 'the parent frame is not an established frame of the graph')
		if source_uid == target_uid:
			refuse('cycle', 'a frame cannot be its own parent')
		if source_uid in self.edges:
			refuse('second-parent', 'the frame already has a parent (%s); remove the frame and declare it again' % self.edges[source_uid].target_uid)
		ancestor, seen = target_uid, set()
		while ancestor is not None and ancestor not in seen:
			if ancestor == source_uid:
				refuse('cycle', 'the parent is a descendant of the frame')
			seen.add(ancestor)
			ancestor = self.edges[ancestor].target_uid if ancestor in self.edges else None
		check = matrix.rigid_check
		if check is not None:
			refuse('non-rigid:%s' % check, DCMSR_RIGID_CHECK_MESSAGES[check])

		fiducials = fiducials if fiducials is not None else matrix.fiducials
		edge = FrameEdge(source_uid, target_uid, ImageTransformMatrix(matrix_4x4(matrix.matrix), uid=source_uid,
			comment=matrix.comment or source_frame.name, fiducials=fiducials, ref_images=matrix.ref_images,
			codes=matrix.codes, source_frame=source_uid, target_frame=target_uid), fiducials=fiducials)
		self.edges[source_uid] = edge
		source_frame.parent_uid = target_uid
		if source_frame.imported:
			# A clean imported frame given an edge is written afresh: its retained records are replaced by the
			# generated container and item, so the document never holds two records for it
			if self.document is not None:
				self.document.drop(source_uid)
			source_frame.imported = False
			source_frame.reason = None
			source_frame.evidence = (source_frame.evidence - set((DCMSR_FRAME_EVIDENCE_ITEM, DCMSR_FRAME_EVIDENCE_DECLARATION))) \
				| set((DCMSR_FRAME_EVIDENCE_CONTAINER,))
		return edge

	def edge(self, source):
		return self.edges.get(getattr(source, 'uid', source))

	# ---- paths ----

	def is_quarantined(self, uid):
		frame = self._frames.get(uid)
		return frame is not None and frame.quarantined

	def path(self, source, target):
		'''	Path of usable edges (trusted and accepted legacy) from `source` to `target`, each traversed forwards
			(source -> parent) or backwards (through the inverse), through no quarantined frame and no frame the graph
			no longer holds (a removed parent disconnects its children).

			@input source, target (str or ReferenceFrame)
			@returns
				- list of (FrameEdge, bool forwards): the path; empty for the same frame
				- None when no such path exists
		'''
		source_uid, target_uid = getattr(source, 'uid', source), getattr(target, 'uid', target)
		if source_uid == target_uid:
			return []
		if source_uid not in self._frames or target_uid not in self._frames:
			return None
		if self.is_quarantined(source_uid) or self.is_quarantined(target_uid):
			return None
		adjacency = OrderedDict()
		for edge in self.edges.values():
			if not edge.usable or edge.source_uid not in self._frames or edge.target_uid not in self._frames:
				continue
			if self.is_quarantined(edge.source_uid) or self.is_quarantined(edge.target_uid):
				continue
			adjacency.setdefault(edge.source_uid, []).append((edge, True, edge.target_uid))
			adjacency.setdefault(edge.target_uid, []).append((edge, False, edge.source_uid))
		previous, queue = {source_uid: None}, [source_uid]
		while queue:
			node = queue.pop(0)
			if node == target_uid:
				steps = []
				while previous[node] is not None:
					edge, forwards, before = previous[node]
					steps.append((edge, forwards))
					node = before
				return list(reversed(steps))
			for edge, forwards, nxt in adjacency.get(node, ()):
				if nxt not in previous:
					previous[nxt] = (edge, forwards, node)
					queue.append(nxt)
		return None

	def reachable(self, source):
		'''	Frames reachable from `source` through usable edges and no quarantined frame, `source` excluded.

			@returns list of str, in graph order
		'''
		source_uid = getattr(source, 'uid', source)
		return [uid for uid in self._frames if uid != source_uid and self.path(source_uid, uid) is not None]

	def _refusal(self, source_uid, target_uid):
		'''	Reason a path is missing, for the refusal message: the source's own quarantine or unverified edge, a
			quarantined target, else no trusted path.
		'''
		for uid in (source_uid, target_uid):
			frame = self._frames.get(uid)
			if frame is None:
				return 'unknown-frame'
		source = self._frames[source_uid]
		if source.quarantined:
			return 'quarantined'
		edge = self.edges.get(source_uid)
		if edge is not None and not edge.usable:
			return edge.reason or 'unverified'
		if self._frames[target_uid].quarantined:
			return 'quarantined'
		return 'no trusted path'

	def transform(self, source, target):
		'''	Composed rigid transform from `source` to `target` along `path`.

			@returns ImageTransformMatrix: millimetres, source -> target
			@raises FrameConversionError when no path exists (with the reason)
		'''
		source_uid, target_uid = getattr(source, 'uid', source), getattr(target, 'uid', target)
		steps = self.path(source_uid, target_uid)
		if steps is None:
			reason = self._refusal(source_uid, target_uid)
			raise FrameConversionError('No conversion from frame %s to frame %s: %s' % (source_uid, target_uid, reason),
				reason=reason, source_uid=source_uid, target_uid=target_uid)
		composed = np.identity(4)
		for edge, forwards in steps:
			matrix = edge.matrix.rigid_matrix()
			composed = (matrix if forwards else np.linalg.inv(matrix)).dot(composed)
		failed = rigid_failure(composed)
		if failed is not None:
			raise FrameConversionError('The composed transform from %s to %s %s' % (source_uid, target_uid, DCMSR_RIGID_CHECK_MESSAGES[failed]),
				reason='non-rigid:%s' % failed, source_uid=source_uid, target_uid=target_uid)
		return ImageTransformMatrix(composed, source_frame=source_uid, target_frame=target_uid)

	def convert(self, points, source, target):
		'''	Points of `source` expressed in `target`, both in millimetres.

			@input points (sequence of (x, y, z)): millimetres, in `source`
			@returns tuple of ImageCoord
			@raises FrameConversionError when no path exists
		'''
		return self.transform(source, target).convert(points)

	def rotate(self, directions, source, target):
		'''	Directions of `source` expressed in `target` (rotation only, never scaled).

			@returns tuple of ImageCoord
			@raises FrameConversionError when no path exists
		'''
		return self.transform(source, target).rotate_directions(directions)

	def resolve_target(self, target=None):
		'''	Target of a target-dependent call: the one given, else the primary.

			@returns str
			@raises FrameConversionError (`no target`) when neither exists
		'''
		target_uid = getattr(target, 'uid', target)
		if target_uid:
			return target_uid
		if self.primary_uid:
			return self.primary_uid
		raise FrameConversionError('frame-primary-unresolved: the report has no primary imaging frame; pass `target`',
			reason='no target')

	def representability(self, frame_uid, target=None):
		'''	State of geometry stored in `frame_uid` against a target frame.

			@input frame_uid (str or ReferenceFrame)
			@input target (str or ReferenceFrame, default=the primary)
			@returns str: `native`, `registered` (a usable path through no quarantined frame) or `unregistered`
			@raises FrameConversionError (`no target`) without a target or a primary
		'''
		target_uid = self.resolve_target(target)
		frame_uid = getattr(frame_uid, 'uid', frame_uid)
		if frame_uid == target_uid:
			return DCMSR_FRAME_NATIVE
		return DCMSR_FRAME_REGISTERED if self.path(frame_uid, target_uid) is not None else DCMSR_FRAME_UNREGISTERED


# Image referenced by a finding: one SOP instance (frame number only for multiframe classes) and the
# series it belongs to, resolved from the document evidence when read from a document.
# `study_uid` is the study the referenced instance belongs to, as recorded in a document's evidence
# sequences (None when unknown: the document's own study is assumed when writing evidence)
ImageReference = namedtuple('ImageReference', ('sop_class_uid', 'sop_instance_uid', 'frame_number', 'series_uid', 'study_uid'))
ImageReference.__new__.__defaults__ = (None, None, None)

DCMSR_FINDING = dcmcodes.DCM.Finding
