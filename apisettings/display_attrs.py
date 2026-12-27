'''	Display attributes: properties which control how a resource is rendered in the viewer. There are two kinds:
	colours, by role, and display hints.

	The shared element is the color-role contract: six roles, each a hexadecimal sRGB color. The
	Series Tag roles are `Background`, `Border`, `Value` and `Meaning`; a measurement's own roles are
	`Line` (the drawn geometry) and `Text` (its label). Any role may occur on any item: a role read is
	a role written back, and no role set is enforced per tool. Each consumer wraps it differently; a tag stores it in its `Meta`
	document (`DCMSR_TAG_META`) as `{ 'DisplayAttributes': { 'Color': {...} } }`, a Series Tag finding
	carries them as `DisplayAttributes` (RGB tuples in the model, CIELab text only in the DICOM-SR codec,
	see `apisettings.sr.seriestag`).

	A display hint is a recommendation, stored in a DICOM-SR document by its author, for how content is displayed when
	it is first opened. One hint is defined, `Display` (the initial display state), with one registered value, `hidden`:
	leave the content out when it is first opened, and keep it available to the user. A hint is advisory: the program
	that displays the content decides, and the user's choice wins. An absent hint states nothing. The document, a
	landmark set and a landmark each hold a hint of their own, stored as given; `resolve_display_hint` combines the
	levels (`hidden` when any of them states it). This client filters no content by a hint. Hints are not part of a
	tag's `Meta` document.
'''
import re
from collections import OrderedDict

from client.utils.colors import RGB, hex2rgb, rgb2hex


DISPLAY_ATTRIBUTES = 'DisplayAttributes'
DISPLAY_ATTRIBUTES_COLOR = 'Color'
DISPLAY_COLOR_BACKGROUND = 'Background'
DISPLAY_COLOR_BORDER = 'Border'
DISPLAY_COLOR_VALUE = 'Value'
DISPLAY_COLOR_MEANING = 'Meaning'
DISPLAY_COLOR_LINE = 'Line'
DISPLAY_COLOR_TEXT = 'Text'
DISPLAY_COLOR_ROLES = (DISPLAY_COLOR_BACKGROUND, DISPLAY_COLOR_BORDER, DISPLAY_COLOR_VALUE, DISPLAY_COLOR_MEANING,
	DISPLAY_COLOR_LINE, DISPLAY_COLOR_TEXT)

# Display hints: the hint names, the registered values of each and their meanings
DISPLAY_ATTRIBUTES_HINT = 'Hint'
DISPLAY_HINT_DISPLAY = 'Display'
DISPLAY_HINTS = (DISPLAY_HINT_DISPLAY,)
DISPLAY_HIDDEN = 'hidden'
DISPLAY_HINT_VALUES = { DISPLAY_HINT_DISPLAY: (DISPLAY_HIDDEN,) }
DISPLAY_HINT_VALUE_MEANINGS = { DISPLAY_HIDDEN: 'Hidden at first' }

HEX_COLOR_RE = re.compile(r'^#(?:[0-9A-Fa-f]{3}|[0-9A-Fa-f]{6})$')


def normalize_hex_color(value):
	'''	Canonical upper-case `#RRGGBB` form of a hexadecimal sRGB color. Accepts `#RGB` and
		`#RRGGBB` in any case, with surrounding whitespace. `None` is returned unchanged; how a
		blank value is treated is left to the caller.

		@raises ValueError when the value is not a hexadecimal color
	'''
	if value is None:
		return None
	if not isinstance(value, str) or not HEX_COLOR_RE.match(value.strip()):
		raise ValueError('Invalid color %r, colors must be hexadecimal RGB (#RRGGBB)' % (value,))

	hexvalue = value.strip()[1:]
	if len(hexvalue) == 3:
		hexvalue = ''.join(c*2 for c in hexvalue)
	return '#' + hexvalue.upper()


def tag_display_color(meta):
	'''	Color roles of a tag `Meta` document (empty when none are stored)
	'''
	display_attributes = (meta or {}).get(DISPLAY_ATTRIBUTES) or {}
	return display_attributes.get(DISPLAY_ATTRIBUTES_COLOR) or {}


