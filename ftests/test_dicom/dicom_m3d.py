'''	Offline tests of the coordinate system and units of M3D models: the frame helpers, the
	M3D instance model (fallback to the referenced series), and the STL encoder.

	Run from the directory containing the `sonador` package:
		python -m unittest sonador.ftests.test_dicom.dicom_m3d
'''
import unittest
from io import BytesIO
from types import SimpleNamespace
from unittest import mock

from pydicom import dcmread
from pydicom.dataset import Dataset
from pydicom.sequence import Sequence

from ...apisettings import DCMHEADER_FRAME_OF_REFERENCE_UID, DCMHEADER_MEASUREMENT_UNITS_CODE_SEQUENCE, \
	DCMHEADER_POSITION_REFERENCE_INDICATOR, DCMHEADER_PATIENT_POSITION, DCMHEADER_SR_REF_SERIES_SEQ, \
	DCMHEADER_SERIES_INSTANCE_UID, DCMHEADER_CODE_VALUE, DCMHEADER_CODING_SCHEME_DESIGNATOR, DCMHEADER_CODE_MEANING, \
	DCMHEADER_ENCAPSULATED_DOCUMENT, DCMHEADER_ENCAPSULATED_DOCUMENT_MIMETYPE, DCMHEADER_MODALITY, DCMHEADER_SOP_CLASS_UID, \
	DCMHEADER_CODING_SCHEME_VERSION
from ...apisettings.media import DCMEDIA_ENCAPSULATED_STL_SOP_CLASS, DCMEDIA_STL_MIMETPYE
from ...apisettings.m3d import M3D_UNIT_MM, M3D_UNIT_CM, M3D_UNIT_M, M3D_UNIT_UM, M3D_UNIT_SCALES, M3D_UNIT_CODING_SCHEME, \
	M3D_COORDINATE_SYSTEM_LPS, M3D_COORDINATE_SYSTEM_RAS, \
	M3D_FRAME_SOURCE_INSTANCE, M3D_FRAME_SOURCE_REFERENCE, M3D_FRAME_SOURCE_DEFAULT, M3D_DCM_SERIES_TAGS
from ...apisettings.sr import srcode2dataset, DcmCode
from ...imaging.helpers import headers as headers_module
from ...imaging.helpers.m3d import M3DFrame, dcm_header_value, dcm_header_uid, dcm_referenced_series_uids, \
	dcm_m3d_units, dcm_encode_m3d_units, dcm_m3d_frame_from_headers, dcm_m3d_frame
from ...imaging.orthanc.media import DcmEncapsulatedDocumentInstance
from ...imaging.orthanc.seg import DcmSegmentationInstance
from ...imaging.orthanc.base import DcmInstance
from ...imaging.orthanc.m3d import DcmM3DInstance
from ...tasks.media import dcm_encode_stl
from ...tasks.m3d import dcm_encode_m3d_models
from ...apisettings import DCMHEADER_SOURCE_INSTANCE_SEQUENCE, DCM_SOURCE_FORM_SERIES, DCM_SOURCE_FORM_INSTANCE, \
	DCMHEADER_OTHER_STUDIES_REF_SEQ, DCMHEADER_SR_REF_SERIES_SEQ
from ...imaging.helpers.headers import dcm_source_references


FOR_MODEL, FOR_CT, SX_CT, SX_SEG = '1.2.826.0.1.3680043.8.498.1', '1.2.826.0.1.3680043.8.498.2', '1.2.3.ct', '1.2.3.seg'


def units_item(code, scheme=M3D_UNIT_CODING_SCHEME):
	'''	Item of the Measurement Units Code Sequence as a dictionary of simplified tags
	'''
	return {DCMHEADER_CODE_VALUE: code, DCMHEADER_CODING_SCHEME_DESIGNATOR: scheme, DCMHEADER_CODE_MEANING: code}


def dataset_from_tags(tags):
	'''	pydicom dataset equivalent of a dictionary of simplified tags (sequences as lists of dicts)
	'''
	ds = Dataset()
	for key, value in tags.items():
		setattr(ds, key, Sequence([dataset_from_tags(item) for item in value]) if isinstance(value, list) else value)
	return ds


def model_tags(frame_uid=None, units=None, references=(SX_SEG, SX_CT), **extra):
	tags = {DCMHEADER_SR_REF_SERIES_SEQ: [{DCMHEADER_SERIES_INSTANCE_UID: uid} for uid in references]}
	if frame_uid:
		tags[DCMHEADER_FRAME_OF_REFERENCE_UID] = frame_uid
	if units:
		tags[DCMHEADER_MEASUREMENT_UNITS_CODE_SEQUENCE] = [units_item(units)]
	tags.update(extra)
	return tags


