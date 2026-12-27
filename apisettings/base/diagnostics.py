'''	Diagnostics of DICOM-SR reading and writing: a diagnostic records one condition met in a document with
	a severity (`info`, `warning`, `error`) and a condition code (`SR_CONDITION_*`). `sr_diagnostic` appends
	it to the caller's list, logs it and, in strict mode, raises `SRDiagnosticError` for `warning` and
	`error`. The data classes, the encoders and the parsers all report through it.

	@class SRDiagnostic: one condition
	@class SRDiagnosticError: the exception of strict mode and of refused rewrites
	@fn sr_diagnostic: record a diagnostic
	@fn sr_refuse: raise the error of a refused edit or write
	@fn sr_diagnostics_with: filter a list of diagnostics
'''
import logging
from collections import namedtuple

# Diagnostics are logged on the channel of the SR settings package
logger = logging.getLogger('sonador.apisettings.sr')


# Parse diagnostics: `info` never fails anything; `strict=True` raises on `warning` (legacy repairs,
# document class upgrades) and `error` (dropped items, refused rewrites).
SR_DIAGNOSTIC_INFO = 'info'
SR_DIAGNOSTIC_WARNING = 'warning'
SR_DIAGNOSTIC_ERROR = 'error'
SR_DIAGNOSTIC_SEVERITIES = (SR_DIAGNOSTIC_INFO, SR_DIAGNOSTIC_WARNING, SR_DIAGNOSTIC_ERROR)
SR_DIAGNOSTIC_STRICT_SEVERITIES = (SR_DIAGNOSTIC_WARNING, SR_DIAGNOSTIC_ERROR)
SR_DIAGNOSTIC_LOG_LEVELS = {
	SR_DIAGNOSTIC_INFO: logging.INFO, SR_DIAGNOSTIC_WARNING: logging.WARNING, SR_DIAGNOSTIC_ERROR: logging.ERROR }

