'''	Offline tests of the display hints (oak-tree/medical-imaging/sonador-client#54): the model and its dictionary forms,
	the reader and writer at every parent that holds display attributes, repeated and unknown items, children of colour
	items, values outside the registry, landmark sets, the display attributes of a document, and documents written
	before hints existed.

	Fixtures: `ftests/test_sr/fixtures/display-hints`, written by `display_hints_fixtures`, which also writes the cases
	file the expectations are read from. Regenerated with `UPDATE_SR_FIXTURES=1`.

	Run from the directory containing the `sonador` package: python -m unittest sonador.ftests.test_sr.sr_display_hints
'''
import copy, glob, hashlib, json, logging, os, tempfile, unittest
from collections import OrderedDict

import pydicom
from pydicom.dataset import Dataset
from pydicom.sequence import Sequence
from pydicom.sr.codedict import codes

from highdicom.sr.templates import CodedConcept

from ...apisettings.base import ArrowAnnotation, BidirectionalMeasurement, CircleMeasurement, DCMSR_FINDING, Finding, ImageReference, \
	Landmark, LandmarkSet, DCMSR_LANDMARK
from ...apisettings.display_attrs import DISPLAY_ATTRIBUTES, DISPLAY_HIDDEN, DISPLAY_HINT_DISPLAY, DISPLAY_HINT_VALUE_MEANINGS, \
	DISPLAY_HINT_VALUES, DISPLAY_HINTS, DisplayAttributes, resolve_display_hint, tag_display_color
from ...apisettings.sr import SRDiagnosticError, sr_diagnostics_with, srcontent_is_named, SR_CONDITION_BY_REFERENCE_ITEM, \
	SR_CONDITION_DISPLAY_COLOR_REPEATED, SR_CONDITION_DISPLAY_HINT_REPEATED, SR_CONDITION_ITEM_DROPPED, SR_CONDITION_EMPTY_REPORT_CONTENT, \
	SR_CONDITION_INVALID_DISPLAY_COLOR, SR_CONDITION_INVALID_DISPLAY_HINT, \
	SR_CONDITION_UNDEFINED_SCHEME_VERSION
from ...apisettings.sr.seriestag import DCMSR_DISPLAY_ATTRIBUTES, DCMSR_DISPLAY_COLOR, DCMSR_DISPLAY_HINT, DCMSR_DISPLAY_HINTS, \
	DCMSR_DISPLAY_COLOR_ROLES, DCMSR_DISPLAY_HINT_VALUES, color2dcmlab_text, srencode_display_items
from ...imaging.helpers.sr import SonadorComprehensiveSR3D
from ...imaging.helpers.sr.parse import SRParsedDocument, srdoc_children, srdoc_measurement_groups
from ...test.fixtures import dcm_fixture_bytes_match
from . import display_hints_fixtures as H
from . import frames_fixtures as F
from .sr_seriestag import Node, OracleMixin


__all__ = ['DisplayHintModelTestCase', 'DisplayHintCodecTestCase', 'DisplayHintRepeatTestCase', 'DisplayColorChildrenTestCase',
	'DisplayHintValueTestCase',
	'DisplayHintLandmarkTestCase', 'DisplayHintDocumentTestCase', 'DisplayHintParentsTestCase', 'DisplayHintFixtureTestCase',
	'DisplayHintEarlierDocumentsTestCase']


ROOTS = ('exchange', 'application')
HINT_ITEM = DCMSR_DISPLAY_HINTS[DISPLAY_HINT_DISPLAY]
REFERENCE = ImageReference(H.T.MR_IMAGE_STORAGE, H.IMAGE_SOP_UID, None, H.IMAGE_SERIES_UID)
TAG = CodedConcept('img-qc.accept', 'Sonador-SEG', 'Image Accepted', scheme_version='0.2')


def setUpModule():
	logging.getLogger('sonador').setLevel(logging.CRITICAL)


def tearDownModule():
	logging.getLogger('sonador').setLevel(logging.NOTSET)


COLOR = {'Line': '#00C0FF'}
_BUILT = {}


def fixture(topic):
	'''	A fresh copy of a fixture dataset, built once per run '''
	if not _BUILT:
		_BUILT.update((name, entry['dataset']) for name, entry in H.build_all().items())
	return copy.deepcopy(_BUILT[topic])


def hint(value=DISPLAY_HIDDEN, **kwargs):
	return DisplayAttributes(hint={DISPLAY_HINT_DISPLAY: value}, **kwargs)


def save(model, **kwargs):
	'''	The model's document, serialised and read back '''
	return F.roundtrip(model.create_sr(**kwargs))


def children(item, concept):
	return [c for c in srdoc_children(item) if srcontent_is_named(c, concept)]


def findings_of(model):
	'''	Findings of a parsed report, in document order '''
	return [f for g in model.groups for f in (g.findings or [])]


def measurements_of(model):
	return [m for g in model.groups for m in (g.measurements or [])]


def displays(item):
	return children(item, DCMSR_DISPLAY_ATTRIBUTES)


def finding_of(group):
	return children(group, DCMSR_FINDING)[0]


def landmark_items(group):
	return children(group, DCMSR_LANDMARK)


def child_names(item):
	'''	(concept meaning, value type) of the children of an item '''
	return [(str(c.ConceptNameCodeSequence[0].CodeMeaning), str(c.ValueType)) for c in srdoc_children(item)]


def by_reference(relationship='CONTAINS'):
	item = Dataset()
	item.RelationshipType, item.ReferencedContentItemIdentifier = relationship, [1, 1]
	return item


def tag_finding(display=None, tracking_uid='2.25.54001'):
	return Finding.series_tag(TAG, reference=REFERENCE, tracking_uid=tracking_uid, text='Image accepted', display=display)


def tag_report(tag_display=None, **kwargs):
	return H.report(findings=[tag_finding(tag_display)], **kwargs)


def with_display(ds, *containers):
	'''	Put display containers on the Finding of the first group of a document '''
	finding = finding_of(srdoc_measurement_groups(ds)[0])
	finding.setdefault('ContentSequence', Sequence())
	for container in containers:
		finding.ContentSequence.append(container)
	return ds


class DiagnosticMixin:
	def assert_conditions(self, model, condition, severities):
		self.assertEqual([d.severity for d in sr_diagnostics_with(model.diagnostics, condition=condition)], list(severities))

	def assert_refused(self, condition, call, *args, **kwargs):
		with self.assertRaises(SRDiagnosticError) as caught:
			call(*args, **kwargs)
		self.assertEqual(caught.exception.diagnostic.condition, condition)


