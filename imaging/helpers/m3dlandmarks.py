'''	Landmark sets that belong to medical 3D (M3D) models.

	A landmark set (Sonador-SR) is a named group of points stored in a DICOM-SR document. A patient-domain
	set lies in a Frame of Reference, in millimetres, and usually names the imaging series it was placed on
	(its Source-Series). An M3D model is a mesh encapsulated in DICOM. It may declare its own Frame of
	Reference and units, and it records the imaging it was derived from: a Source Instance Sequence
	(0042,0013) names its sources, and a Referenced Series Sequence (0008,1115) lists further references.
	No header of either object says which landmark sets belong to which model, so the relation is inferred
	from lineage and frames.

	The rules are those of the Sonador Viewer, which decides for each model instance and each set whether
	the set is drawn on the model:

	*	Evidence. A Source Instance Sequence item is derivation evidence; by a Sonador convention an item
		may name a whole series instead of an instance. A Referenced Series Sequence item is a candidate,
		unless the model's producer has a recognised contract that says its references name the source
		imaging. A segmentation or an earlier model among the sources is followed to the imaging it
		references, each source at the weaker of the two links. The lineage rests on the derivation and
		contract sources when there are any, else on the candidates.
	*	Alignment of a model and a set, from the model's own Frame of Reference UID, the set's frame and
		whether the lineage names the set's source imaging: declared, candidate, frame-only, assumed,
		conflicting or unplaceable. A frame the model does not declare in its own headers is never
		taken as its frame.
	*	Exclusions that need no geometry: a set without a patient frame, an unresolved conflict between
		strong and weak evidence, a source item that rejects the set's imaging, weaker references that
		name other imaging, sources in more than one frame, and invalid or conflicting units.

	The Viewer then checks the model's bounds against the source volumes. That check needs pixel geometry
	and is not run here. A set is therefore offered under the alignments the Viewer can draw, and marked
	as inferred when the Viewer would draw it only after the check: candidate, frame-only and assumed
	alignments, and a declared alignment without a declared unit (millimetres are assumed). One relation
	is added to the Viewer's: a set whose Source-Series is the model's own series belongs to that model by
	the set's own statement (direct).

	Headers are pydicom datasets or dictionaries of tags keyed by DICOM keyword (the simplified tags of
	an Orthanc instance), read through `sonador.imaging.helpers.headers`. Nothing is fetched: the caller
	provides the headers of the series a model references in a `DcmSeriesHeaders` index, each series under
	the study it belongs to.

	What the index must hold depends on what is asked of it. One instance header of a series gives its
	modality and its Frame of Reference. A source item that names an instance by its SOP Instance UID
	resolves to a series only when the header of that instance is in the index, or when the reference lists
	of the model name it. A segmentation or an earlier model is followed through the headers of the
	instances the model names: an instance which is not in the index is not replaced by another of its
	series. A conflict of frames between a model and a set is found from their own two frames, whether or
	not any source imaging is known.

	@class DcmSeriesHeaders: instance headers of the series of one or more studies
	@class M3DModelEvidence: lineage, frame, producer and units of one model instance
	@class LandmarkDocument: identity and evidence of the SR document that holds a set
	@class M3DLandmarkAssessment: the result for one model and one set
	@class M3DLandmarkMatch: the result for one set over the models of a series
	@fn dcm_m3d_model_evidence: read the evidence of a model instance
	@fn dcm_m3d_model_units: read the unit a model declares
	@fn dcm_landmark_document: read the identity and evidence series of an SR document
	@fn landmark_set_source: the imaging a set was placed on
	@fn m3d_landmark_assessment: classify one set against one model
	@fn m3d_series_landmark_matches: classify sets against the models of a series, one result per set

	The Viewer's rules are documented with oak-tree/medical-imaging/ohif-viewers!148.
'''
from collections import OrderedDict, namedtuple

from ...apisettings import DCM_MODALITY_SEG
from ...apisettings.m3d import M3D_INTERMEDIATE_MODALITIES, M3D_DERIVED_MODALITIES, \
	M3D_EVIDENCE_DERIVATION, M3D_EVIDENCE_CONTRACT, M3D_EVIDENCE_CANDIDATE, M3D_EVIDENCE_STRENGTHS, \
	M3D_EVIDENCE_PATH_SOURCE_INSTANCE, M3D_EVIDENCE_PATH_SOURCE_SERIES, M3D_EVIDENCE_PATH_COMMON_INSTANCE, \
	M3D_EVIDENCE_PATH_REFERENCED_SERIES, M3D_EVIDENCE_PATH_OTHER_STUDY, M3D_EVIDENCE_PATH_SEG_ANCESTRY, \
	M3D_EVIDENCE_PATH_MODEL_ANCESTRY, M3D_ALIGNMENT_DECLARED, M3D_ALIGNMENT_DIRECT, M3D_ALIGNMENT_CANDIDATE, \
	M3D_ALIGNMENT_FRAME_ONLY, M3D_ALIGNMENT_ASSUMED, M3D_ALIGNMENT_CONFLICTING, M3D_ALIGNMENT_UNPLACEABLE, \
	M3D_ALIGNMENTS_OFFERED, M3D_LANDMARK_UNIT_MM, M3D_UNITS_MISSING, M3D_UNITS_INVALID, M3D_UNITS_CONFLICTING, \
	M3D_UNIT_CODING_SCHEME
from .headers import dcm_header_value, dcm_header_uid