# Conditions
SR_CONDITION_MISSING_RELATIONSHIP = 'missing-relationship-type'
SR_CONDITION_SELECTED_FROM_IMAGE = 'selected-from-image-reference'
SR_CONDITION_VERSION_EQUALS_DESIGNATOR = 'coding-scheme-version-equals-designator'
SR_CONDITION_UNDEFINED_SCHEME_VERSION = 'undefined-scheme-version'
SR_CONDITION_GROUP_LEVEL_PROPERTIES = 'group-level-properties'
SR_CONDITION_OVERLENGTH_CODE_VALUE = 'overlength-code-value'
SR_CONDITION_OVERLENGTH_CODE_MEANING = 'overlength-code-meaning'
SR_CONDITION_PLACEHOLDER_PERSON_OBSERVER = 'placeholder-person-observer'
SR_CONDITION_INVALID_DISPLAY_COLOR = 'invalid-display-color'
SR_CONDITION_DISPLAY_COLOR_REPEATED = 'display-color-repeated'
SR_CONDITION_INVALID_DISPLAY_HINT = 'invalid-display-hint'
SR_CONDITION_DISPLAY_HINT_REPEATED = 'display-hint-repeated'
SR_CONDITION_ITEM_DROPPED = 'content-item-dropped'
SR_CONDITION_GROUP_WITHOUT_FINDING = 'series-tag-group-without-finding'
SR_CONDITION_BY_REFERENCE_ITEM = 'by-reference-item'
SR_CONDITION_DOCUMENT_CLASS_UPGRADED = 'document-class-upgraded'
SR_CONDITION_PREDECESSOR_CHAIN_UNVERIFIED = 'predecessor-chain-unverified'
SR_CONDITION_UID_ORDER_TIE_BREAK = 'sop-instance-uid-order-tie-break'
SR_CONDITION_SHARED_TRACKING_UID = 'shared-tracking-uid'
SR_CONDITION_UNSUPPORTED_TEMPLATE = 'unsupported-template'
SR_CONDITION_UNKNOWN_TRACKING_ID = 'unknown-tracking-identifier'
SR_CONDITION_UNRESOLVED_REFERENCE = 'unresolved-image-reference'
SR_CONDITION_ROOT_VALUE_TYPE_MISSING = 'root-value-type-missing'
SR_CONDITION_EMPTY_REPORT_CONTENT = 'empty-report-content'
SR_CONDITION_MEASUREMENT_VALUE_MISMATCH = 'measurement-value-mismatch'
SR_CONDITION_MEASUREMENT_VALUE_UNVERIFIED = 'measurement-value-unverified'
SR_CONDITION_MEASUREMENT_UNCALIBRATED = 'measurement-uncalibrated'
SR_CONDITION_MEASUREMENT_NOT_COMPUTABLE = 'measurement-not-computable'
SR_CONDITION_MEASUREMENT_WITHOUT_VALUE = 'measurement-without-value'
SR_CONDITION_MEASUREMENT_READ_AS_GENERIC = 'measurement-read-as-generic'
SR_CONDITION_FOREIGN_MEASUREMENT_LABEL = 'foreign-measurement-label'
SR_CONDITION_DEGENERATE_GEOMETRY = 'degenerate-geometry'
SR_CONDITION_INVALID_GEOMETRY = 'invalid-measurement-geometry'
SR_CONDITION_SCOORD3D_WITHOUT_FRAME = 'scoord3d-without-frame-of-reference'
SR_CONDITION_ANGLE_MIDDLE_POINTS_DIFFER = 'angle-middle-points-differ'
SR_CONDITION_UNREGISTERED_VIEW = 'unregistered-view-value'
SR_CONDITION_INVALID_DRAWING_PLANE = 'invalid-drawing-plane'
SR_CONDITION_PROVENANCE_ON_IMAGE_DOMAIN = 'patient-provenance-on-image-domain'
SR_CONDITION_UNKNOWN_SOURCE_SERIES = 'unknown-source-series'
SR_CONDITION_LEGACY_CIRCLE = 'legacy-circle-scoord3d'
SR_CONDITION_QUALIFIER_DROPPED = 'measurement-qualifier-dropped'
SR_CONDITION_AXES_NOT_ORDERED = 'axes-not-ordered'
SR_CONDITION_AXES_UNITS_DIFFER = 'axes-units-differ'
SR_CONDITION_STATISTICS_DROPPED = 'statistics-dropped'
SR_CONDITION_CONSTRUCTION_POINTS_DROPPED = 'construction-points-dropped'
SR_CONDITION_ARROW_LEGACY_GEOMETRY = 'arrow-legacy-geometry'
SR_CONDITION_ARROW_LABEL_FROM_FINDING_SITE = 'arrow-label-from-finding-site'
SR_CONDITION_ARROW_LABEL_FROM_COMMENT = 'arrow-label-from-comment'
SR_CONDITION_ARROW_WITHOUT_LABEL = 'arrow-without-label'
SR_CONDITION_DEGENERATE_ARROW = 'degenerate-arrow'
SR_CONDITION_ARROW_READ_AS_FINDING = 'arrow-read-as-finding'
SR_CONDITION_FRAME_UID_COLLISION = 'frame-uid-collision'
SR_CONDITION_FRAME_EDGE_INVALID = 'frame-edge-invalid'
SR_CONDITION_FRAME_EDGE_UNVERIFIED = 'frame-edge-unverified'
SR_CONDITION_FRAME_NODE_QUARANTINED = 'frame-node-quarantined'
SR_CONDITION_FRAME_STATUS_CONFLICT = 'frame-status-conflict'
SR_CONDITION_FRAME_STATUS_DEMOTED = 'frame-status-demoted'
SR_CONDITION_FRAME_EDGE_LEGACY = 'frame-edge-legacy'
SR_CONDITION_FRAME_NODE_INVALID = 'frame-node-invalid'
SR_CONDITION_FRAME_NODE_CONFLICT = 'frame-node-conflict'
SR_CONDITION_FRAME_NODE_MENTIONED_ONLY = 'frame-node-mentioned-only'
SR_CONDITION_FRAME_PRIMARY_UNRESOLVED = 'frame-primary-unresolved'
SR_CONDITION_FRAME_PRIMARY_INVALID = 'frame-primary-invalid'
SR_CONDITION_FRAME_PRIMARY_CHANGED = 'frame-primary-changed'
SR_CONDITION_LEGACY_TARGET_CHANGE = 'legacy-target-change'
SR_CONDITION_UNKNOWN_FRAME = 'unknown-frame'
SR_CONDITION_FRAME_CONVENTION_AMBIGUOUS = 'frame-convention-ambiguous'
SR_CONDITION_FRAME_POLICY_REFUSED = 'frame-policy-refused'
SR_CONDITION_LANDMARK_RESERVED_CONCEPT = 'landmark-reserved-concept'
SR_CONDITION_LANDMARK_LABEL_UNREPRESENTABLE = 'landmark-label-unrepresentable'
SR_CONDITION_LANDMARK_LABEL_DUPLICATE = 'landmark-label-duplicate'
SR_CONDITION_LANDMARK_LABEL_DUPLICATE_DROPPED = 'landmark-label-duplicate-dropped'
SR_CONDITION_LANDMARK_TYPE_ABSENT = 'landmark-type-absent'
SR_CONDITION_LANDMARK_TYPE_UNKNOWN = 'landmark-type-unknown'
SR_CONDITION_LANDMARK_PIXEL_ORIGIN_UNSUPPORTED = 'landmark-pixel-origin-unsupported'
SR_CONDITION_LANDMARK_SET_EMPTY = 'landmark-set-empty'
SR_CONDITION_LANDMARK_SET_READ_AS_GROUP = 'landmark-set-read-as-group'
SR_CONDITION_LANDMARK_SET_WITHOUT_NAME = 'landmark-set-without-name'
SR_CONDITION_LANDMARK_WITHOUT_POINT = 'landmark-without-point'
SR_CONDITION_LANDMARK_POINT_AMBIGUOUS = 'landmark-point-ambiguous'
SR_CONDITION_LANDMARK_POINT_INVALID = 'landmark-point-invalid'
SR_CONDITION_LANDMARK_IMAGE_REFERENCE_MISSING = 'landmark-image-reference-missing'
SR_CONDITION_LANDMARK_IMAGE_REFERENCE_AMBIGUOUS = 'landmark-image-reference-ambiguous'
SR_CONDITION_LANDMARK_POINT_OUT_OF_BOUNDS = 'landmark-point-out-of-bounds'
SR_CONDITION_LANDMARK_SET_MIXED_FRAMES = 'landmark-set-mixed-frames'
SR_CONDITION_DUPLICATE_FIDUCIAL_UID = 'duplicate-fiducial-uid'
SR_CONDITION_LANDMARK_IDENTITY_PROVISIONAL = 'landmark-identity-provisional'
SR_CONDITION_LANDMARK_SOURCE_SERIES_UNKNOWN = 'landmark-source-series-unknown'
SR_CONDITION_LANDMARK_CONVERSION_OPAQUE_GEOMETRY = 'landmark-conversion-opaque-geometry'
SR_CONDITION_LANDMARK_LEGACY_COLLECTION = 'landmark-legacy-collection'
SR_CONDITION_LANDMARK_LEGACY_MIGRATED = 'landmark-legacy-migrated'
SR_CONDITION_LANDMARK_LEGACY_NOT_MIGRATABLE = 'landmark-legacy-not-migratable'
SR_CONDITION_LANDMARK_SET_INVALID = 'landmark-set-invalid'