class DisplayHintModelTestCase(unittest.TestCase):
	def test_construction(self):
		self.assertEqual((DISPLAY_HINTS, DISPLAY_HINT_VALUES), (('Display',), {'Display': ('hidden',)}))
		alone = hint()
		self.assertEqual((alone.hint, alone.display_hint, dict(alone.color)), (OrderedDict((('Display', 'hidden'),)), 'hidden', {}))
		positional = DisplayAttributes({'Line': '#00C0FF'}, ('a',), ('b',), {'Display': 'hidden'}, ('c',))
		self.assertEqual((positional.extra_items, positional.color_extra_items, positional.hint_extra_items), (('a',), ('b',), ('c',)))
		self.assertEqual(positional.preserved_items, ('a', 'b', 'c'))
		self.assertEqual((positional.hex, positional.display_hint), ({'Line': '#00C0FF'}, 'hidden'))
		self.assertEqual((DisplayAttributes().hint, DisplayAttributes().display_hint), ({}, None))
		self.assertEqual(hint(None).hint, {})
		self.assertIn('hidden', repr(alone))
		for bad in ({'Visible': 'hidden'}, {'display': 'hidden'}, {'Display': True}):
			with self.assertRaises(ValueError):
				DisplayAttributes(hint=bad)
			with self.assertRaises(ValueError):
				alone.hint = bad
		self.assertEqual(alone.display_hint, 'hidden')

	def test_values(self):
		for value, stated in (('hidden', 'hidden'), (' hidden ', 'hidden'), ('Hidden', None), ('dimmed', None), ('', None)):
			display = hint(value)
			self.assertEqual((display.hint['Display'], display.display_hint), (value, stated))
			self.assertEqual(resolve_display_hint(display), stated)

	def test_identity(self):
		self.assertTrue(hint())
		self.assertTrue(hint('dimmed'))
		self.assertTrue(DisplayAttributes(hint_extra_items=[Dataset()]))
		self.assertFalse(DisplayAttributes())
		self.assertFalse(hint(None))
		self.assertEqual(hint(), hint(' hidden'))
		self.assertNotEqual(hint(), DisplayAttributes())
		self.assertNotEqual(hint('dimmed'), hint('faded'))
		self.assertNotEqual(hint(), hint(color={'Line': '#00C0FF'}))
		self.assertEqual(hint(hint_extra_items=[Dataset()]), hint())

	def test_dictionary_forms(self):
		instance = hint()
		self.assertIs(DisplayAttributes.from_color(instance), instance)
		both = {'Color': {'Line': '#00C0FF'}, 'Hint': {'Display': 'hidden'}}
		self.assertEqual(DisplayAttributes.from_color(both), hint(color={'Line': '#00C0FF'}))
		self.assertEqual(DisplayAttributes.from_color({'Hint': {'Display': 'hidden'}}), hint())
		self.assertEqual(DisplayAttributes.from_color({'Color': {'Line': '#00C0FF'}}), DisplayAttributes({'Line': '#00C0FF'}))
		self.assertEqual(DisplayAttributes.from_color({'Line': '#00C0FF'}), DisplayAttributes({'Line': '#00C0FF'}))
		self.assertEqual(DisplayAttributes.from_color({DISPLAY_ATTRIBUTES: both}), DisplayAttributes({'Line': '#00C0FF'}))
		for mixed in ({'Color': {}, 'Line': '#00C0FF'}, {'Hint': {'Display': 'hidden'}, 'Line': '#00C0FF'}):
			with self.assertRaises(ValueError):
				DisplayAttributes.from_color(mixed)
		with self.assertRaises(ValueError):
			DisplayAttributes.from_color({'Hint': {'Visible': 'hidden'}})
		with self.assertRaises(TypeError):
			DisplayAttributes.from_color('hidden')

	def test_display_setters_take_a_hint_alone(self):
		landmark, finding, report = Landmark((1.0, 2.0, 0.0)), tag_finding(), H.report()
		lset = H.landmark_set('setter', 'Setter', [('Point', None)])
		for owner in (landmark, finding, report, lset, H.length('setter')):
			owner.display = {'Hint': {'Display': 'hidden'}}
			self.assertEqual(owner.display, hint())
			owner.display = None
			self.assertIsNone(owner.display)

	def test_tag_meta_holds_colours_only(self):
		self.assertEqual(hint(color={'Line': '#00C0FF'}).to_meta(), {DISPLAY_ATTRIBUTES: {'Color': {'Line': '#00C0FF'}}})
		self.assertEqual(tag_display_color(hint().to_meta()), DisplayAttributes().to_meta()[DISPLAY_ATTRIBUTES]['Color'])
		self.assertFalse(tag_display_color(tag_finding(hint()).display.to_meta()))

	def test_resolved_state_of_every_row(self):
		none, hid = None, hint()
		for document in (none, hid):
			for own in (none, hid):
				for landmark in (none, hid):
					expected = DISPLAY_HIDDEN if hid in (document, own, landmark) else None
					self.assertEqual(resolve_display_hint(document, own, landmark), expected)
		self.assertIsNone(resolve_display_hint())
		self.assertIsNone(resolve_display_hint(DisplayAttributes(COLOR), hint('dimmed'), None))


class DisplayHintCodecTestCase(DiagnosticMixin, unittest.TestCase):
	def test_registry(self):
		self.assertEqual((DCMSR_DISPLAY_HINT.value, HINT_ITEM.value), ('Sonador-DisplayAttributes.Hint', 'Sonador-DisplayAttributes.Hint.Display'))
		self.assertEqual(tuple(DCMSR_DISPLAY_HINTS), DISPLAY_HINTS)
		self.assertEqual(OrderedDict((v, c.meaning) for v, c in DCMSR_DISPLAY_HINT_VALUES.items()), DISPLAY_HINT_VALUE_MEANINGS)
		for code in (DCMSR_DISPLAY_HINT, HINT_ITEM) + tuple(DCMSR_DISPLAY_HINT_VALUES.values()):
			self.assertEqual((code.scheme_designator, code.scheme_version), ('Sonador-SR', '0.3'))

	def test_containers_and_their_order(self):
		def written(display, **kwargs):
			items = srencode_display_items(display, **kwargs)
			return [child_names(item) for item in items]
		color, held = ('Display color', 'CONTAINER'), ('Display hint', 'CONTAINER')
		self.assertEqual(written(hint()), [[held]])
		self.assertEqual(written(DisplayAttributes(COLOR)), [[color]])
		extra = H.content_item('TEXT', H.UNKNOWN_HINT, value='beside')
		full = hint(color=COLOR, extra_items=[extra], color_extra_items=[extra], hint_extra_items=[extra])
		self.assertEqual(written(full), [[color, held, (H.UNKNOWN_HINT.meaning, 'TEXT')]])
		container = srencode_display_items(full)[0]
		self.assertEqual(child_names(container.ContentSequence[1]), [('Initial display state', 'TEXT'), (H.UNKNOWN_HINT.meaning, 'TEXT')])
		self.assertEqual(container.RelationshipType, 'HAS PROPERTIES')
		self.assertEqual({str(c.RelationshipType) for c in container.ContentSequence}, {'CONTAINS'})
		# Nothing to write: no container
		for nothing in (None, DisplayAttributes(), hint(None), {}):
			self.assertEqual(written(nothing), [])
		self.assertEqual(written(DisplayAttributes(color_extra_items=[extra])), [[color]])
		self.assertEqual(written(DisplayAttributes(hint_extra_items=[extra])), [[held]])

	def test_unknown_hint_set_in_place_is_refused(self):
		display = hint()
		display.hint['Visible'] = 'yes'
		with self.assertRaises(ValueError):
			srencode_display_items(display)

	def test_undefined_scheme_version(self):
		container = H.hint_container(H.display_text('hidden'))
		for item in (container, container.ContentSequence[0]):
			item.ConceptNameCodeSequence[0].CodingSchemeVersion = '9.9'
		model = H.read(with_display(save(tag_report()), H.display_container(container)))
		self.assertEqual(findings_of(model)[0].display.display_hint, 'hidden')
		self.assertTrue(sr_diagnostics_with(model.diagnostics, condition=SR_CONDITION_UNDEFINED_SCHEME_VERSION))

	def test_legacy_group_level_container(self):
		ds = save(tag_report())
		group = srdoc_measurement_groups(ds)[0]
		group.ContentSequence.append(H.display_container(H.hint_container(H.display_text('hidden')), relationship='CONTAINS'))
		model = H.read(ds)
		self.assertEqual(findings_of(model)[0].display.display_hint, 'hidden')
		out = srdoc_measurement_groups(save(model))[0]
		self.assertEqual((len(displays(out)), len(displays(finding_of(out)))), (0, 1))

	def test_by_reference_child_refuses_the_save(self):
		def parsed(place):
			container = H.hint_container(H.display_text('hidden'), by_reference())
			if place == 'document':
				ds = save(tag_report())
				ds.ContentSequence.append(H.display_container(container, relationship='CONTAINS'))
			elif place == 'finding':
				ds = with_display(save(tag_report()), H.display_container(container))
			else:
				model = H.report()
				model.landmarks = [H.landmark_set('reference', 'Reference', [('Point', None)])]
				ds = save(model)
				group = srdoc_measurement_groups(ds)[0]
				item = finding_of(group) if place == 'set' else landmark_items(group)[0]
				item.setdefault('ContentSequence', Sequence())
				item.ContentSequence.append(H.display_container(container))
			return H.read(ds)
		for place in ('document', 'finding', 'set', 'landmark'):
			with self.subTest(place):
				model = parsed(place)
				self.assertTrue(model.has_by_reference_items())
				self.assert_refused(SR_CONDITION_BY_REFERENCE_ITEM, model.create_sr)


