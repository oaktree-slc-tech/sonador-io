'''	Tests of the measurement tool registry: the tables of the built-in tools, the registration of a tool by
	an application, the lookups, and the group reader and the encoders handing the groups and objects of a
	registered tool to its hooks. The documents are synthetic and built by the tests.
'''
import io, logging, unittest
from collections import OrderedDict

import pydicom
from pydicom.dataset import Dataset
from pydicom.sr.codedict import codes

from highdicom.sr import CodedConcept
from highdicom.sr.templates import QualitativeEvaluation

from ...apisettings.base import Finding, FindingCollection, Measurement, MeasurementCollection, ReportGroup, ImageReference, \
	DCMSR_FINDING, DCMSR_UNITS_MM
from ...apisettings.base import tracking
from ...apisettings.base.tracking import MeasurementTool, register_measurement_tool, unregister_measurement_tool, \
	measurement_tool_for_type, measurement_tool_for_tracking_id, measurement_types_of_kind, measurement_type_for_tracking_id, \
	tracking_id_for_measurement_type, SONADOR_MEASUREMENT_TYPES, SONADOR_FINDING_TYPES, SONADOR_QUANTITATIVE_TYPES, \
	MEASUREMENT_KINDS, MEASUREMENT_KIND_FINDING, MEASUREMENT_KIND_QUANTITATIVE, MEASUREMENT_KIND_OTHER
from ...apisettings.sr import SR_CONDITION_UNKNOWN_TRACKING_ID, dcm_code_value, sr_diagnostics_with
from ...apisettings.sr import seriestag
from ...imaging.helpers.sr import SonadorImagingMeasurementReport
from ...imaging.helpers.sr.parse import srdoc_measurement_groups, srdoc_children


__all__ = ['ToolsBuiltinTablesTestCase', 'ToolsRegistrationTestCase', 'ToolsParseHookTestCase', 'ToolsEncodeHookTestCase']


def setUpModule():
	logging.getLogger('sonador').setLevel(logging.CRITICAL)


def tearDownModule():
	logging.getLogger('sonador').setLevel(logging.NOTSET)


# The tables of the built-in tools, written down independently of the registry
BUILTIN_MEASUREMENT_TYPES = OrderedDict((
	('cornerstoneTools@^4.0.0:DICOMSRSeriesTagTool', 'series-tag'),
	('cornerstoneTools@^4.0.0:Length', 'length'),
	('cornerstoneTools@^4.0.0:Angle', 'angle'),
	('cornerstoneTools@^4.0.0:CobbAngle', 'cobb-angle'),
	('cornerstoneTools@^4.0.0:CircleROI', 'circle'),
	('cornerstoneTools@^4.0.0:Bidirectional', 'bidirectional'),
	('cornerstoneTools@^4.0.0:ArrowAnnotate', 'arrow'),
	('cornerstoneTools@^4.0.0:SonadorLandmarkSet', 'landmark-set'),
	('Cornerstone3DTools@^0.1.0:Length', 'length'),
	('Cornerstone3DTools@^0.1.0:Angle', 'angle'),
	('Cornerstone3DTools@^0.1.0:CobbAngle', 'cobb-angle'),
	('Cornerstone3DTools@^0.1.0:CircleROI', 'circle'),
	('Cornerstone3DTools@^0.1.0:Bidirectional', 'bidirectional'),
	('Cornerstone3DTools@^0.1.0:ArrowAnnotate', 'arrow'),
))
BUILTIN_FINDING_TYPES = ('series-tag',)
BUILTIN_QUANTITATIVE_TYPES = ('length', 'angle', 'cobb-angle', 'circle', 'bidirectional')
BUILTIN_OTHER_TYPES = ('arrow', 'landmark-set')

PROBE_TYPE = 'application-probe'
PROBE_ID = 'cornerstoneTools@^4.0.0:ApplicationProbe'
PROBE_ID_3D = 'Cornerstone3DTools@^0.1.0:ApplicationProbe'
PROBE_UID = '2.25.47001'