# Depth to which segmentations and earlier models are followed
M3D_MAX_ANCESTRY = 3

# Unresolved references
M3D_UNRESOLVED_SOURCE_INSTANCE = 'source-instance-not-found'
M3D_UNRESOLVED_SOURCE_SERIES_MISMATCH = 'source-series-mismatch'
M3D_UNRESOLVED_INTERMEDIATE = 'intermediate-not-loaded'
M3D_UNRESOLVED_ANCESTRY_DEPTH = 'ancestry-too-deep'
M3D_UNRESOLVED_ANCESTRY = 'ancestry-not-resolved'

# Where the source imaging of a set comes from
LANDMARK_SOURCE_SERIES = 'source-series'
LANDMARK_SOURCE_EVIDENCE_FRAME = 'evidence-frame'

# Reasons given with a result
M3D_REASON_NO_PATIENT_FRAME = 'The landmark set has no patient Frame of Reference'
M3D_REASON_ASSUMED = 'Alignment assumed from source imaging'
M3D_REASON_FRAME_ONLY = 'Frame of Reference matches; no source association'
M3D_REASON_DIRECT = "The landmark set names the model's series as its source"
M3D_REASON_DIRECT_NO_FRAME = "The landmark set names the model's series as its source; the model declares no Frame of Reference"
M3D_REASON_CONFLICTING = 'Frame of Reference differs from the source imaging'
M3D_REASON_AMBIGUOUS = "The model's source references are in different frames of reference"
M3D_REASON_DISAGREEMENT = "The model's references disagree: weaker references name other imaging than its source"
M3D_REASON_UNRESOLVED_CONFLICT = 'Only weaker references name the source imaging of these landmarks, and stronger evidence names other imaging'
M3D_REASON_REJECTED_SOURCE = "The model's source item lists this imaging beside an instance of other imaging"
M3D_REASON_NO_SOURCE = 'The model declares no Frame of Reference and names no source imaging of these landmarks'
M3D_REASON_OTHER_FRAME = 'The model is in another Frame of Reference and names no source imaging of these landmarks'
M3D_REASON_UNITS_INVALID = 'The model declares a unit that cannot be read'
M3D_REASON_UNITS_CONFLICTING = 'The model declares conflicting units'
M3D_REASON_UNITS_ASSUMED = 'units not declared, millimetres assumed'
M3D_REASON_NO_MODEL = 'No model of the series makes the landmark set eligible'


def _items(value):
	'''	A header value as a list: a sequence as its items, a single value as a one-item list, nothing as []

		@input value: header value
		@returns list
	'''
	if value is None:
		return []
	if isinstance(value, (list, tuple)):
		return list(value)
	if hasattr(value, '__iter__') and not isinstance(value, (str, bytes, dict)) and not hasattr(value, 'get'):
		return list(value)
	return [value]


def _text(value):
	'''	A header value as stripped text; a multi-valued header joined with backslashes

		@input value: header value
		@returns str: empty for a missing value
	'''
	if value is None:
		return ''
	if isinstance(value, (list, tuple)) or (hasattr(value, '__iter__') and not isinstance(value, (str, bytes))):
		return '\\'.join(str(_v) for _v in value).strip()
	return str(value).strip()


def _stronger(a, b):
	return a if M3D_EVIDENCE_STRENGTHS.index(a) <= M3D_EVIDENCE_STRENGTHS.index(b) else b


def _weaker(a, b):
	return a if M3D_EVIDENCE_STRENGTHS.index(a) >= M3D_EVIDENCE_STRENGTHS.index(b) else b


def _verified(strength):
	return strength in (M3D_EVIDENCE_DERIVATION, M3D_EVIDENCE_CONTRACT)


class DcmSeriesHeaders(object):
	'''	Instance headers of the series of one or more studies, the information the classification reads
		about the series a model or a document references: the modality and Frame of Reference of an image
		series, and every instance of a segmentation or an earlier model, which are followed to the imaging
		they reference. One instance of an image series is enough to give its modality and its Frame of
		Reference. To resolve a source item that names another instance of the series, the header of that
		instance is needed as well, unless the reference lists of the model name it.
	'''
	def __init__(self, series=None):
		'''	@input series (Mapping, default=None): `{(study_uid, series_uid): [headers, ...]}`
		'''
		self._series = OrderedDict()
		for (study_uid, series_uid), instances in (series or {}).items():
			self.add(study_uid, series_uid, instances)

	def add(self, study_uid, series_uid, instances):
		'''	Add the instance headers of a series, after those already held

			@input study_uid (str): Study Instance UID
			@input series_uid (str): Series Instance UID
			@input instances (iterable of pydicom.dataset.Dataset or Mapping): instance headers
			@returns None
		'''
		self._series.setdefault((study_uid, series_uid), []).extend(instances or [])

	def instances(self, study_uid, series_uid):
		'''	Instance headers of a series

			@input study_uid (str): Study Instance UID
			@input series_uid (str): Series Instance UID
			@returns list of headers, or None when the series is not held
		'''
		if not series_uid:
			return None
		return self._series.get((study_uid, series_uid))

	def study_series(self, study_uid):
		'''	The series of a study

			@input study_uid (str): Study Instance UID
			@returns list of (series_uid, list of headers) tuples
		'''
		return [(_series_uid, _instances) for (_study_uid, _series_uid), _instances in self._series.items()
			if _study_uid == study_uid]

	def facts(self, study_uid, series_uid):
		'''	Modality and Frame of Reference of a series, from its first instance that names each

			@input study_uid (str): Study Instance UID
			@input series_uid (str): Series Instance UID
			@returns tuple: (modality or None, frame_of_reference_uid or None)
		'''
		instances = self.instances(study_uid, series_uid) or []
		modality = next((_text(dcm_header_value(_i, 'Modality')) for _i in instances
			if _text(dcm_header_value(_i, 'Modality'))), None)
		frame = next((dcm_header_uid(_i, 'FrameOfReferenceUID') for _i in instances
			if dcm_header_uid(_i, 'FrameOfReferenceUID')), None)
		return modality, frame