class HeaderAccessTest(unittest.TestCase):
	'''	Headers are read alike from tag dictionaries and pydicom datasets
	'''
	def test_header_value(self):
		for headers in (model_tags(FOR_MODEL, M3D_UNIT_CM), dataset_from_tags(model_tags(FOR_MODEL, M3D_UNIT_CM))):
			self.assertEqual(dcm_header_uid(headers, DCMHEADER_FRAME_OF_REFERENCE_UID), FOR_MODEL)
			self.assertIsNone(dcm_header_value(headers, DCMHEADER_PATIENT_POSITION))
			self.assertEqual(dcm_header_value(headers, DCMHEADER_PATIENT_POSITION, 'HFS'), 'HFS')
			self.assertEqual(dcm_referenced_series_uids(headers), [SX_SEG, SX_CT])
			self.assertEqual(dcm_m3d_units(headers), M3D_UNIT_CM)

		# Empty values count as absent
		self.assertIsNone(dcm_header_uid({DCMHEADER_FRAME_OF_REFERENCE_UID: ' '}, DCMHEADER_FRAME_OF_REFERENCE_UID))
		self.assertIsNone(dcm_header_value(None, DCMHEADER_FRAME_OF_REFERENCE_UID))
		self.assertEqual(dcm_referenced_series_uids({}), [])

	def test_header_value_keeps_valid_falsey_values(self):
		'''	Only absent headers, None and blank strings fall back to the default
		'''
		for value in (0, False, [], 0.0):
			self.assertEqual(dcm_header_value({'InstanceNumber': value}, 'InstanceNumber', 'dflt'), value)
		for value in (None, '', '   ', '\t'):
			self.assertEqual(dcm_header_value({'InstanceNumber': value}, 'InstanceNumber', 'dflt'), 'dflt')
		ds = Dataset(); ds.InstanceNumber = 0
		self.assertEqual(dcm_header_value(ds, 'InstanceNumber', 'dflt'), 0)
		self.assertEqual(dcm_header_value(ds, 'SeriesNumber', 'dflt'), 'dflt')

		# Objects without `get` are read by attribute; UIDs are normalized, not validated
		self.assertEqual(dcm_header_value(SimpleNamespace(Modality='CT'), DCMHEADER_MODALITY), 'CT')
		self.assertEqual(dcm_header_uid({DCMHEADER_FRAME_OF_REFERENCE_UID: ' not-a-uid '}, DCMHEADER_FRAME_OF_REFERENCE_UID), 'not-a-uid')
		self.assertEqual(dcm_header_uid({DCMHEADER_FRAME_OF_REFERENCE_UID: 12}, DCMHEADER_FRAME_OF_REFERENCE_UID), '12')

	def test_referenced_series_uids(self):
		'''	The shared reader (imaging.helpers.headers) lists the Referenced Series Sequence in order,
			without repeats, skipping items without a UID and normalizing whitespace; the model
			properties keep their set-valued API on top of it
		'''
		self.assertIs(dcm_referenced_series_uids, headers_module.dcm_referenced_series_uids)
		tags = {DCMHEADER_SR_REF_SERIES_SEQ: [
			{DCMHEADER_SERIES_INSTANCE_UID: SX_SEG}, {}, {DCMHEADER_SERIES_INSTANCE_UID: ' %s ' % SX_CT},
			{DCMHEADER_SERIES_INSTANCE_UID: None}, {DCMHEADER_SERIES_INSTANCE_UID: '   '},
			{DCMHEADER_SERIES_INSTANCE_UID: SX_SEG}, {DCMHEADER_SERIES_INSTANCE_UID: '1.2.3.mr'}]}
		ds = Dataset()
		ds.ReferencedSeriesSequence = Sequence([dataset_from_tags(dict((k, v) for k, v in item.items() if v is not None))
			for item in tags[DCMHEADER_SR_REF_SERIES_SEQ]])
		for headers in (tags, ds):
			self.assertEqual(dcm_referenced_series_uids(headers), [SX_SEG, SX_CT, '1.2.3.mr'])

		# Absent, None and empty sequences
		for headers in ({}, {DCMHEADER_SR_REF_SERIES_SEQ: None}, {DCMHEADER_SR_REF_SERIES_SEQ: []}, Dataset(), None):
			self.assertEqual(dcm_referenced_series_uids(headers), [])

		# Model properties: same traversal, set-valued
		for model_class in (DcmEncapsulatedDocumentInstance, DcmSegmentationInstance):
			dcm = model_class(None, {'ID': 'doc-i1', 'MainDicomTags': {}}, series=SimpleNamespace(parent=None))
			dcm._tags = tags
			self.assertEqual(dcm.series_reference_uids, {SX_SEG, SX_CT, '1.2.3.mr'})
			dcm = model_class(None, {'ID': 'doc-i2', 'MainDicomTags': {}}, series=SimpleNamespace(parent=None))
			dcm._tags = {}
			self.assertEqual(dcm.series_reference_uids, set())

	def test_units(self):
		self.assertIsNone(dcm_m3d_units({}))
		self.assertEqual(dcm_m3d_units({}, default=M3D_UNIT_MM), M3D_UNIT_MM)
		self.assertIsNone(dcm_m3d_units({DCMHEADER_MEASUREMENT_UNITS_CODE_SEQUENCE: []}))
		for code in M3D_UNIT_SCALES:
			self.assertEqual(dcm_m3d_units({DCMHEADER_MEASUREMENT_UNITS_CODE_SEQUENCE: [units_item(code)]}), code)

		# Units outside CID 7063, or of another coding scheme, are rejected rather than guessed
		with self.assertRaises(ValueError):
			dcm_m3d_units({DCMHEADER_MEASUREMENT_UNITS_CODE_SEQUENCE: [units_item('in')]})
		with self.assertRaises(ValueError):
			dcm_m3d_units({DCMHEADER_MEASUREMENT_UNITS_CODE_SEQUENCE: [units_item(M3D_UNIT_MM, scheme='SCT')]})

	def test_encode_units(self):
		for units in (M3D_UNIT_M, M3D_UNIT_CM, M3D_UNIT_MM, M3D_UNIT_UM):
			seq = dcm_encode_m3d_units(units)
			self.assertEqual(len(seq), 1)
			self.assertEqual((seq[0].CodeValue, seq[0].CodingSchemeDesignator, seq[0].CodeMeaning), (units, 'UCUM', units))
			self.assertNotIn(DCMHEADER_CODING_SCHEME_VERSION, seq[0])
			self.assertEqual(dcm_m3d_units({DCMHEADER_MEASUREMENT_UNITS_CODE_SEQUENCE: seq}), units)
		with self.assertRaises(ValueError):
			dcm_encode_m3d_units('inch')

	def test_coded_concept_serialization(self):
		'''	The units are serialized by the shared converter. The Coding Scheme Version is omitted when
			the code has none (Type 1C, never written empty), with or without `omit_empty`
		'''
		item = srcode2dataset(DcmCode('mm', 'UCUM', 'mm'))
		self.assertNotIn(DCMHEADER_CODING_SCHEME_VERSION, item)
		item = srcode2dataset(DcmCode('mm', 'UCUM', 'mm'), omit_empty=True)
		self.assertNotIn(DCMHEADER_CODING_SCHEME_VERSION, item)
		self.assertEqual((item.CodeValue, item.CodingSchemeDesignator, item.CodeMeaning), ('mm', 'UCUM', 'mm'))
		item = srcode2dataset(DcmCode('mm', 'UCUM', 'mm', scheme_version='2.1'), omit_empty=True)
		self.assertEqual(item.CodingSchemeVersion, '2.1')


