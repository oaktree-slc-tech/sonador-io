'''	Generator of the display hint fixtures: a synthetic image and DICOM-SR documents with display hints on the document,
	on landmark sets and on landmarks, for the Sonador IO tests (`sr_display_hints`) and the Viewer's reader. The encoding
	is the contract of oak-tree/medical-imaging/sonador-client#54.

	Every file is synthetic: no patient, study or imaging identifier of a real case. The documents are written by the
	client's writers with fixed UIDs, dates and times, so the output is reproducible byte for byte with the versions of
	pydicom and highdicom the cases file records; with others, the version values in the documents differ. Content a writer
	does not produce (values outside the registry, repeated items, empty containers) is put into the document after writing,
	item by item; the cases file records it.

	The cases file (`CASES_FILE`) is the expectation both clients test against. It is written from the statements in this
	module (`build_all`), not from what a reader returns:

	- `registry`: the concepts of the containers and hints, and the registered values with their meanings
	- `files`: for each file the hint of the document, of each landmark set and of each landmark. `value` is the text held
	  by the item that is read (None: no item), `states` is `hidden` or None (no statement), and `displayed` is the initial
	  state of a landmark. `conditions` counts the diagnostics about hints that this client reports on read.
	- `series`: for the two pairs of documents of one series, the current document and the initial state of the series.
	  This client does not compute it
	- the command below, the versions of the pydicom and highdicom distributions used and the SHA-256 of each file

	Regenerate (from the directory containing the `sonador` package):

		python -m sonador.ftests.test_sr.display_hints_fixtures [output directory]

	The default output directory is `ftests/test_sr/fixtures/display-hints`.
'''
import hashlib, json, logging, os, sys
from collections import OrderedDict

from pydicom.dataset import Dataset
from pydicom.sequence import Sequence
from pydicom.sr.codedict import codes
from pydicom.uid import generate_uid

from highdicom.sr.templates import Code

from ...apisettings.base import DCMSR_FINDING, Landmark, LandmarkSet, LengthMeasurement
from ...apisettings.display_attrs import DISPLAY_HIDDEN, DISPLAY_HINT_DISPLAY, DISPLAY_HINT_VALUES, DisplayAttributes
from ...apisettings.sr import srcode2dataset, srcontent_is_named
from ...apisettings.sr.seriestag import DCMSR_DISPLAY_ATTRIBUTES, DCMSR_DISPLAY_COLOR, DCMSR_DISPLAY_HINT, DCMSR_DISPLAY_HINTS, \
	DCMSR_DISPLAY_HINT_VALUES
from ...imaging.helpers.sr import SonadorComprehensiveSR3D, SonadorImagingMeasurementReport
from ...imaging.helpers.sr.parse import srdoc_measurement_groups
from . import frames_fixtures as F
from . import timepoints_fixtures as T

FIXTURE_DATE = '2026-1226'
FIXTURES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixtures', 'display-hints')
CASES_FILE = 'sonador-io.display-hint-cases.%s.json' % FIXTURE_DATE
COMMAND = 'python -m sonador.ftests.test_sr.display_hints_fixtures'

COLORS = {'Line': '#00C0FF', 'Text': '#FFFFFF'}
SAGITTAL = ((0.0, 1.0, 0.0), (0.0, 0.0, -1.0))
UNKNOWN_HINT = Code('EXAMPLE-HINT', '99EXAMPLE', 'Hint of another vocabulary')


def _uid(name):
	return generate_uid(entropy_srcs=['sonador-client display hint fixtures', name])


def fixture_name(topic):
	return 'sonador-io.%s.%s.dcm' % (topic, FIXTURE_DATE)


# The synthetic study: the image series and, for the held measurements, a series whose image is not part of the pack
STUDY_UID = _uid('study')
IMAGE_SERIES_UID, IMAGE_SOP_UID, IMAGE_FOR = _uid('image/series'), _uid('image/sop'), _uid('image/frame')
HELD_SERIES_UID, HELD_SOP_UID, HELD_FOR = _uid('held/series'), _uid('held/sop'), _uid('held/frame')


def image_dataset(series_uid=IMAGE_SERIES_UID, sop_uid=IMAGE_SOP_UID, frame_uid=IMAGE_FOR):
	'''	A synthetic MR image of 16 by 16 pixels, in the plane z = 0.

		@returns pydicom.Dataset with file meta information
	'''
	ds = T.image_dataset(series_uid=series_uid, sop_uid=sop_uid)
	ds.StudyInstanceUID, ds.FrameOfReferenceUID, ds.StudyDescription = STUDY_UID, frame_uid, 'Synthetic display hint study'
	return ds