def dcm_m3d_producer(headers, producer_contracts=()):
	'''	The producer of an instance and the contract it is recognised by

		@input headers (pydicom.dataset.Dataset or Mapping): instance headers
		@input producer_contracts (iterable of dict, default=()): recognised producers, each
			`{'manufacturer', 'model_name' (optional), 'software_versions' (optional callable), 'units' (optional
			UCUM code), 'series_references_are_sources' (optional bool)}`
		@returns dict: `{'manufacturer', 'model_name', 'software_versions', 'contract'}`, the contract None when
			no contract matches
	'''
	producer = {
		'manufacturer': _text(dcm_header_value(headers, 'Manufacturer')) or None,
		'model_name': _text(dcm_header_value(headers, 'ManufacturerModelName')) or None,
		'software_versions': _text(dcm_header_value(headers, 'SoftwareVersions')) or None,
	}
	contract = None
	if producer['manufacturer']:
		for _c in producer_contracts or ():
			if _c.get('manufacturer') != producer['manufacturer']:
				continue
			if _c.get('model_name') and _c.get('model_name') != producer['model_name']:
				continue
			if callable(_c.get('software_versions')) and not _c['software_versions'](producer['software_versions']):
				continue
			contract = _c
			break

	producer['contract'] = contract
	return producer


def _series_of_instance(sop_instance_uid, headers, store, study_uid, source_study_uid=None):
	'''	The series a SOP instance belongs to: from the index, searched in the study a source item names and
		then in the model's, else from the instance lists of the model's own references

		@returns tuple (study_uid, series_uid) or None
	'''
	source_study_uid = source_study_uid or study_uid
	studies = [source_study_uid, study_uid] if source_study_uid != study_uid else [study_uid]
	if store is not None:
		for _study in studies:
			for _series_uid, _instances in store.study_series(_study):
				if any(dcm_header_uid(_i, 'SOPInstanceUID') == sop_instance_uid for _i in _instances):
					return _study, _series_uid

	listed = [(study_uid, _item) for _item in _items(dcm_header_value(headers, 'ReferencedSeriesSequence'))]
	for _study in _items(dcm_header_value(headers, 'StudiesContainingOtherReferencedInstancesSequence')):
		listed.extend((dcm_header_uid(_study, 'StudyInstanceUID'), _item)
			for _item in _items(dcm_header_value(_study, 'ReferencedSeriesSequence')))
	for _study, _item in listed:
		_series_uid = dcm_header_uid(_item, 'SeriesInstanceUID')
		if _series_uid and any(dcm_header_uid(_i, 'ReferencedSOPInstanceUID') == sop_instance_uid
				for _i in _items(dcm_header_value(_item, 'ReferencedInstanceSequence'))):
			return _study, _series_uid

	return None