# Timepoints (`sonador.imaging.helpers.timepoint`): conditions of a timepoint item, of the documents of one SR series
# and of the members of one timepoint
SR_CONDITION_TIMEPOINT_MULTIPLE_ITEMS = 'timepoint-multiple-items'
SR_CONDITION_TIMEPOINT_MISSING_UID = 'timepoint-missing-uid'
SR_CONDITION_TIMEPOINT_INVALID_DATE = 'timepoint-invalid-date'
SR_CONDITION_TIMEPOINT_SERIES_CONFLICT = 'timepoint-series-conflict'
SR_CONDITION_TIMEPOINT_ATTRIBUTE_MISMATCH = 'timepoint-attribute-mismatch'


class SRDiagnostic(namedtuple('SRDiagnostic', ('severity', 'condition', 'path', 'value', 'message'))):
	'''	One condition met while reading or writing a DICOM-SR document. `info` records a fact,
		`warning` a repair the reader made, `error` a content item that was dropped or a rewrite that
		was refused.

		@property severity (str): `info`, `warning` or `error`
		@property condition (str): condition code (`SR_CONDITION_*`)
		@property path (str): location in the content tree (tracking UID, concept, item index), or None
		@property value: offending value, if any
		@property message (str): description
	'''
	__slots__ = ()

	def __str__(self):
		return '[%s] %s%s: %s' % (self.severity, self.condition, (' at %s' % self.path) if self.path else '', self.message)