class EditedParentsMixin:
	def edits(self, *containers):
		'''	A parsed document per rebuilt parent, each with the containers: (name, model, display owner, edit) '''
		def finding():
			model = H.read(with_display(save(tag_report()), *(copy.deepcopy(c) for c in containers)))
			return model, findings_of(model)[0], lambda: setattr(findings_of(model)[0], 'text', 'Edited')

		def lset():
			source = H.report()
			source.landmarks = [H.landmark_set('edited', 'Edited set', [('Point', None)])]
			model = H.read(with_display(save(source), *(copy.deepcopy(c) for c in containers)))
			return model, model.landmarks[0], lambda: setattr(model.landmarks[0], 'label', 'Edited label')

		def root():
			ds = save(tag_report())
			for container in containers:
				item = copy.deepcopy(container)
				item.RelationshipType = 'CONTAINS'
				ds.ContentSequence.append(item)
			model = H.read(ds)
			return model, model, lambda: setattr(findings_of(model)[0], 'text', 'Edited')
		return (('finding', finding), ('set', lset), ('root', root))

	def owner_again(self, name, ds):
		model = H.read(ds)
		return model, {'finding': lambda: findings_of(model)[0], 'set': lambda: model.landmarks[0], 'root': lambda: model}[name]()


class DisplayHintRepeatTestCase(EditedParentsMixin, DiagnosticMixin, unittest.TestCase):
	'''	The first occurrence is read, the others are preserved, and none of them takes its place in a save
	'''
	def test_cases_read_and_written_back(self):
		cases = H.UNREGISTERED
		model = H.read(fixture('display-hint-unregistered'))
		preserved = {'second-item': ('hint_extra_items', 1), 'code-first': ('hint_extra_items', 1), 'unknown-child': ('hint_extra_items', 1),
			'second-container': ('extra_items', 1), 'empty-container': ('extra_items', 1)}
		for _ in range(2):
			for lset, (name, (_, _, value, _)) in zip(model.landmarks, cases.items()):
				with self.subTest(name):
					self.assertEqual(lset.display.hint.get('Display'), value)
					attribute, count = preserved.get(name, (None, 0))
					self.assertEqual(len(lset.display.preserved_items), count)
					if attribute:
						self.assertEqual(len(getattr(lset.display, attribute)), count)
					lset.landmarks[0].description = '%s and edited' % (lset.landmarks[0].description or '')
			model = H.read(save(model))

	def test_empty_first_hint_container_still_states_nothing(self):
		container = H.display_container(H.hint_container(), H.hint_container(H.display_text('hidden')))
		for name, build in self.edits(container):
			with self.subTest(name):
				model, owner, edit = build()
				self.assert_conditions(model, SR_CONDITION_DISPLAY_HINT_REPEATED, ['info'])
				self.assertIsNone(owner.display.display_hint)
				edit()
				_, again = self.owner_again(name, save(model))
				self.assertEqual((again.display.display_hint, len(again.display.extra_items)), (None, 1))

	def test_empty_first_display_container_still_states_nothing(self):
		containers = H.display_container(), H.display_container(H.hint_container(H.display_text('hidden')))
		for name, build in self.edits(*containers):
			for cleared in (False, True):
				with self.subTest(name, cleared=cleared):
					model, owner, edit = build()
					self.assert_conditions(model, SR_CONDITION_DISPLAY_HINT_REPEATED, ['info'])
					self.assertIsNone(owner.display.display_hint)
					self.assertEqual(len(owner.extra_items), 1)
					edit()
					if cleared:
						owner.display = None
					again_model, again = self.owner_again(name, save(model))
					self.assertIsNone(again.display.display_hint)
					self.assert_conditions(again_model, SR_CONDITION_DISPLAY_HINT_REPEATED, ['info'])

	def test_code_item_before_the_text_item(self):
		container = H.display_container(H.hint_container(H.display_code(), H.display_text('hidden')))
		for name, build in self.edits(container):
			with self.subTest(name):
				model, owner, edit = build()
				edit()
				_, again = self.owner_again(name, save(model))
				self.assertEqual((again.display.display_hint, [str(i.ValueType) for i in again.display.hint_extra_items]), ('hidden', ['CODE']))

	def test_clearing_ahead_of_a_repeat_is_refused(self):
		container = H.display_container(H.hint_container(H.display_text('hidden'), H.display_text('hidden')))
		for name, build in self.edits(container):
			with self.subTest(name):
				model, owner, _ = build()
				owner.display.hint = None
				self.assert_refused(SR_CONDITION_DISPLAY_HINT_REPEATED, model.create_sr)
				# Without the repeat, the cleared hint is not written
				owner.display.hint_extra_items = ()
				_, again = self.owner_again(name, save(model))
				self.assertIsNone(again.display)

	def test_children_of_the_hint_item_stay_under_it(self):
		text = H.display_text('hidden')
		text.ContentSequence = Sequence([H.content_item('TEXT', H.UNKNOWN_HINT, relationship='HAS PROPERTIES', value='under the hint')])
		for name, build in self.edits(H.display_container(H.hint_container(text))):
			with self.subTest(name):
				model, owner, edit = build()
				self.assertEqual([str(i.TextValue) for i in owner.display.hint_children['Display']], ['under the hint'])
				self.assertEqual(owner.display.hint_extra_items, ())
				self.assertFalse(model.has_by_reference_items())
				edit()
				for value in ('hidden', ' hidden'):
					owner.display.hint = {'Display': value}
					again_model, again = self.owner_again(name, save(model, strict=True))
					item = again.display.hint_children['Display'][0]
					self.assertEqual((again.display.hint['Display'], str(item.TextValue), str(item.RelationshipType)),
						(value, 'under the hint', 'HAS PROPERTIES'))
				# The children cannot be kept without their item
				again.display.hint = None
				for strict in (False, True):
					self.assert_refused(SR_CONDITION_ITEM_DROPPED, again_model.create_sr, strict=strict)
				again.display.hint_children = {}
				self.assertIsNone(self.owner_again(name, save(again_model))[1].display)

	def test_children_of_an_unknown_hint_are_refused(self):
		child = H.content_item('TEXT', H.UNKNOWN_HINT, relationship='HAS PROPERTIES', value='supplied')
		for children in ({'display': (child,)}, {'Display': (child,), 'Visible': (child,)}, {'display': ()}):
			with self.assertRaises(ValueError):
				hint(hint_children=children)
			with self.assertRaises(ValueError):
				hint().hint_children = children
		source = H.report()
		source.landmarks = [H.landmark_set('unknown-children', 'Unknown', [('Point', None)])]
		ds = with_display(save(source), H.display_container(H.hint_container(H.display_text('hidden'))))
		ds.ContentSequence.append(H.display_container(H.hint_container(H.display_text('hidden')), relationship='CONTAINS'))
		for name, find in (('root', lambda m: m), ('set', lambda m: m.landmarks[0])):
			for strict in (False, True):
				with self.subTest(name, strict=strict):
					model = H.read(ds)
					find(model).display.hint_children['display'] = (child,)
					with self.assertRaises(ValueError):
						model.create_sr(strict=strict)
					# The registered name keeps the child
					del find(model).display.hint_children['display']
					find(model).display.hint_children['Display'] = (child,)
					again = find(H.read(save(model, strict=strict)))
					self.assertEqual([str(i.TextValue) for i in again.display.hint_children['Display']], ['supplied'])

	def test_reference_under_the_hint_item_refuses_the_save(self):
		text = H.display_text('hidden')
		text.ContentSequence = Sequence([by_reference('HAS PROPERTIES')])
		nested = H.display_text('hidden')
		nested.ContentSequence = Sequence([H.content_item('TEXT', H.UNKNOWN_HINT, relationship='HAS PROPERTIES', value='holds a reference')])
		nested.ContentSequence[0].ContentSequence = Sequence([by_reference('HAS PROPERTIES')])
		for item in (text, nested):
			for name, build in self.edits(H.display_container(H.hint_container(item))):
				for strict in (False, True):
					with self.subTest(name, strict=strict):
						model, _, edit = build()
						self.assertTrue(model.has_by_reference_items())
						self.assertTrue(sr_diagnostics_with(model.diagnostics, condition=SR_CONDITION_BY_REFERENCE_ITEM))
						edit()
						self.assert_refused(SR_CONDITION_BY_REFERENCE_ITEM, model.create_sr, strict=strict)

	def test_group_level_container_does_not_replace_a_cleared_one(self):
		'''	A preserved container of the group level is not read as the attributes of an item that has none of its own '''
		hinted = lambda: H.display_container(H.hint_container(H.display_text('hidden')), relationship='CONTAINS')

		def group_level(model, own=True):
			ds = save(model)
			group = srdoc_measurement_groups(ds)[0]
			if own:
				finding = next(c for c in group.ContentSequence if c.ValueType in ('CODE', 'NUM'))
				finding.ContentSequence.append(H.display_container(H.hint_container(H.display_text('hidden'))))
			group.ContentSequence.append(hinted())
			return H.read(ds)

		def length_report():
			model = H.report()
			model.measurements = [H.length('group')]
			return model

		def set_report():
			model = H.report()
			model.landmarks = [H.landmark_set('group', 'Group', [('Point', None)])]
			return model
		for name, build, find in (('finding', tag_report, lambda m: findings_of(m)[0]), ('length', length_report, lambda m: measurements_of(m)[0]),
				('set', set_report, lambda m: m.landmarks[0])):
			with self.subTest(name):
				model = group_level(build())
				self.assertEqual(find(model).display.display_hint, 'hidden')
				find(model).display = None
				again = H.read(save(model))
				self.assertFalse(find(again).display)
				self.assertEqual(len(displays(srdoc_measurement_groups(save(again))[0])), 1)