def dcm_m3d_model_references(headers, study_uid=None, store=None, contract=None):
	'''	The references an instance makes, in the order of its headers: the Source Instance Sequence, the
		Referenced Series Sequence, then the series of other studies.

		@input headers (pydicom.dataset.Dataset or Mapping): instance headers
		@input study_uid (str, default=the instance's Study Instance UID): the instance's study
		@input store (DcmSeriesHeaders, default=None): headers of the series the instance references
		@input contract (dict, default=None): recognised producer contract of the instance
		@returns list of dict: `{'study_uid', 'series_uid', 'sop_instance_uid' (optional), 'sop_instance_uids'
			(optional, an instance list), 'path', 'strength', 'unresolved' (optional), 'used_series_uid' (optional)}`
	'''
	study_uid = study_uid or dcm_header_uid(headers, 'StudyInstanceUID')
	references = []
	series_strength = M3D_EVIDENCE_CONTRACT if contract and contract.get('series_references_are_sources') \
		else M3D_EVIDENCE_CANDIDATE

	for _item in _items(dcm_header_value(headers, 'SourceInstanceSequence')):
		uid = dcm_header_uid(_item, 'ReferencedSOPInstanceUID')
		# Sonador convention: an item may name a whole source series (and its study when another)
		series_uid = dcm_header_uid(_item, 'SeriesInstanceUID')
		item_study = dcm_header_uid(_item, 'StudyInstanceUID') or study_uid
		if not uid and not series_uid:
			continue

		found = _series_of_instance(uid, headers, store, study_uid, item_study) if uid else None
		if found:
			references.append({'study_uid': found[0], 'series_uid': found[1], 'sop_instance_uid': uid,
				'path': M3D_EVIDENCE_PATH_SOURCE_INSTANCE, 'strength': M3D_EVIDENCE_DERIVATION})
			if series_uid and series_uid != found[1]:
				references.append({'study_uid': item_study, 'series_uid': series_uid, 'sop_instance_uid': uid,
					'path': M3D_EVIDENCE_PATH_SOURCE_SERIES, 'unresolved': M3D_UNRESOLVED_SOURCE_SERIES_MISMATCH,
					'used_series_uid': found[1]})
			continue

		if series_uid:
			reference = {'study_uid': item_study, 'series_uid': series_uid, 'path': M3D_EVIDENCE_PATH_SOURCE_SERIES,
				'strength': M3D_EVIDENCE_DERIVATION}
			if uid:
				reference['sop_instance_uid'] = uid
			references.append(reference)
			continue

		references.append({'study_uid': study_uid, 'series_uid': None, 'sop_instance_uid': uid,
			'path': M3D_EVIDENCE_PATH_SOURCE_INSTANCE, 'strength': M3D_EVIDENCE_DERIVATION,
			'unresolved': M3D_UNRESOLVED_SOURCE_INSTANCE})

	for _item in _items(dcm_header_value(headers, 'ReferencedSeriesSequence')):
		series_uid = dcm_header_uid(_item, 'SeriesInstanceUID')
		if not series_uid:
			continue
		listed = [dcm_header_uid(_i, 'ReferencedSOPInstanceUID')
			for _i in _items(dcm_header_value(_item, 'ReferencedInstanceSequence'))]
		listed = [_uid for _uid in listed if _uid]
		reference = {'study_uid': study_uid, 'series_uid': series_uid,
			'path': M3D_EVIDENCE_PATH_COMMON_INSTANCE if listed else M3D_EVIDENCE_PATH_REFERENCED_SERIES,
			'strength': series_strength}
		if listed:
			reference['sop_instance_uids'] = listed
		references.append(reference)

	for _study in _items(dcm_header_value(headers, 'StudiesContainingOtherReferencedInstancesSequence')):
		for _item in _items(dcm_header_value(_study, 'ReferencedSeriesSequence')):
			series_uid = dcm_header_uid(_item, 'SeriesInstanceUID')
			if not series_uid:
				continue
			# The instances the item lists are kept, as for a series of the model's own study: they say
			# which instances of the series the model names, and so which of them to follow
			listed = [dcm_header_uid(_i, 'ReferencedSOPInstanceUID')
				for _i in _items(dcm_header_value(_item, 'ReferencedInstanceSequence'))]
			listed = [_uid for _uid in listed if _uid]
			reference = {'study_uid': dcm_header_uid(_study, 'StudyInstanceUID'), 'series_uid': series_uid,
				'path': M3D_EVIDENCE_PATH_OTHER_STUDY, 'strength': M3D_EVIDENCE_CANDIDATE}
			if listed:
				reference['sop_instance_uids'] = listed
			references.append(reference)

	return references


def _exactly_named(references):
	'''	The instances of each series that resolved references name exactly

		@returns dict: `{series_uid: set of SOP Instance UIDs}`
	'''
	named = {}
	for _ref in references:
		if _ref.get('unresolved') or not _ref.get('series_uid'):
			continue
		uids = [_ref['sop_instance_uid']] if _ref.get('sop_instance_uid') else _ref.get('sop_instance_uids') or []
		if uids:
			named.setdefault(_ref['series_uid'], set()).update(uids)
	return named


def _intermediates_of(reference, instances, exactly_named):
	'''	The intermediate instances a reference names: the exact instance of a source item, those an instance
		list names, else every instance of the series (only those exact references name, when there are any)

		@returns tuple: (list of headers found, list of SOP Instance UIDs missing)
	'''
	instances = [_i for _i in instances or [] if _i is not None]
	by_uid = OrderedDict((dcm_header_uid(_i, 'SOPInstanceUID'), _i) for _i in instances)
	named = [reference['sop_instance_uid']] if reference.get('sop_instance_uid') else reference.get('sop_instance_uids')
	if named:
		return [by_uid[_uid] for _uid in named if _uid in by_uid], [_uid for _uid in named if _uid not in by_uid]

	exact = exactly_named.get(reference['series_uid'])
	if exact:
		return [by_uid[_uid] for _uid in by_uid if _uid in exact], []

	return instances, []


def _distinct_unresolved(items):
	keyed = OrderedDict()
	for _item in items:
		keyed.setdefault((_item.get('unresolved'), _item.get('study_uid'), _item.get('series_uid'),
			_item.get('sop_instance_uid')), _item)
	return list(keyed.values())