def hidden(**kwargs):
	'''	@returns DisplayAttributes that state `hidden`, with the other attributes given '''
	return DisplayAttributes(hint={DISPLAY_HINT_DISPLAY: DISPLAY_HIDDEN}, **kwargs)


def report(root='exchange', held=False, **kwargs):
	'''	An empty report on the synthetic image, or on the series that is not part of the pack.

		@input root (str, default='exchange'): `exchange` (Imaging Measurement Report root) or `application` (Sonador-SR root)
		@input held (bool, default=False): use the series that is not part of the pack
		@returns SonadorImagingMeasurementReport or SonadorComprehensiveSR3D
	'''
	cls = SonadorImagingMeasurementReport if root == 'exchange' else SonadorComprehensiveSR3D
	evidence = image_dataset(HELD_SERIES_UID, HELD_SOP_UID, HELD_FOR) if held else image_dataset()
	return cls(report_procedure=codes.LN.CTUnspecifiedBodyRegion, dcm_evidence=[evidence], person_observer=F.PERSON_OBSERVER,
		imaging_frames=OrderedDict(((str(evidence.SeriesInstanceUID), str(evidence.FrameOfReferenceUID)),)),
		primary_frame_uid=str(evidence.FrameOfReferenceUID), **kwargs)


def write(model, name, description=None, number=None, series=None, **kwargs):
	'''	The model's document with fixed UIDs, dates and times, serialised and read back.

		@input name (str): seeds the SOP Instance UID and the Device Observer UID
		@input description (str, default=None), number (int, default=None): Series Description and Series Number
		@input series (str or False, default=`name`): seeds the Series Instance UID; False keeps the parsed series on a re-save
		@returns pydicom.Dataset
	'''
	if series is not False:
		kwargs.setdefault('dcmsr_series_uid', _uid((series or name) + '/sr-series'))
	if description is not None:
		kwargs['series_headers_kwargs'] = {'description': description}
	doc = model.create_sr(record_instances=True, dcmsr_instance_uid=_uid(name + '/sr-sop'), device_observer_uid=_uid(name + '/device'),
		dcmsr_series_number=number, **kwargs)
	return F.fix_dates(F.roundtrip(doc))


def read(ds, root='exchange', **kwargs):
	'''	@returns the report model of a document of the pack '''
	cls = SonadorImagingMeasurementReport if root == 'exchange' else SonadorComprehensiveSR3D
	kwargs.setdefault('imaging_frames', OrderedDict(((IMAGE_SERIES_UID, IMAGE_FOR), (HELD_SERIES_UID, HELD_FOR))))
	return cls.from_sr(F.roundtrip(ds), **kwargs)


def length(name, y=2.0, display=None):
	'''	@returns LengthMeasurement of 10 mm in the plane of the image '''
	return LengthMeasurement([(2.0, y, 0.0), (12.0, y, 0.0)], frame_of_reference_uid=IMAGE_FOR, series_uid=IMAGE_SERIES_UID,
		tracking_uid=_uid(name + '/length'), description='Synthetic length', display=display)


def landmark_set(name, title, landmarks, display=None, row=8.0):
	'''	A landmark set in the plane of the image, its landmarks on one line.

		@input name (str): seeds the tracking UID and the Fiducial UIDs
		@input title (str): label of the set
		@input landmarks (list of (str or None, DisplayAttributes or None)): label and display attributes of each landmark
		@input display (DisplayAttributes, default=None): display attributes of the set
		@input row (float, default=8.0): y coordinate of the line, in millimetres
		@returns LandmarkSet
	'''
	return LandmarkSet([Landmark((3.0 + 3.0 * index, row, 0.0), label=label, display=own, fiducial_uid=_uid('%s/landmark-%d' % (name, index + 1)))
		for index, (label, own) in enumerate(landmarks)], label=title, display=display, tracking_uid=_uid(name + '/set'),
		frame_of_reference_uid=IMAGE_FOR, series_uid=IMAGE_SERIES_UID)


# ---- items built one by one ----