def role_item(role, value, *items, relationship='CONTAINS'):
	'''	TEXT item of a colour role with children; `value` is a `#RRGGBB` colour or text that is no colour '''
	text = color2dcmlab_text(DisplayAttributes({role: value}).color[role]) if value.startswith('#') else value
	item = H.content_item('TEXT', DCMSR_DISPLAY_COLOR_ROLES[role], relationship=relationship, value=text)
	if items:
		item.ContentSequence = Sequence(items)
	return item


def nested(value='under the colour', *items):
	item = H.content_item('TEXT', H.UNKNOWN_HINT, relationship='HAS PROPERTIES', value=value)
	if items:
		item.ContentSequence = Sequence(items)
	return item


def color_container(*items):
	return H.content_item('CONTAINER', DCMSR_DISPLAY_COLOR, children=items)


class DisplayColorChildrenTestCase(EditedParentsMixin, DiagnosticMixin, unittest.TestCase):
	'''	Children of the colour role items, which this client does not model '''
	def texts(self, items):
		return [str(i.TextValue) for i in items]

	def test_children_stay_under_their_role(self):
		container = H.display_container(color_container(role_item('Border', '#FF0000', nested()), role_item('Line', '#00C0FF')))
		for name, build in self.edits(container):
			with self.subTest(name):
				model, owner, edit = build()
				self.assertEqual(self.texts(owner.display.color_children['Border']), ['under the colour'])
				self.assertEqual((list(owner.display.color_children), owner.display.color_extra_items), (['Border'], ()))
				self.assertFalse(model.has_by_reference_items())
				edit()
				for color in ('#FF0000', '#112233'):
					owner.display.color = DisplayAttributes({'Border': color, 'Line': '#00C0FF'}).color
					again_model, again = self.owner_again(name, save(model, strict=True))
					child, = again.display.color_children['Border']
					self.assertEqual((again.display.hex, str(child.TextValue), str(child.RelationshipType)),
						({'Border': color, 'Line': '#00C0FF'}, 'under the colour', 'HAS PROPERTIES'))
				del again.display.color['Border']
				for strict in (False, True):
					self.assert_refused(SR_CONDITION_ITEM_DROPPED, again_model.create_sr, strict=strict)
				again.display.color_children = {}
				self.assertEqual(self.owner_again(name, save(again_model))[1].display.hex, {'Line': '#00C0FF'})

	def test_reference_under_a_role_refuses_the_save(self):
		ref = lambda: by_reference('HAS PROPERTIES')
		for items in ([role_item('Border', '#FF0000', ref())], [role_item('Border', '#FF0000', nested('holds one', ref()))],
				[role_item('Border', '#FF0000'), role_item('Border', '#00FF00', ref())]):
			for name, build in self.edits(H.display_container(color_container(*items))):
				for strict in (False, True):
					with self.subTest(name, strict=strict):
						model, _, edit = build()
						self.assertTrue(model.has_by_reference_items())
						self.assertTrue(sr_diagnostics_with(model.diagnostics, condition=SR_CONDITION_BY_REFERENCE_ITEM))
						edit()
						self.assert_refused(SR_CONDITION_BY_REFERENCE_ITEM, model.create_sr, strict=strict)

	def test_flat_layout(self):
		def parse(*items):
			ds = save(tag_report())
			finding_of(srdoc_measurement_groups(ds)[0]).ContentSequence.extend(items)
			return H.read(ds)
		flat = lambda value, *items: role_item('Border', value, *items, relationship='HAS PROPERTIES')
		model = parse(flat('#FF0000', nested()), flat('#00FF00', nested('repeat')))
		display = findings_of(H.read(save(model, strict=True)))[0].display
		self.assertEqual((display.hex, self.texts(display.color_children['Border'])), ({'Border': '#FF0000'}, ['under the colour']))
		self.assertEqual(self.texts(display.color_extra_items[0].ContentSequence), ['repeat'])
		# In the document written, the colour container holds every role item by CONTAINS; their children are as they were
		for value in ('#00FF00', 'no colour'):
			with self.subTest(value):
				source = nested('repeat', nested('deeper'))
				out = save(parse(flat('#FF0000'), flat(value, source), flat('#00C0FF', nested('third'))))
				container, = children(displays(finding_of(srdoc_measurement_groups(out)[0]))[0], DCMSR_DISPLAY_COLOR)
				self.assertEqual([str(i.RelationshipType) for i in container.ContentSequence], ['CONTAINS'] * 3)
				self.assertEqual(container.ContentSequence[1].TextValue, flat(value).TextValue)
				self.assertEqual(container.ContentSequence[1].ContentSequence[0], source)
		model = parse(flat('#FF0000', by_reference('HAS PROPERTIES')))
		self.assertTrue(model.has_by_reference_items())
		self.assert_refused(SR_CONDITION_BY_REFERENCE_ITEM, model.create_sr)

	def test_repeated_role_with_children_never_takes_effect(self):
		repeat = lambda: role_item('Border', '#00FF00', nested('repeat'))
		container = H.display_container(color_container(role_item('Border', '#FF0000'), repeat(), role_item('Border', '#0000FF')))
		for name, build in self.edits(container):
			with self.subTest(name):
				model, owner, edit = build()
				self.assert_conditions(model, SR_CONDITION_DISPLAY_COLOR_REPEATED, ['info'])
				edit()
				_, again = self.owner_again(name, save(model, strict=True))
				self.assertEqual((again.display.hex, len(again.display.color_extra_items)), ({'Border': '#FF0000'}, 1))
				self.assertEqual(self.texts(again.display.color_extra_items[0].ContentSequence), ['repeat'])
				owner.display.color = OrderedDict()
				for strict in (False, True):
					self.assert_refused(SR_CONDITION_DISPLAY_COLOR_REPEATED, model.create_sr, strict=strict)

	def test_invalid_colour_with_children(self):
		container = H.display_container(color_container(role_item('Border', 'no colour', nested()), role_item('Line', '#00C0FF')))
		for name, build in self.edits(container):
			with self.subTest(name):
				model, owner, edit = build()
				self.assert_conditions(model, SR_CONDITION_INVALID_DISPLAY_COLOR, ['warning'])
				edit()
				_, again = self.owner_again(name, save(model))
				kept, = again.display.color_extra_items
				self.assertEqual((again.display.hex, str(kept.TextValue), self.texts(kept.ContentSequence)),
					({'Line': '#00C0FF'}, 'no colour', ['under the colour']))

	def test_colour_container_replaced_by_a_later_one(self):
		first = lambda: color_container(role_item('Border', '#FF0000', nested()))
		for name, build in self.edits(H.display_container(first(), color_container(role_item('Border', '#00FF00')))):
			with self.subTest(name):
				model, owner, edit = build()
				edit()
				_, again = self.owner_again(name, save(model))
				self.assertEqual((again.display.hex, self.texts(again.display.color_extra_items[0].ContentSequence)),
					({'Border': '#00FF00'}, ['under the colour']))
		for name, build in self.edits(H.display_container(first(), color_container(role_item('Line', '#00FF00')))):
			with self.subTest(name, role='absent from the later one'):
				model, owner, edit = build()
				edit()
				self.assertEqual(owner.display.hex, {'Line': '#00FF00'})
				self.assert_refused(SR_CONDITION_DISPLAY_COLOR_REPEATED, model.create_sr)

	def test_unknown_role_is_refused(self):
		for children in ({'border': (nested(),)}, {'Border': (nested(),), 'Outline': (nested(),)}, {'border': ()}):
			with self.assertRaises(ValueError):
				DisplayAttributes(COLOR, color_children=children)
			with self.assertRaises(ValueError):
				DisplayAttributes(COLOR).color_children = children
		for name, build in self.edits(H.display_container(color_container(role_item('Line', '#00C0FF')))):
			for strict in (False, True):
				with self.subTest(name, strict=strict):
					model, owner, _ = build()
					owner.display.color_children['line'] = (nested(),)
					with self.assertRaises(ValueError):
						model.create_sr(strict=strict)
					del owner.display.color_children['line']
					# Children given to the registered role are an edit and are written
					owner.display.color_children['Line'] = (nested('supplied'),)
					again = self.owner_again(name, save(model, strict=strict))[1]
					self.assertEqual(self.texts(again.display.color_children['Line']), ['supplied'])

	def test_unknown_role_of_a_colour_changed_in_place_is_refused(self):
		for name, build in self.edits(H.display_container(color_container(role_item('Line', '#00C0FF')))):
			for strict in (False, True):
				with self.subTest(name, strict=strict):
					model, owner, _ = build()
					rgb = owner.display.color['border'] = DisplayAttributes({'Border': '#FF0000'}).color['Border']
					with self.assertRaises(ValueError):
						model.create_sr(strict=strict)
					del owner.display.color['border']
					owner.display.color['Border'] = rgb
					self.assertEqual(self.owner_again(name, save(model, strict=strict))[1].display.hex, {'Border': '#FF0000', 'Line': '#00C0FF'})

	def test_children_of_a_landmark_colour(self):
		source = H.report()
		source.landmarks = [H.landmark_set('coloured', 'Coloured', [('Point', None), ('Other', None)])]
		ds = save(source)
		landmark_items(srdoc_measurement_groups(ds)[0])[0].ContentSequence.append(
			H.display_container(color_container(role_item('Line', '#00C0FF', nested()))))
		model = H.read(ds)
		model.landmarks[0].landmarks[0].description = 'Edited'
		display = H.read(save(model, strict=True)).landmarks[0].landmarks[0].display
		self.assertEqual((display.hex, self.texts(display.color_children['Line'])), ({'Line': '#00C0FF'}, ['under the colour']))