def _sources_of(references, store, depth=0, producer_contracts=()):
	'''	The image series a model was made from: its resolved references, a segmentation or an earlier model
		followed to the imaging it references

		@returns tuple: (list of source dicts, list of unresolved reference dicts)
	'''
	sources = OrderedDict()
	unresolved = []

	def keep(source):
		known = sources.get(source['series_uid'])
		if known is None:
			_source = dict(source)
			_source['paths'] = [source['path']]
			sources[source['series_uid']] = _source
			return
		known['strength'] = _stronger(known['strength'], source['strength'])
		if source['path'] not in known['paths']:
			known['paths'].append(source['path'])

	exactly_named = _exactly_named(references)
	for _ref in references:
		if _ref.get('unresolved') or not _ref.get('series_uid'):
			unresolved.append(_ref)
			continue

		instances = store.instances(_ref['study_uid'], _ref['series_uid']) if store is not None else None
		modality, frame = store.facts(_ref['study_uid'], _ref['series_uid']) if store is not None else (None, None)
		if modality not in M3D_INTERMEDIATE_MODALITIES:
			if not (modality and modality in M3D_DERIVED_MODALITIES):
				_source = dict(_ref)
				_source.update(modality=modality, frame_of_reference_uid=frame)
				keep(_source)
			continue

		found, missing = _intermediates_of(_ref, instances, exactly_named)
		for _uid in missing:
			_item = dict(_ref)
			_item.update(sop_instance_uid=_uid, unresolved=M3D_UNRESOLVED_INTERMEDIATE)
			unresolved.append(_item)
		if depth >= M3D_MAX_ANCESTRY:
			for _instance in found:
				_item = dict(_ref)
				_item.update(sop_instance_uid=dcm_header_uid(_instance, 'SOPInstanceUID'), unresolved=M3D_UNRESOLVED_ANCESTRY_DEPTH)
				unresolved.append(_item)
			continue

		for _instance in found:
			if modality == DCM_MODALITY_SEG:
				# A segmentation's references name its source images: its imaging takes the strength of the link to it
				upstream_refs = dcm_m3d_model_references(_instance, study_uid=_ref['study_uid'], store=store,
					contract={'series_references_are_sources': True})
				for _up in upstream_refs:
					if 'strength' in _up:
						_up['strength'] = _ref['strength']
				up_sources, up_unresolved = _sources_of(upstream_refs, store, depth + 1, producer_contracts)
				path = M3D_EVIDENCE_PATH_SEG_ANCESTRY
			else:
				parent = dcm_m3d_model_evidence(_instance, store=store, study_uid=_ref['study_uid'],
					producer_contracts=producer_contracts, depth=depth + 1)
				up_sources = []
				for _source in parent.verified_sources + parent.candidate_sources:
					_source = dict(_source)
					_source['strength'] = _weaker(_ref['strength'], _source['strength'])
					up_sources.append(_source)
				up_unresolved = parent.unresolved
				path = M3D_EVIDENCE_PATH_MODEL_ANCESTRY

			instance_uid = dcm_header_uid(_instance, 'SOPInstanceUID')
			if not up_sources:
				_item = dict(_ref)
				_item.update(sop_instance_uid=instance_uid, unresolved=M3D_UNRESOLVED_ANCESTRY)
				unresolved.append(_item)
			for _source in up_sources:
				_source = dict(_source)
				_source.update(path=path, via=instance_uid)
				keep(_source)
			unresolved.extend(up_unresolved)

	result = []
	for _source in sources.values():
		_source['verified'] = _verified(_source['strength'])
		result.append(_source)
	return result, _distinct_unresolved(unresolved)


class M3DModelEvidence(object):
	'''	What one model instance says about where it lies: its own Frame of Reference, its producer, and the
		imaging it was made from.

		@attr sop_instance_uid, series_uid, study_uid (str or None): identity of the instance
		@attr frame_of_reference_uid (str or None): the Frame of Reference UID of the instance's own headers
		@attr producer (dict): `dcm_m3d_producer`
		@attr references (list of dict): `dcm_m3d_model_references`
		@attr verified_sources, candidate_sources (list of dict): image series the evidence names, by strength;
			each `{'study_uid', 'series_uid', 'strength', 'paths', 'modality', 'frame_of_reference_uid', 'verified'}`
		@attr sources (list of dict): the sources the lineage rests on: the verified ones when there are any,
			else the candidates
		@attr unresolved (list of dict): references that could not be followed
		@attr disagreement (list of str): image series only weaker evidence names while stronger evidence names
			others
		@attr ambiguous (bool): the sources lie in more than one Frame of Reference
		@attr source_conflicts (list of dict): source items whose resolved instance lies in another series than
			the one named beside it
	'''
	def __init__(self, sop_instance_uid, series_uid, study_uid, frame_of_reference_uid, producer, references,
			verified_sources, candidate_sources, unresolved):
		self.sop_instance_uid = sop_instance_uid
		self.series_uid = series_uid
		self.study_uid = study_uid
		self.frame_of_reference_uid = frame_of_reference_uid
		self.producer = producer
		self.references = references
		self.verified_sources = verified_sources
		self.candidate_sources = candidate_sources
		self.sources = verified_sources if verified_sources else candidate_sources
		self.unresolved = unresolved
		self.disagreement = [_s['series_uid'] for _s in candidate_sources] if verified_sources else []
		frames = set(_s.get('frame_of_reference_uid') for _s in self.sources if _s.get('frame_of_reference_uid'))
		self.ambiguous = len(frames) > 1
		self.source_conflicts = [_r for _r in references if _r.get('unresolved') == M3D_UNRESOLVED_SOURCE_SERIES_MISMATCH]

	def __repr__(self):
		return '<M3DModelEvidence %s: %s verified, %s candidate>' % (
			self.sop_instance_uid, len(self.verified_sources), len(self.candidate_sources))


