'''	Tracking identifiers and measurement types: a measurement group of a Sonador-SR document names the tool
	that drew it in its Tracking Identifier (`cornerstoneTools@^4.0.0:<tool>`), shared with the Viewer so
	that a document routes to the same tool on both sides. The table maps each identifier to a measurement
	type (`SONADOR_MEASUREMENT_TYPE_*`); a group whose identifier is not listed is a generic group.

	Each tool is described by a `MeasurementTool` in a registry. The built-in tools are registered on import;
	an application adds a tool of its own with `register_measurement_tool`, with the reader of its groups
	and the writer of its objects.

	@fn cornerstone_tracking_id: tracking identifier of a Cornerstone tool
	@fn register_measurement_tool, unregister_measurement_tool: add and remove a tool
	@fn measurement_tool_for_type, measurement_tool_for_tracking_id: tool of a type or of an identifier
	@fn measurement_types_of_kind: types of the registered tools of a kind
	@fn measurement_type_for_tracking_id: measurement type an identifier routes to
	@fn tracking_id_for_measurement_type: identifier written for a measurement type
	@fn tracking_identifier_parts: identifier and UID of a tracking identifier
'''
from collections import OrderedDict, namedtuple

from pydicom.sr.codedict import codes as dcmcodes

from .constants import SONADOR_MEASUREMENT_TYPE_SERIES_TAG, SONADOR_MEASUREMENT_TYPE_LENGTH, SONADOR_MEASUREMENT_TYPE_ANGLE, \
	SONADOR_MEASUREMENT_TYPE_COBB_ANGLE, SONADOR_MEASUREMENT_TYPE_CIRCLE, SONADOR_MEASUREMENT_TYPE_BIDIRECTIONAL, \
	SONADOR_MEASUREMENT_TYPE_ARROW, SONADOR_MEASUREMENT_TYPE_LANDMARK_SET
from .concepts import srcontent_is_named


# Tracking identifiers and measurement types

# dcmjs prefix followed by the Cornerstone tool type name; shared with the Viewer so that documents
# route to the same tool on both sides.
CORNERSTONE_TOOLS_SR_TAG = 'cornerstoneTools@^4.0.0'
CORNERSTONE3D_TOOLS_SR_TAG = 'Cornerstone3DTools@^0.1.0'			# written by the Cornerstone3D adapters; read only
CORNERSTONE_TOOL_SERIES_TAG = 'DICOMSRSeriesTagTool'
CORNERSTONE_TOOL_LENGTH = 'Length'
CORNERSTONE_TOOL_ANGLE = 'Angle'
CORNERSTONE_TOOL_COBB_ANGLE = 'CobbAngle'
CORNERSTONE_TOOL_CIRCLE = 'CircleROI'
CORNERSTONE_TOOL_BIDIRECTIONAL = 'Bidirectional'
CORNERSTONE_TOOL_ARROW = 'ArrowAnnotate'
CORNERSTONE_TOOL_LANDMARK_SET = 'SonadorLandmarkSet'			# a Sonador tool name: no stock Cornerstone tool reads it


def cornerstone_tracking_id(tool):
	'''	Tracking identifier string of a Cornerstone tool (`cornerstoneTools@^4.0.0:<tool>`).

		@input tool (str): Cornerstone tool type name
		@returns str
	'''
	return '%s:%s' % (CORNERSTONE_TOOLS_SR_TAG, tool)


DCMSR_TRACKING_ID_SERIES_TAG = cornerstone_tracking_id(CORNERSTONE_TOOL_SERIES_TAG)

# Kinds of measurement tool: a finding tool writes qualitative findings, a quantitative tool a typed
# measurement; any other tool has a reader and a writer of its own
MEASUREMENT_KIND_FINDING = 'finding'
MEASUREMENT_KIND_QUANTITATIVE = 'quantitative'
MEASUREMENT_KIND_OTHER = 'other'
MEASUREMENT_KINDS = (MEASUREMENT_KIND_FINDING, MEASUREMENT_KIND_QUANTITATIVE, MEASUREMENT_KIND_OTHER)


