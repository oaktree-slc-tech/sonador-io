'''	Offline tests of the classification of landmark sets against M3D models: the evidence a model's
	headers give for the imaging it was derived from, its units, the alignment of a set with a model, the
	exclusions, the direct relation and the result over the models of a series. The cases follow the
	placement tests of the Sonador Viewer, without those that need source geometry. Every identifier is
	made up.

	Run from the directory containing the `sonador` package:
		python -m unittest sonador.ftests.test_dicom.dicom_m3d_landmarks
'''
import itertools, unittest
from types import SimpleNamespace

from pydicom.dataset import Dataset
from pydicom.sequence import Sequence

from ...apisettings.m3d import M3D_EVIDENCE_DERIVATION, M3D_EVIDENCE_CONTRACT, M3D_EVIDENCE_CANDIDATE, \
	M3D_EVIDENCE_PATH_SOURCE_INSTANCE, M3D_EVIDENCE_PATH_SOURCE_SERIES, M3D_EVIDENCE_PATH_COMMON_INSTANCE, \
	M3D_EVIDENCE_PATH_REFERENCED_SERIES, M3D_EVIDENCE_PATH_SEG_ANCESTRY, M3D_EVIDENCE_PATH_MODEL_ANCESTRY, \
	M3D_ALIGNMENT_DECLARED, M3D_ALIGNMENT_DIRECT, M3D_ALIGNMENT_CANDIDATE, M3D_ALIGNMENT_FRAME_ONLY, \
	M3D_ALIGNMENT_ASSUMED, M3D_ALIGNMENT_CONFLICTING, M3D_ALIGNMENT_UNPLACEABLE, \
	M3D_UNITS_MISSING, M3D_UNITS_INVALID, M3D_UNITS_CONFLICTING
from ...apisettings.base.sr.landmarks import LandmarkSet
from ...imaging.helpers import m3dlandmarks as ML
from ...imaging.helpers.m3dlandmarks import DcmSeriesHeaders, M3DModel, LandmarkDocument, dcm_m3d_model_evidence, \
	dcm_m3d_model_units, dcm_landmark_document, landmark_set_source, m3d_landmark_assessment, m3d_series_landmark_matches


__all__ = ('M3DLandmarkEvidenceTest', 'M3DLandmarkUnitsTest', 'M3DLandmarkAssessmentTest', 'M3DLandmarkAncestryTest',
	'M3DLandmarkSourceItemTest', 'M3DLandmarkDirectTest', 'M3DLandmarkSeriesTest', 'M3DLandmarkDocumentTest')


STUDY = '2.25.1000'
OTHER_STUDY = '2.25.1001'
FRAME = '2.25.2000'
OTHER_FRAME = '2.25.2001'
CT = '2.25.3000'
KNEE_CT = '2.25.3002'
SEG = '2.25.3100'
SEGS = '2.25.3150'
M3D_SERIES = '2.25.3200'
SR_SERIES = '2.25.3300'

MM = [{'CodeValue': 'mm', 'CodingSchemeDesignator': 'UCUM', 'CodeMeaning': 'mm'}]
_counter = itertools.count(1)


def image_instances(series, frame=FRAME, count=3, study=STUDY):
	'''	Instance headers of an image series
	'''
	return [{'StudyInstanceUID': study, 'SeriesInstanceUID': series, 'SOPInstanceUID': '%s.%s' % (series, _i + 1),
		'Modality': 'CT', 'FrameOfReferenceUID': frame} for _i in range(count)]


def seg_instance(n=1, series=SEG, source=CT):
	return {'StudyInstanceUID': STUDY, 'SeriesInstanceUID': series, 'SOPInstanceUID': '%s.%s' % (series, n),
		'Modality': 'SEG', 'FrameOfReferenceUID': FRAME,
		'ReferencedSeriesSequence': [{'SeriesInstanceUID': source, 'ReferencedInstanceSequence': [
			{'ReferencedSOPInstanceUID': '%s.1' % source}]}]}


def store_of(series, study=STUDY):
	return DcmSeriesHeaders(dict(((study, _uid), _instances) for _uid, _instances in series.items()))


def default_store():
	return store_of({CT: image_instances(CT), SEG: [seg_instance()]})


def both_scans():
	return store_of({CT: image_instances(CT), KNEE_CT: image_instances(KNEE_CT)})


def listing(series, count=2):
	return {'SeriesInstanceUID': series, 'ReferencedInstanceSequence': [
		{'ReferencedSOPClassUID': '1.2.840.10008.5.1.4.1.1.2', 'ReferencedSOPInstanceUID': '%s.%s' % (series, _i + 1)}
		for _i in range(count)]}


def model(**extra):
	headers = {'StudyInstanceUID': STUDY, 'SeriesInstanceUID': M3D_SERIES,
		'SOPInstanceUID': '%s.%s' % (M3D_SERIES, next(_counter)), 'Modality': 'M3D'}
	headers.update(extra)
	return dict((_k, _v) for _k, _v in headers.items() if _v is not None)


def source_of(*series):
	'''	A Source Instance Sequence naming the first instance of each series, resolved through the instance lists
	'''
	return {'SourceInstanceSequence': [{'ReferencedSOPInstanceUID': '%s.1' % _uid} for _uid in series],
		'ReferencedSeriesSequence': [listing(_uid) for _uid in series]}


def io_model(**extra):
	headers = dict(FrameOfReferenceUID=FRAME, ReferencedSeriesSequence=[listing(CT)], MeasurementUnitsCodeSequence=MM)
	headers.update(extra)
	return model(**headers)


def exporter_model(**extra):
	headers = dict(FrameOfReferenceUID=FRAME, ReferencedSeriesSequence=[{'SeriesInstanceUID': CT}], MeasurementUnitsCodeSequence=MM)
	headers.update(extra)
	return model(**headers)


