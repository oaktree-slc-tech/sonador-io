'''	SR data classes of the Sonador client: the local data model that DICOM-SR documents are parsed
	to and written from.

	* `SRDataObject` / `SRDataCollectionMember` / `SRDataObjectCollection`: base classes. Every object
		encodes itself with `create_sr` and exposes the result as `.sr`, built on every access.
	* Reference frames: `ReferenceFrame` (an imaging-backed frame, the Frame of Reference of a referenced series,
		or an application frame with a name and the unit of its points), `FrameEdge` (a rigid matrix from a frame
		to its single parent) and `FrameGraph`, the forest of frames a report holds. Paths use trusted and accepted
		legacy edges, forwards or through their inverses, and never pass through a quarantined frame; `convert`,
		`rotate`, `transform` and `representability` answer through them. Points are ingested once in the frame's
		unit (`Unit`, `DCMSR_FRAME_UNITS`) and stored in millimetres. The wire format and the resolution rules are in
		`sonador.apisettings.sr.frames`.
	* Spatial data: `ImageTransformMatrix`, `ImageCoord` and their collections, and `PixelCoord`. The two
		point classes carry no unit: `PixelCoord` is a `(column, row)` position on an image grid and
		`ImageCoord` an `(x, y, z)` triple, a position or a direction; the API returning a value states
		its role and unit. Both compare and hash as the tuple of their values and convert to numpy arrays;
		arithmetic is done in numpy.
	* Qualitative and quantitative data: `Finding`, `Measurement` and their collections. A `Finding`
		carries the Sonador-SR 0.3 per-finding properties of a Series Tag (`ImageReference`, tracking
		identifiers, extended meta, display attributes, preserved `extra_items`) and is read from a
		content item with `from_sr`. A `Measurement` carries the same attributes for a NUM item, plus
		its other NUM values and its coordinates (`Geometry`).
	* Typed quantitative tools: `LengthMeasurement`, `AngleMeasurement`, `CobbAngleMeasurement`,
		`CircleMeasurement` and `BidirectionalMeasurement`, on `GeometricMeasurement`;
		`measurement_class_for_type` selects the class a document reads to. A circle is held by its center,
		radius and plane (an image-domain `CIRCLE`, a patient-domain `ELLIPSE` of two equal perpendicular
		diameters), with optional construction points. A bidirectional measurement is held by its long and
		short axis as drawn, each with its own length.
	* Arrow annotations: `ArrowAnnotation`, a `Finding` with geometry (the Cornerstone `ArrowAnnotate` tool):
		a label (the meaning of a `CORNERSTONEFREETEXT` finding) or a coded finding, a tip and an optional tail
		in the image or the patient domain, and the per-finding properties; listed with the findings, never
		with the measurements.
	* Landmark sets: `Landmark` (a named point with a type, a description, display attributes and a Fiducial UID as
		its identity), `LandmarkCollection` (the ordered landmarks of a set) and `LandmarkSet` (a named, ordered set of
		landmarks in one frame or on one image), written as one TID 1501 group with the Cornerstone tool name
		`SonadorLandmarkSet`. `code_key` compares codes on their scheme and value. A set read from a document is
		written back as read until it is edited. The wire format, the reader outcomes and legacy point groups are in
		`sonador.apisettings.sr.landmarks`.
	* Report groups: `ReportGroup` (TID 1501, also read with `from_sr`), `ReportMetaGroup`,
		`VolumePointCollectionGroup` (superseded by landmark sets for named points), `LandmarkSetGroup`,
		`RawReportGroup` (a group written back as read) and `ReportGroupCollection`.

	The classes are defined in the submodules of this package, each importing only the ones before it:
	`core`, `geometry`, `frames`, `findings`, `measurements`, `circle`, `bidirectional`, `arrow`, `groups`
	and `landmarks`. This module re-exports all of them, so `from sonador.apisettings.base.sr import Finding`
	and the star import of `sonador.apisettings.base` give the same names as before.

	The constants these classes depend on are in `sonador.apisettings.base.constants`, the diagnostics they
	raise in `diagnostics`, the coded concept helpers in `concepts` and the tracking identifiers in
	`tracking`; the package `sonador.apisettings.base` re-exports all of them.
'''
# Imports of the module before it became a package, kept so that its namespace is unchanged
import abc, copy, functools, logging, math, numbers
from collections import namedtuple, OrderedDict
from typing import Sequence, Union