class MeasurementTool(namedtuple('MeasurementTool', ('measurement_type', 'tracking_ids', 'kind', 'parse_group', 'encode'))):
	'''	Description of a measurement tool: the measurement type, the tracking identifiers that route to it
		and, for a tool an application adds, the reader of its groups and the writer of its objects.

		@property measurement_type (str): measurement type (`SONADOR_MEASUREMENT_TYPE_*`, or a type of the application)
		@property tracking_ids (tuple of str): tracking identifiers that route to the type; the first is the
			one written
		@property kind (str): `finding`, `quantitative` or `other` (`MEASUREMENT_KINDS`)
		@property parse_group (callable or None): reader of a measurement group of the tool, called by the
			group reader as `parse_group(group, tracking_id, tracking_uid, strict=..., diagnostics=...,
			calibrations=..., **kwargs)` with the Measurement Group content item (pydicom.Dataset), its tracking
			identifier and UID and the options of `sonador.apisettings.sr.seriestag.srparse_report_group`. It
			returns the report group, or None to leave the group to the built-in group reader.
		@property encode (callable or None): writer of a measurement or finding of the type, called as
			`encode(obj, **kwargs)` with the object and the write options of
			`sonador.apisettings.sr.srencode_measurement` or `srencode_finding` (`sr_template`, `layout`,
			`diagnostics`, `strict`). It returns the content items the encoder it stands in for returns.
	'''
	__slots__ = ()

	def __new__(cls, measurement_type, tracking_ids, kind=MEASUREMENT_KIND_OTHER, parse_group=None, encode=None):
		'''	Describe a measurement tool.

			@input measurement_type (str): measurement type
			@input tracking_ids (str or iterable of str): tracking identifiers; the first is the one written
			@input kind (str, default='other'): `finding`, `quantitative` or `other`
			@input parse_group (callable, default=None): reader of a measurement group of the tool
			@input encode (callable, default=None): writer of a measurement or finding of the type

			@returns MeasurementTool
		'''
		tracking_ids = (tracking_ids,) if isinstance(tracking_ids, str) else tuple(tracking_ids)
		return super().__new__(cls, measurement_type, tracking_ids, kind, parse_group, encode)


# Tracking identifier -> measurement type. A group whose identifier is not listed is a generic group.
# The `cornerstoneTools` form of a tool comes first: it is the one written for a new measurement. The
# table follows the tool registry: the first identifiers of the built-in tools, their other identifiers,
# then the identifiers of the tools an application registered.
SONADOR_MEASUREMENT_TYPES = OrderedDict()

# Measurement type -> tool, in registration order
_MEASUREMENT_TOOLS = OrderedDict()


def _cornerstone_tool(measurement_type, tool, kind, cornerstone3d=True):
	'''	Description of a built-in tool drawn by a Cornerstone tool.

		@input measurement_type (str): one of `SONADOR_MEASUREMENT_TYPE_*`
		@input tool (str): Cornerstone tool type name
		@input kind (str): one of `MEASUREMENT_KINDS`
		@input cornerstone3d (bool, default=True): the Cornerstone3D form of the identifier is read as well

		@returns MeasurementTool
	'''
	tracking_ids = (cornerstone_tracking_id(tool),) + ((('%s:%s' % (CORNERSTONE3D_TOOLS_SR_TAG, tool)),) if cornerstone3d else ())
	return MeasurementTool(measurement_type, tracking_ids, kind)