SYNTHETIC = {
	'PatientName': 'Anonymous', 'PatientID': 'ANONYMOUS', 'StudyID': '1', 'StudyInstanceUID': '2.25.1001',
	'SeriesInstanceUID': '2.25.1002', 'SOPInstanceUID': '2.25.1003', 'SOPClassUID': '1.2.840.10008.5.1.4.1.1.4',
}
PROBE_VALUE = CodedConcept('probe.seen', 'Application-Test', 'Probe Seen', scheme_version='0.2')
PROBE_REPLACED = CodedConcept('probe.written', 'Application-Test', 'Probe Written', scheme_version='0.2')


def evidence_dataset():
	ds = Dataset()
	for name in ('PatientBirthDate', 'PatientSex', 'AccessionNumber', 'StudyDate', 'StudyTime'):
		setattr(ds, name, '')
	for name, value in SYNTHETIC.items():
		setattr(ds, name, value)
	return ds


def probe_finding(**kwargs):
	'''	A finding carrying the probe tracking identifier, on the image of the synthetic study.
	'''
	reference = ImageReference(SYNTHETIC['SOPClassUID'], SYNTHETIC['SOPInstanceUID'], None, SYNTHETIC['SeriesInstanceUID'])
	return Finding(DCMSR_FINDING, PROBE_VALUE, tracking_id=PROBE_ID, tracking_uid=PROBE_UID, reference=reference, **kwargs)


def probe_document():
	'''	A document of the synthetic study holding one group with the probe tracking identifier, as read from disk.
	'''
	report = SonadorImagingMeasurementReport(report_procedure=codes.LN.CTUnspecifiedBodyRegion, dcm_evidence=[evidence_dataset()],
		person_observer='Observer^Test',
		groups=[ReportGroup(findings=FindingCollection([probe_finding()]), tracking_id=PROBE_ID, tracking_uid=PROBE_UID)])
	buf = io.BytesIO()
	report.create_sr().save_as(buf)
	buf.seek(0)
	return pydicom.dcmread(buf)


def group_state(report):
	'''	What a parse made of the groups of a document: per group its class, identity, routed type, findings and
		the number of measurements and preserved items; then the diagnostics.
	'''
	groups = [(type(g).__name__, g.tracking_id, g.tracking_uid, g.measurement_type,
		[(type(f).__name__, f.type, f.tracking_id, f.tracking_uid, dcm_code_value(f.finding)) for f in (g.findings or [])],
		len(g.measurements or []), len(g.extra_items)) for g in report.groups]
	return groups, [tuple(d) for d in report.diagnostics]


class _RegistryMixin:
	def register(self, **kwargs):
		'''	Register the probe tool for one test.
		'''
		kwargs.setdefault('kind', MEASUREMENT_KIND_OTHER)
		tool = MeasurementTool(PROBE_TYPE, kwargs.pop('tracking_ids', (PROBE_ID,)), **kwargs)
		self.addCleanup(unregister_measurement_tool, PROBE_TYPE)
		return register_measurement_tool(tool)