def dcm_m3d_model_evidence(headers, store=None, study_uid=None, producer_contracts=(), depth=0):
	'''	Read the evidence of one model instance: its own frame, its producer, its references and the image
		series they lead to. A frame found on a referenced series is never taken as the model's.

		@input headers (pydicom.dataset.Dataset or Mapping): headers of the model instance
		@input store (DcmSeriesHeaders, default=None): headers of the series the model references; without
			it, only Source Instance Sequence items that name a series, or instances the model's own reference
			lists place, are resolved
		@input study_uid (str, default=the instance's Study Instance UID): the model's study
		@input producer_contracts (iterable of dict, default=()): recognised producers (`dcm_m3d_producer`)
		@input depth (int, default=0): ancestry depth, used when an earlier model is followed
		@returns M3DModelEvidence
	'''
	study_uid = study_uid or dcm_header_uid(headers, 'StudyInstanceUID')
	producer = dcm_m3d_producer(headers, producer_contracts)
	references = dcm_m3d_model_references(headers, study_uid=study_uid, store=store, contract=producer['contract'])
	sources, unresolved = _sources_of(references, store, depth=depth, producer_contracts=producer_contracts)
	return M3DModelEvidence(dcm_header_uid(headers, 'SOPInstanceUID'), dcm_header_uid(headers, 'SeriesInstanceUID'),
		study_uid, dcm_header_uid(headers, 'FrameOfReferenceUID'), producer, references,
		[_s for _s in sources if _s['verified']], [_s for _s in sources if not _s['verified']], unresolved)


def dcm_m3d_model_units(headers, producer=None):
	'''	The unit of a model's coordinates, as its Measurement Units Code Sequence declares it, else as a
		recognised producer guarantees it. An invalid code, or items that disagree, never become a known unit.

		@input headers (pydicom.dataset.Dataset or Mapping): headers of the model instance
		@input producer (dict, default=None): `dcm_m3d_producer` of the instance
		@returns dict: `{'unit' (UCUM code or None), 'factor' (millimetres per unit, or None), 'origin' ('declared',
			'producer' or None), 'problem' (M3D_UNITS_MISSING, M3D_UNITS_INVALID, M3D_UNITS_CONFLICTING or None)}`
	'''
	items = _items(dcm_header_value(headers, 'MeasurementUnitsCodeSequence'))
	if items:
		codes = []
		for _item in items:
			scheme = _text(dcm_header_value(_item, 'CodingSchemeDesignator'))
			code = _text(dcm_header_value(_item, 'CodeValue'))
			codes.append(code if code in M3D_LANDMARK_UNIT_MM and (not scheme or scheme == M3D_UNIT_CODING_SCHEME) else None)
		if any(_c is None for _c in codes):
			return {'unit': None, 'factor': None, 'origin': None, 'problem': M3D_UNITS_INVALID}
		if len(set(codes)) > 1:
			return {'unit': None, 'factor': None, 'origin': None, 'problem': M3D_UNITS_CONFLICTING}
		return {'unit': codes[0], 'factor': M3D_LANDMARK_UNIT_MM[codes[0]], 'origin': 'declared', 'problem': None}

	guaranteed = ((producer or {}).get('contract') or {}).get('units')
	if guaranteed in M3D_LANDMARK_UNIT_MM:
		return {'unit': guaranteed, 'factor': M3D_LANDMARK_UNIT_MM[guaranteed], 'origin': 'producer', 'problem': None}

	return {'unit': None, 'factor': None, 'origin': None, 'problem': M3D_UNITS_MISSING}


class M3DModel(namedtuple('M3DModel', ('key', 'series_uid', 'evidence', 'units'))):
	'''	A model instance prepared for classification

		- key (str): identifier of the model in the results, its SOP Instance UID by default
		- series_uid (str or None): Series Instance UID of the model
		- evidence (M3DModelEvidence)
		- units (dict): `dcm_m3d_model_units`
	'''
	__slots__ = ()

	@classmethod
	def from_headers(cls, headers, store=None, study_uid=None, producer_contracts=(), key=None):
		'''	Read a model instance

			@input headers (pydicom.dataset.Dataset or Mapping): headers of the model instance
			@input store (DcmSeriesHeaders, default=None): headers of the series the model references
			@input study_uid (str, default=the instance's Study Instance UID): the model's study
			@input producer_contracts (iterable of dict, default=()): recognised producers
			@input key (str, default=the SOP Instance UID): identifier of the model in the results
			@returns M3DModel
		'''
		evidence = dcm_m3d_model_evidence(headers, store=store, study_uid=study_uid, producer_contracts=producer_contracts)
		return cls(key or evidence.sop_instance_uid, evidence.series_uid, evidence,
			dcm_m3d_model_units(headers, evidence.producer))


class LandmarkDocument(namedtuple('LandmarkDocument', ('study_uid', 'series_uid', 'sop_instance_uid', 'evidence_series_uids',
		'evidence_series'), defaults=((),))):
	'''	The SR document that holds a landmark set

		- study_uid, series_uid, sop_instance_uid (str or None): identity of the document
		- evidence_series_uids (tuple of str): series its Current Requested Procedure Evidence Sequence and
			Pertinent Other Evidence Sequence list, in order, without repeats
		- evidence_series (tuple of (study_uid, series_uid), default=()): the same series with the study each
			evidence item names, which may be another study than the document's. When it is empty the
			series of `evidence_series_uids` are taken to belong to the document's study.
	'''
	__slots__ = ()

	@property
	def evidence(self):
		'''	(study_uid, series_uid) of each evidence series, in order
		'''
		return tuple(self.evidence_series) or tuple((self.study_uid, _uid) for _uid in self.evidence_series_uids)