_BUILTIN_MEASUREMENT_TOOLS = (
	_cornerstone_tool(SONADOR_MEASUREMENT_TYPE_SERIES_TAG, CORNERSTONE_TOOL_SERIES_TAG, MEASUREMENT_KIND_FINDING, cornerstone3d=False),
	_cornerstone_tool(SONADOR_MEASUREMENT_TYPE_LENGTH, CORNERSTONE_TOOL_LENGTH, MEASUREMENT_KIND_QUANTITATIVE),
	_cornerstone_tool(SONADOR_MEASUREMENT_TYPE_ANGLE, CORNERSTONE_TOOL_ANGLE, MEASUREMENT_KIND_QUANTITATIVE),
	_cornerstone_tool(SONADOR_MEASUREMENT_TYPE_COBB_ANGLE, CORNERSTONE_TOOL_COBB_ANGLE, MEASUREMENT_KIND_QUANTITATIVE),
	_cornerstone_tool(SONADOR_MEASUREMENT_TYPE_CIRCLE, CORNERSTONE_TOOL_CIRCLE, MEASUREMENT_KIND_QUANTITATIVE),
	_cornerstone_tool(SONADOR_MEASUREMENT_TYPE_BIDIRECTIONAL, CORNERSTONE_TOOL_BIDIRECTIONAL, MEASUREMENT_KIND_QUANTITATIVE),
	_cornerstone_tool(SONADOR_MEASUREMENT_TYPE_ARROW, CORNERSTONE_TOOL_ARROW, MEASUREMENT_KIND_OTHER),
	_cornerstone_tool(SONADOR_MEASUREMENT_TYPE_LANDMARK_SET, CORNERSTONE_TOOL_LANDMARK_SET, MEASUREMENT_KIND_OTHER, cornerstone3d=False),
)
_BUILTIN_MEASUREMENT_TYPES = frozenset(tool.measurement_type for tool in _BUILTIN_MEASUREMENT_TOOLS)


def _refresh_measurement_types():
	'''	Rewrite `SONADOR_MEASUREMENT_TYPES` in place from the tool registry.

		@returns None
	'''
	builtin = [tool for tool in _MEASUREMENT_TOOLS.values() if tool.measurement_type in _BUILTIN_MEASUREMENT_TYPES]
	entries = [(tool.tracking_ids[0], tool.measurement_type) for tool in builtin]
	entries.extend((tracking_id, tool.measurement_type) for tool in builtin for tracking_id in tool.tracking_ids[1:])
	entries.extend((tracking_id, tool.measurement_type) for tool in _MEASUREMENT_TOOLS.values()
		if tool.measurement_type not in _BUILTIN_MEASUREMENT_TYPES for tracking_id in tool.tracking_ids)
	SONADOR_MEASUREMENT_TYPES.clear()
	SONADOR_MEASUREMENT_TYPES.update(entries)


def register_measurement_tool(tool):
	'''	Add a measurement tool to the registry: its tracking identifiers route to its measurement type
		(`SONADOR_MEASUREMENT_TYPES`, `measurement_type_for_tracking_id`), its kind lists the type with
		`measurement_types_of_kind`, and its hooks read its groups and write its objects. Registering the
		tool the registry already holds for the type changes nothing.

		@input tool (MeasurementTool): the tool

		@returns MeasurementTool: the registry entry
		@raises ValueError for a tool without a measurement type or a tracking identifier, a kind outside
			`MEASUREMENT_KINDS`, a hook that is not callable, a measurement type registered to another tool or a
			tracking identifier that routes to another type
	'''
	if not isinstance(tool, MeasurementTool):
		raise ValueError('A measurement tool is registered as a MeasurementTool; got %r' % (tool,))
	if not tool.measurement_type or not isinstance(tool.measurement_type, str):
		raise ValueError('A measurement tool names its measurement type; got %r' % (tool.measurement_type,))
	if not tool.tracking_ids or not all(tracking_id and isinstance(tracking_id, str) for tracking_id in tool.tracking_ids) \
			or len(set(tool.tracking_ids)) != len(tool.tracking_ids):
		raise ValueError('Measurement tool %s needs distinct tracking identifiers; got %r' % (tool.measurement_type, tool.tracking_ids))
	if tool.kind not in MEASUREMENT_KINDS:
		raise ValueError('Unsupported kind for measurement tool %s: %s (supported: %s)' % (tool.measurement_type, tool.kind, ', '.join(MEASUREMENT_KINDS)))
	for hook in (tool.parse_group, tool.encode):
		if hook is not None and not callable(hook):
			raise ValueError('A hook of measurement tool %s is not callable: %r' % (tool.measurement_type, hook))

	registered = _MEASUREMENT_TOOLS.get(tool.measurement_type)
	if registered is not None:
		if registered != tool:
			raise ValueError('Measurement type %s is registered to another tool' % tool.measurement_type)
		return registered
	for tracking_id in tool.tracking_ids:
		if tracking_id in SONADOR_MEASUREMENT_TYPES:
			raise ValueError('Tracking identifier %s routes to measurement type %s' % (tracking_id, SONADOR_MEASUREMENT_TYPES[tracking_id]))

	_MEASUREMENT_TOOLS[tool.measurement_type] = tool
	_refresh_measurement_types()
	return tool