class FrameResolutionTest(unittest.TestCase):
	'''	Frame of reference and units: model headers first, then the referenced series, then defaults
	'''
	def test_declared_by_model(self):
		frame = dcm_m3d_frame_from_headers(model_tags(FOR_MODEL, M3D_UNIT_CM, PositionReferenceIndicator='STERNUM'),
			references=[(SX_CT, {DCMHEADER_FRAME_OF_REFERENCE_UID: FOR_CT})])
		self.assertEqual(frame.frame_of_reference_uid, FOR_MODEL)
		self.assertEqual((frame.units, frame.scale), (M3D_UNIT_CM, 0.01))
		self.assertEqual((frame.frame_source, frame.units_source), (M3D_FRAME_SOURCE_INSTANCE, M3D_FRAME_SOURCE_INSTANCE))
		self.assertEqual(frame.position_reference_indicator, 'STERNUM')
		self.assertIsNone(frame.source_series_uid)
		self.assertEqual(frame.coordinate_system, M3D_COORDINATE_SYSTEM_LPS)
		self.assertFalse(frame.is_default)
		self.assertEqual(frame.describe(), 'cm, LPS, frame of reference %s (declared by the model)' % FOR_MODEL)

		# A model that declares a frame of reference but no units lies in the patient coordinate system
		frame = dcm_m3d_frame_from_headers(dataset_from_tags(model_tags(FOR_MODEL)))
		self.assertEqual((frame.units, frame.units_source), (M3D_UNIT_MM, M3D_FRAME_SOURCE_DEFAULT))
		self.assertEqual(frame.frame_source, M3D_FRAME_SOURCE_INSTANCE)

	def test_inherited_from_reference(self):
		'''	No frame of reference on the model: the first referenced series that declares one
			provides it, and the units are the millimetres of the patient coordinate system
		'''
		consulted = []
		def references():
			for uid, headers in ((SX_SEG, {}), (SX_CT, {DCMHEADER_FRAME_OF_REFERENCE_UID: FOR_CT, DCMHEADER_PATIENT_POSITION: 'HFS'}),
					('1.2.3.other', {DCMHEADER_FRAME_OF_REFERENCE_UID: '9.9'})):
				consulted.append(uid)
				yield uid, headers

		frame = dcm_m3d_frame_from_headers(model_tags(), references=references())
		self.assertEqual(frame.frame_of_reference_uid, FOR_CT)
		self.assertEqual((frame.frame_source, frame.source_series_uid), (M3D_FRAME_SOURCE_REFERENCE, SX_CT))
		self.assertEqual((frame.units, frame.units_source, frame.scale), (M3D_UNIT_MM, M3D_FRAME_SOURCE_REFERENCE, 0.001))
		self.assertEqual(frame.patient_position, 'HFS')
		self.assertFalse(frame.is_default)
		# Lazy: series after the first match are not consulted
		self.assertEqual(consulted, [SX_SEG, SX_CT])
		self.assertEqual(frame.describe(),
			'mm (patient coordinate system), LPS, frame of reference %s (from referenced series %s)' % (FOR_CT, SX_CT))

		# Units declared by the model are kept when the frame is inherited
		frame = dcm_m3d_frame_from_headers(model_tags(units=M3D_UNIT_M),
			references=[(SX_CT, dataset_from_tags({DCMHEADER_FRAME_OF_REFERENCE_UID: FOR_CT}))])
		self.assertEqual((frame.units, frame.units_source), (M3D_UNIT_M, M3D_FRAME_SOURCE_INSTANCE))
		self.assertEqual(frame.frame_source, M3D_FRAME_SOURCE_REFERENCE)

	def test_default(self):
		frame = dcm_m3d_frame_from_headers(model_tags(), references=[(SX_CT, {}), (SX_SEG, {})])
		self.assertIsNone(frame.frame_of_reference_uid)
		self.assertEqual((frame.units, frame.scale), (M3D_UNIT_MM, 0.001))
		self.assertEqual((frame.frame_source, frame.units_source), (M3D_FRAME_SOURCE_DEFAULT, M3D_FRAME_SOURCE_DEFAULT))
		self.assertTrue(frame.is_default)
		self.assertEqual(frame.describe(), 'mm (assumed), LPS (assumed), no frame of reference')

		frame = dcm_m3d_frame_from_headers({}, default_units=M3D_UNIT_M)
		self.assertEqual((frame.units, frame.scale), (M3D_UNIT_M, 1.0))
		with self.assertRaises(ValueError):
			dcm_m3d_frame_from_headers({}, default_units='ft')

	def test_conversions(self):
		frame = dcm_m3d_frame_from_headers(model_tags(FOR_MODEL, M3D_UNIT_CM))
		self.assertAlmostEqual(frame.scale_to(M3D_UNIT_M), 0.01)
		self.assertAlmostEqual(frame.scale_to(M3D_UNIT_MM), 10.0)
		self.assertAlmostEqual(frame.scale_to(M3D_UNIT_UM), 10000.0)
		self.assertEqual(frame.axis_signs(M3D_COORDINATE_SYSTEM_LPS), (1, 1, 1))
		self.assertEqual(frame.axis_signs(M3D_COORDINATE_SYSTEM_RAS), (-1, -1, 1))
		with self.assertRaises(ValueError):
			frame.scale_to('ft')
		with self.assertRaises(ValueError):
			frame.axis_signs('LAS')