def content_item(value_type, concept, relationship='CONTAINS', value=None, children=None):
	'''	One content item, built attribute by attribute.

		@input value_type (str): `CONTAINER`, `TEXT` or `CODE`
		@input value (str or Code, default=None): text or coded value
		@input children (list of pydicom.Dataset, default=None): children of a container; None or empty writes no Content Sequence
		@returns pydicom.Dataset
	'''
	item = Dataset()
	item.RelationshipType, item.ValueType = relationship, value_type
	item.ConceptNameCodeSequence = Sequence([srcode2dataset(concept)])
	if value_type == 'CONTAINER':
		item.ContinuityOfContent = 'SEPARATE'
	elif value_type == 'TEXT':
		item.TextValue = value
	elif value_type == 'CODE':
		item.ConceptCodeSequence = Sequence([srcode2dataset(value)])
	if children:
		item.ContentSequence = Sequence(children)
	return item


def display_text(value):
	return content_item('TEXT', DCMSR_DISPLAY_HINTS[DISPLAY_HINT_DISPLAY], value=value)


def display_code():
	return content_item('CODE', DCMSR_DISPLAY_HINTS[DISPLAY_HINT_DISPLAY], value=DCMSR_DISPLAY_HINT_VALUES[DISPLAY_HIDDEN])


def hint_container(*children):
	return content_item('CONTAINER', DCMSR_DISPLAY_HINT, children=children)


def display_container(*children, relationship='HAS PROPERTIES'):
	return content_item('CONTAINER', DCMSR_DISPLAY_ATTRIBUTES, relationship=relationship, children=children)


def _statement(value):
	'''	@returns str or None: what a hint value states '''
	return DISPLAY_HIDDEN if value is not None and value.strip() == DISPLAY_HIDDEN else None


# name -> (set label, children of the display container, value of the item that is read, what is built)
UNREGISTERED = OrderedDict((
	('dimmed', ('Value dimmed', lambda: [hint_container(display_text('dimmed'))], 'dimmed', 'a value outside the registry')),
	('case', ('Value Hidden', lambda: [hint_container(display_text('Hidden'))], 'Hidden', 'the registered value in another case')),
	('empty', ('Value empty', lambda: [hint_container(display_text(''))], '', 'an empty value')),
	('space', ('Value with a leading space', lambda: [hint_container(display_text(' hidden'))], ' hidden',
		'the registered value after a space')),
	('second-item', ('Second Display item', lambda: [hint_container(display_text('dimmed'), display_text('hidden'))], 'dimmed',
		'two Display items, dimmed then hidden')),
	('code-first', ('Display as CODE first', lambda: [hint_container(display_code(), display_text('hidden'))], 'hidden',
		'a CODE item named Display before the TEXT item')),
	('unknown-child', ('Unknown child', lambda: [hint_container(content_item('TEXT', UNKNOWN_HINT, value='example'), display_text('hidden'))],
		'hidden', 'a child of the hint container with a concept of another vocabulary')),
	('second-container', ('Second hint container', lambda: [hint_container(display_text('hidden')), hint_container(display_text('dimmed'))],
		'hidden', 'a second hint container after one that holds hidden')),
	('empty-container', ('Empty hint container', lambda: [hint_container(), hint_container(display_text('hidden'))], None,
		'an empty hint container before one that holds hidden')),
	('empty-colour', ('Empty colour container', lambda: [content_item('CONTAINER', DCMSR_DISPLAY_COLOR), hint_container(display_text('hidden'))],
		'hidden', 'an empty colour container beside the hint container')),
))


def _build_unregistered():
	'''	@returns pydicom.Dataset: one landmark set per case, its display container put on the Finding after writing '''
	model = report()
	model.landmarks = [landmark_set('unregistered-' + name, title, [('Point', None)], row=2.0 + index)
		for index, (name, (title, _, _, _)) in enumerate(UNREGISTERED.items())]
	ds = write(model, 'unregistered', 'Values outside the registry', 57)
	for group, (_, children, _, _) in zip(srdoc_measurement_groups(ds), UNREGISTERED.values()):
		finding = next(c for c in group.ContentSequence if srcontent_is_named(c, DCMSR_FINDING))
		finding.setdefault('ContentSequence', Sequence())
		finding.ContentSequence.append(display_container(*children()))
	return ds


def _build_repeated():
	'''	@returns pydicom.Dataset: two display containers appended to the root after writing, the first empty '''
	model = report()
	model.landmarks = [landmark_set('repeated', 'Repeated document container', [('Point', None)])]
	ds = write(model, 'repeated', 'Repeated display container', 58)
	ds.ContentSequence.append(display_container(relationship='CONTAINS'))
	ds.ContentSequence.append(display_container(hint_container(display_text('hidden')), relationship='CONTAINS'))
	return ds