def unregister_measurement_tool(measurement_type):
	'''	Remove a tool an application registered: its tracking identifiers are unknown identifiers again.

		@input measurement_type (str): measurement type of the tool

		@returns MeasurementTool: the tool removed, or None when no tool is registered for the type
		@raises ValueError for the type of a built-in tool
	'''
	if measurement_type in _BUILTIN_MEASUREMENT_TYPES:
		raise ValueError('Measurement type %s is a built-in tool and stays registered' % measurement_type)
	tool = _MEASUREMENT_TOOLS.pop(measurement_type, None)
	if tool is not None:
		_refresh_measurement_types()
	return tool


def measurement_tool_for_type(measurement_type):
	'''	Tool registered for a measurement type.

		@input measurement_type (str or None): measurement type
		@returns MeasurementTool, or None for a type without a tool
	'''
	return _MEASUREMENT_TOOLS.get(measurement_type) if isinstance(measurement_type, str) else None


def measurement_tool_for_tracking_id(tracking_id):
	'''	Tool a tracking identifier routes to.

		@input tracking_id (str or None): tracking identifier of a measurement group
		@returns MeasurementTool, or None for an unknown or empty identifier
	'''
	return measurement_tool_for_type(measurement_type_for_tracking_id(tracking_id))


def measurement_types_of_kind(kind):
	'''	Measurement types of the registered tools of a kind, built-in and application, in registration order.

		@input kind (str): one of `MEASUREMENT_KINDS`
		@returns tuple of str
	'''
	return tuple(tool.measurement_type for tool in _MEASUREMENT_TOOLS.values() if tool.kind == kind)


for _tool in _BUILTIN_MEASUREMENT_TOOLS:
	register_measurement_tool(_tool)
del _tool

# Types of the built-in tools by kind. `measurement_types_of_kind` gives the types of every registered
# tool, those of an application included.
SONADOR_FINDING_TYPES = (SONADOR_MEASUREMENT_TYPE_SERIES_TAG,)		# qualitative (findings)
# Quantitative tools a measurement group is parsed to a typed measurement for
SONADOR_QUANTITATIVE_TYPES = (SONADOR_MEASUREMENT_TYPE_LENGTH, SONADOR_MEASUREMENT_TYPE_ANGLE, SONADOR_MEASUREMENT_TYPE_COBB_ANGLE,
	SONADOR_MEASUREMENT_TYPE_CIRCLE, SONADOR_MEASUREMENT_TYPE_BIDIRECTIONAL)


def measurement_type_for_tracking_id(tracking_id):
	'''	Measurement type a tracking identifier routes to.

		@input tracking_id (str): tracking identifier of a measurement group
		@returns str (`SONADOR_MEASUREMENT_TYPE_*`), or None for an unknown or empty identifier
	'''
	return SONADOR_MEASUREMENT_TYPES.get(tracking_id) if tracking_id else None


def tracking_id_for_measurement_type(measurement_type):
	'''	Tracking identifier written for a measurement type.

		@input measurement_type (str): one of `SONADOR_MEASUREMENT_TYPE_*`
		@returns str, or None for an unknown type
	'''
	for tracking_id, mtype in SONADOR_MEASUREMENT_TYPES.items():
		if mtype == measurement_type:
			return tracking_id
	return None


def tracking_identifier_parts(tracking):
	'''	Parts of a tracking identifier given as a string, a highdicom `TrackingIdentifier` or None.

		@returns tuple (str, str): (identifier, UID); the UID is None for a string, both are None
			for None
	'''
	if tracking is None:
		return (None, None)
	if isinstance(tracking, str):
		return (tracking, None)
	identifier, uid = None, None
	for item in tracking:
		if srcontent_is_named(item, dcmcodes.DCM.TrackingIdentifier):
			identifier = str(item.TextValue)
		elif srcontent_is_named(item, dcmcodes.DCM.TrackingUniqueIdentifier):
			uid = str(item.UID)
	return (identifier, uid)