def series_stub(uid, modality, dicomdata=None, instance_tags=None):
	'''	Stand-in for an ImagingSeries of the parent study: main DICOM tags, and the tags of the first
		instance (retrieved on demand, counted in `tag_requests`)
	'''
	sx = SimpleNamespace(series_uid=uid, modality=modality, dicomdata=dict(dicomdata or {}), tag_requests=0)
	sx.dicomdata.setdefault(DCMHEADER_SERIES_INSTANCE_UID, uid)
	sx.dicomdata.setdefault(DCMHEADER_MODALITY, modality)

	class Dcm0:
		@property
		def tags(self):
			sx.tag_requests += 1
			return dict(instance_tags or {})

	sx.instances_collection = [Dcm0()] if instance_tags is not None else []
	sx.dcm0 = sx.instances_collection[0] if sx.instances_collection else None
	return sx


class M3DInstanceFrameTest(unittest.TestCase):
	'''	DcmM3DInstance: referenced series of the parent study, and the frame fallback
	'''
	def make_instance(self, tags, study_series, model_class=DcmM3DInstance):
		'''	Model instance of a series of a study with the provided series; the instance tags are
			pre-loaded (no server requests)
		'''
		study = SimpleNamespace(series_collection=study_series)
		dcm = model_class(None, {'ID': 'm3d-i1', 'MainDicomTags': {}}, series=SimpleNamespace(parent=study))
		dcm._tags = tags
		return dcm

	def test_referenced_series_prefers_images(self):
		seg = series_stub(SX_SEG, 'SEG', instance_tags={DCMHEADER_FRAME_OF_REFERENCE_UID: FOR_CT})
		ct = series_stub(SX_CT, 'CT', instance_tags={DCMHEADER_FRAME_OF_REFERENCE_UID: FOR_CT})
		other = series_stub('1.2.3.mr', 'MR', instance_tags={DCMHEADER_FRAME_OF_REFERENCE_UID: '9.9'})
		dcm = self.make_instance(model_tags(references=(SX_SEG, SX_CT)), [other, seg, ct])

		self.assertEqual([sx.series_uid for sx in dcm.source_series], [SX_CT, SX_SEG])
		self.assertIs(dcm.source_series, dcm.source_series)

		# References read from provided headers (e.g. a retrieved file) instead of the instance tags
		self.assertEqual([sx.series_uid for sx in dcm.referenced_series(dataset_from_tags(model_tags(references=(SX_SEG,))))],
			[SX_SEG])

	def test_referenced_series_keep_reference_order(self):
		'''	Two referenced image series in different frames of reference: the first reference of the
			model provides the frame whichever order the study enumerates its series in
		'''
		ct_a = series_stub('1.2.3.ct.a', 'CT', instance_tags={DCMHEADER_FRAME_OF_REFERENCE_UID: '1.2.3.for.a'})
		ct_b = series_stub('1.2.3.ct.b', 'CT', instance_tags={DCMHEADER_FRAME_OF_REFERENCE_UID: '1.2.3.for.b'})
		seg = series_stub(SX_SEG, 'SEG', instance_tags={DCMHEADER_FRAME_OF_REFERENCE_UID: '1.2.3.for.b'})
		tags = model_tags(references=(SX_SEG, ct_a.series_uid, ct_b.series_uid, ct_a.series_uid))

		for study_series in ([ct_a, ct_b, seg], [ct_b, ct_a, seg], [seg, ct_b, ct_a]):
			dcm = self.make_instance(tags, study_series)
			self.assertEqual([sx.series_uid for sx in dcm.source_series], [ct_a.series_uid, ct_b.series_uid, SX_SEG])
			frame = dcm.frame
			self.assertEqual((frame.frame_of_reference_uid, frame.source_series_uid), ('1.2.3.for.a', ct_a.series_uid))
			self.assertEqual((ct_a.tag_requests, ct_b.tag_requests, seg.tag_requests), (1, 0, 0))
			ct_a.tag_requests = 0

	def test_frame_from_source_series_instance_tags(self):
		'''	The series main tags carry no frame of reference (Orthanc's default main tags do not), so
			the tags of the first instance of the preferred series are retrieved; the other series is
			not consulted
		'''
		seg = series_stub(SX_SEG, 'SEG', instance_tags={DCMHEADER_FRAME_OF_REFERENCE_UID: FOR_CT})
		ct = series_stub(SX_CT, 'CT', instance_tags={DCMHEADER_FRAME_OF_REFERENCE_UID: FOR_CT, DCMHEADER_PATIENT_POSITION: 'HFS'})
		dcm = self.make_instance(model_tags(), [seg, ct])

		frame = dcm.frame
		self.assertEqual((frame.frame_of_reference_uid, frame.source_series_uid), (FOR_CT, SX_CT))
		self.assertEqual((frame.units, frame.frame_source, frame.patient_position), (M3D_UNIT_MM, M3D_FRAME_SOURCE_REFERENCE, 'HFS'))
		self.assertEqual((ct.tag_requests, seg.tag_requests), (1, 0))
		self.assertIs(dcm.frame, frame)

	def test_frame_from_source_series_main_tags(self):
		'''	Main tags that carry the frame of reference are used without retrieving instance tags
		'''
		ct = series_stub(SX_CT, 'CT', dicomdata={DCMHEADER_FRAME_OF_REFERENCE_UID: FOR_CT}, instance_tags={})
		dcm = self.make_instance(model_tags(references=(SX_CT,)), [ct])

		frame = dcm.resolve_frame()
		self.assertEqual((frame.frame_of_reference_uid, frame.frame_source), (FOR_CT, M3D_FRAME_SOURCE_REFERENCE))
		self.assertEqual(ct.tag_requests, 0)

	def test_frame_from_model_or_default(self):
		ct = series_stub(SX_CT, 'CT', instance_tags={DCMHEADER_FRAME_OF_REFERENCE_UID: FOR_CT})
		dcm = self.make_instance(model_tags(FOR_MODEL, M3D_UNIT_CM), [ct])

		# Declared by the model: the referenced series are not consulted
		frame = dcm.frame
		self.assertEqual((frame.frame_of_reference_uid, frame.units, frame.frame_source), (FOR_MODEL, M3D_UNIT_CM, M3D_FRAME_SOURCE_INSTANCE))
		self.assertEqual(ct.tag_requests, 0)

		# Headers of a retrieved file take precedence over the instance tags; fallback can be disabled
		frame = dcm.resolve_frame(headers=dataset_from_tags(model_tags(references=(SX_CT,))), fallback=False)
		self.assertTrue(frame.is_default)
		self.assertEqual(ct.tag_requests, 0)
		frame = dcm.resolve_frame(headers=dataset_from_tags(model_tags(references=(SX_CT,))))
		self.assertEqual((frame.frame_of_reference_uid, frame.frame_source), (FOR_CT, M3D_FRAME_SOURCE_REFERENCE))

		# Referenced series that are not part of the study, or have no instances, yield no frame
		dcm = self.make_instance(model_tags(references=('1.2.3.gone',)), [series_stub(SX_CT, 'CT')])
		self.assertTrue(dcm.frame.is_default)

	def test_frame_of_generic_instance(self):
		'''	The series of a study are represented by ImagingSeries/DcmInstance whatever their modality
			(e.g. when browsing a study): the helper resolves the frame of a plain instance too
		'''
		ct = series_stub(SX_CT, 'CT', instance_tags={DCMHEADER_FRAME_OF_REFERENCE_UID: FOR_CT})
		dcm = self.make_instance(model_tags(), [ct], model_class=DcmInstance)
		self.assertFalse(hasattr(DcmInstance, 'resolve_frame'))

		frame = dcm_m3d_frame(dcm)
		self.assertEqual((frame.frame_of_reference_uid, frame.frame_source, frame.source_series_uid),
			(FOR_CT, M3D_FRAME_SOURCE_REFERENCE, SX_CT))
		frame = dcm_m3d_frame(dcm, headers=dataset_from_tags(model_tags(FOR_MODEL, M3D_UNIT_CM)))
		self.assertEqual((frame.frame_of_reference_uid, frame.units), (FOR_MODEL, M3D_UNIT_CM))
		self.assertTrue(dcm_m3d_frame(dcm, fallback=False).is_default)