class DisplayHintValueTestCase(DiagnosticMixin, unittest.TestCase):
	'''	Values outside the registry
	'''
	def documents(self):
		'''	(name, document with `dimmed`, function returning the owner of the display, unrelated edit) '''
		dimmed = lambda relationship: H.display_container(H.hint_container(H.display_text('dimmed')), relationship=relationship)
		root = save(tag_report())
		root.ContentSequence.append(dimmed('CONTAINS'))
		source = H.report()
		source.landmarks = [H.landmark_set('dimmed', 'Dimmed', [('Point', None)])]
		return (('root', root, lambda m: m, lambda m: setattr(findings_of(m)[0], 'text', 'Edited')),
			('finding', with_display(save(tag_report()), dimmed('HAS PROPERTIES')), lambda m: findings_of(m)[0],
				lambda m: setattr(findings_of(m)[0], 'text', 'Edited')),
			('set', with_display(save(source), dimmed('HAS PROPERTIES')), lambda m: m.landmarks[0],
				lambda m: setattr(m.landmarks[0], 'label', 'Edited')))

	def test_read_and_unrelated_edit(self):
		for name, ds, owner, edit in self.documents():
			with self.subTest(name):
				model = H.read(ds, strict=True)
				self.assert_conditions(model, SR_CONDITION_INVALID_DISPLAY_HINT, ['info'])
				self.assertEqual((owner(model).display.hint, owner(model).display.display_hint), ({'Display': 'dimmed'}, None))
				edit(model)
				again = H.read(save(model, strict=True))
				self.assertEqual(owner(again).display.hint, {'Display': 'dimmed'})
				self.assert_conditions(model, SR_CONDITION_INVALID_DISPLAY_HINT, ['info', 'info'])

	def test_changed_or_new_value(self):
		for name, ds, owner, _ in self.documents():
			for change in ('in place', 'new'):
				with self.subTest(name, change=change):
					model = H.read(ds)
					if change == 'new':
						owner(model).display = hint('dimmed')
					else:
						owner(model).display.hint['Display'] = 'faded'
					value = owner(model).display.hint['Display']
					if name == 'set':
						owner(model).label = 'Edited'
					self.assert_refused(SR_CONDITION_INVALID_DISPLAY_HINT, model.create_sr, strict=True)
					del model.diagnostics[:]
					again = H.read(save(model))
					self.assert_conditions(model, SR_CONDITION_INVALID_DISPLAY_HINT, ['warning'])
					self.assertEqual(owner(again).display.hint, {'Display': value})

	def test_equal_new_value_on_a_set_or_landmark_is_checked(self):
		'''	A new display with the text that was read is supplied in Python, whatever else the set holds unchanged '''
		source = H.report()
		source.landmarks = [H.landmark_set('equal', 'Equal', [('Point', None), ('Other', None)])]
		ds = with_display(save(source), H.display_container(H.hint_container(H.display_text('dimmed'))))
		item = landmark_items(srdoc_measurement_groups(ds)[0])[0]
		item.ContentSequence.append(H.display_container(H.hint_container(H.display_text('dimmed'))))
		for target in (lambda lset: lset, lambda lset: lset.landmarks[0]):
			def parsed(replace):
				model = H.read(ds)
				owner = target(model.landmarks[0])
				if replace:
					owner.display = hint('dimmed')
				del model.diagnostics[:]
				return model, owner
			model, owner = parsed(True)
			self.assertTrue(owner.edited and model.landmarks[0].edited)
			self.assert_refused(SR_CONDITION_INVALID_DISPLAY_HINT, model.create_sr, strict=True)
			model, _ = parsed(True)
			again = H.read(save(model))
			self.assertEqual([d.severity for d in sr_diagnostics_with(model.diagnostics, condition=SR_CONDITION_INVALID_DISPLAY_HINT)
				if d.severity != 'info'], ['warning'])
			self.assertEqual(target(again.landmarks[0]).display.hint, {'Display': 'dimmed'})
			# Untouched: written back as read, with nothing reported
			model, owner = parsed(False)
			self.assertFalse(owner.edited)
			self.assertEqual(srdoc_measurement_groups(save(model, strict=True))[0], srdoc_measurement_groups(ds)[0])
			self.assertEqual(sr_diagnostics_with(model.diagnostics, condition=SR_CONDITION_INVALID_DISPLAY_HINT), [])
			# The values read, after an unrelated edit
			model, _ = parsed(False)
			model.landmarks[0].landmarks[0].description = 'Edited'
			self.assertEqual(target(H.read(save(model, strict=True)).landmarks[0]).display.hint, {'Display': 'dimmed'})

	def test_new_landmark_and_measurement(self):
		model = H.report()
		model.landmarks = [H.landmark_set('new', 'New', [('Point', hint('dimmed'))])]
		self.assert_refused(SR_CONDITION_INVALID_DISPLAY_HINT, model.create_sr, strict=True)
		model = H.report()
		model.measurements = [H.length('new', display=hint('dimmed'))]
		self.assert_refused(SR_CONDITION_INVALID_DISPLAY_HINT, model.create_sr, strict=True)
		model.measurements[0].display = hint()
		self.assertEqual(measurements_of(H.read(save(model, strict=True)))[0].display, hint())

	def test_unedited_set_reports_nothing_on_write(self):
		ds = self.documents()[2][1]
		model = H.read(ds)
		del model.diagnostics[:]
		out = save(model, strict=True)
		self.assert_conditions(model, SR_CONDITION_INVALID_DISPLAY_HINT, [])
		self.assertEqual(srdoc_measurement_groups(out)[0], srdoc_measurement_groups(ds)[0])