class DisplayAttributes:
	'''	Display attributes of a document, finding, measurement, landmark set or landmark: the colour roles as RGB
		tuples and the display hints as text, plus any unmodelled content items read from the display containers of
		a document, each re-emitted under the container it was read from on write. A role or hint that is absent is
		not written. Two instances are equal when their colours and hints are, whatever items they preserve.

		@property color (OrderedDict): role -> `client.utils.colors.RGB`, roles in `DISPLAY_COLOR_ROLES`
			order, only the roles that carry a colour
		@property hint (OrderedDict): hint name -> text value, names in `DISPLAY_HINTS` order, only the hints given; a
			value outside the registry (`DISPLAY_HINT_VALUES`) is held as it was read or given
		@property display_hint (str or None): the initial display state, when its value is registered
		@property extra_items (tuple of pydicom.Dataset): preserved unmodelled children of the
			`Sonador-DisplayAttributes` container (siblings of the colour and hint containers)
		@property color_extra_items (tuple of pydicom.Dataset): preserved unmodelled children of the
			`Sonador-DisplayAttributes.Color` container (siblings of the role items)
		@property hint_extra_items (tuple of pydicom.Dataset): preserved unmodelled children of the
			`Sonador-DisplayAttributes.Hint` container (siblings of the hint items)
		@property hint_children (dict): hint name -> tuple of pydicom.Dataset, the preserved children of the hint item itself
		@property color_children (dict): role -> tuple of pydicom.Dataset, the preserved children of the role item itself
		@property preserved_items (tuple of pydicom.Dataset): every preserved item, those of the three containers and the
			children of the role and hint items
	'''
	def __init__(self, color=None, extra_items=None, color_extra_items=None, hint=None, hint_extra_items=None, hint_children=None,
			color_children=None):
		'''	@input color (dict, default=None): role -> `#RRGGBB`, RGB triplet or `RGB`; a role of None is left out
			@input extra_items, color_extra_items, hint_extra_items (iterable of pydicom.Dataset, default=None):
				preserved items of the display, colour and hint containers
			@input hint (dict, default=None): hint name -> text value; a hint of None is left out
			@input hint_children (dict, default=None): hint name -> iterable of pydicom.Dataset, preserved children of the
				hint item
			@input color_children (dict, default=None): role -> iterable of pydicom.Dataset, preserved children of the
				role item

			@raises ValueError for an invalid colour, a hint name outside `DISPLAY_HINTS` (in `hint` or
				`hint_children`), a role outside `DISPLAY_COLOR_ROLES` in `color_children` or a hint value that is not text
		'''
		self.color = OrderedDict()
		for role in DISPLAY_COLOR_ROLES:
			value = (color or {}).get(role)
			if value is None:
				continue
			self.color[role] = self._rgb(value)
		self.extra_items = tuple(extra_items or ())
		self.color_extra_items = tuple(color_extra_items or ())
		self.hint = hint
		self.hint_extra_items = tuple(hint_extra_items or ())
		self.hint_children = hint_children
		self.color_children = color_children
		# Hint values the document held, set by the reader: one written back unchanged needs no registered value
		self._hint_read = {}

	@property
	def hint(self):
		return self._hint

	@hint.setter
	def hint(self, val):
		val = val or {}
		self._check_hint_names(val)
		hint = OrderedDict((name, val[name]) for name in DISPLAY_HINTS if val.get(name) is not None)
		for name, value in hint.items():
			if not isinstance(value, str):
				raise ValueError('Invalid value %r of the display hint %s, a hint value is text' % (value, name))
		self._hint = hint

	@property
	def hint_children(self):
		return self._hint_children

	@hint_children.setter
	def hint_children(self, val):
		val = val or {}
		self._check_hint_names(val)
		self._hint_children = dict((name, tuple(items)) for name, items in val.items() if items)

	@property
	def color_children(self):
		return self._color_children

	@color_children.setter
	def color_children(self, val):
		val = val or {}
		self.check_color_roles(val)
		self._color_children = dict((role, tuple(items)) for role, items in val.items() if items)

	@staticmethod
	def check_color_roles(roles):
		'''	Check the roles of colours or of their preserved children.

			@input roles (iterable of str)
			@raises ValueError for a role outside `DISPLAY_COLOR_ROLES`
		'''
		unknown = [role for role in roles if role not in DISPLAY_COLOR_ROLES]
		if unknown:
			raise ValueError('Unknown colour role %r, colour roles are %s' % (unknown[0], ', '.join(DISPLAY_COLOR_ROLES)))

	@staticmethod
	def _check_hint_names(names):
		'''	@raises ValueError for a name outside `DISPLAY_HINTS`
		'''
		unknown = [name for name in names if name not in DISPLAY_HINTS]
		if unknown:
			raise ValueError('Unknown display hint %r, display hints are %s' % (unknown[0], ', '.join(DISPLAY_HINTS)))

	@property
	def display_hint(self):
		'''	Initial display state: the value of the `Display` hint, without surrounding whitespace, when it is
			registered.

			@returns str (`DISPLAY_HIDDEN`), or None for no statement (an absent hint, or a value outside the registry)
		'''
		value = self._hint_values().get(DISPLAY_HINT_DISPLAY)
		return value if value in DISPLAY_HINT_VALUES[DISPLAY_HINT_DISPLAY] else None

	def _hint_values(self):
		'''	Hint values as compared: without surrounding whitespace, a hint of None left out.

			@returns dict: hint name -> str
		'''
		return dict((name, value.strip()) for name, value in self.hint.items() if value is not None)

	def hint_is_supplied(self, name):
		'''	Whether the value of a hint is outside the registry and was set in Python: neither registered nor the value
			read from the document.

			@input name (str): hint name (`DISPLAY_HINTS`)
			@returns bool
		'''
		value = self.hint.get(name)
		return value is not None and value.strip() not in DISPLAY_HINT_VALUES[name] and self._hint_read.get(name) != value

	@property
	def preserved_items(self):
		return self.extra_items + self.color_extra_items + self.hint_extra_items \
			+ tuple(item for children in (self.color_children, self.hint_children) for items in children.values() for item in items)

	@staticmethod
	def _rgb(value):
		'''	RGB tuple of a colour given as `#RRGGBB`, an RGB triplet or an `RGB` instance
		'''
		if isinstance(value, str):
			value = hex2rgb(normalize_hex_color(value))
		if not isinstance(value, RGB):
			value = RGB(*tuple(int(round(v)) for v in value))
		return value

	@classmethod
	def from_color(cls, value):
		'''	Display attributes from one of the forms a `display` attribute is set with.

			@input value:
				- DisplayAttributes: returned as it is
				- dict `{'Color': {...}, 'Hint': {...}}`, either key optional
				- dict of colour roles
				- dict, a tag `Meta` document (`{'DisplayAttributes': {...}}`): its colours only

			@returns DisplayAttributes
			@raises TypeError for anything else
			@raises ValueError for a dictionary that mixes `Color` or `Hint` with colour roles, an invalid colour or an
				unknown hint name
		'''
		if isinstance(value, cls):
			return value
		if not isinstance(value, dict):
			raise TypeError('Display attributes must be a dictionary of colour roles or of colours and hints, got %r' % type(value))

		if DISPLAY_ATTRIBUTES in value:
			return cls(color=tag_display_color(value))
		if DISPLAY_ATTRIBUTES_COLOR in value or DISPLAY_ATTRIBUTES_HINT in value:
			roles = [role for role in DISPLAY_COLOR_ROLES if role in value]
			if roles:
				raise ValueError('Display attributes mix "%s" or "%s" with the colour role %s; give the roles under "%s"'
					% (DISPLAY_ATTRIBUTES_COLOR, DISPLAY_ATTRIBUTES_HINT, roles[0], DISPLAY_ATTRIBUTES_COLOR))
			return cls(color=value.get(DISPLAY_ATTRIBUTES_COLOR), hint=value.get(DISPLAY_ATTRIBUTES_HINT))
		return cls(color=value)

	@property
	def hex(self):
		'''	Colour roles as canonical `#RRGGBB` strings (OrderedDict)
		'''
		return OrderedDict((role, rgb2hex(tuple(rgb)).upper()) for role, rgb in self.color.items())

	def to_meta(self):
		'''	Tag `Meta` document form: `{ 'DisplayAttributes': { 'Color': {...} } }`. Hints are not part of it.

			@returns dict
		'''
		return { DISPLAY_ATTRIBUTES: { DISPLAY_ATTRIBUTES_COLOR: dict(self.hex) } }

	def __bool__(self):
		return bool(self.color) or bool(self._hint_values()) or bool(self.preserved_items)

	def __eq__(self, other):
		if not isinstance(other, DisplayAttributes):
			return NotImplemented
		return dict(self.color) == dict(other.color) and self._hint_values() == other._hint_values()

	def __ne__(self, other):
		return not self == other

	def __repr__(self):
		return 'DisplayAttributes(%s)' % ', '.join(['%s=%s' % (role, hexval) for role, hexval in self.hex.items()]
			+ ['%s.%s=%r' % (DISPLAY_ATTRIBUTES_HINT, name, value) for name, value in self.hint.items()])


def resolve_display_hint(*displays):
	'''	Initial display state of content from the display attributes of every level that contains it, e.g. its report,
		its landmark set and the landmark itself. The levels are independent: any of them hides the content.

		@input displays (DisplayAttributes or None): one per level

		@returns str or None: `DISPLAY_HIDDEN` when any level states it, None when no level does
	'''
	if any(display is not None and display.display_hint == DISPLAY_HIDDEN for display in displays):
		return DISPLAY_HIDDEN
	return None