class STLEncoderUnitsTest(unittest.TestCase):
	'''	Encapsulated STL instances declare the units of their coordinate system
	'''
	def encode(self, attrs, **kwargs):
		ds = dcm_encode_stl(dict(attrs), BytesIO(b'solid x\nendsolid x\n'), **kwargs)
		stream = BytesIO()
		ds.save_as(stream)
		stream.seek(0)
		return dcmread(stream)

	def test_default_units(self):
		ds = self.encode({DCMHEADER_FRAME_OF_REFERENCE_UID: FOR_CT})
		self.assertEqual(getattr(ds, DCMHEADER_SOP_CLASS_UID), DCMEDIA_ENCAPSULATED_STL_SOP_CLASS)
		self.assertEqual(getattr(ds, DCMHEADER_ENCAPSULATED_DOCUMENT_MIMETYPE), DCMEDIA_STL_MIMETPYE)
		self.assertEqual(dcm_m3d_units(ds), M3D_UNIT_MM)

		frame = dcm_m3d_frame_from_headers(ds)
		self.assertEqual((frame.frame_of_reference_uid, frame.units, frame.frame_source, frame.units_source),
			(FOR_CT, M3D_UNIT_MM, M3D_FRAME_SOURCE_INSTANCE, M3D_FRAME_SOURCE_INSTANCE))

	def test_explicit_units(self):
		self.assertEqual(dcm_m3d_units(self.encode({'PatientID': 'p1'}, stl_units=M3D_UNIT_CM)), M3D_UNIT_CM)
		# Attributes that provide the sequence are kept
		ds = self.encode({DCMHEADER_MEASUREMENT_UNITS_CODE_SEQUENCE: dcm_encode_m3d_units(M3D_UNIT_M)}, stl_units=M3D_UNIT_CM)
		self.assertEqual(dcm_m3d_units(ds), M3D_UNIT_M)
		with self.assertRaises(ValueError):
			self.encode({'PatientID': 'p1'}, stl_units='ft')

	def test_series_tags_whitelist(self):
		'''	The frame of reference headers are copied from the source series to the models
		'''
		self.assertIn(DCMHEADER_FRAME_OF_REFERENCE_UID, M3D_DCM_SERIES_TAGS)
		self.assertIn(DCMHEADER_POSITION_REFERENCE_INDICATOR, M3D_DCM_SERIES_TAGS)