def seg_model(**extra):
	headers = dict(ReferencedSeriesSequence=[listing(SEG, 1), listing(CT)], MeasurementUnitsCodeSequence=MM)
	headers.update(extra)
	return model(**headers)


def derived_model(**extra):
	headers = dict(FrameOfReferenceUID=FRAME, MeasurementUnitsCodeSequence=MM)
	headers.update(source_of(CT))
	headers.update(extra)
	return model(**headers)


def legacy_model(**extra):
	headers = dict(ReferencedSeriesSequence=[{'SeriesInstanceUID': CT}])
	headers.update(extra)
	return model(**headers)


def landmark_set(source_series=CT, frame=FRAME, patient=True, name='Hip landmarks'):
	return SimpleNamespace(is_patient=patient, series_uid=source_series, frame_of_reference_uid=frame if patient else None,
		reference=None, name=name)


def document(evidence=(CT,), sop_instance_uid='2.25.4000.1'):
	return LandmarkDocument(STUDY, SR_SERIES, sop_instance_uid, tuple(evidence))


def knee_set():
	return landmark_set(source_series=KNEE_CT)


def assess(headers, store=None, entry=None, producer_contracts=()):
	store = default_store() if store is None else store
	_set, _document = entry if entry is not None else (landmark_set(), document())
	_model = M3DModel.from_headers(headers, store=store, producer_contracts=producer_contracts)
	return m3d_landmark_assessment(_model, _set, _document, store)


def uids(sources):
	return [_s['series_uid'] for _s in sources]


class M3DLandmarkEvidenceTest(unittest.TestCase):
	'''	What a model's headers say about the imaging it was made from
	'''
	def test_referenced_series_items_are_candidates(self):
		evidence = dcm_m3d_model_evidence(io_model(ReferencedSeriesSequence=[{'SeriesInstanceUID': '2.25.404'},
			{'SeriesInstanceUID': CT, 'ReferencedInstanceSequence': [{'ReferencedSOPInstanceUID': '%s.1' % CT}]}]),
			store=default_store())
		self.assertEqual([(_r['series_uid'], _r['path'], _r['strength']) for _r in evidence.references], [
			('2.25.404', M3D_EVIDENCE_PATH_REFERENCED_SERIES, M3D_EVIDENCE_CANDIDATE),
			(CT, M3D_EVIDENCE_PATH_COMMON_INSTANCE, M3D_EVIDENCE_CANDIDATE)])
		self.assertEqual(evidence.verified_sources, [])
		self.assertFalse(next(_s for _s in evidence.sources if _s['series_uid'] == CT)['verified'])

	def test_source_instance_resolved_through_index_or_own_lists(self):
		headers = derived_model()
		del headers['ReferencedSeriesSequence']
		from_store = dcm_m3d_model_evidence(headers, store=default_store())
		self.assertEqual([(_s['series_uid'], _s['strength'], _s['paths']) for _s in from_store.verified_sources],
			[(CT, M3D_EVIDENCE_DERIVATION, [M3D_EVIDENCE_PATH_SOURCE_INSTANCE])])
		self.assertEqual(uids(dcm_m3d_model_evidence(derived_model(), store=store_of({})).verified_sources), [CT])

	def test_source_instance_found_nowhere_is_unresolved(self):
		headers = derived_model(SourceInstanceSequence=[{'ReferencedSOPInstanceUID': '2.25.404.1'}])
		del headers['ReferencedSeriesSequence']
		evidence = dcm_m3d_model_evidence(headers, store=default_store())
		self.assertEqual(evidence.sources, [])
		self.assertEqual([(_u['sop_instance_uid'], _u['unresolved']) for _u in evidence.unresolved],
			[('2.25.404.1', ML.M3D_UNRESOLVED_SOURCE_INSTANCE)])

	def test_producer_contract(self):
		contract = {'manufacturer': 'Example', 'model_name': 'Planner', 'series_references_are_sources': True}
		known = dcm_m3d_model_evidence(exporter_model(Manufacturer='Example', ManufacturerModelName='Planner'),
			store=default_store(), producer_contracts=[contract])
		other = dcm_m3d_model_evidence(exporter_model(Manufacturer='Example', ManufacturerModelName='Other'),
			store=default_store(), producer_contracts=[contract])
		self.assertIs(known.producer['contract'], contract)
		self.assertEqual((known.verified_sources[0]['series_uid'], known.verified_sources[0]['strength']), (CT, M3D_EVIDENCE_CONTRACT))
		self.assertEqual(other.verified_sources, [])

	def test_segmentation_followed_with_strength_of_link(self):
		headers = seg_model(SourceInstanceSequence=[{'ReferencedSOPInstanceUID': '%s.1' % SEG}])
		del headers['ReferencedSeriesSequence']
		derived = dcm_m3d_model_evidence(headers, store=default_store())
		self.assertEqual([(_s['series_uid'], _s['path'], _s['via']) for _s in derived.verified_sources],
			[(CT, M3D_EVIDENCE_PATH_SEG_ANCESTRY, '%s.1' % SEG)])
		referenced = dcm_m3d_model_evidence(seg_model(ReferencedSeriesSequence=[{'SeriesInstanceUID': SEG}]), store=default_store())
		self.assertEqual(referenced.verified_sources, [])
		self.assertEqual((referenced.candidate_sources[0]['series_uid'], referenced.candidate_sources[0]['path']),
			(CT, M3D_EVIDENCE_PATH_SEG_ANCESTRY))

	def test_segmentation_not_held_is_not_imaging(self):
		evidence = dcm_m3d_model_evidence(seg_model(SourceInstanceSequence=[{'ReferencedSOPInstanceUID': '%s.1' % SEG}]),
			store=store_of({CT: image_instances(CT)}))
		self.assertNotIn(CT, uids(evidence.verified_sources))

	def test_weaker_reference_to_other_imaging_is_disagreement(self):
		evidence = dcm_m3d_model_evidence(derived_model(ReferencedSeriesSequence=[listing(CT), {'SeriesInstanceUID': KNEE_CT}]),
			store=both_scans())
		self.assertEqual(uids(evidence.verified_sources), [CT])
		self.assertEqual(evidence.disagreement, [KNEE_CT])
		self.assertEqual(uids(evidence.sources), [CT])
		self.assertFalse(evidence.ambiguous)

	def test_referenced_frame_never_taken_as_model_frame(self):
		self.assertIsNone(dcm_m3d_model_evidence(seg_model(), store=default_store()).frame_of_reference_uid)
		self.assertEqual(dcm_m3d_model_evidence(derived_model(), store=default_store()).frame_of_reference_uid, FRAME)

	def test_sources_in_two_frames_are_ambiguous(self):
		store = store_of({CT: image_instances(CT), '2.25.3999': image_instances('2.25.3999', frame=OTHER_FRAME)})
		headers = derived_model(**source_of(CT, '2.25.3999'))
		self.assertTrue(dcm_m3d_model_evidence(headers, store=store).ambiguous)

	def test_pydicom_dataset_headers(self):
		'''	A retrieved file reads as the tags index does
		'''
		ds = Dataset()
		ds.StudyInstanceUID, ds.SeriesInstanceUID, ds.SOPInstanceUID, ds.Modality = STUDY, M3D_SERIES, '2.25.3200.99', 'M3D'
		ds.FrameOfReferenceUID = FRAME
		item = Dataset()
		item.SeriesInstanceUID = CT
		ds.SourceInstanceSequence = Sequence([item])
		unit = Dataset()
		unit.CodeValue, unit.CodingSchemeDesignator, unit.CodeMeaning = 'mm', 'UCUM', 'mm'
		ds.MeasurementUnitsCodeSequence = Sequence([unit])
		result = assess(ds)
		self.assertEqual((result.alignment, result.offered, result.inferred), (M3D_ALIGNMENT_DECLARED, True, False))