def _build_held(name, number, display=None):
	model = report(held=True, display=display)
	model.measurements = [LengthMeasurement([(0.0, 2.0, 0.0), (0.0, 5.0, -4.0)], frame_of_reference_uid=HELD_FOR, series_uid=HELD_SERIES_UID,
		tracking_uid=_uid(name + '/length'), description='Synthetic out-of-plane length', drawing_plane=SAGITTAL, views=['sagittal'])]
	return write(model, name, 'Out-of-plane length', number)


def _build_pair(name, number, first, second):
	'''	Two documents of one series, the first the predecessor of the second.

		@input first, second (DisplayAttributes or None): display attributes of each document
		@returns (pydicom.Dataset, pydicom.Dataset)
	'''
	model = report(display=first)
	model.landmarks = [landmark_set(name, 'Revised set', [('Point', None)])]
	one = write(model, name + '-1', 'Two documents, %s' % name, number, series=name)
	model = read(one)
	model.display = second
	model.landmarks[0].landmarks[0].description = 'Second document'
	two = write(model, name + '-2', series=False)
	two.ContentTime = '120100'
	return one, two


def build_all():
	'''	Every fixture with its expectations, in the order of the cases file.

		@returns OrderedDict: topic -> dict(dataset, root, role, document, sets, change). `document` is the text of the
			document's hint; `sets` lists (tracking UID, text of the set's hint, texts of its landmarks' hints)
	'''
	found = OrderedDict()

	def add(topic, dataset, role, root='exchange', document=None, sets=(), change=None, conditions=None):
		found[topic] = OrderedDict((('dataset', dataset), ('root', root), ('role', role), ('document', document),
			('sets', [(_uid(name + '/set'), own, landmarks) for name, own, landmarks in sets]), ('change', change),
			('conditions', conditions or {})))

	add('display-hint-image', image_dataset(), 'Synthetic MR image the documents reference, but for the two held ones', root=None)

	model = report(display=hidden())
	model.landmarks = [landmark_set('document', 'Set of a hidden document', [('First', None), ('Second', None)])]
	model.measurements = [length('document')]
	add('display-hint-document', write(model, 'document', 'Hidden document', 51),
		'A hidden document with a landmark set without hints and a Length', document='hidden', sets=[('document', None, [None, None])])

	model = report(display=hidden())
	model.measurements = [length('measurements', y=12.0)]
	add('display-hint-measurements', write(model, 'measurements', 'Hidden measurements', 52), 'A hidden document with a Length only',
		document='hidden')

	model = report()
	model.landmarks = [
		landmark_set('landmarks-plain', 'Set without hints', [('Plain one', None), ('Plain two', None)], row=4.0),
		landmark_set('landmarks-hidden', 'Hidden set', [('In a hidden set', None), (None, None)], display=hidden()),
		landmark_set('landmarks-mixed', 'Set with hidden landmarks', [('Shown', None), ('Hidden with a colour', hidden(color={'Line': '#FF8000'})),
			(None, hidden()), (None, None)], display=DisplayAttributes(color=COLORS), row=12.0),
	]
	add('display-hint-landmarks', write(model, 'landmarks', 'Hinted landmarks', 53),
		'A set without hints, a hidden set and a coloured set with two hidden landmarks', sets=[('landmarks-plain', None, [None, None]),
		('landmarks-hidden', 'hidden', [None, None]), ('landmarks-mixed', None, [None, 'hidden', 'hidden', None])])

	model = report('application', display=hidden())
	model.landmarks = [landmark_set('application', 'Application set', [('Shown in its set', None), ('Hidden in its set', hidden())])]
	add('display-hint-application', write(model, 'application', 'Hidden application document', 54),
		'A hidden document with the application root and a set with a hidden landmark', root='application', document='hidden',
		sets=[('application', None, [None, 'hidden'])])

	first, second = _build_pair('superseded', 55, hidden(), None)
	add('display-hint-superseded-1', first, 'First document of a series, hidden', document='hidden', sets=[('superseded', None, [None])])
	add('display-hint-superseded-2', second, 'Second document of that series, without a hint', sets=[('superseded', None, [None])])
	first, second = _build_pair('successor', 56, None, hidden())
	add('display-hint-successor-1', first, 'First document of a series, without a hint', sets=[('successor', None, [None])])
	add('display-hint-successor-2', second, 'Second document of that series, hidden', document='hidden', sets=[('successor', None, [None])])

	add('display-hint-unregistered', _build_unregistered(), 'One landmark set per value or arrangement a writer does not produce',
		sets=[('unregistered-' + name, value, [None]) for name, (_, _, value, _) in UNREGISTERED.items()],
		change='Display container put on the Finding of each set after writing, in order: '
			+ '; '.join(what for _, _, _, what in UNREGISTERED.values()),
		conditions={'invalid-display-hint': 4, 'display-hint-repeated': 3})
	add('display-hint-repeated', _build_repeated(), 'An empty display container of the document before one that holds hidden: no statement',
		sets=[('repeated', None, [None])], change='Two display containers appended to the root after writing',
		conditions={'display-hint-repeated': 1})

	add('display-hint-held-hinted', _build_held('held-hinted', 59, hidden()),
		'A hidden document with an out-of-plane Length in a frame no image of the pack has', document='hidden')
	add('display-hint-held-plain', _build_held('held-plain', 60), 'The same without a hint, with a Length of its own')
	return found