class ToolsBuiltinTablesTestCase(unittest.TestCase):
	def test_tracking_identifier_table(self):
		self.assertIsInstance(SONADOR_MEASUREMENT_TYPES, OrderedDict)
		self.assertEqual(list(SONADOR_MEASUREMENT_TYPES.items()), list(BUILTIN_MEASUREMENT_TYPES.items()))
		self.assertIs(tracking.SONADOR_MEASUREMENT_TYPES, SONADOR_MEASUREMENT_TYPES)
		self.assertIs(seriestag.SONADOR_MEASUREMENT_TYPES, SONADOR_MEASUREMENT_TYPES)

	def test_type_tables(self):
		self.assertEqual(SONADOR_FINDING_TYPES, BUILTIN_FINDING_TYPES)
		self.assertEqual(SONADOR_QUANTITATIVE_TYPES, BUILTIN_QUANTITATIVE_TYPES)
		self.assertIsInstance(SONADOR_FINDING_TYPES, tuple)
		self.assertIsInstance(SONADOR_QUANTITATIVE_TYPES, tuple)
		self.assertEqual(MEASUREMENT_KINDS, ('finding', 'quantitative', 'other'))
		self.assertEqual(measurement_types_of_kind(MEASUREMENT_KIND_FINDING), BUILTIN_FINDING_TYPES)
		self.assertEqual(measurement_types_of_kind(MEASUREMENT_KIND_QUANTITATIVE), BUILTIN_QUANTITATIVE_TYPES)
		self.assertEqual(measurement_types_of_kind(MEASUREMENT_KIND_OTHER), BUILTIN_OTHER_TYPES)

	def test_builtin_tools(self):
		for measurement_type in BUILTIN_FINDING_TYPES + BUILTIN_QUANTITATIVE_TYPES + BUILTIN_OTHER_TYPES:
			tool = measurement_tool_for_type(measurement_type)
			identifiers = tuple(i for i, t in BUILTIN_MEASUREMENT_TYPES.items() if t == measurement_type)
			self.assertEqual((tool.measurement_type, tool.tracking_ids, tool.parse_group, tool.encode), (measurement_type, identifiers, None, None))
			self.assertEqual(tracking_id_for_measurement_type(measurement_type), tool.tracking_ids[0])
			for identifier in identifiers:
				self.assertIs(measurement_tool_for_tracking_id(identifier), tool)
		self.assertEqual(measurement_tool_for_type('length').kind, 'quantitative')
		self.assertEqual(measurement_tool_for_type('series-tag').kind, 'finding')
		self.assertEqual(measurement_tool_for_type('arrow').kind, 'other')

	def test_builtin_tool_stays_registered(self):
		with self.assertRaises(ValueError):
			unregister_measurement_tool('length')
		with self.assertRaises(ValueError):
			register_measurement_tool(MeasurementTool('length', ('cornerstoneTools@^4.0.0:Length',), MEASUREMENT_KIND_QUANTITATIVE, encode=lambda obj, **kwargs: None))
		self.assertIs(register_measurement_tool(measurement_tool_for_type('length')), measurement_tool_for_type('length'))
		self.assertEqual(list(SONADOR_MEASUREMENT_TYPES.items()), list(BUILTIN_MEASUREMENT_TYPES.items()))