class M3DLandmarkUnitsTest(unittest.TestCase):
	'''	The unit a model declares
	'''
	def test_declared_units(self):
		self.assertEqual(dcm_m3d_model_units(io_model())['factor'], 1.0)
		for code, factor in (('mm', 1.0), ('um', 0.001), ('cm', 10.0), ('m', 1000.0), ('[in_i]', 25.4)):
			units = dcm_m3d_model_units({'MeasurementUnitsCodeSequence': [{'CodeValue': code, 'CodingSchemeDesignator': 'UCUM'}]})
			self.assertEqual((units['unit'], units['factor'], units['origin']), (code, factor, 'declared'))

	def test_invalid_and_conflicting(self):
		self.assertEqual(dcm_m3d_model_units({'MeasurementUnitsCodeSequence': [{'CodeValue': 'mm', 'CodingSchemeDesignator': 'DCM'}]})['problem'],
			M3D_UNITS_INVALID)
		self.assertEqual(dcm_m3d_model_units({'MeasurementUnitsCodeSequence': [{'CodeValue': 'furlong', 'CodingSchemeDesignator': 'UCUM'}]})['problem'],
			M3D_UNITS_INVALID)
		units = dcm_m3d_model_units({'MeasurementUnitsCodeSequence': [{'CodeValue': 'mm', 'CodingSchemeDesignator': 'UCUM'},
			{'CodeValue': 'm', 'CodingSchemeDesignator': 'UCUM'}]})
		self.assertEqual((units['unit'], units['problem']), (None, M3D_UNITS_CONFLICTING))

	def test_producer_units_only_when_none_declared(self):
		producer = {'contract': {'units': 'mm'}}
		self.assertEqual(dcm_m3d_model_units(legacy_model(), producer)['origin'], 'producer')
		self.assertEqual(dcm_m3d_model_units(legacy_model())['problem'], M3D_UNITS_MISSING)
		self.assertEqual(dcm_m3d_model_units({'MeasurementUnitsCodeSequence': [{'CodeValue': 'cm', 'CodingSchemeDesignator': 'UCUM'}]},
			producer)['origin'], 'declared')