def dcm_landmark_document(headers):
	'''	Read the identity and the evidence series of an SR document

		@input headers (pydicom.dataset.Dataset or Mapping): headers of the SR instance
		@returns LandmarkDocument
	'''
	study_uid = dcm_header_uid(headers, 'StudyInstanceUID')
	evidence, pairs = OrderedDict(), OrderedDict()
	for _keyword in ('CurrentRequestedProcedureEvidenceSequence', 'PertinentOtherEvidenceSequence'):
		for _study in _items(dcm_header_value(headers, _keyword)):
			# The study an evidence item names: evidence may lie in another study than the document
			_study_uid = dcm_header_uid(_study, 'StudyInstanceUID') or study_uid
			for _series in _items(dcm_header_value(_study, 'ReferencedSeriesSequence')):
				_uid = dcm_header_uid(_series, 'SeriesInstanceUID')
				if _uid:
					evidence[_uid] = True
					pairs[(_study_uid, _uid)] = True

	return LandmarkDocument(study_uid, dcm_header_uid(headers, 'SeriesInstanceUID'),
		dcm_header_uid(headers, 'SOPInstanceUID'), tuple(evidence), tuple(pairs))


def _is_patient(landmark_set):
	'''	Whether a set lies in the patient domain: the `is_patient` of a LandmarkSet, else no image reference
	'''
	is_patient = getattr(landmark_set, 'is_patient', None)
	if is_patient is not None:
		return bool(is_patient)
	return getattr(landmark_set, 'reference', None) is None


def landmark_set_source(landmark_set, document, store=None):
	'''	The imaging a patient-domain set was placed on: its Source-Series when it names one, else the series of
		the document's evidence that hold the set's Frame of Reference. The document's own series never stands
		in: a report is not imaging.

		@input landmark_set (LandmarkSet): the set (`series_uid`, `frame_of_reference_uid`, `is_patient`)
		@input document (LandmarkDocument): the set's document
		@input store (DcmSeriesHeaders, default=None): headers of the document's evidence series, which give
			their frames. A series is looked up under the study its evidence item names.
		@returns tuple: (list of Series Instance UIDs, LANDMARK_SOURCE_SERIES, LANDMARK_SOURCE_EVIDENCE_FRAME or None)
	'''
	if landmark_set is None or not _is_patient(landmark_set):
		return [], None
	if getattr(landmark_set, 'series_uid', None):
		return [landmark_set.series_uid], LANDMARK_SOURCE_SERIES

	frame = getattr(landmark_set, 'frame_of_reference_uid', None)
	if not frame or document is None or store is None:
		return [], None
	# Each evidence series is looked up in the study its evidence item names
	of_frame = OrderedDict((_uid, True) for _study_uid, _uid in document.evidence
		if _uid != document.series_uid and store.facts(_study_uid, _uid)[1] == frame)
	return (list(of_frame), LANDMARK_SOURCE_EVIDENCE_FRAME) if of_frame else ([], None)


class M3DLandmarkAssessment(namedtuple('M3DLandmarkAssessment', ('model_key', 'alignment', 'offered', 'inferred', 'reasons'))):
	'''	The result for one model and one landmark set

		- model_key (str): key of the model
		- alignment (str): one of the M3D_ALIGNMENT_* values
		- offered (bool): the set may be imported with the model
		- inferred (bool): offered on inferred alignment or on assumed units, to be marked as such
		- reasons (tuple of str): why the set is inferred or not offered
	'''
	__slots__ = ()


def _association(evidence, source_series):
	wanted = set(source_series)
	named = lambda items: [_s for _s in items if _s.get('series_uid') in wanted]
	return named(evidence.verified_sources), named(evidence.candidate_sources), named(evidence.source_conflicts)


def _alignment(evidence, frame, strong, weak):
	associated = strong if evidence.verified_sources else weak
	model_frame = evidence.frame_of_reference_uid
	if model_frame and model_frame == frame:
		if strong:
			return M3D_ALIGNMENT_DECLARED
		return M3D_ALIGNMENT_CANDIDATE if associated else M3D_ALIGNMENT_FRAME_ONLY
	if not associated:
		return M3D_ALIGNMENT_UNPLACEABLE
	return M3D_ALIGNMENT_CONFLICTING if model_frame else M3D_ALIGNMENT_ASSUMED