class SRDiagnosticError(ValueError):
	'''	Raised in strict mode for a `warning` or `error` diagnostic, and by the writers for a document
		that cannot be rewritten (a by-reference content item).

		@property diagnostic (SRDiagnostic): the diagnostic raised
	'''
	def __init__(self, diagnostic):
		self.diagnostic = diagnostic
		super().__init__(str(diagnostic))


def sr_diagnostic(diagnostics, severity, condition, message, path=None, value=None, strict=False):
	'''	Record a diagnostic: appended to `diagnostics` when a list is given, logged at the level of
		its severity and, in strict mode, raised for `warning` and `error`.

		@input diagnostics (list or None): list the diagnostic is appended to
		@input severity (str): `info`, `warning` or `error`
		@input condition (str): condition code (`SR_CONDITION_*`)
		@input message (str): description
		@input path (str, default=None): location in the content tree
		@input value (default=None): offending value
		@input strict (bool, default=False): raise SRDiagnosticError for `warning` and `error`

		@returns SRDiagnostic
		@raises ValueError for an unknown severity
	'''
	if severity not in SR_DIAGNOSTIC_SEVERITIES:
		raise ValueError('Invalid diagnostic severity: %s' % severity)
	diagnostic = SRDiagnostic(severity, condition, path, value, message)
	if diagnostics is not None:
		diagnostics.append(diagnostic)
	logger.log(SR_DIAGNOSTIC_LOG_LEVELS[severity], 'DICOM-SR %s', str(diagnostic))
	if strict and severity in SR_DIAGNOSTIC_STRICT_SEVERITIES:
		raise SRDiagnosticError(diagnostic)
	return diagnostic


def sr_refuse(condition, message, path=None, value=None):
	'''	Refuse an edit or a write: raise `SRDiagnosticError` with an `error` diagnostic. Nothing is logged or
		recorded; the caller that catches the error decides what to report.

		@input condition (str): condition code (`SR_CONDITION_*`)
		@input message (str): description
		@input path (str, default=None): location in the content tree
		@input value (default=None): offending value

		@returns None: the function always raises
		@raises SRDiagnosticError
	'''
	raise SRDiagnosticError(SRDiagnostic(SR_DIAGNOSTIC_ERROR, condition, path, value, message))


def sr_diagnostics_with(diagnostics, severity=None, condition=None):
	'''	Diagnostics of a list filtered by severity and/or condition.

		@returns list of SRDiagnostic
	'''
	return [d for d in (diagnostics or [])
		if (severity is None or d.severity == severity) and (condition is None or d.condition == condition)]