class M3DLandmarkAssessmentTest(unittest.TestCase):
	'''	Alignment and exclusions of one set and one model
	'''
	def test_declared(self):
		result = assess(derived_model())
		self.assertEqual((result.alignment, result.offered, result.inferred, result.reasons), (M3D_ALIGNMENT_DECLARED, True, False, ()))

	def test_instance_list_is_candidate_inferred(self):
		result = assess(io_model())
		self.assertEqual((result.alignment, result.offered, result.inferred), (M3D_ALIGNMENT_CANDIDATE, True, True))
		self.assertIn(ML.M3D_REASON_ASSUMED, result.reasons)

	def test_contract_declares(self):
		contract = {'manufacturer': 'Example', 'series_references_are_sources': True}
		self.assertEqual(assess(exporter_model(Manufacturer='Example'), producer_contracts=[contract]).alignment, M3D_ALIGNMENT_DECLARED)
		self.assertEqual(assess(exporter_model(Manufacturer='Elsewhere'), producer_contracts=[contract]).alignment, M3D_ALIGNMENT_CANDIDATE)

	def test_declared_through_segmentation(self):
		result = assess(seg_model(FrameOfReferenceUID=FRAME, SourceInstanceSequence=[{'ReferencedSOPInstanceUID': '%s.1' % SEG}]))
		self.assertEqual((result.alignment, result.inferred), (M3D_ALIGNMENT_DECLARED, False))

	def test_frame_only(self):
		result = assess(derived_model(SourceInstanceSequence=None, ReferencedSeriesSequence=None))
		self.assertEqual((result.alignment, result.offered, result.inferred), (M3D_ALIGNMENT_FRAME_ONLY, True, True))
		self.assertIn(ML.M3D_REASON_FRAME_ONLY, result.reasons)

	def test_assumed_without_model_frame(self):
		result = assess(seg_model())
		self.assertEqual((result.alignment, result.offered, result.inferred), (M3D_ALIGNMENT_ASSUMED, True, True))
		self.assertIn(ML.M3D_REASON_ASSUMED, result.reasons)

	def test_frame_inherited_from_reference_is_not_declared(self):
		'''	A model with no frame of its own whose referenced series has one: assumed, not declared
		'''
		headers = derived_model(FrameOfReferenceUID=None)
		self.assertEqual(assess(headers).alignment, M3D_ALIGNMENT_ASSUMED)

	def test_conflicting_never_offered(self):
		result = assess(derived_model(FrameOfReferenceUID=OTHER_FRAME))
		self.assertEqual((result.alignment, result.offered), (M3D_ALIGNMENT_CONFLICTING, False))
		self.assertIn(ML.M3D_REASON_CONFLICTING, result.reasons)

	def test_other_frame_without_lineage_unplaceable(self):
		result = assess(derived_model(FrameOfReferenceUID=OTHER_FRAME, SourceInstanceSequence=None, ReferencedSeriesSequence=None))
		self.assertEqual((result.alignment, result.offered, result.reasons),
			(M3D_ALIGNMENT_UNPLACEABLE, False, (ML.M3D_REASON_OTHER_FRAME,)))

	def test_no_frame_no_lineage(self):
		result = assess(model(MeasurementUnitsCodeSequence=MM))
		self.assertEqual((result.alignment, result.offered, result.reasons),
			(M3D_ALIGNMENT_UNPLACEABLE, False, (ML.M3D_REASON_NO_SOURCE,)))

	def test_ambiguous_lineage(self):
		store = store_of({CT: image_instances(CT), '2.25.3999': image_instances('2.25.3999', frame=OTHER_FRAME)})
		result = assess(derived_model(**source_of(CT, '2.25.3999')), store=store)
		self.assertFalse(result.offered)
		self.assertIn(ML.M3D_REASON_AMBIGUOUS, result.reasons)

	def test_disagreement_withholds_declared(self):
		headers = derived_model(ReferencedSeriesSequence=[listing(CT), {'SeriesInstanceUID': KNEE_CT}])
		result = assess(headers, store=both_scans())
		self.assertEqual((result.alignment, result.offered), (M3D_ALIGNMENT_DECLARED, False))
		self.assertIn(ML.M3D_REASON_DISAGREEMENT, result.reasons)

	def test_unresolved_conflict(self):
		headers = derived_model(ReferencedSeriesSequence=[listing(CT), {'SeriesInstanceUID': KNEE_CT}])
		result = assess(headers, store=both_scans(), entry=(knee_set(), document((CT, KNEE_CT))))
		self.assertEqual((result.offered, result.reasons), (False, (ML.M3D_REASON_UNRESOLVED_CONFLICT,)))

	def test_invalid_and_conflicting_units_withheld(self):
		invalid = assess(derived_model(MeasurementUnitsCodeSequence=[{'CodeValue': 'xx', 'CodingSchemeDesignator': 'UCUM'}]))
		conflicting = assess(derived_model(MeasurementUnitsCodeSequence=[{'CodeValue': 'mm', 'CodingSchemeDesignator': 'UCUM'},
			{'CodeValue': 'cm', 'CodingSchemeDesignator': 'UCUM'}]))
		self.assertEqual((invalid.offered, conflicting.offered), (False, False))
		self.assertIn(ML.M3D_REASON_UNITS_INVALID, invalid.reasons)
		self.assertIn(ML.M3D_REASON_UNITS_CONFLICTING, conflicting.reasons)

	def test_declared_without_unit_is_inferred(self):
		'''	The Viewer places it only after a check establishes millimetres: offered, inferred, with the reason
		'''
		result = assess(derived_model(MeasurementUnitsCodeSequence=None))
		self.assertEqual((result.alignment, result.offered, result.inferred), (M3D_ALIGNMENT_DECLARED, True, True))
		self.assertEqual(result.reasons, (ML.M3D_REASON_UNITS_ASSUMED,))

	def test_legacy_model(self):
		result = assess(legacy_model())
		self.assertEqual((result.alignment, result.offered, result.inferred), (M3D_ALIGNMENT_ASSUMED, True, True))
		self.assertIn(ML.M3D_REASON_UNITS_ASSUMED, result.reasons)

	def test_inferred_offered_without_source_images(self):
		'''	The Viewer withholds inferred alignments when the check cannot run; they are offered here, inferred
		'''
		for headers in (io_model(), derived_model(SourceInstanceSequence=None, ReferencedSeriesSequence=None)):
			result = assess(headers, store=store_of({}))
			self.assertEqual((result.offered, result.inferred), (True, True))

	def test_image_domain_set(self):
		result = assess(derived_model(), entry=(landmark_set(patient=False), document()))
		self.assertEqual((result.alignment, result.offered, result.reasons),
			(M3D_ALIGNMENT_UNPLACEABLE, False, (ML.M3D_REASON_NO_PATIENT_FRAME,)))

	def test_landmark_set_model(self):
		'''	A LandmarkSet of the client is read as the stand-ins are
		'''
		lms = LandmarkSet(label='Hip landmarks', series_uid=CT, frame_of_reference_uid=FRAME)
		result = assess(derived_model(), entry=(lms, document()))
		self.assertEqual((result.alignment, result.offered), (M3D_ALIGNMENT_DECLARED, True))