def _hint(value):
	return OrderedDict((('value', value), ('states', _statement(value))))


def _concept(code):
	return OrderedDict((('value', code.value), ('scheme', code.scheme_designator), ('version', code.scheme_version), ('meaning', code.meaning)))


def cases(done, payloads):
	'''	The cases file.

		@input done (OrderedDict): result of `build_all`
		@input payloads (dict): topic -> bytes written
		@returns OrderedDict
	'''
	files = OrderedDict()
	for topic, entry in done.items():
		ds = entry['dataset']
		sets = []
		for tracking_uid, own, landmarks in entry['sets']:
			outer = _statement(entry['document']) or _statement(own)
			sets.append(OrderedDict((('tracking_uid', tracking_uid), ('hint', _hint(own)),
				('landmarks', [OrderedDict((('hint', _hint(value)), ('displayed', not (outer or _statement(value))))) for value in landmarks]))))
		record = OrderedDict((('role', entry['role']), ('modality', str(ds.Modality)), ('study_uid', str(ds.StudyInstanceUID)),
			('series_uid', str(ds.SeriesInstanceUID)), ('sop_instance_uid', str(ds.SOPInstanceUID))))
		if entry['root'] is not None:
			record.update((('root', entry['root']), ('document', _hint(entry['document'])), ('sets', sets),
				('conditions', OrderedDict(entry['conditions'])), ('changed_after_writing', entry['change'])))
		record['sha256'] = hashlib.sha256(payloads[topic]).hexdigest()
		files[fixture_name(topic)] = record

	def pair(name, displayed):
		topics = ['display-hint-%s-%d' % (name, index) for index in (1, 2)]
		return OrderedDict((('documents', [fixture_name(t) for t in topics]), ('current', fixture_name(topics[1])), ('displayed', displayed)))
	return OrderedDict((
		('contract', 'oak-tree/medical-imaging/sonador-client#54'),
		('command', COMMAND),
		('versions', T.versions()),
		('registry', OrderedDict((
			('container', _concept(DCMSR_DISPLAY_HINT)),
			('hints', OrderedDict((name, OrderedDict((('concept', _concept(DCMSR_DISPLAY_HINTS[name])),
				('values', OrderedDict((value, _concept(DCMSR_DISPLAY_HINT_VALUES[value])) for value in values)))))
				for name, values in DISPLAY_HINT_VALUES.items())),
		))),
		('series', [pair('superseded', True), pair('successor', False)]),
		('files', files),
	))


def write_fixtures(directory=FIXTURES_DIR):
	'''	Write the fixtures and the cases file.

		@returns (OrderedDict, OrderedDict): the result of `build_all` and the content of the cases file
	'''
	done = build_all()
	os.makedirs(directory, exist_ok=True)
	payloads = OrderedDict((topic, F.tobytes(entry['dataset'])) for topic, entry in done.items())
	for topic, payload in payloads.items():
		with open(os.path.join(directory, fixture_name(topic)), 'wb') as handle:
			handle.write(payload)
	listing = cases(done, payloads)
	with open(os.path.join(directory, CASES_FILE), 'w', newline='\n') as handle:
		json.dump(listing, handle, indent=2)
		handle.write('\n')
	return done, listing


if __name__ == '__main__':
	logging.getLogger('sonador').setLevel(logging.CRITICAL)
	target = sys.argv[1] if len(sys.argv) > 1 else FIXTURES_DIR
	_, listing = write_fixtures(target)
	print('%d files and %s written to %s' % (len(listing['files']), CASES_FILE, target))