import numpy as np

from pydicom import Sequence as DcmSequence, Dataset as DcmDataset
from pydicom.sr.codedict import codes as dcmcodes
from pydicom.uid import generate_uid

from highdicom.sr.templates import Code, CodedConcept, MeasurementsAndQualitativeEvaluations
from highdicom.sr.value_types import ContainerContentItem, CodeContentItem, TextContentItem, NumContentItem

from client.utils.object import pick, omit
from client.utils.microservices import JsonObjectCollection

from ..constants import DCMSR_UNITS_MM, DCMSR_UNITS_MM2, DCMSR_UNITS_ANGLE_DEGREE, SONADOR_MEASUREMENT_TYPE_LENGTH, SONADOR_MEASUREMENT_TYPE_ANGLE, \
	SONADOR_MEASUREMENT_TYPE_COBB_ANGLE, SONADOR_MEASUREMENT_TYPE_CIRCLE, SONADOR_MEASUREMENT_TYPE_BIDIRECTIONAL, SONADOR_MEASUREMENT_TYPE_ARROW
from ..constants import SONADOR_SR, SONADOR_SCHEME_VERSION_03, SONADOR_MEASUREMENT_TYPE_LANDMARK_SET

from ..constants import SONADOR_MEASUREMENT_TYPE_SERIES_TAG
from ..concepts import dcm_code_value
from ..diagnostics import SRDiagnostic, SRDiagnosticError, SR_CONDITION_DEGENERATE_GEOMETRY, SR_CONDITION_FRAME_CONVENTION_AMBIGUOUS, \
	SR_CONDITION_FRAME_EDGE_INVALID, SR_CONDITION_FRAME_UID_COLLISION, SR_CONDITION_LANDMARK_LABEL_UNREPRESENTABLE, \
	SR_CONDITION_LANDMARK_LEGACY_NOT_MIGRATABLE, SR_CONDITION_LANDMARK_RESERVED_CONCEPT, SR_CONDITION_MEASUREMENT_NOT_COMPUTABLE, \
	SR_CONDITION_MEASUREMENT_UNCALIBRATED, SR_DIAGNOSTIC_ERROR, SR_DIAGNOSTIC_INFO, sr_diagnostic
from ..tracking import measurement_type_for_tracking_id, tracking_id_for_measurement_type, tracking_identifier_parts
from ...display_attrs import DisplayAttributes

logger = logging.getLogger(__name__)

from .core import *
from .core import _code_key
from .geometry import *
from .geometry import _point_rows, _point_arithmetic, _point_frame
from .frames import *
from .findings import *
from .findings import _DocumentTimepointMixin, _DisplayAttributesMixin
from .measurements import *
from .measurements import _stamp_frame, _distance, _as_points, _AngleBase
from .circle import *
from .circle import _unit_vector
from .bidirectional import *
from .arrow import *
from .groups import *
from .groups import _measurement_class
from .landmarks import *
from .landmarks import _code_state, _display_state, _blank, _refuse, _items_state, _holds_coordinate, _FrozenMixin, _NamedMixin, _landmark_point

# Names a star import of this package gives: what the module gave before it became a package, without
# the submodules themselves
__all__ = [_name for _name in dir() if not _name.startswith('_') and _name not in (
	'core', 'geometry', 'frames', 'findings', 'measurements', 'circle', 'bidirectional', 'arrow', 'groups', 'landmarks')]