class M3DLandmarkAncestryTest(unittest.TestCase):
	'''	Lineage through a segmentation or an earlier model
	'''
	def store_with(self, segs):
		return store_of({CT: image_instances(CT), KNEE_CT: image_instances(KNEE_CT), SEGS: segs})

	def from_seg_b(self, **extra):
		headers = dict(SourceInstanceSequence=[{'ReferencedSOPInstanceUID': '%s.2' % SEGS}],
			ReferencedSeriesSequence=[{'SeriesInstanceUID': SEGS, 'ReferencedInstanceSequence': [{'ReferencedSOPInstanceUID': '%s.2' % SEGS}]}])
		headers.update(extra)
		return derived_model(**headers)

	def test_exact_instance_whatever_the_order(self):
		seg_a, seg_b = seg_instance(1, SEGS, CT), seg_instance(2, SEGS, KNEE_CT)
		for order in ([seg_a, seg_b], [seg_b, seg_a]):
			evidence = dcm_m3d_model_evidence(self.from_seg_b(), store=self.store_with(order))
			self.assertEqual(uids(evidence.verified_sources), [KNEE_CT])
			self.assertEqual(evidence.candidate_sources, [])

	def test_missing_instance_not_substituted(self):
		seg_a, seg_b = seg_instance(1, SEGS, CT), seg_instance(2, SEGS, KNEE_CT)
		missing = dcm_m3d_model_evidence(self.from_seg_b(), store=self.store_with([seg_a]))
		self.assertEqual(missing.sources, [])
		self.assertIn(('%s.2' % SEGS, ML.M3D_UNRESOLVED_INTERMEDIATE),
			[(_u['sop_instance_uid'], _u['unresolved']) for _u in missing.unresolved])
		self.assertEqual(uids(dcm_m3d_model_evidence(self.from_seg_b(), store=self.store_with([seg_a, seg_b])).verified_sources), [KNEE_CT])

	def test_unqualified_reference_adds_no_sibling(self):
		seg_a, seg_b = seg_instance(1, SEGS, CT), seg_instance(2, SEGS, KNEE_CT)
		evidence = dcm_m3d_model_evidence(self.from_seg_b(ReferencedSeriesSequence=[{'SeriesInstanceUID': SEGS}]),
			store=self.store_with([seg_a, seg_b]))
		self.assertEqual(uids(evidence.verified_sources), [KNEE_CT])
		self.assertEqual(evidence.disagreement, [])

	def parent_store(self, parent):
		parent = dict(parent, SeriesInstanceUID='2.25.3250', SOPInstanceUID='2.25.3250.1', Modality='M3D')
		return store_of({CT: image_instances(CT), '2.25.3250': [parent]})

	def child(self):
		return derived_model(SourceInstanceSequence=[{'ReferencedSOPInstanceUID': '2.25.3250.1'}],
			ReferencedSeriesSequence=[{'SeriesInstanceUID': '2.25.3250', 'ReferencedInstanceSequence': [{'ReferencedSOPInstanceUID': '2.25.3250.1'}]}])

	def test_earlier_model_with_instance_list_passes_candidate(self):
		store = self.parent_store(io_model())
		evidence = dcm_m3d_model_evidence(self.child(), store=store)
		self.assertEqual(evidence.verified_sources, [])
		self.assertEqual([(_s['series_uid'], _s['path']) for _s in evidence.candidate_sources], [(CT, M3D_EVIDENCE_PATH_MODEL_ANCESTRY)])
		self.assertEqual(assess(self.child(), store=store).alignment, M3D_ALIGNMENT_CANDIDATE)

	def test_earlier_model_with_derivation_passes_it_on(self):
		store = self.parent_store(derived_model())
		self.assertEqual(uids(dcm_m3d_model_evidence(self.child(), store=store).verified_sources), [CT])
		self.assertEqual(assess(self.child(), store=store).alignment, M3D_ALIGNMENT_DECLARED)