def m3d_landmark_assessment(model, landmark_set, document=None, store=None):
	'''	Classify one landmark set against one model: its alignment, whether it is offered, whether it is
		inferred, and why. The Viewer's classification and its exclusions that need no geometry apply; its
		placement check does not. A set whose Source-Series is the model's own series is related directly,
		by its frame alone; the exclusions about the model's lineage do not apply to it, its units do.

		@input model (M3DModel): the model
		@input landmark_set (LandmarkSet): the set
		@input document (LandmarkDocument, default=None): the set's document, needed for a set without a
			Source-Series
		@input store (DcmSeriesHeaders, default=None): headers of the document's evidence series
		@returns M3DLandmarkAssessment
	'''
	def result(alignment, offered, inferred=False, reasons=()):
		return M3DLandmarkAssessment(model.key, alignment, offered, inferred, tuple(reasons))

	frame = getattr(landmark_set, 'frame_of_reference_uid', None)
	if landmark_set is None or not _is_patient(landmark_set) or not frame:
		return result(M3D_ALIGNMENT_UNPLACEABLE, False, reasons=[M3D_REASON_NO_PATIENT_FRAME])

	evidence = model.evidence
	units = model.units or {}
	unit_problem = units.get('problem')
	model_frame = evidence.frame_of_reference_uid

	# Direct: the set names the model's own series
	if model.series_uid and getattr(landmark_set, 'series_uid', None) == model.series_uid:
		if model_frame and model_frame != frame:
			return result(M3D_ALIGNMENT_CONFLICTING, False, reasons=[M3D_REASON_CONFLICTING])
		alignment = M3D_ALIGNMENT_DIRECT if model_frame else M3D_ALIGNMENT_ASSUMED
		reasons = [M3D_REASON_DIRECT if model_frame else M3D_REASON_DIRECT_NO_FRAME]
		if unit_problem in (M3D_UNITS_INVALID, M3D_UNITS_CONFLICTING):
			return result(alignment, False, reasons=reasons + [M3D_REASON_UNITS_INVALID if unit_problem == M3D_UNITS_INVALID
				else M3D_REASON_UNITS_CONFLICTING])
		if unit_problem == M3D_UNITS_MISSING:
			reasons.append(M3D_REASON_UNITS_ASSUMED)
		inferred = alignment != M3D_ALIGNMENT_DIRECT or unit_problem == M3D_UNITS_MISSING
		return result(alignment, True, inferred, reasons if inferred else ())

	source_series, _evidence = landmark_set_source(landmark_set, document, store)
	strong, weak, rejected = _association(evidence, source_series)
	if evidence.verified_sources and not strong and weak:
		return result(M3D_ALIGNMENT_UNPLACEABLE, False, reasons=[M3D_REASON_UNRESOLVED_CONFLICT])
	if rejected and not strong:
		return result(M3D_ALIGNMENT_UNPLACEABLE, False, reasons=[M3D_REASON_REJECTED_SOURCE])

	alignment = _alignment(evidence, frame, strong, weak)
	if alignment == M3D_ALIGNMENT_UNPLACEABLE:
		return result(alignment, False, reasons=[M3D_REASON_OTHER_FRAME if model_frame else M3D_REASON_NO_SOURCE])

	reasons = []
	if alignment in (M3D_ALIGNMENT_ASSUMED, M3D_ALIGNMENT_CANDIDATE):
		reasons.append(M3D_REASON_ASSUMED)
	elif alignment == M3D_ALIGNMENT_FRAME_ONLY:
		reasons.append(M3D_REASON_FRAME_ONLY)
	elif alignment == M3D_ALIGNMENT_CONFLICTING:
		reasons.append(M3D_REASON_CONFLICTING)
	if evidence.disagreement:
		reasons.append(M3D_REASON_DISAGREEMENT)
	if evidence.ambiguous:
		reasons.append(M3D_REASON_AMBIGUOUS)
	if alignment == M3D_ALIGNMENT_CONFLICTING or evidence.disagreement or evidence.ambiguous:
		return result(alignment, False, reasons=reasons)

	if unit_problem in (M3D_UNITS_INVALID, M3D_UNITS_CONFLICTING):
		return result(alignment, False, reasons=reasons + [M3D_REASON_UNITS_INVALID if unit_problem == M3D_UNITS_INVALID
			else M3D_REASON_UNITS_CONFLICTING])
	if unit_problem == M3D_UNITS_MISSING:
		reasons.append(M3D_REASON_UNITS_ASSUMED)

	inferred = alignment != M3D_ALIGNMENT_DECLARED or unit_problem == M3D_UNITS_MISSING
	return result(alignment, True, inferred, reasons)


class M3DLandmarkMatch(namedtuple('M3DLandmarkMatch', ('landmark_set', 'document', 'alignment', 'offered', 'inferred',
		'reasons', 'model_key', 'assessments'))):
	'''	The result for one landmark set over the models of a series

		- landmark_set (LandmarkSet), document (LandmarkDocument or None): the set and its document
		- alignment, offered, inferred, reasons: of the strongest result over the models when the set is
			offered; when it is not, the alignment of the first model and the reasons of every model
		- model_key (str or None): the model the strongest result is for, None when the set is not offered
		- assessments (tuple of M3DLandmarkAssessment): the result for each model, in the order of the models
	'''
	__slots__ = ()


def _rank(assessment):
	return (M3D_ALIGNMENTS_OFFERED.index(assessment.alignment), assessment.inferred)


def m3d_series_landmark_matches(models, entries, store=None):
	'''	Classify landmark sets against the models of one series: one result per set, with the strongest result
		over the models (declared or direct, then candidate, frame-only, assumed; a result that is not inferred
		before one that is). A set no model makes eligible is returned not offered, with the reasons of each
		model, so that it can be reported.

		@input models (iterable of M3DModel): the models of the series
		@input entries (iterable of tuple): `(LandmarkSet, LandmarkDocument or None)` for each set
		@input store (DcmSeriesHeaders, default=None): headers of the documents' evidence series
		@returns list of M3DLandmarkMatch, in the order of the entries
	'''
	models = list(models)
	matches = []
	for _set, _document in entries:
		assessments = tuple(m3d_landmark_assessment(_model, _set, _document, store) for _model in models)
		offered = sorted((_a for _a in assessments if _a.offered), key=_rank)
		if offered:
			best = offered[0]
			matches.append(M3DLandmarkMatch(_set, _document, best.alignment, True, best.inferred, best.reasons,
				best.model_key, assessments))
			continue

		reasons = []
		for _a in assessments:
			reasons.extend(_r for _r in _a.reasons if _r not in reasons)
		matches.append(M3DLandmarkMatch(_set, _document, assessments[0].alignment if assessments else M3D_ALIGNMENT_UNPLACEABLE,
			False, False, tuple(reasons or [M3D_REASON_NO_MODEL]), None, assessments))

	return matches