class DisplayHintLandmarkTestCase(DiagnosticMixin, unittest.TestCase):
	def test_effective_display(self):
		for own in (None, hint(), DisplayAttributes(COLOR), hint('dimmed')):
			for landmark in (None, hint(), hint(color={'Line': '#FF8000'})):
				lset = H.landmark_set('effective', 'Effective', [('Point', landmark)], display=own)
				shown = lset.effective_display(lset.landmarks[0])
				self.assertEqual(shown.display_hint, resolve_display_hint(own, landmark))
				self.assertEqual(shown.hex.get('Line'), (landmark and landmark.hex.get('Line')) or (own and own.hex.get('Line')) or None)
		self.assertIsNone(H.landmark_set('effective', 'Effective', [('Point', hint())]).display)

	def test_a_hint_alone_is_an_edit(self):
		source = fixture('display-hint-landmarks')
		for target in ('landmark', 'set'):
			for clear in (False, True):
				with self.subTest(target, clear=clear):
					model = H.read(source)
					lset = model.landmarks[2 if clear and target == 'landmark' else 1 if clear else 0]
					owner = lset.landmarks[2 if clear else 0] if target == 'landmark' else lset
					self.assertFalse(lset.edited)
					owner.display = None if clear else hint()
					self.assertTrue(owner.edited)
					self.assertTrue(lset.edited)
					out = save(model)
					expected = copy.deepcopy(source)
					index = model.landmarks.index(lset)
					group = srdoc_measurement_groups(expected)[index]
					item = landmark_items(group)[lset.landmarks.index(owner)] if target == 'landmark' else finding_of(group)
					if clear:
						item.ContentSequence = Sequence([c for c in srdoc_children(item) if not srcontent_is_named(c, DCMSR_DISPLAY_ATTRIBUTES)])
						if not item.ContentSequence:
							del item.ContentSequence
					else:
						item.setdefault('ContentSequence', Sequence())
						item.ContentSequence.append(H.display_container(H.hint_container(H.display_text('hidden'))))
					for ours, theirs in zip(srdoc_measurement_groups(out), srdoc_measurement_groups(expected)):
						self.assertEqual(flat(Node(ours)), flat(Node(theirs)))

	def test_preserved_hint_item_is_part_of_the_state(self):
		model = H.read(fixture('display-hint-unregistered'))
		lset = model.landmarks[list(H.UNREGISTERED).index('unknown-child')]
		self.assertFalse(lset.edited)
		lset.display.hint_extra_items = ()
		self.assertTrue(lset.edited)

	def test_unedited_sets_are_written_back_as_read(self):
		for topic in ('display-hint-landmarks', 'display-hint-unregistered', 'display-hint-document'):
			ds = fixture(topic)
			out = save(H.read(ds))
			sets = len(H.read(ds).landmarks)
			self.assertEqual(srdoc_measurement_groups(out)[-sets:], srdoc_measurement_groups(ds)[-sets:], topic)

	def test_from_points_and_worked_example(self):
		probe = LandmarkSet.from_points([(1.0, 2.0, 0.0), (3.0, 2.0, 0.0), (5.0, 2.0, 0.0)], name='Probe points',
			display=DisplayAttributes(color=H.COLORS), displays=[None, hint(), None], frame_of_reference_uid=H.IMAGE_FOR,
			series_uid=H.IMAGE_SERIES_UID)
		model = H.report(landmarks=[probe], display=hint())
		reread = H.read(save(model, series_headers_kwargs={'description': 'Probe points'}))
		parsed = reread.landmarks[0]
		self.assertEqual((reread.display.display_hint, parsed.display.display_hint), ('hidden', None))
		self.assertEqual([parsed.effective_display(l).display_hint for l in parsed.landmarks], [None, 'hidden', None])
		self.assertEqual([resolve_display_hint(reread.display, parsed.display, l.display) for l in parsed.landmarks], ['hidden'] * 3)
		by_dict = LandmarkSet.from_points([(1.0, 2.0, 0.0)], name='Dictionary', display={'Hint': {'Display': 'hidden'}},
			frame_of_reference_uid=H.IMAGE_FOR)
		self.assertEqual(by_dict.display, hint())