class M3DEncoderSourcesTest(unittest.TestCase):
	'''	`dcm_encode_m3d_models`: the source series of a model (Referenced Series Sequence) and the
		evidence of its lineage (Source Instance Sequence)
	'''
	SOP_CT = '1.2.840.10008.5.1.4.1.1.2'
	STUDY = '1.2.3.study'

	def series(self, series_uid, sop_instance_uids, study_uid=None):
		'''	Imaging series as the encoder reads it: the slices with their tags, the parent study
		'''
		slices = [SimpleNamespace(sop_class_uid=self.SOP_CT, sop_instance_uid=uid,
				tags={'PatientID': 'p1', 'StudyInstanceUID': study_uid or self.STUDY, DCMHEADER_FRAME_OF_REFERENCE_UID: FOR_CT})
			for uid in sop_instance_uids]
		return SimpleNamespace(series_uid=series_uid, pk=series_uid, slices_collection=slices,
			model_patient=SimpleNamespace(patientid='p1'),
			parent=SimpleNamespace(study_uid=study_uid or self.STUDY, hmeta_key='study', hmeta='study meta'))

	def encode(self, sx, labels=('femur', 'pelvis'), **kwargs):
		'''	Encode the models without uploading; returns the datasets as serialized, keyed to the labels
		'''
		encoded = {}

		def presave(mlabel, dcm):
			stream = BytesIO()
			dcm.save_as(stream)
			stream.seek(0)
			encoded[mlabel] = dcmread(stream)

		dcm_encode_m3d_models(sx, dict((label, BytesIO(b'solid x\nendsolid x\n')) for label in labels),
			presave_callback=presave, dry_run=True, **kwargs)
		return encoded

	def setUp(self):
		self.hip = self.series('1.2.3.hip', ['1.9.1', '1.9.2'])
		self.knee = self.series('1.2.3.knee', ['1.9.3'])

	def referenced(self, ds):
		return [(str(item.SeriesInstanceUID), len(item.ReferencedInstanceSequence)) for item in ds.ReferencedSeriesSequence]

	def test_default_is_unchanged(self):
		'''	Without the new arguments a model references the linked series and carries no Source
			Instance Sequence
		'''
		for ds in self.encode(self.hip).values():
			self.assertEqual(self.referenced(ds), [('1.2.3.hip', 2)])
			self.assertNotIn(DCMHEADER_SOURCE_INSTANCE_SEQUENCE, ds)
			self.assertEqual(dcm_source_references(ds), [])

	def test_sources_of_every_model(self):
		for ds in self.encode(self.hip, source_series=[self.hip, self.knee]).values():
			self.assertEqual(self.referenced(ds), [('1.2.3.hip', 2), ('1.2.3.knee', 1)])
			self.assertNotIn(DCMHEADER_SOURCE_INSTANCE_SEQUENCE, ds)

	def test_sources_by_model(self):
		'''	A label without an entry keeps the linked series; a model may leave the linked series out
		'''
		encoded = self.encode(self.hip, labels=('femur', 'pelvis', 'knee'),
			source_series={'femur': [self.hip, self.knee], 'knee': self.knee}, source_form=DCM_SOURCE_FORM_SERIES)
		self.assertEqual(self.referenced(encoded['femur']), [('1.2.3.hip', 2), ('1.2.3.knee', 1)])
		self.assertEqual(self.referenced(encoded['pelvis']), [('1.2.3.hip', 2)])
		self.assertEqual(self.referenced(encoded['knee']), [('1.2.3.knee', 1)])

		self.assertEqual([(r.form, r.series_uid, r.study_uid) for r in dcm_source_references(encoded['femur'])],
			[(DCM_SOURCE_FORM_SERIES, '1.2.3.hip', None), (DCM_SOURCE_FORM_SERIES, '1.2.3.knee', None)])
		self.assertEqual([r.series_uid for r in dcm_source_references(encoded['pelvis'])], ['1.2.3.hip'])
		self.assertEqual([r.series_uid for r in dcm_source_references(encoded['knee'])], ['1.2.3.knee'])

		with self.assertRaises(ValueError):
			self.encode(self.hip, source_series={'femur': []})

	def test_source_form_for_the_linked_series(self):
		ds = self.encode(self.hip, source_form=DCM_SOURCE_FORM_SERIES)['femur']
		self.assertEqual(self.referenced(ds), [('1.2.3.hip', 2)])
		self.assertEqual([(r.form, r.series_uid) for r in dcm_source_references(ds)], [(DCM_SOURCE_FORM_SERIES, '1.2.3.hip')])

	def test_instance_form(self):
		ds = self.encode(self.hip, source_series=[self.hip, self.knee], source_form=DCM_SOURCE_FORM_INSTANCE)['femur']
		self.assertEqual([(r.form, r.series_uid, r.sop_class_uid, r.sop_instance_uid) for r in dcm_source_references(ds)], [
			(DCM_SOURCE_FORM_INSTANCE, None, self.SOP_CT, '1.9.1'), (DCM_SOURCE_FORM_INSTANCE, None, self.SOP_CT, '1.9.3')])

		with self.assertRaises(ValueError):
			self.encode(self.hip, source_form='slice')

	def other_studies(self, ds):
		'''	(study, [(series, instances)]) of the Studies Containing Other Referenced Instances Sequence
		'''
		return [(str(study.StudyInstanceUID), [(str(item.SeriesInstanceUID), len(item.ReferencedInstanceSequence))
			for item in study.ReferencedSeriesSequence]) for study in ds.get(DCMHEADER_OTHER_STUDIES_REF_SEQ, [])]

	def test_series_of_another_study(self):
		'''	A source of another study is recorded under its study (Common Instance Reference), in
			both forms, and a series item of the Source Instance Sequence carries the study
		'''
		other = self.series('1.2.3.other', ['1.9.4'], study_uid='1.2.3.study2')
		for form in (DCM_SOURCE_FORM_SERIES, DCM_SOURCE_FORM_INSTANCE, None):
			ds = self.encode(self.hip, source_series=[self.hip, other], source_form=form)['femur']
			self.assertEqual(self.referenced(ds), [('1.2.3.hip', 2)])
			self.assertEqual(self.other_studies(ds), [('1.2.3.study2', [('1.2.3.other', 1)])])

		ds = self.encode(self.hip, source_series=[self.hip, other], source_form=DCM_SOURCE_FORM_SERIES)['femur']
		self.assertEqual([(r.series_uid, r.study_uid) for r in dcm_source_references(ds)],
			[('1.2.3.hip', None), ('1.2.3.other', '1.2.3.study2')])
		ds = self.encode(self.hip, source_series=[self.hip, other], source_form=DCM_SOURCE_FORM_INSTANCE)['femur']
		self.assertEqual([(r.form, r.sop_instance_uid, r.study_uid) for r in dcm_source_references(ds)],
			[(DCM_SOURCE_FORM_INSTANCE, '1.9.1', None), (DCM_SOURCE_FORM_INSTANCE, '1.9.4', None)])

		# Models of one study only carry no sequence of other studies
		self.assertNotIn(DCMHEADER_OTHER_STUDIES_REF_SEQ, self.encode(self.hip, source_series=[self.hip, self.knee])['femur'])

	def test_study_of_the_model_set_by_its_headers(self):
		'''	The references are arranged by the study the model is written with: a model moved to the
			study of one source by its instance headers sees the linked series as the foreign one
		'''
		other = self.series('1.2.3.other', ['1.9.4'], study_uid='1.2.3.study2')
		for form in (DCM_SOURCE_FORM_SERIES, DCM_SOURCE_FORM_INSTANCE):
			encoded = self.encode(self.hip, source_series=[self.hip, other], source_form=form,
				m3d_instance_headers={'femur': {'StudyInstanceUID': '1.2.3.study2'}})
			moved, kept = encoded['femur'], encoded['pelvis']
			self.assertEqual(str(moved.StudyInstanceUID), '1.2.3.study2')
			self.assertEqual(self.referenced(moved), [('1.2.3.other', 1)])
			self.assertEqual(self.other_studies(moved), [(self.STUDY, [('1.2.3.hip', 2)])])
			self.assertEqual(self.referenced(kept), [('1.2.3.hip', 2)])
			self.assertEqual(self.other_studies(kept), [('1.2.3.study2', [('1.2.3.other', 1)])])

		moved = self.encode(self.hip, source_series=[self.hip, other], source_form=DCM_SOURCE_FORM_SERIES,
			m3d_instance_headers={'femur': {'StudyInstanceUID': '1.2.3.study2'}})['femur']
		self.assertEqual([(r.series_uid, r.study_uid) for r in dcm_source_references(moved)],
			[('1.2.3.hip', self.STUDY), ('1.2.3.other', None)])

		# Every source of another study: no Referenced Series Sequence is written
		ds = self.encode(self.hip, source_series=[other])['femur']
		self.assertNotIn(DCMHEADER_SR_REF_SERIES_SEQ, ds)
		self.assertEqual(self.other_studies(ds), [('1.2.3.study2', [('1.2.3.other', 1)])])

	def test_inherited_reference_sequences_are_replaced(self):
		'''	Reference sequences which reach the model through the series headers (a template taken
			from another model) do not survive beside the references of the model's own sources
		'''
		other = self.series('1.2.3.other', ['1.9.4'], study_uid='1.2.3.study2')
		template = self.encode(self.hip, source_series=[self.hip, other], source_form=DCM_SOURCE_FORM_SERIES)['femur']
		inherited = {DCMHEADER_SR_REF_SERIES_SEQ: template.ReferencedSeriesSequence,
			DCMHEADER_OTHER_STUDIES_REF_SEQ: template[DCMHEADER_OTHER_STUDIES_REF_SEQ].value,
			DCMHEADER_SOURCE_INSTANCE_SEQUENCE: template[DCMHEADER_SOURCE_INSTANCE_SEQUENCE].value}
		source_ids = lambda ds: [r.series_uid or r.sop_instance_uid for r in dcm_source_references(ds)]
		self.assertEqual(source_ids(template), ['1.2.3.hip', '1.2.3.other'])

		for form in (None, DCM_SOURCE_FORM_SERIES, DCM_SOURCE_FORM_INSTANCE):
			# Only the local source: the foreign group of the template is removed
			ds = self.encode(self.hip, source_series=[self.hip], source_form=form, m3d_series_headers=dict(inherited))['femur']
			self.assertEqual(self.referenced(ds), [('1.2.3.hip', 2)])
			self.assertNotIn(DCMHEADER_OTHER_STUDIES_REF_SEQ, ds)
			self.assertEqual(source_ids(ds), {None: [], DCM_SOURCE_FORM_SERIES: ['1.2.3.hip'], DCM_SOURCE_FORM_INSTANCE: ['1.9.1']}[form])

			# Only the foreign source: the local group of the template is removed
			ds = self.encode(self.hip, source_series=[other], source_form=form, m3d_series_headers=dict(inherited))['femur']
			self.assertNotIn(DCMHEADER_SR_REF_SERIES_SEQ, ds)
			self.assertEqual(self.other_studies(ds), [('1.2.3.study2', [('1.2.3.other', 1)])])
			self.assertEqual(source_ids(ds), {None: [], DCM_SOURCE_FORM_SERIES: ['1.2.3.other'], DCM_SOURCE_FORM_INSTANCE: ['1.9.4']}[form])

			# With the form off no Source Instance Sequence is written, so the one of the template must not remain
			if form is None:
				self.assertNotIn(DCMHEADER_SOURCE_INSTANCE_SEQUENCE, ds)

		# A Source Instance Sequence given for the instance is kept, with the form off or on
		for form in (None, DCM_SOURCE_FORM_SERIES):
			kept = self.encode(self.hip, source_series=[self.knee], source_form=form, m3d_series_headers=dict(inherited),
				m3d_instance_headers={'femur': {DCMHEADER_SOURCE_INSTANCE_SEQUENCE: inherited[DCMHEADER_SOURCE_INSTANCE_SEQUENCE]}})
			self.assertEqual(source_ids(kept['femur']), ['1.2.3.hip', '1.2.3.other'])
			self.assertEqual(source_ids(kept['pelvis']), ['1.2.3.knee'] if form else [])

		# A sequence given for the instance is kept as given
		kept = self.encode(self.hip, source_series=[self.hip], m3d_series_headers=dict(inherited),
			m3d_instance_headers={'femur': {DCMHEADER_OTHER_STUDIES_REF_SEQ: inherited[DCMHEADER_OTHER_STUDIES_REF_SEQ]}})
		self.assertEqual(self.other_studies(kept['femur']), [('1.2.3.study2', [('1.2.3.other', 1)])])
		self.assertNotIn(DCMHEADER_OTHER_STUDIES_REF_SEQ, kept['pelvis'])

		# Without the source arguments the headers pass through as before
		legacy = self.encode(self.hip, m3d_series_headers=dict(inherited))['femur']
		self.assertEqual(self.other_studies(legacy), [('1.2.3.study2', [('1.2.3.other', 1)])])
		self.assertEqual(source_ids(legacy), ['1.2.3.hip', '1.2.3.other'])

	def test_effective_sources_are_checked_before_any_upload(self):
		'''	The sources each model will use are checked before the first model is encoded or uploaded:
			the linked series where a model falls back to it, and each resource on its own even when two
			resources carry the same Series Instance UID
		'''
		def incomplete(series_uid):
			sx = self.series(series_uid, ['1.9.6', '1.9.7'])
			sx.slices_collection[1].sop_instance_uid = ''
			return sx

		uploads, saved = [], []
		def attempt(sx, **kwargs):
			del uploads[:], saved[:]
			sx.pacs = SimpleNamespace(upload_image=lambda stream: uploads.append(stream))
			return dcm_encode_m3d_models(sx, {'femur': BytesIO(b'solid x\nendsolid x\n'), 'pelvis': BytesIO(b'solid x\nendsolid x\n')},
				presave_callback=lambda mlabel, dcm: saved.append(mlabel), **kwargs)

		for form in (None, DCM_SOURCE_FORM_SERIES, DCM_SOURCE_FORM_INSTANCE):
			# Only the first model names a source: the second falls back to the linked series, which is incomplete
			linked = incomplete('1.2.3.linked')
			with self.assertRaises(ValueError):
				attempt(linked, source_series={'femur': [self.hip]}, source_form=form)
			self.assertEqual((saved, uploads), ([], []))

			# Two resources of one Series Instance UID: the second is the incomplete one
			with self.assertRaises(ValueError):
				attempt(self.hip, source_series={'femur': [self.series('1.2.3.same', ['1.9.6', '1.9.7'])], 'pelvis': [incomplete('1.2.3.same')]},
					source_form=form)
			self.assertEqual((saved, uploads), ([], []))

			# A linked series which supplies the headers only is not a source and is not checked
			linked = incomplete('1.2.3.linked')
			attempt(linked, source_series=iter([self.hip, self.knee]), source_form=form)
			self.assertEqual((saved, len(uploads)), (['femur', 'pelvis'], 2))

		# The linked series a model falls back to has no usable Series Instance UID. Named as a source it is
		# refused the same way, and as a supplier of headers only it is not checked.
		for form in (None, DCM_SOURCE_FORM_SERIES, DCM_SOURCE_FORM_INSTANCE):
			for series_uid in (None, '   '):
				unnamed = self.series('1.2.3.linked', ['1.9.6', '1.9.7'])
				unnamed.series_uid = series_uid
				with self.assertRaises(ValueError):
					attempt(unnamed, source_series={'femur': [self.hip]}, source_form=form)
				self.assertEqual((saved, uploads), ([], []))
				with self.assertRaises(ValueError):
					attempt(unnamed, source_series={'femur': [self.hip], 'pelvis': [unnamed]}, source_form=form)
				self.assertEqual((saved, uploads), ([], []))

				attempt(unnamed, source_series={'femur': [self.hip], 'pelvis': [self.knee]}, source_form=form)
				self.assertEqual((saved, len(uploads)), (['femur', 'pelvis'], 2))

		# With a form and no source series the linked series is the source of every model
		with self.assertRaises(ValueError):
			attempt(incomplete('1.2.3.linked'), source_form=DCM_SOURCE_FORM_SERIES)
		self.assertEqual((saved, uploads), ([], []))

		# Without the source arguments the encoder runs as before
		attempt(self.hip)
		self.assertEqual((saved, len(uploads)), (['femur', 'pelvis'], 2))

	def test_sources_are_read_once(self):
		'''	A generator of sources serves every model and both sequences
		'''
		expected = [('1.2.3.hip', 2), ('1.2.3.knee', 1)]
		for form in (None, DCM_SOURCE_FORM_SERIES, DCM_SOURCE_FORM_INSTANCE):
			encoded = self.encode(self.hip, source_series=iter([self.hip, self.knee]), source_form=form)
			self.assertEqual([self.referenced(encoded[label]) for label in ('femur', 'pelvis')], [expected, expected])
			self.assertEqual([len(dcm_source_references(encoded[label])) for label in ('femur', 'pelvis')], [2 if form else 0]*2)

			encoded = self.encode(self.hip, source_series={'femur': iter([self.hip, self.knee]), 'pelvis': (s for s in [self.knee])},
				source_form=form)
			self.assertEqual(self.referenced(encoded['femur']), expected)
			self.assertEqual(self.referenced(encoded['pelvis']), [('1.2.3.knee', 1)])
			self.assertEqual([len(dcm_source_references(encoded[label])) for label in ('femur', 'pelvis')], [2, 1] if form else [0, 0])

	def test_invalid_sources_are_refused_before_any_model_is_encoded(self):
		empty = self.series('1.2.3.empty', [])
		empty.slices_collection = []
		for kwargs in ({'source_series': [self.hip, empty]}, {'source_series': {'pelvis': [empty]}},
				{'source_series': {'pelvis': iter([])}}, {'source_series': iter([])}, {'source_series': ['1.2.3.hip']},
				{'source_form': 'slice'},
				# A source of the second model whose second instance has no SOP Instance UID
				{'source_series': {'pelvis': [SimpleNamespace(series_uid='1.2.3.bad', slices_collection=[
					SimpleNamespace(sop_class_uid=self.SOP_CT, sop_instance_uid='1.9.8'),
					SimpleNamespace(sop_class_uid=self.SOP_CT, sop_instance_uid='')])]}}):
			for form in (None, DCM_SOURCE_FORM_SERIES, DCM_SOURCE_FORM_INSTANCE):
				saved = []
				with self.assertRaises(ValueError):
					dcm_encode_m3d_models(self.hip, {'femur': BytesIO(b'solid x\nendsolid x\n'), 'pelvis': BytesIO(b'solid x\nendsolid x\n')},
						presave_callback=lambda mlabel, dcm: saved.append(mlabel), dry_run=True,
						**dict({'source_form': form}, **kwargs))
				self.assertEqual(saved, [])

	def test_instance_headers_replace_the_sequences(self):
		item = Dataset()
		item.SeriesInstanceUID = '1.2.3.seg'
		ds = self.encode(self.hip, source_form=DCM_SOURCE_FORM_SERIES,
			m3d_instance_headers={'femur': {DCMHEADER_SOURCE_INSTANCE_SEQUENCE: Sequence([item])}})['femur']
		self.assertEqual([r.series_uid for r in dcm_source_references(ds)], ['1.2.3.seg'])


if __name__ == '__main__':
	unittest.main()