class M3DLandmarkSourceItemTest(unittest.TestCase):
	'''	Source Instance Sequence items that name a series, another study, or disagree
	'''
	def by_source(self, *items):
		headers = derived_model(SourceInstanceSequence=list(items))
		del headers['ReferencedSeriesSequence']
		return headers

	def test_series_item_is_derivation(self):
		evidence = dcm_m3d_model_evidence(self.by_source({'SeriesInstanceUID': CT}), store=default_store())
		self.assertEqual([(_s['series_uid'], _s['strength'], _s['paths']) for _s in evidence.verified_sources],
			[(CT, M3D_EVIDENCE_DERIVATION, [M3D_EVIDENCE_PATH_SOURCE_SERIES])])
		self.assertEqual(assess(self.by_source({'SeriesInstanceUID': CT})).alignment, M3D_ALIGNMENT_DECLARED)

	def test_combined_model_names_both_scans(self):
		headers = self.by_source({'SeriesInstanceUID': CT}, {'SeriesInstanceUID': KNEE_CT})
		self.assertEqual(assess(headers, store=both_scans()).alignment, M3D_ALIGNMENT_DECLARED)
		self.assertEqual(assess(headers, store=both_scans(), entry=(knee_set(), document((KNEE_CT,)))).alignment, M3D_ALIGNMENT_DECLARED)

	def test_series_item_without_images(self):
		result = assess(self.by_source({'SeriesInstanceUID': CT}), store=store_of({}))
		self.assertEqual((result.alignment, result.offered, result.inferred), (M3D_ALIGNMENT_DECLARED, True, False))

	def test_resolvable_instance_decides(self):
		evidence = dcm_m3d_model_evidence(self.by_source({'ReferencedSOPInstanceUID': '%s.1' % CT, 'SeriesInstanceUID': KNEE_CT}),
			store=both_scans())
		self.assertEqual(uids(evidence.verified_sources), [CT])
		self.assertEqual([(_u['series_uid'], _u['unresolved']) for _u in evidence.unresolved],
			[(KNEE_CT, ML.M3D_UNRESOLVED_SOURCE_SERIES_MISMATCH)])

	def test_instance_found_nowhere_falls_back_to_series(self):
		evidence = dcm_m3d_model_evidence(self.by_source({'ReferencedSOPInstanceUID': '2.25.404.1', 'SeriesInstanceUID': CT}),
			store=default_store())
		self.assertEqual(uids(evidence.verified_sources), [CT])

	def test_segmentation_named_by_series(self):
		evidence = dcm_m3d_model_evidence(self.by_source({'SeriesInstanceUID': SEG}), store=default_store())
		self.assertEqual([(_s['series_uid'], _s['path']) for _s in evidence.verified_sources], [(CT, M3D_EVIDENCE_PATH_SEG_ANCESTRY)])

	def test_item_of_another_study(self):
		evidence = dcm_m3d_model_evidence(self.by_source({'SeriesInstanceUID': '2.25.7777', 'StudyInstanceUID': '2.25.8888'}),
			store=default_store())
		self.assertEqual([(_s['series_uid'], _s['study_uid']) for _s in evidence.verified_sources], [('2.25.7777', '2.25.8888')])

	def test_instance_resolved_in_named_study(self):
		store = store_of({CT: image_instances(CT, study=OTHER_STUDY), KNEE_CT: image_instances(KNEE_CT, study=OTHER_STUDY)}, study=OTHER_STUDY)
		headers = self.by_source({'ReferencedSOPInstanceUID': '%s.1' % CT, 'SeriesInstanceUID': KNEE_CT, 'StudyInstanceUID': OTHER_STUDY})
		evidence = dcm_m3d_model_evidence(headers, store=store)
		self.assertEqual([(_s['series_uid'], _s['study_uid']) for _s in evidence.verified_sources], [(CT, OTHER_STUDY)])
		self.assertEqual([(_c['series_uid'], _c['used_series_uid']) for _c in evidence.source_conflicts], [(KNEE_CT, CT)])
		# The rejected knee series does not return through the shared frame
		hip = assess(headers, store=store)
		knee = assess(headers, store=store, entry=(knee_set(), document((KNEE_CT,))))
		self.assertEqual((hip.alignment, hip.offered), (M3D_ALIGNMENT_DECLARED, True))
		self.assertEqual((knee.offered, knee.reasons), (False, (ML.M3D_REASON_REJECTED_SOURCE,)))

	def test_rejected_series_named_again(self):
		headers = self.by_source({'ReferencedSOPInstanceUID': '%s.1' % CT, 'SeriesInstanceUID': KNEE_CT},
			{'ReferencedSOPInstanceUID': '%s.1' % KNEE_CT})
		knee = assess(headers, store=both_scans(), entry=(knee_set(), document((KNEE_CT,))))
		self.assertEqual((knee.alignment, knee.offered), (M3D_ALIGNMENT_DECLARED, True))

	def test_segmentation_list_narrows(self):
		seg_a, seg_b = seg_instance(1, SEGS, CT), seg_instance(2, SEGS, KNEE_CT)
		store = store_of({CT: image_instances(CT), KNEE_CT: image_instances(KNEE_CT), SEGS: [seg_a, seg_b]})
		seg_list = lambda *ns: [{'SeriesInstanceUID': SEGS, 'ReferencedInstanceSequence': [
			{'ReferencedSOPInstanceUID': '%s.%s' % (SEGS, _n)} for _n in ns]}]
		both = dcm_m3d_model_evidence(derived_model(SourceInstanceSequence=[{'SeriesInstanceUID': SEGS}], ReferencedSeriesSequence=seg_list(1, 2)), store=store)
		self.assertEqual(sorted(uids(both.verified_sources)), sorted([CT, KNEE_CT]))
		self.assertEqual(both.candidate_sources, [])
		subset = dcm_m3d_model_evidence(derived_model(SourceInstanceSequence=[{'SeriesInstanceUID': SEGS}], ReferencedSeriesSequence=seg_list(2)), store=store)
		self.assertEqual(uids(subset.verified_sources), [KNEE_CT])
		listed = dcm_m3d_model_evidence(derived_model(SourceInstanceSequence=None, ReferencedSeriesSequence=seg_list(1, 2)), store=store)
		self.assertEqual(listed.verified_sources, [])
		self.assertEqual(sorted(uids(listed.candidate_sources)), sorted([CT, KNEE_CT]))

	def test_segmentation_list_narrows_in_another_study(self):
		'''	The instance list of a segmentation series of another study narrows the ancestry as it does
			in the model's study: only the segmentation instances listed are followed, in either order
			of the stored instances, and an instance which is not available is not replaced by a sibling
		'''
		in_other = lambda instances: [dict(_i, StudyInstanceUID=OTHER_STUDY) for _i in instances]
		seg_a, seg_b = in_other([seg_instance(1, SEGS, CT), seg_instance(2, SEGS, KNEE_CT)])
		source = [{'SeriesInstanceUID': SEGS, 'StudyInstanceUID': OTHER_STUDY}]
		other_list = lambda *ns: [{'StudyInstanceUID': OTHER_STUDY, 'ReferencedSeriesSequence': [{'SeriesInstanceUID': SEGS,
			'ReferencedInstanceSequence': [{'ReferencedSOPInstanceUID': '%s.%s' % (SEGS, _n)} for _n in ns]}]}]
		evidence = lambda store, *ns: dcm_m3d_model_evidence(derived_model(SourceInstanceSequence=source,
			ReferencedSeriesSequence=None, StudiesContainingOtherReferencedInstancesSequence=other_list(*ns)), store=store)

		for segs in ([seg_a, seg_b], [seg_b, seg_a]):
			store = store_of({CT: in_other(image_instances(CT)), KNEE_CT: in_other(image_instances(KNEE_CT)), SEGS: segs}, study=OTHER_STUDY)
			self.assertEqual(uids(evidence(store, 2).verified_sources), [KNEE_CT])
			self.assertEqual(uids(evidence(store, 1).verified_sources), [CT])
			self.assertEqual(sorted(uids(evidence(store, 1, 2).verified_sources)), sorted([CT, KNEE_CT]))
			self.assertEqual(sorted(uids(evidence(store, 2, 1).verified_sources)), sorted([CT, KNEE_CT]))

			# The hip landmarks are not declared for a model whose list names the knee segmentation only
			_model = M3DModel.from_headers(derived_model(SourceInstanceSequence=source, ReferencedSeriesSequence=None,
				StudiesContainingOtherReferencedInstancesSequence=other_list(2)), store=store)
			hip = m3d_landmark_assessment(_model, landmark_set(source_series=CT), document((CT,)), store)
			knee = m3d_landmark_assessment(_model, landmark_set(source_series=KNEE_CT), document((KNEE_CT,)), store)
			self.assertNotEqual(hip.alignment, M3D_ALIGNMENT_DECLARED)
			self.assertEqual((knee.alignment, knee.offered, knee.inferred), (M3D_ALIGNMENT_DECLARED, True, False))

		# The instance named is not available: neither scan is verified through its sibling
		for segs in ([seg_a], [seg_b], [seg_a, seg_b]):
			store = store_of({CT: in_other(image_instances(CT)), KNEE_CT: in_other(image_instances(KNEE_CT)), SEGS: segs}, study=OTHER_STUDY)
			self.assertEqual(evidence(store, 3).verified_sources, [])
		store = store_of({CT: in_other(image_instances(CT)), KNEE_CT: in_other(image_instances(KNEE_CT)), SEGS: [seg_a]}, study=OTHER_STUDY)
		self.assertEqual(evidence(store, 2).verified_sources, [])
		self.assertEqual(uids(evidence(store, 1, 2).verified_sources), [CT])