def flat(node):
	'''	A content tree as nested tuples, its children in document order '''
	return (node.key(), tuple(flat(c) for c in node.children))


class DisplayHintDocumentTestCase(DiagnosticMixin, unittest.TestCase):
	def test_written_before_the_root_tail_and_read_in_both_roots(self):
		for root in ROOTS:
			for display in (hint(), hint(color=COLOR), DisplayAttributes(COLOR)):
				model = H.report(root, display=display)
				model.landmarks = [H.landmark_set('document-' + root, 'Set', [('Point', None)])]
				model.extra_items = (H.content_item('TEXT', codes.DCM.Comment, value='preserved'),)
				ds = save(model)
				names = [name for name, _ in child_names(ds)]
				self.assertEqual(names.count('Display attributes'), 1)
				position = names.index('Display attributes')
				self.assertEqual(names[position - 1], 'Imaging Measurements')
				self.assertGreater(names.index('Comment'), position)
				item = displays(ds)[0]
				self.assertEqual((item.RelationshipType, item.ValueType), ('CONTAINS', 'CONTAINER'))
				again = H.read(ds, root)
				self.assertEqual(again.display, display)
				self.assertFalse(any(srcontent_is_named(i, DCMSR_DISPLAY_ATTRIBUTES) for i in again.extra_items))
				self.assertEqual(ds.ContentTemplateSequence[0].TemplateIdentifier, 'Sonador-SR.1500')

	def test_the_hint_is_not_copied_to_the_content(self):
		model = H.read(fixture('display-hint-document'))
		self.assertIsNone(model.landmarks[0].display)
		self.assertIsNone(measurements_of(model)[0].display)

	def test_no_hint_no_container(self):
		for display in (None, DisplayAttributes(), hint(None)):
			self.assertEqual(displays(save(tag_report(display=display))), [])
			model = tag_report()
			model.display = display
			self.assertEqual(displays(save(model)), [])
		self.assertIsNone(H.read(save(tag_report())).display)

	def test_any_position_at_the_root(self):
		ds = fixture('display-hint-document')
		container = displays(ds)[0]
		others = [c for c in ds.ContentSequence if c is not container]
		ds.ContentSequence = Sequence([container] + others)
		self.assertEqual(H.read(ds).display, hint())
		ds.ContentSequence = Sequence(others + [container])		# as a client that preserves it among the root items writes it
		model = H.read(ds)
		self.assertEqual((model.display, model.extra_items), (hint(), H.read(fixture('display-hint-document')).extra_items))

	def test_only_a_contained_container_is_read(self):
		ds = save(tag_report())
		ds.ContentSequence.append(H.content_item('TEXT', DCMSR_DISPLAY_ATTRIBUTES, value='hidden'))
		model = H.read(ds)
		self.assertIsNone(model.display)
		self.assertEqual(len(model.extra_items), 1)

	def test_empty_colour_container_beside_the_hint(self):
		ds = save(tag_report())
		ds.ContentSequence.append(H.display_container(H.content_item('CONTAINER', DCMSR_DISPLAY_COLOR),
			H.hint_container(H.display_text('hidden')), relationship='CONTAINS'))
		model = H.read(ds)
		self.assertEqual(model.display, hint())
		self.assertEqual(child_names(displays(save(model))[0]), [('Display hint', 'CONTAINER')])

	def test_second_container_is_preserved(self):
		ds = fixture('display-hint-repeated')
		for _ in range(2):
			model = H.read(ds)
			self.assertIsNone(model.display.display_hint)
			self.assertEqual(len(model.extra_items), 1)
			model.landmarks[0].landmarks[0].description = 'Edited'
			ds = save(model)
			self.assertEqual([len(srdoc_children(c)) for c in displays(ds)], [0, 1])

	def test_resave_carries_the_hint(self):
		for root in ROOTS:
			model = H.read(fixture('display-hint-%s' % ('application' if root == 'application' else 'document')), root)
			again = H.read(save(model), root)
			self.assertEqual(again.display, hint())
			again.display = None
			self.assertIsNone(H.read(save(again), root).display)

	def test_constructor_overrides_the_parsed_display(self):
		self.assertEqual(H.read(fixture('display-hint-document'), display=DisplayAttributes(COLOR)).display, DisplayAttributes(COLOR))
		self.assertEqual(H.read(fixture('display-hint-superseded-2'), display={'Hint': {'Display': 'hidden'}}).display, hint())

	def test_hint_alone_is_an_empty_report(self):
		model = H.report(display=hint())
		self.assertEqual(H.read(save(model)).display, hint())
		self.assert_conditions(model, SR_CONDITION_EMPTY_REPORT_CONTENT, ['warning'])
		self.assert_refused(SR_CONDITION_EMPTY_REPORT_CONTENT, H.report(display=hint()).create_sr, strict=True)

	def test_parsed_document_field(self):
		self.assertEqual(SRParsedDocument._fields[-1], 'display')
		self.assertIsNone(SRParsedDocument(*([None] * (len(SRParsedDocument._fields) - 4))).display)