class ToolsRegistrationTestCase(_RegistryMixin, unittest.TestCase):
	def test_descriptor(self):
		tool = MeasurementTool(PROBE_TYPE, PROBE_ID)
		self.assertEqual(tool, (PROBE_TYPE, (PROBE_ID,), 'other', None, None))
		self.assertEqual(MeasurementTool(PROBE_TYPE, [PROBE_ID, PROBE_ID_3D], kind='finding').tracking_ids, (PROBE_ID, PROBE_ID_3D))

	def test_register_and_unregister(self):
		self.assertIsNone(measurement_tool_for_type(PROBE_TYPE))
		self.assertIsNone(measurement_tool_for_tracking_id(PROBE_ID))
		tool = self.register(tracking_ids=(PROBE_ID, PROBE_ID_3D))
		self.assertIs(measurement_tool_for_type(PROBE_TYPE), tool)
		self.assertIs(measurement_tool_for_tracking_id(PROBE_ID), tool)
		self.assertIs(measurement_tool_for_tracking_id(PROBE_ID_3D), tool)
		self.assertEqual(measurement_type_for_tracking_id(PROBE_ID_3D), PROBE_TYPE)
		self.assertEqual(tracking_id_for_measurement_type(PROBE_TYPE), PROBE_ID)
		self.assertEqual(list(SONADOR_MEASUREMENT_TYPES.items()),
			list(BUILTIN_MEASUREMENT_TYPES.items()) + [(PROBE_ID, PROBE_TYPE), (PROBE_ID_3D, PROBE_TYPE)])
		self.assertEqual(measurement_types_of_kind(MEASUREMENT_KIND_OTHER), BUILTIN_OTHER_TYPES + (PROBE_TYPE,))
		self.assertEqual((SONADOR_FINDING_TYPES, SONADOR_QUANTITATIVE_TYPES), (BUILTIN_FINDING_TYPES, BUILTIN_QUANTITATIVE_TYPES))

		self.assertIs(unregister_measurement_tool(PROBE_TYPE), tool)
		self.assertIsNone(unregister_measurement_tool(PROBE_TYPE))
		self.assertIsNone(measurement_tool_for_type(PROBE_TYPE))
		self.assertIsNone(measurement_type_for_tracking_id(PROBE_ID))
		self.assertEqual(list(SONADOR_MEASUREMENT_TYPES.items()), list(BUILTIN_MEASUREMENT_TYPES.items()))
		self.assertEqual(measurement_types_of_kind(MEASUREMENT_KIND_OTHER), BUILTIN_OTHER_TYPES)

	def test_kinds(self):
		self.register(kind=MEASUREMENT_KIND_QUANTITATIVE)
		self.assertEqual(measurement_types_of_kind(MEASUREMENT_KIND_QUANTITATIVE), BUILTIN_QUANTITATIVE_TYPES + (PROBE_TYPE,))
		self.assertEqual(measurement_types_of_kind(MEASUREMENT_KIND_FINDING), BUILTIN_FINDING_TYPES)
		unregister_measurement_tool(PROBE_TYPE)
		self.register(kind=MEASUREMENT_KIND_FINDING)
		self.assertEqual(measurement_types_of_kind(MEASUREMENT_KIND_FINDING), BUILTIN_FINDING_TYPES + (PROBE_TYPE,))
		self.assertEqual(measurement_types_of_kind(MEASUREMENT_KIND_QUANTITATIVE), BUILTIN_QUANTITATIVE_TYPES)

	def test_register_again(self):
		tool = self.register()
		self.assertIs(register_measurement_tool(MeasurementTool(PROBE_TYPE, (PROBE_ID,))), tool)
		with self.assertRaises(ValueError):
			register_measurement_tool(MeasurementTool(PROBE_TYPE, (PROBE_ID,), kind=MEASUREMENT_KIND_FINDING))
		with self.assertRaises(ValueError):
			register_measurement_tool(MeasurementTool(PROBE_TYPE, (PROBE_ID, PROBE_ID_3D)))
		self.assertIs(measurement_tool_for_type(PROBE_TYPE), tool)
		self.assertEqual(list(SONADOR_MEASUREMENT_TYPES.items()), list(BUILTIN_MEASUREMENT_TYPES.items()) + [(PROBE_ID, PROBE_TYPE)])

	def test_invalid_refused(self):
		for tool in (
				MeasurementTool(PROBE_TYPE, ('cornerstoneTools@^4.0.0:Length',)),
				MeasurementTool(PROBE_TYPE, (PROBE_ID, 'Cornerstone3DTools@^0.1.0:ArrowAnnotate')),
				MeasurementTool(PROBE_TYPE, ()),
				MeasurementTool(PROBE_TYPE, (PROBE_ID, PROBE_ID)),
				MeasurementTool(PROBE_TYPE, (PROBE_ID, '')),
				MeasurementTool(PROBE_TYPE, (PROBE_ID,), kind='annotation'),
				MeasurementTool(PROBE_TYPE, (PROBE_ID,), parse_group='reader'),
				MeasurementTool(PROBE_TYPE, (PROBE_ID,), encode='writer'),
				MeasurementTool('', (PROBE_ID,)),
				MeasurementTool(None, (PROBE_ID,)),
				(PROBE_TYPE, (PROBE_ID,), 'other', None, None)):
			with self.assertRaises(ValueError, msg=tool):
				register_measurement_tool(tool)
		self.assertIsNone(measurement_tool_for_type(PROBE_TYPE))
		self.assertEqual(list(SONADOR_MEASUREMENT_TYPES.items()), list(BUILTIN_MEASUREMENT_TYPES.items()))

	def test_lookups_of_unknown_values(self):
		for value in (None, '', 'unknown', 'cornerstoneTools@^4.0.0:Unknown'):
			self.assertIsNone(measurement_tool_for_type(value))
			self.assertIsNone(measurement_tool_for_tracking_id(value))
		self.assertIsNone(measurement_tool_for_type(DCMSR_FINDING))
		self.assertEqual(measurement_types_of_kind('annotation'), ())