class M3DLandmarkDirectTest(unittest.TestCase):
	'''	A set whose Source-Series is the model's own series; a document's reference to the series relates no set
	'''
	def test_direct(self):
		result = assess(io_model(ReferencedSeriesSequence=None), entry=(landmark_set(source_series=M3D_SERIES), document((M3D_SERIES,))))
		self.assertEqual((result.alignment, result.offered, result.inferred), (M3D_ALIGNMENT_DIRECT, True, False))

	def test_direct_without_model_frame(self):
		result = assess(io_model(FrameOfReferenceUID=None, ReferencedSeriesSequence=None),
			entry=(landmark_set(source_series=M3D_SERIES), document((M3D_SERIES,))))
		self.assertEqual((result.alignment, result.offered, result.inferred), (M3D_ALIGNMENT_ASSUMED, True, True))

	def test_direct_in_other_frame(self):
		result = assess(io_model(FrameOfReferenceUID=OTHER_FRAME), entry=(landmark_set(source_series=M3D_SERIES), document()))
		self.assertEqual((result.alignment, result.offered), (M3D_ALIGNMENT_CONFLICTING, False))

	def test_mixed_sets_of_one_document(self):
		'''	A document listing CT1, CT2 and the M3D series: each set is decided on its own frame and source
		'''
		headers = derived_model(**source_of(CT))
		_document = document((CT, KNEE_CT, M3D_SERIES))
		store = both_scans()
		rows = {
			'A': landmark_set(source_series=CT, frame=FRAME),
			'B': landmark_set(source_series=CT, frame=OTHER_FRAME),
			'C': landmark_set(source_series=KNEE_CT, frame=OTHER_FRAME),
			'E': landmark_set(source_series=M3D_SERIES, frame=FRAME),
		}
		results = dict((_k, assess(headers, store=store, entry=(_s, _document))) for _k, _s in rows.items())
		self.assertEqual(dict((_k, (_r.alignment, _r.offered)) for _k, _r in results.items()), {
			'A': (M3D_ALIGNMENT_DECLARED, True),
			'B': (M3D_ALIGNMENT_CONFLICTING, False),
			'C': (M3D_ALIGNMENT_UNPLACEABLE, False),
			'E': (M3D_ALIGNMENT_DIRECT, True),
		})


class M3DLandmarkSeriesTest(unittest.TestCase):
	'''	One result per set over the models of a series. The scene has the shape of a two-scan study: a hip CT
		and a knee CT in one frame, a combined femur and a hemipelvis in one series, a distal femur in another,
		and three sets of one document.
	'''
	def setUp(self):
		self.store = both_scans()
		self.document = document((CT, KNEE_CT))
		self.entries = [
			(landmark_set(source_series=CT, name='Proximal femur'), self.document),
			(landmark_set(source_series=CT, name='Pelvis'), self.document),
			(landmark_set(source_series=KNEE_CT, name='Distal femur'), self.document),
		]

	def models(self, *headers):
		return [M3DModel.from_headers(_h, store=self.store) for _h in headers]

	def by_series(self, *series):
		return derived_model(SourceInstanceSequence=[{'SeriesInstanceUID': _uid} for _uid in series], ReferencedSeriesSequence=None)

	def test_combined_series_all_declared(self):
		matches = m3d_series_landmark_matches(self.models(self.by_series(CT, KNEE_CT), self.by_series(CT)), self.entries, self.store)
		self.assertEqual([(_m.alignment, _m.offered, _m.inferred) for _m in matches], [(M3D_ALIGNMENT_DECLARED, True, False)] * 3)

	def test_knee_series_declared_and_frame_only(self):
		matches = m3d_series_landmark_matches(self.models(self.by_series(KNEE_CT)), self.entries, self.store)
		self.assertEqual([(_m.alignment, _m.inferred) for _m in matches], [
			(M3D_ALIGNMENT_FRAME_ONLY, True), (M3D_ALIGNMENT_FRAME_ONLY, True), (M3D_ALIGNMENT_DECLARED, False)])

	def test_strongest_result_wins(self):
		frame_only = derived_model(SourceInstanceSequence=None, ReferencedSeriesSequence=None)
		declared = self.by_series(CT)
		models = self.models(frame_only, declared)
		match = m3d_series_landmark_matches(models, self.entries[:1], self.store)[0]
		self.assertEqual((match.alignment, match.inferred, match.model_key), (M3D_ALIGNMENT_DECLARED, False, models[1].key))
		self.assertEqual([_a.alignment for _a in match.assessments], [M3D_ALIGNMENT_FRAME_ONLY, M3D_ALIGNMENT_DECLARED])

	def test_set_no_model_makes_eligible(self):
		matches = m3d_series_landmark_matches(self.models(derived_model(FrameOfReferenceUID=OTHER_FRAME)), self.entries[:1], self.store)
		self.assertEqual((matches[0].offered, matches[0].model_key), (False, None))
		self.assertIn(ML.M3D_REASON_CONFLICTING, matches[0].reasons)