class DisplayHintParentsTestCase(unittest.TestCase):
	'''	Measurements, arrows and Series Tags, and the accessors
	'''
	def test_written_read_and_written_back(self):
		points = dict(frame_of_reference_uid=H.IMAGE_FOR)
		length = H.length('parent')
		circle = CircleMeasurement.from_center_radius((8.0, 8.0, 0.0), 3.0, normal=(0.0, 0.0, 1.0), tracking_uid='2.25.54011', **points)
		bidirectional = BidirectionalMeasurement.from_axes(((2.0, 8.0, 0.0), (12.0, 8.0, 0.0)), ((7.0, 5.0, 0.0), (7.0, 11.0, 0.0)),
			tracking_uid='2.25.54012', **points)
		arrow = ArrowAnnotation.from_points((1.0, 1.0, 0.0), (5.0, 1.0, 0.0), 'Arrow', tracking_uid='2.25.54013', **points)
		for display in (hint(), hint(color=COLOR)):
			model = H.report()
			owners = [length, circle, bidirectional, arrow, tag_finding()]
			for owner in owners:
				owner.display = copy.deepcopy(display)
			model.measurements, model.findings = owners[:3], owners[3:]
			for _ in range(2):
				model = H.read(save(model, strict=True))
				read = measurements_of(model) + findings_of(model)
				self.assertEqual({type(o) for o in read}, {type(o) for o in owners})
				self.assertEqual([o.display for o in read], [display] * 5)

	def test_accessors_leave_nothing_out(self):
		model = H.read(fixture('display-hint-document'))
		self.assertEqual((len(model.landmarks), len(model.landmarks[0].landmarks), len(measurements_of(model))), (1, 2, 1))
		model = H.read(fixture('display-hint-landmarks'))
		self.assertEqual([len(lset.landmarks) for lset in model.landmarks], [2, 2, 4])
		self.assertEqual(len(findings_of(H.read(save(tag_report(hint(), display=hint()))))), 1)


class DisplayHintFixtureTestCase(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		if os.environ.get('UPDATE_SR_FIXTURES'):
			H.write_fixtures()
		with open(os.path.join(H.FIXTURES_DIR, H.CASES_FILE)) as handle:
			cls.cases = json.load(handle, object_pairs_hook=OrderedDict)

	def test_committed_fixtures_reproduce(self):
		with tempfile.TemporaryDirectory() as directory:
			_, listing = H.write_fixtures(directory)
			self.assertEqual(sorted(os.listdir(directory)), sorted(os.listdir(H.FIXTURES_DIR)))
			for name, entry in self.cases['files'].items():
				with open(os.path.join(directory, name), 'rb') as ours, open(os.path.join(H.FIXTURES_DIR, name), 'rb') as committed:
					payload = committed.read()
					self.assertTrue(dcm_fixture_bytes_match(ours.read(), payload), name)
				self.assertEqual(entry['sha256'], hashlib.sha256(payload).hexdigest(), name)

		def version_neutral(cases):
			cases = json.loads(json.dumps(cases))
			cases.pop('versions')
			for entry in cases['files'].values():
				entry.pop('sha256')
			return cases
		self.assertEqual(version_neutral(listing), version_neutral(self.cases))

	def test_registry(self):
		registry = self.cases['registry']
		self.assertEqual((registry['container']['value'], registry['container']['meaning']), ('Sonador-DisplayAttributes.Hint', 'Display hint'))
		self.assertEqual(list(registry['hints']), ['Display'])
		display = registry['hints']['Display']
		self.assertEqual((display['concept']['value'], display['concept']['meaning']),
			('Sonador-DisplayAttributes.Hint.Display', 'Initial display state'))
		self.assertEqual([(v['value'], v['scheme'], v['version'], v['meaning']) for v in display['values'].values()],
			[('hidden', 'Sonador-SR', '0.3', 'Hidden at first')])

	def test_every_document_reads_as_its_case(self):
		def read_of(display):
			return {'value': display.hint.get('Display') if display is not None else None,
				'states': display.display_hint if display is not None else None}
		for name, entry in self.cases['files'].items():
			if 'root' not in entry:
				continue
			with self.subTest(name):
				ds = pydicom.dcmread(os.path.join(H.FIXTURES_DIR, name))
				model = H.read(ds, entry['root'], strict=True)
				self.assertEqual(read_of(model.display), entry['document'])
				self.assertEqual([lset.tracking_uid for lset in model.landmarks], [case['tracking_uid'] for case in entry['sets']])
				for lset, case in zip(model.landmarks, entry['sets']):
					self.assertEqual(read_of(lset.display), case['hint'])
					self.assertEqual([read_of(l.display) for l in lset.landmarks], [c['hint'] for c in case['landmarks']])
					self.assertEqual([resolve_display_hint(model.display, lset.display, l.display) is None for l in lset.landmarks],
						[c['displayed'] for c in case['landmarks']])
				counts = {c: len(sr_diagnostics_with(model.diagnostics, condition=c))
					for c in (SR_CONDITION_INVALID_DISPLAY_HINT, SR_CONDITION_DISPLAY_HINT_REPEATED)}
				self.assertEqual({c: n for c, n in counts.items() if n}, entry['conditions'])

	def test_pairs_are_one_series_with_a_predecessor(self):
		for pair in self.cases['series']:
			first, second = (pydicom.dcmread(os.path.join(H.FIXTURES_DIR, name)) for name in pair['documents'])
			self.assertEqual(first.SeriesInstanceUID, second.SeriesInstanceUID)
			previous = second.PredecessorDocumentsSequence[0].ReferencedSeriesSequence[0].ReferencedSOPSequence[0]
			self.assertEqual(previous.ReferencedSOPInstanceUID, first.SOPInstanceUID)
			self.assertEqual((pair['current'], pair['displayed']), (pair['documents'][1], H.read(second).display is None))


class DisplayHintEarlierDocumentsTestCase(OracleMixin, unittest.TestCase):
	'''	Documents written before display hints existed
	'''
	SERIES_TAGS = (('series-tag.legacy.dcm', 'acde'), ('series-tag.v1.dcm', ''), ('series-tag.v1-enhanced.dcm', 'f'))

	def test_nothing_is_read_or_added(self):
		directory = os.path.dirname(H.FIXTURES_DIR)
		paths = [p for pattern in ('*.dcm', 'timepoints/*.dcm', 'frames/sonador-io.frames-app-[a-i]*.dcm')
			for p in sorted(glob.glob(os.path.join(directory, pattern)))]
		self.assertGreater(len(paths), 40)
		for path in paths:
			ds = pydicom.dcmread(path)
			if ds.Modality != 'SR':
				continue
			with self.subTest(os.path.basename(path)):
				model = SonadorComprehensiveSR3D.from_sr(ds)
				self.assertIsNone(model.display)
				owners = findings_of(model) + measurements_of(model) + list(model.landmarks or ())
				self.assertFalse([o for o in owners if getattr(o, 'display', None) is not None and o.display.hint])
				conditions = {d.condition for d in model.diagnostics}
				self.assertFalse(conditions & {SR_CONDITION_INVALID_DISPLAY_HINT, SR_CONDITION_DISPLAY_HINT_REPEATED})

	def test_series_tags_match_the_oracle(self):
		for name, transformations in self.SERIES_TAGS:
			with self.subTest(name):
				source = pydicom.dcmread(os.path.join(os.path.dirname(H.FIXTURES_DIR), name))
				resaved = save(SonadorComprehensiveSR3D.from_sr(source))
				self.assert_resave_matches(source, resaved, transformations)
				self.assertEqual(displays(resaved), [])

	def test_empty_colour_container_is_left_out(self):
		source = with_display(save(tag_report()), H.display_container(H.content_item('CONTAINER', DCMSR_DISPLAY_COLOR),
			H.content_item('TEXT', H.UNKNOWN_HINT, value='preserved')))
		resaved = save(H.read(source))
		self.assert_resave_matches(source, resaved, 'g')
		self.assertEqual(displays(resaved), [])