class ProbeGroup(ReportGroup):
	'''	Report group the probe reader returns.
	'''


class ToolsParseHookTestCase(_RegistryMixin, unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		cls.doc = probe_document()

	def parse(self, **kwargs):
		return SonadorImagingMeasurementReport.from_sr(self.doc, **kwargs)

	def test_unknown_identifier_without_a_tool(self):
		groups, diagnostics = group_state(self.parse())
		self.assertEqual(groups, [('ReportGroup', PROBE_ID, PROBE_UID, None, [('Finding', None, PROBE_ID, PROBE_UID, 'probe.seen')], 0, 0)])
		self.assertEqual([(d[0], d[1], d[3]) for d in diagnostics if d[1] == SR_CONDITION_UNKNOWN_TRACKING_ID], [('info', SR_CONDITION_UNKNOWN_TRACKING_ID, PROBE_ID)])

	def test_group_read_by_the_hook(self):
		calls = []

		def parse_group(group, tracking_id, tracking_uid, strict=False, diagnostics=None, calibrations=None, **kwargs):
			calls.append((group, tracking_id, tracking_uid, strict, diagnostics, sorted(kwargs)))
			return ProbeGroup(tracking_id=tracking_id, tracking_uid=tracking_uid, extra_items=srdoc_children(group))

		self.register(parse_group=parse_group)
		report = self.parse()
		self.assertEqual(len(calls), 1)
		group, tracking_id, tracking_uid, strict, diagnostics, options = calls[0]
		self.assertIs(group, srdoc_measurement_groups(self.doc)[0])
		self.assertEqual((tracking_id, tracking_uid, strict), (PROBE_ID, PROBE_UID, False))
		self.assertIsInstance(diagnostics, list)
		for option in ('group_class', 'finding_class', 'collection_class', 'repaired'):
			self.assertIn(option, options)
		self.assertEqual([type(g) for g in report.groups], [ProbeGroup])
		self.assertEqual(report.groups[0].measurement_type, PROBE_TYPE)
		self.assertEqual(sr_diagnostics_with(report.diagnostics, condition=SR_CONDITION_UNKNOWN_TRACKING_ID), [])
		self.assertIs(type(ReportGroup.from_sr(srdoc_measurement_groups(self.doc)[0])), ProbeGroup)

	def test_hook_returning_none_leaves_the_group_to_the_reader(self):
		calls = []
		self.register(parse_group=lambda group, tracking_id, tracking_uid, **kwargs: calls.append(tracking_id))
		groups, diagnostics = group_state(self.parse())
		self.assertEqual(calls, [PROBE_ID])
		self.assertEqual(groups, [('ReportGroup', PROBE_ID, PROBE_UID, PROBE_TYPE, [('Finding', PROBE_TYPE, PROBE_ID, PROBE_UID, 'probe.seen')], 0, 0)])
		self.assertEqual([d for d in diagnostics if d[1] == SR_CONDITION_UNKNOWN_TRACKING_ID], [])

	def test_tool_without_a_hook(self):
		self.register()
		groups, diagnostics = group_state(self.parse())
		self.assertEqual(groups, [('ReportGroup', PROBE_ID, PROBE_UID, PROBE_TYPE, [('Finding', PROBE_TYPE, PROBE_ID, PROBE_UID, 'probe.seen')], 0, 0)])
		self.assertEqual([d for d in diagnostics if d[1] == SR_CONDITION_UNKNOWN_TRACKING_ID], [])

	def test_unregistered_tool_reads_as_an_unknown_identifier(self):
		before = group_state(self.parse())
		self.register(parse_group=lambda group, tracking_id, tracking_uid, **kwargs: ProbeGroup(tracking_id=tracking_id, tracking_uid=tracking_uid))
		self.assertEqual([type(g) for g in self.parse().groups], [ProbeGroup])
		unregister_measurement_tool(PROBE_TYPE)
		report = self.parse()
		self.assertEqual(group_state(report), before)
		self.assertEqual([type(g) for g in report.groups], [ReportGroup])
		self.assertEqual(len(sr_diagnostics_with(report.diagnostics, condition=SR_CONDITION_UNKNOWN_TRACKING_ID)), 1)


class ToolsEncodeHookTestCase(_RegistryMixin, unittest.TestCase):
	def test_finding_written_by_the_hook(self):
		calls = []

		def encode(obj, **kwargs):
			calls.append((obj, kwargs))
			return QualitativeEvaluation(obj.name, PROBE_REPLACED)

		self.register(encode=encode)
		finding = probe_finding()
		self.assertEqual(finding.type, PROBE_TYPE)
		encoded = finding.create_sr(layout=seriestag.DCMSR_LAYOUT_NESTED, strict=True)
		self.assertEqual(len(calls), 1)
		self.assertIs(calls[0][0], finding)
		self.assertEqual((calls[0][1]['layout'], calls[0][1]['strict']), (seriestag.DCMSR_LAYOUT_NESTED, True))
		self.assertIn('sr_template', calls[0][1])
		self.assertEqual(dcm_code_value(encoded[0].ConceptCodeSequence[0]), 'probe.written')

	def test_finding_written_by_the_hook_in_a_document(self):
		self.register(encode=lambda obj, **kwargs: QualitativeEvaluation(obj.name, PROBE_REPLACED))
		report = SonadorImagingMeasurementReport(report_procedure=codes.LN.CTUnspecifiedBodyRegion, dcm_evidence=[evidence_dataset()],
			person_observer='Observer^Test',
			groups=[ReportGroup(findings=FindingCollection([probe_finding()]), tracking_id=PROBE_ID, tracking_uid=PROBE_UID)])
		group = srdoc_measurement_groups(report.create_sr())[0]
		values = [dcm_code_value(c.ConceptCodeSequence[0]) for c in srdoc_children(group) if c.get('ValueType') == 'CODE']
		self.assertEqual(values, ['probe.written'])

	def test_measurement_written_by_the_hook(self):
		calls = []
		marker = object()

		def encode(obj, **kwargs):
			calls.append((obj, kwargs))
			return marker

		self.register(kind=MEASUREMENT_KIND_QUANTITATIVE, encode=encode)
		measurement = Measurement(12.5, unit=DCMSR_UNITS_MM, name=codes.SCT.Length, tracking_id=PROBE_ID, tracking_uid=PROBE_UID)
		self.assertEqual(measurement.type, PROBE_TYPE)
		self.assertIs(measurement.create_sr(strict=True), marker)
		self.assertIs(MeasurementCollection([measurement]).create_sr()[0], marker)
		self.assertEqual(len(calls), 2)
		self.assertIs(calls[0][0], measurement)
		self.assertTrue(calls[0][1]['strict'])
		for option in ('sr_template', 'layout', 'diagnostics', 'strict'):
			self.assertIn(option, calls[0][1])

	def test_object_without_a_hook_is_written_as_before(self):
		finding = probe_finding()
		before = finding.create_sr()[0].to_json()
		self.register()
		self.assertEqual(probe_finding().create_sr()[0].to_json(), before)
		unregister_measurement_tool(PROBE_TYPE)
		self.register(encode=lambda obj, **kwargs: QualitativeEvaluation(obj.name, PROBE_REPLACED))
		unregister_measurement_tool(PROBE_TYPE)
		self.assertEqual(probe_finding().create_sr()[0].to_json(), before)