class M3DLandmarkDocumentTest(unittest.TestCase):
	'''	The document a set is read from, and a set without a Source-Series
	'''
	def test_document_evidence(self):
		headers = {'StudyInstanceUID': STUDY, 'SeriesInstanceUID': SR_SERIES, 'SOPInstanceUID': '2.25.4000.1',
			'CurrentRequestedProcedureEvidenceSequence': [{'StudyInstanceUID': STUDY, 'ReferencedSeriesSequence': [
				{'SeriesInstanceUID': CT}, {'SeriesInstanceUID': KNEE_CT}]}],
			'PertinentOtherEvidenceSequence': [{'StudyInstanceUID': STUDY, 'ReferencedSeriesSequence': [
				{'SeriesInstanceUID': CT}, {'SeriesInstanceUID': M3D_SERIES}]}]}
		self.assertEqual(dcm_landmark_document(headers), LandmarkDocument(STUDY, SR_SERIES, '2.25.4000.1', (CT, KNEE_CT, M3D_SERIES),
			((STUDY, CT), (STUDY, KNEE_CT), (STUDY, M3D_SERIES))))
		# A document built without the pairs takes its evidence to be of its own study
		self.assertEqual(document((CT, KNEE_CT)).evidence, ((STUDY, CT), (STUDY, KNEE_CT)))

	def test_source_from_evidence_frame(self):
		store = store_of({CT: image_instances(CT), '2.25.3999': image_instances('2.25.3999', frame=OTHER_FRAME)})
		_set = landmark_set(source_series=None)
		self.assertEqual(landmark_set_source(_set, document((CT, '2.25.3999', SR_SERIES)), store), ([CT], ML.LANDMARK_SOURCE_EVIDENCE_FRAME))
		self.assertEqual(landmark_set_source(landmark_set(), document(), store), ([CT], ML.LANDMARK_SOURCE_SERIES))
		self.assertEqual(landmark_set_source(_set, document(('2.25.3999',)), store), ([], None))
		# Declared through the evidence frame
		self.assertEqual(assess(derived_model(), store=store, entry=(_set, document((CT, SR_SERIES)))).alignment, M3D_ALIGNMENT_DECLARED)

	def test_source_from_evidence_of_another_study(self):
		'''	Evidence which lies in another study than the document is looked up in that study, from
			either evidence sequence. A series of another frame stays excluded.
		'''
		_set = landmark_set(source_series=None)
		model_of_knee = derived_model(SourceInstanceSequence=[{'SeriesInstanceUID': KNEE_CT, 'StudyInstanceUID': OTHER_STUDY}],
			ReferencedSeriesSequence=None)
		for keyword in ('CurrentRequestedProcedureEvidenceSequence', 'PertinentOtherEvidenceSequence'):
			sr = lambda study: dcm_landmark_document({'StudyInstanceUID': STUDY, 'SeriesInstanceUID': SR_SERIES,
				'SOPInstanceUID': '2.25.4000.1', keyword: [{'StudyInstanceUID': study, 'ReferencedSeriesSequence': [{'SeriesInstanceUID': KNEE_CT}]}]})

			# The same evidence in the document's study and in another one: the same source and alignment
			for study in (STUDY, OTHER_STUDY):
				store = store_of({KNEE_CT: image_instances(KNEE_CT, study=study)}, study=study)
				self.assertEqual(sr(study).evidence, ((study, KNEE_CT),))
				self.assertEqual(landmark_set_source(_set, sr(study), store), ([KNEE_CT], ML.LANDMARK_SOURCE_EVIDENCE_FRAME))
				headers = model_of_knee if study == OTHER_STUDY else derived_model(**source_of(KNEE_CT))
				result = assess(headers, store=store, entry=(_set, sr(study)))
				self.assertEqual((result.alignment, result.offered, result.inferred), (M3D_ALIGNMENT_DECLARED, True, False))

			# The evidence names the other study, and the series held under the document's study does not stand in
			store = store_of({KNEE_CT: image_instances(KNEE_CT)})
			self.assertEqual(landmark_set_source(_set, sr(OTHER_STUDY), store), ([], None))

			# A series of another frame in the other study stays excluded
			store = store_of({KNEE_CT: image_instances(KNEE_CT, frame=OTHER_FRAME, study=OTHER_STUDY)}, study=OTHER_STUDY)
			self.assertEqual(landmark_set_source(_set, sr(OTHER_STUDY), store), ([], None))
			self.assertNotEqual(assess(model_of_knee, store=store, entry=(_set, sr(OTHER_STUDY))).alignment, M3D_ALIGNMENT_DECLARED)


if __name__ == '__main__':
	unittest.main()
